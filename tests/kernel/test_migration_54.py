"""Migration 54: single sign-on's three columns, added and nothing else changed —
whether the identity provider's administrator group made an account an admin
(`users.admin_from_oidc`), the sealed sign-out hint (`linked_identities.id_token`)
and which way in made a session (`sessions.signed_in_with`).

No network.
"""
from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import patch

from app import db
from tests.support import TMP


class Migration54Tests(unittest.TestCase):
    NAME = "migration-54.db"

    def setUp(self):
        path = TMP / self.NAME
        path.unlink(missing_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.isolation_level = None
        with patch.object(db, "MIGRATIONS", [m for m in db.MIGRATIONS if m[0] <= 53]):
            db.migrate_sync(self.conn)
        self.conn.execute("INSERT INTO users (id, username, is_admin, created_at, updated_at) "
                          "VALUES (1, 'owner', 1, 1, 1)")
        self.conn.execute("INSERT INTO sessions (id, user_id, created_at, expires_at, "
                          "absolute_expires_at, last_seen_at) VALUES ('s', 1, 1, 2, 3, 1)")

    def tearDown(self):
        self.conn.close()
        (TMP / self.NAME).unlink(missing_ok=True)

    def to_54(self) -> int:
        with patch.object(db, "MIGRATIONS", [m for m in db.MIGRATIONS if m[0] <= 54]):
            return db.migrate_sync(self.conn)

    def columns(self, table):
        return {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")}

    def test_the_columns_arrive_with_nothing_set(self):
        self.assertEqual(self.to_54(), 54)
        self.assertIn("admin_from_oidc", self.columns("users"))
        self.assertIn("id_token", self.columns("linked_identities"))
        self.assertIn("signed_in_with", self.columns("sessions"))
        user = self.conn.execute("SELECT is_admin, admin_from_oidc FROM users").fetchone()
        self.assertEqual((user["is_admin"], user["admin_from_oidc"]), (1, 0))
        self.assertIsNone(self.conn.execute("SELECT signed_in_with FROM sessions").fetchone()[0])

    def test_running_again_changes_nothing(self):
        self.to_54()
        self.assertEqual(self.to_54(), 54)


if __name__ == "__main__":
    unittest.main()
