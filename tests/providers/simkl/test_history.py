"""app/providers/simkl/history.py — Simkl's history pass, by Simkl's own rules.

WHAT HOLDS:
  - the first read is Simkl's documented first pull: the activities snapshot
    read BEFORE the whole library, in one call;
  - a play is an episode of an ENTRY, spelled with the entry's own coordinate,
    and the tvdb block an anime season-entry carries is the title's (`stated`);
  - `400 max_items` is a read that failed — the pass raises and writes nothing,
    never an empty history;
  - an ordinary pass is gated on the activities, reads only the lists that moved,
    each from its own previous stamp, and replaces each title it names whole;
    a removal stamp moving is answered by the ids-only listing;
  - every call is made one at a time;
  - a finished title that does not itemize leaves its stored plays alone.

No network: the transport's one entry point is an in-memory Simkl.
"""
from __future__ import annotations

import asyncio
import copy
import unittest
from unittest.mock import patch

from app.config import Settings
from app.providers.base import PassMode
from app.providers.simkl import history, transport
from tests.providers.trakt.test_history import MemorySink

SETTINGS = Settings(simkl_client_id="cid", simkl_access_token="token")


def at(day: int) -> str:
    return f"2026-10-{day:02d}T20:00:00Z"


def show(simkl: int, status: str, episodes, *, tmdb: int | None = None, tvdb=None) -> dict:
    """A library item; `episodes` is [(season, number, day)], `tvdb` maps an
    episode's own coordinate to the series' one."""
    seasons: dict[int, list] = {}
    for season, number, day in episodes:
        episode = {"number": number, "watched_at": at(day)}
        if tvdb and (season, number) in tvdb:
            series_season, series_number = tvdb[(season, number)]
            episode["tvdb"] = {"season": series_season, "episode": series_number}
        seasons.setdefault(season, []).append(episode)
    item = {"status": status, "show": {"title": f"Show {simkl}",
                                       "ids": {"simkl": simkl, "slug": f"s-{simkl}",
                                               "tmdb": tmdb or simkl + 1000}}}
    if seasons:
        item["seasons"] = [{"number": s, "episodes": eps} for s, eps in sorted(seasons.items())]
    return item


def movie(simkl: int, status: str, day: int | None) -> dict:
    return {"status": status, "last_watched_at": at(day) if day else None,
            "movie": {"title": f"Film {simkl}", "ids": {"simkl": simkl, "tmdb": simkl + 5000}}}


def lists(**stamps) -> dict:
    """Simkl's /sync/activities: a stamp per list, `None` for one never used."""
    blank = {status: None for status in ("watching", "completed", "hold", "dropped",
                                         "plantowatch")}
    out = {"tv_shows": {**blank, "all": "s0", "removed_from_list": None},
           "anime": {**blank, "all": None, "removed_from_list": None},
           "movies": {**blank, "all": "m0", "removed_from_list": None}}
    for key, value in stamps.items():
        catalogue, field = key.split("__")
        out[catalogue][field] = value
    return out


class FakeSimkl:
    """Simkl's activities, its whole library in one call, its lists (`date_from`
    returning only items marked moved), and its ids-only listing — recording the
    order of every call and how many were ever in flight at once."""

    def __init__(self, library: dict, activities: dict):
        self.library = library
        self.activities = activities
        self.moved: set[int] = set()
        self.asked: list[tuple[str, dict]] = []
        self.in_flight = self.most_in_flight = 0
        self.refuse: dict[str, Exception] = {}

    async def cached_get(self, client, settings, path, params, **kwargs):
        self.asked.append((path, dict(params)))
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0)
            if path in self.refuse:
                raise self.refuse[path]
            return self._answer(path, params)
        finally:
            self.in_flight -= 1

    def _answer(self, path, params):
        if path == "sync/activities":
            return copy.deepcopy(self.activities)
        if path == "sync/all-items/" and params.get("extended") == "simkl_ids_only":
            return {catalogue: [{(("movie" if catalogue == "movies" else "show")):
                                 {"ids": {"simkl": item[("movie" if catalogue == "movies"
                                                         else "show")]["ids"]["simkl"]}}}
                                for item in items]
                    for catalogue, items in self.library.items()}
        if path == "sync/all-items/":
            return copy.deepcopy(self.library)
        _, _, catalogue, status = path.split("/")
        body = "movie" if catalogue == "movies" else "show"
        items = [item for item in self.library.get(catalogue, []) if item["status"] == status
                 and ("date_from" not in params or item[body]["ids"]["simkl"] in self.moved)]
        return {catalogue: copy.deepcopy(items)}

    def paths(self) -> list[str]:
        return [path for path, _params in self.asked]


