"""Backfilling ONE past month from the stored watch history.

The rules under test are the tracker's own: a season is the month's when it
became whole in it (watch_history.season_completed_map) and every episode is
watched by the count the tracker settles on; a later run watched right through
in the month is offered as a re-watch; a film watched in it is offered; what the
month already records exactly is counted, never offered. The plays are stored
through the app's own writer, the season totals answered at Trakt's detail
boundary, and the survey, the decision and the writes are all real.
"""
from __future__ import annotations

import asyncio
import unittest
from zoneinfo import ZoneInfo
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.responses import Response
from fastapi.testclient import TestClient

from app import auth, db, distrakt
from app.distrakt import backfill, watch_history
from app.metadata import descriptions, plays as stored_plays
from app.providers import title_search
from app.calendar import state as calendar_state
from app.providers.base import ItemKey, Media, PlayCounts
from app.config import Settings
from tests.support import save_settings, settling
from app.main import app
from tests.support import ORIGIN, mark_swept, migrated_db, store_film_play, tracker_month

# The two credential flags the tracker's source selection reads, and the
# catalogue pair a season lookup asks: a fake settings object answers all of
# them, so which service describes a season stays decided by the title's ids.
SETTINGS = SimpleNamespace(configured=True, timezone="UTC",
                           trakt_configured=True, simkl_configured=False, tmdb_account_configured=False,
                           trakt_catalogue_configured=True,
                           simkl_catalogue_configured=True,
                           tmdb_configured=False)


async def _make_user(username: str) -> int:
    now = db.now()
    result = await db.execute(
        "INSERT INTO users (username, is_admin, calendar_approved, distrakt_approved, "
        "created_at, updated_at) VALUES (?, 1, 1, 1, ?, ?)",
        (username, now, now),
    )
    return result.lastrowid


async def _plays(user_id: int, trakt_id: int, plays, title: str = "Show") -> str:
    """Trakt's log of one show: plays as [(season, episode, instant)], every
    play its own, the show registered by its Trakt id and TMDB id 900 + it,
    and named by the title given. Returns the show's key."""
    key = f"show:tmdb:{900 + trakt_id}"
    ids = {"tmdb": 900 + trakt_id, "trakt": trakt_id}
    await stored_plays.upsert(user_id, "trakt", [
        stored_plays.Play(f"{trakt_id}:{index}", "show", watch_history.watched_at_epoch(when),
                          ids=ids, own_id=str(trakt_id), season=season, number=number,
                          title_key=key)
        for index, (season, number, when) in enumerate(plays)], news=False)
    await db.transaction(lambda conn: descriptions.seed_words(
        conn, "show", ids, title=title, year=None, now=db.now()))
    await mark_swept(user_id, "trakt")
    return key


def _season(*days: str, season: int = 1, start: int = 1):
    """One run through a season: the first episode on the first day, the next
    on the second, and so on."""
    return [(season, start + index, f"{day}T20:00:00Z") for index, day in enumerate(days)]


class BackfillTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        migrated_db("backfill")
        self.user_id = await _make_user("tracker")
        self.totals: dict[tuple[int, int], int] = {}

    async def asyncTearDown(self):
        db.close_thread_connection()

    def _described(self):
        async def fake_season(settings, trakt_id, season, fresh=False, client=None):
            return {"total": self.totals.get((int(trakt_id), int(season)), 0)}
        return patch("app.providers.trakt.detail.fetch_season_detail", side_effect=fake_season)

    async def _survey(self, month: str, settings=SETTINGS) -> backfill.Survey:
        with self._described():
            return await backfill.survey(self.user_id, settings, month)

    async def _apply(self, month: str, chosen) -> backfill.Applied:
        with self._described():
            return await backfill.apply(self.user_id, SETTINGS, month, chosen)

    @staticmethod
    def _rows(found: backfill.Survey):
        return [(offer.title, offer.season, offer.standing, offer.rewatch, offer.ticked)
                for offer in found.offers]


NEW, REPLACES = backfill.Standing.NEW, backfill.Standing.REPLACES


