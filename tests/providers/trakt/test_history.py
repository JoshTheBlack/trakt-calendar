"""app/providers/trakt/history.py — Trakt's history pass.

WHAT HOLDS:
  - a first read stores every play, the snapshot the next pass compares against
    taken BEFORE its first page;
  - every page is asked for by instant: a bulk instant larger than a page is read
    whole, and a play removed part-way through a read skips nothing;
  - a first read cut short resumes from the oldest instant it stored, inclusively,
    and misses nothing at a bulk instant;
  - a pass spends at most half a person's reads in any five minutes, and a larger
    history carries on into the next window;
  - a whole re-read replaces every title read and empties every title stored and
    not read — and cut short it changes nothing;
  - an ordinary pass is gated, reads the log from the newest stored play less a
    day, and re-reads (paging past a page) exactly the titles whose count moved
    since the PREVIOUS sweep, so a removed play goes and a counter that disagrees
    with the log for ever costs nothing.

No network: the transport's sender and the activity read are an in-memory Trakt.
"""
from __future__ import annotations

import asyncio
import math
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx

from app.config import Settings
from app.providers.base import PassMode
from app.providers.trakt import history, sync, transport

T0 = 1_780_000_000          # 2026-05-28
SETTINGS = Settings(trakt_client_id="cid", trakt_access_token="token")


def iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def episode(event_id: int, show: int, season: int, number: int, at: int) -> dict:
    return {"id": event_id, "watched_at": iso(at), "action": "watch", "type": "episode",
            "episode": {"season": season, "number": number, "ids": {"trakt": event_id * 7}},
            "show": {"title": f"Show {show}", "ids": {"trakt": show, "tmdb": show + 10_000,
                                                      "slug": f"show-{show}"}}}


def film(event_id: int, movie: int, at: int) -> dict:
    return {"id": event_id, "watched_at": iso(at), "action": "watch", "type": "movie",
            "movie": {"title": f"Film {movie}", "ids": {"trakt": movie, "tmdb": movie + 50_000}}}


class FakeTrakt:
    """Trakt's history, play counts and activity stamps, as measured: newest
    first, `start_at` / `end_at` both inclusive, ties at one instant by id, a
    page count header on every page, and a show with no plays left gone from the
    count sweep."""

    def __init__(self, events, *, page=history.PAGE):
        self.events = list(events)
        self.page = page
        self.asked: list[str] = []
        self.counter: dict[tuple[str, int], int] = {}   # a counter that disagrees with the log
        self.gate = {"episodes": {"watched_at": "a"}, "movies": {"watched_at": "a"}}
        self.fail_at: int | None = None     # fail the nth history page asked
        self.status = 503
        self.between_pages = None           # called after each history page is answered
        self.history_pages = 0

    async def activities(self, settings):
        self.asked.append("sync/last_activities")
        return {key: dict(value) for key, value in self.gate.items()}

    async def send(self, client, method, url, *, headers=None, json=None, timeout=None):
        parts = urlsplit(url)
        path = parts.path.lstrip("/")
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        self.asked.append(f"{path}?{parts.query}")
        if path.startswith("users/me/history"):
            return self._history(path, query)
        if path.startswith("sync/watched/"):
            return self._counts(path.rsplit("/", 1)[1], query)
        raise AssertionError(f"unexpected {url}")

    def _history(self, path, query):
        self.history_pages += 1
        if self.fail_at is not None and self.history_pages == self.fail_at:
            return httpx.Response(self.status, text="down")
        rows = self.events
        rest = path[len("users/me/history"):].strip("/")
        if rest:
            kind, own = rest.split("/")
            body = "show" if kind == "shows" else "movie"
            rows = [e for e in rows if body in e and e[body]["ids"]["trakt"] == int(own)]
        if "start_at" in query:
            rows = [e for e in rows if e["watched_at"] >= query["start_at"]]
        if "end_at" in query:
            rows = [e for e in rows if e["watched_at"] <= query["end_at"]]
        rows = sorted(rows, key=lambda e: (e["watched_at"], e["id"]), reverse=True)
        limit = min(int(query.get("limit", 10)), self.page)
        number = int(query.get("page", 1))
        pages = max(1, math.ceil(len(rows) / limit))
        answer = rows[(number - 1) * limit:number * limit]
        response = httpx.Response(200, json=answer,
                                  headers={"x-pagination-page-count": str(pages)})
        if self.between_pages is not None:
            self.between_pages(self)
        return response

    def _counts(self, kind, query):
        body = "show" if kind == "shows" else "movie"
        plays: dict[int, int] = {}
        for event in self.events:
            if body in event:
                plays[event[body]["ids"]["trakt"]] = plays.get(event[body]["ids"]["trakt"], 0) + 1
        for (media, own), count in self.counter.items():
            if media == body and own in plays:
                plays[own] = count
        rows = [{"plays": count, body: {"ids": {"trakt": own}}} for own, count in sorted(plays.items())]
        return httpx.Response(200, json=rows, headers={"x-pagination-page-count": "1"})

    def pages_asked(self) -> list[str]:
        return [ask for ask in self.asked if ask.startswith("users/me/history")]


