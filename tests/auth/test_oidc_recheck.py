"""Whether the identity provider still answers for the people it signed in
(app/auth/oidc_recheck.py), and what an account it refuses may do
(app/auth/sso_lock.py) — against the made-up provider, its refresh tokens
included.

THE TWO MISTAKES THESE GUARD AGAINST pull opposite ways. A disabled person kept
signed in is the feature not working; everybody signed out because the provider
restarted, or was never set up for this, is the feature doing harm. So every
answer a provider can give is driven here, and only one of them may end anything.

No network.
"""
from __future__ import annotations

import asyncio
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import auth, db, main, secrets_box
from app.auth import identities, oidc, oidc_recheck, provider_login, sessions, sso_lock
from tests.auth import _oidc_provider as fake
from tests.auth.test_oidc_routes import OidcTestCase, sso_settings
from tests.support import ORIGIN, PASSWORD


class RecheckTestCase(OidcTestCase):
    SETTINGS = {"oidc_session_recheck": True}

    def setUp(self):
        super().setUp()
        self.forget_quiet()
        self.addCleanup(self.forget_quiet)
        self.idp.grants_offline = True
        self.guest = self.make_user("guest", calendar_approved=True)
        self.link_existing(self.guest)

    @staticmethod
    def forget_quiet():
        oidc_recheck._quiet_until = 0

    def signed_in(self) -> str:
        """The guest signs in through the provider; the session's id."""
        resp = self.sign_in()
        self.assertEqual(resp.status_code, 303, resp.text)
        return resp.cookies[auth.COOKIE_NAME_SECURE]

    def session(self, session_id: str):
        return asyncio.run(db.fetch_one("SELECT * FROM sessions WHERE id = ?", (session_id,)))

    def sql(self, statement: str, *values) -> None:
        asyncio.run(db.execute(statement, values))

    def due(self, session_id: str) -> None:
        self.sql("UPDATE sessions SET recheck_at = ? WHERE id = ?", db.now() - 1, session_id)

    def accepted(self, session_id: str, *, ago: int = 0) -> None:
        """As a yes `ago` seconds ago leaves the row."""
        then = db.now() - ago
        self.sql("UPDATE sessions SET rechecked_at = ?, recheck_at = ? WHERE id = ?",
                 then, then + oidc_recheck.IDLE_SECONDS, session_id)

    def run_pass(self) -> None:
        asyncio.run(oidc_recheck.run_pass())

    def checked(self, session_id: str) -> None:
        self.due(session_id)
        self.run_pass()

    def proven(self) -> str:
        """A session whose token the provider has accepted once, so that a no
        counts."""
        session_id = self.signed_in()
        self.checked(session_id)
        self.assertIsNotNone(self.session(session_id)["rechecked_at"])
        return session_id

    def held(self, user_id=None) -> bool:
        return self.user(user_id or self.guest)["sso_refused_at"] is not None


class AskingForATokenTests(RecheckTestCase):
    def scope(self, target: str) -> str:
        return parse_qs(urlsplit(target).query)["scope"][0]

    def test_a_sign_in_asks_for_one_only_while_the_check_is_on(self):
        self.assertEqual(self.scope(self.start()[1]), "openid profile offline_access")
        self.configure(oidc_session_recheck=False)
        self.assertEqual(self.scope(self.start()[1]), "openid profile")

    def test_a_link_never_asks_for_one(self):
        self.sign_in_as(self.owner)
        self.assertEqual(self.scope(self.start("/auth/oidc/link")[1]), "openid profile")

    def test_the_session_keeps_it_and_is_first_checked_soon(self):
        row = self.session(self.signed_in())
        self.assertEqual(row["refresh_token"], self.idp.refresh_tokens[0])
        self.assertEqual(row["recheck_at"], row["created_at"] + sessions.FIRST_RECHECK_SECONDS)
        self.assertIsNone(row["rechecked_at"])

    def test_a_provider_that_gives_none_signs_in_as_ever(self):
        self.idp.grants_offline = False
        session_id = self.signed_in()
        self.assertIsNone(self.session(session_id)["recheck_at"])
        self.run_pass()
        self.assertEqual(self.client.get("/me").status_code, 200)
        self.assertEqual(self.token_requests(), 1, "only the sign-in's own exchange")

    def test_one_nobody_asked_for_or_granted_is_not_kept(self):
        self.idp.token_extra = {"refresh_token": "made-up-unasked", "scope": "openid profile"}
        self.assertIsNone(self.session(self.signed_in())["refresh_token"])
        self.configure(oidc_session_recheck=False)
        self.idp.token_extra = {"refresh_token": "made-up-unasked"}
        self.assertIsNone(self.session(self.signed_in())["refresh_token"])

    def test_it_goes_with_the_session(self):
        session_id = self.signed_in()
        self.client.post("/logout", json={})
        self.assertIsNone(self.session(session_id))

    def test_the_connection_test_says_when_the_provider_is_not_set_up(self):
        def lines():
            return [line.text for line in asyncio.run(oidc.check_connection(
                fake.config(session_recheck=True), "https://app.example.test")).lines]
        self.idp.discovery["scopes_supported"] = ["openid", "profile"]
        self.assertTrue(any("offline_access scope" in line for line in lines()))
        self.idp.discovery["scopes_supported"].append("offline_access")
        self.idp.discovery["grant_types_supported"] = ["authorization_code"]
        self.assertTrue(any("refresh token grant" in line for line in lines()))
        self.idp.discovery["grant_types_supported"].append("refresh_token")
        self.assertTrue(any("Only a sign-in can show" in line for line in lines()))