class SimklPassTestCase(unittest.IsolatedAsyncioTestCase):
    def simkl_with(self, library, activities) -> FakeSimkl:
        self.simkl = FakeSimkl(library, activities)
        patcher = patch.object(transport, "cached_get", self.simkl.cached_get)
        patcher.start()
        self.addCleanup(patcher.stop)
        return self.simkl

    async def run_pass(self, sink, kept=None, mode=PassMode.FIRST):
        return await history.pass_history(SETTINGS, sink, kept, mode=mode)


def _library() -> dict:
    return {
        "shows": [show(55, "watching", [(1, 1, 3), (1, 2, 4), (2, 1, 9)]),
                  show(66, "plantowatch", []),
                  show(77, "completed", [(1, 1, 1)])],
        "anime": [show(694485, "completed", [(1, 5, 6)], tmdb=1429,
                       tvdb={(1, 5): (3, 5)})],
        "movies": [movie(9, "completed", 7), movie(10, "plantowatch", None)],
    }


class TheFirstPullTests(SimklPassTestCase):
    async def test_the_activities_snapshot_comes_before_the_whole_library(self):
        simkl = self.simkl_with(_library(), lists(tv_shows__watching="w1"))
        kept = await self.run_pass(MemorySink())
        self.assertEqual(simkl.paths(), ["sync/activities", "sync/all-items/"])
        self.assertEqual(kept["activities"]["lists"]["shows"]["watching"], "w1")

    async def test_a_play_is_an_episode_of_its_entry_spelled_in_its_own_numbering(self):
        self.simkl_with(_library(), lists())
        sink = MemorySink()
        await self.run_pass(sink)
        self.assertEqual(set(sink.plays), {"55:S1E1", "55:S1E2", "55:S2E1", "77:S1E1",
                                           "694485:S1E5", "9:film"})
        anime = sink.plays["694485:S1E5"]
        self.assertEqual((anime.own_id, anime.season, anime.number, anime.stated),
                         ("694485", 1, 5, (3, 5)))
        self.assertEqual(anime.ids["tmdb"], 1429)
        self.assertIsNone(sink.plays["55:S1E1"].stated)
        self.assertEqual((sink.plays["9:film"].media, sink.plays["9:film"].season), ("movie", None))

    async def test_max_items_is_a_read_that_failed(self):
        simkl = self.simkl_with(_library(), lists())
        simkl.refuse["sync/all-items/"] = transport.SimklError(
            "Simkl API returned HTTP 400: max_items", 400)
        sink = MemorySink([history.HistoryPlay("55:S1E1", "show", 1, own_id="55", season=1,
                                               number=1)])
        with self.assertRaises(transport.SimklError):
            await self.run_pass(sink)
        self.assertEqual((set(sink.plays), sink.writes), ({"55:S1E1"}, 0))

    async def test_a_whole_read_empties_only_what_the_library_no_longer_holds(self):
        self.simkl_with(_library(), lists())
        stale = history.HistoryPlay("88:S1E1", "show", 1, own_id="88", season=1, number=1)
        sink = MemorySink([stale])
        await self.run_pass(sink, mode=PassMode.WHOLE)
        self.assertNotIn("88:S1E1", sink.plays)
        self.assertIn("55:S2E1", sink.plays)


