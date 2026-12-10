"""Migration 53: the words a tracker row and a board row kept, a tracker record's
copy of its season's facts, the tables migration 49 retired and the tracker's old
watch tables, dropped; the old record's cursor carried onto each linked service's
pass row; and the index the list of a viewer's recent viewings pages by.

WHAT IS PINNED: each refusal fires before anything is dropped and leaves a
working schema 52 behind it — the words a row still carries where 1.3.0's copy
into the title store was never made, and an abandoned record with no frozen
line; with the copy recorded and every line present the drop runs, every row of
every table it keeps is kept with its other values, and nothing names a dropped
column or table afterwards; a database whose rows carry no words needs no
record of the copy; a linked service's cursor becomes the day its first read's
plays are news from, and nothing else's does; and running it again changes
nothing.

No network.
"""
from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import patch

from app import db
from tests.support import TMP

DROPPED = {
    "tier_items": {"title", "year", "network", "season_count", "episode_count", "runtime",
                   "season_name"},
    "distrakt_user_seasons": {"title", "network", "cadence", "premiere", "finale",
                              "started_airing", "finished_airing"},
    "distrakt_month_records": {"cadence", "premiere", "finale", "started_airing",
                               "finished_airing"},
}
RETIRED = ("title_metadata", "season_metadata", "episode_metadata", "calendar_airings",
           "titles_v47")
OLD_WATCH = ("distrakt_show_progress", "distrakt_movie_watches", "distrakt_watch_state")
GONE = (*RETIRED, *OLD_WATCH)
# 2026-11-11T00:00:00Z, the start of the day a cursor names.
NOV_11 = 1_794_355_200


