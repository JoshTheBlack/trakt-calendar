"""app/metadata/merge.py — two of the store's titles becoming one, and one
service's entry moving from one title to another.

A RE-KEY MERGES ROWS, each service's group decided on its own: a group only one
title has is the merged title's; where both have one the entry with the most
listings is the title's group and the other a `service_ids` row, its words
logged and not kept. NO LISTING IS LOST: two services' listings of one episode
are one row, one service's two of one episode a listing and its repeat, and a
listing naming no full episode is re-decided against the merged title's
numbered ones.

AN ENTRY MOVES WITH ITS OWN ID, driven here the way it happens — the service's
own answer about the title stating another shared id for the same own id — and
the title it lands on keeps its own group if it has one. A LISTING'S COPY OF THE
IDS NEVER MOVES ONE, whichever way it points (app/metadata/__init__.py's
`plan_records`): Simkl's own calendar files name one entry as two TMDB titles a
month apart.

No network.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from app import db
from app.calendar import entries
from app.metadata import descriptions, merge, tables
from app.providers.base import Media, Record, Source
from tests.metadata.test_panel import _answer
from tests.support import (DatabaseTestCase, listings, put_listing, put_season, put_title,
                           season_group, title_group)

NOW = 1_800_000_000
OLD, NEW = "show:tvdb:4321", "show:tmdb:900"
SPAN = (date(2026, 1, 1), date(2027, 1, 1))


def at(day: str, hour: int = 20) -> float:
    return datetime.fromisoformat(day).replace(hour=hour, tzinfo=timezone.utc).timestamp()


async def _ids(source: str) -> dict[str, tuple[str, int]]:
    return {row["service_id"]: (row["title_key"], row["is_primary"]) for row in await db.fetch_all(
        f"SELECT * FROM {tables.SERVICE_IDS} WHERE source = ?", (source,))}


async def _row(key: str, unit: str) -> dict | None:
    found = await db.fetch_one(f"SELECT * FROM {tables.EPISODES} WHERE title_key = ? AND unit = ?",
                               (key, unit))
    return dict(found) if found is not None else None


async def _units(key: str) -> list[str]:
    return [row["unit"] for row in await db.fetch_all(
        f"SELECT unit FROM {tables.EPISODES} WHERE title_key = ? ORDER BY unit", (key,))]


class ARekeyMergesEachServicesGroupTests(DatabaseTestCase):

    async def merge(self):
        return await db.transaction(lambda conn: merge.titles(conn, OLD, NEW, now=NOW))

    async def test_a_group_only_the_old_key_has_becomes_the_merged_titles(self):
        def _hold(conn):
            put_title(conn, "simkl", "show", "55", OLD, title="Old Words")
            put_season(conn, "simkl", OLD, 1, episode_count=8)
            put_listing(conn, "simkl", "show", "55", "shows", OLD, at("2026-10-01"),
                        season=1, number=1)
            put_title(conn, "trakt", "show", "t", NEW, ids={"trakt": 7}, title="Trakt's")

        await db.transaction(_hold)
        await self.merge()
        group = await title_group(NEW, "simkl")
        self.assertEqual((group["source_id"], group["title"]), ("55", "Old Words"))
        self.assertEqual((await title_group(NEW, "trakt"))["title"], "Trakt's")
        self.assertEqual((await season_group(NEW, 1, "simkl"))["episode_count"], 8)
        self.assertEqual([(listed["title_key"], listed["unit"]) for listed in await listings()],
                         [(NEW, "S1E1")])
        self.assertEqual(await _ids("simkl"), {"55": (NEW, 1)})
        for table in (tables.SEASONS, tables.EPISODES, tables.SERVICE_IDS):
            with self.subTest(table=table):
                self.assertEqual(await db.fetch_value(
                    f"SELECT COUNT(*) FROM {table} WHERE title_key = ?", (OLD,)), 0)

    async def _two_simkl_entries(self):
        """Simkl's entry 55 under the old key, listed twice; its entry 66 under the
        new key, listed once and describing a season of its own."""
        def _hold(conn):
            put_title(conn, "simkl", "show", "55", OLD, title="Fifty-Five")
            put_listing(conn, "simkl", "show", "55", "shows", OLD, at("2026-10-01"),
                        season=1, number=1)
            put_listing(conn, "simkl", "show", "55", "shows", OLD, at("2026-10-08"),
                        season=1, number=2)
            put_title(conn, "simkl", "show", "66", NEW, title="Sixty-Six")
            put_season(conn, "simkl", NEW, 1, episode_count=24)
            put_listing(conn, "simkl", "show", "66", "shows", NEW, at("2026-10-15"),
                        season=1, number=3)

        await db.transaction(_hold)

    async def test_where_both_have_a_group_the_most_listed_entry_is_the_titles(self):
        await self._two_simkl_entries()
        with self.assertLogs("app.metadata.merge", "WARNING") as logged:
            await self.merge()
        group = await title_group(NEW, "simkl")
        self.assertEqual((group["source_id"], group["title"]), ("55", "Fifty-Five"))
        self.assertEqual(await _ids("simkl"), {"55": (NEW, 1), "66": (NEW, 0)})
        self.assertTrue(any("Sixty-Six" in line for line in logged.output))

    async def test_the_other_entrys_listings_stay_and_say_whose_they_are(self):
        await self._two_simkl_entries()
        with self.assertLogs("app.metadata.merge", "WARNING"):
            await self.merge()
        self.assertEqual(await _units(NEW), ["S1E1", "S1E2", "S1E3"])
        self.assertIsNone((await _row(NEW, "S1E1"))["simkl_entry"])
        self.assertEqual((await _row(NEW, "S1E3"))["simkl_entry"], "66")

    async def test_the_other_entrys_season_words_are_not_the_titles(self):
        """Its season 1 is its own numbering — not the merged title's."""
        await self._two_simkl_entries()
        with self.assertLogs("app.metadata.merge", "WARNING"):
            await self.merge()
        self.assertIsNone(await season_group(NEW, 1, "simkl"))

    async def test_two_services_listings_of_one_episode_are_one_row(self):
        def _hold(conn):
            put_title(conn, "trakt", "show", "t", OLD, ids={"trakt": 7})
            put_listing(conn, "trakt", "show", "t", "shows", OLD, at("2026-10-01"),
                        season=1, number=1)
            put_title(conn, "tmdb", "show", "900", NEW)
            put_listing(conn, "tmdb", "show", "900", "shows", NEW, at("2026-10-02"),
                        season=1, number=1)

        await db.transaction(_hold)
        await self.merge()
        self.assertEqual(await _units(NEW), ["S1E1"])
        row = await _row(NEW, "S1E1")
        self.assertEqual((row["trakt_air_ts"], row["tmdb_air_ts"]),
                         (at("2026-10-01"), at("2026-10-02")))

    async def test_an_episodes_words_move_exactly_as_stored(self):
        """A merge writes both titles' episode rows back whole, so what it read
        them as is what is stored: Trakt states a rating to seventeen digits,
        and one read through SQLite's JSON spelling came back with fifteen."""
        rating = 8.893616676330566

        def _hold(conn):
            put_title(conn, "trakt", "show", "t", OLD, ids={"trakt": 7})
            put_listing(conn, "trakt", "show", "t", "shows", OLD, at("2026-10-01"),
                        season=1, number=2)
            conn.execute(f"UPDATE {tables.EPISODES} SET trakt_rating = ?, trakt_votes = 47, "
                         "trakt_fetched_at = ? WHERE title_key = ? AND unit = 'S1E2'",
                         (rating, NOW, OLD))
            put_title(conn, "tmdb", "show", "900", NEW)

        await db.transaction(_hold)
        await self.merge()
        row = await _row(NEW, "S1E2")
        self.assertEqual((row["trakt_rating"], row["trakt_votes"], row["trakt_air_ts"]),
                         (rating, 47, at("2026-10-01")))

    async def test_one_services_two_listings_of_an_episode_are_a_listing_and_a_repeat(self):
        def _hold(conn):
            put_title(conn, "simkl", "show", "55", OLD)
            put_listing(conn, "simkl", "show", "55", "shows", OLD, at("2026-10-01"),
                        season=1, number=1)
            put_title(conn, "simkl", "show", "66", NEW)
            put_listing(conn, "simkl", "show", "66", "shows", NEW, at("2026-10-09"),
                        season=1, number=1)

        await db.transaction(_hold)
        with self.assertLogs("app.metadata.merge", "WARNING"):
            await self.merge()
        row = await _row(NEW, "S1E1")
        # Equal listings and words: the lower id is the group, and its instant
        # the listing.
        self.assertEqual((row["simkl_air_ts"], row["simkl_entry"]), (at("2026-10-01"), None))
        self.assertEqual([(r["at"], r["entry"]) for r in json.loads(row["simkl_repeats_json"])],
                         [(at("2026-10-09"), "66")])

    async def test_which_season_an_entry_is_survives_a_rekey(self):
        """A mark is the entry's own word and often the only thing on its season's
        row; a re-key that kept only described rows forgot it."""
        def _hold(conn):
            put_title(conn, "simkl", "show", "55", OLD)
            conn.execute(f"INSERT INTO {tables.SERVICE_IDS} (source, media, service_id, "
                         "title_key, is_primary) VALUES ('simkl', 'show', '77', ?, 0)", (OLD,))
            descriptions.write_named(conn, "simkl", [(OLD, "77", 3)])

        await db.transaction(_hold)
        await self.merge()
        self.assertEqual(await db.run(lambda conn: descriptions.named_season(
            conn, "simkl", "show", "77")), 3)

    async def test_the_other_entrys_marks_are_kept_beside_the_winners(self):
        await self._two_simkl_entries()
        await db.transaction(lambda conn: descriptions.write_named(
            conn, "simkl", [(NEW, "66", 2)]))
        with self.assertLogs("app.metadata.merge", "WARNING"):
            await self.merge()
        self.assertEqual(await db.run(lambda conn: descriptions.named_seasons(
            conn, "simkl", "show", ["55", "66"])), {"66": 2})

    async def test_a_listing_naming_no_full_episode_is_redecided_against_the_merged_title(self):
        """Alone under its key it was a day's row; beside the other title's
        numbered episode that day it is that episode."""
        def _hold(conn):
            put_title(conn, "simkl", "show", "55", OLD)
            put_listing(conn, "simkl", "show", "55", "shows", OLD, at("2026-10-01", 21),
                        number=1)
            put_title(conn, "trakt", "show", "t", NEW, ids={"trakt": 7})
            put_listing(conn, "trakt", "show", "t", "shows", NEW, at("2026-10-01"),
                        season=2, number=1)

        await db.transaction(_hold)
        self.assertEqual(await _units(OLD), ["D2026-10-01E1"])
        await self.merge()
        self.assertEqual(await _units(NEW), ["S2E1"])
        row = await _row(NEW, "S2E1")
        self.assertEqual((row["simkl_air_ts"], row["simkl_unstated"]), (at("2026-10-01", 21), 1))


