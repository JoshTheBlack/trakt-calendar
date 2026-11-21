"""app/distrakt/history_passes.py — which pass each history source is owed, one at
a time, at most hourly, and what it writes as news.

WHAT HOLDS:
  - a source with no finished first read is read whole BEHIND the page, never
    waited for, and its row says so until it finishes;
  - after it, a pass is owed once an hour, or when the viewer presses Refresh, and
    a tracker page waits for that one;
  - one pass at a time per viewer and source: a second visit joins it, and never
    waits for a first read or a whole re-read;
  - a pass that failed is not asked again for a while, and its row is left as it
    was;
  - a different account at the service is not read over the stored one;
  - `fresh`: an ordinary pass's new plays and later dates are news; a whole
    re-read's are not; a first read's are news only from the day the tracker's
    old record had reached;
  - a whole read naming none of the stored titles removes nothing;
  - a page load starts a check behind its answer, and asks nothing again inside
    the viewer's quiet time;
  - end to end through Trakt's real pass: a first read cut short resumes and
    misses nothing at a bulk instant.

No network: the ports are doubles, or Trakt's real pass over an in-memory Trakt.
"""
from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

from app import db, providers
from app.auth import viewer
from app.config import Settings
from app.distrakt import history_passes
from app.metadata import plays
from app.providers.base import HistoryDeclaration, HistoryPlay, PassMode, SourceUnavailable
from tests.providers.trakt.test_history import FakeTrakt, _log, episode
from tests.support import DatabaseTestCase

# The real two, taken before tests/conftest.py's `no_history_pass_started`
# stands them down for every other test.
ENSURE_CURRENT = history_passes.ensure_current
START_DUE = history_passes.start_due
REREAD_TITLE = history_passes.reread_title

T = 1_780_000_000
SETTINGS = Settings()


def trakt_play(play_id: int, show: int, number: int, at: int | None = T) -> HistoryPlay:
    return HistoryPlay(str(play_id), "show", at, ids={"trakt": show, "tmdb": show + 10_000},
                       own_id=str(show), season=1, number=number)


class FakePort:
    """A history port whose pass is scripted: `plays` written by upsert (or by
    replace for a WHOLE pass), `hold` an event it waits on first, `fail` raised."""

    history = HistoryDeclaration(keeps_play_log=True, has_remote_pass=True,
                                 readable_back=True, unknown_before=31_536_000)

    def __init__(self):
        self.calls: list[PassMode] = []
        self.plays: list[HistoryPlay] = []
        self.hold: asyncio.Event | None = None
        self.fail: Exception | None = None
        self.kept_seen: list = []

    async def pass_history(self, settings, sink, kept, *, mode):
        self.calls.append(mode)
        self.kept_seen.append(kept)
        await sink.reading(pages=3, plays=len(self.plays), oldest=T)
        if self.hold is not None:
            await self.hold.wait()
        if self.fail is not None:
            raise self.fail
        await sink.checkpoint({"mid": mode.value})
        if mode is PassMode.WHOLE:
            titles: dict = {}
            for play in self.plays:
                titles.setdefault((play.media, play.own_id), []).append(play)
            await sink.replace_titles(titles)
            await sink.retire_absent(titles)
        else:
            await sink.upsert(self.plays)
        return {"after": mode.value}

    async def reread_title(self, settings, sink, kept, *, media, own_id):
        self.calls.append(("title", media, own_id))
        await sink.replace_titles({(media, own_id): [
            play for play in self.plays if (play.media, play.own_id) == (media, own_id)]})
        return dict(kept or {})


