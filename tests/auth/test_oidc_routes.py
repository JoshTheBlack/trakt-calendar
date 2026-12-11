"""Single sign-on through the app's routes — start, link, callback, signed-out,
sign-out at the provider, the Settings tab and its connection test — against the
made-up provider in tests/auth/_oidc_provider.py.

THE THREATS EACH TEST ANSWERS are named in its docstring: a callback that is not
this browser's flow (T1), a code or token replayed (T2), a mix-up with another
authorization server (T3), a substituted token or userinfo answer (T4), an
account taken over through linking (T5), a planted session (T6), an open
redirect (T7), privilege from claims (T11) and groups from anywhere but the
validated token or the sub-matched userinfo (T12), and secrets in the logs (T10).

No network.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from html.parser import HTMLParser
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from app import auth, db
from app.auth import admin, oidc, provider_login, routes as auth_routes
from app.config import Settings
from tests.auth import _oidc_provider as fake
from tests.auth._oidc_provider import CLIENT_ID, CLIENT_SECRET, ISSUER, FakeProvider
from tests.support import ORIGIN, PASSWORD, AppTestCase, load_settings, save_settings

ADMINS = "made-up-admins"
MEMBERS = "made-up-members"


def sso_settings(**overrides) -> Settings:
    base = dict(simkl_public_calendar_enabled=False, public_base_url=ORIGIN,
                oidc_issuer=ISSUER, oidc_client_id=CLIENT_ID, oidc_client_secret=CLIENT_SECRET,
                oidc_algorithms="ES256 RS256 EdDSA")
    base.update(overrides)
    return Settings(**base)


class OidcTestCase(AppTestCase):
    SETTINGS: dict = {}

    def make_settings(self):
        return sso_settings(**self.SETTINGS)

    def setUp(self):
        super().setUp()
        oidc.forget_cached()
        self.addCleanup(oidc.forget_cached)
        self.idp = FakeProvider()
        patcher = self.idp.patch()
        patcher.start()
        self.addCleanup(patcher.stop)
        self.owner = self.make_user("owner", is_admin=True, is_bootstrap=True,
                                    calendar_approved=True)

    def configure(self, **overrides) -> None:
        save_settings(sso_settings(**{**self.SETTINGS, **overrides}))
        oidc.forget_cached()

    # -- the flow ---------------------------------------------------------

    def start(self, path="/auth/oidc/start", **params) -> tuple[str, str]:
        """Begin a flow: (state, the URL the browser is sent to)."""
        if path.endswith("/link"):
            resp = self.client.post(path, json={})
            self.assertEqual(resp.status_code, 204, resp.text)
            target = resp.headers["HX-Redirect"]
        else:
            resp = self.client.get(path, params=params, follow_redirects=False)
            self.assertEqual(resp.status_code, 303, resp.text)
            target = resp.headers["location"]
        query = parse_qs(urlsplit(target).query)
        if "request_uri" in query:
            state = self.idp.pushed[query["request_uri"][0]]["state"]
        else:
            state = query["state"][0]
        return state, target

    def callback(self, state, target=None, *, code=None, pin=True, **params):
        if pin and state:
            self.client.cookies.set(auth.HANDSHAKE_COOKIE_SECURE, state)
        if code is None and target is not None:
            code = self.idp.authorize(target)
        query = {"state": state, "code": code or "made-up-unissued-code", **params}
        return self.client.get("/auth/oidc/callback",
                               params={k: v for k, v in query.items() if v is not None},
                               follow_redirects=False)

    def sign_in(self, **params):
        """A whole sign-in: start, the provider's page, the callback."""
        state, target = self.start(**params)
        return self.callback(state, target)

    def identities(self):
        return asyncio.run(db.fetch_all("SELECT * FROM linked_identities WHERE provider = 'oidc'"))

    def user(self, user_id):
        return asyncio.run(db.fetch_one("SELECT * FROM users WHERE id = ?", (user_id,)))

    def oidc_user_id(self) -> int:
        return int(self.identities()[0]["user_id"])

    def link_existing(self, user_id: int, sub: str | None = None) -> None:
        self.link_identity(user_id, "oidc", oidc.provider_user_id(ISSUER, sub or self.idp.sub))

    def token_requests(self) -> int:
        return self.idp.calls_to(f"{fake.BASE}/token")


# ── T1, T2: the callback is this browser's flow, once ────────────────────────


