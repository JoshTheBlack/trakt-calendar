"""app/auth/oidc.py — the protocol: discovery, the keys, PAR, the exchange, the
ID token's every check, userinfo, groups, the TLS context and the connection
test. Each security check here has a test that fails without it.

No network: the provider is tests/auth/_oidc_provider.py's MockTransport.
"""
from __future__ import annotations

import datetime
import hashlib
import time
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID

from app.auth import oidc
from tests.auth import _oidc_provider as fake
from tests.auth._oidc_provider import CLIENT_ID, CLIENT_SECRET, ISSUER, FakeProvider

NONCE = "made-up-nonce"


class ProviderTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        oidc.forget_cached()
        self.addCleanup(oidc.forget_cached)
        self.idp = FakeProvider()
        patcher = self.idp.patch()
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cfg = fake.config()

    async def disco(self, cfg=None) -> oidc.Discovery:
        return await oidc.discover(cfg or self.cfg)

    async def validate(self, token: str, *, cfg=None, nonce=NONCE, access_token=None):
        cfg = cfg or self.cfg
        return await oidc.validate_id_token(cfg, await self.disco(cfg), token, nonce=nonce,
                                            access_token=access_token)

    async def refused(self, token: str, reason_part: str, **kw):
        with self.assertRaises(oidc.OIDCError) as raised:
            await self.validate(token, **kw)
        self.assertIn(reason_part, raised.exception.reason)
        return raised.exception


# ── discovery ────────────────────────────────────────────────────────────────


class DiscoveryTests(ProviderTestCase):
    def doc(self, **changes):
        doc = dict(self.idp.discovery)
        for key, value in changes.items():
            if value is None:
                doc.pop(key, None)
            else:
                doc[key] = value
        return doc

    def refuse(self, doc, part):
        with self.assertRaises(oidc.ConfigurationError) as raised:
            oidc.parse_discovery(doc, ISSUER, dev=False)
        self.assertIn(part, raised.exception.reason)

    def test_the_issuer_must_be_the_configured_one_byte_for_byte(self):
        self.refuse(self.doc(issuer=ISSUER.rstrip("/")), "different issuer")
        self.refuse(self.doc(issuer=ISSUER.upper()), "different issuer")

    def test_every_required_endpoint_must_be_there_and_https(self):
        for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            with self.subTest(name=name):
                self.refuse(self.doc(**{name: None}), name)
                self.refuse(self.doc(**{name: "http://idp.example.test/x"}), name)

    def test_an_optional_endpoint_named_must_be_https_too(self):
        self.refuse(self.doc(userinfo_endpoint="http://idp.example.test/u"), "userinfo_endpoint")

    def test_the_code_flow_s256_and_a_signing_algorithm_are_required(self):
        self.refuse(self.doc(response_types_supported=["id_token"]), "authorization code")
        self.refuse(self.doc(code_challenge_methods_supported=["plain"]), "S256")
        self.refuse(self.doc(id_token_signing_alg_values_supported=None), "signing algorithm")

    def test_basic_auth_is_assumed_when_none_is_listed(self):
        disco = oidc.parse_discovery(self.doc(token_endpoint_auth_methods_supported=None),
                                     ISSUER, dev=False)
        self.assertEqual(oidc.client_auth_method(disco), "client_secret_basic")

    async def test_discovery_is_cached_and_read_once(self):
        await self.disco()
        await self.disco()
        self.assertEqual(self.idp.calls_to(oidc.discovery_url(ISSUER)), 1)

    async def test_a_redirect_is_an_error_never_followed(self):
        def redirecting(request):
            return httpx.Response(302, headers={"location": "https://elsewhere.example.test/"})
        with patch.object(oidc, "http_client",
                          lambda ca: httpx.AsyncClient(transport=httpx.MockTransport(redirecting))):
            with self.assertRaises(oidc.OIDCError) as raised:
                await oidc.discover(self.cfg, fresh=True)
        self.assertIn("302", raised.exception.reason)

    async def test_an_answer_past_the_size_cap_is_refused(self):
        def huge(request):
            return httpx.Response(200, content=b" " * (oidc.MAX_BODY_BYTES + 1))
        with patch.object(oidc, "http_client",
                          lambda ca: httpx.AsyncClient(transport=httpx.MockTransport(huge))):
            with self.assertRaises(oidc.OIDCError) as raised:
                await oidc.discover(self.cfg, fresh=True)
        self.assertIn("too large", raised.exception.reason)