def _simkl(own: int, tmdb: int, title: str, day: str, *, number: int = 1,
           **ids) -> Record:
    return Record(source=Source.SIMKL, media=Media.SHOW, id=str(own),
                  ids={"simkl": own, "tmdb": tmdb, **ids}, detail_url="s", title=title,
                  air_ts=at(day), season=1, episode_number=number, episode_label=f"S01E0{number}",
                  enriched=False)


async def _fill(endpoint: str, records: list[Record], span=SPAN) -> None:
    await entries.store_span(endpoint, *span, records, sources=["simkl"], asked=["simkl"],
                             now=NOW, stale_after=NOW + 86_400)


async def _described(own: int, tmdb: int, title: str) -> None:
    """Simkl's own answer about entry `own` (its /tv/{id}), naming `tmdb`, filed
    as the refresh pass files one."""
    answer = _answer("simkl", str(own), None, title=title)
    answer["ids"] = {"simkl": own, "tmdb": tmdb}
    await descriptions.store_many([descriptions.Answer("simkl", "show", str(own), answer)],
                                  tz=ZoneInfo("UTC"))


class AnEntryMovesWithItsOwnIdTests(DatabaseTestCase):
    """Simkl moved The Great British Bake Off between TMDB's two titles: its own
    id stayed, the tmdb id its own answer about the title stated changed. The
    entry, its words and every listing it made go to the title it now names."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await _fill("shows", [_simkl(9, 1, "Bake Off", "2026-10-01")])
        await _fill("shows/premieres", [_simkl(9, 1, "Bake Off", "2026-10-01")])
        await entries.store_episodes("simkl", 9, "show", 1,
                                     [{"number": 1, "title": "Cake Week"}], now=NOW)

    async def test_the_group_its_ids_and_its_listings_go_to_the_title_it_names(self):
        await _described(9, 2, "Bake Off")
        self.assertIsNone(await title_group("show:tmdb:1", "simkl"))
        self.assertEqual((await title_group("show:tmdb:2", "simkl"))["source_id"], "9")
        self.assertEqual(await _ids("simkl"), {"9": ("show:tmdb:2", 1)})
        # Including every calendar's listing of it.
        self.assertEqual({(listed["endpoint"], listed["title_key"]) for listed in await listings()},
                         {("shows", "show:tmdb:2"), ("shows/premieres", "show:tmdb:2")})
        self.assertEqual((await _row("show:tmdb:2", "S1E1"))["simkl_title"], "Cake Week")
        self.assertIsNone(await _row("show:tmdb:1", "S1E1"))

    async def test_a_title_with_a_group_of_its_own_keeps_it(self):
        await _fill("shows/new", [_simkl(8, 2, "Bake Off: The Professionals", "2026-11-01")])
        with self.assertLogs("app.metadata.merge", "WARNING"):
            await _described(9, 2, "Bake Off")
        group = await title_group("show:tmdb:2", "simkl")
        self.assertEqual((group["source_id"], group["title"]),
                         ("8", "Bake Off: The Professionals"))
        self.assertEqual(await _ids("simkl"), {"8": ("show:tmdb:2", 1), "9": ("show:tmdb:2", 0)})
        self.assertEqual((await _row("show:tmdb:2", "S1E1"))["simkl_entry"], "9")


OCTOBER = (date(2026, 10, 1), date(2026, 10, 8))
NOVEMBER = (date(2026, 11, 1), date(2026, 11, 8))


class AListingNeverMovesAnEntryTests(DatabaseTestCase):
    """Simkl's October calendar file names its entry 2777093 as TMDB's 230757,
    its November file as 276408. Each week's fill used to move the entry to the
    title its file named — and back — inside the fill's lock. The entry stays
    where it was filed; only Simkl's own answer about the title moves it."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await _fill("shows", [_simkl(9, 1, "Cash Battle", "2026-10-03", tvdb=77)], OCTOBER)

    async def _novembers(self, tmdb: int = 2) -> None:
        await _fill("shows", [_simkl(9, tmdb, "Cash Battle", "2026-11-01", number=2,
                                     tvdb=77)], NOVEMBER)

    async def test_a_listing_naming_another_title_is_filed_under_the_entrys(self):
        with self.assertLogs("app.metadata", "INFO") as logged:
            await self._novembers()
        self.assertEqual(await _ids("simkl"), {"9": ("show:tmdb:1", 1)})
        self.assertEqual({(listed["title_key"], listed["unit"]) for listed in await listings()},
                         {("show:tmdb:1", "S1E1"), ("show:tmdb:1", "S1E2")})
        self.assertTrue(any("show:tmdb:2" in line and "stays filed under show:tmdb:1" in line
                            for line in logged.output))
        self.assertFalse(any("moved from" in line for line in logged.output))

    async def test_its_ids_are_taught_to_neither_title(self):
        """The other title is not registered, and the entry's group does not take
        the tmdb id that named it — a card keyed or linked by it would draw the
        other show."""
        await self._novembers()
        self.assertIsNone(await db.fetch_one(
            f"SELECT 1 FROM {tables.TITLES} WHERE title_key = 'show:tmdb:2'"))
        group = await title_group("show:tmdb:1", "simkl")
        self.assertEqual(json.loads(group["ids_json"]).get("tmdb"), None)
        self.assertEqual(json.loads(group["ids_json"])["simkl"], 9)
        # The id the two agree on stays stated.
        self.assertEqual(json.loads(group["ids_json"])["tvdb"], 77)

    async def test_alternating_files_move_nothing(self):
        with self.assertNoLogs("app.metadata.merge", "INFO"):
            for _ in range(2):
                await self._novembers()
                await _fill("shows", [_simkl(9, 1, "Cash Battle", "2026-10-03", tvdb=77)],
                            OCTOBER)
        self.assertEqual(await _ids("simkl"), {"9": ("show:tmdb:1", 1)})
        self.assertEqual({listed["title_key"] for listed in await listings()}, {"show:tmdb:1"})

    async def test_the_services_own_answer_moves_it_and_no_listing_moves_it_back(self):
        await self._novembers()
        await _described(9, 2, "Cash Battle")
        self.assertEqual(await _ids("simkl"), {"9": ("show:tmdb:2", 1)})
        with self.assertNoLogs("app.metadata.merge", "INFO"):
            await _fill("shows", [_simkl(9, 1, "Cash Battle", "2026-10-03", tvdb=77)], OCTOBER)
            await self._novembers()
        self.assertEqual(await _ids("simkl"), {"9": ("show:tmdb:2", 1)})
        self.assertEqual({listed["title_key"] for listed in await listings()}, {"show:tmdb:2"})

    async def test_a_listing_still_rekeys_the_title_its_entry_is_filed_under(self):
        """Filed under its tvdb id, an entry whose listing now states a tmdb id
        moves up the waterfall with its title: a re-key, not a move."""
        await _fill("shows", [Record(
            source=Source.SIMKL, media=Media.SHOW, id="5", ids={"simkl": 5, "tvdb": 500},
            detail_url="s", title="Tvdb Only", air_ts=at("2026-10-04"), season=1,
            episode_number=1, enriched=False)], OCTOBER)
        self.assertEqual((await _ids("simkl"))["5"], ("show:tvdb:500", 1))
        await _fill("shows", [Record(
            source=Source.SIMKL, media=Media.SHOW, id="5", ids={"simkl": 5, "tvdb": 500, "tmdb": 50},
            detail_url="s", title="Tvdb Only", air_ts=at("2026-11-02"), season=1,
            episode_number=2, enriched=False)], NOVEMBER)
        self.assertEqual((await _ids("simkl"))["5"], ("show:tmdb:50", 1))
        self.assertEqual(await db.fetch_value(
            f"SELECT title_key FROM {tables.ALIASES} WHERE old_key = 'show:tvdb:500'"),
            "show:tmdb:50")

    async def test_an_entry_the_store_has_not_met_is_filed_where_its_listing_says(self):
        await _fill("shows", [_simkl(10, 3, "New Here", "2026-11-03")], NOVEMBER)
        self.assertEqual((await _ids("simkl"))["10"], ("show:tmdb:3", 1))
