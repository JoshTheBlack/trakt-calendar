"""app/auth/second_press.py and app/auth/unlink_consequences.py — the token that
is the only thing letting a delete act, and the registry a feature declares what
an unlink leaves behind into.

No network, no database for the token; the registry's stop is held by an unlink.
"""
from __future__ import annotations

import asyncio
import unittest

from app.auth import second_press, unlink_consequences

PRESS = second_press.Press(7, "unlink", "trakt", ("acct-1",), {"watch_history": 26_357})
NOW = 1_800_000_000


class TheTokenTests(unittest.TestCase):
    def test_it_holds_for_exactly_what_it_was_minted_for(self):
        token = second_press.mint(PRESS, now=NOW)
        self.assertTrue(second_press.holds(token, PRESS, now=NOW + 1))
        for changed in (PRESS._replace(user_id=8), PRESS._replace(act="forget"),
                        PRESS._replace(service="simkl"), PRESS._replace(accounts=("acct-2",)),
                        PRESS._replace(counts={"watch_history": 26_358}),
                        PRESS._replace(counts={})):
            with self.subTest(changed=changed):
                self.assertFalse(second_press.holds(token, changed, now=NOW + 1))

    def test_it_lasts_a_while_and_no_longer(self):
        token = second_press.mint(PRESS, now=NOW)
        self.assertTrue(second_press.holds(token, PRESS, now=NOW + second_press.TOKEN_SECONDS - 1))
        self.assertFalse(second_press.holds(token, PRESS, now=NOW + second_press.TOKEN_SECONDS))
        self.assertFalse(second_press.holds(token, PRESS, now=NOW - 1), "not before it was minted")

    def test_anything_this_instance_did_not_seal_opens_nothing(self):
        token = second_press.mint(PRESS, now=NOW)
        tampered = token[:-2] + ("AA" if token[-2:] != "AA" else "BB")
        for text in ("", "x" * 40, tampered, token + "A"):
            with self.subTest(text=text):
                self.assertIsNone(second_press.read(text, now=NOW))

    def test_another_purposes_token_is_not_one(self):
        from app import signed_tokens
        other = signed_tokens.seal("picture report token", b"\x01anything")
        self.assertIsNone(second_press.read(other, now=NOW))


class TheRegistryTests(unittest.TestCase):
    def make(self, name="test_holding", stopped=None):
        async def held(user_id, service):
            return 3 if service == "trakt" else 0

        async def stop(user_id, service):
            if stopped is not None:
                stopped.append((user_id, service))

        async def forget(user_id, service):
            return 3

        return unlink_consequences.Consequence(name, "test things", "thing", held, stop, forget)

    def setUp(self):
        self.addCleanup(unlink_consequences._registered.pop, "test_holding", None)

    def test_a_feature_is_asked_what_it_holds_and_only_holdings_are_offered(self):
        unlink_consequences.register(self.make())
        trakt = asyncio.run(unlink_consequences.holdings(1, "trakt"))
        self.assertIn(("test_holding", 3), [(h.consequence.name, h.count) for h in trakt])
        tmdb = asyncio.run(unlink_consequences.holdings(1, "tmdb"))
        self.assertNotIn("test_holding", [h.consequence.name for h in tmdb])

    def test_a_second_declaration_under_one_name_is_refused(self):
        first = self.make()
        unlink_consequences.register(first)
        unlink_consequences.register(first)
        with self.assertRaises(ValueError):
            unlink_consequences.register(self.make())

    def test_a_delete_nobody_performs_is_refused_never_skipped(self):
        with self.assertRaises(ValueError):
            asyncio.run(unlink_consequences.forget(1, "trakt", ["no_such_thing"]))

    def test_one_features_failure_does_not_keep_another_asking(self):
        stopped: list = []

        async def broken(user_id, service):
            raise RuntimeError("down")
        failing = unlink_consequences.Consequence("test_broken", "x", "x",
                                                  self.make().held, broken, self.make().forget)
        self.addCleanup(unlink_consequences._registered.pop, "test_broken", None)
        unlink_consequences.register(failing)
        unlink_consequences.register(self.make(stopped=stopped))
        with self.assertLogs("app.auth.unlink_consequences", "ERROR"):
            asyncio.run(unlink_consequences.unlinked(1, "trakt"))
        self.assertEqual(stopped, [(1, "trakt")])