class PassesTestCase(DatabaseTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        now = db.now()
        self.user_id = (await db.execute(
            "INSERT INTO users (username, created_at, updated_at, distrakt_approved) "
            "VALUES ('viewer', ?, ?, 1)", (now, now))).lastrowid
        await self.link("trakt", "acct-1")
        self.port = FakePort()
        for patcher in (patch.object(history_passes, "ensure_current", ENSURE_CURRENT),
                        patch.object(history_passes, "start_due", START_DUE),
                        patch.object(history_passes, "reread_title", REREAD_TITLE),
                        patch.object(providers, "remote_history",
                                     lambda settings: [("trakt", self.port)])):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def link(self, provider: str, account: str):
        from app import auth
        await db.run(lambda conn: auth.insert_linked_identity(
            conn, user_id=self.user_id, provider=provider, provider_user_id=account,
            access_token="token"))

    async def row(self, source: str = "trakt"):
        return (await history_passes.sweeps(self.user_id)).get(source)

    async def settle(self):
        """Every pass still running, finished."""
        for running in list(history_passes._state().running.values()):
            await asyncio.gather(running.task, return_exceptions=True)

    async def ensure(self, **kwargs):
        return await history_passes.ensure_current(SETTINGS, self.user_id, **kwargs)

    async def fresh(self) -> dict[str, int]:
        return {row["play_id"]: row["fresh"] for row in await db.fetch_all(
            "SELECT play_id, fresh FROM watch_plays WHERE user_id = ?", (self.user_id,))}

    async def first_read(self):
        await self.ensure()
        await self.settle()


class TheWriterLockTests(PassesTestCase):
    """`writing`: the writes of a viewer's source that no pass makes run one at a
    time, and the lock is held in process only while somebody holds or waits."""

    async def _two(self, first: tuple[int, str], second: tuple[int, str]) -> list[str]:
        """Two writers entering together, the first holding until told: the order
        their steps happen in."""
        steps: list[str] = []
        release = asyncio.Event()

        async def hold():
            async with history_passes.writing(*first):
                steps.append("first in")
                await release.wait()
                steps.append("first out")

        async def follow():
            async with history_passes.writing(*second):
                steps.append("second in")

        holding = asyncio.ensure_future(hold())
        await asyncio.sleep(0)
        following = asyncio.ensure_future(follow())
        for _ in range(5):
            await asyncio.sleep(0)
        release.set()
        await asyncio.gather(holding, following)
        return steps

    async def test_a_second_write_of_the_same_source_waits_for_the_first(self):
        self.assertEqual(await self._two((self.user_id, "local"), (self.user_id, "local")),
                         ["first in", "first out", "second in"])

    async def test_another_viewer_or_another_source_does_not_wait(self):
        for second in ((self.user_id + 1, "local"), (self.user_id, "trakt")):
            with self.subTest(second=second):
                self.assertEqual(await self._two((self.user_id, "local"), second),
                                 ["first in", "second in", "first out"])

    async def test_nothing_is_held_once_the_last_writer_lets_go(self):
        writers = history_passes._state().writers
        await self._two((self.user_id, "local"), (self.user_id, "local"))
        self.assertEqual(writers, {})
        async with history_passes.writing(self.user_id, "local"):
            self.assertEqual(writers[(self.user_id, "local")].users, 1)
        self.assertEqual(writers, {})

    async def test_a_writer_that_raises_still_lets_go(self):
        with self.assertRaises(RuntimeError):
            async with history_passes.writing(self.user_id, "local"):
                raise RuntimeError("the write failed")
        self.assertEqual(history_passes._state().writers, {})
        async with history_passes.writing(self.user_id, "local"):
            pass

    async def test_a_forget_holds_the_writer(self):
        steps: list[str] = []
        release = asyncio.Event()

        async def forget():
            async with history_passes.forgetting(self.user_id, "local"):
                steps.append("forget in")
                await release.wait()
                steps.append("forget out")

        async def mark():
            async with history_passes.writing(self.user_id, "local"):
                steps.append("mark in")

        forgetting = asyncio.ensure_future(forget())
        for _ in range(3):
            await asyncio.sleep(0)
        marking = asyncio.ensure_future(mark())
        for _ in range(5):
            await asyncio.sleep(0)
        release.set()
        await asyncio.gather(forgetting, marking)
        self.assertEqual(steps, ["forget in", "forget out", "mark in"])


class AFirstReadTests(PassesTestCase):
    async def test_it_runs_behind_the_page_and_is_never_waited_for(self):
        self.port.hold = asyncio.Event()
        self.port.plays = [trakt_play(1, 7, 1)]
        self.assertEqual(await asyncio.wait_for(self.ensure(), 1), [])
        for _ in range(100):
            if self.port.calls:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(self.port.calls, [PassMode.FIRST])
        row = await self.row()
        self.assertEqual((row.account_id, row.completed_at, row.passed_at),
                         ("acct-1", None, None))
        self.port.hold.set()
        await self.settle()
        row = await self.row()
        self.assertIsNotNone(row.completed_at)
        self.assertEqual((row.passed_at, row.kept), (row.completed_at, {"after": "first"}))

    async def test_what_it_keeps_part_way_is_written_as_it_goes(self):
        self.port.hold = asyncio.Event()
        await self.ensure()
        self.port.hold.set()
        await asyncio.sleep(0)
        for _ in range(50):
            if (await self.row()).kept:
                break
            await asyncio.sleep(0.01)
        self.assertIn((await self.row()).kept, ({"mid": "first"}, {"after": "first"}))
        await self.settle()

    async def test_a_first_read_that_failed_is_resumed_with_what_it_kept(self):
        self.port.fail = SourceUnavailable("down")
        await self.first_read()
        self.assertIsNone((await self.row()).completed_at)
        await self.ensure()                                # inside the retry wait
        self.assertEqual(self.port.calls, [PassMode.FIRST])
        history_passes._state().failed.clear()
        self.port.fail = None
        await self.first_read()
        self.assertEqual(self.port.calls, [PassMode.FIRST, PassMode.FIRST])
        self.assertIsNotNone((await self.row()).completed_at)


class AReadSaysHowFarItHasGotTests(PassesTestCase):
    """`history_passes.progress` — a first read's or a whole re-read's pages and
    plays as the port reports them, and how it ended, for the status line."""

    async def test_a_whole_read_running_says_how_far_it_has_got(self):
        self.port.plays = [trakt_play(1, 7, 1), trakt_play(2, 7, 2)]
        await self.first_read()
        self.port.hold = asyncio.Event()
        await history_passes.reread_whole(SETTINGS, self.user_id)
        await asyncio.sleep(0.05)
        shown, = history_passes.progress(self.user_id)
        self.assertEqual((shown.mode, shown.running, shown.pages, shown.plays, shown.oldest),
                         (PassMode.WHOLE, True, 3, 2, T))
        self.port.hold.set()
        await self.settle()
        shown, = history_passes.progress(self.user_id)
        self.assertEqual((shown.running, shown.finished), (False, True))
        self.assertIsNotNone(shown.written)

    async def test_it_is_there_before_the_pass_has_begun(self):
        """The answer to the press is drawn before the pass's task first runs, and
        it draws the status line from this."""
        await self.first_read()
        self.port.hold = asyncio.Event()
        await history_passes.reread_whole(SETTINGS, self.user_id)
        shown, = history_passes.progress(self.user_id)
        self.assertEqual((shown.mode, shown.running, shown.pages), (PassMode.WHOLE, True, 0))
        self.port.hold.set()
        await self.settle()

    async def test_a_read_that_fails_ends_unfinished(self):
        await self.first_read()
        self.port.fail = SourceUnavailable("down")
        await history_passes.reread_whole(SETTINGS, self.user_id)
        await self.settle()
        shown, = history_passes.progress(self.user_id)
        self.assertEqual((shown.running, shown.finished), (False, False))

    async def test_an_hourly_pass_is_not_drawn(self):
        await self.first_read()
        await self.ensure(force=True)
        self.assertEqual([shown.mode for shown in history_passes.progress(self.user_id)],
                         [PassMode.FIRST])

    async def test_an_ended_read_leaves_after_a_while(self):
        await self.first_read()
        shown, = history_passes.progress(self.user_id)
        shown.ended -= history_passes.SHOWN_AFTER_SECONDS
        self.assertEqual(history_passes.progress(self.user_id), [])


class TheHourlyPassTests(PassesTestCase):
    async def test_owed_hourly_and_waited_for(self):
        await self.first_read()
        await self.ensure()
        self.assertEqual(self.port.calls, [PassMode.FIRST], "inside the hour")
        await db.execute("UPDATE watch_sweeps SET passed_at = passed_at - ?",
                         (history_passes.HOUR + 1,))
        self.port.hold = asyncio.Event()
        waiting = asyncio.ensure_future(self.ensure())
        await asyncio.sleep(0.05)
        self.assertFalse(waiting.done(), "a tracker page waits for an ordinary pass")
        self.port.hold.set()
        self.assertEqual(await waiting, [])
        self.assertEqual(self.port.calls, [PassMode.FIRST, PassMode.NEWS])

    async def test_refresh_owes_one_whatever_the_hour(self):
        await self.first_read()
        await self.ensure(force=True)
        self.assertEqual(self.port.calls, [PassMode.FIRST, PassMode.NEWS])

    async def test_a_second_visit_joins_the_pass_running(self):
        await self.first_read()
        self.port.hold = asyncio.Event()
        first = asyncio.ensure_future(self.ensure(force=True))
        await asyncio.sleep(0.05)
        second = asyncio.ensure_future(self.ensure(force=True))
        await asyncio.sleep(0.05)
        self.assertFalse(second.done())
        self.port.hold.set()
        await asyncio.gather(first, second)
        self.assertEqual(self.port.calls, [PassMode.FIRST, PassMode.NEWS])

    async def test_a_page_never_waits_for_a_whole_reread(self):
        await self.first_read()
        self.port.hold = asyncio.Event()
        started, busy = await history_passes.reread_whole(SETTINGS, self.user_id)
        self.assertEqual((started, busy), (["trakt"], []))
        await asyncio.wait_for(self.ensure(force=True), 1)
        self.assertEqual(await history_passes.reread_whole(SETTINGS, self.user_id),
                         ([], ["trakt"]))
        self.port.hold.set()
        await self.settle()
        self.assertEqual(self.port.calls, [PassMode.FIRST, PassMode.WHOLE])

    async def test_a_pass_that_failed_leaves_its_row_and_waits(self):
        await self.first_read()
        passed = (await self.row()).passed_at
        self.port.fail = SourceUnavailable("down")
        self.assertEqual(await self.ensure(force=True), ["trakt"])
        self.assertEqual((await self.row()).passed_at, passed)
        await db.execute("UPDATE watch_sweeps SET passed_at = passed_at - ?",
                         (history_passes.HOUR + 1,))
        await self.ensure()
        self.assertEqual(self.port.calls, [PassMode.FIRST, PassMode.NEWS],
                         "not asked again inside the retry wait")

    async def test_another_account_at_the_service_is_not_read_over_this_one(self):
        await self.first_read()
        await db.execute("UPDATE linked_identities SET provider_user_id = 'acct-2' "
                         "WHERE user_id = ?", (self.user_id,))
        with self.assertLogs("app.distrakt.history_passes", "WARNING"):
            await self.ensure(force=True)
        self.assertEqual(self.port.calls, [PassMode.FIRST])


class WhatAPassWritesAsNewsTests(PassesTestCase):
    async def test_a_first_read_is_news_only_from_where_the_old_record_had_reached(self):
        """The old record's cursor, as migration 53 carried it onto the row the
        first read starts from: plays from that day on are news, the rest
        history — and the line goes once the read has finished."""
        cursor = 1_779_926_400                   # 2026-05-28T00:00:00Z
        await db.execute("INSERT INTO watch_sweeps (user_id, source, account_id, handed_until) "
                         "VALUES (?, 'trakt', 'acct-1', ?)", (self.user_id, cursor))
        self.port.plays = [trakt_play(1, 7, 1, cursor - 1), trakt_play(2, 7, 2, cursor),
                           trakt_play(3, 7, 3, cursor + 3600), trakt_play(4, 7, 4, None)]
        await self.first_read()
        self.assertEqual(await self.fresh(), {"1": 0, "2": 1, "3": 1, "4": 0})
        self.assertIsNone((await self.row()).handed_until)

    async def test_a_first_read_with_no_old_record_is_history(self):
        self.port.plays = [trakt_play(1, 7, 1, T + 99_999)]
        await self.first_read()
        self.assertEqual(await self.fresh(), {"1": 0})

    async def test_an_ordinary_pass_is_news_and_a_whole_reread_is_not(self):
        await self.first_read()
        self.port.plays = [trakt_play(5, 7, 5)]
        await self.ensure(force=True)
        self.port.plays = [trakt_play(5, 7, 5), trakt_play(6, 8, 1)]
        await history_passes.reread_whole(SETTINGS, self.user_id)
        await self.settle()
        self.assertEqual(await self.fresh(), {"5": 1, "6": 0})

    async def test_a_date_moved_later_is_news(self):
        """Simkl's one date per episode moving later is a "watched again"."""
        await self.first_read()
        self.port.plays = [trakt_play(1, 7, 1, T)]
        await self.ensure(force=True)
        await db.execute("UPDATE watch_plays SET fresh = 0")
        self.port.plays = [trakt_play(1, 7, 1, T + 86_400)]
        await self.ensure(force=True)
        self.assertEqual(await self.fresh(), {"1": 1})


class ATitlesRereadTests(PassesTestCase):
    """One title re-read (an add, "work this out again"): its plays made what the
    source holds now — which is how a stored date nothing else would move is
    corrected — as news, through the one-at-a-time rule, moving no clock."""

    async def stored(self, play_id: str):
        return await db.fetch_one("SELECT watched_at, fresh FROM watch_plays "
                                  "WHERE user_id = ? AND play_id = ?", (self.user_id, play_id))

    async def test_a_stuck_date_is_replaced_by_the_titles_own_history(self):
        """Two of one real account's rows were stuck on a bulk import's day that
        the service had since undone; the title's own history says the real day."""
        self.port.plays = [trakt_play(1, 330063, 1, at=T)]
        await self.first_read()
        passed = (await self.row()).passed_at
        self.port.plays = [trakt_play(2, 330063, 1, at=T - 30 * 86_400)]
        self.assertEqual(await history_passes.reread_title(
            SETTINGS, self.user_id, "show", {"trakt": 330063}), [])
        self.assertIsNone(await self.stored("1"))
        self.assertEqual(tuple(await self.stored("2")), (T - 30 * 86_400, 1))
        self.assertEqual(self.port.calls[-1], ("title", "show", "330063"))
        self.assertEqual((await self.row()).passed_at, passed, "the hourly pass is still owed")

    async def test_a_title_no_id_names_is_not_asked(self):
        await self.first_read()
        await history_passes.reread_title(SETTINGS, self.user_id, "show", {"tmdb": 5})
        self.assertEqual(self.port.calls, [PassMode.FIRST])

    async def test_a_first_read_still_running_is_left_to_restate_it(self):
        self.port.hold = asyncio.Event()
        await self.ensure()
        await history_passes.reread_title(SETTINGS, self.user_id, "show", {"trakt": 7})
        self.port.hold.set()
        await self.settle()
        self.assertEqual(self.port.calls, [PassMode.FIRST])

    async def test_it_waits_for_an_ordinary_pass_running_and_then_reads(self):
        await self.first_read()
        self.port.hold = asyncio.Event()
        running = asyncio.ensure_future(self.ensure(force=True))
        await asyncio.sleep(0.05)
        reread = asyncio.ensure_future(history_passes.reread_title(
            SETTINGS, self.user_id, "show", {"trakt": 7}))
        await asyncio.sleep(0.05)
        self.assertFalse(reread.done())
        self.port.hold.set()
        await running
        self.assertEqual(await reread, [])
        self.assertEqual(self.port.calls,
                         [PassMode.FIRST, PassMode.NEWS, ("title", "show", "7")])


class AWholeReadsFloorTests(PassesTestCase):
    async def test_a_read_naming_none_of_the_stored_titles_removes_nothing(self):
        await plays.upsert(self.user_id, "trakt", [trakt_play(1, 7, 1), trakt_play(2, 8, 1)],
                           news=False)
        sink = history_passes._Sink(self.user_id, "trakt", PassMode.WHOLE, None)
        with self.assertLogs("app.distrakt.history_passes", "ERROR"):
            await sink.retire_absent({("show", "99")})
        self.assertEqual(set(await self.fresh()), {"1", "2"})
        await sink.retire_absent({("show", "7")})
        self.assertEqual(set(await self.fresh()), {"1"})


class APageLoadStartsACheckTests(PassesTestCase):
    async def test_a_check_starts_and_then_the_viewer_is_quiet_for_the_hour(self):
        async def own_settings(user_id):
            return SETTINGS

        with patch.object(viewer, "settings_for_user", own_settings):
            self.assertTrue(history_passes.start_due(self.user_id))
            self.assertFalse(history_passes.start_due(self.user_id), "a check is under way")
            for _ in range(100):
                if not history_passes._state().checking:
                    break
                await asyncio.sleep(0.01)
            await self.settle()
            self.assertEqual(self.port.calls, [PassMode.FIRST])
            self.assertFalse(history_passes.start_due(self.user_id), "quiet for the hour")
        self.assertGreater(history_passes._state().quiet_until[self.user_id], time.time() + 3000)


class TraktsRealPassEndToEndTests(PassesTestCase):
    """Trakt's own pass through the real sink and the real store."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from app.providers.trakt import history as trakt_history, sync, transport
        from app.providers.base import Source
        self.port = providers.registered()[Source.TRAKT].sync_port
        self.addCleanup(patch.stopall)
        bulk = [episode(1000 + i, 300, 2, i + 1, T + 50) for i in range(17)]
        self.events = _log(15, at=T + 100) + bulk + _log(12, start=2000, at=T - 90_000)
        self.trakt = FakeTrakt(self.events, page=10)

        async def no_wait(settings):
            return None

        for patcher in (patch.object(transport, "send_or_unavailable", self.trakt.send),
                        patch.object(transport, "shared_client", lambda: None),
                        patch.object(sync, "fetch_last_activities", self.trakt.activities),
                        patch.object(trakt_history, "_paced", no_wait),
                        patch.object(trakt_history, "PAGE", 10),
                        patch.object(providers, "remote_history",
                                     lambda settings: [("trakt", self.port)])):
            patcher.start()

    async def test_a_first_read_cut_short_resumes_and_misses_nothing(self):
        self.trakt.fail_at = 3
        await self.first_read()
        row = await self.row()
        self.assertIsNone(row.completed_at)
        self.assertIn("resume", row.kept)
        part = await self.fresh()
        self.assertLess(len(part), len(self.events))
        self.trakt.fail_at = None
        history_passes._state().failed.clear()
        await self.first_read()
        self.assertEqual(set(await self.fresh()), {str(e["id"]) for e in self.events})
        self.assertEqual(set((await self.fresh()).values()), {0})
        row = await self.row()
        self.assertIsNotNone(row.completed_at)
        self.assertNotIn("resume", row.kept)
        self.assertEqual(set(row.kept), {"gate", "counts"})
