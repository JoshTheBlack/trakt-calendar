"""OpenID Connect — the protocol, and nothing about accounts.

An operator points this instance at ONE OpenID provider (Authentik, Keycloak,
Zitadel, single-tenant Entra ID, ...) and people sign in through it. This module
speaks to that provider: discovery, its signing keys, pushed authorization, the
authorization URL, the code exchange, the ID token's validation, userinfo, and
the connection test the Settings panel offers. Who that makes somebody here is
app/auth/oidc_routes.py's and provider_login's; what a group claim grants is
app/auth/oidc_claims.py's.

THE AUTHORIZATION CODE FLOW, AND NOTHING ELSE. response_type=code with PKCE
(S256 only) and a nonce on every request, a confidential client authenticating
every exchange with its secret, and the default query response mode. No
implicit or hybrid flow: a token that arrives in a URL fragment is a token a
browser extension, a log or a referrer can read.

EVERY CHECK IS EXACT. The issuer is compared byte for byte — with the configured
value, with discovery's (OpenID Connect Discovery §4.3), with the callback's
RFC 9207 `iss` and with the ID token's — because "close enough" is what a mix-up
attack is made of. An audience other than this client's own refuses a token
unless the operator named it as trusted, and then `azp` must name this client
(OIDC Core §3.1.3.7). The signing algorithm is the operator's allowlist AND what
discovery says the provider signs with; "none" and every HS* algorithm are not
in `ALGORITHMS` and cannot be configured — HS256 would make the client secret a
signing key, which anything holding the secret (this instance's database) could
mint sign-ins with.

THE NETWORK IS FENCED. Every call goes to the operator's issuer or a URL its
discovery names, never to a URL a token's header carries (jku, x5u, jwk and x5c
are ignored): a key a token names for itself proves nothing. Each call has a
total deadline, follows no redirect (a redirect is an error — a 3xx from a token
endpoint is somewhere the client secret should not follow), and reads at most
MAX_BODY_BYTES. https only, except a loopback issuer under the development
override (`development_http_allowed`).

POST-QUANTUM TLS IS KEPT BY NOT TOUCHING IT. The context for calls to the
provider is httpx.create_ssl_context() — the platform's trust, OpenSSL's own
default key-exchange groups — plus, where the operator gives one, a CA of their
own. MEASURED in the image's python:3.12-slim (Debian 13, OpenSSL 3.5.9): that
context negotiates the hybrid X25519MLKEM768 with no configuration. Setting
curves or ciphers here would take that away, so nothing here does
(tests/auth/test_oidc.py holds it).

LOGS NAME STAGES, NEVER VALUES. A code, a state, a token, the secret, a claim, a
group's name and the provider's error_description never reach a log line or a
page: `OIDCError.reason` is one of this module's own fixed sentences, and an
OAuth error code is logged only when it is one of the standard ones.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

import httpx
import jwt

from . import handshakes

logger = logging.getLogger(__name__)

PROVIDER = "oidc"
CALLBACK_PATH = "/auth/oidc/callback"
SIGNED_OUT_PATH = "/auth/oidc/signed-out"
BACKCHANNEL_PATH = "/auth/oidc/backchannel-logout"
# OpenID Connect Core §11: the scope that asks for a refresh token.
OFFLINE_ACCESS = "offline_access"

# Each call to the provider, connect to last byte. Discovery, keys, PAR, the
# exchange and userinfo all sit on a person's sign-in, which should fail in
# seconds rather than hang.
TIMEOUT_SECONDS = 10.0
# The most of any answer read. A discovery document is a few KB and a JWKS a
# few keys; an answer past this is not one, and reading it whole would let the
# provider (or whatever answers in its place) fill memory.
MAX_BODY_BYTES = 512 * 1024
# How long discovery and the keys are trusted before they are read again. An
# hour: a provider rotating its key publishes the new one ahead of signing with
# it, and an unknown kid refetches sooner anyway (JWKS_REFETCH_SECONDS).
CACHE_SECONDS = 3600
# An ID token naming a key the cached set lacks asks for the set again — at most
# once in this many seconds, so a stream of tokens naming made-up kids cannot
# turn this instance into a client hammering the provider's JWKS.
JWKS_REFETCH_SECONDS = 60
# Clock skew allowed between this instance and the provider.
LEEWAY_SECONDS = 60
# An ID token issued longer ago than a handshake lives (plus the skew) was not
# issued for this handshake.
MAX_TOKEN_AGE_SECONDS = handshakes.HANDSHAKE_TTL_SECONDS + LEEWAY_SECONDS
# A CA field holding more than this is not a CA certificate or three.
MAX_CA_BYTES = 64 * 1024
MAX_CA_CERTIFICATES = 10
# OIDC Core §2: "It MUST NOT exceed 255 ASCII characters in length."
MAX_SUB_LENGTH = 255

# The development override: environment only, never a setting, so nothing an
# administrator can reach from a browser turns plain http on.
DEVELOPMENT_ENV = "OIDC_DEVELOPMENT_HTTP_ISSUER"
_LOOPBACK_NAMES = frozenset({"localhost"})

# The OAuth error codes (RFC 6749 §4.1.2.1 and §5.2, OIDC Core §3.1.2.6, RFC 9126)
# a log line may repeat. Anything else a provider sends is its own text, and is
# never repeated.
OAUTH_ERRORS = frozenset({
    "invalid_request", "unauthorized_client", "access_denied",
    "unsupported_response_type", "invalid_scope", "server_error",
    "temporarily_unavailable", "invalid_client", "invalid_grant",
    "unsupported_grant_type", "interaction_required", "login_required",
    "account_selection_required", "consent_required", "invalid_request_uri",
    "invalid_request_object", "request_not_supported",
    "request_uri_not_supported", "registration_not_supported",
})


def known_error(value) -> str:
    """An OAuth error code fit for a log line: the code itself when it is a
    standard one, else "other" — never the provider's own text."""
    return value if isinstance(value, str) and value in OAUTH_ERRORS else "other"


# ── algorithms ───────────────────────────────────────────────────────────────