class MemorySink:
    """base.HistorySink over a dict, as the store keeps plays: by play id."""

    def __init__(self, plays=()):
        self.plays = {play.play_id: play for play in plays}
        self.checkpoints: list[dict] = []
        self.listings: list[tuple[set, bool]] = []
        self.progress: list[tuple[int, int, int | None]] = []
        self.writes = 0

    async def upsert(self, plays):
        self.writes += 1
        self.plays.update({play.play_id: play for play in plays})

    async def replace_titles(self, titles):
        self.writes += 1
        for key, plays in titles.items():
            self.plays = {pid: p for pid, p in self.plays.items() if (p.media, p.own_id) != key}
            self.plays.update({play.play_id: play for play in plays})

    async def retire_absent(self, held):
        self.writes += 1
        held = set(held)
        self.plays = {pid: p for pid, p in self.plays.items() if (p.media, p.own_id) in held}

    async def newest(self):
        dated = [p.watched_at for p in self.plays.values() if p.watched_at is not None]
        return max(dated) if dated else None

    async def checkpoint(self, kept):
        self.checkpoints.append(dict(kept))

    async def listed(self, held, *, whole):
        self.listings.append((set(held), whole))

    async def reading(self, *, pages, plays, oldest):
        self.progress.append((pages, plays, oldest))

    def ids(self) -> set[str]:
        return set(self.plays)


async def _no_wait(settings):
    return None


class TraktPassTestCase(unittest.IsolatedAsyncioTestCase):
    """Every pass here runs against `self.trakt`, unpaced (pacing has its own
    test) and with ten plays a page, so a bulk instant and a page boundary cost
    tens of plays rather than hundreds."""

    page = 10

    def trakt_with(self, events) -> FakeTrakt:
        self.trakt = FakeTrakt(events, page=self.page)
        for patcher in (patch.object(transport, "send_or_unavailable", self.trakt.send),
                        patch.object(transport, "shared_client", lambda: None),
                        patch.object(sync, "fetch_last_activities", self.trakt.activities),
                        patch.object(history, "_paced", _no_wait),
                        patch.object(history, "PAGE", self.page)):
            patcher.start()
            self.addCleanup(patcher.stop)
        return self.trakt

    async def run_pass(self, sink, kept=None, mode=PassMode.FIRST):
        return await history.pass_history(SETTINGS, sink, kept, mode=mode)


def _log(n: int, *, start: int = 1, shows: int = 5, at: int = T0) -> list[dict]:
    """`n` plays an hour apart, newest last, over `shows` shows."""
    return [episode(start + i, 100 + i % shows, 1, i + 1, at + i * 3600) for i in range(n)]


