"""OpenID Connect Back-Channel Logout 1.0: the provider ends sessions here.

When a session ends at the identity provider — a person signs out there, an
administrator ends their session, the account is disabled — a provider that
supports it POSTs a LOGOUT TOKEN to /auth/oidc/backchannel-logout, server to
server (app/auth/oidc_routes.py's route). Off unless the operator turns it on
(`Settings.oidc_backchannel_logout`); while off every call is refused.

THE TOKEN IS AN ID TOKEN'S SIBLING AND IS CHECKED LIKE ONE (§2.6): the same
allowlist, keys and signature check (`oidc.verified_jwt`, which also holds the
issuer byte for byte and the audience to this client or a trusted extra), then
what makes it a logout and nothing else —

  - `events` an object holding http://schemas.openid.net/event/backchannel-logout,
    so an ID token or any other JWT the provider signed for this client cannot
    stand in for one;
  - NO `nonce`: an ID token carries one and a logout token never does (§2.4);
  - `sub` or `sid` or both, each a short string;
  - `iat` present, not ahead of the clock and at most MAX_AGE_SECONDS old, and
    `exp`, where sent, not passed (PyJWT, with oidc.LEEWAY_SECONDS);
  - a `typ` header, where sent, of logout+jwt (§2.4's explicit typing) or JWT;
  - `jti` present and NOT SEEN BEFORE (`_Seen`): a token is acted on once.

WHAT IT ENDS is `end_sessions`, and only ever sessions the provider's own
sign-in made (`sessions.signed_in_with`) — never one a password, a passkey or
another service made:

  - a token with a `sid` ends the sessions made in THAT provider session, the
    ones whose `sessions.provider_sid` is its (iss, sid)
    (`oidc.provider_session_id`, written at sign-in from the ID token's `sid`) —
    and, where it names a `sub` too, only that account's. The same person signed
    in on another device holds another sid and stays signed in;
  - where no session holds that sid and the token names a `sub`, the account's
    sessions that hold NO sid end instead (made before the column, or from an ID
    token that named none: any of them may be the one meant) — never one holding
    a different sid (`sessions.revoke_provider_session`);
  - a token with a `sub` alone ends every session the provider made for the
    account (iss, sub) is linked to (`sessions.revoke_sessions_made_by`).

A `sub` is read only through the identity it is linked to: a `sub` linked to no
account here ends nothing, whatever `sid` it carries. Ending nothing is still a
success (§2.8): the provider is told the logout was received, and a person with
no session here is a normal case.

THE REPLAY CACHE IS IN PROCESS AND BOUNDED. A `jti` is remembered until no
token carrying it could pass the age check again (its `iat` plus MAX_AGE_SECONDS
plus twice the leeway), and at most REPLAY_ENTRIES at once; full of live entries,
a NEW token is refused rather than one remembered entry dropped — dropping one
would let that token be played again. Only a token whose signature verified is
remembered, so only the provider can fill it, and the address budget
(`BUDGET`) bounds how fast. A restart forgets it: a token
replayed after one can end only sessions its own (iss, sub) started, within
MAX_AGE_SECONDS of its issue — what the provider had asked for anyway.

EVERY ADDRESS HAS A BUDGET (`BUDGET`), counting every request: the endpoint is
public and checks a signature on each, which costs a key lookup and may cost a
fetch of the provider's keys. IN PROCESS, not in login_attempts like the sign-in
limiters: a row per unauthenticated POST would make the endpoint a way to queue
writes behind everybody else's, and that table's key types are fixed by its
schema. Generous, because a provider ending many sessions at once (a person
disabled with several devices signed in) sends one call per session and a
logout refused here is a session left open — BUDGET_REQUESTS a minute is far
more than that and far less than a script wants. At most BUDGET_ADDRESSES
addresses are tracked; a new one past that takes the place of the one seen
longest ago, since prod runs for weeks.

NOTHING THE PROVIDER SENT IS LOGGED OR ANSWERED: a refusal logs this module's
own sentence (`oidc.OIDCError.reason`) and answers a bare 400; a success logs
how many sessions ended and the account's id.
"""
from __future__ import annotations

import logging
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

import jwt

from . import identities, oidc, sessions

logger = logging.getLogger(__name__)

STAGE = "logout_token"
EVENT = "http://schemas.openid.net/event/backchannel-logout"
# How old a logout token's `iat` may be. A provider sends it as the session ends,
# but from a task queue that may run a little behind; ten minutes covers that and
# keeps the window a replay could use short.
MAX_AGE_SECONDS = 10 * 60
# The most `jti`s remembered at once (the module says why a full cache refuses).
REPLAY_ENTRIES = 10_000
MAX_CLAIM_LENGTH = oidc.MAX_SUB_LENGTH
# The request's body: a logout token is a few hundred bytes to a few kilobytes.
MAX_BODY_BYTES = 16 * 1024
_TYPES = frozenset({"logout+jwt", "jwt"})
BUDGET_REQUESTS = 120
BUDGET_WINDOW_SECONDS = 60
BUDGET_ADDRESSES = 1024