class HandshakeTests(OidcTestCase):
    def setUp(self):
        super().setUp()
        self.link_existing(self.owner)

    def test_a_good_sign_in_lands_signed_in(self):
        resp = self.sign_in()
        self.assertEqual(resp.status_code, 303, resp.text)
        self.assertEqual(resp.headers["location"], "/")
        self.assertIn(auth.COOKIE_NAME_SECURE, resp.cookies)

    def test_a_forged_state_is_refused_before_the_code_is_spent(self):
        """T1."""
        _state, target = self.start()
        resp = self.callback("forged-state", target)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.token_requests(), 0)

    def test_an_empty_state_is_a_refusal_never_a_skip(self):
        """T1."""
        _state, target = self.start()
        self.client.cookies.set(auth.HANDSHAKE_COOKIE_SECURE, "")
        resp = self.callback("", target, pin=False)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.token_requests(), 0)

    def test_a_callback_without_its_cookie_is_refused(self):
        """T1: completed in another browser than the one that started."""
        state, target = self.start()
        self.client.cookies.clear()
        resp = self.callback(state, target, pin=False)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.token_requests(), 0)

    def test_a_replayed_callback_is_refused(self):
        """T2: the same callback twice; the second spends nothing."""
        state, target = self.start()
        code = self.idp.authorize(target)
        self.assertEqual(self.callback(state, code=code).status_code, 303)
        self.client.cookies.clear()
        spent = self.token_requests()
        self.assertEqual(self.callback(state, code=code).status_code, 400)
        self.assertEqual(self.token_requests(), spent)

    def test_a_token_with_another_nonce_is_refused(self):
        """T2: an ID token minted for another authorization."""
        self.idp.next_claims = {"nonce": "another-authorizations-nonce"}
        resp = self.sign_in()
        self.assertEqual(resp.status_code, 500)
        self.assertNotIn(auth.COOKIE_NAME_SECURE, resp.cookies)

    def test_a_trakt_handshake_cannot_complete_here(self):
        state = asyncio.run(auth.create_handshake(provider="trakt", purpose="login"))
        self.assertEqual(self.callback(state, code="c").status_code, 400)

    def test_the_providers_refusal_changes_nothing(self):
        state, _target = self.start()
        resp = self.callback(state, code=None, error="access_denied")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.token_requests(), 0)


# ── T3: mix-up ───────────────────────────────────────────────────────────────


class IssuerTests(OidcTestCase):
    def setUp(self):
        super().setUp()
        self.link_existing(self.owner)

    def test_a_callback_naming_another_issuer_is_refused_before_the_exchange(self):
        state, target = self.start()
        resp = self.callback(state, target, iss="https://evil.example.test/")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.token_requests(), 0)

    def test_a_missing_iss_is_refused_where_the_provider_sends_one(self):
        self.idp.discovery["authorization_response_iss_parameter_supported"] = True
        state, target = self.start()
        self.assertEqual(self.callback(state, target).status_code, 400)
        self.assertEqual(self.token_requests(), 0)

    def test_the_providers_own_iss_is_accepted(self):
        self.idp.discovery["authorization_response_iss_parameter_supported"] = True
        state, target = self.start()
        self.assertEqual(self.callback(state, target, iss=ISSUER).status_code, 303)

    def test_a_token_from_another_issuer_is_refused(self):
        self.idp.next_claims = {"iss": "https://evil.example.test/"}
        self.assertEqual(self.sign_in().status_code, 500)


# ── T4: substitution ─────────────────────────────────────────────────────────


