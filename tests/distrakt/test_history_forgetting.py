"""app/distrakt/history_forgetting.py, and what unlinking does to the passes —
deleting a source's stored history, stopping, relinking and a changed account.

WHAT HOLDS:
  - a forget deletes ONE source's plays and its pass row, cursor and old record,
    and nothing of any other source — the app's own plays included;
  - it deletes in bounded turns of one statement each, the same however many plays,
    and its last turn is a fixed count;
  - cut short, it leaves the rest and running it again finishes;
  - no pass starts while it runs, and one running is stopped first;
  - unlinking stops a running pass and starts no other; the plays are kept;
  - relinking the SAME account is an ordinary news pass, never a first read;
  - a DIFFERENT account asks first: no pass, no title re-read, no tracker port,
    and its old plays read as an unlinked source's — until Replace, which deletes
    them and starts the first read of the new account;
  - the tracker's declaration is registered by the composition root.

No network: the ports are doubles.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

from app import auth, db
from app.auth import unlink_consequences
from app.config import Settings
from app.distrakt import history_forgetting, history_passes, watch_history
from app.metadata import plays
from app.providers.base import PassMode
from tests.distrakt.test_history_passes import SETTINGS, PassesTestCase, trakt_play
from tests.support import statements_per_transaction, store_watches

TRAKT_LINKED = Settings(trakt_client_id="client", trakt_access_token="token")


class ForgettingTestCase(PassesTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        unlink_consequences.register(history_forgetting.CONSEQUENCE)

    async def count(self, source: str) -> int:
        return await plays.count(self.user_id, source)

    async def unlink(self, provider: str = "trakt"):
        return await auth.unlink_identity(self.user_id, provider, force=True)


class ForgettingOneSourceTests(ForgettingTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.port.plays = [trakt_play(n, 7, n) for n in range(1, 6)]
        await self.first_read()
        await store_watches(self.user_id, "show:tmdb:900", {1: {1: "2026-01-02"}}, "simkl",
                            ids={"simkl": "55"})
        await store_watches(self.user_id, "show:tmdb:901", {1: {1: "2026-01-03"}}, "local")
        for source in ("trakt", "simkl"):
            for table, columns in (("distrakt_show_progress", "media, match_source, match_id, "
                                    "season, watched_episodes_json"),
                                   ("distrakt_movie_watches", "media, match_source, match_id, "
                                    "watched_at")):
                values = ("'show', 'tmdb', '1', 1, '{}'" if table == "distrakt_show_progress"
                          else "'movie', 'tmdb', '2', '2026-01-01'")
                await db.execute(f"INSERT INTO {table} (user_id, source, {columns}) "
                                 f"VALUES (?, ?, {values})", (self.user_id, source))
        await db.execute("INSERT INTO distrakt_watch_state (user_id, cursors_json) VALUES (?, ?)",
                         (self.user_id, json.dumps({"trakt": "2026-05-01", "simkl": "2026-05-02"})))

    async def old_rows(self, table: str) -> dict[str, int]:
        return {row["source"]: row["n"] for row in await db.fetch_all(
            f"SELECT source, COUNT(*) AS n FROM {table} WHERE user_id = ? GROUP BY source",
            (self.user_id,))}

    async def test_it_takes_one_source_and_nothing_of_any_other(self):
        self.assertEqual(await history_forgetting.forget(self.user_id, "trakt"), 5)
        self.assertEqual([await self.count(s) for s in ("trakt", "simkl", "local")], [0, 1, 1])
        self.assertEqual(set(await history_passes.sweeps(self.user_id)), {"simkl"})
        for table in ("distrakt_show_progress", "distrakt_movie_watches"):
            self.assertEqual(await self.old_rows(table), {"simkl": 1}, table)
        cursors = await db.fetch_value("SELECT cursors_json FROM distrakt_watch_state "
                                       "WHERE user_id = ?", (self.user_id,))
        self.assertEqual(json.loads(cursors), {"simkl": "2026-05-02"})

    async def test_a_source_left_with_no_row_reads_nothing_of_what_it_held(self):
        await history_forgetting.forget(self.user_id, "trakt")
        state = await watch_history.load_state(self.user_id, watch_history.wanted(
            [{"key": "show:tmdb:1", "ids": {"tmdb": 1}, "season": 1},
             {"key": "show:tmdb:10007", "ids": {"tmdb": 10007, "trakt": 7}, "season": 1}]))
        self.assertEqual(watch_history.season_counts(state, "show:tmdb:10007", 1), {})
        self.assertEqual(watch_history.season_counts(state, "show:tmdb:1", 1), {})

    async def test_the_apps_own_history_is_not_one_a_service_forgets(self):
        with self.assertRaises(ValueError):
            await history_forgetting.forget(self.user_id, "local")
        self.assertEqual(await history_forgetting.held(self.user_id, "local"), 0)
        self.assertEqual(await history_forgetting.held(self.user_id, "tmdb"), 0)


class AForgetsTurnsTests(ForgettingTestCase):
    async def forget_counted(self, how_many: int) -> list[int]:
        await plays.upsert(self.user_id, "trakt",
                           [trakt_play(n, 7, n) for n in range(1, how_many + 1)], news=False)
        with patch.object(plays, "TURN_PLAYS", 10), statements_per_transaction() as counts:
            self.assertEqual(await history_forgetting.forget(self.user_id, "trakt"), how_many)
        return counts

    async def test_a_turn_is_one_statement_however_many_plays(self):
        few, many = await self.forget_counted(7), await self.forget_counted(95)
        self.assertEqual((few[:-1], few[-1]), ([1], 4))
        self.assertEqual((many[:-1], many[-1]), ([1] * 10, 4))

    async def test_cut_short_it_leaves_the_rest_and_running_again_finishes(self):
        await plays.upsert(self.user_id, "trakt",
                           [trakt_play(n, 7, n) for n in range(1, 31)], news=False)
        await db.execute("INSERT INTO watch_sweeps (user_id, source, account_id, completed_at) "
                         "VALUES (?, 'trakt', 'acct-1', 1)", (self.user_id,))
        real, turns = db.transaction, []

        async def cut(body, **kwargs):
            if len(turns) == 2:
                raise asyncio.CancelledError
            turns.append(1)
            return await real(body, **kwargs)

        with patch.object(plays, "TURN_PLAYS", 10), patch.object(db, "transaction", cut), \
                self.assertRaises(asyncio.CancelledError):
            await history_forgetting.forget(self.user_id, "trakt")
        self.assertEqual(await self.count("trakt"), 10)
        self.assertIn("trakt", await history_passes.sweeps(self.user_id),
                      "the row goes last, so what is left is still read and offered")
        self.assertFalse(history_passes._state().forgetting)
        self.assertEqual(await history_forgetting.forget(self.user_id, "trakt"), 10)
        self.assertEqual(await self.count("trakt"), 0)


class NoPassWhileForgettingTests(ForgettingTestCase):
    async def test_a_running_pass_is_stopped_first_and_none_starts_meanwhile(self):
        self.port.plays = [trakt_play(1, 7, 1)]
        await self.first_read()
        self.port.hold = asyncio.Event()
        running = asyncio.ensure_future(self.ensure(force=True))
        await asyncio.sleep(0.05)
        self.assertIn((self.user_id, "trakt"), history_passes._state().running)
        async with history_passes.forgetting(self.user_id, "trakt"):
            self.assertEqual(await running, ["trakt"], "the stopped pass reads as unread")
            self.assertNotIn((self.user_id, "trakt"), history_passes._state().running)
            self.port.hold = None
            await self.ensure(force=True)
            await history_passes.reread_title(SETTINGS, self.user_id, "show", {"trakt": "7"})
            self.assertEqual(await history_passes.reread_whole(SETTINGS, self.user_id),
                             ([], ["trakt"]))
            self.assertEqual(self.port.calls, [PassMode.FIRST, PassMode.NEWS])


class UnlinkingTests(ForgettingTestCase):
    async def test_unlinking_stops_a_running_pass_and_keeps_the_plays(self):
        self.port.plays = [trakt_play(1, 7, 1)]
        await self.first_read()
        self.port.hold = asyncio.Event()
        await self.ensure(force=True, wait=False)
        await asyncio.sleep(0.05)
        task = history_passes._state().running[(self.user_id, "trakt")].task
        self.assertTrue(await self.unlink())
        self.assertTrue(task.cancelled())
        self.assertEqual(await self.count("trakt"), 1, "kept: the viewer did not ask")
        await self.ensure(force=True)
        self.assertEqual(self.port.calls, [PassMode.FIRST, PassMode.NEWS], "nothing asked since")

    async def test_relinking_the_same_account_is_an_ordinary_pass(self):
        self.port.plays = [trakt_play(1, 7, 1)]
        await self.first_read()
        await self.unlink()
        await self.ensure(force=True)
        await self.link("trakt", "acct-1")
        await self.ensure(force=True)
        self.assertEqual(self.port.calls, [PassMode.FIRST, PassMode.NEWS])
        self.assertEqual(await history_forgetting.replacing(self.user_id), [])


class AChangedAccountTests(ForgettingTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await db.execute("UPDATE linked_identities SET display_name = 'Old Me' WHERE user_id = ?",
                         (self.user_id,))
        self.port.plays = [trakt_play(n, 7, n) for n in range(1, 4)]
        await self.first_read()
        await self.unlink()
        await self.link("trakt", "acct-2")
        await db.execute("UPDATE linked_identities SET display_name = 'New Me' WHERE user_id = ?",
                         (self.user_id,))

    async def test_nothing_is_asked_of_the_new_account_until_answered(self):
        await self.ensure(force=True)
        await history_passes.reread_title(TRAKT_LINKED, self.user_id, "show", {"trakt": "7"})
        self.assertEqual(await history_passes.reread_whole(TRAKT_LINKED, self.user_id), ([], []))
        self.assertEqual(self.port.calls, [PassMode.FIRST])
        self.assertEqual(await history_passes.withheld(self.user_id), {"trakt"})
        self.assertEqual(await watch_history.tracker_ports(TRAKT_LINKED, self.user_id), [])
        self.assertEqual(await watch_history.history_sources(TRAKT_LINKED, self.user_id), [])

    async def test_the_question_names_both_accounts_and_the_plays(self):
        (question,) = await history_forgetting.replacing(self.user_id)
        self.assertEqual(question.sentence,
                         "Your Trakt account changed from Old Me to New Me. Replace Old Me's "
                         "3 plays with New Me's history?")
        self.assertEqual((question.accounts, question.count), (("acct-1", "acct-2"), 3))

    async def test_the_old_plays_still_count_as_an_unlinked_sources(self):
        state = await watch_history.load_state(self.user_id, watch_history.wanted(
            [{"key": "show:tmdb:10007", "ids": {"tmdb": 10007, "trakt": 7}, "season": 1}]))
        self.assertEqual(watch_history.season_counts(state, "show:tmdb:10007", 1), {"trakt": 3})

    async def test_replace_deletes_and_reads_the_new_account_from_the_start(self):
        self.port.plays = [trakt_play(50, 8, 1)]
        self.assertEqual(await history_forgetting.replace(SETTINGS, self.user_id, "trakt"), 3)
        await self.settle()
        self.assertEqual(self.port.calls, [PassMode.FIRST, PassMode.FIRST])
        row = await self.row()
        self.assertEqual((row.account_id, row.account_label), ("acct-2", "New Me"))
        self.assertEqual(await history_forgetting.replacing(self.user_id), [])
        self.assertEqual({r["play_id"] for r in await db.fetch_all(
            "SELECT play_id FROM watch_plays WHERE user_id = ?", (self.user_id,))}, {"50"})

    async def test_an_account_with_no_name_is_called_by_which_it_is(self):
        await db.execute("UPDATE watch_sweeps SET account_label = NULL")
        await db.execute("UPDATE linked_identities SET display_name = NULL")
        (question,) = await history_forgetting.replacing(self.user_id)
        self.assertEqual(question.sentence,
                         "Your Trakt account changed from your previous Trakt account to the "
                         "Trakt account linked now. Replace your previous Trakt account's 3 "
                         "plays with the Trakt account linked now's history?")


class TheDeclarationIsRegisteredTests(PassesTestCase):
    def test_the_composition_root_registers_the_trackers(self):
        import app.main  # noqa: F401 — the registration is what importing it does
        self.assertIn(history_forgetting.CONSEQUENCE, unlink_consequences.registered())