class WhatAMonthIsOfferedTests(BackfillTestCase):
    """The decision, from stored plays alone."""

    async def test_a_season_is_the_month_it_became_whole_in(self):
        await _plays(self.user_id, 101, _season("2026-02-27", "2026-03-02", "2026-03-14"),
                     title="Finished In March")
        self.totals[(101, 1)] = 3
        march = await self._survey("2026-03")
        self.assertEqual(self._rows(march), [("Finished In March", 1, NEW, None, True)])
        record = march.offers[0].record
        # A frozen month's counts are never recomputed, so they have to be right now.
        self.assertEqual((record["kind"], record["watched"], record["total"], record["added_by"]),
                         (distrakt.RecordKind.COMPLETED, 3, 3, distrakt.ADDED_BY_HISTORY))
        self.assertEqual((await self._survey("2026-02")).offers, [])

    async def test_an_unfinished_season_belongs_to_no_month(self):
        await _plays(self.user_id, 102, _season("2026-03-01", "2026-03-14"))
        self.totals[(102, 1)] = 8
        self.assertEqual((await self._survey("2026-03")).offers, [])

    async def test_a_season_with_no_total_is_finished_nowhere(self):
        """A lookup that failed reads as no total, and nothing is guessed."""
        await _plays(self.user_id, 103, _season("2026-03-01"))
        self.assertEqual((await self._survey("2026-03")).offers, [])

    async def test_an_episode_watched_again_later_does_not_move_the_season(self):
        """Measured on a real account: an episode watched again months later
        filed a season finished in February under the replay's month. The day it
        became whole decides, and the replay — one episode — is no whole run."""
        await _plays(self.user_id, 110, [*_season("2026-01-20", "2026-01-21", "2026-02-02"),
                                         (1, 2, "2026-05-05T21:00:00Z")], title="Watched Again")
        self.totals[(110, 1)] = 3
        self.assertEqual([offer.title for offer in (await self._survey("2026-02")).offers],
                         ["Watched Again"])
        self.assertEqual((await self._survey("2026-05")).offers, [])

    async def test_a_season_watched_right_through_again_is_a_rewatch_unticked(self):
        await _plays(self.user_id, 111, [*_season("2026-01-01", "2026-01-02"),
                                         *_season("2026-04-10", "2026-04-11")], title="Twice")
        self.totals[(111, 1)] = 2
        self.assertEqual(self._rows(await self._survey("2026-04")),
                         [("Twice", 1, NEW, 2, False)])
        self.assertEqual(self._rows(await self._survey("2026-01")),
                         [("Twice", 1, NEW, None, True)])

    async def test_two_runs_ending_in_one_month_are_one_record(self):
        await _plays(self.user_id, 112, [*_season("2026-03-01", "2026-03-02"),
                                         *_season("2026-03-20", "2026-03-21"),
                                         *_season("2026-06-01", "2026-06-02"),
                                         *_season("2026-06-20", "2026-06-21")], title="Busy")
        self.totals[(112, 1)] = 2
        # The month it first became whole: once, as completed — not a re-watch too.
        self.assertEqual(self._rows(await self._survey("2026-03")), [("Busy", 1, NEW, None, True)])
        # Two re-watches in one later month: one record, named by the last run.
        self.assertEqual(self._rows(await self._survey("2026-06")), [("Busy", 1, NEW, 4, False)])

    async def test_a_first_viewing_split_by_a_replay_raises_no_rewatch(self):
        """E1, E2, E1 again, E3: the run that follows the replay holds part of
        the season, so it finishes nothing; the season became whole once."""
        await _plays(self.user_id, 113, [(1, 1, "2026-05-01T20:00:00Z"),
                                         (1, 2, "2026-05-02T20:00:00Z"),
                                         (1, 1, "2026-05-10T20:00:00Z"),
                                         (1, 3, "2026-05-11T20:00:00Z")], title="Split")
        self.totals[(113, 1)] = 3
        self.assertEqual(self._rows(await self._survey("2026-05")), [("Split", 1, NEW, None, True)])

    async def test_the_survey_and_the_tracker_agree_on_the_month(self):
        """A season finished at 23:30 in New York on 31 January is January's for
        that viewer — the tracker's finish day, in their zone — though the instant
        is February's in UTC."""
        settings = SimpleNamespace(**{**vars(SETTINGS), "timezone": "America/New_York"})
        key = await _plays(self.user_id, 114, [(1, 1, "2026-01-30T20:00:00Z"),
                                               (1, 2, "2026-02-01T04:30:00Z")], title="Late")
        self.totals[(114, 1)] = 2
        january = await self._survey("2026-01", settings)
        february = await self._survey("2026-02", settings)
        state = await watch_history.load_state(self.user_id, [watch_history.Wanted(key, {})])
        tracker = watch_history.season_completed_map(state, ZoneInfo("America/New_York"))
        self.assertEqual(tracker[(key, 1)][:7], "2026-01")
        self.assertEqual([offer.title for offer in january.offers], ["Late"])
        self.assertEqual(february.offers, [])

    async def test_a_film_watched_in_the_month_is_offered(self):
        await store_film_play(self.user_id, "movie:tmdb:50", "2026-02-14T00:00:00Z",
                              ids={"trakt": 50}, title="A Film", year=2026)
        await store_film_play(self.user_id, "movie:tmdb:51", "2025-11-01T00:00:00Z",
                              ids={"trakt": 51}, title="Out Of Month", year=2025)
        found = await self._survey("2026-02")
        self.assertEqual(self._rows(found), [("A Film (2026)", None, NEW, None, True)])
        self.assertEqual(found.offers[0].ref, "movie:tmdb:50")

    async def test_two_surveys_of_one_history_are_one_offer(self):
        await _plays(self.user_id, 115, _season("2026-03-01", "2026-03-02"))
        self.totals[(115, 1)] = 2
        self.assertEqual(await self._survey("2026-03"), await self._survey("2026-03"))

    async def test_a_source_whose_first_read_is_running_is_said_and_offers_nothing(self):
        """Its plays are part of a history: the month is not judged from them,
        and nothing at all is offered until the read has finished."""
        await _plays(self.user_id, 116, _season("2026-03-01"))
        self.totals[(116, 1)] = 1
        await db.run(lambda conn: auth.insert_linked_identity(
            conn, user_id=self.user_id, provider="trakt", provider_user_id="account",
            access_token="user-token"))
        self.assertEqual(len((await self._survey("2026-03")).offers), 1)
        await db.execute("UPDATE watch_sweeps SET completed_at = NULL WHERE user_id = ?",
                         (self.user_id,))
        survey = await self._survey("2026-03")
        self.assertEqual((survey.reading, survey.held, survey.offers), (["Trakt"], True, []))

    async def test_no_service_is_asked_for_a_history(self):
        """Every play is stored; the survey reads them and calls nothing for one."""
        await _plays(self.user_id, 117, _season("2026-03-01"))
        self.totals[(117, 1)] = 1
        refused = AssertionError("a history was fetched")
        with patch("app.providers.trakt.sync.fetch_history", side_effect=refused), \
             patch("app.providers.trakt.sync.fetch_play_counts", side_effect=refused), \
             patch("app.providers.trakt.history.pass_history", side_effect=refused):
            self.assertEqual(len((await self._survey("2026-03")).offers), 1)


