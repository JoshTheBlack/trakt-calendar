"""Back-channel logout (OpenID Connect Back-Channel Logout 1.0): the identity
provider POSTs a logout token, server to server, and the sessions its sign-in made
here end — app/auth/oidc_backchannel.py and the route in app/auth/oidc_routes.py.

Every check on the token has a test that fails without it: the signature, the
issuer, the audience, the logout event, no nonce, a jti acted on once, sub or sid,
the token's age and type. And what a logout ends: the sessions the provider's
sign-in made for that account and NOTHING ELSE — not a password session of the
same account, not another account's — and, where it names the provider's
session (`sid`), only the sessions made in that one: not the same person's
signed in elsewhere under another sid (`SessionIdTests`).

No network: tests/auth/_oidc_provider.py's made-up provider answers discovery and
the key set.
"""
from __future__ import annotations

import asyncio
import logging
import time
from unittest.mock import patch

from app import auth, authz, db
from app.auth import oidc, oidc_backchannel, oidc_routes, sessions
from app.auth.levels import AuthLevel
from tests.auth._oidc_provider import CLIENT_ID, ISSUER
from tests.auth.test_oidc_routes import OidcTestCase
from tests.support import ORIGIN, load_settings

PATH = oidc.BACKCHANNEL_PATH
FORM = {"content-type": "application/x-www-form-urlencoded"}


class BackchannelTestCase(OidcTestCase):
    SETTINGS = {"oidc_backchannel_logout": True}

    def setUp(self):
        super().setUp()
        for held in (oidc_backchannel.SEEN, oidc_backchannel.BUDGET):
            held.clear()
            self.addCleanup(held.clear)
        self.link_existing(self.owner)
        self.sso = self.session(self.owner, "oidc")
        self.password = self.session(self.owner, None)

    def session(self, user_id: int, made_by: str | None, sid: str | None = None, *,
                issuer: str = ISSUER) -> str:
        return asyncio.run(sessions.create_session(
            user_id, replacing=None, signed_in_with=made_by,
            provider_sid=None if sid is None else oidc.provider_session_id(issuer, sid)))

    def alive(self, session_id: str) -> bool:
        return asyncio.run(db.fetch_one("SELECT 1 FROM sessions WHERE id = ?",
                                        (session_id,))) is not None

    def post(self, token: str | None = None, *, body: str | None = None, headers=None):
        if body is None:
            body = f"logout_token={token if token is not None else self.idp.logout_token()}"
        return self.client.post(PATH, content=body.encode("ascii"), headers=headers or FORM)

    def assertRefused(self, resp):
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.content, b"")
        self.assertEqual(resp.headers.get("cache-control"), "no-store")
        self.assertTrue(self.alive(self.sso), "a refused logout ended a session")


# ── the answer ───────────────────────────────────────────────────────────────