class TheRealClientTests(unittest.TestCase):
    """The client every call is made with, unpatched."""

    def setUp(self):
        oidc._ssl_cache = None
        self.addCleanup(setattr, oidc, "_ssl_cache", None)

    def test_it_follows_no_redirect(self):
        self.assertFalse(oidc.http_client("").follow_redirects)


class IssuerAndConfigurationTests(unittest.TestCase):
    def test_an_issuer_must_be_https_with_no_query_or_fragment(self):
        self.assertIsNone(oidc.issuer_error(ISSUER, dev=False))
        for bad in ("http://idp.example.test/", "https://idp.example.test/?a=1",
                    "https://idp.example.test/#x", "idp.example.test", "https://u:p@idp.example.test/"):
            with self.subTest(bad=bad):
                self.assertIsNotNone(oidc.issuer_error(bad, dev=False))

    def test_the_account_page_is_any_https_address_and_nothing_else(self):
        for good in ("", "  ", "https://idp.example.test", "https://idp.example.test/",
                     "https://idp.example.test:9443/", "https://idp.example.test/realms/x/account",
                     "https://idp.example.test/if/user/#/settings", "https://idp.example.test/?tab=me"):
            with self.subTest(good=good):
                self.assertIsNone(oidc.account_url_error(good, dev=False))
        for bad in ("http://idp.example.test/", "javascript:alert(1)", "data:text/html,x",
                    "//idp.example.test/", "/account", "idp.example.test", "https://",
                    "https://u:p@idp.example.test/", "https://u@idp.example.test/",
                    "https://idp.example.test/a b", "https://idp.example\n.test/",
                    "java\tscript:alert(1)", "https://idp.example.test\\@evil.example.com/",
                    "https://[bad/", "https://idp.example.test:port/", "http://localhost:9000/"):
            with self.subTest(bad=bad):
                self.assertIsNotNone(oidc.account_url_error(bad, dev=False))
        self.assertIsNone(oidc.account_url_error("http://localhost:9000/", dev=True))

    def test_the_development_override_admits_http_on_loopback_only(self):
        self.assertIsNone(oidc.issuer_error("http://localhost:9000/", dev=True))
        self.assertIsNone(oidc.issuer_error("http://127.0.0.1:9000/", dev=True))
        self.assertIsNotNone(oidc.issuer_error("http://idp.example.test/", dev=True))
        self.assertIsNotNone(oidc.issuer_error("http://localhost:9000/", dev=False))

    def test_the_override_is_the_environment_variable_exactly(self):
        with patch.dict("os.environ", {oidc.DEVELOPMENT_ENV: "1"}):
            self.assertTrue(oidc.development_http_allowed())
        with patch.dict("os.environ", {oidc.DEVELOPMENT_ENV: "yes"}):
            self.assertFalse(oidc.development_http_allowed())

    def disco(self, **changes) -> oidc.Discovery:
        doc = dict(FakeProvider().discovery)
        doc.update(changes)
        return oidc.parse_discovery({k: v for k, v in doc.items() if v is not None}, ISSUER, dev=False)

    def test_what_a_token_may_use_is_the_allowlist_and_discovery(self):
        disco = self.disco(id_token_signing_alg_values_supported=["RS256", "HS256"])
        self.assertEqual(oidc.effective_algorithms(fake.config(algorithms=("ES256", "RS256")), disco),
                         ("RS256",))
        self.assertIn("signing algorithms",
                      oidc.configuration_error(fake.config(algorithms=("ES256",)), disco))

    def test_none_and_hs256_can_never_be_allowed(self):
        self.assertEqual(oidc.parse_algorithms("none HS256 HS512 ES256"), ("ES256",))
        self.assertNotIn("none", oidc.ALGORITHMS)
        self.assertFalse(any(alg.startswith("HS") for alg in oidc.ALGORITHMS))

    def test_par_required_needs_the_endpoint_and_logout_needs_end_session(self):
        self.assertIn("PAR", oidc.configuration_error(fake.config(require_par=True), self.disco()))
        self.assertIn("end-session", oidc.configuration_error(
            fake.config(provider_logout=True), self.disco(end_session_endpoint=None)))

    def test_a_provider_offering_no_secret_method_is_refused(self):
        disco = self.disco(token_endpoint_auth_methods_supported=["private_key_jwt"])
        self.assertIn("client_secret", oidc.configuration_error(fake.config(), disco))

    def test_the_identity_key_is_issuer_and_subject(self):
        self.assertEqual(oidc.provider_user_id(ISSUER, "abc"), f"{ISSUER}#abc")

    def test_openid_is_always_in_the_scope_once(self):
        self.assertEqual(fake.config(scopes="profile openid groups openid").scope,
                         "openid profile groups")
        self.assertEqual(fake.config(scopes="").scope, "openid")


