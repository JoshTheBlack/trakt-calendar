"""A made-up OpenID provider for the single sign-on tests, as an
httpx.MockTransport: discovery, the key set, PAR, the token endpoint and userinfo.

Every key is made per run by `cryptography`, and every value is made up. Nothing
here reaches a network: app/auth/oidc.py's `http_client` is patched to a client
over this transport (`FakeProvider.patch`).

THE TOKEN ENDPOINT IS A REAL ONE IN MINIATURE: it authenticates the client
(Basic, or the post body), checks the code was one it issued, single use, and
that the verifier answers the challenge the authorization asked with — so a
test about the app's side is not passing because the provider believes anything.
What it signs is `next_claims` (whatever a test set) laid over the claims a real
provider would issue for the authorization it saw, nonce included.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from unittest.mock import patch
from urllib.parse import parse_qs, unquote_plus, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

from app.auth import oidc

ISSUER = "https://idp.example.test/application/o/distrakkl/"
CLIENT_ID = "made-up-client-id"
CLIENT_SECRET = "made-up-client-secret"
BASE = "https://idp.example.test"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class FakeProvider:
    def __init__(self):
        self.keys = {
            "ec-1": (ec.generate_private_key(ec.SECP256R1()), "ES256"),
            "rsa-1": (rsa.generate_private_key(public_exponent=65537, key_size=2048), "RS256"),
            "ed-1": (ed25519.Ed25519PrivateKey.generate(), "EdDSA"),
        }
        self.published = ["ec-1", "rsa-1", "ed-1"]
        self.discovery = {
            "issuer": ISSUER,
            "authorization_endpoint": f"{BASE}/authorize",
            "token_endpoint": f"{BASE}/token",
            "jwks_uri": f"{BASE}/jwks",
            "userinfo_endpoint": f"{BASE}/userinfo",
            "end_session_endpoint": f"{BASE}/end-session",
            "response_types_supported": ["code"],
            "code_challenge_methods_supported": ["S256"],
            "id_token_signing_alg_values_supported": ["ES256", "RS256", "EdDSA"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
        }
        self.requests: list[httpx.Request] = []
        self.codes: dict[str, dict] = {}       # code -> the authorization it answers
        self.pushed: dict[str, dict] = {}      # request_uri -> the pushed parameters
        self.next_claims: dict = {}            # laid over the ID token's claims
        self.next_header: dict = {}
        self.sign_with = "ec-1"
        self.token_extra: dict = {}            # laid over the token response
        self.token_status: int | None = None   # force a status from the token endpoint
        self.token_error: str | None = None
        self.userinfo: dict | None = {}        # None: userinfo answers 500
        self.userinfo_sub: str | None = None   # a different sub, to substitute an answer
        self.userinfo_signed = False
        self.sub = "made-up-subject-1"
        self.access_token = "made-up-access-token"
        self.raw_id_token: str | None = None   # send this exact ID token
        self.grants_offline = False            # answer offline_access with a refresh token
        self.rotates = True                    # replace a refresh token as it is spent
        self.refresh_tokens: list[str] = []    # the ones still good
        self.refresh_fails: httpx.Response | Exception | None = None  # answer every refresh so

    # ── the transport ────────────────────────────────────────────────────

    def client(self, ca_pem: str = "") -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle),
                                 follow_redirects=False)

    def patch(self):
        return patch.object(oidc, "http_client", self.client)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url).split("?", 1)[0]
        if url == oidc.discovery_url(ISSUER):
            return httpx.Response(200, json=self.discovery)
        if url == self.discovery.get("jwks_uri"):
            return httpx.Response(200, json={"keys": [self.jwk(kid) for kid in self.published]})
        if url == self.discovery.get("pushed_authorization_request_endpoint"):
            return self.par(request)
        if url == self.discovery.get("token_endpoint"):
            return self.token(request)
        if url == self.discovery.get("userinfo_endpoint"):
            return self.userinfo_answer(request)
        return httpx.Response(404)

    def calls_to(self, url: str) -> int:
        return sum(1 for r in self.requests if str(r.url).split("?", 1)[0] == url)

    # ── keys ─────────────────────────────────────────────────────────────

    def jwk(self, kid: str) -> dict:
        key, alg = self.keys[kid]
        algorithm = jwt.get_algorithm_by_name(alg)
        data = json.loads(algorithm.to_jwk(key.public_key()))
        data.update({"kid": kid, "use": "sig", "alg": alg})
        return data

    def sign(self, claims: dict, *, kid: str | None = None, header: dict | None = None) -> str:
        kid = kid or self.sign_with
        key, alg = self.keys[kid]
        headers = {"kid": kid, **(header or {})}
        return jwt.encode(claims, key, algorithm=headers.pop("alg", alg), headers=headers)

    def claims(self, nonce: str | None = None, **overrides) -> dict:
        now = int(time.time())
        base = {"iss": ISSUER, "sub": self.sub, "aud": CLIENT_ID, "exp": now + 300,
                "iat": now, "preferred_username": "made-up-person"}
        if nonce is not None:
            base["nonce"] = nonce
        base.update(overrides)
        return {k: v for k, v in base.items() if v is not None}

    def logout_token(self, *, kid: str | None = None, header: dict | None = None,
                     **overrides) -> str:
        """A back-channel logout token as a provider sends one (Back-Channel
        Logout 1.0 §2.4): explicitly typed, the logout event, a fresh jti, this
        provider's sub. An override of None leaves that claim out."""
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": CLIENT_ID, "iat": now, "exp": now + 120,
                  "jti": "made-up-jti-" + secrets.token_urlsafe(8), "sub": self.sub,
                  "events": {"http://schemas.openid.net/event/backchannel-logout": {}}}
        claims.update(overrides)
        claims = {k: v for k, v in claims.items() if v is not None}
        return self.sign(claims, kid=kid, header={"typ": "logout+jwt", **(header or {})})

    # ── endpoints ────────────────────────────────────────────────────────

    def client_authenticated(self, request: httpx.Request, form: dict) -> bool:
        header = request.headers.get("authorization", "")
        if header.startswith("Basic "):
            pair = base64.b64decode(header[6:]).decode()
            user, _, password = pair.partition(":")
            return unquote_plus(user) == CLIENT_ID and unquote_plus(password) == CLIENT_SECRET
        return form.get("client_id") == CLIENT_ID and form.get("client_secret") == CLIENT_SECRET

    @staticmethod
    def form(request: httpx.Request) -> dict:
        return {k: v[-1] for k, v in parse_qs(request.content.decode()).items()}

    def authorize(self, authorize_url: str) -> str:
        """What the provider's authorization page does once the person signs in:
        remembers the request and hands back a code."""
        params = {k: v[-1] for k, v in parse_qs(urlsplit(authorize_url).query).items()}
        if "request_uri" in params:
            params = {**self.pushed[params["request_uri"]], **params}
        code = "made-up-code-" + secrets.token_urlsafe(8)
        self.codes[code] = params
        return code

    def par(self, request: httpx.Request) -> httpx.Response:
        form = self.form(request)
        if not self.client_authenticated(request, form):
            return httpx.Response(401, json={"error": "invalid_client"})
        uri = "urn:example:request_uri:" + secrets.token_urlsafe(8)
        self.pushed[uri] = form
        return httpx.Response(201, json={"request_uri": uri, "expires_in": 60})

    def token(self, request: httpx.Request) -> httpx.Response:
        form = self.form(request)
        if not self.client_authenticated(request, form):
            return httpx.Response(401, json={"error": "invalid_client",
                                             "error_description": "made-up provider text"})
        if self.token_status is not None:
            return httpx.Response(self.token_status, json={"error": self.token_error or "server_error"})
        if form.get("grant_type") == "refresh_token":
            return self.refreshed(form)
        asked = self.codes.pop(form.get("code", ""), None)
        if asked is None:
            return httpx.Response(400, json={"error": "invalid_grant",
                                             "error_description": "made-up provider text"})
        challenge = _b64(hashlib.sha256(form.get("code_verifier", "").encode()).digest())
        if challenge != asked.get("code_challenge") or form.get("redirect_uri") != asked.get("redirect_uri"):
            return httpx.Response(400, json={"error": "invalid_grant"})
        claims = {"nonce": asked.get("nonce"), **self.next_claims}
        id_token = self.raw_id_token or self.sign(self.claims(**claims), header=self.next_header)
        body = {"access_token": self.access_token, "token_type": "Bearer",
                "expires_in": 300, "id_token": id_token}
        if self.grants_offline and "offline_access" in asked.get("scope", "").split():
            body["refresh_token"] = self.issue_refresh_token()
        return httpx.Response(200, json={**body, **self.token_extra})

    def issue_refresh_token(self) -> str:
        token = "made-up-refresh-" + secrets.token_urlsafe(8)
        self.refresh_tokens.append(token)
        return token

    def refreshed(self, form: dict) -> httpx.Response:
        if isinstance(self.refresh_fails, Exception):
            raise self.refresh_fails
        if self.refresh_fails is not None:
            return self.refresh_fails
        token = form.get("refresh_token", "")
        if token not in self.refresh_tokens:
            return httpx.Response(400, json={"error": "invalid_grant",
                                             "error_description": "made-up provider text"})
        body = {"access_token": self.access_token, "token_type": "Bearer", "expires_in": 300}
        if self.rotates:
            self.refresh_tokens.remove(token)
            body["refresh_token"] = self.issue_refresh_token()
        return httpx.Response(200, json=body)

    def disable_everybody(self) -> None:
        """What a provider does as an account is disabled: its tokens go."""
        self.refresh_tokens.clear()

    def userinfo_answer(self, request: httpx.Request) -> httpx.Response:
        if self.userinfo is None:
            return httpx.Response(500)
        if request.headers.get("authorization") != f"Bearer {self.access_token}":
            return httpx.Response(401)
        claims = {"sub": self.userinfo_sub or self.sub, **self.userinfo}
        if self.userinfo_signed:
            signed = self.sign({"iss": ISSUER, "aud": CLIENT_ID, **claims})
            return httpx.Response(200, content=signed.encode(),
                                  headers={"content-type": "application/jwt"})
        return httpx.Response(200, json=claims)


def config(**overrides) -> oidc.Config:
    base = dict(issuer=ISSUER, client_id=CLIENT_ID, client_secret=CLIENT_SECRET,
                algorithms=("ES256", "RS256", "EdDSA"))
    base.update(overrides)
    return oidc.Config(**base)