class AnswerTests(BackchannelTestCase):
    def test_a_good_logout_answers_200_no_store_and_ends_the_sso_session(self):
        resp = self.post()
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.content, b"")
        self.assertEqual(resp.headers.get("cache-control"), "no-store")
        self.assertFalse(self.alive(self.sso))

    def test_off_by_default(self):
        self.assertFalse(oidc.Config.from_settings(type(self.make_settings())()).backchannel_logout)
        self.configure(oidc_backchannel_logout=False)
        self.assertRefused(self.post())

    def test_a_json_body_is_refused_here_not_by_the_shape_guard(self):
        resp = self.client.post(PATH, json={"logout_token": self.idp.logout_token()})
        self.assertRefused(resp)

    def test_a_form_body_under_another_content_type_is_refused(self):
        resp = self.post(headers={"content-type": "text/plain"})
        self.assertRefused(resp)

    def test_two_logout_tokens_are_refused(self):
        a, b = self.idp.logout_token(), self.idp.logout_token()
        self.assertRefused(self.post(body=f"logout_token={a}&logout_token={b}"))

    def test_a_body_over_the_cap_is_refused(self):
        padding = "x" * (oidc_backchannel.MAX_BODY_BYTES + 1)
        self.assertRefused(self.post(body=f"logout_token={self.idp.logout_token()}&pad={padding}"))

    def test_a_cross_site_form_reaches_the_route_and_still_needs_a_signed_token(self):
        """The route is exempt from the shape guard, so a browser form posted from
        another site arrives — and is refused for want of a signed token."""
        resp = self.client.post(PATH, content=b"logout_token=made-up-not-a-jwt",
                                headers={**FORM, "origin": "https://elsewhere.example"})
        self.assertRefused(resp)

    def test_every_request_is_rate_limited_per_address(self):
        with patch.object(oidc_backchannel, "BUDGET", oidc_backchannel._Budget(2, 60, 10)):
            self.assertRefused(self.post(body="logout_token=made-up-not-a-jwt"))
            self.assertRefused(self.post(body="logout_token=made-up-not-a-jwt"))
            # A good token, but the address has spent its budget.
            self.assertRefused(self.post())


class BudgetTests(BackchannelTestCase):
    def test_the_window_trails(self):
        budget = oidc_backchannel._Budget(2, 60, 10)
        self.assertTrue(budget.spend("a", 0))
        self.assertTrue(budget.spend("a", 1))
        self.assertFalse(budget.spend("a", 2))
        self.assertTrue(budget.spend("b", 2), "one address spent another's budget")
        self.assertTrue(budget.spend("a", 62))

    def test_it_tracks_a_bounded_number_of_addresses(self):
        budget = oidc_backchannel._Budget(1, 60, 3)
        for n in range(50):
            budget.spend(f"addr-{n}", 0)
        self.assertEqual(len(budget._times), 3)

    def test_one_address_holds_a_bounded_history(self):
        budget = oidc_backchannel._Budget(2, 60, 3)
        for n in range(100):
            budget.spend("a", n / 100)
        self.assertLessEqual(len(budget._times["a"]), 4)


class ShapeGuardExemptionTests(BackchannelTestCase):
    def test_the_exemption_is_this_one_path(self):
        self.assertEqual(authz.SHAPE_GUARD_EXEMPT_PATHS, {PATH})

    def test_every_other_post_still_meets_the_guard(self):
        resp = self.client.post("/auth/oidc/link", content=b"x=1", headers=FORM)
        self.assertEqual(resp.status_code, 415)
        resp = self.client.post(PATH + "/", content=b"x=1", headers=FORM)
        self.assertEqual(resp.status_code, 415)

    def test_the_route_is_declared_public_and_post_only(self):
        route = next(r for r in oidc_routes.router.routes if getattr(r, "path", None) == PATH)
        self.assertEqual(route.methods, {"POST"})
        self.assertEqual(getattr(route.endpoint, authz.LEVEL_ATTR), AuthLevel.PUBLIC)


# ── the token ────────────────────────────────────────────────────────────────