# ── the ID token ─────────────────────────────────────────────────────────────


class IdTokenTests(ProviderTestCase):
    def token(self, kid=None, header=None, **claims):
        return self.idp.sign(self.idp.claims(nonce=NONCE, **claims), kid=kid, header=header)

    async def test_a_good_token_passes_with_each_key_type(self):
        for kid in ("ec-1", "rsa-1", "ed-1"):
            with self.subTest(kid=kid):
                claims = await self.validate(self.token(kid=kid))
                self.assertEqual(claims["sub"], self.idp.sub)

    async def test_a_token_for_another_client_is_refused(self):
        await self.refused(self.token(aud="another-client"), "not issued to this client")

    async def test_an_untrusted_extra_audience_is_refused(self):
        await self.refused(self.token(aud=[CLIENT_ID, "project-1"], azp=CLIENT_ID),
                           "not trusted")

    async def test_a_trusted_extra_audience_needs_azp(self):
        cfg = fake.config(extra_audiences=frozenset({"project-1"}))
        await self.refused(self.token(aud=[CLIENT_ID, "project-1"]), "no authorized party", cfg=cfg)
        claims = await self.validate(self.token(aud=[CLIENT_ID, "project-1"], azp=CLIENT_ID), cfg=cfg)
        self.assertEqual(claims["azp"], CLIENT_ID)

    async def test_an_azp_naming_another_client_is_refused(self):
        await self.refused(self.token(azp="another-client"), "authorized party")

    async def test_another_issuer_is_refused(self):
        await self.refused(self.token(iss="https://evil.example.test/"), "different issuer")

    async def test_an_expired_token_is_refused(self):
        now = int(time.time())
        await self.refused(self.token(exp=now - 3600, iat=now - 4000), "expired")

    async def test_a_token_issued_too_long_ago_is_refused(self):
        now = int(time.time())
        await self.refused(self.token(iat=now - oidc.MAX_TOKEN_AGE_SECONDS - 5, exp=now + 300),
                           "too long ago")

    async def test_a_token_issued_in_the_future_is_refused(self):
        now = int(time.time())
        with self.assertRaises(oidc.OIDCError):
            await self.validate(self.token(iat=now + 600, exp=now + 900))

    async def test_a_wrong_or_missing_nonce_is_refused(self):
        await self.refused(self.token(), "nonce", nonce="another-nonce")
        await self.refused(self.idp.sign(self.idp.claims()), "nonce")

    async def test_a_token_naming_nobody_is_refused(self):
        await self.refused(self.token(sub=""), "names nobody")
        await self.refused(self.token(sub="x" * 256), "names nobody")

    async def test_alg_none_is_refused(self):
        unsigned = jwt.encode(self.idp.claims(nonce=NONCE), None, algorithm="none")
        await self.refused(unsigned, "algorithm not allowed")

    async def test_hs256_signed_with_the_client_secret_is_refused(self):
        forged = jwt.encode(self.idp.claims(nonce=NONCE), CLIENT_SECRET + "-padded-to-32-bytes!",
                            algorithm="HS256", headers={"kid": "ec-1"})
        await self.refused(forged, "algorithm not allowed")

    async def test_an_algorithm_outside_the_allowlist_is_refused(self):
        await self.refused(self.token(kid="rsa-1"), "algorithm not allowed",
                           cfg=fake.config(algorithms=("ES256",)))

    async def test_an_algorithm_discovery_does_not_offer_is_refused(self):
        self.idp.discovery["id_token_signing_alg_values_supported"] = ["ES256", "RS256"]
        await self.refused(self.token(kid="ed-1"), "algorithm not allowed")

    async def test_a_forged_signature_is_refused(self):
        stranger = ec.generate_private_key(ec.SECP256R1())
        forged = jwt.encode(self.idp.claims(nonce=NONCE), stranger, algorithm="ES256",
                            headers={"kid": "ec-1"})
        await self.refused(forged, "signature")

    async def test_a_tampered_payload_is_refused(self):
        head, _body, sig = self.token().split(".")
        other = self.token(sub="someone-else").split(".")[1]
        await self.refused(".".join((head, other, sig)), "signature")

    async def test_an_encrypted_token_is_refused(self):
        await self.refused("a.b.c.d.e", "encrypted")

    async def test_a_critical_header_is_refused(self):
        # PyJWT refuses a crit it does not understand while reading the header;
        # oidc.verified_jwt refuses any crit beside that. Either way, refused.
        with self.assertRaises(oidc.OIDCError):
            await self.validate(self.token(header={"crit": ["exp"]}))

    async def test_a_key_the_token_points_at_is_never_fetched(self):
        stranger = ec.generate_private_key(ec.SECP256R1())
        forged = jwt.encode(self.idp.claims(nonce=NONCE), stranger, algorithm="ES256",
                            headers={"kid": "attacker", "jku": "https://evil.example.test/jwks",
                                     "x5u": "https://evil.example.test/cert"})
        await self.refused(forged, "no key")
        self.assertFalse(any("evil.example.test" in str(r.url) for r in self.idp.requests))

    async def test_an_unknown_kid_refetches_once_then_is_refused(self):
        await self.validate(self.token())  # the set read, once
        jwks = self.idp.discovery["jwks_uri"]
        self.assertEqual(self.idp.calls_to(jwks), 1)
        # A minute on: an unknown kid may ask again — once.
        oidc._key_cache.fetched_at -= oidc.JWKS_REFETCH_SECONDS + 1
        for n in range(50):
            stranger = ec.generate_private_key(ec.SECP256R1())
            token = jwt.encode(self.idp.claims(nonce=NONCE), stranger, algorithm="ES256",
                               headers={"kid": f"unknown-{n}"})
            with self.assertRaises(oidc.OIDCError):
                await self.validate(token)
        # The first read, and one refetch: fifty made-up kids within the minute after.
        self.assertEqual(self.idp.calls_to(jwks), 2)

    async def test_an_unknown_kid_right_after_a_read_asks_nothing_more(self):
        await self.validate(self.token())
        stranger = ec.generate_private_key(ec.SECP256R1())
        token = jwt.encode(self.idp.claims(nonce=NONCE), stranger, algorithm="ES256",
                           headers={"kid": "unknown"})
        with self.assertRaises(oidc.OIDCError):
            await self.validate(token)
        self.assertEqual(self.idp.calls_to(self.idp.discovery["jwks_uri"]), 1)

    async def test_a_rotated_key_is_found_by_the_refetch(self):
        await self.validate(self.token())  # the set is cached without the new key
        self.idp.keys["ec-2"] = (ec.generate_private_key(ec.SECP256R1()), "ES256")
        self.idp.published.append("ec-2")
        with patch.object(oidc, "JWKS_REFETCH_SECONDS", 0):
            claims = await self.validate(self.token(kid="ec-2"))
        self.assertEqual(claims["sub"], self.idp.sub)

    async def test_no_kid_is_accepted_only_when_exactly_one_key_fits(self):
        key, _ = self.idp.keys["ec-1"]
        no_kid = jwt.encode(self.idp.claims(nonce=NONCE), key, algorithm="ES256")
        self.assertEqual((await self.validate(no_kid))["sub"], self.idp.sub)
        oidc.forget_cached()
        self.idp.keys["ec-2"] = (ec.generate_private_key(ec.SECP256R1()), "ES256")
        self.idp.published.append("ec-2")
        await self.refused(no_kid, "more than one")

    async def test_a_short_rsa_key_is_refused(self):
        self.idp.keys["rsa-1"] = (rsa.generate_private_key(public_exponent=65537, key_size=1024), "RS256")
        await self.refused(self.token(kid="rsa-1"), "too short")

    async def test_at_hash_is_checked_when_present(self):
        digest = hashlib.sha256(b"made-up-access-token").digest()
        good = oidc._left_half(digest)
        claims = await self.validate(self.token(at_hash=good), access_token="made-up-access-token")
        self.assertEqual(claims["at_hash"], good)
        await self.refused(self.token(at_hash=good), "at_hash", access_token="another-access-token")