class AcceptedTests(RecheckTestCase):
    def test_a_replaced_token_is_the_one_used_next(self):
        session_id = self.proven()
        row = self.session(session_id)
        self.assertEqual([row["refresh_token"]], self.idp.refresh_tokens)
        self.assertEqual(row["recheck_at"], row["rechecked_at"] + oidc_recheck.IDLE_SECONDS)
        self.checked(session_id)
        self.assertEqual([self.session(session_id)["refresh_token"]], self.idp.refresh_tokens)
        self.assertFalse(self.held())

    def test_a_provider_that_keeps_the_same_token_keeps_working(self):
        self.idp.rotates = False
        session_id = self.proven()
        first = self.session(session_id)["refresh_token"]
        self.checked(session_id)
        self.assertEqual(self.session(session_id)["refresh_token"], first)

    def test_no_scope_is_sent(self):
        self.proven()
        form = self.idp.form(self.idp.requests[-1])
        self.assertEqual(set(form), {"grant_type", "refresh_token"})


class WhenItAsksTests(RecheckTestCase):
    def test_a_page_load_asks_once_the_last_yes_is_five_minutes_old(self):
        session_id = self.proven()
        asked = self.token_requests()
        self.accepted(session_id, ago=oidc_recheck.IN_USE_SECONDS - 30)
        self.client.get("/me")
        self.assertEqual(self.token_requests(), asked)
        self.accepted(session_id, ago=oidc_recheck.IN_USE_SECONDS)
        self.client.get("/me")
        self.assertEqual(self.token_requests(), asked + 1)
        self.client.get("/me")
        self.assertEqual(self.token_requests(), asked + 1, "a yes just now is not asked again")

    def test_an_unused_session_waits_for_the_hour(self):
        session_id = self.proven()
        asked = self.token_requests()
        self.accepted(session_id, ago=oidc_recheck.IDLE_SECONDS - 60)
        self.run_pass()
        self.assertEqual(self.token_requests(), asked)
        self.accepted(session_id, ago=oidc_recheck.IDLE_SECONDS)
        self.run_pass()
        self.assertEqual(self.token_requests(), asked + 1)

    def test_a_person_cut_off_loses_the_session_one_request_later(self):
        session_id = self.proven()
        self.accepted(session_id, ago=oidc_recheck.IN_USE_SECONDS)
        self.idp.disable_everybody()
        self.assertEqual(self.client.get("/me").status_code, 200, "the page does not wait")
        self.assertIsNone(self.session(session_id))
        self.assertNotEqual(self.client.get("/me", follow_redirects=False).status_code, 200)

    def test_a_session_no_provider_made_is_never_asked_about(self):
        self.proven()
        asked = self.token_requests()
        self.client.cookies.clear()
        self.sign_in_as(self.owner)
        self.client.get("/me")
        self.run_pass()
        self.assertEqual(self.token_requests(), asked)

    def test_an_expired_session_is_not_asked_about(self):
        session_id = self.proven()
        asked = self.token_requests()
        self.due(session_id)
        self.sql("UPDATE sessions SET expires_at = ? WHERE id = ?", db.now() - 1, session_id)
        self.run_pass()
        self.assertEqual(self.token_requests(), asked)

    def test_the_token_is_spent_once_by_checks_at_the_same_moment(self):
        session_id = self.proven()
        self.due(session_id)
        seen = self.session(session_id)["recheck_at"]
        asked = self.token_requests()

        async def together():
            cfg = fake.config(session_recheck=True)
            await asyncio.gather(*(oidc_recheck.check(cfg, session_id, seen) for _ in range(5)))
        asyncio.run(together())
        self.assertEqual(self.token_requests(), asked + 1)
        self.assertEqual([self.session(session_id)["refresh_token"]], self.idp.refresh_tokens)

    def test_pages_go_on_answering_while_the_provider_is_being_asked(self):
        """The requests made during a check are answered, ask nothing of their
        own, and the answer still lands."""
        session_id = self.proven()
        self.due(session_id)
        asked = self.token_requests()
        real = oidc.refresh

        async def slow(cfg, disco, token):
            answered = await asyncio.gather(*(
                auth.validate_session(session_id) for _ in range(5)))
            self.assertTrue(all(answered))
            for user in answered:
                self.assertFalse(oidc_recheck._due_in_use(
                    user.recheck_at, user.rechecked_at, db.now()))
            return await real(cfg, disco, token)

        with patch.object(oidc, "refresh", slow):
            self.run_pass()
        self.assertEqual(self.token_requests(), asked + 1)
        self.assertEqual([self.session(session_id)["refresh_token"]], self.idp.refresh_tokens)

    def test_a_shutdown_waits_for_an_answer_on_its_way(self):
        session_id = self.proven()
        self.due(session_id)
        real = oidc.refresh

        async def slow(cfg, disco, token):
            answer = await real(cfg, disco, token)
            await asyncio.sleep(0.05)
            return answer

        async def stopped_midway():
            loop = asyncio.ensure_future(oidc_recheck.run_forever())
            while not oidc_recheck._under_way:
                await asyncio.sleep(0.005)
            loop.cancel()
            await oidc_recheck.stop()

        with patch.object(oidc, "refresh", slow):
            asyncio.run(stopped_midway())
        self.assertEqual([self.session(session_id)["refresh_token"]], self.idp.refresh_tokens)


