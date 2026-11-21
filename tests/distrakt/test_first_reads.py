"""A history service whose first read has not finished is NOT YET READ, and the
tracker decides nothing from part of a history.

WHAT IS PINNED (app/distrakt/history_passes.py's FirstReads, and its readers):
  - where each linked service stands — reading, failed, read — and when that
    holds the tracker's decisions: while a first read runs, and while every
    first read tried has failed and none has finished;
  - a month held for a first read is drawn as it stood, says so, draws the read's
    progress and asks for itself again once the read has ended — and writes no
    verdict and raises no question it would have once the read was done;
  - a first read that failed, beside another service that has been read, does
    not hold the month: it is decided without it, naming it;
  - a month the calendar has passed does not freeze while any first read is
    owed, failed included;
  - taking back the app's own plays reopens nothing while the month is held.

No network: the services' reads are stubbed, and where the passes' own state is
the subject it is set in process.
"""
from __future__ import annotations

import asyncio
from datetime import date
from unittest.mock import AsyncMock, patch

from app import db, distrakt as distrakt_store
from app.distrakt import history_passes, lifecycle, rollover, tracker_settings
from app.providers.base import ItemKey, Media, PassMode
from tests.distrakt.test_month_fragment import KEY, MonthFragmentTestCase
from tests.support import DatabaseTestCase, TrackerMonth, store_watches

READING = history_passes.FirstReads(reading=("trakt",))
FAILED_ALONE = history_passes.FirstReads(failed=("trakt",))
FAILED_BESIDE_A_READ = history_passes.FirstReads(failed=("trakt",), read=("simkl",))


class WhenTheTrackerMayDecideTests(DatabaseTestCase):
    """`FirstReads.holds`, the one rule."""

    def test_a_first_read_running_holds(self):
        self.assertTrue(READING.holds)
        self.assertTrue(history_passes.FirstReads(reading=("trakt",), read=("simkl",)).holds)

    def test_failed_first_reads_hold_until_some_service_has_been_read(self):
        self.assertTrue(FAILED_ALONE.holds)
        self.assertFalse(FAILED_BESIDE_A_READ.holds)

    def test_nothing_owed_holds_nothing(self):
        self.assertFalse(history_passes.FirstReads().holds)
        self.assertFalse(history_passes.FirstReads(read=("trakt",)).holds)
        self.assertEqual(FAILED_BESIDE_A_READ.owed, ("trakt",))


class WhereEachServiceStandsTests(DatabaseTestCase):
    """`first_reads`, read from the pass rows and the passes running in process."""

    SETTINGS = object()

    async def asyncSetUp(self):
        await super().asyncSetUp()
        now = db.now()
        self.user_id = (await db.execute(
            "INSERT INTO users (username, created_at, updated_at, distrakt_approved) "
            "VALUES ('viewer', ?, ?, 1)", (now, now))).lastrowid
        for provider, account in (("trakt", "acct-t"), ("simkl", "acct-s")):
            await db.execute(
                "INSERT INTO linked_identities (user_id, provider, provider_user_id, "
                "access_token, created_at) VALUES (?, ?, ?, 'token', 1)",
                (self.user_id, provider, account))
        patcher = patch("app.providers.remote_history",
                        lambda settings: [("trakt", object()), ("simkl", object())])
        patcher.start()
        self.addCleanup(patcher.stop)

    async def reads(self) -> history_passes.FirstReads:
        return await history_passes.first_reads(self.SETTINGS, self.user_id)

    async def sweep(self, source: str, account: str, completed_at=None) -> None:
        await db.execute("INSERT INTO watch_sweeps (user_id, source, account_id, completed_at) "
                         "VALUES (?, ?, ?, ?)", (self.user_id, source, account, completed_at))

    async def test_a_service_never_read_is_a_first_read_about_to_start(self):
        self.assertEqual(await self.reads(), history_passes.FirstReads(("trakt", "simkl")))

    async def test_a_running_failed_and_finished_first_read_each_say_so(self):
        await self.sweep("trakt", "acct-t")
        await self.sweep("simkl", "acct-s", completed_at=5)
        state = history_passes._state()
        state.failed[(self.user_id, "trakt")] = 1e12
        self.assertEqual(await self.reads(), history_passes.FirstReads((), ("trakt",), ("simkl",)))
        # A first read running again after its failure is reading, not failed.
        task = asyncio.ensure_future(asyncio.sleep(3600))
        self.addCleanup(task.cancel)
        state.running[(self.user_id, "trakt")] = history_passes._Running(PassMode.FIRST, task)
        self.assertEqual(await self.reads(), history_passes.FirstReads(("trakt",), (), ("simkl",)))

    async def test_a_service_linked_to_another_account_is_in_none(self):
        """Withheld until the Replace question is answered: nothing is read from
        it, so nothing is waited for."""
        await self.sweep("trakt", "an-older-account", completed_at=5)
        self.assertEqual(await self.reads(), history_passes.FirstReads(("simkl",)))