# ── the flow ─────────────────────────────────────────────────────────────────


class AuthorizationTests(ProviderTestCase):
    async def url(self, cfg=None, **kw):
        cfg = cfg or self.cfg
        return await oidc.authorization_url(
            cfg, await self.disco(cfg), redirect_to="https://app.example.test/auth/oidc/callback",
            state="made-up-state", verifier="v" * 43, prompt_login=kw.get("prompt_login", False))

    async def test_without_par_the_whole_request_is_on_the_query(self):
        params = parse_qs(urlsplit(await self.url()).query)
        self.assertEqual(params["response_type"], ["code"])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["nonce"], [oidc.nonce_for("v" * 43)])
        self.assertNotIn("prompt", params)

    async def test_a_link_asks_the_provider_to_ask_who_is_there(self):
        params = parse_qs(urlsplit(await self.url(prompt_login=True)).query)
        self.assertEqual(params["prompt"], ["login"])

    async def test_with_par_the_browser_carries_only_the_request_uri(self):
        self.idp.discovery["pushed_authorization_request_endpoint"] = f"{fake.BASE}/par"
        params = parse_qs(urlsplit(await self.url()).query)
        self.assertEqual(set(params), {"client_id", "request_uri"})
        pushed = self.idp.pushed[params["request_uri"][0]]
        self.assertEqual(pushed["state"], "made-up-state")
        self.assertEqual(pushed["code_challenge_method"], "S256")

    async def test_par_required_and_not_offered_is_refused(self):
        with self.assertRaises(oidc.ConfigurationError):
            await self.url(cfg=fake.config(require_par=True))

    async def test_a_refused_par_is_an_error_naming_only_the_standard_code(self):
        self.idp.discovery["pushed_authorization_request_endpoint"] = f"{fake.BASE}/par"
        with self.assertRaises(oidc.OIDCError) as raised:
            await self.url(cfg=fake.config(client_secret="wrong-secret"))
        self.assertIn("invalid_client", raised.exception.reason)

    def test_the_nonce_is_derived_and_says_nothing_about_the_challenge(self):
        verifier, challenge = oidc.pkce_pair()
        self.assertEqual(len(verifier), 43)
        self.assertEqual(oidc.nonce_for(verifier), oidc.nonce_for(verifier))
        self.assertNotEqual(oidc.nonce_for(verifier), challenge)


