"""The tracker for an account that has linked no service at all.

ITS GATE IS THE GRANT ALONE (app/auth/levels.py's require_distrakt), so an
account that signed in with a password and linked nothing opens it, and what it
marks watched here — the app's own history, providers.LOCAL_HISTORY — is its
whole record (watch_history.history_sources counts it). Every path a tracker
viewer reaches is walked here with such an account holding a roster: what has
work to do does it, and what has nothing to do (a history pass, a rollover's
"you seem to be watching", a watchlist write) does nothing without refusing.

No network: the season lookups and the calendar read are replaced, as the
month fragment's own tests replace them.
"""
from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timezone
from html import unescape
from unittest.mock import AsyncMock, patch

from app import distrakt as distrakt_store, providers
from app.distrakt import marks, watch_history, watchlist_writes
from app.auth import viewer
from tests.distrakt.test_month_fragment import KEY, MonthFragmentTestCase
from tests.support import AppTestCase

LOCAL = providers.LOCAL_HISTORY


def _noon(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, 12, tzinfo=timezone.utc).timestamp())


class _NoServiceCase(MonthFragmentTestCase):
    """A tracker account with nothing linked, signed in."""

    def setUp(self):
        AppTestCase.setUp(self)
        self.user_id = self.make_user("marks_only", distrakt_approved=True,
                                      calendar_approved=True)
        self.sign_in_as(self.user_id)
        self.today = date.today()
        from tests.distrakt.test_month_fragment import _month_offset
        self.current = _month_offset(self.today, 0)
        self.past = _month_offset(self.today, -6)
        self.future = _month_offset(self.today, 2)

    def settings(self):
        return asyncio.run(viewer.settings_for_user(self.user_id))

    def mark(self, numbers, when, season=1):
        return asyncio.run(marks.mark(
            self.user_id, marks.Episodes(str(KEY), season, tuple(numbers),
                                         {"tmdb": 500, "trakt": 500}),
            when, settings=self.settings()))


class ItsHistoryIsWhatItMarksTests(_NoServiceCase):

    def test_the_apps_own_history_is_the_one_source_that_counts(self):
        self.assertEqual(asyncio.run(watch_history.history_sources(
            self.settings(), self.user_id)), [LOCAL])

    def test_it_is_offered_a_mark(self):
        self.assertTrue(asyncio.run(marks.offered(self.user_id)))


class TheMonthsLoadTests(_NoServiceCase):

    def test_the_month_under_way_draws_its_list_and_a_mark_moves_the_count(self):
        """It used to answer "Not configured" for any roster: no service, no
        source. The app's own history is the source now."""
        self.list_one()
        before = self.month(*self.current)
        self.assertNotIn("Not configured", before.html)
        self.assertIn("Listed Show", before.html)
        self.assertIn("0/10", before.html)
        # A mark is filed under the title's own key, so the app's own history
        # tracks every title: no row says nothing watched will be counted.
        self.assertNotIn("distrakt-untracked", before.html)

        self.assertEqual(len(self.mark((1, 2), marks.NOW).inserted_ids), 2)
        after = self.month(*self.current)
        self.assertIn("2/10", after.html)
        # Where the row says its counts were read from, the app's own history is
        # named as it is called, never by its stored name.
        from app import chrome
        freshness = re.search(r'distrakt-freshness[^>]*title="([^"]*)"', after.html).group(1)
        self.assertIn(chrome.PRODUCT_NAME, unescape(freshness))
        self.assertNotIn("local", unescape(freshness))

    def test_a_past_month_freezes(self):
        """The freeze waits for a pass of every source; with none to read it
        waits for nothing and closes the month."""
        year, month = self.past
        month_key = distrakt_store.month_key(year, month)
        asyncio.run(distrakt_store.add_month_record(self.user_id, month_key, {
            "media": "show", "ids": {"trakt": 501, "tmdb": 501}, "season": 1,
            "title": "Past Premiere", "network": "HBO",
            "kind": distrakt_store.RecordKind.SEASON_PREMIERE}))
        self.month(year, month)
        doc = asyncio.run(distrakt_store.load_month(self.user_id, month_key))
        self.assertTrue(doc["closed"])

    def test_a_month_not_begun_loads(self):
        drawn = self.month(*self.future)
        self.assertNotIn("Not configured", drawn.html)