class AgainstWhatTheMonthHoldsTests(BackfillTestCase):
    """New, Replaces and identical, against the month's own records."""

    async def _held(self, trakt_id: int, watched: int, total: int, *, title="Held"):
        await distrakt.add_month_record(self.user_id, "2026-03", {
            "ids": {"trakt": trakt_id, "tmdb": 900 + trakt_id}, "season": 1, "title": title,
            "kind": distrakt.RecordKind.COMPLETED, "watched": watched, "total": total})

    async def test_a_record_at_the_same_address_is_replaced_and_starts_unticked(self):
        """An overwrite can undo a correction made by hand, so it takes a tick."""
        await _plays(self.user_id, 201, _season("2026-03-01", "2026-03-02", "2026-03-03"),
                     title="Stale")
        self.totals[(201, 1)] = 3
        await self._held(201, 1, 3, title="Stale")
        self.assertEqual(self._rows(await self._survey("2026-03")),
                         [("Stale", 1, REPLACES, None, False)])

    async def test_a_record_the_month_already_holds_exactly_is_counted_not_offered(self):
        await _plays(self.user_id, 202, _season("2026-03-01", "2026-03-02"), title="Same")
        self.totals[(202, 1)] = 2
        await self._held(202, 2, 2, title="Same")
        found = await self._survey("2026-03")
        self.assertEqual(found.offers, [])
        self.assertEqual(found.identical, ["show:tmdb:1102|1"])

    async def test_another_kind_of_record_of_the_season_is_left_beside_it(self):
        """A month's records are addressed by kind too: a premiere of the same
        season is not what a completion would write over."""
        await _plays(self.user_id, 203, _season("2026-03-01"), title="Premiered")
        self.totals[(203, 1)] = 1
        await distrakt.add_month_record(self.user_id, "2026-03", {
            "ids": {"trakt": 203, "tmdb": 1103}, "season": 1, "title": "Premiered",
            "kind": distrakt.RecordKind.SERIES_PREMIERE})
        self.assertEqual(self._rows(await self._survey("2026-03")),
                         [("Premiered", 1, NEW, None, True)])

    async def test_a_closed_months_film_list_decides_its_films(self):
        await store_film_play(self.user_id, "movie:tmdb:71", "2026-03-14T00:00:00Z",
                              ids={"trakt": 71}, title="Seen It", year=2026)
        await distrakt.set_month_closed(self.user_id, "2026-03")
        [film] = (await self._survey("2026-03")).offers
        await distrakt.add_month_movie(self.user_id, "2026-03", film.record)
        found = await self._survey("2026-03")
        self.assertEqual((found.offers, found.identical), ([], ["movie:tmdb:71"]))
        await distrakt.add_month_movie(self.user_id, "2026-03",
                                       {**film.record, "watched_at": "2026-03-01T00:00:00Z"})
        self.assertEqual(self._rows(await self._survey("2026-03")),
                         [("Seen It (2026)", None, REPLACES, None, False)])


class ThePressTests(BackfillTestCase):
    """What a press writes, from a fresh survey and the ticked addresses alone."""

    async def test_it_writes_what_was_ticked_and_closes_the_month(self):
        await _plays(self.user_id, 301, _season("2026-02-01", "2026-02-10"), title="Feb Show")
        await _plays(self.user_id, 302, _season("2026-02-03"), title="Unticked")
        self.totals.update({(301, 1): 2, (302, 1): 1})
        applied = await self._apply("2026-02", ["show:tmdb:1201|1"])
        self.assertEqual(applied, backfill.Applied(1, 0, 0, 0))
        doc = await distrakt.load_month(self.user_id, "2026-02")
        self.assertTrue(doc["closed"])
        self.assertEqual([(s["title"], s["kind"]) for s in doc["shows"]],
                         [("Feb Show", distrakt.RecordKind.COMPLETED)])

    async def test_an_address_the_history_no_longer_holds_is_skipped_and_counted(self):
        await _plays(self.user_id, 303, _season("2026-02-01"), title="Kept")
        self.totals[(303, 1)] = 1
        applied = await self._apply("2026-02", ["show:tmdb:1203|1", "show:tmdb:4040|1",
                                                "movie:tmdb:404"])
        self.assertEqual(applied, backfill.Applied(1, 0, 2, 0))

    async def test_a_press_whose_every_address_has_gone_touches_no_month(self):
        applied = await self._apply("2026-02", ["show:tmdb:4040|1"])
        self.assertEqual(applied, backfill.Applied(0, 0, 1, 0))
        self.assertIsNone(await distrakt.load_month(self.user_id, "2026-02"))

    async def test_pressing_twice_writes_once_and_says_so(self):
        await _plays(self.user_id, 304, _season("2026-02-01"))
        self.totals[(304, 1)] = 1
        await self._apply("2026-02", ["show:tmdb:1204|1"])
        self.assertEqual(await self._apply("2026-02", ["show:tmdb:1204|1"]),
                         backfill.Applied(0, 0, 0, 1))
        self.assertEqual(len((await distrakt.load_month(self.user_id, "2026-02"))["shows"]), 1)

    async def test_a_record_kept_by_hand_stays_and_one_at_its_address_is_overwritten(self):
        await distrakt.add_month_record(self.user_id, "2026-02", {
            "ids": {"trakt": 998, "tmdb": 998}, "season": 1, "title": "Kept By Hand",
            "kind": distrakt.RecordKind.SERIES_PREMIERE})
        await distrakt.add_month_record(self.user_id, "2026-02", {
            "ids": {"trakt": 305, "tmdb": 1205}, "season": 1, "title": "Stale Counts",
            "kind": distrakt.RecordKind.COMPLETED, "watched": 1, "total": 3})
        await _plays(self.user_id, 305, _season("2026-02-01", "2026-02-05", "2026-02-10"),
                     title="Stale Counts")
        self.totals[(305, 1)] = 3
        await self._apply("2026-02", ["show:tmdb:1205|1"])
        doc = await distrakt.load_month(self.user_id, "2026-02")
        self.assertEqual(sorted(s["title"] for s in doc["shows"]), ["Kept By Hand", "Stale Counts"])
        stale = next(s for s in doc["shows"] if s["title"] == "Stale Counts")
        self.assertEqual((stale["watched"], stale["total"]), (3, 3))

    async def test_a_backfill_writes_no_plays(self):
        """A film it files is already a play; the month's list is written from them."""
        await store_film_play(self.user_id, "movie:tmdb:50", "2026-02-14T00:00:00Z",
                              ids={"trakt": 50}, title="A Film", year=2026)
        await _plays(self.user_id, 306, _season("2026-02-10"))
        self.totals[(306, 1)] = 1
        before = await db.fetch_value("SELECT COUNT(*) FROM watch_plays")
        applied = await self._apply("2026-02", ["show:tmdb:1206|1", "movie:tmdb:50"])
        self.assertEqual(applied, backfill.Applied(1, 1, 0, 0))
        doc = await distrakt.load_month(self.user_id, "2026-02")
        self.assertEqual([m["title"] for m in doc["movies"]], ["A Film"])
        self.assertEqual(await db.fetch_value("SELECT COUNT(*) FROM watch_plays"), before)

    async def test_a_month_emptied_by_hand_can_be_filled_again(self):
        await _plays(self.user_id, 307, _season("2026-01-10"), title="January Show")
        self.totals[(307, 1)] = 1
        await self._apply("2026-01", ["show:tmdb:1207|1"])
        await distrakt.remove_season_everywhere(self.user_id, ItemKey("show", "tmdb", "1207"), 1)
        self.assertEqual(self._rows(await self._survey("2026-01")),
                         [("January Show", 1, NEW, None, True)])