class TroubleAtTheProviderTests(RecheckTestCase):
    def assertStands(self, session_id: str, token: str):
        row = self.session(session_id)
        self.assertIsNotNone(row, "the session must outlive trouble at the provider")
        self.assertEqual(row["refresh_token"], token)
        self.assertGreaterEqual(row["recheck_at"], db.now() + oidc_recheck.RETRY_SECONDS - 5)
        self.assertFalse(self.held())

    def test_nothing_but_a_refusal_of_the_token_ends_anything(self):
        answers = {
            "a timeout": httpx.ReadTimeout("made-up"),
            "nobody there": httpx.ConnectError("made-up"),
            "a server error": httpx.Response(503, text="made-up"),
            "a refusal's words on a server error": httpx.Response(
                500, json={"error": "invalid_grant"}),
            "the client refused": httpx.Response(401, json={"error": "invalid_client"}),
            "another error": httpx.Response(400, json={"error": "invalid_scope"}),
            "a proxy's page": httpx.Response(200, text="<html>made-up</html>"),
            "no token in the answer": httpx.Response(200, json={}),
        }
        session_id = self.proven()
        token = self.session(session_id)["refresh_token"]
        for name, answer in answers.items():
            with self.subTest(name):
                self.forget_quiet()
                self.idp.refresh_fails = answer
                self.checked(session_id)
                self.assertStands(session_id, token)
        self.idp.refresh_fails = None
        self.forget_quiet()
        self.checked(session_id)
        self.assertEqual([self.session(session_id)["refresh_token"]], self.idp.refresh_tokens)

    def test_discovery_out_of_reach_ends_nothing(self):
        session_id = self.proven()
        token = self.session(session_id)["refresh_token"]
        oidc.forget_cached()
        with patch.object(self.idp, "handle", side_effect=httpx.ConnectError("made-up")):
            self.checked(session_id)
        self.assertStands(session_id, token)

    def test_a_provider_that_is_down_is_asked_once_not_once_a_session(self):
        first = self.proven()
        self.client.cookies.clear()
        second = self.proven()
        self.idp.refresh_fails = httpx.Response(503)
        asked = self.token_requests()
        self.due(first)
        self.due(second)
        self.run_pass()
        self.run_pass()
        self.client.get("/me")
        self.assertEqual(self.token_requests(), asked + 1)

    def test_an_unhealthy_at_rest_key_spends_no_token(self):
        session_id = self.proven()
        asked = self.token_requests()
        with patch("app.auth.encryption_flow.secret_writes_blocked", return_value=True):
            self.checked(session_id)
        self.assertEqual(self.token_requests(), asked)