def _left_half(digest: bytes) -> str:
    return base64.urlsafe_b64encode(digest[: len(digest) // 2]).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class KeyShape:
    """The key one JWS algorithm verifies with: its JWK `kty`, the curves it may
    be on (empty where a key type has none), and the hash its `at_hash` is the
    left half of (OIDC Core §3.1.3.6), by curve where the curve decides it."""
    kty: str
    curves: frozenset[str]
    at_hash: Callable[[bytes, str | None], str]


def _sha(name: str) -> Callable[[bytes, str | None], str]:
    return lambda data, _crv: _left_half(hashlib.new(name, data).digest())


def _eddsa_hash(data: bytes, crv: str | None) -> str:
    # Ed25519 hashes with SHA-512 and Ed448 with SHAKE256 (114 bytes) — the
    # hash each signature scheme itself uses, which is OIDC's rule for at_hash.
    if crv == "Ed448":
        return _left_half(hashlib.shake_256(data).digest(114))
    return _left_half(hashlib.sha512(data).digest())


# THE ONE TABLE OF ALGORITHMS THIS INSTANCE CAN ACCEPT. What a token may use is
# the operator's allowlist (a subset of these, `oidc_algorithms`) intersected with
# the provider's discovery. "none" and HS* are absent on purpose (this module's
# docstring). ML-DSA (RFC 9964: "ML-DSA-44"/"-65"/"-87", kty "AKP") is one entry
# here — and a checkbox the settings draw from this table — the day PyJWT verifies
# it; the key selection below already keys on the table's kty.
ALGORITHMS: dict[str, KeyShape] = {
    "ES256": KeyShape("EC", frozenset({"P-256"}), _sha("sha256")),
    "ES384": KeyShape("EC", frozenset({"P-384"}), _sha("sha384")),
    "ES512": KeyShape("EC", frozenset({"P-521"}), _sha("sha512")),
    "EdDSA": KeyShape("OKP", frozenset({"Ed25519", "Ed448"}), _eddsa_hash),
    "RS256": KeyShape("RSA", frozenset(), _sha("sha256")),
    "RS384": KeyShape("RSA", frozenset(), _sha("sha384")),
    "RS512": KeyShape("RSA", frozenset(), _sha("sha512")),
    "PS256": KeyShape("RSA", frozenset(), _sha("sha256")),
    "PS384": KeyShape("RSA", frozenset(), _sha("sha384")),
    "PS512": KeyShape("RSA", frozenset(), _sha("sha512")),
}
DEFAULT_ALGORITHMS = ("ES256", "RS256")
# An RSA key shorter than this is refused whatever the provider publishes (NIST
# SP 800-131A's floor).
MIN_RSA_BITS = 2048


def parse_algorithms(text: str) -> tuple[str, ...]:
    """The allowlist as stored (space-separated), in ALGORITHMS' order, with
    anything ALGORITHMS does not hold dropped — so a stored "HS256" or "none"
    can never come back as accepted."""
    named = set((text or "").split())
    return tuple(alg for alg in ALGORITHMS if alg in named)


# ── configuration ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Config:
    """What this module needs from Settings, read once per use."""
    issuer: str
    client_id: str
    client_secret: str
    scopes: str = "openid profile"
    algorithms: tuple[str, ...] = DEFAULT_ALGORITHMS
    extra_audiences: frozenset[str] = frozenset()
    require_par: bool = False
    ca_pem: str = ""
    provider_logout: bool = False
    backchannel_logout: bool = False
    session_recheck: bool = False

    @classmethod
    def from_settings(cls, settings) -> "Config":
        return cls(
            issuer=(settings.oidc_issuer or "").strip(),
            client_id=(settings.oidc_client_id or "").strip(),
            client_secret=settings.oidc_client_secret or "",
            scopes=settings.oidc_scopes or "openid",
            algorithms=parse_algorithms(settings.oidc_algorithms),
            extra_audiences=frozenset((settings.oidc_extra_audiences or "").split()),
            require_par=bool(settings.oidc_require_par),
            ca_pem=settings.oidc_ca_pem or "",
            provider_logout=bool(settings.oidc_provider_logout),
            backchannel_logout=bool(settings.oidc_backchannel_logout),
            session_recheck=bool(settings.oidc_session_recheck),
        )

    @property
    def scope(self) -> str:
        """The scope sent: what the operator set, "openid" always first and once
        — without it the provider is doing OAuth, not OpenID Connect, and issues
        no ID token."""
        named = [s for s in self.scopes.split() if s != "openid"]
        return " ".join(["openid", *dict.fromkeys(named)])

    @property
    def sign_in_scope(self) -> str:
        """`scope`, and the one that asks for a refresh token where sessions are
        checked with the provider (app/auth/oidc_recheck.py). ASKED FOR ONLY
        THEN: a provider that has not allowed the scope may refuse the whole
        sign-in over it. A link asks for `scope` alone — it makes no session."""
        if not self.session_recheck or OFFLINE_ACCESS in self.scope.split():
            return self.scope
        return f"{self.scope} {OFFLINE_ACCESS}"

    @property
    def ca_digest(self) -> str:
        return hashlib.sha256(self.ca_pem.strip().encode("utf-8")).hexdigest()


def redirect_uri(public_base_url: str) -> str:
    """Where the provider sends the browser back to — from the configured public
    base URL alone, never a request header, so it is exactly what the operator
    registered at the provider."""
    return f"{(public_base_url or '').strip().rstrip('/')}{CALLBACK_PATH}"


def post_logout_redirect_uri(public_base_url: str) -> str:
    """Where the provider sends the browser after signing it out. A constant of
    this instance's, registered at the provider exactly: nothing a request
    carries shapes it, so it cannot be turned into an open redirect."""
    return f"{(public_base_url or '').strip().rstrip('/')}{SIGNED_OUT_PATH}"


def backchannel_logout_uri(public_base_url: str) -> str:
    """Where the provider POSTs a logout token (OpenID Connect Back-Channel
    Logout 1.0 §2.2), registered at the provider exactly like the redirect URI."""
    return f"{(public_base_url or '').strip().rstrip('/')}{BACKCHANNEL_PATH}"


def provider_user_id(issuer: str, sub: str) -> str:
    """The identity's key: (iss, sub), the pair OIDC Core §2 says is unique and
    never reassigned. An issuer may not contain "#" (`issuer_error`), so the
    first "#" splits it. Never an email address: who holds an address can
    change, and a provider need not verify it."""
    return f"{issuer}#{sub}"


def provider_session_id(issuer: str, sid: str) -> str:
    """A provider SESSION's key, `sessions.provider_sid`: (iss, sid), spelled
    like `provider_user_id`. A sid is the provider's own name for one of its
    sessions and is unique only within its issuer (Front-Channel Logout 1.0 §3),
    so the issuer travels with it — a second provider configured later can never
    name this one's sessions."""
    return f"{issuer}#{sid}"


def session_of(claims: dict, issuer: str) -> str | None:
    """The provider session a VALIDATED ID token says it was issued in, as
    `provider_session_id` spells it — or None where it names none, or names one
    no back-channel logout could match (not a short string: the logout token's
    own `sid` is refused past MAX_SUB_LENGTH). None is a session a logout
    naming a sid ends only as the account-wide fallback
    (`sessions.revoke_provider_session`), never one with another sid."""
    sid = claims.get("sid")
    if not isinstance(sid, str) or not 0 < len(sid) <= MAX_SUB_LENGTH:
        return None
    return provider_session_id(issuer, sid)


def development_http_allowed() -> bool:
    return os.environ.get(DEVELOPMENT_ENV, "").strip() == "1"


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _url_allowed(url, *, dev: bool) -> bool:
    """https with a host; or, under the development override, http to loopback."""
    if not isinstance(url, str) or not url:
        return False
    parts = urlsplit(url)
    if not parts.hostname or parts.username or parts.password:
        return False
    if parts.scheme == "https":
        return True
    return dev and parts.scheme == "http" and _is_loopback(parts.hostname)


def issuer_error(issuer: str, *, dev: bool | None = None) -> str | None:
    """A sentence saying what is wrong with an issuer URL, or None.

    https (OIDC Discovery §3), a host, and no query or fragment; no "#" anywhere,
    because the identity key splits on the first one (`provider_user_id`)."""
    dev = development_http_allowed() if dev is None else dev
    value = (issuer or "").strip()
    if not value:
        return None
    if "#" in value or "?" in value:
        return "The issuer URL can't contain a query or a fragment."
    if not _url_allowed(value, dev=dev):
        return "The issuer URL must start with https:// and name a host."
    return None


def account_url_error(url: str, *, dev: bool | None = None) -> str | None:
    """A sentence saying what is wrong with the provider's account page address,
    or None — blank is allowed, and means no link.

    The issuer's own rule for the scheme, host and user name (`_url_allowed`),
    since this ends up as a link people press. Unlike an issuer it may carry a
    query or a fragment: some providers keep the page behind one. Whitespace and
    control characters are refused BEFORE it is parsed, because urlsplit drops
    tabs and newlines and would judge a different address from the one drawn;
    so is a backslash, which a browser reads as a slash and urlsplit does not."""
    dev = development_http_allowed() if dev is None else dev
    value = (url or "").strip()
    if not value:
        return None
    if any(ch.isspace() or not ch.isprintable() or ch == "\\" for ch in value):
        return "The account page URL can't contain spaces, backslashes or control characters."
    try:
        allowed = _url_allowed(value, dev=dev)
        urlsplit(value).port  # noqa: B018 — raises for a port that is no port
    except ValueError:
        allowed = False
    if not allowed:
        return ("The account page URL must start with https:// and name a host, "
                "with no user name or password in it.")
    return None


def account_page(settings, linked_as: str | None) -> str:
    """Where somebody linked as `linked_as` (a row's provider_user_id) manages
    their sign-in at the provider, or "" when there is nowhere to send them:
    single sign-on is off, no page is set, or the link is to a provider this
    instance no longer uses, whose account that page does not hold.

    JUDGED AGAIN HERE and not only on save, so a stored value that rule would
    refuse — written by hand, or allowed only under the development override —
    is never drawn as a link."""
    url = (settings.oidc_account_url or "").strip()
    if not (url and linked_as and settings.oidc_login_configured):
        return ""
    if not linked_as.startswith(provider_user_id(settings.oidc_issuer.strip(), "")):
        return ""
    return "" if account_url_error(url) else url


def ca_pem_error(pem: str) -> str | None:
    """A sentence saying what is wrong with a CA field, or None. Empty is fine.

    Every PEM block must be an X.509 certificate — a private key pasted here by
    mistake is refused rather than stored — at most MAX_CA_CERTIFICATES of them
    and MAX_CA_BYTES in all."""
    text = (pem or "").strip()
    if not text:
        return None
    if len(text.encode("utf-8")) > MAX_CA_BYTES:
        return "The provider CA certificate is too long."
    from cryptography import x509
    try:
        certificates = x509.load_pem_x509_certificates(text.encode("utf-8"))
    except ValueError:
        return "The provider CA certificate isn't a PEM certificate."
    if text.count("-----BEGIN ") != len(certificates):
        return "The provider CA field may hold certificates only."
    if len(certificates) > MAX_CA_CERTIFICATES:
        return "The provider CA field holds too many certificates."
    return None


# ── the network ──────────────────────────────────────────────────────────────

# One context, for the one CA field there is at a time: (digest, context).
_ssl_cache: tuple[str, object] | None = None


def ssl_context(ca_pem: str):
    """The TLS context for calls to the provider: httpx's own default (the
    platform trust, OpenSSL's default groups — so the hybrid post-quantum key
    exchange stays) plus the operator's CA where one is set. Cached by the CA's
    digest, one entry: a context parses the whole trust store."""
    global _ssl_cache
    digest = hashlib.sha256((ca_pem or "").strip().encode("utf-8")).hexdigest()
    if _ssl_cache is not None and _ssl_cache[0] == digest:
        return _ssl_cache[1]
    context = httpx.create_ssl_context()
    if (ca_pem or "").strip():
        context.load_verify_locations(cadata=ca_pem.strip())
    _ssl_cache = (digest, context)
    return context


def http_client(ca_pem: str) -> httpx.AsyncClient:
    """A client for one call to the provider. Never follows a redirect. Its own
    rather than a shared pool's because the CA is the operator's and applies to
    this provider alone. A sign-in makes a handful of calls; the context, which
    is the costly part, is cached."""
    return httpx.AsyncClient(verify=ssl_context(ca_pem), timeout=TIMEOUT_SECONDS,
                             follow_redirects=False)


class OIDCError(Exception):
    """A step that could not be completed. `reason` is one of this module's own
    fixed sentences — fit for a log line, never carrying a provider's text or a
    value — and `stage` names the step."""

    def __init__(self, stage: str, reason: str):
        super().__init__(f"{stage}: {reason}")
        self.stage = stage
        self.reason = reason


class ConfigurationError(OIDCError):
    """The provider, or the configuration, cannot be used as set. `reason` is a
    sentence an administrator reads."""

    def __init__(self, reason: str):
        super().__init__("configuration", reason)


@dataclass(frozen=True)
class Answer:
    status: int
    content_type: str
    body: bytes

    def json_object(self, stage: str) -> dict:
        try:
            value = json.loads(self.body)
        except ValueError:
            raise OIDCError(stage, "the answer is not JSON") from None
        if not isinstance(value, dict):
            raise OIDCError(stage, "the answer is not a JSON object")
        return value

    @property
    def media_type(self) -> str:
        return self.content_type.split(";", 1)[0].strip().lower()


async def _call(cfg: Config, stage: str, method: str, url: str, *,
                headers: dict | None = None, data: dict | None = None) -> Answer:
    """One request to the provider, under the deadline and the size cap."""
    async def _go() -> Answer:
        async with http_client(cfg.ca_pem) as client:
            async with client.stream(method, url, headers=headers, data=data) as resp:
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BODY_BYTES:
                        raise OIDCError(stage, "the answer is too large")
                return Answer(resp.status_code, resp.headers.get("content-type", ""), bytes(body))
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            return await _go()
    except TimeoutError:
        raise OIDCError(stage, "the provider did not answer in time") from None
    except httpx.HTTPError as exc:
        # The exception's text can carry the URL; only its type is kept.
        raise OIDCError(stage, f"the provider could not be reached ({type(exc).__name__})") from None


# ── discovery ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Discovery:
    """What this instance uses from the provider's discovery document, checked."""
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    userinfo_endpoint: str | None
    end_session_endpoint: str | None
    par_endpoint: str | None
    iss_parameter_supported: bool
    signing_algorithms: tuple[str, ...]
    auth_methods: tuple[str, ...]
    code_challenge_methods: tuple[str, ...] | None = None
    # Back-Channel Logout 1.0 §2.1: whether the provider says it sends logout
    # tokens at all, and whether they carry `sid`. Read for the Settings panel's
    # connection test only; a token that arrives is judged on what it holds.
    backchannel_logout_supported: bool = False
    backchannel_logout_session_supported: bool = False
    # What the provider says it offers, or None where it does not say. For the
    # connection test only, like the two above: a provider may leave either out.
    scopes: tuple[str, ...] | None = None
    grant_types: tuple[str, ...] | None = None


def _strings(value) -> tuple[str, ...] | None:
    if not isinstance(value, list):
        return None
    return tuple(v for v in value if isinstance(v, str))


def parse_discovery(doc: dict, issuer: str, *, dev: bool | None = None) -> Discovery:
    """Discovery's answer, held to what this instance will use, or
    ConfigurationError with a sentence for the administrator."""
    dev = development_http_allowed() if dev is None else dev
    if doc.get("issuer") != issuer:
        raise ConfigurationError(
            "The provider's discovery names a different issuer than the one set here. "
            "Copy the issuer exactly as the provider states it, trailing slash included.")

    def endpoint(name: str, *, required: bool) -> str | None:
        value = doc.get(name)
        if value is None and not required:
            return None
        if not _url_allowed(value, dev=dev):
            raise ConfigurationError(
                f"The provider's discovery is missing {name}, or it isn't an https address.")
        return value

    response_types = _strings(doc.get("response_types_supported")) or ()
    if "code" not in response_types:
        raise ConfigurationError("The provider doesn't offer the authorization code flow.")
    challenge_methods = _strings(doc.get("code_challenge_methods_supported"))
    if challenge_methods is not None and "S256" not in challenge_methods:
        raise ConfigurationError("The provider doesn't offer PKCE with S256.")
    signing = _strings(doc.get("id_token_signing_alg_values_supported"))
    if not signing:
        raise ConfigurationError("The provider's discovery names no ID-token signing algorithm.")
    # Absent means client_secret_basic (OIDC Discovery §3).
    methods = _strings(doc.get("token_endpoint_auth_methods_supported")) or ("client_secret_basic",)
    return Discovery(
        issuer=issuer,
        authorization_endpoint=endpoint("authorization_endpoint", required=True),
        token_endpoint=endpoint("token_endpoint", required=True),
        jwks_uri=endpoint("jwks_uri", required=True),
        userinfo_endpoint=endpoint("userinfo_endpoint", required=False),
        end_session_endpoint=endpoint("end_session_endpoint", required=False),
        par_endpoint=endpoint("pushed_authorization_request_endpoint", required=False),
        iss_parameter_supported=doc.get("authorization_response_iss_parameter_supported") is True,
        signing_algorithms=signing,
        auth_methods=methods,
        code_challenge_methods=challenge_methods,
        backchannel_logout_supported=doc.get("backchannel_logout_supported") is True,
        backchannel_logout_session_supported=doc.get("backchannel_logout_session_supported") is True,
        scopes=_strings(doc.get("scopes_supported")),
        grant_types=_strings(doc.get("grant_types_supported")),
    )


def effective_algorithms(cfg: Config, disco: Discovery) -> tuple[str, ...]:
    """What an ID token may be signed with: the allowlist AND discovery."""
    return tuple(alg for alg in cfg.algorithms if alg in disco.signing_algorithms)


def client_auth_method(disco: Discovery) -> str | None:
    """client_secret_basic where offered (RFC 6749 §2.3.1 says a server MUST
    support it), client_secret_post only where that is all there is."""
    for method in ("client_secret_basic", "client_secret_post"):
        if method in disco.auth_methods:
            return method
    return None


def uses_par(cfg: Config, disco: Discovery) -> bool:
    return bool(disco.par_endpoint) or cfg.require_par


def configuration_error(cfg: Config, disco: Discovery) -> str | None:
    """What makes this provider unusable with this configuration, or None."""
    if not effective_algorithms(cfg, disco):
        return ("None of the signing algorithms allowed here is one the provider signs with. "
                "Allow one it offers, or give the provider an ES256 or RS256 key.")
    if client_auth_method(disco) is None:
        return "The provider offers neither client_secret_basic nor client_secret_post."
    if cfg.require_par and not disco.par_endpoint:
        return "Require PAR is on, but the provider doesn't offer pushed authorization requests."
    if cfg.provider_logout and not disco.end_session_endpoint:
        return "Signing out at the provider is on, but the provider offers no end-session endpoint."
    return None


# (issuer, CA digest) -> (Discovery, fetched at). One entry: one issuer.
_discovery_cache: tuple[tuple[str, str], Discovery, float] | None = None


def discovery_url(issuer: str) -> str:
    # OIDC Discovery §4: a trailing slash is removed before the path is added.
    return issuer.rstrip("/") + "/.well-known/openid-configuration"


async def discover(cfg: Config, *, fresh: bool = False) -> Discovery:
    """The provider's discovery, checked, from the cache unless `fresh`."""
    global _discovery_cache
    key = (cfg.issuer, cfg.ca_digest)
    now = time.monotonic()
    if (not fresh and _discovery_cache is not None and _discovery_cache[0] == key
            and now - _discovery_cache[2] < CACHE_SECONDS):
        return _discovery_cache[1]
    problem = issuer_error(cfg.issuer)
    if problem or not cfg.issuer:
        raise ConfigurationError(problem or "No issuer is set.")
    answer = await _call(cfg, "discovery", "GET", discovery_url(cfg.issuer),
                         headers={"Accept": "application/json"})
    if answer.status != 200:
        raise OIDCError("discovery", f"the provider answered HTTP {answer.status}")
    disco = parse_discovery(answer.json_object("discovery"), cfg.issuer)
    _discovery_cache = (key, disco, now)
    return disco


# ── signing keys ─────────────────────────────────────────────────────────────


@dataclass
class _KeySet:
    source: tuple[str, str]
    keys: list[dict]
    fetched_at: float


_key_cache: _KeySet | None = None


async def _fetch_keys(cfg: Config, disco: Discovery) -> list[dict]:
    answer = await _call(cfg, "jwks", "GET", disco.jwks_uri,
                         headers={"Accept": "application/json, application/jwk-set+json"})
    if answer.status != 200:
        raise OIDCError("jwks", f"the provider answered HTTP {answer.status}")
    keys = answer.json_object("jwks").get("keys")
    if not isinstance(keys, list):
        raise OIDCError("jwks", "the key set holds no keys")
    return [k for k in keys if isinstance(k, dict)]


async def signing_keys(cfg: Config, disco: Discovery, *, refetch: bool = False) -> list[dict]:
    """The provider's published keys. `refetch` asks again — only when the set
    was last read JWKS_REFETCH_SECONDS ago or more; sooner, the cached set is
    the answer."""
    global _key_cache
    source = (disco.jwks_uri, cfg.ca_digest)
    now = time.monotonic()
    cached = _key_cache if _key_cache is not None and _key_cache.source == source else None
    if cached is not None:
        age = now - cached.fetched_at
        if age < CACHE_SECONDS and not (refetch and age >= JWKS_REFETCH_SECONDS):
            return cached.keys
    keys = await _fetch_keys(cfg, disco)
    _key_cache = _KeySet(source, keys, now)
    return keys


def _fitting(keys: list[dict], alg: str, kid: str | None) -> list[dict]:
    """The published keys that may verify `alg`: the table's kty and curve, a
    `use` of sig or none, an `alg` of this one or none, and the header's kid."""
    shape = ALGORITHMS[alg]
    fit = []
    for jwk_data in keys:
        if jwk_data.get("kty") != shape.kty:
            continue
        if shape.curves and jwk_data.get("crv") not in shape.curves:
            continue
        if jwk_data.get("use") not in (None, "sig"):
            continue
        if jwk_data.get("alg") not in (None, alg):
            continue
        if kid is not None and jwk_data.get("kid") != kid:
            continue
        fit.append(jwk_data)
    return fit


def _key_object(jwk_data: dict, alg: str, stage: str):
    try:
        key = jwt.PyJWK(jwk_data, algorithm=alg).key
    except (jwt.PyJWKError, jwt.InvalidKeyError, ValueError, TypeError):
        raise OIDCError(stage, "the provider's key could not be read") from None
    if ALGORITHMS[alg].kty == "RSA" and getattr(key, "key_size", 0) < MIN_RSA_BITS:
        raise OIDCError(stage, "the provider's RSA key is too short")
    return key


async def _verification_key(cfg: Config, disco: Discovery, alg: str, kid: str | None,
                            stage: str) -> tuple[object, dict]:
    keys = await signing_keys(cfg, disco)
    fit = _fitting(keys, alg, kid)
    if not fit:
        # A key the cached set does not hold: the provider may have rotated.
        # Asked again at most once a minute (signing_keys).
        fit = _fitting(await signing_keys(cfg, disco, refetch=True), alg, kid)
    if kid is None and len(fit) != 1:
        raise OIDCError(stage, "the token names no key, and the provider has more than one that fits")
    if not fit:
        raise OIDCError(stage, "no key the provider publishes verifies this token")
    return _key_object(fit[0], alg, stage), fit[0]


# ── tokens ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Verified:
    claims: dict
    alg: str
    crv: str | None


async def verified_jwt(cfg: Config, disco: Discovery, token: str, *, stage: str,
                       require: tuple[str, ...]) -> Verified:
    """A JWT the provider signed, its signature checked and its iss, aud and azp
    held to this client (OIDC Core §3.1.3.7 steps 2–5 and 6–7). What else a
    claim set must hold is the caller's: an ID token's times and nonce, a signed
    userinfo answer's sub."""
    if not isinstance(token, str) or not token:
        raise OIDCError(stage, "no token")
    parts = token.split(".")
    if len(parts) == 5:
        raise OIDCError(stage, "encrypted tokens are not supported")
    if len(parts) != 3:
        raise OIDCError(stage, "the token is not a signed JWT")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise OIDCError(stage, "the token's header could not be read") from None
    alg = header.get("alg")
    if alg not in effective_algorithms(cfg, disco):
        raise OIDCError(stage, "the token is signed with an algorithm not allowed here")
    if header.get("crit"):
        raise OIDCError(stage, "the token names critical extensions")
    # jku, x5u, jwk and x5c are never read: the key comes from the issuer's
    # own JWKS and nowhere a token can point.
    kid = header.get("kid")
    if kid is not None and not isinstance(kid, str):
        raise OIDCError(stage, "the token's key id is not a string")
    key, jwk_data = await _verification_key(cfg, disco, alg, kid, stage)
    try:
        claims = jwt.decode(
            token, key=key, algorithms=[alg], leeway=LEEWAY_SECONDS,
            options={"verify_aud": False, "verify_iss": False, "require": list(require)},
        )
    except jwt.ExpiredSignatureError:
        raise OIDCError(stage, "the token has expired") from None
    except jwt.ImmatureSignatureError:
        raise OIDCError(stage, "the token is not valid yet") from None
    except jwt.InvalidSignatureError:
        raise OIDCError(stage, "the token's signature does not verify") from None
    except jwt.MissingRequiredClaimError:
        raise OIDCError(stage, "the token is missing a required claim") from None
    except jwt.PyJWTError:
        raise OIDCError(stage, "the token could not be verified") from None
    if claims.get("iss") != disco.issuer:
        raise OIDCError(stage, "the token was issued by a different issuer")
    _check_audience(cfg, claims, stage)
    return Verified(claims, alg, jwk_data.get("crv"))


def _check_audience(cfg: Config, claims: dict, stage: str) -> None:
    aud = claims.get("aud")
    audiences = [aud] if isinstance(aud, str) else aud
    if not isinstance(audiences, list) or not all(isinstance(a, str) for a in audiences):
        raise OIDCError(stage, "the token's audience is not readable")
    if cfg.client_id not in audiences:
        raise OIDCError(stage, "the token was not issued to this client")
    # Core: reject a token whose audience holds one this client does not trust.
    if any(a != cfg.client_id and a not in cfg.extra_audiences for a in audiences):
        raise OIDCError(stage, "the token names an audience not trusted here")
    azp = claims.get("azp")
    if len(set(audiences)) > 1 and azp is None:
        raise OIDCError(stage, "the token has several audiences and no authorized party")
    if azp is not None and azp != cfg.client_id:
        raise OIDCError(stage, "the token's authorized party is another client")


def nonce_for(verifier: str) -> str:
    """The nonce sent with the authorization request, DERIVED from the PKCE
    verifier rather than stored beside it.

    OIDC Core §15.5.2 lets a client keep the nonce's source server-side, bound
    to the browser's session, and send a value computed from it — which is
    exactly the verifier: sealed on the handshake row, which its cookie pins to
    this browser. The "oidc nonce:" prefix separates it from the S256 challenge
    (a bare SHA-256 of the same verifier), so neither value says anything about
    the other."""
    digest = hashlib.sha256(b"oidc nonce:" + verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def pkce_pair() -> tuple[str, str]:
    """(verifier, S256 challenge). 32 random bytes, base64url: 43 characters
    (RFC 7636 §4.1). "plain" is never sent."""
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


async def validate_id_token(cfg: Config, disco: Discovery, id_token: str, *, nonce: str,
                            access_token: str | None, now: float | None = None) -> dict:
    """The ID token's claims, every check of OIDC Core §3.1.3.7 made, or
    OIDCError. See verified_jwt for the signature, issuer and audience."""
    stage = "id_token"
    verified = await verified_jwt(cfg, disco, id_token, stage=stage,
                                  require=("iss", "sub", "aud", "exp", "iat"))
    claims = verified.claims
    ts = time.time() if now is None else now
    iat = claims.get("iat")
    # PyJWT refuses a future iat too (its own leeway is the same); said here as
    # well so the rule does not rest on a library default.
    if not isinstance(iat, (int, float)) or iat > ts + LEEWAY_SECONDS:
        raise OIDCError(stage, "the token was issued in the future")
    if iat < ts - MAX_TOKEN_AGE_SECONDS:
        raise OIDCError(stage, "the token was issued too long ago")
    sent = claims.get("nonce")
    if not isinstance(sent, str) or not hmac.compare_digest(sent.encode(), nonce.encode()):
        raise OIDCError(stage, "the token's nonce is not this sign-in's")
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub or len(sub) > MAX_SUB_LENGTH:
        raise OIDCError(stage, "the token names nobody")
    at_hash = claims.get("at_hash")
    if at_hash is not None:
        expected = ALGORITHMS[verified.alg].at_hash((access_token or "").encode("ascii"), verified.crv)
        if not isinstance(at_hash, str) or not hmac.compare_digest(at_hash, expected):
            raise OIDCError(stage, "the token's at_hash does not match the access token")
    return claims


# ── the flow ─────────────────────────────────────────────────────────────────


def _with_query(url: str, params: dict) -> str:
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True) + list(params.items())
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def _client_auth(cfg: Config, disco: Discovery, data: dict) -> tuple[dict, dict]:
    """Headers and body carrying the client's credentials, by the method chosen.
    client_secret_basic form-urlencodes the id and secret before joining them
    (RFC 6749 §2.3.1), which a secret with a ":" or a "%" needs."""
    method = client_auth_method(disco)
    headers = {"Accept": "application/json"}
    if method == "client_secret_basic":
        pair = f"{quote_plus(cfg.client_id)}:{quote_plus(cfg.client_secret)}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode("utf-8")).decode("ascii")
        return headers, data
    if method == "client_secret_post":
        return headers, {**data, "client_id": cfg.client_id, "client_secret": cfg.client_secret}
    raise ConfigurationError("The provider offers neither client_secret_basic nor client_secret_post.")


async def authorization_url(cfg: Config, disco: Discovery, *, redirect_to: str, state: str,
                            verifier: str, prompt_login: bool) -> str:
    """Where to send the browser. Under PAR (RFC 9126) — used whenever discovery
    offers it, and required when the operator says so — the parameters go to
    the provider server-to-server, authenticated, and the browser carries only
    client_id and the request_uri the provider answered with."""
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    params = {
        "response_type": "code",
        "client_id": cfg.client_id,
        "redirect_uri": redirect_to,
        "scope": cfg.scope if prompt_login else cfg.sign_in_scope,
        "state": state,
        "nonce": nonce_for(verifier),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if prompt_login:
        # Ask who is there rather than silently using whichever account the
        # browser is signed in to at the provider: a link must attach the
        # account its owner chose.
        params["prompt"] = "login"
    if not uses_par(cfg, disco):
        return _with_query(disco.authorization_endpoint, params)
    if not disco.par_endpoint:
        raise ConfigurationError(
            "Require PAR is on, but the provider doesn't offer pushed authorization requests.")
    headers, body = _client_auth(cfg, disco, params)
    answer = await _call(cfg, "par", "POST", disco.par_endpoint, headers=headers, data=body)
    if answer.status != 201:
        error = None
        if answer.media_type == "application/json":
            try:
                error = answer.json_object("par").get("error")
            except OIDCError:
                pass
        raise OIDCError("par", f"the provider refused the request ({known_error(error)}, "
                               f"HTTP {answer.status})")
    pushed = answer.json_object("par")
    request_uri = pushed.get("request_uri")
    if not isinstance(request_uri, str) or not request_uri:
        raise OIDCError("par", "the provider's answer has no request_uri")
    if not isinstance(pushed.get("expires_in"), (int, float)):
        raise OIDCError("par", "the provider's answer has no expires_in")
    return _with_query(disco.authorization_endpoint,
                       {"client_id": cfg.client_id, "request_uri": request_uri})


@dataclass(frozen=True)
class Tokens:
    id_token: str
    access_token: str | None
    # Only where one was asked for and granted — see `_granted_offline`.
    refresh_token: str | None = None


async def exchange_code(cfg: Config, disco: Discovery, *, code: str, redirect_to: str,
                        verifier: str) -> Tokens:
    """Trade the authorization code for the provider's tokens. Only the tokens,
    and the scope a refresh token was granted under, are read from the answer —
    nothing else in it (a `groups` field included) is believed."""
    headers, body = _client_auth(cfg, disco, {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_to,
        "code_verifier": verifier,
    })
    answer = await _call(cfg, "token", "POST", disco.token_endpoint, headers=headers, data=body)
    if answer.status != 200:
        error = None
        try:
            error = answer.json_object("token").get("error")
        except OIDCError:
            pass
        raise OIDCError("token", f"the provider refused the exchange ({known_error(error)}, "
                                 f"HTTP {answer.status})")
    tokens = answer.json_object("token")
    if str(tokens.get("token_type") or "").lower() != "bearer":
        raise OIDCError("token", "the provider's answer is not a bearer token")
    id_token = tokens.get("id_token")
    if not isinstance(id_token, str) or not id_token:
        raise OIDCError("token", "the provider's answer carries no ID token")
    return Tokens(id_token, _text(tokens.get("access_token")),
                  _text(tokens.get("refresh_token")) if _granted_offline(cfg, tokens) else None)


def _text(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _granted_offline(cfg: Config, tokens: dict) -> bool:
    """Whether a refresh token in this answer is one that outlives the browser's
    session at the provider. Some providers hand out a refresh token nobody asked
    for, tied to that session, and such a token is refused as soon as the person
    signs out there — which is no word on whether they are still welcome. So one
    is kept only where `offline_access` was asked for and, where the answer says
    what was granted (RFC 6749 §5.1), granted."""
    granted = tokens.get("scope")
    return cfg.session_recheck and (
        not isinstance(granted, str) or OFFLINE_ACCESS in granted.split())


class GrantRefused(OIDCError):
    """The provider refused a refresh token itself (`invalid_grant`, RFC 6749
    §5.2): expired, revoked, already replaced, or its account gone or disabled.
    The one answer to a refresh that is a decision and not a failure."""


async def refresh(cfg: Config, disco: Discovery, refresh_token: str) -> str | None:
    """Spend a refresh token; the one replacing it, or None where the provider
    keeps the same one in use.

    Raises GrantRefused for `invalid_grant` on a 4xx and OIDCError for EVERYTHING
    else — a timeout, a 5xx whatever its body says, `invalid_client`, an answer
    that is no token — so a caller cannot read trouble at the provider as a word
    about the person. No `scope` is sent: the answer then covers what was granted
    (RFC 6749 §6), and a scope since withdrawn would fail the whole request."""
    headers, body = _client_auth(cfg, disco, {
        "grant_type": "refresh_token", "refresh_token": refresh_token})
    answer = await _call(cfg, "refresh", "POST", disco.token_endpoint, headers=headers, data=body)
    if answer.status != 200:
        error = None
        try:
            error = answer.json_object("refresh").get("error")
        except OIDCError:
            pass
        if error == "invalid_grant" and 400 <= answer.status < 500:
            raise GrantRefused("refresh", "the provider refused the refresh token")
        raise OIDCError("refresh", f"the provider refused the request ({known_error(error)}, "
                                   f"HTTP {answer.status})")
    tokens = answer.json_object("refresh")
    if _text(tokens.get("access_token")) is None:
        raise OIDCError("refresh", "the provider's answer carries no access token")
    return _text(tokens.get("refresh_token"))


class UserinfoMismatch(OIDCError):
    """Userinfo answered about somebody other than the ID token's subject."""


async def fetch_userinfo(cfg: Config, disco: Discovery, access_token: str | None, *,
                         sub: str) -> dict | None:
    """The userinfo answer, or None where it could not be had (no endpoint, no
    access token, the provider unreachable or refusing) — a caller deciding by
    it must read None as "not known" (oidc_claims). An answer about another
    subject raises UserinfoMismatch (OIDC Core §5.3.2: the sub MUST be checked,
    or the answer may be substituted). A signed answer is verified like an ID
    token, its iss and aud required."""
    if not disco.userinfo_endpoint or not access_token:
        return None
    try:
        answer = await _call(cfg, "userinfo", "GET", disco.userinfo_endpoint, headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json, application/jwt",
        })
    except OIDCError as exc:
        logger.warning("OIDC userinfo not read: %s", exc.reason)
        return None
    if answer.status != 200:
        logger.warning("OIDC userinfo not read: the provider answered HTTP %s", answer.status)
        return None
    if answer.media_type == "application/jwt":
        claims = (await verified_jwt(cfg, disco, answer.body.decode("ascii", "replace").strip(),
                                     stage="userinfo", require=("iss", "aud", "sub"))).claims
    else:
        try:
            claims = answer.json_object("userinfo")
        except OIDCError as exc:
            logger.warning("OIDC userinfo not read: %s", exc.reason)
            return None
    if claims.get("sub") != sub:
        raise UserinfoMismatch("userinfo", "the answer is about somebody else")
    return claims


def groups_in(claims: dict | None, claim: str) -> tuple[str, ...] | None:
    """The groups `claim` names, or None when the claim is absent (so another
    source may be asked). A list of strings is the groups; one string is one
    group; anything else — a list holding anything but strings, an object, a
    number — is NO groups, never a guess at what was meant."""
    if not claims or not claim or claim not in claims:
        return None
    value = claims[claim]
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return tuple(value)
    return ()


def display_name(*claim_sets: dict | None) -> str | None:
    """What to call the person: preferred_username, else name, else nickname,
    from the first claim set that states one. Display only."""
    for name in ("preferred_username", "name", "nickname"):
        for claims in claim_sets:
            value = (claims or {}).get(name)
            if isinstance(value, str) and value.strip():
                return value.strip()[:200]
    return None


def end_session_url(disco: Discovery, *, id_token: str, client_id: str,
                    public_base_url: str) -> str | None:
    """RP-initiated logout (OpenID Connect RP-Initiated Logout 1.0): the
    provider's end-session endpoint with the ID token as the hint and this
    instance's own registered return address. None where the provider has none."""
    if not disco.end_session_endpoint:
        return None
    return _with_query(disco.end_session_endpoint, {
        "id_token_hint": id_token,
        "client_id": client_id,
        "post_logout_redirect_uri": post_logout_redirect_uri(public_base_url),
    })


async def sign_out_target(cfg: Config, id_token: str, public_base_url: str) -> str | None:
    """Where sign-out sends the browser to end the provider's session too, or
    None when that cannot be worked out now (discovery unreadable, no endpoint)
    — sign-out then ends this instance's session alone, which it has already
    done by the time this is asked."""
    try:
        disco = await discover(cfg)
    except OIDCError as exc:
        logger.warning("OIDC sign-out at the provider skipped: %s", exc.reason)
        return None
    return end_session_url(disco, id_token=id_token, client_id=cfg.client_id,
                           public_base_url=public_base_url)


# ── the connection test ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class Line:
    """One line of the connection test: ok True / False, or None for "couldn't
    tell", and a sentence this module wrote."""
    ok: bool | None
    text: str


@dataclass
class Report:
    lines: list[Line] = field(default_factory=list)

    def add(self, ok: bool | None, text: str) -> None:
        self.lines.append(Line(ok, text))


async def probe_secret(cfg: Config, disco: Discovery, redirect_to: str) -> bool | None:
    """Whether the provider accepts this client's credentials: a token request
    with a made-up code and verifier. Nothing is spent — the code was never
    issued — and the answer is read for one thing: invalid_grant means the
    client authenticated and only the code was wrong (True); invalid_client or
    a 401 means it did not (False); anything else, None."""
    try:
        headers, body = _client_auth(cfg, disco, {
            "grant_type": "authorization_code",
            "code": "connection-test-" + secrets.token_urlsafe(16),
            "redirect_uri": redirect_to,
            "code_verifier": secrets.token_urlsafe(32),
        })
        answer = await _call(cfg, "probe", "POST", disco.token_endpoint, headers=headers, data=body)
    except OIDCError:
        return None
    error = None
    try:
        error = answer.json_object("probe").get("error")
    except OIDCError:
        pass
    if error == "invalid_client" or answer.status == 401:
        return False
    if error == "invalid_grant":
        return True
    return None


async def check_connection(cfg: Config, public_base_url: str) -> Report:
    """Plain lines for the Settings panel: discovery, the algorithms, PAR, and
    whether the client secret is accepted. No provider text."""
    report = Report()
    try:
        disco = await discover(cfg, fresh=True)
    except ConfigurationError as exc:
        report.add(False, exc.reason)
        return report
    except OIDCError:
        report.add(False, "The provider's discovery document couldn't be read from the issuer.")
        return report
    report.add(True, "Discovery found, and its issuer matches.")
    algs = effective_algorithms(cfg, disco)
    if algs:
        report.add(True, "ID tokens can be signed with " + ", ".join(algs) + ".")
    else:
        report.add(False, "The provider signs with none of the algorithms allowed here.")
    if disco.par_endpoint:
        report.add(True, "Pushed authorization requests (PAR) will be used.")
    elif cfg.require_par:
        report.add(False, "PAR is required here, but the provider doesn't offer it.")
    else:
        report.add(None, "The provider doesn't offer PAR; the ordinary redirect will be used.")
    if cfg.provider_logout and not disco.end_session_endpoint:
        report.add(False, "Signing out at the provider is on, but it offers no end-session endpoint.")
    if cfg.backchannel_logout:
        if not disco.backchannel_logout_supported:
            report.add(None, "The provider doesn't say it sends back-channel logouts; "
                             "a session ended there may not end here.")
        elif disco.backchannel_logout_session_supported:
            report.add(True, "Back-channel logout is offered, naming the session it ends.")
        else:
            report.add(True, "Back-channel logout is offered; it names the account, so it "
                             "ends every session the provider started for it.")
    if cfg.session_recheck:
        if disco.scopes is not None and OFFLINE_ACCESS not in disco.scopes:
            report.add(False, "Checking sessions is on, but the provider doesn't list the "
                              "offline_access scope, so sign-ins may fail or go unchecked.")
        elif disco.grant_types is not None and "refresh_token" not in disco.grant_types:
            report.add(False, "Checking sessions is on, but the provider doesn't offer the "
                              "refresh token grant.")
        else:
            report.add(None, "Only a sign-in can show whether sessions can be checked: a minute "
                             "after one, the log warns if the provider refuses.")
    if client_auth_method(disco) is None:
        report.add(False, "The provider offers neither client_secret_basic nor client_secret_post.")
        return report
    verdict = await probe_secret(cfg, disco, redirect_uri(public_base_url))
    report.add(verdict, {
        True: "The client secret is accepted.",
        False: "The client secret is refused (or the client ID is wrong).",
        None: "Couldn't tell whether the client secret is accepted.",
    }[verdict])
    return report


def forget_cached() -> None:
    """Drop discovery and the keys, so the next sign-in reads them again. Called
    when the operator saves the single sign-on settings."""
    global _discovery_cache, _key_cache
    _discovery_cache = None
    _key_cache = None