class ManualCompletedRouteTests(unittest.TestCase):
    """The escape hatch: recording a finished season into a past month by hand,
    for what watch history cannot know — a season watched somewhere that never
    reached Trakt, or a play logged against the wrong date."""
    def setUp(self):
        migrated_db("backfill-route")
        save_settings(Settings(trakt_client_id="id", trakt_access_token="tok"))
        self.client = TestClient(settling(app), base_url=ORIGIN, headers={"Origin": ORIGIN})
        self.user_id = asyncio.run(_make_user("tracker"))
        asyncio.run(db.run(lambda conn: auth.insert_linked_identity(
            conn, user_id=self.user_id, provider="trakt", provider_user_id=7,
            access_token="user-token")))
        session = asyncio.run(auth.create_session(self.user_id, replacing=None))
        self.client.cookies.set(auth.COOKIE_NAME_SECURE, session)

    def tearDown(self):
        self.client.close()
        db.close_thread_connection()

    def _picked(self, ids=None, title="Watched Elsewhere", network="Net"):
        """The add NAMES a search result now — the query it came from and its
        place in the answer — and reads the title back out of the cached search
        itself. What these tests are about is what the route WRITES, so the pick
        is stood in for rather than two caches seeded; the resolution has its own
        coverage in tests/distrakt/test_search_routes.py."""
        return patch.object(title_search, "resolve_pick", AsyncMock(
            return_value=title_search.Pick(
                title=title, network=network, year=None,
                ids=dict(ids or {"trakt": 321, "tmdb": 4321, "slug": "elsewhere"}),
                seasons=[], named_season=None, media=Media.SHOW)))

    def _add(self, year, month, season=1, total=6):
        async def fake_season(settings, trakt_id, season_no, fresh=False, client=None):
            return {"total": total, "cadence": "Mon", "premiere": "3/1", "finale": "4/5",
                    "started_airing": True, "finished_airing": True}

        with patch("app.providers.trakt.detail.fetch_season_detail", side_effect=fake_season), \
             self._picked(), \
             patch("app.distrakt.routes._month_answer",
                   new=AsyncMock(return_value=Response(status_code=200))):
            return self.client.post(
                f"/api/distrakt/add-completed?year={year}&month={month}",
                json={"q": "elsewhere", "i": 0, "season": season})

    def test_it_records_the_season_as_finished_and_closes_the_month(self):
        resp = self._add(2026, 3)
        self.assertEqual(resp.status_code, 200, resp.text)
        doc = asyncio.run(distrakt.load_month(self.user_id, "2026-03"))
        self.assertTrue(doc["closed"])
        row = doc["shows"][0]
        self.assertEqual((row["kind"], row["watched"], row["total"]),
                         (distrakt.RecordKind.COMPLETED, 6, 6))
        self.assertEqual(row["added_by"], distrakt.ADDED_BY_MANUAL)

    def test_the_episode_total_comes_from_trakt_not_the_caller(self):
        """A frozen month's counts are never recomputed, so a wrong total is
        wrong forever and reaches the ranker import as a wrong episode count."""
        async def fake_season(settings, trakt_id, season_no, fresh=False, client=None):
            return {"total": 10}

        with patch("app.providers.trakt.detail.fetch_season_detail", side_effect=fake_season), \
             self._picked({"trakt": 321, "tmdb": 4321}, title="T"), \
             patch("app.distrakt.routes._month_answer",
                   new=AsyncMock(return_value=Response(status_code=200))):
            self.client.post("/api/distrakt/add-completed?year=2026&month=3",
                             json={"q": "t", "i": 0, "season": 1,
                                   "watched": 999, "total": 999})
        doc = asyncio.run(distrakt.load_month(self.user_id, "2026-03"))
        self.assertEqual((doc["shows"][0]["watched"], doc["shows"][0]["total"]), (10, 10))

    def test_it_works_on_a_month_that_was_never_tracked_at_all(self):
        """The no-backfill guard stops month-NAV inventing history; a person
        saying "January had this in it" is the case it never meant to cover."""
        resp = self._add(2026, 1)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("2026-01", asyncio.run(distrakt.list_months(self.user_id)))

    def test_the_current_month_is_refused(self):
        """Refused by being DRAWN, like everything else this page declines: a
        non-200 is never swapped, so a status code would be a button that
        silently did nothing."""
        today = date.today()
        resp = self._add(today.year, today.month)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("past month", resp.text)

    def test_a_season_trakt_has_no_episodes_for_is_refused(self):
        """Recording 0/0 as finished would import as a show with no episodes."""
        resp = self._add(2026, 3, total=0)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("cannot be recorded as finished", resp.text)
        self.assertEqual(asyncio.run(distrakt.load_month(self.user_id, "2026-03")), None)