class RefusedTests(RecheckTestCase):
    def test_the_account_is_signed_out_everywhere_and_nobody_else_is(self):
        session_id = self.proven()
        by_password = asyncio.run(auth.create_session(self.guest, replacing=None))
        other = self.make_user("other", calendar_approved=True)
        others = asyncio.run(auth.create_session(other, replacing=None))
        self.idp.disable_everybody()
        self.checked(session_id)
        self.assertIsNone(self.session(session_id))
        self.assertIsNone(self.session(by_password))
        self.assertIsNotNone(self.session(others))
        self.assertTrue(self.held())
        self.assertFalse(self.held(other))

    def test_only_the_refused_session_of_another_signed_in_person_ends(self):
        """Two people the provider signed in, one of them disabled there."""
        mine = self.proven()
        self.client.cookies.clear()
        other = self.make_user("other", calendar_approved=True)
        self.idp.sub = "made-up-subject-2"
        self.link_existing(other)
        theirs = self.proven()
        self.idp.refresh_tokens.remove(self.session(mine)["refresh_token"])
        self.due(mine)
        self.checked(theirs)
        self.assertIsNone(self.session(mine))
        self.assertIsNotNone(self.session(theirs))

    def test_a_token_that_never_worked_is_a_provider_not_set_up(self):
        """Authentik answers invalid_grant where the refresh grant is off."""
        session_id = self.signed_in()
        self.idp.disable_everybody()
        self.due(session_id)
        with self.assertLogs("app.auth.oidc_recheck", "WARNING") as logs:
            self.run_pass()
        self.assertIn("refresh token grant is enabled", " ".join(logs.output))
        row = self.session(session_id)
        self.assertEqual((row["refresh_token"], row["recheck_at"]), (None, None))
        self.assertFalse(self.held())
        self.assertEqual(self.client.get("/me").status_code, 200)

    def test_the_owner_and_the_last_administrator_are_never_held(self):
        self.sql("UPDATE users SET is_bootstrap = 0")
        for name, owner in (("the owner", 1), ("the last administrator", 0)):
            with self.subTest(name):
                # As the owner, with another administrator able to sign in; then
                # as the only administrator.
                self.sql("UPDATE users SET is_admin = ? WHERE id = ?", owner, self.owner)
                self.sql("UPDATE users SET is_bootstrap = ?, is_admin = 1 WHERE id = ?",
                         owner, self.guest)
                self.client.cookies.clear()
                session_id = self.proven()
                by_password = asyncio.run(auth.create_session(self.guest, replacing=None))
                self.idp.disable_everybody()
                self.checked(session_id)
                self.assertIsNone(self.session(session_id))
                self.assertIsNotNone(self.session(by_password))
                self.assertFalse(self.held())

    def test_one_of_two_administrators_is_held(self):
        self.sql("UPDATE users SET is_admin = 1 WHERE id = ?", self.guest)
        session_id = self.proven()
        self.idp.disable_everybody()
        self.checked(session_id)
        self.assertTrue(self.held())

    def test_a_sign_in_made_while_it_was_asked_outranks_the_no(self):
        session_id = self.proven()
        self.due(session_id)
        self.idp.disable_everybody()
        newer = []
        real = oidc.refresh

        async def signed_in_meanwhile(cfg, disco, token):
            newer.append(await sessions.create_session(
                self.guest, replacing=None, signed_in_with="oidc"))
            return await real(cfg, disco, token)

        with patch.object(oidc, "refresh", signed_in_meanwhile):
            self.run_pass()
        self.assertIsNone(self.session(session_id))
        self.assertIsNotNone(self.session(newer[0]))
        self.assertFalse(self.held())

    def test_an_answer_after_the_session_ended_writes_nothing(self):
        session_id = self.proven()
        self.due(session_id)
        self.idp.disable_everybody()
        real = oidc.refresh

        async def signed_out_meanwhile(cfg, disco, token):
            await sessions.revoke_session(session_id)
            return await real(cfg, disco, token)

        with patch.object(oidc, "refresh", signed_out_meanwhile):
            self.run_pass()
        self.assertFalse(self.held())

    def test_no_token_reaches_the_log(self):
        session_id = self.proven()
        token = self.session(session_id)["refresh_token"]
        self.idp.disable_everybody()
        with self.assertLogs("app", "DEBUG") as logs:
            self.checked(session_id)
        said = " ".join(logs.output)
        self.assertNotIn(token, said)
        self.assertNotIn("made-up provider text", said)


