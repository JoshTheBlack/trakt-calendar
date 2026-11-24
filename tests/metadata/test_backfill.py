"""app/metadata/backfill.py — registering, once, every title already stored.

WHAT IS PINNED: every title a service's rows, a tracker row or a board row names
gets an identity; a stored row whose own ids have outgrown its key is re-keyed,
and its airings and marks move with it (the 1,256 titles measured on the
development copy before this existed); a tvdb-only listing joins the tmdb title
another service's row states that tvdb id for; and the pass runs once.
"""
from __future__ import annotations

import json

from app import db
from app.metadata import backfill
from tests.support import DatabaseTestCase, listings, put_listing, put_title, title_groups


async def _title_row(source, source_id, key, ids, title="A Show"):
    def _write(conn):
        put_title(conn, source, "show", source_id, key, ids=ids, title=title, fetched_at=1)
        put_listing(conn, source, "show", source_id, "shows", key, 1783540800,
                    season=1, number=1, stored_at=1)

    await db.transaction(_write)


class RegisteringWhatIsStoredTests(DatabaseTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        now = db.now()
        self.user_id = (await db.execute(
            "INSERT INTO users (username, created_at, updated_at) VALUES ('v', ?, ?)",
            (now, now))).lastrowid

    async def test_a_row_whose_ids_outgrew_its_key_is_re_keyed_with_what_holds_it(self):
        """Enrichment taught a Simkl row its tvdb id after it was filed under
        Simkl's own id; nothing moved the key."""
        await _title_row("simkl", "55", "simkl:55", {"simkl": 55, "tvdb": 4321})
        await db.execute("INSERT INTO not_watching_shows (user_id, item_id, created_at) "
                         "VALUES (?, 'simkl:55', 1)", (self.user_id,))
        self.assertEqual(await backfill.register_everything(), 1)
        self.assertEqual([g["title_key"] for g in await title_groups()], ["show:tvdb:4321"])
        self.assertEqual([listed["title_key"] for listed in await listings()],
                         ["show:tvdb:4321"])
        self.assertEqual(await db.fetch_value("SELECT item_id FROM not_watching_shows"),
                         "show:tvdb:4321")
        self.assertEqual(await db.fetch_value(
            "SELECT title_key FROM title_aliases WHERE old_key = 'simkl:55'"), "show:tvdb:4321")

    async def test_a_tvdb_listing_joins_the_title_another_service_states_tmdb_for(self):
        """The cross-service case: two cards for one show until now."""
        await _title_row("simkl", "55", "show:tvdb:4321", {"simkl": 55, "tvdb": 4321})
        await _title_row("trakt", "the-show", "show:tmdb:900",
                         {"trakt": 7, "tmdb": 900, "tvdb": 4321})
        await backfill.register_everything()
        self.assertEqual(
            {listed["title_key"] for listed in await listings()},
            {"show:tmdb:900"})
        ids = json.loads(await db.fetch_value(
            "SELECT ids_json FROM titles WHERE title_key = 'show:tmdb:900'"))
        self.assertEqual((ids["simkl"], ids["trakt"], ids["tvdb"]), (55, 7, 4321))

    async def test_tracker_and_board_titles_are_registered_too(self):
        now = db.now()
        await db.execute(
            "INSERT INTO distrakt_user_seasons (user_id, media, match_source, match_id, season, "
            "kind, tmdb, trakt_id, created_at) VALUES (?, 'show', 'tmdb', '900', 1, 'keepup', "
            "900, 7, ?)", (self.user_id, now))
        board = (await db.execute("INSERT INTO tier_boards (user_id, uid, created_at, "
                                  "updated_at) VALUES (?, 'b', ?, ?)",
                                  (self.user_id, now, now))).lastrowid
        await db.execute("INSERT INTO tier_items (board_id, media, match_source, match_id, "
                         "ids_json, created_at) VALUES (?, 'movie', 'tmdb', '550', "
                         "'{\"tmdb\": 550, \"imdb\": \"tt0137523\"}', ?)", (board, now))
        await backfill.register_everything()
        known = {r["title_key"]: json.loads(r["ids_json"]) for r in
                 await db.fetch_all("SELECT title_key, ids_json FROM titles")}
        self.assertEqual(known["show:tmdb:900"], {"tmdb": 900, "trakt": 7})
        self.assertEqual(known["movie:tmdb:550"], {"tmdb": 550, "imdb": "tt0137523"})

    async def test_a_frozen_months_films_are_registered_too(self):
        """A film a closed month froze — a key nothing else names."""
        films = [{"key": "movie:tmdb:550", "ids": {"tmdb": 550, "trakt": 9}, "title": "F"},
                 {"trakt_id": 11, "title": "Before films had keys", "year": 1999},
                 {"key": "not a key", "ids": {"tmdb": 1}}]
        await db.execute(
            "INSERT INTO distrakt_months (user_id, month, closed, movies_json, created_at) "
            "VALUES (?, '2026-09', 1, ?, 1)", (self.user_id, json.dumps(films)))
        self.assertEqual(await backfill.register_everything(), 1)
        known = {r["title_key"]: json.loads(r["ids_json"]) for r in
                 await db.fetch_all("SELECT title_key, ids_json FROM titles")}
        self.assertEqual(known, {"movie:tmdb:550": {"tmdb": 550, "trakt": 9}})

    async def test_it_runs_once(self):
        await _title_row("simkl", "55", "simkl:55", {"simkl": 55, "tvdb": 4321})
        self.assertEqual(await backfill.run_once(), 1)
        self.assertEqual(await backfill.run_once(), 0)
        self.assertEqual(await db.get_meta(backfill.MARKER), "1")

    async def test_settling_everything_twice_changes_nothing_the_second_time(self):
        await _title_row("simkl", "55", "simkl:55", {"simkl": 55, "tvdb": 4321})
        await backfill.register_everything()
        before = [tuple(r) for r in await db.fetch_all(
            "SELECT title_key, ids_json FROM titles ORDER BY title_key")]
        await backfill.register_everything()
        after = [tuple(r) for r in await db.fetch_all(
            "SELECT title_key, ids_json FROM titles ORDER BY title_key")]
        self.assertEqual(before, after)