class AMonthHeldForAFirstReadTests(MonthFragmentTestCase):
    """The month payload, with where the first reads stand stated."""

    def month_with(self, reads: history_passes.FirstReads) -> TrackerMonth:
        with patch.object(history_passes, "first_reads", AsyncMock(return_value=reads)):
            return self.month(*self.current)

    def whole_season_watched(self) -> None:
        """A listed season every episode of which Trakt's stored plays hold, this
        month — what the month under way files as finished once it decides."""
        self.list_one()
        today = date.today().isoformat()
        asyncio.run(store_watches(self.user_id, str(KEY),
                                  {1: {n: f"{today}T12:00:00Z" for n in range(1, 11)}},
                                  "trakt", ids={"trakt": 500, "tmdb": 500}))
        asyncio.run(db.execute("UPDATE distrakt_user_seasons SET total = 10"))

    def an_unknown_play(self) -> None:
        """A fresh play of a title the tracker has never heard of — what raises
        the "add it?" question once the month is decided."""
        asyncio.run(store_watches(self.user_id, "show:tmdb:777",
                                  {1: {1: f"{date.today().isoformat()}T12:00:00Z"}},
                                  "trakt", ids={"trakt": 777, "tmdb": 777}, news=True))

    def completed(self) -> list:
        return asyncio.run(distrakt_store.month_records(
            self.user_id, distrakt_store.month_key(*self.current),
            [distrakt_store.RecordKind.COMPLETED]))

    def questions(self) -> int:
        return asyncio.run(db.fetch_value(
            "SELECT COUNT(*) FROM distrakt_open_prompts WHERE user_id = ?", (self.user_id,)))

    def test_while_a_first_read_runs_nothing_is_decided_and_the_month_says_so(self):
        self.whole_season_watched()
        self.an_unknown_play()
        drawn = self.month_with(READING)
        self.assertIn("Reading your history from Trakt for the first time", drawn.notice)
        self.assertIn("/distrakt/fragments/history-reading?year=", drawn.html)
        self.assertIn("&amp;where=month", drawn.html)
        self.assertIn("Listed Show", drawn.titles)
        # Each row says why its counts are the last recorded — not an outage.
        self.assertIn("Your history from Trakt is being read for the first time", drawn.html)
        self.assertNotIn("could not be reached", drawn.html)
        self.assertEqual((self.completed(), self.questions()), ([], 0))

    def test_once_the_read_has_finished_the_same_month_decides(self):
        """The contrast that makes the test above mean something: the same
        history, read, finishes the season and asks about the unknown play."""
        self.whole_season_watched()
        self.an_unknown_play()
        drawn = self.month_with(history_passes.FirstReads(read=("trakt",)))
        self.assertNotIn("monthReading", drawn.html)
        self.assertEqual(len(self.completed()), 1)
        self.assertEqual(self.questions(), 1)

    def test_a_failed_first_read_with_nothing_read_holds_and_says_it_could_not_finish(self):
        self.whole_season_watched()
        drawn = self.month_with(FAILED_ALONE)
        self.assertIn("Couldn't finish reading your history from Trakt", drawn.notice)
        self.assertNotIn("monthReading", drawn.html)
        self.assertEqual(self.completed(), [])

    def test_a_failed_first_read_beside_a_read_service_decides_without_it(self):
        self.whole_season_watched()
        drawn = self.month_with(FAILED_BESIDE_A_READ)
        self.assertNotIn("monthReading", drawn.html)
        self.assertIn("Trakt", drawn.notice)
        self.assertNotIn("Couldn't finish reading", drawn.notice)

    def test_the_reading_block_asks_again_while_it_runs_and_fetches_the_month_once_done(self):
        year, month = self.current
        url = f"/distrakt/fragments/history-reading?year={year}&month={month}&where=month"
        running = [tracker_settings.StatusLine("Reading through your Trakt history", "", True,
                                               True)]
        with patch.object(tracker_settings, "reading_now", return_value=running):
            block = self.client.get(url)
        self.assertIn('id="monthReading"', block.text)
        self.assertIn('hx-trigger="every 2s"', block.text)
        self.assertIn("&amp;where=month", block.text)
        with patch.object(tracker_settings, "reading_now", return_value=[]):
            ended = self.client.get(url)
        self.assertIn('id="monthReading" hidden', ended.text)
        self.assertIn("month-changed", ended.headers.get("HX-Trigger", ""))