class TokenTests(BackchannelTestCase):
    def test_a_bad_signature_is_refused(self):
        token = self.idp.logout_token()
        head, payload, sig = token.split(".")
        forged = ".".join([head, payload, sig[:-4] + ("AAAA" if sig[-4:] != "AAAA" else "BBBB")])
        self.assertRefused(self.post(forged))

    def test_a_key_the_provider_does_not_publish_is_refused(self):
        self.idp.published = ["rsa-1", "ed-1"]
        self.assertRefused(self.post(self.idp.logout_token(kid="ec-1")))

    def test_an_algorithm_not_allowed_here_is_refused(self):
        self.configure(oidc_backchannel_logout=True, oidc_algorithms="RS256")
        self.assertRefused(self.post(self.idp.logout_token(kid="ec-1")))

    def test_a_wrong_issuer_is_refused(self):
        self.assertRefused(self.post(self.idp.logout_token(iss=ISSUER.rstrip("/"))))

    def test_a_wrong_audience_is_refused(self):
        self.assertRefused(self.post(self.idp.logout_token(aud="made-up-other-client")))

    def test_an_untrusted_extra_audience_is_refused(self):
        self.assertRefused(self.post(self.idp.logout_token(aud=[CLIENT_ID, "made-up-other"],
                                                           azp=CLIENT_ID)))

    def test_a_trusted_extra_audience_is_accepted(self):
        self.configure(oidc_backchannel_logout=True, oidc_extra_audiences="made-up-project")
        resp = self.post(self.idp.logout_token(aud=[CLIENT_ID, "made-up-project"], azp=CLIENT_ID))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(self.alive(self.sso))

    def test_missing_events_is_refused(self):
        self.assertRefused(self.post(self.idp.logout_token(events=None)))

    def test_events_without_the_logout_event_is_refused(self):
        self.assertRefused(self.post(self.idp.logout_token(
            events={"http://schemas.openid.net/event/something-else": {}})))

    def test_events_that_is_not_an_object_is_refused(self):
        self.assertRefused(self.post(self.idp.logout_token(
            events=["http://schemas.openid.net/event/backchannel-logout"])))

    def test_a_nonce_is_refused(self):
        """An ID token carries a nonce; a logout token never does (§2.4)."""
        self.assertRefused(self.post(self.idp.logout_token(nonce="made-up-nonce")))

    def test_neither_sub_nor_sid_is_refused(self):
        self.assertRefused(self.post(self.idp.logout_token(sub=None)))

    def test_a_sub_that_is_not_a_string_is_refused(self):
        self.assertRefused(self.post(self.idp.logout_token(sub=12345)))

    def test_an_empty_or_overlong_sub_is_refused(self):
        self.assertRefused(self.post(self.idp.logout_token(sub="")))
        self.assertRefused(self.post(self.idp.logout_token(sub="s" * (oidc.MAX_SUB_LENGTH + 1))))

    def test_an_empty_jti_is_refused(self):
        self.assertRefused(self.post(self.idp.logout_token(jti="")))

    def test_an_audience_of_only_a_trusted_extra_is_refused(self):
        """Trusted extras may stand BESIDE this client, never in its place."""
        self.configure(oidc_backchannel_logout=True, oidc_extra_audiences="made-up-project")
        self.assertRefused(self.post(self.idp.logout_token(aud="made-up-project")))

    def test_iat_ahead_of_this_clock_is_refused(self):
        """Checked against this module's own clock, not only PyJWT's: a token the
        library would pass, judged at a time it was not yet issued."""
        token = self.idp.logout_token()
        earlier = time.time() - oidc.LEEWAY_SECONDS - 60
        cfg = oidc.Config.from_settings(load_settings())
        disco = asyncio.run(oidc.discover(cfg))
        with self.assertRaises(oidc.OIDCError):
            asyncio.run(oidc_backchannel.validate_logout_token(cfg, disco, token, now=earlier))

    def test_a_missing_jti_is_refused(self):
        self.assertRefused(self.post(self.idp.logout_token(jti=None)))

    def test_a_missing_iat_is_refused(self):
        self.assertRefused(self.post(self.idp.logout_token(iat=None)))

    def test_an_old_iat_is_refused(self):
        old = int(time.time()) - oidc_backchannel.MAX_AGE_SECONDS - oidc.LEEWAY_SECONDS - 5
        self.assertRefused(self.post(self.idp.logout_token(iat=old, exp=None)))

    def test_a_future_iat_is_refused(self):
        ahead = int(time.time()) + oidc.LEEWAY_SECONDS + 30
        self.assertRefused(self.post(self.idp.logout_token(iat=ahead, exp=ahead + 300)))

    def test_an_expired_token_is_refused(self):
        now = int(time.time())
        self.assertRefused(self.post(self.idp.logout_token(iat=now - 300,
                                                           exp=now - oidc.LEEWAY_SECONDS - 5)))

    def test_a_token_typed_as_something_else_is_refused(self):
        self.assertRefused(self.post(self.idp.logout_token(header={"typ": "at+jwt"})))

    def test_a_plain_jwt_type_is_accepted(self):
        self.assertEqual(self.post(self.idp.logout_token(header={"typ": "JWT"})).status_code, 200)

    def test_an_id_token_cannot_stand_in(self):
        """A real ID token for this client: signed, right issuer and audience —
        no logout event, and a nonce."""
        id_token = self.idp.sign(self.idp.claims(nonce="made-up-nonce", jti="made-up-jti-id"))
        self.assertRefused(self.post(id_token))