class ExchangeTests(ProviderTestCase):
    async def exchange(self, cfg=None, verifier="v" * 43):
        cfg = cfg or self.cfg
        disco = await self.disco(cfg)
        url = await oidc.authorization_url(cfg, disco, redirect_to="https://app.example.test/cb",
                                           state="s", verifier="v" * 43, prompt_login=False)
        code = self.idp.authorize(url)
        return await oidc.exchange_code(cfg, disco, code=code, redirect_to="https://app.example.test/cb",
                                        verifier=verifier)

    async def test_a_good_exchange_returns_the_id_token_and_access_token(self):
        tokens = await self.exchange()
        self.assertEqual(tokens.access_token, self.idp.access_token)
        self.assertTrue(tokens.id_token)

    async def test_the_providers_own_text_never_reaches_the_error(self):
        with self.assertRaises(oidc.OIDCError) as raised:
            await self.exchange(verifier="w" * 43)
        self.assertIn("invalid_grant", raised.exception.reason)
        self.assertNotIn("made-up provider text", str(raised.exception))

    async def test_a_token_type_other_than_bearer_is_refused(self):
        self.idp.token_extra = {"token_type": "DPoP"}
        with self.assertRaises(oidc.OIDCError):
            await self.exchange()

    async def test_an_answer_with_no_id_token_is_refused(self):
        self.idp.token_extra = {"id_token": None}
        with self.assertRaises(oidc.OIDCError):
            await self.exchange()

    async def test_basic_auth_form_encodes_a_secret_with_a_colon(self):
        disco = await self.disco()
        headers, body = oidc._client_auth(fake.config(client_secret="a:b%c d"), disco, {})
        import base64
        pair = base64.b64decode(headers["Authorization"][6:]).decode()
        self.assertEqual(pair, f"{CLIENT_ID}:a%3Ab%25c+d")
        self.assertNotIn("client_secret", body)

    async def test_the_post_method_is_used_only_when_basic_is_not_offered(self):
        self.idp.discovery["token_endpoint_auth_methods_supported"] = ["client_secret_post"]
        tokens = await self.exchange()
        self.assertTrue(tokens.id_token)
        sent = [r for r in self.idp.requests if str(r.url) == f"{fake.BASE}/token"][-1]
        self.assertNotIn("authorization", sent.headers)


