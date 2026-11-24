"""A finished season the tracker may not file stays on the list, SAYS WHY, and
offers the viewer two buttons — and nothing settles it by itself.

lifecycle.finish_of is the one decision: a season every episode of which is
watched files on the month the day it became whole names, where the tracker
holds that month. Where it does not — a finish years before the account began
tracking — or where no play dates the finish, the row stays and says so:
  - "Finished in <Month Year> — a month you don't track", with "Fill in that
    month" (backfill.fill, for a month that is over) and "Take it off my list";
  - "Finished — no date says when", with "Take it off my list" alone.
"Take it off my list" leaves no month record and no watchlist departure; "Fill
in that month" backfills the month, after which the season files there.

The account here has linked no service, so its marks are its history; the
season lookups answer ten episodes (MonthFragmentTestCase.offline).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from html import unescape

from app import db, distrakt as distrakt_store, providers
from app.distrakt import lifecycle, marks, watchlist_writes
from tests.distrakt.test_month_fragment import KEY
from tests.distrakt.test_without_a_service import _NoServiceCase

LOCAL = providers.LOCAL_HISTORY
SEPTEMBER_2022 = "2022-09"


def _evening(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, 20, tzinfo=timezone.utc).timestamp())


class _UnfiledCase(_NoServiceCase):

    def setUp(self):
        super().setUp()
        self.list_one()
        self.month(*self.current)

    def watch_whole_season(self, when) -> None:
        self.mark(range(1, 11), when)

    def press(self, path: str, season: int = 1):
        year, month = self.current
        outer, lookup, calendar = self.offline()
        with outer, lookup, calendar:
            resp = self.client.post(f"{path}?year={year}&month={month}",
                                    json={"key": str(KEY), "season": season})
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        return unescape(resp.text)

    def listed(self) -> list[int]:
        return [int(rec["season"]) for rec in asyncio.run(
            distrakt_store.user_records(self.user_id))]

    def records_of_the_season(self) -> list[tuple[str, str]]:
        return [(row["month"], row["kind"]) for row in asyncio.run(db.fetch_all(
            "SELECT month, kind FROM distrakt_month_records WHERE user_id = ? "
            "AND match_id = '500' AND season = 1", (self.user_id,)))]

    def plays(self) -> int:
        return asyncio.run(db.fetch_one(
            "SELECT COUNT(*) AS n FROM watch_plays WHERE user_id = ? AND source = ?",
            (self.user_id, LOCAL)))["n"]


class AFinishInAMonthNeverTrackedTests(_UnfiledCase):

    def setUp(self):
        super().setUp()
        self.watch_whole_season(marks.At(_evening(2022, 9, 15)))

    def test_the_row_stays_and_says_why_with_both_buttons(self):
        html = unescape(self.month(*self.current).html)
        self.assertIn("Listed Show", html)
        self.assertIn("Finished in September 2022 — a month you don't track", html)
        self.assertIn(">Fill in that month<", html)
        self.assertIn(">Take it off my list<", html)
        self.assertIn('hx-post="/api/distrakt/fill-month', html)
        self.assertIn('hx-post="/api/distrakt/take-off', html)
        self.assertEqual(self.listed(), [1])
        self.assertEqual(self.records_of_the_season(), [])

    def test_nothing_settles_it_by_itself(self):
        for _ in range(2):
            self.month(*self.current)
        self.assertEqual(self.listed(), [1])
        self.assertFalse(asyncio.run(distrakt_store.month_is_tracked(self.user_id,
                                                                     SEPTEMBER_2022)))

    def test_take_it_off_leaves_no_record_and_the_plays(self):
        said = self.press("/api/distrakt/take-off")
        self.assertIn("Taken off your list.", said)
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.records_of_the_season(), [])
        self.assertEqual(self.plays(), 10)
        self.assertFalse(asyncio.run(distrakt_store.month_is_tracked(self.user_id,
                                                                     SEPTEMBER_2022)))

    def test_take_it_off_is_no_departure_at_the_services(self):
        """The watchlist hook answers a ✕ or an abandon; a finish leaving the
        tracker is neither, so nothing is expected of the services."""
        self.press("/api/distrakt/take-off")
        self.assertFalse(watchlist_writes._departures.get(self.user_id))

    def test_fill_in_that_month_files_the_season_there(self):
        said = self.press("/api/distrakt/fill-month")
        self.assertIn("September 2022: Backfilled 1 finished season.", said)
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.records_of_the_season(), [(SEPTEMBER_2022, "completed")])
        doc = asyncio.run(distrakt_store.load_month(self.user_id, SEPTEMBER_2022))
        self.assertTrue(doc["closed"])
        self.assertEqual(self.plays(), 10)


class AFinishNoPlayDatesTests(_UnfiledCase):

    def setUp(self):
        super().setUp()
        self.watch_whole_season(marks.UNKNOWN)

    def test_the_row_says_so_and_offers_only_taking_it_off(self):
        html = unescape(self.month(*self.current).html)
        self.assertIn("Finished — no date says when", html)
        self.assertIn(">Take it off my list<", html)
        self.assertNotIn(">Fill in that month<", html)

    def test_fill_in_that_month_is_refused_and_writes_nothing(self):
        said = self.press("/api/distrakt/fill-month")
        self.assertIn("isn't waiting on your list", said)
        self.assertEqual(self.listed(), [1])

    def test_take_it_off_takes_it_off(self):
        self.press("/api/distrakt/take-off")
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.records_of_the_season(), [])


class ASeasonStillUnderWayTests(_UnfiledCase):

    def test_neither_button_acts_on_it(self):
        self.mark(range(1, 4), marks.At(_evening(2022, 9, 15)))
        self.assertNotIn("Finished", unescape(self.month(*self.current).html))
        for path in ("/api/distrakt/take-off", "/api/distrakt/fill-month"):
            with self.subTest(path):
                self.assertIn("isn't waiting on your list", self.press(path))
                self.assertEqual(self.listed(), [1])


class AFinishInATrackedMonthTests(_UnfiledCase):

    def test_it_still_files_there_with_nothing_to_say(self):
        year, month = self.past
        past = distrakt_store.month_key(year, month)
        asyncio.run(distrakt_store.save_month(self.user_id, distrakt_store.new_month_doc(past)))
        self.watch_whole_season(marks.At(_evening(year, month, 10)))
        html = unescape(self.month(*self.current).html)
        self.assertNotIn("Finished in", html)
        self.assertNotIn("Take it off my list", html)
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.records_of_the_season(), [(past, "completed")])


class TheDecisionTests(_UnfiledCase):
    """finish_of, pure: the row, the history's day, the tracked months."""

    ROW = {"media": "show", "match_source": "tmdb", "match_id": "500", "season": 1,
           "watched": 10, "total": 10}

    def test_each_answer(self):
        on = {(str(KEY), 1): "2022-09-15"}
        self.assertIsNone(lifecycle.finish_of({**self.ROW, "watched": 9}, on, set()))
        self.assertEqual(lifecycle.finish_of(self.ROW, on, {"2022-09"}),
                         lifecycle.Finish("2022-09", True))
        self.assertEqual(lifecycle.finish_of(self.ROW, on, set()),
                         lifecycle.Finish("2022-09", False))
        self.assertEqual(lifecycle.finish_of(self.ROW, {}, {"2022-09"}),
                         lifecycle.Finish("", False))

    def test_the_sentences(self):
        self.assertEqual(lifecycle.unfiled_sentence(lifecycle.Finish("2022-09", False)),
                         "Finished in September 2022 — a month you don't track")
        self.assertEqual(lifecycle.unfiled_sentence(lifecycle.Finish("", False)),
                         "Finished — no date says when")