class ReplayTests(BackchannelTestCase):
    def test_a_replayed_jti_is_refused(self):
        token = self.idp.logout_token()
        self.assertEqual(self.post(token).status_code, 200)
        # Signed in again with the provider; the same token played again must not end it.
        self.sso = self.session(self.owner, "oidc")
        self.assertRefused(self.post(token))

    def test_the_same_jti_in_a_new_token_is_refused(self):
        self.assertEqual(self.post(self.idp.logout_token(jti="made-up-jti-1")).status_code, 200)
        self.sso = self.session(self.owner, "oidc")
        self.assertRefused(self.post(self.idp.logout_token(jti="made-up-jti-1")))

    def test_a_refused_token_spends_no_replay_entry(self):
        self.assertRefused(self.post(self.idp.logout_token(jti="made-up-jti-2", nonce="x")))
        self.assertEqual(self.post(self.idp.logout_token(jti="made-up-jti-2")).status_code, 200)

    def test_a_full_cache_refuses_a_new_token_rather_than_forgetting_one(self):
        with patch.object(oidc_backchannel, "SEEN", oidc_backchannel._Seen(1)):
            first = self.idp.logout_token()
            self.assertEqual(self.post(first).status_code, 200)
            self.sso = self.session(self.owner, "oidc")
            self.assertRefused(self.post(self.idp.logout_token()))
            self.assertRefused(self.post(first))

    def test_an_entry_is_kept_until_the_token_could_not_pass_again(self):
        seen = oidc_backchannel._Seen(10)
        now = 1_000_000.0
        self.assertTrue(seen.admit(ISSUER, "j", now + 5, now))
        self.assertFalse(seen.admit(ISSUER, "j", now + 5, now + 4))
        self.assertTrue(seen.admit(ISSUER, "j", now + 10, now + 6))


# ── what it ends ─────────────────────────────────────────────────────────────


class WhatItEndsTests(BackchannelTestCase):
    def test_a_password_session_is_left_untouched(self):
        self.assertEqual(self.post().status_code, 200)
        self.assertFalse(self.alive(self.sso))
        self.assertTrue(self.alive(self.password))

    def test_a_passkey_or_other_service_session_is_left_untouched(self):
        trakt = self.session(self.owner, "trakt")
        self.assertEqual(self.post().status_code, 200)
        self.assertTrue(self.alive(trakt))

    def test_a_sub_alone_ends_every_sso_session_of_the_account(self):
        second = self.session(self.owner, "oidc")
        with_a_sid = self.session(self.owner, "oidc", "made-up-sid-a")
        self.assertEqual(self.post().status_code, 200)
        self.assertFalse(self.alive(self.sso))
        self.assertFalse(self.alive(second))
        self.assertFalse(self.alive(with_a_sid))
        self.assertTrue(self.alive(self.password))

    def test_another_accounts_sessions_are_left_untouched(self):
        other = self.make_user("made-up-other")
        self.link_identity(other, "oidc", oidc.provider_user_id(ISSUER, "made-up-subject-2"))
        theirs = self.session(other, "oidc")
        self.assertEqual(self.post().status_code, 200)
        self.assertTrue(self.alive(theirs))

    def test_a_sub_linked_to_nobody_ends_nothing_and_is_still_received(self):
        resp = self.post(self.idp.logout_token(sub="made-up-unlinked"))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(self.alive(self.sso))

    def test_a_sub_under_another_issuer_names_nobody_here(self):
        """The link is (iss, sub): the same sub at another issuer is someone else."""
        other_issuer = "https://other.example.test/"
        found = asyncio.run(oidc_backchannel.end_sessions(
            oidc_backchannel.Logout(other_issuer, self.idp.sub, None)))
        self.assertEqual(found, 0)
        self.assertTrue(self.alive(self.sso))