class CorrectingAFrozenMonthTests(unittest.TestCase):
    """Taking a row off a month that has already closed.

    The sweep cannot be perfect: watch one episode of a season you finished
    years ago and its last-watched date moves to this month, so it reads as
    finished now. That row does not belong on the month, and a frozen month with
    no way to correct it would be a permanent wrong answer feeding the ranker.
    """
    def setUp(self):
        migrated_db("backfill-frozen")
        save_settings(Settings(trakt_client_id="id", trakt_access_token="tok"))
        self.client = TestClient(settling(app), base_url=ORIGIN, headers={"Origin": ORIGIN})
        self.user_id = asyncio.run(_make_user("tracker"))
        asyncio.run(db.run(lambda conn: auth.insert_linked_identity(
            conn, user_id=self.user_id, provider="trakt", provider_user_id=7,
            access_token="user-token")))
        session = asyncio.run(auth.create_session(self.user_id, replacing=None))
        self.client.cookies.set(auth.COOKIE_NAME_SECURE, session)
        self._freeze_march_with(added_by=distrakt.ADDED_BY_HISTORY)

    def tearDown(self):
        self.client.close()
        db.close_thread_connection()

    def _freeze_march_with(self, added_by):
        asyncio.run(distrakt.add_month_record(self.user_id, "2026-03", {
            "ids": {"trakt": 601, "tmdb": 601, "slug": "slug-601"},
            "season": 1, "title": "Rewatched One Episode",
            "network": "Net", "media": "show", "watched": 10, "total": 10,
            "kind": distrakt.RecordKind.COMPLETED, "added_by": added_by,
        }))
        doc = asyncio.run(distrakt.load_month(self.user_id, "2026-03"))
        doc["closed"] = True
        asyncio.run(distrakt.save_month(self.user_id, doc))

    def _remove(self):
        with patch("app.distrakt.routes._month_answer",
                   new=AsyncMock(return_value=Response(status_code=200))):
            return self.client.post("/api/distrakt/remove?year=2026&month=3",
                                    json={"key": "show:tmdb:601", "season": 1})

    def test_a_row_can_be_taken_off_a_closed_month(self):
        resp = self._remove()
        self.assertEqual(resp.status_code, 200, resp.text)
        doc = asyncio.run(distrakt.load_month(self.user_id, "2026-03"))
        self.assertEqual(doc["shows"], [])

    def test_it_takes_the_row_off_THAT_month_and_no_other(self):
        """MEASURED ON A LIVE ACCOUNT, and the reason this test exists. A month
        rebuilt from watch history was correct, untouched, and six records long;
        tidying wrongly-dated copies of those same seasons off a DIFFERENT month
        took it down to one. Every ✕ was deleting the season from every month at
        once, so cleaning up one month destroyed another's record of it.

        A season on a past month is a statement about what happened that month.
        Two months holding the same season are two separate statements, and
        withdrawing one says nothing about the other."""
        elsewhere = "2026-02"
        asyncio.run(distrakt.add_month_record(self.user_id, elsewhere, {
            "ids": {"trakt": 601, "tmdb": 601, "slug": "slug-601"},
            "season": 1, "title": "Rewatched One Episode", "network": "Net",
            "media": "show", "watched": 10, "total": 10,
            "kind": distrakt.RecordKind.COMPLETED,
        }))
        asyncio.run(distrakt.set_month_closed(self.user_id, elsewhere))

        self._remove()  # March

        kept = asyncio.run(distrakt.load_month(self.user_id, elsewhere))
        self.assertEqual([s["title"] for s in kept["shows"]], ["Rewatched One Episode"],
                         "tidying one month deleted another month's record")
        self.assertEqual(
            asyncio.run(distrakt.load_month(self.user_id, "2026-03"))["shows"], [])

    def test_it_leaves_the_viewers_own_list_alone(self):
        """What somebody is part-way through is a fact about them and about no
        month at all, so a past month's record going says nothing about it."""
        asyncio.run(distrakt.add_user_record(self.user_id, {
            "ids": {"trakt": 601, "tmdb": 601, "slug": "slug-601"},
            "season": 1, "title": "Rewatched One Episode", "network": "Net",
            "media": "show", "watched": 3, "total": 10,
            "kind": distrakt.RecordKind.KEEPUP,
        }))
        self._remove()
        self.assertIsNotNone(asyncio.run(distrakt.find_user_record(
            self.user_id, ItemKey("show", "tmdb", "601"), 1)))

    def test_the_month_stays_closed(self):
        """Correcting what a month records must not reopen it to bucketing."""
        self._remove()
        doc = asyncio.run(distrakt.load_month(self.user_id, "2026-03"))
        self.assertTrue(doc["closed"])

    def test_it_never_touches_the_calendar(self):
        """A season finished years ago is not something to start hiding from
        today's calendar — even for a row the calendar itself put there.

        NOW STRUCTURALLY TRUE RATHER THAN A RULE THIS PATH KEEPS: nothing in the
        tracker writes a turn-away mark any more. The assertion is kept because
        what it protects is the OUTCOME, and a future change that reintroduced a
        write would have to pass it."""
        for added_by in (distrakt.ADDED_BY_HISTORY, distrakt.ADDED_BY_CALENDAR, ""):
            with self.subTest(added_by=added_by):
                asyncio.run(db.execute("DELETE FROM distrakt_months WHERE user_id = ?",
                                       (self.user_id,)))
                asyncio.run(db.execute(
                    "DELETE FROM distrakt_month_records WHERE user_id = ?",
                    (self.user_id,)))
                self._freeze_march_with(added_by=added_by)
                self._remove()
                self.assertEqual(
                    asyncio.run(calendar_state.not_watching_ids(self.user_id)), set())