class AnOrdinaryPassTests(SimklPassTestCase):
    async def _first(self, activities):
        simkl = self.simkl_with(_library(), activities)
        sink = MemorySink()
        kept = await self.run_pass(sink)
        simkl.asked.clear()
        return simkl, sink, kept

    async def test_an_unchanged_library_costs_its_one_call(self):
        simkl, sink, kept = await self._first(lists(tv_shows__watching="w1"))
        self.assertEqual(await self.run_pass(sink, kept, PassMode.NEWS), kept)
        self.assertEqual(simkl.paths(), ["sync/activities"])

    async def test_only_the_lists_that_moved_are_read_each_from_its_own_stamp(self):
        simkl, sink, kept = await self._first(lists(tv_shows__watching="w1",
                                                    tv_shows__completed="c1"))
        simkl.activities = lists(tv_shows__watching="w2", tv_shows__completed="c1",
                                 tv_shows__all="s1")
        simkl.library["shows"][0] = show(55, "watching", [(1, 1, 3), (2, 1, 9), (2, 2, 11)])
        simkl.moved = {55}
        kept = await self.run_pass(sink, kept, PassMode.NEWS)
        self.assertEqual(simkl.asked[1:], [("sync/all-items/shows/watching",
                                            {**dict(history.sync.LIBRARY_PARAMS),
                                             "date_from": "w1"})])
        # The title came back whole, so it is what is stored: S1E2 went.
        self.assertEqual({pid for pid in sink.plays if pid.startswith("55:")},
                         {"55:S1E1", "55:S2E1", "55:S2E2"})
        self.assertEqual(kept["activities"]["lists"]["shows"]["watching"], "w2")
        # The titles the moved lists named are ones the library holds — part of
        # it, so they can clear a removal mark and never make one.
        self.assertEqual(sink.listings[-1], ({"55"}, False))

    async def test_a_removal_is_found_by_the_ids_listing(self):
        simkl, sink, kept = await self._first(lists())
        del simkl.library["shows"][2]           # 77 removed from the library
        simkl.activities = lists(tv_shows__removed_from_list="r1", tv_shows__all="s1")
        await self.run_pass(sink, kept, PassMode.NEWS)
        self.assertIn(("sync/all-items/", {"extended": "simkl_ids_only"}), simkl.asked)
        self.assertNotIn("77:S1E1", sink.plays)
        self.assertIn("55:S1E1", sink.plays)
        # The ids-only listing is the whole library: what it no longer names is
        # what a removal mark is made from.
        held, whole = sink.listings[-1]
        self.assertTrue(whole)
        self.assertIn("55", held)
        self.assertNotIn("77", held)

    async def test_every_call_is_made_one_at_a_time(self):
        simkl, sink, kept = await self._first(lists(tv_shows__watching="w1",
                                                    tv_shows__completed="c1",
                                                    movies__completed="mc1"))
        simkl.activities = lists(tv_shows__watching="w2", tv_shows__completed="c2",
                                 movies__completed="mc2", movies__removed_from_list="r",
                                 tv_shows__all="s1")
        simkl.most_in_flight = 0
        await self.run_pass(sink, kept, PassMode.NEWS)
        self.assertGreaterEqual(len(simkl.asked), 5)
        self.assertEqual(simkl.most_in_flight, 1)

    async def test_a_title_that_says_none_watched_loses_its_plays_whatever_its_list(self):
        """Simkl keeps a title in `watching` with a count of none when every
        episode of it is unmarked (nine such titles in one real library)."""
        simkl, sink, kept = await self._first(lists(tv_shows__watching="w1"))
        simkl.library["shows"][0] = {"status": "watching", "watched_episodes_count": 0,
                                     "total_episodes_count": 78, "last_watched_at": None,
                                     "show": {"ids": {"simkl": 55}}}
        simkl.activities = lists(tv_shows__watching="w2", tv_shows__all="s1")
        simkl.moved = {55}
        await self.run_pass(sink, kept, PassMode.NEWS)
        self.assertFalse([pid for pid in sink.plays if pid.startswith("55:")])

    async def test_a_finished_title_that_does_not_itemize_keeps_its_plays(self):
        simkl, sink, kept = await self._first(lists(tv_shows__completed="c1"))
        simkl.library["shows"][2] = {"status": "completed", "not_aired_episodes_count": 0,
                                     "watched_episodes_count": 1, "total_episodes_count": 1,
                                     "show": {"ids": {"simkl": 77}}}
        simkl.activities = lists(tv_shows__completed="c2", tv_shows__all="s1")
        simkl.moved = {77}
        await self.run_pass(sink, kept, PassMode.NEWS)
        self.assertIn("77:S1E1", sink.plays)
        await self.run_pass(sink, mode=PassMode.WHOLE)
        self.assertIn("77:S1E1", sink.plays)


if __name__ == "__main__":
    unittest.main()