class HeldAccountTests(RecheckTestCase):
    def setUp(self):
        super().setUp()
        self.sql("UPDATE users SET sso_refused_at = ? WHERE id = ?", db.now(), self.guest)
        self.told = "needs to sign in with Single sign-on"

    def password_sign_in(self, password=PASSWORD):
        return self.client.post("/login", json={"username": "guest", "password": password})

    def test_the_password_is_refused_with_the_reason(self):
        resp = self.password_sign_in()
        self.assertEqual(resp.status_code, 200)
        self.assertIn(self.told, resp.text)
        self.assertNotIn(auth.COOKIE_NAME_SECURE, resp.cookies)

    def test_a_wrong_password_is_told_nothing_of_it(self):
        self.assertNotIn(self.told, self.password_sign_in("made-up-wrong").text)

    def test_another_service_is_refused(self):
        self.link_identity(self.guest, "trakt", "made-up-trakt", "made-up-token")
        identity = auth.ProviderIdentity(
            provider="trakt", provider_user_id="made-up-trakt", display_name="g",
            avatar_url=None, access_token="made-up-token", refresh_token=None,
            token_expires_at=None)

        class Request:
            headers: dict = {}
            cookies: dict = {}
            client = None

        outcome = asyncio.run(provider_login.complete_provider_login(
            identity=identity, handshake={"invite_token": None}, request=Request(),
            settings=sso_settings(**self.SETTINGS), already_linked="", service="Trakt"))
        self.assertIsInstance(outcome, provider_login.Refusal)
        self.assertEqual((outcome.kind, outcome.status), (provider_login.SSO_REQUIRED, 403))
        self.assertIn(self.told, outcome.message)

    def test_signing_in_at_the_provider_lets_it_go(self):
        self.signed_in()
        self.assertFalse(self.held())
        self.client.cookies.clear()
        self.assertEqual(self.password_sign_in().status_code, 204)

    def test_it_holds_nobody_while_single_sign_on_cannot_lift_it(self):
        for name, change in (("the check is off", {"oidc_session_recheck": False}),
                             ("single sign-on is not set up", {"oidc_client_id": ""})):
            with self.subTest(name):
                self.client.cookies.clear()
                self.configure(**change)
                self.assertEqual(self.password_sign_in().status_code, 204)

    def test_an_administrator_sees_it_and_can_let_it_go(self):
        self.sign_in_as(self.owner)
        self.assertIn("SSO only", self.client.get("/admin").text)
        resp = self.client.post(f"/admin/users/{self.guest}/sso-lock/clear", json={})
        self.assertNotIn("SSO only", resp.text)
        self.assertFalse(self.held())

    def test_only_an_administrator_can(self):
        self.sign_in_as(self.make_user("other", calendar_approved=True))
        resp = self.client.post(f"/admin/users/{self.guest}/sso-lock/clear", json={})
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(self.held())

    def test_the_two_names_for_the_provider_are_one(self):
        self.assertEqual(sso_lock.PROVIDER, oidc.PROVIDER)

    def test_a_held_administrator_is_not_another_one(self):
        """With the only other administrator held, nobody else could run the
        admin screen, so the last one who can is not held either."""
        self.sql("UPDATE users SET is_admin = 1 WHERE id = ?", self.guest)
        self.sql("UPDATE users SET is_bootstrap = 0")
        self.assertFalse(asyncio.run(db.run(lambda conn: sso_lock.may_mark(conn, self.owner))))