class UserinfoTests(ProviderTestCase):
    async def test_an_answer_about_somebody_else_is_refused(self):
        self.idp.userinfo_sub = "someone-else"
        with self.assertRaises(oidc.UserinfoMismatch):
            await oidc.fetch_userinfo(self.cfg, await self.disco(), self.idp.access_token,
                                      sub=self.idp.sub)

    async def test_a_signed_answer_is_verified(self):
        self.idp.userinfo_signed = True
        self.idp.userinfo = {"groups": ["made-up-group"]}
        claims = await oidc.fetch_userinfo(self.cfg, await self.disco(), self.idp.access_token,
                                           sub=self.idp.sub)
        self.assertEqual(claims["groups"], ["made-up-group"])

    async def test_a_signed_answer_without_an_audience_is_refused(self):
        disco = await self.disco()
        token = self.idp.sign({"iss": ISSUER, "sub": self.idp.sub})
        with self.assertRaises(oidc.OIDCError):
            await oidc.verified_jwt(self.cfg, disco, token, stage="userinfo",
                                    require=("iss", "aud", "sub"))

    async def test_an_unreachable_userinfo_is_none_not_an_answer(self):
        self.idp.userinfo = None
        self.assertIsNone(await oidc.fetch_userinfo(self.cfg, await self.disco(),
                                                    self.idp.access_token, sub=self.idp.sub))