class SubstitutionTests(OidcTestCase):
    SETTINGS = {"oidc_open_registration": True}

    def test_a_userinfo_answer_about_somebody_else_is_refused(self):
        self.idp.next_claims = {"preferred_username": None}  # so userinfo is asked
        self.idp.userinfo_sub = "someone-else"
        self.assertEqual(self.sign_in().status_code, 500)
        self.assertEqual(self.identities(), [])

    def test_a_token_for_another_client_is_refused(self):
        self.idp.next_claims = {"aud": "another-client"}
        self.assertEqual(self.sign_in().status_code, 500)
        self.assertEqual(self.identities(), [])

    def test_a_token_signed_by_a_stranger_is_refused(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        self.idp.keys["ec-stranger"] = (ec.generate_private_key(ec.SECP256R1()), "ES256")
        self.idp.sign_with = "ec-stranger"
        self.idp.next_header = {"kid": "ec-1"}  # claiming the provider's key
        self.assertEqual(self.sign_in().status_code, 500)
        self.assertEqual(self.identities(), [])

    def test_the_display_name_comes_from_userinfo_when_the_token_has_none(self):
        self.idp.next_claims = {"preferred_username": None}
        self.idp.userinfo = {"name": "Made Up Name"}
        self.assertEqual(self.sign_in().status_code, 303)
        self.assertEqual(self.identities()[0]["display_name"], "Made Up Name")

    def test_the_identity_is_issuer_and_subject_and_no_token_is_kept(self):
        self.assertEqual(self.sign_in().status_code, 303)
        row = self.identities()[0]
        self.assertEqual(row["provider_user_id"], f"{ISSUER}#{self.idp.sub}")
        self.assertIsNone(row["access_token"])
        self.assertIsNone(row["refresh_token"])
        self.assertIsNone(row["id_token"])


# ── T5: linking ──────────────────────────────────────────────────────────────


class LinkTests(OidcTestCase):
    def setUp(self):
        super().setUp()
        self.alice = self.make_user("alice", calendar_approved=True)

    def test_a_signed_in_person_links_and_can_then_sign_in(self):
        self.sign_in_as(self.alice)
        state, target = self.start("/auth/oidc/link")
        self.assertEqual(parse_qs(urlsplit(target).query)["prompt"], ["login"])
        resp = self.callback(state, target)
        self.assertEqual(resp.status_code, 303, resp.text)
        self.assertEqual(self.oidc_user_id(), self.alice)

    def test_the_link_start_is_a_post_a_cross_site_form_cannot_make(self):
        self.sign_in_as(self.alice)
        self.assertEqual(self.client.get("/auth/oidc/link").status_code, 405)
        resp = self.client.post("/auth/oidc/link", data={"a": "b"})
        self.assertEqual(resp.status_code, 415)
        self.assertEqual(asyncio.run(db.fetch_value(
            "SELECT COUNT(*) FROM auth_handshakes WHERE provider = 'oidc'")), 0)

    def test_a_link_callback_in_another_session_is_refused(self):
        attacker = self.make_user("attacker", calendar_approved=True)
        self.sign_in_as(attacker)
        state, target = self.start("/auth/oidc/link")
        self.client.cookies.clear()
        self.sign_in_as(self.alice)
        self.assertEqual(self.callback(state, target).status_code, 400)
        self.assertEqual(self.identities(), [])

    def test_somebody_elses_identity_cannot_be_linked(self):
        bob = self.make_user("bob", calendar_approved=True)
        self.link_existing(bob)
        self.sign_in_as(self.alice)
        state, target = self.start("/auth/oidc/link")
        self.assertEqual(self.callback(state, target).status_code, 409)
        self.assertEqual(self.oidc_user_id(), bob)

    def test_the_same_email_links_nothing(self):
        """An email address is never read: a newcomer claiming alice's address,
        verified, gets no account and no link to hers."""
        asyncio.run(db.execute("UPDATE users SET username = 'alice@example.test' WHERE id = ?",
                               (self.alice,)))
        self.idp.next_claims = {"email": "alice@example.test", "email_verified": True}
        self.assertEqual(self.sign_in().status_code, 403)
        self.assertEqual(self.identities(), [])


# ── T6, T7: sessions and redirects ───────────────────────────────────────────


class SessionTests(OidcTestCase):
    def setUp(self):
        super().setUp()
        self.link_existing(self.owner)

    def test_the_session_the_browser_arrived_with_is_ended(self):
        planted = self.sign_in_as(self.make_user("planted"))
        self.assertEqual(self.sign_in().status_code, 303)
        self.assertIsNone(asyncio.run(db.fetch_one(
            "SELECT 1 FROM sessions WHERE id = ?", (planted,))))

    def test_the_new_session_says_single_sign_on_made_it(self):
        resp = self.sign_in()
        session_id = resp.cookies[auth.COOKIE_NAME_SECURE]
        self.assertEqual(asyncio.run(db.fetch_value(
            "SELECT signed_in_with FROM sessions WHERE id = ?", (session_id,))), "oidc")

    def test_no_return_address_is_taken_from_the_request(self):
        """T7."""
        resp = self.sign_in(next="https://evil.example.test/")
        self.assertEqual(resp.headers["location"], "/")

    def test_the_signed_out_page_reads_no_parameter(self):
        """T7."""
        plain = self.client.get("/auth/oidc/signed-out").text
        loaded = self.client.get("/auth/oidc/signed-out",
                                 params={"post_logout_redirect_uri": "https://evil.example.test/",
                                         "next": "https://evil.example.test/"}).text
        self.assertEqual(plain, loaded)
        self.assertNotIn("evil.example.test", loaded)


# ── D1: who registers ────────────────────────────────────────────────────────


class RegistrationTests(OidcTestCase):
    def test_without_the_switch_an_unknown_person_needs_an_invite(self):
        self.assertEqual(self.sign_in().status_code, 403)
        self.assertEqual(self.identities(), [])

    def test_no_invite_is_told_there_is_no_account_rather_than_a_bad_invite(self):
        resp = self.sign_in()
        self.assertEqual(resp.status_code, 403)
        said = html.unescape(resp.text)
        self.assertIn(provider_login.no_account(load_settings().oidc_label), said)
        self.assertNotIn(auth_routes.INVALID_INVITE, said)

    def test_an_unusable_invite_still_says_the_invite_is_not_valid(self):
        resp = self.sign_in(invite="made-up-never-existed")
        self.assertEqual(resp.status_code, 403)
        said = html.unescape(resp.text)
        self.assertIn(auth_routes.INVALID_INVITE, said)
        self.assertNotIn("account for this", said)

    def test_a_refused_stranger_can_enter_an_invite_and_finish(self):
        page = self.sign_in().text
        self.assertIn('hx-post="/register/invite"', page)
        self.assertIn('name="via" value="oidc"', page)
        token = asyncio.run(auth.create_invite(created_by=self.owner))["token"]
        resp = self.client.post("/register/invite", json={"via": "oidc", "invite": token})
        self.assertEqual(resp.headers["HX-Redirect"], f"/auth/oidc/start?invite={token}")
        self.assertEqual(self.sign_in(invite=token).status_code, 303)
        self.assertEqual(len(self.identities()), 1)

    def test_an_invite_registers_as_with_every_way_in(self):
        token = asyncio.run(auth.create_invite(created_by=self.owner))["token"]
        self.assertEqual(self.sign_in(invite=token).status_code, 303)
        self.assertEqual(len(self.identities()), 1)

    def test_the_switch_with_no_group_registers_unapproved(self):
        self.configure(oidc_open_registration=True)
        self.assertEqual(self.sign_in().status_code, 303)
        user = self.user(self.oidc_user_id())
        self.assertFalse(user["is_admin"])
        self.assertFalse(user["calendar_approved"])
        self.assertFalse(user["distrakt_approved"])

    def test_the_allowed_group_admits_its_members_only(self):
        self.configure(oidc_open_registration=True, oidc_allowed_group=MEMBERS)
        self.idp.next_claims = {"groups": ["someone-elses-group"]}
        self.assertEqual(self.sign_in().status_code, 403)
        self.assertEqual(self.identities(), [])
        self.idp.next_claims = {"groups": [MEMBERS]}
        self.assertEqual(self.sign_in().status_code, 303)
        self.assertEqual(len(self.identities()), 1)

    def test_the_group_name_is_matched_exactly(self):
        self.configure(oidc_open_registration=True, oidc_allowed_group=MEMBERS)
        for near in (MEMBERS.upper(), "/" + MEMBERS, MEMBERS + "-x", MEMBERS[:-1]):
            with self.subTest(near=near):
                self.idp.next_claims = {"groups": [near]}
                self.assertEqual(self.sign_in().status_code, 403)

    def test_a_group_claim_missing_from_the_token_is_read_from_userinfo(self):
        self.configure(oidc_open_registration=True, oidc_allowed_group=MEMBERS)
        self.idp.userinfo = {"groups": [MEMBERS]}
        self.assertEqual(self.sign_in().status_code, 303)

    def test_an_unreadable_group_admits_nobody(self):
        self.configure(oidc_open_registration=True, oidc_allowed_group=MEMBERS)
        self.idp.userinfo = None
        self.assertEqual(self.sign_in().status_code, 403)
        self.assertEqual(self.identities(), [])

    def test_groups_in_the_token_response_are_never_read(self):
        """T12."""
        self.configure(oidc_open_registration=True, oidc_allowed_group=MEMBERS)
        self.idp.token_extra = {"groups": [MEMBERS]}
        self.idp.userinfo = {}
        self.assertEqual(self.sign_in().status_code, 403)

    def test_the_allowed_group_does_not_stop_an_existing_account(self):
        self.configure(oidc_open_registration=True, oidc_allowed_group=MEMBERS)
        self.link_existing(self.owner)
        self.idp.next_claims = {"groups": []}
        self.assertEqual(self.sign_in().status_code, 303)


# ── T11: administrators from a group ─────────────────────────────────────────


class AdminGroupTests(OidcTestCase):
    SETTINGS = {"oidc_admin_group": ADMINS}

    def setUp(self):
        super().setUp()
        self.alice = self.make_user("alice", calendar_approved=True)
        self.link_existing(self.alice)

    def signs_in_with(self, groups):
        self.client.cookies.clear()
        self.idp.next_claims = {"groups": groups} if groups is not None else {}
        resp = self.sign_in()
        self.assertEqual(resp.status_code, 303, resp.text)

    def test_a_member_is_granted_and_the_grant_is_remembered(self):
        with self.assertLogs("app.auth.oidc_claims", "WARNING") as logged:
            self.signs_in_with([ADMINS])
        user = self.user(self.alice)
        self.assertTrue(user["is_admin"])
        self.assertTrue(user["admin_from_oidc"])
        self.assertIn("grant", logged.output[0])
        self.assertNotIn(ADMINS, "\n".join(logged.output))

    def test_the_groups_grant_is_revoked_when_the_group_is_gone(self):
        self.signs_in_with([ADMINS])
        self.signs_in_with(["something-else"])
        user = self.user(self.alice)
        self.assertFalse(user["is_admin"])
        self.assertFalse(user["admin_from_oidc"])

    def test_a_grant_made_by_hand_is_never_revoked_by_the_group(self):
        asyncio.run(admin.set_admin(self.alice, True))
        self.signs_in_with(["something-else"])
        self.assertTrue(self.user(self.alice)["is_admin"])

    def test_the_screen_taking_over_clears_the_groups_mark(self):
        self.signs_in_with([ADMINS])
        asyncio.run(admin.set_admin(self.alice, True))
        self.assertFalse(self.user(self.alice)["admin_from_oidc"])
        self.signs_in_with([])
        self.assertTrue(self.user(self.alice)["is_admin"])

    def test_the_owner_is_never_demoted(self):
        self.signs_in_with([ADMINS])  # so the owner is not the last admin as well
        self.link_existing(self.owner, sub="owner-subject")
        asyncio.run(db.execute("UPDATE users SET admin_from_oidc = 1 WHERE id = ?", (self.owner,)))
        self.idp.sub = "owner-subject"
        self.signs_in_with([])
        self.assertTrue(self.user(self.owner)["is_admin"])

    def test_the_last_enabled_admin_is_never_demoted(self):
        self.signs_in_with([ADMINS])
        asyncio.run(db.execute("UPDATE users SET is_admin = 0 WHERE id = ?", (self.owner,)))
        with self.assertLogs("app.auth.oidc_claims", "WARNING") as logged:
            self.signs_in_with([])
        self.assertTrue(self.user(self.alice)["is_admin"])
        self.assertIn("kept (last admin)", logged.output[0])

    def test_an_unreadable_group_changes_nothing_either_way(self):
        self.signs_in_with([ADMINS])
        self.idp.userinfo = None
        self.signs_in_with(None)
        self.assertTrue(self.user(self.alice)["is_admin"])

    def test_with_the_mapping_off_nothing_changes(self):
        self.signs_in_with([ADMINS])
        self.configure(oidc_admin_group="")
        self.signs_in_with([])
        self.assertTrue(self.user(self.alice)["is_admin"])

    def test_a_link_grants_nothing(self):
        bob = self.make_user("bob", calendar_approved=True)
        self.sign_in_as(bob)
        self.idp.sub = "bob-subject"
        self.idp.next_claims = {"groups": [ADMINS]}
        state, target = self.start("/auth/oidc/link")
        self.assertEqual(self.callback(state, target).status_code, 303)
        self.assertFalse(self.user(bob)["is_admin"])

    def test_groups_from_the_token_response_grant_nothing(self):
        """T12."""
        self.idp.token_extra = {"groups": [ADMINS]}
        self.idp.userinfo = {}
        self.signs_in_with(None)
        self.assertFalse(self.user(self.alice)["is_admin"])


# ── D3: signing out at the provider ──────────────────────────────────────────


class ProviderLogoutTests(OidcTestCase):
    SETTINGS = {"oidc_provider_logout": True}

    def setUp(self):
        super().setUp()
        self.link_existing(self.owner)

    def logout(self):
        return self.client.post("/logout", json={})

    def test_a_session_single_sign_on_made_ends_at_the_provider_too(self):
        self.sign_in()
        resp = self.logout()
        target = resp.headers["HX-Redirect"]
        self.assertTrue(target.startswith(f"{fake.BASE}/end-session?"), target)
        params = parse_qs(urlsplit(target).query)
        self.assertEqual(params["post_logout_redirect_uri"], [f"{ORIGIN}/auth/oidc/signed-out"])
        self.assertEqual(params["client_id"], [CLIENT_ID])
        self.assertTrue(params["id_token_hint"][0])

    def test_the_kept_hint_is_sealed_when_a_key_is_set(self):
        from app import secrets_box
        from cryptography.fernet import Fernet
        with patch.dict("os.environ", {secrets_box.ENV_VAR: Fernet.generate_key().decode()}):
            secrets_box.reset_cache()
            try:
                self.sign_in()
                stored = self.identities()[0]["id_token"]
            finally:
                secrets_box.reset_cache()
        self.assertTrue(stored.startswith(secrets_box.PREFIX))

    def test_a_password_session_signs_out_here_only(self):
        self.sign_in()
        self.client.cookies.clear()
        self.sign_in_as(self.owner)
        self.assertEqual(self.logout().headers["HX-Redirect"], "/login")

    def test_off_keeps_no_hint_and_signs_out_here_only(self):
        self.configure(oidc_provider_logout=False)
        self.sign_in()
        self.assertIsNone(self.identities()[0]["id_token"])
        self.assertEqual(self.logout().headers["HX-Redirect"], "/login")

    def test_the_session_is_gone_whatever_the_provider_does(self):
        resp = self.sign_in()
        session_id = resp.cookies[auth.COOKIE_NAME_SECURE]
        self.logout()
        self.assertIsNone(asyncio.run(db.fetch_one("SELECT 1 FROM sessions WHERE id = ?",
                                                   (session_id,))))


# ── PAR through the flow ─────────────────────────────────────────────────────


class PushedRequestTests(OidcTestCase):
    def test_a_provider_offering_par_is_signed_in_to_through_it(self):
        self.link_existing(self.owner)
        self.idp.discovery["pushed_authorization_request_endpoint"] = f"{fake.BASE}/par"
        state, target = self.start()
        self.assertEqual(set(parse_qs(urlsplit(target).query)), {"client_id", "request_uri"})
        self.assertEqual(self.callback(state, target).status_code, 303)


# ── T10: the logs ────────────────────────────────────────────────────────────


class LogTests(OidcTestCase):
    SETTINGS = {"oidc_open_registration": True, "oidc_allowed_group": MEMBERS,
                "oidc_admin_group": ADMINS, "oidc_provider_logout": True}

    def test_no_secret_code_token_or_group_reaches_a_log_line(self):
        records: list[logging.LogRecord] = []

        class Keep(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = Keep(level=logging.DEBUG)
        root = logging.getLogger()
        root.addHandler(handler)
        old_level = root.level
        root.setLevel(logging.DEBUG)
        try:
            self.idp.next_claims = {"groups": [MEMBERS, ADMINS]}
            state, target = self.start()
            code = self.idp.authorize(target)
            self.callback(state, code=code)
            self.client.post("/logout", json={})
            # And the failures: a wrong secret, a refused code, a substituted userinfo.
            self.configure(oidc_client_secret="made-up-wrong-secret")
            self.sign_in()
            self.configure()
            self.callback(*self.start(), code="made-up-unissued-code")
            self.idp.next_claims = {"preferred_username": None}
            self.idp.userinfo_sub = "someone-else"
            self.sign_in()
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
        # The TEST CLIENT's own request lines (httpx logging the URLs this test
        # asked the app for, callback query included) are this test's, not the
        # app's: the app's request logging names a path and never a query.
        text = "\n".join(record.getMessage() for record in records
                         if not (record.name == "httpx" and "testserver" in record.getMessage()))
        for secret in (CLIENT_SECRET, "made-up-wrong-secret", code, state, self.idp.access_token,
                       "made-up provider text", MEMBERS, ADMINS, "made-up-unissued-code"):
            with self.subTest(secret=secret[:12]):
                self.assertNotIn(secret, text)
        self.assertNotIn("eyJ", text)  # no JWT, of any kind


# ── the Settings tab ─────────────────────────────────────────────────────────


class SettingsTests(OidcTestCase):
    def setUp(self):
        super().setUp()
        self.sign_in_as(self.owner)

    def save(self, **fields):
        return self.client.post("/settings", json=fields)

    def test_a_good_configuration_saves(self):
        resp = self.save(oidc_issuer=ISSUER, oidc_client_id="made-up-other-client")
        self.assertEqual(resp.status_code, 204, resp.text)
        self.assertEqual(load_settings().oidc_client_id, "made-up-other-client")

    def test_an_issuer_discovery_disowns_is_refused(self):
        self.idp.discovery["issuer"] = "https://idp.example.test/other/"
        resp = self.save(oidc_client_id="made-up-other-client")
        self.assertIn("different issuer", resp.text)
        self.assertEqual(load_settings().oidc_client_id, CLIENT_ID)

    def test_an_http_issuer_is_refused(self):
        resp = self.save(oidc_issuer="http://idp.example.test/")
        self.assertIn("https://", resp.text)

    def test_the_account_page_url_is_checked_and_may_be_blank(self):
        """No discovery read for it: it decides no sign-in."""
        self.assertEqual(self.save(oidc_account_url=" https://idp.example.test/ ").status_code, 204)
        self.assertEqual(load_settings().oidc_account_url, "https://idp.example.test/")
        self.assertEqual(self.idp.calls_to(oidc.discovery_url(ISSUER)), 0)
        for bad in ("javascript:alert(1)", "http://idp.example.test/"):
            with self.subTest(bad=bad):
                self.assertIn("account page URL", self.save(oidc_account_url=bad).text)
                self.assertEqual(load_settings().oidc_account_url, "https://idp.example.test/")
        self.assertIn('name="oidc_account_url"',
                      self.client.get("/settings/fragments/panel").text)
        self.assertEqual(self.save(oidc_account_url="").status_code, 204)
        self.assertEqual(load_settings().oidc_account_url, "")

    def test_algorithms_the_provider_does_not_sign_with_are_refused(self):
        resp = self.save(**{"oidc_alg:ES256": "0", "oidc_alg:RS256": "0", "oidc_alg:EdDSA": "0",
                            "oidc_alg:PS256": "1"})
        self.assertIn("signing algorithm", resp.text)

    def test_hs256_cannot_be_ticked_in(self):
        self.assertEqual(self.save(**{"oidc_alg:ES256": "1", "oidc_alg:HS256": "1"}).status_code, 204)
        self.assertEqual(load_settings().oidc_algorithms, "ES256")

    def test_logout_without_an_end_session_endpoint_is_refused(self):
        del self.idp.discovery["end_session_endpoint"]
        self.assertIn("end-session", self.save(oidc_provider_logout="1").text)

    def test_a_save_leaving_sso_alone_reads_nothing_from_the_provider(self):
        self.idp.discovery["issuer"] = "broken"
        self.assertEqual(self.save(timezone="UTC").status_code, 204)
        self.assertEqual(self.idp.calls_to(oidc.discovery_url(ISSUER)), 0)

    def test_turning_logout_off_drops_every_kept_hint(self):
        self.configure(oidc_provider_logout=True)
        self.link_existing(self.owner)
        asyncio.run(db.execute("UPDATE linked_identities SET id_token = 'made-up' "
                               "WHERE provider = 'oidc'"))
        self.assertEqual(self.save(oidc_provider_logout="0").status_code, 204)
        self.assertIsNone(self.identities()[0]["id_token"])

    def test_the_tab_draws_the_uris_to_register_and_no_secret(self):
        page = self.client.get("/settings/fragments/panel").text
        self.assertIn(f"{ORIGIN}/auth/oidc/callback", page)
        self.assertIn(f"{ORIGIN}/auth/oidc/signed-out", page)
        self.assertNotIn(CLIENT_SECRET, page)
        self.assertNotIn('name="oidc_alg:HS256"', page)

    def test_the_connection_test_says_the_secret_is_accepted(self):
        resp = self.client.post("/settings/oidc/test", json={})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("The client secret is accepted.", resp.text)

    def test_the_connection_test_tries_what_is_typed_and_saves_nothing(self):
        resp = self.client.post("/settings/oidc/test",
                                json={"oidc_client_secret": "made-up-wrong-secret"})
        self.assertIn("refused", resp.text)
        self.assertNotIn("made-up provider text", resp.text)
        self.assertEqual(load_settings().oidc_client_secret, CLIENT_SECRET)

    def test_the_connection_test_is_for_administrators(self):
        self.client.cookies.clear()
        self.sign_in_as(self.make_user("someone", calendar_approved=True))
        self.assertIn(self.client.post("/settings/oidc/test", json={}).status_code, (403, 404))


class _Node:
    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.parent = tag, dict(attrs), parent
        self.children: list[_Node] = []
        self.text = ""

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()

    def closest(self, cls):
        node = self
        while node is not None:
            if cls in (node.attrs.get("class") or "").split():
                return node
            node = node.parent
        return None


class _Tree(HTMLParser):
    VOID = {"input", "br", "hr", "img", "meta", "link", "source", "col", "area", "wbr"}

    def __init__(self, page):
        super().__init__(convert_charrefs=True)
        self.root = self.at = _Node("#root", {}, None)
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs, self.at)
        self.at.children.append(node)
        if tag not in self.VOID:
            self.at = node

    def handle_endtag(self, tag):
        node = self.at
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self.at = node.parent

    def handle_data(self, data):
        self.at.text += data


def what_the_test_button_sends(page: str, typed: dict) -> dict:
    """The JSON the panel's Test connection button posts, worked out from the
    markup the way htmx does: its `hx-include` names the element whose named
    controls are sent (`#id`, or `closest .class` — an ancestor), a checkbox only
    when ticked, the last of two controls of one name winning as json-enc's
    object does; `typed` stands in for what the administrator typed into a field.
    No browser in the suite, so this is the button's request read off the page —
    which is where the bug lived: the include named the empty <form> the panel's
    fields join by `form=` rather than contain, and the button sent nothing."""
    tree = _Tree(page)
    button = next(n for n in tree.root.walk()
                  if n.attrs.get("hx-post") == "/settings/oidc/test")
    include = button.attrs.get("hx-include") or ""
    if include.startswith("closest ."):
        scope = button.closest(include[len("closest ."):])
    elif include.startswith("#"):
        scope = next((n for n in tree.root.walk() if n.attrs.get("id") == include[1:]), None)
    else:
        raise AssertionError(f"an include this helper does not read: {include!r}")
    assert scope is not None, include
    sent: dict = {}
    for node in scope.walk():
        name = node.attrs.get("name")
        if not name or node.tag not in ("input", "textarea", "select"):
            continue
        kind = node.attrs.get("type", "text")
        if kind == "checkbox" and "checked" not in node.attrs:
            continue
        value = node.text if node.tag == "textarea" else node.attrs.get("value", "")
        sent[name] = typed.get(name, value)
    return sent


class _PressesTestConnection(OidcTestCase):
    """Test connection tries what the PAGE holds, saved or not — through the
    request the button really makes, not a JSON body a test made up."""

    def setUp(self):
        super().setUp()
        self.sign_in_as(self.owner)

    def press(self, **typed):
        page = self.client.get("/settings/fragments/panel").text
        body = what_the_test_button_sends(page, typed)
        return body, self.client.post("/settings/oidc/test", json=body)


class ConnectionTestFromThePageTests(_PressesTestConnection):

    def test_one_value_changed_with_the_secret_left_blank_uses_the_stored_secret(self):
        body, resp = self.press(oidc_client_id="made-up-other-client")
        self.assertEqual(body.get("oidc_client_secret", ""), "", "the page drew the stored secret")
        self.assertIn("oidc_client_id", body)
        # The provider is asked with the TYPED client id and the STORED secret:
        # the made-up provider accepts only its own client id, so it refuses.
        self.assertIn("refused", resp.text)
        self.assertNotIn(CLIENT_SECRET, resp.text)
        self.assertEqual(load_settings().oidc_client_id, CLIENT_ID, "the test saved what it tried")
        _, resp = self.press()
        self.assertIn("The client secret is accepted.", resp.text)


class ConnectionTestOfAFreshSetupTests(_PressesTestConnection):
    """Nothing about single sign-on saved at all: the first visit to the tab."""

    def make_settings(self):
        return Settings(simkl_public_calendar_enabled=False, public_base_url=ORIGIN)

    def test_a_fresh_setup_is_tried_as_typed_before_anything_is_saved(self):
        body, resp = self.press(oidc_issuer=ISSUER, oidc_client_id=CLIENT_ID,
                                oidc_client_secret=CLIENT_SECRET)
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("Fill in", resp.text)
        self.assertIn("The client secret is accepted.", resp.text)
        self.assertNotIn(CLIENT_SECRET, resp.text)
        self.assertEqual(load_settings().oidc_issuer, "", "the test saved what it tried")
        self.assertFalse(load_settings().oidc_client_secret, "the test saved the secret")


# ── the pages ────────────────────────────────────────────────────────────────


class PageTests(OidcTestCase):
    SETTINGS = {"oidc_button_label": "Made Up SSO"}

    def test_the_sign_in_page_offers_it_by_its_label(self):
        page = self.client.get("/login").text
        self.assertIn("Continue with Made Up SSO", page)
        self.assertIn('href="/auth/oidc/start"', page)

    def test_an_instance_without_it_shows_nothing_of_it(self):
        save_settings(Settings(simkl_public_calendar_enabled=False, public_base_url=ORIGIN))
        self.assertNotIn("/auth/oidc/", self.client.get("/login").text)

    def test_the_account_page_links_it_by_a_post(self):
        self.sign_in_as(self.owner)
        page = self.client.get("/me?tab=sign-in").text
        self.assertIn('hx-post="/auth/oidc/link"', page)

    # -- the provider's own account page ------------------------------------

    ACCOUNT_URL = "https://idp.example.test:9443/me/?tab=keys&x=1#/sign-in"
    ONLY_WAY_IN = "This is your only way to sign in here"

    def account_page(self) -> str:
        return html.unescape(self.client.get("/me?tab=sign-in").text)

    def test_a_linked_account_is_offered_the_providers_page_beside_unlink(self):
        """The address as it was set — never worked out from the issuer — and in
        the same tab, with Unlink still there."""
        self.link_existing(self.owner)
        self.sign_in_as(self.owner)
        for url in (self.ACCOUNT_URL, "https://idp.example.test", "https://idp.example.test/"):
            with self.subTest(url=url):
                self.configure(oidc_account_url=url)
                page = self.account_page()
                link = re.search(r'<a [^>]*>Sign-in options</a>', page).group(0)
                self.assertIn(f'href="{url}"', link)
                self.assertIn('hx-boost="false"', link)
                self.assertNotIn("target=", link)
                self.assertIn('id="confirm-unlink-oidc"', page)

    def test_nobody_else_is_offered_it(self):
        self.configure(oidc_account_url=self.ACCOUNT_URL)
        self.sign_in_as(self.owner)
        page = self.account_page()
        self.assertNotIn("Sign-in options", page)
        self.assertIn('hx-post="/auth/oidc/link"', page)

        self.link_existing(self.owner)
        self.assertIn("Sign-in options", self.account_page())
        for why, settings in (
                ("blank", {"oidc_account_url": ""}),
                ("stored unsafe", {"oidc_account_url": "javascript:alert(1)"}),
                ("another provider now", {"oidc_account_url": self.ACCOUNT_URL,
                                          "oidc_issuer": "https://other.example.test/"}),
                ("an issuer this one only begins with", {
                    "oidc_account_url": self.ACCOUNT_URL, "oidc_issuer": ISSUER.rstrip("/")}),
                ("single sign-on off", {"oidc_account_url": self.ACCOUNT_URL, "oidc_issuer": ""})):
            with self.subTest(why=why):
                self.configure(**settings)
                page = self.account_page()
                self.assertNotIn("Sign-in options", page)
                self.assertNotIn("javascript:", page)
                self.assertIn('id="confirm-unlink-oidc"', page)

    def test_a_row_says_why_it_has_no_unlink(self):
        self.configure(oidc_open_registration=True)
        self.sign_in()
        page = self.account_page()
        self.assertIn(self.ONLY_WAY_IN, page)
        self.assertNotIn('id="confirm-unlink-oidc"', page)
        self.link_existing(self.owner, sub="made-up-owner")
        self.sign_in_as(self.owner)
        self.assertNotIn(self.ONLY_WAY_IN, self.account_page())

    def test_unlinking_warns_where_signing_in_again_would_make_an_account(self):
        self.link_existing(self.owner)
        self.sign_in_as(self.owner)
        warning = "afterwards starts a new, empty account"
        self.assertNotIn(warning, self.account_page())
        self.configure(oidc_open_registration=True)
        self.assertIn(warning, self.account_page())

    def test_an_account_with_a_password_may_unlink_it(self):
        self.link_existing(self.owner)
        self.sign_in_as(self.owner)
        resp = self.client.post("/me/identities/unlink", json={"provider": "oidc"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.identities(), [])

    def test_an_oidc_only_account_may_not_unlink_its_last_way_in(self):
        self.configure(oidc_open_registration=True)
        resp = self.sign_in()
        self.assertEqual(resp.status_code, 303)
        resp = self.client.post("/me/identities/unlink", json={"provider": "oidc"})
        self.assertEqual(len(self.identities()), 1)
