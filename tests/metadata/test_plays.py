"""app/metadata/plays.py — every play a history source reports, and the two
writes that store them.

WHAT HOLDS:
  - the one unknown-date function: each source's placeholder dates (Trakt's 1970,
    Simkl's before 2000) are stored as no date;
  - an import is idempotent: the same plays twice write nothing the second time —
    no statement, no turn;
  - each writer's statement count is fixed: ten plays and a thousand are the same
    number of statements a turn, and a history larger than a turn is written in
    bounded turns;
  - `fresh` is set only by a change — an inserted play or a date moved later, and
    only when the write is news — and never cleared here;
  - a title's replace removes the plays the source no longer holds, and touches
    no other title or source;
  - every play's title is registered through the store's one way in, its entry
    filed in `service_ids`, and a play follows its service's entry: filed where
    the store files the entry, moved with it by merge.entry;
  - a play of an entry that is one season of its title is filed in the TITLE's
    numbering — stated, or named by the store — and held with no season where
    neither is known, until the store learns it;
  - the admin wipe clears the three tables, and deleting an account cascades;
  - the app's own plays are taken back one play or one season at a time, each
    delete exactly its scope in one statement, a service's refused; a write
    names the plays it inserted and no other;
  - the recent viewings page newest first with no gap and no repeat when a play
    arrives between pages, and a reference reads back the viewer's own play only.

No network.
"""
from __future__ import annotations

import calendar
from datetime import date
from typing import Any
from unittest.mock import patch

from app import auth, db, providers
from app.metadata import descriptions, holders, plays, tables
from tests.metadata.test_merge import _described, _fill, _simkl
from tests.support import DatabaseTestCase, put_listing, put_title, statements_per_transaction

T = 1_780_000_000          # a real date, 2026
DAY = 86_400


def _epoch(day: str) -> int:
    return calendar.timegm(date.fromisoformat(day).timetuple())


def trakt_play(play_id: int, show: int, season: int, number: int, *, at: int | None = T,
               tmdb: int | None = None) -> plays.Play:
    """One Trakt history entry of an episode of Trakt show `show`."""
    return plays.Play(str(play_id), "show", at, ids={"trakt": show, "tmdb": tmdb or show + 10_000},
                      own_id=str(show), season=season, number=number)


def simkl_play(own: int, season: int, number: int, *, at: int | None = T, tmdb: int = 1,
               stated: tuple[int, int] | None = None) -> plays.Play:
    """Simkl's library date of one episode of its entry `own` — one row per
    episode, spelled by its entry and coordinate."""
    return plays.Play(providers.entry_play_id(own, season, number), "show", at,
                      ids={"simkl": own, "tmdb": tmdb}, own_id=str(own), season=season,
                      number=number, stated=stated)


