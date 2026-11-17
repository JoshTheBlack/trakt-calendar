"""The account page's unlink, when the service left something stored here — and
the second press that is the only way to delete it.

WHAT HOLDS:
  - an unlink is offered "also delete my <service> watch history here (N plays)"
    only where something is held, unticked — and TMDB, which keeps no history,
    is offered nothing;
  - unticked, the unlink keeps every play;
  - ticked, the press unlinks NOTHING and deletes nothing: it is answered with the
    "are you sure?" dialog and a token;
  - only a second press carrying that token, and not the ticked box, unlinks and
    deletes — one request carrying both deletes nothing, nor does a made-up,
    expired, someone else's or stale token;
  - a question whose count moved is asked again with the count as it is now;
  - every unlink, plain or not, stops the tracker asking the service.

No network: revoking at the service is stood in for.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from html import unescape
from unittest.mock import patch

from app import db
from app.auth import revocation, second_press
from app.distrakt import history_forgetting
from app.metadata import plays
from tests.distrakt.test_history_passes import trakt_play
from tests.support import AppTestCase, mark_swept

_STEP = re.compile(r'<dialog id="unlinkStep"[^>]*data-open-modal.*?</dialog>', re.S)
_VALS = re.compile(r"hx-vals='([^']*)'")


class UnlinkAndForgetTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.user = self.make_user("viewer", calendar_approved=True)
        self.link_identity(self.user, "trakt", "acct-1", access_token="token")
        self.sign_in_as(self.user)
        asyncio.run(plays.upsert(self.user, "trakt", [trakt_play(n, 7, n) for n in range(1, 4)],
                                 news=False))
        asyncio.run(mark_swept(self.user, "trakt", account="acct-1"))
        self.revoked: list[str] = []

        async def revoke(provider, token):
            self.revoked.append(provider)
            return ""
        patcher = patch.object(revocation, "revoke", revoke)
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, **body):
        return self.client.post("/me/identities/unlink", json={"provider": "trakt", **body})

    def stored(self) -> int:
        return asyncio.run(plays.count(self.user, "trakt"))

    def linked(self) -> bool:
        return bool(asyncio.run(db.fetch_value(
            "SELECT COUNT(*) FROM linked_identities WHERE user_id = ? AND provider = 'trakt'",
            (self.user,))))

    def step_token(self, resp) -> str:
        self.assertEqual(resp.status_code, 200, resp.text)
        found = _STEP.search(resp.text)
        self.assertIsNotNone(found, "answered with the question")
        return json.loads(unescape(_VALS.search(found.group(0)).group(1)))["confirm"]

    def test_the_offer_names_what_is_held_and_is_not_ticked(self):
        page = self.client.get("/me").text
        self.assertIn("Also delete my Trakt watch history here", page)
        self.assertIn("(3 plays)", page)
        box = re.search(r'<input type="checkbox" name="forget:watch_history"[^>]*>', page).group(0)
        self.assertNotIn("checked", box)

    def test_a_service_that_keeps_no_history_offers_nothing(self):
        self.link_identity(self.user, "tmdb", "tmdb-acct", access_token="t")
        page = self.client.get("/me").text
        self.assertEqual(page.count('name="forget:watch_history"'), 1, "Trakt's alone")

    def test_a_plain_unlink_keeps_every_play(self):
        resp = self.post()
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(self.linked())
        self.assertEqual(self.stored(), 3)
        self.assertEqual(self.revoked, ["trakt"])

    def test_the_first_press_unlinks_nothing_and_deletes_nothing(self):
        self.step_token(self.post(**{"forget:watch_history": "1"}))
        self.assertTrue(self.linked())
        self.assertEqual(self.stored(), 3)
        self.assertEqual(self.revoked, [])

    def test_the_second_press_unlinks_and_deletes(self):
        token = self.step_token(self.post(**{"forget:watch_history": "1"}))
        resp = self.post(confirm=token)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Deleted 3 plays of your watch history here.", resp.text)
        self.assertFalse(self.linked())
        self.assertEqual(self.stored(), 0)
        self.assertEqual(asyncio.run(db.fetch_value(
            "SELECT COUNT(*) FROM watch_sweeps WHERE user_id = ?", (self.user,))), 0)

    def test_one_request_carrying_both_deletes_nothing(self):
        token = self.step_token(self.post(**{"forget:watch_history": "1"}))
        self.step_token(self.post(**{"forget:watch_history": "1", "confirm": token}))
        self.assertTrue(self.linked())
        self.assertEqual(self.stored(), 3)

    def test_a_made_up_token_unlinks_and_deletes_nothing(self):
        for token in ("", "1", "x" * 40):
            resp = self.post(confirm=token)
            self.assertIn("Nothing was unlinked or deleted", resp.text)
        self.assertTrue(self.linked())
        self.assertEqual(self.stored(), 3)

    def test_another_viewers_token_opens_nothing(self):
        other = self.make_user("other", calendar_approved=True)
        token = second_press.mint(second_press.Press(
            other, "unlink", "trakt", ("acct-1",), {"watch_history": 3}))
        self.assertIn("Nothing was unlinked or deleted", self.post(confirm=token).text)
        self.assertEqual(self.stored(), 3)

    def test_an_expired_question_is_refused(self):
        token = self.step_token(self.post(**{"forget:watch_history": "1"}))
        later = time.time() + second_press.TOKEN_SECONDS + 1
        with patch.object(time, "time", lambda: later):
            self.assertIn("Nothing was unlinked or deleted", self.post(confirm=token).text)
        self.assertTrue(self.linked())
        self.assertEqual(self.stored(), 3)

    def test_a_count_that_moved_is_asked_again_as_it_is_now(self):
        token = self.step_token(self.post(**{"forget:watch_history": "1"}))
        asyncio.run(plays.upsert(self.user, "trakt", [trakt_play(9, 7, 9)], news=False))
        resp = self.post(confirm=token)
        again = self.step_token(resp)
        self.assertIn("What is stored changed since you were asked", resp.text)
        self.assertIn("4 plays", resp.text)
        self.assertTrue(self.linked())
        self.assertEqual(self.stored(), 4)
        self.post(confirm=again)
        self.assertEqual(self.stored(), 0)

    def test_a_token_is_spent_once(self):
        token = self.step_token(self.post(**{"forget:watch_history": "1"}))
        self.post(confirm=token)
        self.link_identity(self.user, "trakt", "acct-9", access_token="token")
        asyncio.run(plays.upsert(self.user, "trakt", [trakt_play(n, 7, n) for n in range(1, 4)],
                                 news=False))
        self.assertIn("Nothing was unlinked or deleted", self.post(confirm=token).text)
        self.assertEqual(self.stored(), 3)

    def test_every_unlink_stops_the_tracker_asking(self):
        stopped = []

        async def stop(user_id, source):
            stopped.append((user_id, source))
        with patch.object(history_forgetting.history_passes, "stop", stop):
            self.post()
        self.assertEqual(stopped, [(self.user, "trakt")])