class FilmsAreVisibleTests(unittest.TestCase):
    """Films reaching the month PAYLOAD, which is what puts them on the page.

    They were being swept, recorded, counted, snapshotted onto the month and
    imported into Rankings while appearing nowhere on the tracker except buried
    inside the POST 2 copy text — which reads exactly like them not being there.
    """
    def setUp(self):
        migrated_db("backfill-visible")
        save_settings(Settings(trakt_client_id="id", trakt_access_token="tok"))
        self.client = TestClient(settling(app), base_url=ORIGIN, headers={"Origin": ORIGIN})
        self.user_id = asyncio.run(_make_user("tracker"))
        asyncio.run(db.run(lambda conn: auth.insert_linked_identity(
            conn, user_id=self.user_id, provider="trakt", provider_user_id=7,
            access_token="user-token")))
        session = asyncio.run(auth.create_session(self.user_id, replacing=None))
        self.client.cookies.set(auth.COOKIE_NAME_SECURE, session)

    def tearDown(self):
        self.client.close()
        db.close_thread_connection()

    def _freeze_january_with_a_film(self):
        asyncio.run(distrakt.add_month_record(self.user_id, "2026-01", {
            "ids": {"trakt": 801, "tmdb": 801, "slug": "jan"}, "season": 1,
            "title": "Jan Show", "kind": distrakt.RecordKind.COMPLETED,
            "watched": 4, "total": 4}))
        doc = asyncio.run(distrakt.load_month(self.user_id, "2026-01"))
        doc["closed"] = True
        doc["movies"] = [{"title": "The Sixth Sense", "year": 1999,
                          "watched_at": "2026-01-10T00:00:00Z"}]
        asyncio.run(distrakt.save_month(self.user_id, doc))

    def test_a_frozen_month_hands_its_films_to_the_page(self):
        self._freeze_january_with_a_film()
        body = tracker_month(self.user_id, 2026, 1)
        self.assertEqual([m["title"] for m in body["movies"]], ["The Sixth Sense"])

    def test_a_month_with_nothing_still_answers_with_an_empty_list(self):
        """The page reads this key unconditionally; a missing one is a crash.

        An empty month has no stored snapshot, so the route builds it LIVE, and
        that path reaches Trakt four separate ways: the month's premieres, recent
        watch progress, the last-activities gate, and the history sweep behind
        it. Every one of them needs patching. Unpatched they went to the real
        Trakt, which 401s, and the transport swallows a 401 — so the empty list
        this asserts on arrived for entirely the wrong reason, and only on a
        machine with a network.
        """
        async def no_premieres(*args, **kwargs):
            return [], None

        async def no_events(settings, start_at=None, limit=100, max_pages=50):
            return []

        with patch("app.calendar.cache.read_month", side_effect=no_premieres), \
             patch("app.providers.trakt.sync.fetch_watched_progress", return_value=[]), \
             patch("app.providers.trakt.sync.fetch_last_activities", return_value={}), \
             patch("app.providers.trakt.sync.fetch_history", side_effect=no_events), \
             patch("app.providers.trakt.sync.fetch_play_counts",
                   return_value=PlayCounts({}, False)):
            body = tracker_month(self.user_id, 2020, 5)
        self.assertEqual(body["movies"], [])


class AddingAFilmByHandTests(unittest.TestCase):
    """Recording a film the sweep could not know about."""
    def setUp(self):
        migrated_db("backfill-addfilm")
        save_settings(Settings(trakt_client_id="id", trakt_access_token="tok"))
        self.client = TestClient(settling(app), base_url=ORIGIN, headers={"Origin": ORIGIN})
        self.user_id = asyncio.run(_make_user("tracker"))
        asyncio.run(db.run(lambda conn: auth.insert_linked_identity(
            conn, user_id=self.user_id, provider="trakt", provider_user_id=7,
            access_token="user-token")))
        session = asyncio.run(auth.create_session(self.user_id, replacing=None))
        self.client.cookies.set(auth.COOKIE_NAME_SECURE, session)

    def tearDown(self):
        self.client.close()
        db.close_thread_connection()

    def _add(self, watched_on, trakt_id=900, title="Hand Added"):
        """The film NAMES a search result — the query and its place in the answer
        — and the route reads the ids, the title and the year back out of that
        search. The pick is stood in for here because what these are about is
        where the play lands; the resolution has its own coverage in
        tests/distrakt/test_search_routes.py."""
        picked = patch.object(title_search, "resolve_pick", AsyncMock(
            return_value=title_search.Pick(
                title=title, network="", year=2011,
                ids={"trakt": trakt_id, "tmdb": trakt_id},
                seasons=[], named_season=None, media=Media.MOVIE)))
        with picked, patch("app.distrakt.routes._month_answer",
                           new=AsyncMock(return_value=Response(status_code=200))):
            return self.client.post("/api/distrakt/add-movie?year=2026&month=7",
                                    json={"q": title, "i": 0, "watched_on": watched_on})

    def _plays(self):
        return asyncio.run(db.fetch_all(
            "SELECT source, watched_at FROM watch_plays WHERE user_id = ?", (self.user_id,)))

    def test_it_is_recorded_on_the_day_given_as_the_apps_own_play(self):
        """Not Trakt's: a play made here, which no service holds."""
        resp = self._add("2026-03-09")
        self.assertEqual(resp.status_code, 200, resp.text)
        row, = self._plays()
        self.assertEqual(row["source"], "local")
        self.assertEqual(watch_history.local_day(watch_history._stamp(row["watched_at"]),
                                                 ZoneInfo("UTC")), "2026-03-09")

    def test_the_month_it_lands_in_follows_the_date_not_the_page(self):
        """Added while looking at July, watched in March: it is March's."""
        self._add("2026-03-09")
        self.assertEqual([film["title"] for film in asyncio.run(
            watch_history.films_in_month(self.user_id, "2026-03", ZoneInfo("UTC")))],
                         ["Hand Added"])

    def test_a_closed_month_is_told_about_it(self):
        """A frozen month renders films from its own snapshot, so a film added
        to one has to be written into it or it will never appear."""
        asyncio.run(distrakt.add_month_record(self.user_id, "2026-03", {
            "ids": {"trakt": 802, "tmdb": 802, "slug": "mar"}, "season": 1,
            "title": "Mar Show", "kind": distrakt.RecordKind.SERIES_PREMIERE}))
        doc = asyncio.run(distrakt.load_month(self.user_id, "2026-03"))
        doc["closed"] = True
        asyncio.run(distrakt.save_month(self.user_id, doc))

        self._add("2026-03-09", title="Into A Frozen Month")
        after = asyncio.run(distrakt.load_month(self.user_id, "2026-03"))
        self.assertEqual([m["title"] for m in after["movies"]], ["Into A Frozen Month"])
        self.assertTrue(after["closed"])

    def test_a_day_is_required_and_cannot_be_in_the_future(self):
        """Stamping today's date silently would file it under a month the user
        is not even looking at."""
        for day in ("", "not-a-date", "2099-01-01"):
            with self.subTest(day=day):
                resp = self._add(day)
                self.assertEqual(resp.status_code, 200)
                self.assertIn("toast err", resp.text)
        self.assertEqual(self._plays(), [])


