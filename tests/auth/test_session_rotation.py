"""A sign-in ends the session the browser arrived with.

Every sign-in issues a fresh, server-made session id, so a cookie planted in a
browser never becomes the session. What a sign-in did not do was end the
session the browser ARRIVED with: its cookie was overwritten in that browser,
and its row went on answering for anyone holding a copy of it. `create_session`
now takes the arriving id as a REQUIRED keyword and deletes that row in the
same transaction as it writes the new one.

THIS FILE HOLDS THE WAYS IN THAT END IN app/auth/routes.py's `_signed_in` — a
password and a registration. The others are held where their flows are already
driven: a passkey in test_passkeys.py, Plex in test_plex_login.py, Trakt and
Simkl in _redirect_login.py's shared tests, OIDC in test_oidc_routes.py.
"""
from __future__ import annotations

import asyncio

from app import auth, db
from tests.support import PASSWORD, AppTestCase


def session_exists(session_id: str) -> bool:
    return asyncio.run(db.fetch_value(
        "SELECT COUNT(*) FROM sessions WHERE id = ?", (session_id,))) == 1


class ArrivingSessionTests(AppTestCase):

    def setUp(self):
        super().setUp()
        self.admin_id = self.make_user("owner", is_admin=True, calendar_approved=True)
        # The session a browser arrives holding: somebody else's, as on a shared
        # computer, so a test cannot pass because the new sign-in happened to
        # sign the same account out everywhere.
        self.arriving = self.sign_in_as(self.admin_id)

    def test_a_password_sign_in_ends_the_arriving_session(self):
        self.make_user("guest", calendar_approved=True)
        resp = self.client.post("/login", json={"username": "guest", "password": PASSWORD})
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(session_exists(self.arriving))
        fresh = resp.cookies.get(auth.COOKIE_NAME_SECURE)
        self.assertNotEqual(fresh, self.arriving)
        self.assertTrue(session_exists(fresh))

    def test_a_refused_password_sign_in_ends_nothing(self):
        self.make_user("guest", calendar_approved=True)
        self.client.post("/login", json={"username": "guest", "password": "wrong-password"})
        self.assertTrue(session_exists(self.arriving))

    def test_a_registration_ends_the_arriving_session(self):
        token = asyncio.run(auth.create_invite(created_by=self.admin_id))["token"]
        resp = self.client.post("/register", json={
            "invite": token, "username": "newcomer",
            "password": PASSWORD, "password_confirm": PASSWORD})
        self.assertEqual(resp.status_code, 204, resp.text)
        self.assertFalse(session_exists(self.arriving))

    def test_the_owners_other_sessions_are_left_alone(self):
        """Only the arriving row goes: a sign-in here is not "sign out
        everywhere" for whoever the arriving cookie named."""
        elsewhere = asyncio.run(auth.create_session(self.admin_id, replacing=None))
        self.make_user("guest", calendar_approved=True)
        self.client.post("/login", json={"username": "guest", "password": PASSWORD})
        self.assertTrue(session_exists(elsewhere))