class TheFirstReadTests(TraktPassTestCase):
    async def test_every_play_is_stored_with_the_entry_and_title_ids(self):
        self.trakt_with(_log(37) + [film(500, 9, T0 + 99)])
        sink = MemorySink()
        kept = await self.run_pass(sink)
        self.assertEqual(sink.ids(), {str(i) for i in range(1, 38)} | {"500"})
        play = sink.plays["3"]
        self.assertEqual((play.media, play.own_id, play.season, play.number, play.watched_at),
                         ("show", "102", 1, 3, T0 + 2 * 3600))
        self.assertEqual(play.ids["tmdb"], 10_102)
        self.assertEqual((sink.plays["500"].media, sink.plays["500"].own_id), ("movie", "9"))
        self.assertNotIn("resume", kept)

    async def test_the_snapshot_is_taken_before_the_first_page(self):
        trakt = self.trakt_with(_log(25))
        kept = await self.run_pass(MemorySink())
        first_page = next(at for at, ask in enumerate(trakt.asked) if ask.startswith("users/me"))
        self.assertTrue(all(not ask.startswith("users/me") for ask in trakt.asked[:first_page]))
        self.assertIn("sync/last_activities", trakt.asked[:first_page])
        self.assertTrue(any(ask.startswith("sync/watched/shows") for ask in trakt.asked[:first_page]))
        self.assertTrue(any(ask.startswith("sync/watched/movies") for ask in trakt.asked[:first_page]))
        self.assertEqual(kept["counts"]["show"], {"100": 5, "101": 5, "102": 5, "103": 5, "104": 5})
        self.assertEqual(kept["gate"], {"episodes": "a", "movies": "a"})

    async def test_a_snapshot_that_lost_a_page_is_not_one(self):
        trakt = self.trakt_with(_log(5))
        real = trakt._counts

        def failing(kind, query):
            return httpx.Response(500, text="no") if kind == "movies" else real(kind, query)

        trakt._counts = failing
        sink = MemorySink()
        with self.assertRaises(transport.TraktError):
            await self.run_pass(sink)
        self.assertEqual(sink.ids(), set())

    async def test_every_page_is_asked_for_by_instant(self):
        trakt = self.trakt_with(_log(25))
        await self.run_pass(MemorySink())
        pages = trakt.pages_asked()
        self.assertNotIn("end_at", pages[0])
        self.assertTrue(all("end_at" in ask and "page=1&" in ask + "&" for ask in pages[1:]))

    async def test_an_instant_larger_than_a_page_is_read_whole(self):
        bulk = [episode(1000 + i, 300, 2, i + 1, T0 + 50) for i in range(23)]
        self.trakt_with(_log(8, at=T0 + 100) + bulk + _log(6, start=2000, at=T0 - 9000))
        sink = MemorySink()
        await self.run_pass(sink)
        self.assertEqual(len(sink.plays), 8 + 23 + 6)

    async def test_a_play_removed_part_way_through_skips_nothing(self):
        """Offsets move when a play goes; instants do not."""
        events = _log(30)
        trakt = self.trakt_with(events)
        removed = events[-3]                 # on the first page (newest first)

        def remove_once(fake):
            if removed in fake.events:
                fake.events.remove(removed)

        trakt.between_pages = remove_once
        sink = MemorySink()
        await self.run_pass(sink)
        self.assertEqual(sink.ids(), {str(e["id"]) for e in events})


class AFirstReadCutShortTests(TraktPassTestCase):
    async def test_it_resumes_where_it_stopped_and_misses_nothing_at_a_bulk_instant(self):
        """The cut falls inside an instant carrying more plays than a page — the
        resume asks from that instant again, inclusively, and the plays of it
        the first attempt never saw are read."""
        bulk = [episode(1000 + i, 300, 2, i + 1, T0 + 50) for i in range(17)]
        events = _log(15, at=T0 + 100) + bulk + _log(12, start=2000, at=T0 - 90_000)
        trakt = self.trakt_with(events)
        trakt.fail_at = 3                       # pages 1 and 2 read, then it fails
        sink = MemorySink()
        with self.assertRaises(transport.TraktError):
            await self.run_pass(sink)
        stored_before = sink.ids()
        self.assertLess(len(stored_before), len(events))
        kept = sink.checkpoints[-1]
        self.assertEqual(datetime.fromisoformat(kept["resume"]["end_at"].replace("Z", "+00:00"))
                         .timestamp(), min(p.watched_at for p in sink.plays.values()))
        trakt.fail_at = None
        await self.run_pass(sink, kept)
        self.assertEqual(sink.ids(), {str(e["id"]) for e in events})

    async def test_a_resumed_read_asks_again_only_from_the_last_instant_stored(self):
        trakt = self.trakt_with(_log(40))
        trakt.fail_at = 3
        sink = MemorySink()
        with self.assertRaises(transport.TraktError):
            await self.run_pass(sink)
        trakt.asked.clear()
        await self.run_pass(sink, sink.checkpoints[-1])
        self.assertIn("end_at=", trakt.pages_asked()[0])
        self.assertFalse(any(ask.startswith("sync/") for ask in trakt.asked),
                         "a resumed read takes no second snapshot")
        self.assertEqual(len(sink.plays), 40)


