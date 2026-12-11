"""Migration 55: the columns single sign-on's session check needs, all empty, and
every open session brought under the new limits — 30 days from its sign-in and 10
without use — without any of them gaining a day.

No network.
"""
from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import patch

from app import db
from tests.support import TMP

DAY = 86400
NOW = 1_800_000_000


class Migration55Tests(unittest.TestCase):
    NAME = "migration-55.db"

    def setUp(self):
        path = TMP / self.NAME
        path.unlink(missing_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.isolation_level = None
        self.to(54)
        self.conn.execute("INSERT INTO users (id, username, is_admin, created_at, updated_at) "
                          "VALUES (1, 'owner', 1, 1, 1)")

    def tearDown(self):
        self.conn.close()
        (TMP / self.NAME).unlink(missing_ok=True)

    def to(self, version: int) -> int:
        with patch.object(db, "MIGRATIONS", [m for m in db.MIGRATIONS if m[0] <= version]):
            return db.migrate_sync(self.conn)

    def session(self, name: str, *, created: int, seen: int, expires=None, absolute=None):
        """A session as the old limits wrote it: 60 days at most, 14 without use."""
        absolute = created + 60 * DAY if absolute is None else absolute
        expires = min(seen + 14 * DAY, absolute) if expires is None else expires
        self.conn.execute(
            "INSERT INTO sessions (id, user_id, created_at, expires_at, absolute_expires_at, "
            "last_seen_at) VALUES (?, 1, ?, ?, ?, ?)", (name, created, expires, absolute, seen))

    def limits(self, name: str) -> tuple[int, int]:
        row = self.conn.execute("SELECT expires_at, absolute_expires_at FROM sessions "
                                "WHERE id = ?", (name,)).fetchone()
        return row["expires_at"], row["absolute_expires_at"]

    def test_the_columns_arrive_with_nothing_set(self):
        self.session("s", created=NOW, seen=NOW)
        self.assertEqual(self.to(55), 55)
        row = self.conn.execute(
            "SELECT refresh_token, recheck_at, rechecked_at FROM sessions").fetchone()
        self.assertEqual(tuple(row), (None, None, None))
        self.assertIsNone(self.conn.execute("SELECT sso_refused_at FROM users").fetchone()[0])

    def test_open_sessions_come_under_the_new_limits(self):
        self.session("fresh", created=NOW, seen=NOW)
        self.session("in use for weeks", created=NOW - 25 * DAY, seen=NOW)
        self.session("older than thirty days", created=NOW - 40 * DAY, seen=NOW)
        self.session("idle for eleven", created=NOW - 12 * DAY, seen=NOW - 11 * DAY)
        self.to(55)
        self.assertEqual(self.limits("fresh"), (NOW + 10 * DAY, NOW + 30 * DAY))
        self.assertEqual(self.limits("in use for weeks"), (NOW + 5 * DAY, NOW + 5 * DAY))
        self.assertEqual(self.limits("older than thirty days"), (NOW - 10 * DAY, NOW - 10 * DAY))
        self.assertEqual(self.limits("idle for eleven"), (NOW - DAY, NOW + 18 * DAY))

    def test_no_session_gains_time(self):
        self.session("short", created=NOW, seen=NOW, expires=NOW + 5, absolute=NOW + 9)
        self.to(55)
        self.assertEqual(self.limits("short"), (NOW + 5, NOW + 9))

    def test_running_again_changes_nothing(self):
        self.to(55)
        self.assertEqual(self.to(55), 55)


if __name__ == "__main__":
    unittest.main()