class ClaimShapeTests(unittest.TestCase):
    def test_groups_are_strings_or_nothing(self):
        self.assertIsNone(oidc.groups_in({}, "groups"))
        self.assertEqual(oidc.groups_in({"groups": "a"}, "groups"), ("a",))
        self.assertEqual(oidc.groups_in({"groups": ["a", "b"]}, "groups"), ("a", "b"))
        self.assertEqual(oidc.groups_in({"groups": ["a", 1]}, "groups"), ())
        self.assertEqual(oidc.groups_in({"groups": {"a": True}}, "groups"), ())

    def test_the_display_name_prefers_the_username(self):
        self.assertEqual(oidc.display_name({"name": "N", "preferred_username": "P"}), "P")
        self.assertEqual(oidc.display_name({}, {"nickname": "K"}), "K")
        self.assertIsNone(oidc.display_name({}, None))

    def test_the_sign_out_address_is_the_providers_with_our_own_return(self):
        disco = oidc.parse_discovery(FakeProvider().discovery, ISSUER, dev=False)
        url = oidc.end_session_url(disco, id_token="t", client_id=CLIENT_ID,
                                   public_base_url="https://app.example.test")
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params["post_logout_redirect_uri"],
                         ["https://app.example.test/auth/oidc/signed-out"])
        self.assertEqual(params["id_token_hint"], ["t"])


# ── TLS and the CA field ─────────────────────────────────────────────────────


def _certificate_pem() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "made-up CA")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM).decode()


class TlsTests(unittest.TestCase):
    def setUp(self):
        oidc._ssl_cache = None
        self.addCleanup(setattr, oidc, "_ssl_cache", None)

    def test_the_context_is_httpx_default_and_touches_no_group_or_cipher(self):
        """The hybrid post-quantum key exchange comes from OpenSSL's defaults;
        nothing here may narrow them."""
        made = MagicMock()
        pem = _certificate_pem()
        with patch.object(httpx, "create_ssl_context", return_value=made) as create:
            self.assertIs(oidc.ssl_context(pem), made)
        create.assert_called_once_with()
        called = {c[0] for c in made.method_calls}
        self.assertEqual(called, {"load_verify_locations"})
        made.load_verify_locations.assert_called_once_with(cadata=pem.strip())

    def test_no_ca_means_the_default_context_untouched(self):
        made = MagicMock()
        with patch.object(httpx, "create_ssl_context", return_value=made):
            oidc.ssl_context("")
        self.assertEqual(made.method_calls, [])

    def test_the_ca_field_takes_certificates_only(self):
        pem = _certificate_pem()
        self.assertIsNone(oidc.ca_pem_error(""))
        self.assertIsNone(oidc.ca_pem_error(pem))
        self.assertIsNotNone(oidc.ca_pem_error("not a certificate"))
        private = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode()
        self.assertIsNotNone(oidc.ca_pem_error(pem + private))
        self.assertIsNotNone(oidc.ca_pem_error(pem * (oidc.MAX_CA_CERTIFICATES + 1)))


class ConnectionTestTests(ProviderTestCase):
    async def test_an_accepted_secret_is_said_so(self):
        report = await oidc.check_connection(self.cfg, "https://app.example.test")
        self.assertEqual(report.lines[-1].ok, True)
        self.assertTrue(all(line.ok is not False for line in report.lines))

    async def test_a_refused_secret_is_said_so(self):
        report = await oidc.check_connection(fake.config(client_secret="wrong-secret"),
                                             "https://app.example.test")
        self.assertIs(report.lines[-1].ok, False)
        self.assertFalse(any("made-up provider text" in line.text for line in report.lines))

    async def test_an_unreadable_discovery_is_one_plain_line(self):
        report = await oidc.check_connection(fake.config(issuer="https://other.example.test/"),
                                             "https://app.example.test")
        self.assertEqual([line.ok for line in report.lines], [False])


if __name__ == "__main__":
    unittest.main()