class _Budget:
    """Requests per address in a trailing window, in process and bounded."""

    def __init__(self, requests: int, window: float, addresses: int) -> None:
        self.requests = requests
        self.window = window
        self.addresses = addresses
        self._times: OrderedDict[str, deque[float]] = OrderedDict()

    def spend(self, address: str, now: float | None = None) -> bool:
        """Count this request; False when the address had already spent its
        budget in the window (the refused request is counted too, so a loop
        that keeps asking stays refused)."""
        ts = time.monotonic() if now is None else now
        times = self._times.pop(address, None)
        if times is None:
            times = deque()
            while len(self._times) >= self.addresses:
                self._times.popitem(last=False)
        while times and times[0] <= ts - self.window:
            times.popleft()
        allowed = len(times) < self.requests
        if len(times) < self.requests * 2:
            times.append(ts)
        self._times[address] = times
        return allowed

    def clear(self) -> None:
        self._times.clear()


BUDGET = _Budget(BUDGET_REQUESTS, BUDGET_WINDOW_SECONDS, BUDGET_ADDRESSES)


@dataclass(frozen=True)
class Logout:
    """What a verified logout token asks for."""
    issuer: str
    sub: str | None
    sid: str | None


class _Seen:
    """The `jti`s acted on, each until it could no longer pass the age check."""

    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self._until: dict[tuple[str, str], float] = {}

    def _prune(self, now: float) -> None:
        for key in [k for k, until in self._until.items() if until <= now]:
            del self._until[key]

    def admit(self, issuer: str, jti: str, until: float, now: float) -> bool:
        """True and remembered when this jti is new; False when seen, or when
        the cache is full of entries still live."""
        self._prune(now)
        key = (issuer, jti)
        if key in self._until:
            return False
        if len(self._until) >= self.capacity:
            logger.warning("Back-channel logout refused: the replay cache is full")
            return False
        self._until[key] = until
        return True

    def clear(self) -> None:
        self._until.clear()


SEEN = _Seen(REPLAY_ENTRIES)


def _short_string(value) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_CLAIM_LENGTH


async def validate_logout_token(cfg: oidc.Config, disco: oidc.Discovery, token: str, *,
                                now: float | None = None) -> Logout:
    """The logout a token asks for, every check of §2.6 made, or OIDCError.
    Records its `jti` as seen only once every other check has passed, so a
    refused token spends nothing of the replay cache."""
    # iat, jti and events are required by the checks below, each of which says
    # so in its own sentence, rather than by PyJWT's list as well: one owner
    # per rule.
    verified = await oidc.verified_jwt(cfg, disco, token, stage=STAGE, require=("iss", "aud"))
    claims = verified.claims
    ts = time.time() if now is None else now
    try:
        typ = jwt.get_unverified_header(token).get("typ")
    except jwt.PyJWTError:  # pragma: no cover — verified_jwt read it already
        raise oidc.OIDCError(STAGE, "the token's header could not be read") from None
    if typ is not None and (not isinstance(typ, str) or typ.lower() not in _TYPES):
        raise oidc.OIDCError(STAGE, "the token is typed as something other than a logout token")
    iat = claims.get("iat")
    if not isinstance(iat, (int, float)) or iat > ts + oidc.LEEWAY_SECONDS:
        raise oidc.OIDCError(STAGE, "the token was issued in the future")
    if iat < ts - MAX_AGE_SECONDS - oidc.LEEWAY_SECONDS:
        raise oidc.OIDCError(STAGE, "the token was issued too long ago")
    events = claims.get("events")
    if not isinstance(events, dict) or EVENT not in events:
        raise oidc.OIDCError(STAGE, "the token carries no back-channel logout event")
    if "nonce" in claims:
        raise oidc.OIDCError(STAGE, "the token carries a nonce, which a logout token never does")
    sub = claims.get("sub")
    sid = claims.get("sid")
    if sub is not None and not _short_string(sub):
        raise oidc.OIDCError(STAGE, "the token's sub is not readable")
    if sid is not None and not _short_string(sid):
        raise oidc.OIDCError(STAGE, "the token's sid is not readable")
    if sub is None and sid is None:
        raise oidc.OIDCError(STAGE, "the token names neither an account nor a session")
    jti = claims.get("jti")
    if not _short_string(jti):
        raise oidc.OIDCError(STAGE, "the token's jti is not readable")
    until = iat + MAX_AGE_SECONDS + 2 * oidc.LEEWAY_SECONDS
    if not SEEN.admit(disco.issuer, jti, until, ts):
        raise oidc.OIDCError(STAGE, "the token has been used already")
    return Logout(disco.issuer, sub, sid)


async def end_sessions(logout: Logout) -> int:
    """End the sessions this logout speaks for (the module says which); how
    many ended."""
    user_id = None
    if logout.sub is not None:
        row = await identities.find_identity(
            oidc.PROVIDER, oidc.provider_user_id(logout.issuer, logout.sub))
        if row is None:
            return 0
        user_id = int(row["user_id"])
    if logout.sid is not None:
        ended = await sessions.revoke_provider_session(
            oidc.PROVIDER, oidc.provider_session_id(logout.issuer, logout.sid),
            user_id=user_id)
    else:
        ended = await sessions.revoke_sessions_made_by(user_id, oidc.PROVIDER)
    logger.info("Back-channel logout ended %d session(s)%s", ended,
                "" if user_id is None else f" for account {user_id}")
    return ended