class SessionIdTests(BackchannelTestCase):
    """A logout naming the provider's session ends the sessions made in it.

    Beside setUp's SSO session with no sid (`self.sso`) and password session, the
    owner holds two SSO sessions made in two provider sessions — two devices —
    and a Trakt one, which no case may touch."""

    def setUp(self):
        super().setUp()
        self.a = self.session(self.owner, "oidc", "made-up-sid-a")
        self.b = self.session(self.owner, "oidc", "made-up-sid-b")
        self.trakt = self.session(self.owner, "trakt")

    def logout(self, **claims):
        resp = self.post(self.idp.logout_token(**claims))
        self.assertEqual(resp.status_code, 200, resp.text)

    def assertUntouchedByAnyCase(self):
        self.assertTrue(self.alive(self.password), "a password session ended")
        self.assertTrue(self.alive(self.trakt), "another service's session ended")

    def test_a_sid_alone_ends_the_session_holding_it(self):
        self.logout(sub=None, sid="made-up-sid-a")
        self.assertFalse(self.alive(self.a))
        self.assertTrue(self.alive(self.b))
        self.assertTrue(self.alive(self.sso), "with no account named, no session without a sid may end")
        self.assertUntouchedByAnyCase()

    def test_a_sid_ends_only_its_own_session(self):
        self.logout(sid="made-up-sid-a")
        self.assertFalse(self.alive(self.a))
        self.assertTrue(self.alive(self.b), "a different sid on the same account ended")
        self.assertTrue(self.alive(self.sso), "the fallback ran though the sid was held")
        self.assertUntouchedByAnyCase()

    def test_a_sid_nothing_holds_falls_back_to_the_accounts_sessions_without_one(self):
        self.logout(sid="made-up-sid-unheld")
        older = self.session(self.owner, "oidc")
        self.assertFalse(self.alive(self.sso))
        self.assertTrue(self.alive(older))
        self.assertTrue(self.alive(self.a), "the fallback ended a session holding another sid")
        self.assertTrue(self.alive(self.b), "the fallback ended a session holding another sid")
        self.assertUntouchedByAnyCase()

    def test_the_fallback_ends_every_sso_session_without_a_sid(self):
        second = self.session(self.owner, "oidc")
        self.logout(sid="made-up-sid-unheld")
        self.assertFalse(self.alive(self.sso))
        self.assertFalse(self.alive(second))

    def test_a_sid_alone_that_nothing_holds_ends_nothing(self):
        """No account named, so no account to fall back within."""
        self.logout(sub=None, sid="made-up-sid-unheld")
        for session_id in (self.sso, self.a, self.b):
            self.assertTrue(self.alive(session_id))
        self.assertUntouchedByAnyCase()

    def test_a_sid_names_its_session_only_within_the_account_named(self):
        other = self.make_user("made-up-other")
        self.link_identity(other, "oidc", oidc.provider_user_id(ISSUER, "made-up-subject-2"))
        theirs = self.session(other, "oidc", "made-up-sid-theirs")
        self.logout(sid="made-up-sid-theirs")
        self.assertTrue(self.alive(theirs), "a logout about one account ended another's session")

    def test_a_sid_is_the_issuers_own(self):
        """The same sid under another issuer is another provider's session."""
        elsewhere = self.session(self.owner, "oidc", "made-up-sid-c",
                                 issuer="https://other.example.test/")
        self.logout(sub=None, sid="made-up-sid-c")
        self.assertTrue(self.alive(elsewhere))

    def test_a_sub_linked_to_nobody_ends_nothing_whatever_sid_it_carries(self):
        self.logout(sub="made-up-unlinked", sid="made-up-sid-a")
        self.assertTrue(self.alive(self.a))
        self.assertTrue(self.alive(self.sso))