class PlaysTestCase(DatabaseTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        now = db.now()
        self.user_id = (await db.execute(
            "INSERT INTO users (username, created_at, updated_at) VALUES ('viewer', ?, ?)",
            (now, now))).lastrowid

    async def stored(self, source: str | None = None) -> list[dict]:
        where, params = ("WHERE source = ?", (source,)) if source else ("", ())
        return [dict(row) for row in await db.fetch_all(
            f"SELECT source, play_id, media, title_key, own_id, season, number, watched_at, "
            f"fresh FROM watch_plays {where} ORDER BY source, play_id", params)]

    async def by_play(self, source: str) -> dict[str, dict]:
        return {row["play_id"]: row for row in await self.stored(source)}


# ---------------------------------------------------------------------------
# a date that is no date
# ---------------------------------------------------------------------------

class TheUnknownDateTests(PlaysTestCase):
    def test_trakts_1970_and_simkls_before_2000_are_no_date(self):
        self.assertIsNone(plays.known_date("trakt", 0))
        self.assertIsNone(plays.known_date("trakt", _epoch("1970-07-01")))
        self.assertEqual(plays.known_date("trakt", _epoch("1971-01-01")), _epoch("1971-01-01"))
        self.assertIsNone(plays.known_date("simkl", 1))
        self.assertIsNone(plays.known_date("simkl", _epoch("1999-12-31")))
        self.assertEqual(plays.known_date("simkl", _epoch("2000-01-01")), _epoch("2000-01-01"))
        self.assertIsNone(plays.known_date("trakt", None))

    def test_a_play_made_here_has_no_placeholder(self):
        self.assertEqual(plays.known_date(providers.LOCAL_HISTORY, 0), 0)

    def test_an_unknown_source_is_an_error_never_a_fallback(self):
        with self.assertRaises(providers.UnknownHistorySource):
            plays.known_date("plex", T)

    async def test_a_write_asks_for_its_sources_declaration_once(self):
        """Not once a play: a first fill is tens of thousands of them, and the
        registry is walked whole for every question."""
        for write in (lambda: plays.upsert(self.user_id, "trakt", _history(50), news=False),
                      lambda: plays.replace_titles(self.user_id, "trakt", {
                          ("show", "7"): [trakt_play(n, 7, 1, n) for n in range(1, 30)]},
                          news=False)):
            with self.subTest(write=write), patch.object(
                    providers, "history_source", wraps=providers.history_source) as asked:
                await write()
                self.assertEqual(asked.call_count, 1)

    async def test_the_writer_stores_the_placeholder_as_no_date(self):
        await plays.upsert(self.user_id, "trakt", [trakt_play(1, 7, 1, 1, at=1)], news=False)
        await plays.upsert(self.user_id, "simkl",
                           [simkl_play(9, 1, 1, at=_epoch("1999-01-01"))], news=False)
        self.assertEqual([row["watched_at"] for row in await self.stored()], [None, None])


# ---------------------------------------------------------------------------
# which sources
# ---------------------------------------------------------------------------

class HistorySourcesTests(PlaysTestCase):
    def test_every_service_with_a_history_port_and_this_apps_own(self):
        found = providers.history_sources()
        self.assertEqual(list(found), ["trakt", "simkl", providers.LOCAL_HISTORY])
        self.assertTrue(found["trakt"].declared.keeps_play_log)
        self.assertFalse(found["simkl"].declared.keeps_play_log)
        local = found[providers.LOCAL_HISTORY].declared
        self.assertEqual((local.keeps_play_log, local.has_remote_pass, local.readable_back),
                         (True, False, False))

    def test_a_catalogue_with_no_history_is_not_one(self):
        with self.assertRaises(providers.UnknownHistorySource):
            providers.history_source("tmdb")

    async def test_the_apps_own_plays_are_stored(self):
        """A source no catalogue's group stands for — the app's own plays, of a
        show as of a film — is stored by the same writer, its title named by the
        key it was made on and its episode as stated (it names no season of any
        title, so nothing re-files it)."""
        written = await plays.upsert(self.user_id, providers.LOCAL_HISTORY, [
            plays.Play("a", "show", T, ids={"tmdb": 70}, title_key="show:tmdb:70",
                       season=2, number=3),
            plays.Play("b", "movie", T, ids={"tmdb": 603}, title_key="movie:tmdb:603")],
            news=False)
        self.assertEqual(written.inserted, 2)
        self.assertEqual({(row["title_key"], row["season"], row["number"])
                          for row in await self.stored()},
                         {("show:tmdb:70", 2, 3), ("movie:tmdb:603", None, None)})

    async def test_the_writers_refuse_an_unknown_source(self):
        with self.assertRaises(providers.UnknownHistorySource):
            await plays.upsert(self.user_id, "plex", [trakt_play(1, 7, 1, 1)], news=False)
        with self.assertRaises(providers.UnknownHistorySource):
            await plays.replace_titles(self.user_id, "plex", {}, news=False)


# ---------------------------------------------------------------------------
# idempotent, set-based, bounded
# ---------------------------------------------------------------------------

def _history(n: int, *, titles: int = 5, start: int = 1) -> list[plays.Play]:
    """`n` Trakt plays over `titles` shows."""
    return [trakt_play(start + at, 100 + at % titles, 1, at // titles + 1, at=T + at)
            for at in range(n)]


class AnImportIsIdempotentTests(PlaysTestCase):
    async def test_the_same_history_twice_writes_nothing_the_second_time(self):
        history = _history(30)
        first = await plays.upsert(self.user_id, "trakt", history, news=False)
        self.assertEqual(first.inserted, 30)
        before = await self.stored()
        with statements_per_transaction() as counts:
            again = await plays.upsert(self.user_id, "trakt", history, news=True)
        self.assertEqual(again, plays.Written())
        self.assertEqual(counts, [], "an unchanged import takes no turn at all")
        self.assertEqual(await self.stored(), before)

    async def test_a_title_replaced_with_what_it_holds_writes_nothing(self):
        history = _history(12, titles=1)
        await plays.replace_titles(self.user_id, "trakt", {("show", "100"): history}, news=False)
        with statements_per_transaction() as counts:
            again = await plays.replace_titles(self.user_id, "trakt",
                                               {("show", "100"): history}, news=True)
        self.assertEqual((again, counts), (plays.Written(), []))

    async def test_every_play_registers_its_title_and_files_its_entry(self):
        await plays.upsert(self.user_id, "trakt", [trakt_play(1, 7, 1, 1, tmdb=70)], news=False)
        self.assertEqual((await self.stored())[0]["title_key"], "show:tmdb:70")
        self.assertIsNotNone(await db.fetch_one(
            f"SELECT 1 FROM {tables.TITLES} WHERE title_key = 'show:tmdb:70'"))
        self.assertEqual(await db.fetch_value(
            f"SELECT title_key FROM {tables.SERVICE_IDS} WHERE source = 'trakt' "
            "AND media = 'show' AND service_id = '7'"), "show:tmdb:70")

    async def test_a_title_no_shared_id_names_is_the_services_own(self):
        play = plays.Play("1", "show", T, ids={"trakt": 7}, own_id="7", season=1, number=1)
        await plays.upsert(self.user_id, "trakt", [play], news=False)
        self.assertEqual((await self.stored())[0]["title_key"], "trakt:7")


class AWritersStatementsDoNotGrowTests(PlaysTestCase):
    async def counted(self, write) -> list[int]:
        with statements_per_transaction() as counts:
            await write()
        return counts

    async def test_an_upsert_of_ten_and_of_a_thousand(self):
        few = await self.counted(lambda: plays.upsert(
            self.user_id, "trakt", _history(10), news=True))
        many = await self.counted(lambda: plays.upsert(
            self.user_id, "trakt", _history(1000, titles=40, start=100), news=True))
        self.assertEqual(len(few), 1)
        self.assertEqual(few, many)

    async def test_a_rewrite_of_ten_and_of_a_thousand(self):
        await plays.upsert(self.user_id, "trakt", _history(1000, titles=40), news=False)
        few = await self.counted(lambda: plays.upsert(
            self.user_id, "trakt", [p._replace(watched_at=p.watched_at + DAY)
                                    for p in _history(10)], news=True))
        many = await self.counted(lambda: plays.upsert(
            self.user_id, "trakt", [p._replace(watched_at=p.watched_at + 2 * DAY)
                                    for p in _history(1000, titles=40)], news=True))
        self.assertEqual(few, many)

    async def test_a_replace_of_ten_and_of_a_thousand(self):
        await plays.replace_titles(self.user_id, "trakt", {
            ("show", "100"): _history(10, titles=1),
            ("show", "200"): [trakt_play(5000 + at, 200, 1, at + 1) for at in range(1000)]},
            news=False)
        few = await self.counted(lambda: plays.replace_titles(
            self.user_id, "trakt", {("show", "100"): _history(10, titles=1, start=50)},
            news=True))
        many = await self.counted(lambda: plays.replace_titles(
            self.user_id, "trakt",
            {("show", "200"): [trakt_play(9000 + at, 200, 1, at + 1) for at in range(1000)]},
            news=True))
        self.assertEqual(few, many)

    async def test_a_history_larger_than_a_turn_is_written_in_bounded_turns(self):
        with patch.object(plays, "TURN_PLAYS", 10):
            counts = await self.counted(lambda: plays.upsert(
                self.user_id, "trakt", _history(25), news=False))
        self.assertEqual(len(counts), 3)
        self.assertEqual(len(await self.stored()), 25)

    async def test_a_title_is_never_split_across_turns(self):
        with patch.object(plays, "TURN_PLAYS", 10):
            counts = await self.counted(lambda: plays.replace_titles(
                self.user_id, "trakt",
                {("show", "100"): _history(4, titles=1),
                 ("show", "200"): [trakt_play(500 + at, 200, 1, at + 1) for at in range(15)],
                 ("show", "300"): [trakt_play(900, 300, 1, 1)]}, news=False))
        self.assertEqual(len(counts), 3)


# ---------------------------------------------------------------------------
# fresh: only a change, and only news
# ---------------------------------------------------------------------------

class FreshIsSetOnlyByAChangeTests(PlaysTestCase):
    async def fresh(self) -> dict[str, int]:
        return {row["play_id"]: row["fresh"] for row in await self.stored()}

    async def test_a_first_fill_is_history_not_news(self):
        await plays.upsert(self.user_id, "trakt", _history(3), news=False)
        self.assertEqual(set((await self.fresh()).values()), {0})

    async def test_a_new_play_in_a_pass_is_news(self):
        await plays.upsert(self.user_id, "trakt", _history(3), news=False)
        written = await plays.upsert(self.user_id, "trakt", _history(4), news=True)
        self.assertEqual((written.inserted, written.fresh), (1, 1))
        self.assertEqual(await self.fresh(), {"1": 0, "2": 0, "3": 0, "4": 1})

    async def test_the_days_a_pass_reads_again_set_nothing(self):
        """An incremental read overlaps the day before; what it finds stored as it
        is raises nothing, or every pass would re-ask yesterday's questions."""
        await plays.upsert(self.user_id, "trakt", _history(3), news=True)
        await db.execute("UPDATE watch_plays SET fresh = 0")
        await plays.upsert(self.user_id, "trakt", _history(3), news=True)
        self.assertEqual(set((await self.fresh()).values()), {0})

    async def test_a_date_moved_later_is_news_and_earlier_is_not(self):
        """Simkl's one date per episode moving later is the episode watched again."""
        await plays.upsert(self.user_id, "simkl", [simkl_play(9, 1, 1), simkl_play(9, 1, 2)],
                           news=False)
        written = await plays.upsert(self.user_id, "simkl", [
            simkl_play(9, 1, 1, at=T + DAY), simkl_play(9, 1, 2, at=T - DAY)], news=True)
        self.assertEqual((written.updated, written.fresh), (2, 1))
        rows = await self.by_play("simkl")
        self.assertEqual((rows["9:S1E1"]["fresh"], rows["9:S1E1"]["watched_at"]), (1, T + DAY))
        self.assertEqual((rows["9:S1E2"]["fresh"], rows["9:S1E2"]["watched_at"]), (0, T - DAY))

    async def test_history_never_sets_it_and_never_clears_it(self):
        await plays.upsert(self.user_id, "trakt", _history(1), news=True)
        await plays.upsert(self.user_id, "trakt", [_history(1)[0]._replace(watched_at=T + DAY)],
                           news=False)
        self.assertEqual(await self.fresh(), {"1": 1})


# ---------------------------------------------------------------------------
# a title's plays replaced
# ---------------------------------------------------------------------------

class ATitlesPlaysReplacedTests(PlaysTestCase):
    async def test_a_play_the_source_no_longer_holds_goes(self):
        await plays.upsert(self.user_id, "trakt", _history(6, titles=2), news=False)
        written = await plays.replace_titles(self.user_id, "trakt", {
            ("show", "100"): [trakt_play(1, 100, 1, 1), trakt_play(77, 100, 2, 1, at=T + DAY)]},
            news=True)
        self.assertEqual((written.inserted, written.removed, written.fresh), (1, 2, 1))
        self.assertEqual(sorted(await self.by_play("trakt")), ["1", "2", "4", "6", "77"])

    async def test_an_empty_list_removes_the_title_and_nothing_else(self):
        await plays.upsert(self.user_id, "trakt", _history(4, titles=2), news=False)
        await plays.upsert(self.user_id, "simkl", [simkl_play(100, 1, 1)], news=False)
        await plays.replace_titles(self.user_id, "trakt", {("show", "100"): []}, news=True)
        self.assertEqual(sorted(await self.by_play("trakt")), ["2", "4"])
        self.assertEqual(sorted(await self.by_play("simkl")), ["100:S1E1"])

    async def test_a_film_is_its_own_title_beside_a_show_of_the_same_id(self):
        await plays.upsert(self.user_id, "trakt", [
            trakt_play(1, 100, 1, 1),
            plays.Play("2", "movie", T, ids={"trakt": 100, "tmdb": 5}, own_id="100")],
            news=False)
        await plays.replace_titles(self.user_id, "trakt", {("movie", "100"): []}, news=True)
        self.assertEqual(sorted(await self.by_play("trakt")), ["1"])

    async def test_a_play_of_another_title_is_refused(self):
        with self.assertRaises(ValueError):
            await plays.replace_titles(self.user_id, "trakt",
                                       {("show", "100"): [trakt_play(1, 200, 1, 1)]}, news=True)


# ---------------------------------------------------------------------------
# a play follows its service's entry
# ---------------------------------------------------------------------------

class APlayFollowsItsEntryTests(PlaysTestCase):
    async def test_a_play_files_where_the_store_files_its_entry(self):
        """Simkl names its entry 9 as TMDB's 1 in one place and 2 in another; the
        store holds the entry under 1, and a play of the entry is a play of the
        title the entry IS — its stated ids teach neither title anything."""
        await _fill("shows", [_simkl(9, 1, "Bake Off", "2026-10-01")])
        await plays.upsert(self.user_id, "simkl", [simkl_play(9, 1, 1, tmdb=2)], news=False)
        self.assertEqual((await self.stored())[0]["title_key"], "show:tmdb:1")
        self.assertIsNone(await db.fetch_one(
            f"SELECT 1 FROM {tables.TITLES} WHERE title_key = 'show:tmdb:2'"))

    async def test_an_entry_moved_by_its_services_own_answer_takes_its_plays(self):
        await _fill("shows", [_simkl(9, 1, "Bake Off", "2026-10-01")])
        await plays.upsert(self.user_id, "simkl", [simkl_play(9, 1, 1, tmdb=1)], news=False)
        await plays.upsert(self.user_id, "trakt", [trakt_play(1, 9, 1, 1, tmdb=1)], news=False)
        await _described(9, 2, "Bake Off")
        self.assertEqual({row["source"]: row["title_key"] for row in await self.stored()},
                         {"simkl": "show:tmdb:2", "trakt": "show:tmdb:1"})

    async def test_a_rekey_takes_every_play_of_the_title(self):
        await plays.upsert(self.user_id, "trakt", [plays.Play(
            "1", "show", T, ids={"trakt": 7, "tvdb": 4321}, own_id="7", season=1, number=1)],
            news=False)
        self.assertEqual((await self.stored())[0]["title_key"], "show:tvdb:4321")
        await plays.upsert(self.user_id, "trakt", [plays.Play(
            "2", "show", T, ids={"trakt": 7, "tvdb": 4321, "tmdb": 900}, own_id="7",
            season=1, number=2)], news=False)
        self.assertEqual({row["title_key"] for row in await self.stored()}, {"show:tmdb:900"})


# ---------------------------------------------------------------------------
# an entry that is one season of its title
# ---------------------------------------------------------------------------

SERIES = "show:tmdb:1429"


class AnEntryThatIsOneSeasonTests(PlaysTestCase):
    """Simkl files "Shingeki no Kyojin Season 3" (its entry 694485) as a title of
    its own numbered from season 1, carrying the series' shared ids — the store
    files it under the series, whose group is Simkl's entry 39687. Its S1E5 is
    the series' S3E5."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await db.transaction(lambda conn: put_title(conn, "simkl", "show", "39687", SERIES,
                                                    ids={"simkl": 39687, "tmdb": 1429}))

    def season3(self, number: int, **kwargs) -> plays.Play:
        return simkl_play(694485, 1, number, tmdb=1429, **kwargs)

    async def test_a_coordinate_the_service_states_is_the_titles(self):
        await plays.upsert(self.user_id, "simkl", [self.season3(5, stated=(3, 5))], news=False)
        row = (await self.stored())[0]
        self.assertEqual((row["title_key"], row["season"], row["number"]), (SERIES, 3, 5))
        self.assertEqual(row["play_id"], "694485:S1E5")

    async def test_a_season_the_store_names_is_the_titles(self):
        await db.transaction(lambda conn: (
            conn.execute(f"INSERT INTO {tables.SERVICE_IDS} (source, media, service_id, "
                         "title_key, is_primary) VALUES ('simkl', 'show', '694485', ?, 0)",
                         (SERIES,)),
            descriptions.write_named(conn, "simkl", [(SERIES, "694485", 3)])))
        await plays.upsert(self.user_id, "simkl", [self.season3(5)], news=False)
        self.assertEqual([(r["season"], r["number"]) for r in await self.stored()], [(3, 5)])

    async def test_an_unknown_season_is_held_until_the_store_learns_it(self):
        await plays.upsert(self.user_id, "simkl", [self.season3(5), self.season3(6)], news=False)
        self.assertEqual([(r["title_key"], r["season"], r["number"]) for r in await self.stored()],
                         [(SERIES, None, 5), (SERIES, None, 6)])
        await db.transaction(lambda conn: descriptions.write_named(
            conn, "simkl", [(SERIES, "694485", 3)]))
        self.assertEqual([(r["season"], r["number"]) for r in await self.stored()],
                         [(3, 5), (3, 6)])

    async def test_the_titles_own_entry_numbers_as_the_title(self):
        await plays.upsert(self.user_id, "simkl", [simkl_play(39687, 2, 4, tmdb=1429)],
                           news=False)
        self.assertEqual([(r["season"], r["number"]) for r in await self.stored()], [(2, 4)])

    async def test_a_service_that_names_no_seasons_numbers_as_the_title(self):
        await db.transaction(lambda conn: put_title(conn, "trakt", "show", "1", SERIES,
                                                    ids={"trakt": 1, "tmdb": 1429}))
        await plays.upsert(self.user_id, "trakt", [trakt_play(1, 2, 1, 5, tmdb=1429)],
                           news=False)
        self.assertEqual([(r["season"], r["number"]) for r in await self.stored()], [(1, 5)])

    async def test_a_held_play_of_another_season_of_the_entry_stays_held(self):
        await plays.upsert(self.user_id, "simkl", [simkl_play(694485, 0, 1, tmdb=1429)],
                           news=False)
        await db.transaction(lambda conn: descriptions.write_named(
            conn, "simkl", [(SERIES, "694485", 3)]))
        self.assertEqual([r["season"] for r in await self.stored()], [None])


# ---------------------------------------------------------------------------
# an entry whose title's group changes after its plays were filed
# ---------------------------------------------------------------------------

OLD, NEW = "show:tvdb:4321", "show:tmdb:900"


class AMergeDecidesItsEntriesPlaysAgainTests(PlaysTestCase):
    """Whether an entry is its title's group decides whether its own numbering is
    the title's — and both of the store's merges can change that after a play was
    filed. Each direction: an entry that stops being the group has its own S1E5
    held (or named), and a held entry left with no group beside it numbers as
    its title again."""

    async def seasons(self, own: str) -> list:
        return [(row["title_key"], row["season"], row["number"])
                for row in await self.stored("simkl") if row["own_id"] == own]

    async def rekey(self):
        await db.transaction(lambda conn: holders.repoint(conn, OLD, NEW, now=T))

    async def _two_groups(self, *, listings_of_66: int = 2):
        """Simkl's entry 55 is the group of the old key and 66 of the new; 66 is
        listed more, so it is the merged title's."""
        def _hold(conn):
            put_title(conn, "simkl", "show", "55", OLD)
            put_title(conn, "simkl", "show", "66", NEW)
            for number in range(1, listings_of_66 + 1):
                put_listing(conn, "simkl", "show", "66", "shows", NEW,
                            _epoch("2026-10-01") + number * DAY, season=1, number=number)
        await db.transaction(_hold)
        await plays.upsert(self.user_id, "simkl", [self.own(55, 1, 5), self.own(66, 1, 5)],
                           news=False)
        self.assertEqual(await self.seasons("55"), [(OLD, 1, 5)])

    @staticmethod
    def own(entry: int, season: int, number: int, **kwargs) -> plays.Play:
        """A play naming its entry by Simkl's own id alone, so the write files it
        where the store files the entry and re-keys nothing itself."""
        return simkl_play(entry, season, number, **kwargs)._replace(ids={"simkl": entry})

    async def test_a_rekey_that_demotes_an_entry_holds_its_plays(self):
        await self._two_groups()
        with self.assertLogs("app.metadata.merge", "WARNING"):
            await self.rekey()
        self.assertEqual(await self.seasons("55"), [(NEW, None, 5)])
        self.assertEqual(await self.seasons("66"), [(NEW, 1, 5)])

    async def test_a_demoted_entry_the_store_names_takes_that_season(self):
        await self._two_groups()
        await db.transaction(lambda conn: descriptions.write_named(conn, "simkl", [(OLD, "55", 2)]))
        with self.assertLogs("app.metadata.merge", "WARNING"):
            await self.rekey()
        self.assertEqual(await self.seasons("55"), [(NEW, 2, 5)])

    async def test_a_season_the_service_stated_is_left_as_it_said(self):
        await self._two_groups()
        await plays.upsert(self.user_id, "simkl", [self.own(55, 1, 6, stated=(3, 6))],
                           news=False)
        with self.assertLogs("app.metadata.merge", "WARNING"):
            await self.rekey()
        self.assertEqual(sorted(await self.seasons("55"), key=str), [(NEW, 3, 6), (NEW, None, 5)])

    async def test_an_entry_moved_beside_another_group_holds_its_plays(self):
        await _fill("shows", [_simkl(9, 1, "Bake Off", "2026-10-01")])
        await _fill("shows/new", [_simkl(8, 2, "Bake Off: The Professionals", "2026-11-01")])
        await plays.upsert(self.user_id, "simkl", [simkl_play(9, 1, 5, tmdb=1)], news=False)
        self.assertEqual(await self.seasons("9"), [("show:tmdb:1", 1, 5)])
        with self.assertLogs("app.metadata.merge", "WARNING"):
            await _described(9, 2, "Bake Off")
        self.assertEqual(await self.seasons("9"), [("show:tmdb:2", None, 5)])

    async def test_an_entry_left_with_no_group_beside_it_numbers_as_its_title(self):
        """Entry 9 is the group of TMDB's 1, with entry 7 filed beside it and its
        plays held; 9's own answer moves it to TMDB's 2, and 1 has no group of
        Simkl left — so 7's numbering is 1's again."""
        await _fill("shows", [_simkl(9, 1, "Bake Off", "2026-10-01")])
        await db.transaction(lambda conn: conn.execute(
            f"INSERT INTO {tables.SERVICE_IDS} (source, media, service_id, title_key, is_primary) "
            "VALUES ('simkl', 'show', '7', 'show:tmdb:1', 0)"))
        await plays.upsert(self.user_id, "simkl", [simkl_play(7, 1, 5, tmdb=1)], news=False)
        self.assertEqual(await self.seasons("7"), [("show:tmdb:1", None, 5)])
        await _described(9, 2, "Bake Off")
        self.assertEqual(await self.seasons("7"), [("show:tmdb:1", 1, 5)])


# ---------------------------------------------------------------------------
# what keeps a title alive, and what clears the tables
# ---------------------------------------------------------------------------

class RetentionAndWipeTests(PlaysTestCase):
    async def test_a_played_title_and_a_hidden_film_keep_their_words(self):
        await plays.upsert(self.user_id, "trakt", [trakt_play(1, 7, 1, 1, tmdb=70)], news=False)
        await db.execute("INSERT INTO distrakt_month_film_hides (user_id, month, title_key, "
                         "covered_until, created_at) VALUES (?, '2026-10', 'movie:tmdb:5', 1, 1)",
                         (self.user_id,))
        held = await db.run(holders.held_keys)
        self.assertTrue({"show:tmdb:70", "movie:tmdb:5"} <= held)

    async def test_the_admin_wipe_clears_all_three(self):
        await self._fill_all()
        await auth.wipe_user_data(self.user_id)
        self.assertEqual(await self._counts(), (0, 0, 0))

    async def test_deleting_the_account_deletes_its_history(self):
        await self._fill_all()
        await db.execute("DELETE FROM users WHERE id = ?", (self.user_id,))
        self.assertEqual(await self._counts(), (0, 0, 0))

    async def _fill_all(self):
        await plays.upsert(self.user_id, "trakt", _history(3), news=False)
        await db.execute("INSERT INTO watch_sweeps (user_id, source, account_id) "
                         "VALUES (?, 'trakt', 'me')", (self.user_id,))
        await db.execute("INSERT INTO distrakt_month_film_hides (user_id, month, title_key, "
                         "covered_until, created_at) VALUES (?, '2026-10', 'movie:tmdb:5', 1, 1)",
                         (self.user_id,))
        self.assertEqual(await self._counts(), (3, 1, 1))

    async def _counts(self) -> tuple:
        return tuple([await db.fetch_value(f"SELECT COUNT(*) FROM {table} WHERE user_id = ?",
                                           (self.user_id,))
                      for table in ("watch_plays", "watch_sweeps", "distrakt_month_film_hides")])


# ---------------------------------------------------------------------------
# the app's own plays taken back, and what a write inserted
# ---------------------------------------------------------------------------

LOCAL = providers.LOCAL_HISTORY
SHOW, FILM = "show:tmdb:70", "movie:tmdb:603"


def local_play(play_id: str, season: int | None, number: int | None, *,
               at: int | None = T, key: str = SHOW) -> plays.Play:
    """One of the app's own plays: an episode of the show, or the film where no
    episode is given."""
    media = "show" if number is not None else "movie"
    return plays.Play(play_id, media, at, ids={"tmdb": int(key.rsplit(":", 1)[1])},
                      title_key=key, season=season, number=number)


class _OwnPlaysTestCase(PlaysTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        now = db.now()
        self.other_id = (await db.execute(
            "INSERT INTO users (username, created_at, updated_at) VALUES ('other', ?, ?)",
            (now, now))).lastrowid

    async def left(self, user_id: int | None = None) -> set[tuple]:
        return {(row["source"], row["play_id"]) for row in await db.fetch_all(
            "SELECT source, play_id FROM watch_plays WHERE user_id = ?",
            (self.user_id if user_id is None else user_id,))}

    async def executed(self, action) -> tuple[Any, int]:
        """What `action` returns, and how many statements it sent through
        db.execute — a delete here is one, however many plays it takes."""
        with patch.object(db, "execute", wraps=db.execute) as sent:
            found = await action()
        return found, sent.call_count


class OneOfTheAppsOwnPlaysTakenBackTests(_OwnPlaysTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await plays.upsert(self.user_id, LOCAL, [
            local_play("e1", 1, 1), local_play("e2", 1, 2), local_play("e1-later", 1, 1, at=T + DAY),
            local_play("u1", 1, 1, at=None), local_play("u2", 1, 2, at=None),
            local_play("film", None, None, key=FILM)], news=False)
        await plays.upsert(self.user_id, "trakt", [trakt_play(1, 7, 1, 1, tmdb=70)], news=False)
        await plays.upsert(self.other_id, LOCAL, [local_play("e1", 1, 1)], news=False)

    async def test_an_episode_is_named_by_its_coordinate_and_instant(self):
        """Episode 2 watched at the same instant stays; so does a later viewing
        of episode 1, the service's play and the other viewer's."""
        gone, statements = await self.executed(lambda: plays.remove_held(
            self.user_id, LOCAL, SHOW, T, season=1, number=1))
        self.assertEqual((gone, statements), (1, 1))
        self.assertEqual(await self.left(), {(LOCAL, "e2"), (LOCAL, "e1-later"), (LOCAL, "u1"),
                                             (LOCAL, "u2"), (LOCAL, "film"), ("trakt", "1")})
        self.assertEqual(await self.left(self.other_id), {(LOCAL, "e1")})

    async def test_a_films_call_names_a_films_play_and_nothing_else(self):
        self.assertEqual(await plays.remove_held(self.user_id, LOCAL, SHOW, T), 0,
                         "a call with no episode named the show's episodes")
        self.assertEqual(await plays.remove_held(self.user_id, LOCAL, FILM, T), 1)
        self.assertNotIn((LOCAL, "film"), await self.left())

    async def test_an_undated_play_is_named_by_its_play_id(self):
        gone, statements = await self.executed(lambda: plays.remove_held(
            self.user_id, LOCAL, SHOW, None, season=1, number=1, play_id="u1"))
        self.assertEqual((gone, statements), (1, 1))
        self.assertEqual({play for _source, play in await self.left()},
                         {"e1", "e2", "e1-later", "u2", "film", "1"})
        with self.assertRaises(ValueError):
            await plays.remove_held(self.user_id, LOCAL, SHOW, None, season=1, number=2)
        self.assertEqual(await plays.remove_held(self.user_id, LOCAL, SHOW, None, season=1,
                                                 number=1, play_id="u2"), 0,
                         "a play id names its own episode only")

    async def test_a_services_play_is_refused(self):
        with self.assertRaises(plays.NotHeldHere):
            await plays.remove_held(self.user_id, "trakt", SHOW, T, season=1, number=1)
        self.assertIn(("trakt", "1"), await self.left())


class ASeasonOfTheAppsOwnPlaysTakenBackTests(_OwnPlaysTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await plays.upsert(self.user_id, LOCAL, [
            local_play("s1e1", 1, 1), local_play("s1e2", 1, 2, at=None),
            local_play("s1e1-again", 1, 1, at=T + DAY), local_play("s2e1", 2, 1)], news=False)
        await plays.upsert(self.user_id, "trakt", [trakt_play(1, 7, 1, 1, tmdb=70)], news=False)
        await plays.upsert(self.other_id, LOCAL, [local_play("s1e1", 1, 1)], news=False)

    async def test_it_takes_the_viewers_own_plays_of_that_season_alone(self):
        self.assertEqual(await plays.count_held_season(self.user_id, LOCAL, SHOW, 1), 3)
        gone, statements = await self.executed(lambda: plays.remove_held_season(
            self.user_id, LOCAL, SHOW, 1))
        self.assertEqual((gone, statements), (3, 1))
        self.assertEqual(await self.left(), {(LOCAL, "s2e1"), ("trakt", "1")})
        self.assertEqual(await self.left(self.other_id), {(LOCAL, "s1e1")})
        self.assertEqual(await plays.count_held_season(self.user_id, LOCAL, SHOW, 1), 0)

    async def test_one_statement_however_many(self):
        await plays.upsert(self.user_id, LOCAL, [local_play(f"many-{n}", 3, n % 20 + 1,
                                                            at=T + n) for n in range(60)],
                           news=False)
        gone, statements = await self.executed(lambda: plays.remove_held_season(
            self.user_id, LOCAL, SHOW, 3))
        self.assertEqual((gone, statements), (60, 1))

    async def test_a_services_plays_are_refused(self):
        for asked in (lambda: plays.count_held_season(self.user_id, "trakt", SHOW, 1),
                      lambda: plays.remove_held_season(self.user_id, "trakt", SHOW, 1)):
            with self.subTest(asked=asked), self.assertRaises(plays.NotHeldHere):
                await asked()
        self.assertIn(("trakt", "1"), await self.left())


class AWriteSaysWhichPlaysItInsertedTests(PlaysTestCase):
    async def test_only_the_plays_a_write_inserted(self):
        first = await plays.upsert(self.user_id, LOCAL, [local_play("a", 1, 1),
                                                         local_play("b", 1, 2)], news=True)
        self.assertEqual(first.inserted_ids, ("a", "b"))
        again = await plays.upsert(self.user_id, LOCAL, [
            local_play("a", 1, 1), local_play("b", 1, 2, at=T + DAY), local_play("c", 1, 3)],
            news=True)
        self.assertEqual((again.inserted_ids, again.inserted, again.updated), (("c",), 1, 1))
        unchanged = await plays.upsert(self.user_id, LOCAL, [local_play("c", 1, 3)], news=True)
        self.assertEqual(unchanged.inserted_ids, ())

    async def test_across_turns(self):
        with patch.object(plays, "TURN_PLAYS", 2):
            written = await plays.upsert(self.user_id, LOCAL, [
                local_play(f"p{n}", 1, n) for n in range(1, 6)], news=False)
        self.assertEqual(written.inserted_ids, ("p1", "p2", "p3", "p4", "p5"))


# ---------------------------------------------------------------------------
# a viewer's recent viewings, a page at a time
# ---------------------------------------------------------------------------

class TheRecentViewingsTests(_OwnPlaysTestCase):
    SOURCES = ("trakt", LOCAL)

    async def page(self, after=None, *, limit=4, sources=SOURCES, user_id=None):
        return await db.run(lambda conn: plays.recent(
            conn, self.user_id if user_id is None else user_id, sources, after=after,
            limit=limit))

    async def every_page(self, *, between=None) -> list[str]:
        seen, after, pages = [], None, 0
        while True:
            found = await self.page(after)
            seen += [play.play_id for play in found.plays]
            pages += 1
            if between is not None and pages == 1:
                await between()
            if found.after is None:
                return seen
            after = found.after

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # Ten dated plays, three of them at one instant, two sources; one undated,
        # one of a source not asked about, one of another viewer.
        await plays.upsert(self.user_id, LOCAL, [
            *(local_play(f"l{n}", 1, n, at=T + n * DAY) for n in range(1, 6)),
            local_play("same-a", 2, 1, at=T + 3 * DAY), local_play("same-b", 2, 2, at=T + 3 * DAY),
            local_play("undated", 3, 1, at=None)], news=False)
        await plays.upsert(self.user_id, "trakt", [
            trakt_play(n, 7, 1, n, at=T + n * DAY + 60, tmdb=70) for n in (1, 2, 4)],
            news=False)
        await plays.upsert(self.user_id, "simkl", [simkl_play(9, 1, 1, at=T + 9 * DAY)],
                           news=False)
        await plays.upsert(self.other_id, LOCAL, [local_play("theirs", 1, 1, at=T + 9 * DAY)],
                           news=False)

    async def test_newest_first_dated_only_and_only_the_sources_asked(self):
        seen = await self.every_page()
        self.assertEqual(len(seen), 10)
        self.assertEqual(seen[:3], ["l5", "4", "l4"])
        self.assertNotIn("undated", seen)
        self.assertFalse({"9:S1E1", "theirs"} & set(seen))
        stamps = [play.watched_at for play in (await self.page(limit=20)).plays]
        self.assertEqual(stamps, sorted(stamps, reverse=True))

    async def test_each_play_carries_its_source_and_play_id_as_its_reference(self):
        first = (await self.page()).plays[0]
        self.assertEqual((first.source, first.play_id, first.title_key, first.season,
                          first.number, first.watched_at), (LOCAL, "l5", SHOW, 1, 5, T + 5 * DAY))

    async def test_no_gaps_and_no_repeats_when_a_play_arrives_between_pages(self):
        async def arrive():
            await plays.upsert(self.user_id, LOCAL, [
                local_play("newest", 4, 1, at=T + 30 * DAY),
                local_play("backdated", 4, 2, at=T + DAY // 2)], news=True)
        seen = await self.every_page(between=arrive)
        self.assertEqual(len(seen), len(set(seen)), "a play was drawn twice")
        self.assertNotIn("newest", seen, "a play above the cursor moved what came after it")
        self.assertIn("backdated", seen)
        self.assertEqual(len(seen), 11)

    async def test_plays_of_one_instant_are_paged_through_whole(self):
        """Three plays share an instant; a page boundary between them loses none."""
        seen, after = [], None
        while True:
            found = await self.page(after, limit=1)
            seen += [play.play_id for play in found.plays]
            if found.after is None:
                break
            after = found.after
        self.assertEqual(len(seen), 10)
        self.assertTrue({"l3", "same-a", "same-b"} <= set(seen))

    async def test_a_page_is_one_statement_however_many_plays(self):
        statements: list[str] = []

        def traced(conn):
            conn.set_trace_callback(statements.append)
            try:
                return plays.recent(conn, self.user_id, self.SOURCES,
                                    after=plays.Cursor(T + 4 * DAY, 10 ** 9), limit=3)
            finally:
                conn.set_trace_callback(None)

        found = await db.run(traced)
        self.assertEqual(len(statements), 1)
        self.assertEqual(len(found.plays), 3)

    async def test_a_page_is_read_off_the_viewer_and_instant_index_with_no_sort(self):
        """ix_watch_plays_when's whole point: the order and the cursor are the
        index's own, so neither page sorts a viewer's plays (MEASURED on a copy of
        dev, 45,791 plays: 18.5 ms a page sorting, 0.09 ms off the index)."""
        def plan(sql, **extra):
            return db.run(lambda conn: [row[3] for row in conn.execute(
                f"EXPLAIN QUERY PLAN {sql}",
                {"user": self.user_id, "sources": '["trakt"]', "limit": 11, **extra})])

        for steps in (await plan(plays._RECENT_FIRST_SQL),
                      await plan(plays._RECENT_AFTER_SQL, at=T, rowid=1)):
            with self.subTest(steps=steps):
                self.assertTrue(any("USING INDEX ix_watch_plays_when" in step
                                    for step in steps))
                self.assertFalse([step for step in steps if "TEMP B-TREE" in step])

    async def test_a_reference_reads_back_only_the_viewers_own_dated_play(self):
        def read(user_id, source, play_id):
            return db.run(lambda conn: plays.viewed(conn, user_id, source, play_id))
        mine = await read(self.user_id, LOCAL, "l2")
        self.assertEqual((mine.play_id, mine.watched_at), ("l2", T + 2 * DAY))
        self.assertIsNone(await read(self.user_id, LOCAL, "theirs"))
        self.assertIsNone(await read(self.other_id, LOCAL, "l2"), "another viewer's was read")
        self.assertIsNone(await read(self.user_id, "trakt", "l2"), "the source is part of it")
        self.assertIsNone(await read(self.user_id, LOCAL, "undated"))


class APlayIdSpellingTests(PlaysTestCase):
    def test_a_play_id_spells_its_entry_and_coordinate(self):
        self.assertEqual(providers.entry_play_id(9, 2, 5), "9:S2E5")
        self.assertEqual(providers.entry_play_id("9", None, None), "9:film")