class ForgettingTests(RecheckTestCase):
    def setUp(self):
        super().setUp()
        self.session_id = self.proven()
        self.other = self.make_user("other", calendar_approved=True)
        self.sql("UPDATE users SET sso_refused_at = 1 WHERE id = ?", self.other)

    def save(self, **fields):
        self.client.cookies.clear()
        self.sign_in_as(self.owner)
        resp = self.client.post("/settings", json=fields)
        self.assertEqual(resp.status_code, 204, resp.text)

    def test_switching_it_off_forgets_every_token_and_hold(self):
        self.save(oidc_session_recheck="0")
        row = self.session(self.session_id)
        self.assertEqual((row["refresh_token"], row["recheck_at"], row["rechecked_at"]),
                         (None, None, None))
        self.assertFalse(self.held(self.other))

    def test_another_client_at_the_provider_forgets_them_too(self):
        self.save(oidc_client_id="made-up-other-client")
        self.assertIsNone(self.session(self.session_id)["refresh_token"])

    def test_saving_something_else_forgets_nothing(self):
        self.save(oidc_button_label="Made up")
        self.assertIsNotNone(self.session(self.session_id)["refresh_token"])
        self.assertTrue(self.held(self.other))

    def test_unlinking_forgets_that_accounts(self):
        self.sql("UPDATE users SET sso_refused_at = 1 WHERE id = ?", self.guest)
        asyncio.run(identities.unlink_identity(self.guest, "oidc"))
        self.assertIsNone(self.session(self.session_id)["refresh_token"])
        self.assertFalse(self.held())
        self.assertTrue(self.held(self.other))


class SealedTests(RecheckTestCase):
    """The token at rest, under a key — and under the next one."""

    def test_it_is_sealed_as_it_is_kept_and_as_it_is_replaced(self):
        key = Fernet.generate_key().decode()
        with patch.dict("os.environ", {secrets_box.ENV_VAR: key}):
            secrets_box.reset_cache()
            self.addCleanup(secrets_box.reset_cache)
            session_id = self.signed_in()
            for _ in range(2):
                stored = self.session(session_id)["refresh_token"]
                self.assertTrue(stored.startswith(secrets_box.PREFIX))
                self.assertEqual([secrets_box.readable(stored)], self.idp.refresh_tokens)
                self.checked(session_id)

    def test_one_no_key_opens_is_left_alone_and_unspent(self):
        session_id = self.proven()
        asked = self.token_requests()
        sealed = secrets_box.PREFIX + Fernet(Fernet.generate_key()).encrypt(b"x").decode()
        self.sql("UPDATE sessions SET refresh_token = ? WHERE id = ?", sealed, session_id)
        self.checked(session_id)
        self.assertEqual(self.session(session_id)["refresh_token"], sealed)
        self.assertEqual(self.token_requests(), asked)


class InTheRunningAppTests(RecheckTestCase):
    """The app started whole: the loop runs with nobody loading a page, on the
    real clock's order of things — accepted once, disabled, gone."""

    def test_a_disabled_person_is_signed_out_with_nobody_looking(self):
        session_id = self.signed_in()
        token = self.session(session_id)["refresh_token"]

        async def no_heartbeat():
            await asyncio.Event().wait()

        def wait_until(settled):
            deadline = time.monotonic() + 10
            while not settled():
                self.assertLess(time.monotonic(), deadline, "the loop never got there")
                time.sleep(0.02)

        with patch.object(main, "_heartbeat_loop", no_heartbeat), \
             patch.object(oidc_recheck, "LOOP_SECONDS", 0.05), \
             TestClient(main.app, base_url=ORIGIN, headers={"Origin": ORIGIN}):
            self.due(session_id)
            wait_until(lambda: self.session(session_id)["refresh_token"] != token)
            self.assertIsNotNone(self.session(session_id)["rechecked_at"])
            self.idp.disable_everybody()
            self.due(session_id)
            wait_until(lambda: self.session(session_id) is None)
        self.assertTrue(self.held())