class TheFreezeWaitsTests(DatabaseTestCase):
    """A closed month never recomputes its films, so it does not close on a
    history a service has not finished giving — running or failed."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        now = db.now()
        self.user_id = (await db.execute(
            "INSERT INTO users (username, created_at, updated_at, distrakt_approved) "
            "VALUES ('viewer', ?, ?, 1)", (now, now))).lastrowid
        await distrakt_store.save_month(self.user_id, distrakt_store.new_month_doc("2026-03"))

    async def freeze(self, reads: history_passes.FirstReads) -> dict:
        doc = await distrakt_store.load_month(self.user_id, "2026-03")
        state = {"shows": {}, "movies": {}, "first_reads": reads}
        with patch("app.distrakt.watch_history.current_state", AsyncMock(return_value=state)), \
             self.assertNoLogs("app.distrakt.rollover", "WARNING"):
            await rollover.freeze_month(self.user_id, doc, object())
        return await distrakt_store.load_month(self.user_id, "2026-03")

    async def test_a_month_stays_open_while_a_first_read_is_owed(self):
        for reads in (READING, FAILED_ALONE, FAILED_BESIDE_A_READ):
            with self.subTest(reads=reads):
                self.assertFalse((await self.freeze(reads)).get("closed"))

    async def test_and_closes_once_none_is(self):
        with patch("app.distrakt.watch_history.viewer_tz", return_value=None), \
             patch("app.distrakt.watch_history.movies_in_range", return_value=[]):
            self.assertTrue((await self.freeze(history_passes.FirstReads(read=("trakt",))))
                            .get("closed"))


class TakingAPlayBackWhileHeldTests(DatabaseTestCase):
    async def test_nothing_is_reopened_and_no_question_closed(self):
        now = db.now()
        user_id = (await db.execute(
            "INSERT INTO users (username, created_at, updated_at, distrakt_approved) "
            "VALUES ('viewer', ?, ?, 1)", (now, now))).lastrowid
        reads = AsyncMock(return_value=READING)
        with patch.object(history_passes, "first_reads", reads), \
             patch.object(distrakt_store, "load_month",
                          AsyncMock(side_effect=AssertionError("a held month was read"))):
            done = await lifecycle.plays_removed(user_id, [(ItemKey(Media.SHOW, "tmdb", "1"), 1)],
                                                 settings=object())
        self.assertEqual(done, lifecycle.Unmarked([], []))
        reads.assert_awaited_once()