class APassSpendsHalfAPersonsReadsTests(unittest.IsolatedAsyncioTestCase):
    async def test_half_the_budget_in_any_five_minutes_and_the_rest_in_the_next(self):
        waits: list[float] = []

        async def recorded(seconds):
            waits.append(seconds)

        history._pass_pacers.clear()
        with patch.object(history.asyncio, "sleep", recorded):
            for _ in range(400):
                await history._paced(SETTINGS)
        # Each read leaves after its wait (the clock barely moves in between):
        # those leaving inside the first window are exactly half the budget, and
        # every later one is still sent, in the windows after.
        leaving = [0.0] * (400 - len(waits)) + waits
        first_window = sum(1 for wait in leaving if wait < transport.GET_PERIOD)
        self.assertEqual(history.PASS_GET_LIMIT, transport.GET_LIMIT // 2)
        self.assertLessEqual(first_window, history.PASS_GET_LIMIT)
        self.assertGreaterEqual(first_window, history.PASS_GET_LIMIT - 1)
        self.assertEqual(len(leaving), 400)
        self.assertGreater(max(leaving), transport.GET_PERIOD)

    async def test_the_burst_a_page_reads_from_is_left_half_full(self):
        waits: list[float] = []

        async def recorded(seconds):
            waits.append(seconds)

        history._pass_pacers.clear()
        with patch.object(history.asyncio, "sleep", recorded):
            for _ in range(history.PASS_GET_BURST):
                await history._paced(SETTINGS)
        self.assertEqual(waits, [])
        self.assertLessEqual(history.PASS_GET_BURST, transport.GET_BURST // 2)


class AWholeReadTests(TraktPassTestCase):
    async def test_it_stores_exactly_what_trakt_holds(self):
        events = _log(20)
        self.trakt_with(events)
        stale = [history.HistoryPlay("9999", "show", T0, own_id="100", season=1, number=99),
                 history.HistoryPlay("8888", "show", T0, own_id="777", season=1, number=1)]
        kept_plays = [history._play(e) for e in events]
        sink = MemorySink(kept_plays + stale)
        kept = await self.run_pass(sink, mode=PassMode.WHOLE)
        self.assertEqual(sink.ids(), {str(e["id"]) for e in events})
        self.assertIn("counts", kept)

    async def test_it_says_how_far_it_has_got_page_by_page(self):
        """The status line's count: pages read, the DISTINCT plays in them —
        a page asked by instant repeats the one it shares with the page before
        — and the oldest instant reached, after every page, before anything is
        stored."""
        self.trakt_with(_log(25))
        sink = MemorySink()
        await self.run_pass(sink, mode=PassMode.WHOLE)
        self.assertEqual([(pages, plays) for pages, plays, _oldest in sink.progress],
                         [(1, 10), (2, 19), (3, 25)])
        self.assertEqual(sink.progress[-1][2], T0)

    async def test_cut_short_it_has_changed_nothing(self):
        trakt = self.trakt_with(_log(30))
        trakt.fail_at = 2
        before = [history.HistoryPlay("9999", "show", T0, own_id="100", season=1, number=99)]
        sink = MemorySink(before)
        with self.assertRaises(transport.TraktError):
            await self.run_pass(sink, mode=PassMode.WHOLE)
        self.assertEqual((sink.ids(), sink.writes), ({"9999"}, 0))


class AnOrdinaryPassTests(TraktPassTestCase):
    async def _filled(self, events):
        trakt = self.trakt_with(events)
        sink = MemorySink()
        kept = await self.run_pass(sink)
        trakt.asked.clear()
        return trakt, sink, kept

    async def test_an_unchanged_history_costs_its_one_call(self):
        trakt, sink, kept = await self._filled(_log(12))
        writes = sink.writes
        self.assertEqual(await self.run_pass(sink, kept, PassMode.NEWS), kept)
        self.assertEqual((trakt.asked, sink.writes), (["sync/last_activities"], writes))

    async def test_it_reads_from_the_newest_play_less_a_day(self):
        trakt, sink, kept = await self._filled(_log(12))
        trakt.events.append(episode(77, 100, 2, 1, T0 + 12 * 3600))
        trakt.gate["episodes"]["watched_at"] = "b"
        kept = await self.run_pass(sink, kept, PassMode.NEWS)
        newest = T0 + 11 * 3600
        self.assertIn(f"start_at={iso(newest - 86_400)}".replace(":", "%3A"),
                      trakt.pages_asked()[0])
        self.assertIn("77", sink.ids())
        self.assertEqual(kept["gate"], {"episodes": "b", "movies": "a"})

    async def test_a_count_that_moved_rereads_the_title_and_a_removed_play_goes(self):
        events = _log(12)
        trakt, sink, kept = await self._filled(events)
        gone = next(e for e in events if e["show"]["ids"]["trakt"] == 101)
        trakt.events.remove(gone)
        trakt.gate["episodes"]["watched_at"] = "b"
        await self.run_pass(sink, kept, PassMode.NEWS)
        self.assertNotIn(str(gone["id"]), sink.ids())
        reread = [ask for ask in trakt.asked if "/shows/" in ask]
        self.assertEqual(reread, [ask for ask in reread if ask.startswith("users/me/history/shows/101")])
        self.assertTrue(reread)

    async def test_a_counter_that_disagrees_with_the_log_for_ever_costs_nothing(self):
        """Trakt's own counter is off for some titles for good (American Dad: 392
        against 390 plays logged). Compared with the previous sweep, never with
        the stored plays, it moves nothing."""
        trakt = self.trakt_with(_log(12))
        trakt.counter[("show", 102)] = 392
        sink = MemorySink()
        kept = await self.run_pass(sink)
        trakt.asked.clear()
        trakt.gate["movies"]["watched_at"] = "b"
        await self.run_pass(sink, kept, PassMode.NEWS)
        self.assertFalse([ask for ask in trakt.asked if "/shows/" in ask])

    async def test_a_titles_reread_reads_past_a_page(self):
        events = [episode(i, 400, 1 + i // 30, i % 30 + 1, T0 + i * 60) for i in range(1, 35)]
        trakt, sink, kept = await self._filled(events)
        sink.plays.pop("5")                     # as if a removal had been seen
        trakt.counter[("show", 400)] = 99
        trakt.gate["episodes"]["watched_at"] = "b"
        await self.run_pass(sink, kept, PassMode.NEWS)
        self.assertEqual(len([ask for ask in trakt.asked if "/shows/400" in ask]), 4)
        self.assertIn("5", sink.ids())

    async def test_a_title_the_log_touched_keeps_an_unsettled_count(self):
        """Trakt's counter can lag its log by seconds, and a count stored mid-lag
        could equal the count after the plays were taken away again."""
        trakt, sink, kept = await self._filled(_log(10))
        trakt.events.append(episode(88, 103, 3, 1, T0 + 20 * 3600))
        trakt.gate["episodes"]["watched_at"] = "b"
        kept = await self.run_pass(sink, kept, PassMode.NEWS)
        self.assertEqual(kept["counts"]["show"]["103"], history._UNSETTLED)
        self.assertEqual(kept["counts"]["show"]["104"], 2)

    async def test_a_new_titles_plays_all_removed_before_the_next_pass_go(self):
        """A title new to the log, its count not trusted yet, then every play of
        it removed at Trakt before the next pass: it is in neither the counts that
        pass compares with nor its sweep — unless the count it was kept with says
        it is unsettled, which the vanished title still differs from."""
        trakt, sink, kept = await self._filled(_log(10))
        new = episode(88, 555, 1, 1, T0 + 20 * 3600)
        trakt.events.append(new)
        trakt.gate["episodes"]["watched_at"] = "b"
        kept = await self.run_pass(sink, kept, PassMode.NEWS)
        self.assertIn("88", sink.ids())
        trakt.events.remove(new)
        trakt.gate["episodes"]["watched_at"] = "c"
        trakt.asked.clear()
        kept = await self.run_pass(sink, kept, PassMode.NEWS)
        self.assertNotIn("88", sink.ids())
        self.assertTrue([ask for ask in trakt.asked if ask.startswith("users/me/history/shows/555")])
        self.assertNotIn("555", kept["counts"]["show"])

    async def test_a_sweep_that_lost_a_page_keeps_the_previous_gate_and_counts(self):
        trakt, sink, kept = await self._filled(_log(10))
        real = trakt._counts

        def partial(kind, query):
            answer = real(kind, query)
            return httpx.Response(200, json=answer.json(),
                                  headers={"x-pagination-page-count": "2"}) \
                if query.get("page") == "1" else httpx.Response(500, text="no")

        trakt._counts = partial
        trakt.gate["episodes"]["watched_at"] = "b"
        after = await self.run_pass(sink, kept, PassMode.NEWS)
        self.assertEqual((after["gate"], after["counts"]), (kept["gate"], kept["counts"]))

    async def test_a_refused_credential_on_a_reread_ends_the_pass(self):
        trakt, sink, kept = await self._filled(_log(10))
        trakt.counter[("show", 100)] = 50
        trakt.gate["episodes"]["watched_at"] = "b"
        real = trakt._history

        def refused(path, query):
            return httpx.Response(401, text="no") if "/shows/" in path else real(path, query)

        trakt._history = refused
        with self.assertRaises(transport.TraktError):
            await self.run_pass(sink, kept, PassMode.NEWS)


if __name__ == "__main__":
    unittest.main()
