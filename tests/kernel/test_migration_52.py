"""Migration 52: the plays every history source reports, the passes over each
remote source, and the films a viewer took off a month — three new tables, each
going with its account, and nothing that was there before touched.

No network.
"""
from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import patch

from app import db
from tests.support import TMP


class Migration52Tests(unittest.TestCase):

    NAME = "migration-52.db"

    def setUp(self):
        path = TMP / self.NAME
        path.unlink(missing_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.isolation_level = None  # the runner issues its own BEGIN IMMEDIATE
        self.conn.execute("PRAGMA foreign_keys=ON")
        with patch.object(db, "MIGRATIONS", [m for m in db.MIGRATIONS if m[0] <= 51]):
            db.migrate_sync(self.conn)
        self.conn.execute("INSERT INTO users (username, created_at, updated_at) "
                          "VALUES ('viewer', 1, 1)")
        self.version = self.migrate()

    def migrate(self) -> int:
        with patch.object(db, "MIGRATIONS", [m for m in db.MIGRATIONS if m[0] <= 52]):
            return db.migrate_sync(self.conn)

    def tearDown(self):
        self.conn.close()
        (TMP / self.NAME).unlink(missing_ok=True)

    def test_the_three_tables_go_with_their_account(self):
        self.assertEqual(self.version, 52)
        for table in ("watch_plays", "watch_sweeps", "distrakt_month_film_hides"):
            with self.subTest(table=table):
                keys = [(row["table"], row["from"], row["on_delete"]) for row in
                        self.conn.execute(f"PRAGMA foreign_key_list({table})")]
                self.assertEqual(keys, [("users", "user_id", "CASCADE")])

    def test_a_play_is_unique_by_its_sources_id_for_it(self):
        insert = ("INSERT INTO watch_plays (user_id, source, play_id, media, title_key) "
                  "VALUES (1, 'trakt', '9', 'show', ?)")
        self.conn.execute(insert, ("show:tmdb:1",))
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(insert, ("show:tmdb:2",))
        self.assertEqual(self.conn.execute("SELECT fresh, own_id, watched_at FROM watch_plays"
                                           ).fetchone()[:], (0, None, None))

    def test_only_the_plays_waiting_are_in_the_fresh_index(self):
        found = {row["name"]: row["partial"] for row in
                 self.conn.execute("PRAGMA index_list(watch_plays)")}
        self.assertEqual(found["ix_watch_plays_fresh"], 1)
        self.assertEqual({"ix_watch_plays_title", "ix_watch_plays_own"} - set(found), set())

    def test_a_sweep_names_the_account_it_read(self):
        """The account's id and, beside it, what it was called — the second is
        what a viewer is asked about when a different account is linked, and
        nothing else keeps it once the identity row is replaced."""
        columns = {row["name"]: row["notnull"] for row in
                   self.conn.execute("PRAGMA table_info(watch_sweeps)")}
        self.assertEqual((columns["account_id"], columns["account_label"]), (1, 0))

    def test_running_again_changes_nothing(self):
        self.assertEqual(self.migrate(), 52)
