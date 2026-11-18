"""app/distrakt/film_snapshots.py — a frozen month's films stored before films
had keys, keyed once.

MEASURED on the owner's database: 18 of 37 stored films in the old
`{trakt_id, title, year, watched_at}` shape; 13 of them shown twice because the
backfill had added the keyed copy beside them, and none of the 18 removable,
since the remove control names a film by its key.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from app.config import Settings
from app.distrakt import film_snapshots, store
from tests.distrakt.test_store import DistraktTestCase

SETTINGS = Settings(trakt_client_id="cid")
OLD_ORIGIN = {"trakt_id": 592953, "title": "Origin", "year": 2023,
              "watched_at": "2026-05-30T23:50:00.000Z"}
OLD_QUEENS = {"trakt_id": 1077733, "title": "Queens of the Dead", "year": 2025,
              "watched_at": "2026-05-30T23:50:00.000Z"}
KEYED_QUEENS = {"key": "movie:tmdb:1318435", "ids": {"simkl": 2518759, "tmdb": 1318435},
                "title": "Queens of the Dead", "year": 2025,
                "watched_at": "2026-05-30T23:50:00Z"}


def _summary(tmdb=None):
    """Trakt's movie summary for a film, or None where Trakt has none."""
    body = None if tmdb is None else {"ids": {"trakt": 592953, "slug": "origin-2023", "tmdb": tmdb}}
    return patch("app.providers.trakt.detail.fetch_movie_summary", AsyncMock(return_value=body))


class KeyingOldFilmsTests(DistraktTestCase):
    MONTH = "2026-05"

    async def _stored(self, films):
        await store.save_month(self.user_id, {**store.new_month_doc(self.MONTH), "closed": True})
        await store.set_month_movies(self.user_id, self.MONTH, films)

    async def _films(self):
        return (await store.load_month(self.user_id, self.MONTH))["movies"]

    async def test_an_old_entry_beside_its_keyed_copy_is_the_duplicate_and_goes(self):
        await self._stored([OLD_QUEENS, KEYED_QUEENS])
        with _summary() as lookup:
            await film_snapshots.repair(self.user_id, SETTINGS)
        self.assertEqual(await self._films(), [KEYED_QUEENS])
        lookup.assert_not_awaited()

    async def test_an_old_entry_alone_is_keyed_so_it_can_be_removed(self):
        await self._stored([OLD_ORIGIN])
        with _summary(tmdb=1216191):
            await film_snapshots.repair(self.user_id, SETTINGS)
        film, = await self._films()
        self.assertEqual(film["key"], "movie:tmdb:1216191")
        self.assertEqual((film["title"], film["year"], film["watched_at"]),
                         ("Origin", 2023, OLD_ORIGIN["watched_at"]))
        self.assertTrue(await store.remove_month_movie(self.user_id, self.MONTH, film["key"]))

    async def test_an_old_entry_whose_key_is_already_there_goes(self):
        keyed = {**KEYED_QUEENS, "key": "movie:tmdb:1216191", "title": "Origin (2023)"}
        await self._stored([OLD_ORIGIN, keyed])
        with _summary(tmdb=1216191):
            await film_snapshots.repair(self.user_id, SETTINGS)
        self.assertEqual(await self._films(), [keyed])

    async def test_a_film_trakt_cannot_answer_for_is_left_and_not_asked_again_today(self):
        await self._stored([OLD_ORIGIN])
        with _summary(tmdb=None) as lookup:
            await film_snapshots.repair(self.user_id, SETTINGS)
            await film_snapshots.repair(self.user_id, SETTINGS)
        self.assertEqual(await self._films(), [OLD_ORIGIN])
        lookup.assert_awaited_once()

    async def test_a_repaired_month_costs_nothing_to_pass_over(self):
        await self._stored([KEYED_QUEENS])
        self.assertEqual(await store.months_with_unkeyed_films(self.user_id), [])
        self.assertEqual(await film_snapshots.repair(self.user_id, SETTINGS), 0)


class NamingUntitledFilmsTests(DistraktTestCase):
    """A film frozen onto a month before anybody had described it was written with
    no title, and drawn "Untitled" for good; once the title store has its words,
    the snapshot is filled from them. A title the snapshot holds is never replaced."""

    MONTH = "2025-06"
    UNTITLED = {"key": "movie:tmdb:1233413", "ids": {"tmdb": 1233413}, "title": "",
                "year": None, "watched_at": "2025-06-04T00:37:25.000Z"}

    async def _stored(self, films):
        await store.save_month(self.user_id, {**store.new_month_doc(self.MONTH), "closed": True})
        await store.set_month_movies(self.user_id, self.MONTH, films)

    async def _films(self):
        return (await store.load_month(self.user_id, self.MONTH))["movies"]

    async def _described(self, tmdb, title, year):
        from app import db
        from app.metadata import descriptions
        await db.transaction(lambda conn: descriptions.seed_words(
            conn, "movie", {"tmdb": tmdb}, title=title, year=year, now=db.now()))

    async def test_an_untitled_film_takes_the_stores_words(self):
        await self._stored([self.UNTITLED])
        await self._described(1233413, "Sinners", 2025)
        self.assertEqual(await film_snapshots.name_untitled(self.user_id), 1)
        film, = await self._films()
        self.assertEqual((film["title"], film["year"]), ("Sinners", 2025))
        self.assertEqual(await store.months_with_unnamed_films(self.user_id), [])

    async def test_it_waits_for_the_store_to_know_it(self):
        await self._stored([self.UNTITLED])
        self.assertEqual(await film_snapshots.name_untitled(self.user_id), 0)
        self.assertEqual(await self._films(), [self.UNTITLED])

    async def test_a_title_the_snapshot_holds_is_kept(self):
        kept = {**self.UNTITLED, "title": "Sinners (the cut I saw)"}
        await self._stored([kept, {**self.UNTITLED, "key": "movie:tmdb:1001414",
                                   "ids": {"tmdb": 1001414}}])
        await self._described(1233413, "Sinners", 2025)
        await self._described(1001414, "Fear Street: Prom Queen", 2025)
        await film_snapshots.name_untitled(self.user_id)
        self.assertEqual([film["title"] for film in await self._films()],
                         ["Sinners (the cut I saw)", "Fear Street: Prom Queen"])

    async def test_one_months_naming_is_what_its_drawing_asks(self):
        """A frozen month's drawing reads no history, so it names its own films
        before it draws them — and costs nothing when every film has a title."""
        await self._stored([self.UNTITLED])
        await self._described(1233413, "Sinners", 2025)
        named = await film_snapshots.name_month(self.user_id, self.MONTH, [self.UNTITLED])
        self.assertEqual([film["title"] for film in named], ["Sinners"])
        self.assertEqual([film["title"] for film in await self._films()], ["Sinners"])
        titled = [{**self.UNTITLED, "title": "Sinners"}]
        with patch.object(film_snapshots.db, "run") as read:
            self.assertIs(await film_snapshots.name_month(self.user_id, self.MONTH, titled), titled)
        read.assert_not_called()