class RemovingAFilmTests(unittest.TestCase):
    """Taking a film off the month on screen — a film a service reported wrongly
    has no roster row to take off. No play is deleted, of any source: an open
    month hides it, a frozen month edits its own list.
    """
    def setUp(self):
        migrated_db("backfill-rmfilm")
        save_settings(Settings(trakt_client_id="id", trakt_access_token="tok"))
        self.client = TestClient(settling(app), base_url=ORIGIN, headers={"Origin": ORIGIN})
        self.user_id = asyncio.run(_make_user("tracker"))
        asyncio.run(db.run(lambda conn: auth.insert_linked_identity(
            conn, user_id=self.user_id, provider="trakt", provider_user_id=7,
            access_token="user-token")))
        session = asyncio.run(auth.create_session(self.user_id, replacing=None))
        self.client.cookies.set(auth.COOKIE_NAME_SECURE, session)
        asyncio.run(store_film_play(self.user_id, "movie:tmdb:91", "2026-03-09T12:00:00Z",
                                    ids={"trakt": 91}, title="Never Watched This", year=2011))
        asyncio.run(store_film_play(self.user_id, "movie:tmdb:92", "2026-03-11T12:00:00Z",
                                    ids={"trakt": 92}, title="Did Watch This", year=2012))

    def tearDown(self):
        self.client.close()
        db.close_thread_connection()

    def _march(self) -> list[str]:
        return [film["title"] for film in asyncio.run(
            watch_history.films_in_month(self.user_id, "2026-03", ZoneInfo("UTC")))]

    def _remove(self, tmdb=91, month=3):
        with patch("app.distrakt.routes._month_answer",
                   new=AsyncMock(return_value=Response(status_code=200))):
            return self.client.post(f"/api/distrakt/remove-movie?year=2026&month={month}",
                                    json={"key": f"movie:tmdb:{tmdb}"})

    def test_a_film_only_the_frozen_month_records_is_removed_from_it(self):
        """MEASURED on the owner's account: four February films with no watch
        record behind them — filed before film history was kept, reported by no
        service since — drew a remove control and answered "No such film on
        record", because the watch was asked about and the month never was. The
        month on screen is the film the viewer pressed the X on."""
        self._closed_march([
            {"key": "movie:tmdb:404", "title": "Only The Month Knows", "year": 2013,
             "watched_at": "2026-03-20T12:00:00Z"},
            {"key": "movie:tmdb:92", "title": "Did Watch This", "year": 2012,
             "watched_at": "2026-03-11T12:00:00Z"},
        ])
        resp = self._remove(tmdb=404, month=3)
        self.assertNotIn("toast err", resp.text)
        after = asyncio.run(distrakt.load_month(self.user_id, "2026-03"))
        self.assertEqual([m["title"] for m in after["movies"]], ["Did Watch This"])

    def test_a_film_nothing_holds_is_still_refused(self):
        self._closed_march([])
        with patch("app.distrakt.routes._month_answer", new=AsyncMock()) as answered:
            resp = self.client.post("/api/distrakt/remove-movie?year=2026&month=3",
                                    json={"key": "movie:tmdb:555"})
        self.assertIn("No such film on record", resp.text)
        answered.assert_not_awaited()

    def test_it_takes_only_that_film_off_its_open_month_and_deletes_no_play(self):
        self.assertEqual(self._remove().status_code, 200)
        self.assertEqual(self._march(), ["Did Watch This"])
        self.assertEqual(asyncio.run(db.fetch_value(
            "SELECT COUNT(*) FROM watch_plays WHERE user_id = ?", (self.user_id,))), 2)

    def _closed_march(self, movies):
        asyncio.run(distrakt.add_month_record(self.user_id, "2026-03", {
            "ids": {"trakt": 803, "tmdb": 803, "slug": "mar"}, "season": 1,
            "title": "Mar Show", "kind": distrakt.RecordKind.SERIES_PREMIERE}))
        doc = asyncio.run(distrakt.load_month(self.user_id, "2026-03"))
        doc["closed"] = True
        doc["movies"] = movies
        asyncio.run(distrakt.save_month(self.user_id, doc))

    def test_a_closed_month_loses_exactly_the_film_that_was_forgotten(self):
        """A frozen month renders films from its own copy, so removing one has to
        amend that copy or the film stays on the page for good — and amending it
        means taking out THAT film and touching nothing else."""
        self._closed_march([
            {"key": "movie:tmdb:91", "title": "Never Watched This", "year": 2011,
             "watched_at": "2026-03-09T12:00:00Z"},
            {"key": "movie:tmdb:92", "title": "Did Watch This", "year": 2012,
             "watched_at": "2026-03-11T12:00:00Z"},
        ])
        self._remove()
        after = asyncio.run(distrakt.load_month(self.user_id, "2026-03"))
        self.assertEqual([m["title"] for m in after["movies"]], ["Did Watch This"])
        self.assertTrue(after["closed"])
        self.assertEqual([s["ids"]["trakt"] for s in after["shows"]], [803])

    def test_forgetting_one_film_neither_adds_nor_drops_another(self):
        """THE DEFECT THIS REPLACED, AND IT SHIPPED AS THE INTENDED BEHAVIOUR.
        The old path re-derived a closed month's whole film list from today's
        watch history on every edit, so the month stopped being a record of what
        it held and became a view of what history currently says. Two ways that
        goes wrong, and this asserts both at once: a film the month recorded but
        history no longer reports is DROPPED by a removal it has nothing to do
        with, and a film history reports but the month never recorded is ADDED by
        one.

        MEASURED on a live account before the change: a month holding three films,
        against history reporting two for the same window, lost TWO when one was
        forgotten.
        """
        self._closed_march([
            {"key": "movie:tmdb:91", "title": "Never Watched This", "year": 2011,
             "watched_at": "2026-03-09T12:00:00Z"},
            # Recorded on the month and NOT in watch history at all -- the shape
            # a re-derive silently drops.
            {"key": "movie:tmdb:404", "title": "Only The Month Knows", "year": 2013,
             "watched_at": "2026-03-20T12:00:00Z"},
        ])
        self._remove()
        after = asyncio.run(distrakt.load_month(self.user_id, "2026-03"))
        titles = [m["title"] for m in after["movies"]]
        self.assertEqual(titles, ["Only The Month Knows"],
                         "the month keeps what it recorded and loses only the one forgotten")
        self.assertNotIn("Did Watch This", titles,
                         "a film the month never recorded must not arrive via a removal")

    def test_a_film_that_was_never_there_is_refused(self):
        """Drawn at 200 with the sentence out of band, like every refusal on
        this page: a non-200 is never swapped, so a status code would be a
        button that silently did nothing."""
        resp = self._remove(tmdb=404)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("No such film on record.", resp.text)

    def test_the_removal_survives_a_pass_restating_the_play(self):
        """The service still reports the film, and a pass restating that play
        changes nothing about the month's hide: only a LATER play in the month
        shows it again."""
        self._remove()
        asyncio.run(store_film_play(self.user_id, "movie:tmdb:91", "2026-03-09T12:00:00Z",
                                    ids={"trakt": 91}))
        self.assertEqual(self._march(), ["Did Watch This"])