class APastMonthBackfillsFromMarksTests(_NoServiceCase):

    def test_a_season_marked_whole_inside_a_past_month_is_offered_and_written(self):
        year, month = self.past
        when = marks.At(_noon(year, month, 10))
        self.assertEqual(len(self.mark(range(1, 11), when).inserted_ids), 10)
        outer, season, calendar = self.offline()
        query = f"?year={year}&month={month}"
        with outer, season, calendar:
            dialog = self.client.get(f"/distrakt/fragments/backfill{query}")
            self.assertEqual(dialog.status_code, 200)
            self.assertNotIn("No watch history here counts", dialog.text)
            picks = re.findall(r'name="(pick:[^"]+)"', dialog.text)
            self.assertEqual(picks, [f"pick:{KEY}|1"])
            written = self.client.post(f"/api/distrakt/backfill{query}",
                                       json={picks[0]: "1"})
        self.assertIn("Backfilled 1 finished season", written.text)
        records = asyncio.run(distrakt_store.month_records(
            self.user_id, distrakt_store.month_key(year, month),
            [distrakt_store.RecordKind.COMPLETED]))
        self.assertEqual([(r["season"], r["watched"]) for r in records], [(1, 10)])


class AddingTests(_NoServiceCase):
    """The add flows: a title found by search goes on the list, or onto a past
    month as finished — the title's own re-read (watch_history.refresh_title) has
    no service to read and returns at once."""

    SEASON = {"season": 2, "total": 8, "cadence": "Tue", "premiere": "7/1",
              "finale": "8/19", "started_airing": True, "finished_airing": False}

    def _added(self, path: str, body: dict):
        from app.providers import title_search
        from app.providers.base import Media, TitleFacts
        pick = title_search.Pick(title="Found Show", network="HBO", year=None,
                                 ids={"trakt": 77, "tmdb": 770}, seasons=[],
                                 named_season=None, media=Media.SHOW)
        outer, season, calendar = self.offline()
        with outer, season, calendar, \
                patch.object(title_search, "resolve_pick", AsyncMock(return_value=pick)), \
                patch("app.distrakt.live.title_facts", AsyncMock(return_value=TitleFacts("", "HBO"))), \
                patch("app.providers.trakt.detail.fetch_season_detail",
                      AsyncMock(return_value=dict(self.SEASON))):
            return self.client.post(path, json=body)

    def test_a_show_goes_on_the_list(self):
        year, month = self.current
        resp = self._added(f"/api/distrakt/add?year={year}&month={month}",
                           {"q": "found", "key": "show:tmdb:770", "season": 2})
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        listed = asyncio.run(distrakt_store.find_user_record(
            self.user_id, distrakt_store.record_key({"media": "show", "ids": {"tmdb": 770}}), 2))
        self.assertIsNotNone(listed)

    def test_a_past_month_is_filled_in_by_hand(self):
        year, month = self.past
        resp = self._added(f"/api/distrakt/add-completed?year={year}&month={month}",
                           {"q": "found", "key": "show:tmdb:770", "season": 2})
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        self.assertNotIn("Not configured", resp.text)


class TheRestHasNothingToDoAndSaysNothingWrongTests(_NoServiceCase):

    def test_the_settings_dialog_offers_no_reread_and_no_replace(self):
        page = self.client.get(f"/distrakt?year={self.current[0]}&month={self.current[1]}")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("Re-read my whole history", page.text)
        self.assertNotIn("/api/distrakt/history/replace", page.text)

    def test_a_rollover_seeds_nothing_from_a_service_it_does_not_have(self):
        from app.distrakt import rollover
        self.assertEqual(asyncio.run(rollover.history_records(
            self.user_id, self.settings(), set())), [])

    def test_the_watchlist_pass_writes_to_no_list(self):
        """With no service linked there is no list to keep, so the pass owes
        nothing and asks nobody."""
        self.list_one()
        self.assertEqual(asyncio.run(watchlist_writes.switched_on(self.user_id)), [])
        settings = AsyncMock(side_effect=AssertionError("a pass with no list asked who to ask"))
        with patch.object(viewer, "settings_for_user", settings):
            asyncio.run(watchlist_writes.run(self.user_id))
        self.assertIsNone(watchlist_writes.trouble(self.user_id, "trakt"))

    def test_the_tracker_rows_panel_opens(self):
        """A season pane on a row draws its ticks from the counting sources —
        the app's own history among them."""
        self.list_one()
        self.mark((1,), marks.NOW)

        async def describe(settings, media, source_id, season, *, cache_only=False, fresh=False):
            return {"title": "Listed Show", "overview": "Described.", "status": "airing",
                    "episodes": [{"number": n, "title": f"Ep {n}"} for n in range(1, 4)]}

        with patch("app.providers.trakt.detail.fetch_details", describe):
            resp = self.client.get(f"/distrakt/fragments/details?key={KEY}&season=1")
        self.assertEqual(resp.status_code, 200, resp.text[:500])
        self.assertIn("Described.", resp.text)
        # The marked episode ticks, as text naming the app's own history — no
        # service's page to open, no service's mark.
        from app import chrome
        self.assertIn(f'<span class="ep-check svc-{LOCAL}"', resp.text)
        self.assertNotIn(f'<a class="ep-check svc-{LOCAL}', resp.text)
        self.assertIn(f"{chrome.PRODUCT_NAME} recorded this", unescape(resp.text))