class Migration53Tests(unittest.TestCase):

    NAME = "migration-53.db"

    def setUp(self):
        path = TMP / self.NAME
        path.unlink(missing_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.isolation_level = None  # the runner issues its own BEGIN IMMEDIATE
        self.conn.execute("PRAGMA foreign_keys=ON")
        with patch.object(db, "MIGRATIONS", [m for m in db.MIGRATIONS if m[0] <= 52]):
            db.migrate_sync(self.conn)
        self.conn.execute("INSERT INTO users (id, username, created_at, updated_at) "
                          "VALUES (1, 'viewer', 1, 1)")
        self.conn.execute("INSERT INTO tier_boards (id, user_id, uid, name, created_at, "
                          "updated_at) VALUES (7, 1, 'b7', 'Shows', 1, 1)")

    def tearDown(self):
        self.conn.close()
        (TMP / self.NAME).unlink(missing_ok=True)

    def migrate(self) -> int:
        # Up to 53 and no further, so what is pinned is this migration's work.
        with patch.object(db, "MIGRATIONS", [m for m in db.MIGRATIONS if m[0] <= 53]):
            return db.migrate_sync(self.conn)

    def version(self) -> int:
        return self.conn.execute("SELECT version FROM schema_version").fetchone()[0]

    def columns(self, table: str) -> set[str]:
        return {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")}

    def tables(self) -> set[str]:
        return {row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}

    def seeded(self) -> None:
        self.conn.execute("INSERT INTO app_meta (key, value) "
                          "VALUES ('title_store_words_seeded', '1')")

    def board_row(self, **words) -> None:
        names = ", ".join(("id", "board_id", "media", "match_source", "match_id", "season",
                           "user_rating", "rank_in_category", "created_at", *words))
        values = (1, 7, "show", "tmdb", "31911", 4, 9, 2, 5, *words.values())
        self.conn.execute(f"INSERT INTO tier_items ({names}) "
                          f"VALUES ({', '.join('?' * len(values))})", values)

    def tracker_row(self, **words) -> None:
        names = ", ".join(("user_id", "media", "match_source", "match_id", "season", "kind",
                           "watched", "total", "created_at", *words))
        values = (1, "show", "tmdb", "1399", 2, "keepup", 3, 10, 5, *words.values())
        self.conn.execute(f"INSERT INTO distrakt_user_seasons ({names}) "
                          f"VALUES ({', '.join('?' * len(values))})", values)

    def month_record(self, kind: str, abandoned_form: str | None) -> None:
        self.conn.execute(
            "INSERT INTO distrakt_month_records (user_id, month, kind, media, match_source, "
            "match_id, season, title, network, watched, total, cadence, premiere, finale, "
            "started_airing, finished_airing, abandoned_form, created_at) VALUES (1, "
            "'2026-10', ?, 'show', 'tmdb', '1399', 2, 'As Frozen', 'HBO', 4, 10, 'weekly', "
            "'2026-10-01', '2026-12-03', 1, 0, ?, 5)", (kind, abandoned_form))

    def assert_untouched_at_52(self) -> None:
        """The refusal rolled its step back: schema 52, every column and table
        still there, and the connection out of its transaction and usable."""
        self.assertEqual(self.version(), 52)
        self.assertFalse(self.conn.in_transaction)
        for table, dropped in DROPPED.items():
            self.assertLessEqual(dropped, self.columns(table), table)
        self.assertLessEqual(set(GONE), self.tables())
        self.assertNotIn("handed_until", self.columns("watch_sweeps"))
        self.assertNotIn("ix_watch_plays_when", {row[1] for row in self.conn.execute(
            "PRAGMA index_list(watch_plays)")})
        self.assertEqual(self.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    # the refusals

    def test_a_board_row_carrying_words_with_no_copy_recorded_is_refused(self):
        self.board_row(title="True Detective", episode_count=6)
        with self.assertRaisesRegex(RuntimeError, "Start the previous release"):
            self.migrate()
        self.assert_untouched_at_52()
        self.assertEqual(self.conn.execute("SELECT title FROM tier_items").fetchone()[0],
                         "True Detective")

    def test_a_tracker_row_carrying_words_with_no_copy_recorded_is_refused(self):
        self.tracker_row(network="HBO")
        with self.assertRaisesRegex(RuntimeError, "Start the previous release"):
            self.migrate()
        self.assert_untouched_at_52()

    def test_a_copy_recorded_as_anything_but_done_is_refused(self):
        self.board_row(year=2014)
        self.conn.execute("INSERT INTO app_meta (key, value) "
                          "VALUES ('title_store_words_seeded', '0')")
        with self.assertRaises(RuntimeError):
            self.migrate()
        self.assert_untouched_at_52()

    def test_an_abandoned_record_with_no_frozen_line_is_refused(self):
        self.seeded()
        self.month_record("abandoned", None)
        with self.assertRaisesRegex(RuntimeError, "1 abandoned tracker record"):
            self.migrate()
        self.assert_untouched_at_52()

    def test_a_refused_start_goes_through_once_the_cause_is_gone(self):
        """What the message asks an operator to do is enough: the copy recorded,
        the next start drops."""
        self.board_row(title="True Detective")
        with self.assertRaises(RuntimeError):
            self.migrate()
        self.seeded()
        self.assertEqual(self.migrate(), 53)

    # the drop

    def test_rows_carrying_no_words_need_no_copy_recorded(self):
        """A new database, or one whose rows never carried words, loses nothing."""
        self.board_row()
        self.tracker_row()
        self.assertEqual(self.migrate(), 53)

    def test_the_drop_keeps_every_row_and_every_value_it_does_not_drop(self):
        self.seeded()
        self.board_row(title="True Detective", year=2014, network="HBO", season_count=4,
                       episode_count=6, runtime=60, season_name="Night Country")
        self.tracker_row(title="Game of Thrones", network="HBO", cadence="weekly",
                         premiere="2012-04-01", finale="2012-06-03", started_airing=1,
                         finished_airing=1)
        self.month_record("abandoned", "Game of Thrones S2 — 4/10")
        self.month_record("season_premiere", None)
        kept = {table: self.columns(table) - dropped for table, dropped in DROPPED.items()}
        before = {table: [tuple(row) for row in self.conn.execute(
            f"SELECT {', '.join(sorted(kept[table]))} FROM {table} ORDER BY rowid")]
                  for table in DROPPED}
        counts = {table: self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                  for table in self.tables() if table not in GONE}

        self.assertEqual(self.migrate(), 53)

        for table, dropped in DROPPED.items():
            with self.subTest(table=table):
                self.assertEqual(self.columns(table), kept[table])
                self.assertEqual([tuple(row) for row in self.conn.execute(
                    f"SELECT {', '.join(sorted(kept[table]))} FROM {table} ORDER BY rowid")],
                    before[table])
        self.assertEqual(set(GONE) & self.tables(), set())
        self.assertEqual([name for (name,) in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'") if any(
                table in name for table in GONE)], [])
        self.assertEqual({table: self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                          for table in self.tables()}, counts)
        # A frozen month keeps the words it recorded, and every record its total.
        self.assertEqual(sorted(tuple(row) for row in self.conn.execute(
            "SELECT title, network, total FROM distrakt_month_records")),
            [("As Frozen", "HBO", 10)] * 2)
        self.assertEqual(self.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    # the old record's cursor

    def linked(self, provider: str, account: str, name: str | None = None) -> None:
        self.conn.execute("INSERT INTO linked_identities (user_id, provider, provider_user_id, "
                          "display_name, created_at) VALUES (1, ?, ?, ?, 1)",
                          (provider, account, name))

    def cursors(self, document: str) -> None:
        self.conn.execute("INSERT INTO distrakt_watch_state (user_id, cursors_json) "
                          "VALUES (1, ?)", (document,))

    def sweeps(self) -> dict:
        return {row["source"]: dict(row) for row in self.conn.execute(
            "SELECT source, account_id, account_label, completed_at, handed_until "
            "FROM watch_sweeps WHERE user_id = 1")}

    def test_a_linked_services_cursor_becomes_its_first_reads_news_line(self):
        """Prod's shape: the old record had read both services up to a day, and
        no pass has run. Each linked service gets the row a first read starts
        from, as history_passes reads its account, carrying the start of that
        day; a service not linked gets nothing."""
        self.linked("trakt", "abc123", "Viewer")
        self.linked("plex", "999")
        self.cursors('{"trakt": "2026-11-11T21:04:55.000Z", "simkl": "2026-11-11"}')
        self.assertEqual(self.migrate(), 53)
        self.assertEqual(self.sweeps(), {"trakt": {
            "source": "trakt", "account_id": "abc123", "account_label": "Viewer",
            "completed_at": None, "handed_until": NOV_11}})

    def test_a_first_read_already_finished_takes_no_news_line(self):
        """Dev's shape: the first read finished on 52, so nothing it wrote is
        news any more, and the row is left as it was."""
        self.linked("trakt", "abc123")
        self.conn.execute("INSERT INTO watch_sweeps (user_id, source, account_id, "
                          "completed_at, passed_at) VALUES (1, 'trakt', 'abc123', 5, 5)")
        self.cursors('{"trakt": "2026-11-11"}')
        self.assertEqual(self.migrate(), 53)
        self.assertEqual(self.sweeps()["trakt"]["handed_until"], None)
        self.assertEqual(self.sweeps()["trakt"]["completed_at"], 5)

    def test_a_first_read_under_way_learns_its_news_line(self):
        self.linked("simkl", "42")
        self.conn.execute("INSERT INTO watch_sweeps (user_id, source, account_id) "
                          "VALUES (1, 'simkl', '42')")
        self.cursors('{"simkl": "2026-11-11"}')
        self.assertEqual(self.migrate(), 53)
        self.assertEqual(self.sweeps()["simkl"]["handed_until"], NOV_11)

    def test_a_cursor_that_will_not_read_carries_nothing_and_stops_nothing(self):
        self.linked("trakt", "abc123")
        self.linked("simkl", "42")
        self.cursors('not json')
        self.assertEqual(self.migrate(), 53)
        self.assertEqual(self.sweeps(), {})

    def test_a_cursor_that_is_no_day_carries_nothing(self):
        self.linked("trakt", "abc123")
        self.cursors('{"trakt": "yesterday"}')
        self.assertEqual(self.migrate(), 53)
        self.assertEqual(self.sweeps(), {})

    def test_the_recent_viewings_index_is_made(self):
        self.assertEqual(self.migrate(), 53)
        (index,) = [row for row in self.conn.execute("PRAGMA index_list(watch_plays)")
                    if row[1] == "ix_watch_plays_when"]
        self.assertEqual(index[4], 0, "not partial")
        self.assertEqual([row[2] for row in self.conn.execute(
            "PRAGMA index_info(ix_watch_plays_when)")], ["user_id", "watched_at"])

    def test_running_again_changes_nothing(self):
        self.seeded()
        self.board_row(title="True Detective")
        self.assertEqual(self.migrate(), 53)
        schema = sorted(tuple(row) for row in self.conn.execute(
            "SELECT type, name, sql FROM sqlite_master"))
        self.assertEqual(self.migrate(), 53)
        self.assertEqual(sorted(tuple(row) for row in self.conn.execute(
            "SELECT type, name, sql FROM sqlite_master")), schema)


if __name__ == "__main__":
    unittest.main()