class BackfillRouteTests(unittest.TestCase):
    """The dialog and its press, through the routes."""
    def setUp(self):
        migrated_db("backfill-api")
        save_settings(Settings(trakt_client_id="id", trakt_access_token="tok"))
        self.client = TestClient(settling(app), base_url=ORIGIN, headers={"Origin": ORIGIN})
        self.user_id = asyncio.run(_make_user("tracker"))
        asyncio.run(db.run(lambda conn: auth.insert_linked_identity(
            conn, user_id=self.user_id, provider="trakt", provider_user_id=7,
            access_token="user-token")))
        session = asyncio.run(auth.create_session(self.user_id, replacing=None))
        self.client.cookies.set(auth.COOKIE_NAME_SECURE, session)
        asyncio.run(_plays(self.user_id, 401, _season("2026-02-01", "2026-02-10"),
                           title="Route Show"))

    def tearDown(self):
        self.client.close()
        db.close_thread_connection()

    def _described(self):
        async def fake_season(settings, trakt_id, season, fresh=False, client=None):
            return {"total": 2}
        return patch("app.providers.trakt.detail.fetch_season_detail", side_effect=fake_season)

    def test_a_past_month_draws_backfill_and_the_current_month_import(self):
        past = self.client.get("/distrakt?year=2026&month=2").text
        self.assertIn("⤓ Backfill</button>", past)
        self.assertIn('hx-get="/distrakt/fragments/backfill?year=2026&amp;month=2"', past)
        self.assertNotIn("⤓ Import</button>", past)
        today = date.today()
        now = self.client.get(f"/distrakt?year={today.year}&month={today.month}").text
        self.assertIn("⤓ Import</button>", now)
        self.assertNotIn("⤓ Backfill</button>", now)

    def test_the_range_form_is_gone(self):
        page = self.client.get("/distrakt?year=2026&month=2").text
        self.assertNotIn("backfillStart", page)
        self.assertNotIn("/api/distrakt/backfill/survey", page)
        for path in ("/api/distrakt/backfill/survey", "/api/distrakt/backfill/apply"):
            self.assertIn(self.client.post(path, json={}).status_code, (404, 405), path)

    def test_the_dialog_lists_the_month_and_writes_nothing(self):
        with self._described():
            html = self.client.get("/distrakt/fragments/backfill?year=2026&month=2").text
        self.assertIn('name="pick:show:tmdb:1301|1" value="1" checked', html)
        self.assertIn("Route Show", html)
        self.assertEqual(asyncio.run(distrakt.list_months(self.user_id)), [])
        with self._described():
            cleared = self.client.get(
                "/distrakt/fragments/backfill?year=2026&month=2&ticked=none").text
        self.assertIn('name="pick:show:tmdb:1301|1"', cleared)
        self.assertNotIn(" checked", cleared)

    def test_the_press_writes_and_answers_with_the_month(self):
        with self._described():
            resp = self.client.post("/api/distrakt/backfill?year=2026&month=2",
                                    json={"pick:show:tmdb:1301|1": "1",
                                          "pick:show:tmdb:4040|1": "1"})
        self.assertEqual(resp.status_code, 200, resp.text)
        said = " ".join(resp.text.split())
        self.assertIn("Backfilled 1 finished season.", said)
        self.assertIn("1 record you ticked is no longer in your history; nothing written for them.",
                      said)
        doc = asyncio.run(distrakt.load_month(self.user_id, "2026-02"))
        self.assertTrue(doc["closed"])
        self.assertEqual([s["title"] for s in doc["shows"]], ["Route Show"])

    def test_nothing_ticked_is_refused(self):
        resp = self.client.post("/api/distrakt/backfill?year=2026&month=2", json={})
        self.assertIn("Tick at least one record", resp.text)

    def test_a_month_not_over_is_refused_by_the_dialog_and_the_press(self):
        today = date.today()
        query = f"?year={today.year}&month={today.month}"
        self.assertIn("month that is over",
                      self.client.get(f"/distrakt/fragments/backfill{query}").text)
        resp = self.client.post(f"/api/distrakt/backfill{query}",
                                json={"pick:show:tmdb:1301|1": "1"})
        self.assertIn("month that is over", resp.text)

    def test_a_service_linked_to_another_account_is_not_read_from(self):
        """Linked to a different account than its history was read from, the
        service is withheld until the viewer answers the Replace question — and
        with no other service, there is nothing to backfill from."""
        asyncio.run(db.execute(
            "UPDATE linked_identities SET provider_user_id = 'someone-else' WHERE user_id = ?",
            (self.user_id,)))
        html = self.client.get("/distrakt/fragments/backfill?year=2026&month=2").text
        self.assertIn("No watch history here counts for this tracker yet.", html)


if __name__ == "__main__":
    unittest.main()