class SignInRecordsTheSessionIdTests(BackchannelTestCase):
    """The sid a logout matches is the one the ID token named at sign-in."""

    def signed_in_row(self):
        resp = self.sign_in()
        self.assertEqual(resp.status_code, 303, resp.text)
        session_id = resp.cookies[auth.COOKIE_NAME_SECURE]
        return session_id, asyncio.run(db.fetch_one(
            "SELECT provider_sid FROM sessions WHERE id = ?", (session_id,)))

    def test_the_id_tokens_sid_is_stored_and_a_logout_naming_it_ends_that_session(self):
        self.idp.next_claims = {"sid": "made-up-sid-signin"}
        session_id, row = self.signed_in_row()
        self.assertEqual(row["provider_sid"], oidc.provider_session_id(ISSUER, "made-up-sid-signin"))
        other_device = self.session(self.owner, "oidc", "made-up-sid-elsewhere")
        self.assertEqual(self.post(self.idp.logout_token(sid="made-up-sid-signin")).status_code, 200)
        self.assertFalse(self.alive(session_id))
        self.assertTrue(self.alive(other_device))
        self.assertTrue(self.alive(self.password))

    def test_an_id_token_without_a_sid_stores_none(self):
        _, row = self.signed_in_row()
        self.assertIsNone(row["provider_sid"])

    def test_an_unreadable_sid_is_stored_as_none(self):
        for sid in (12345, "", "x" * (oidc.MAX_SUB_LENGTH + 1)):
            with self.subTest(sid=sid):
                self.idp.next_claims = {"sid": sid}
                _, row = self.signed_in_row()
                self.assertIsNone(row["provider_sid"])


class LogTests(BackchannelTestCase):
    def test_no_token_or_claim_reaches_the_log(self):
        token = self.idp.logout_token(sub=self.idp.sub)
        refused = self.idp.logout_token(nonce="made-up-nonce-value")
        with self.assertLogs(level=logging.DEBUG) as logs:
            self.post(token)
            self.post(refused)
        text = "\n".join(logs.output)
        for secret in (token, refused, self.idp.sub, "made-up-nonce-value"):
            self.assertNotIn(secret, text)


class SettingsTabTests(BackchannelTestCase):
    def setUp(self):
        super().setUp()
        self.sign_in_as(self.owner)

    def test_the_tab_draws_the_uri_and_says_sid_is_not_required(self):
        page = self.client.get("/settings/fragments/panel").text
        self.assertIn(f"{ORIGIN}{PATH}", page)
        self.assertIn('name="oidc_backchannel_logout"', page)
        self.assertIn("Session ID (sid) required: no", page)

    def test_the_box_saves(self):
        resp = self.client.post("/settings", json={"oidc_backchannel_logout": "0"})
        self.assertEqual(resp.status_code, 204, resp.text)
        self.assertFalse(load_settings().oidc_backchannel_logout)

    def test_the_connection_test_says_whether_the_provider_sends_them(self):
        self.assertIn("say it sends back-channel logouts",
                      self.client.post("/settings/oidc/test", json={}).text)
        self.idp.discovery.update(backchannel_logout_supported=True,
                                  backchannel_logout_session_supported=True)
        oidc.forget_cached()
        self.assertIn("naming the session it ends",
                      self.client.post("/settings/oidc/test", json={}).text)
