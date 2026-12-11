"""What happens after a provider says who somebody is — the part that is the
same whichever provider said it.

Plex answers a polling XHR in JSON and Trakt answers a browser callback in HTML,
so for a long time each carried its own copy of this sequence. The copies were
near-identical and drifted the way copies do; the policy in them is
security-critical, and a rule that has to hold at every completion cannot live in
one completion's function body. So the sequence lives here, once, and each route
module renders the answer in its own medium.

THE SEQUENCE, and why each step is where it is:

    resolve the client IP
    -> throttle, but ONLY if this identity is unknown. An unknown identity means
       a REGISTRATION; a known one is an ordinary sign-in, no more expensive than
       one with a password, and throttling those would lock out a household
       behind a single address.
    -> auth.login_with_provider_identity
    -> the refusals, in this order, with these meanings
    -> record the registration attempt, success or failure, so the throttle above
       counts what actually happened
    -> auth.create_session, which can refuse too (SSO_REQUIRED)
    -> redirect by outcome.calendar_approved

EVERY REFUSAL ENDS THE GRANT IT WAS HANDED (`end_unkept_grant`). The service
minted a token for this completion, and a refused completion stores it nowhere,
so nothing here could revoke it later and it would stand at the service, listed
under the person's connected apps, for as long as the service keeps it. TMDB's
callback used to do this for itself alone; Trakt's and Simkl's refusals left
theirs standing.

THE REFUSALS ARE NOT INTERCHANGEABLE and the order they are caught in is
part of the policy:

    THROTTLED             too many registrations from this address lately. 429.
    REGISTRATION_REFUSED  an unknown provider account with no usable invite. NO
                          account is created. Where an invite WAS presented, every
                          unusable-invite cause renders one message (INVALID_INVITE)
                          — which one it was is not something an anonymous caller
                          gets to learn. Where NONE was, the person never used an
                          invite link and is told what is true instead
                          (`no_account`): this sign-in has no account here yet,
                          how to connect it to one they have, and to enter an
                          invite or ask for one. It tells them nothing about anybody else — only
                          that the provider account they just proved is theirs is
                          linked to nobody, which a link attempt would tell them
                          anyway. 403 either way, and either way the page draws
                          a field for an invite (templates/_invite_entry.html),
                          which starts the sign-in again carrying it.
    IDENTITY_IN_USE       the provider account belongs to somebody else here.
                          Refused, never moved: silently reassigning it would
                          mean whoever authorizes last owns the identity. 409.
    ACCOUNT_UNAVAILABLE   the identity resolved to a DISABLED account, and it is
                          reported EXACTLY as a wrong password is — same message,
                          same status. A provider completion that said "this
                          account exists but is disabled" would be an oracle for
                          account state to anyone who can authorize at that
                          provider, which is anyone. 403.
    SSO_REQUIRED          the identity provider has refused this account, which
                          may sign in only through it until it has
                          (app/auth/sso_lock.py). Said plainly: whoever reads it
                          has just proved the account is theirs. The service's
                          token was stored on the link by then, so there is no
                          unkept grant to end. 403.

WHAT STAYS IN THE ROUTE MODULES, and why it is not a failure to abstract it:

  - The MEDIUM. A JSONResponse and a rendered notice page are not the same thing
    and pretending otherwise would put HTML in here.
  - The two messages that NAME THE PROVIDER ("That Trakt account is already
    linked...") and the wording of the encryption refusal. Those are the honest
    per-provider difference, so they are passed in rather than guessed at from a
    provider string.
  - Trakt's reconnect-notice housekeeping, which is about the app-wide Trakt
    TOKEN and has no analogue anywhere else.

The `*_start` / `*_link` entry points are deliberately NOT here. They are three
lines each around a `_begin` that is wholly provider-specific — Plex mints a PIN
and returns JSON, Trakt builds an authorize URL and 303s — so the resemblance is
in the adapter and not in the substance.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import Response

from .. import auth, chrome, config, db, secrets_box
from ..config import Settings
from ..media import user_images
from . import passkeys, provider_avatars, revocation, sso_lock
from .routes import INVALID_CREDENTIALS, INVALID_INVITE

logger = logging.getLogger(__name__)

# The refusal names a route matches on to choose a title, a back link, or an
# extra JSON field. They are stable strings rather than an enum because that is
# all a caller does with them, and because the message and status that go with
# each already travel on the refusal itself.
THROTTLED = "throttled"
REGISTRATION_REFUSED = "registration_refused"
IDENTITY_IN_USE = "identity_in_use"
ANOTHER_ACCOUNT_HELD = "another_account_held"
ACCOUNT_UNAVAILABLE = "account_unavailable"
SSO_REQUIRED = "sso_required"
NO_SESSION = "no_session"
KEY_UNHEALTHY = "key_unhealthy"

TOO_MANY_REGISTRATIONS = "Too many sign-up attempts from this address. Try again later."


def no_account(service: str) -> str:
    """The refusal for an unknown provider account that came with NO invite
    (the module's REGISTRATION_REFUSED). One sentence for every way in, so it is
    worded once; `service` is the name the sign-in button showed."""
    return (f"There's no {chrome.PRODUCT_NAME} account for this {service} sign-in yet. "
            f"If you already have one, sign in the usual way and connect {service} "
            "from your account page. If you have an invite, enter it below; otherwise, "
            "ask the admin for one.")


# THE STATUS OF A SIGN-IN OR LINK PAGE THAT FAILED ON THE SERVER'S SIDE — the
# service not configured here, or the service not answering the exchange. 500,
# NEVER 502, 503 OR 504, although those name the causes more exactly: a reverse
# proxy in front of the app may replace every 502/503/504 with its own "service
# unavailable" page (Traefik's `errors` middleware does), and the visitor would
# then read "this app is down" in place of the page saying which service failed
# and where to go back to. A 500 reaches them as the app drew it.
SERVER_SIDE_FAILURE = 500


@dataclass(frozen=True)
class Refusal:
    """A completion that may not proceed, and everything both media need to say
    so: which refusal it was, the text to show, and the status to send.

    Returned rather than raised. Each of these is an ordinary, expected answer to
    an ordinary request — an invite that ran out, an account somebody disabled —
    and a route has to render every one of them, so making three of the four
    exceptional would only mean catching them all again at the call site.
    """
    kind: str
    message: str
    status: int


@dataclass(frozen=True)
class LoginResult:
    """A completed sign-in. The route sets the cookies and answers.

    `registered` distinguishes a brand-new account from a returning one. It is
    on here because the caller cannot re-derive it — by the time it holds this,
    the identity exists either way. `leads_with_passkey` is whether the account
    holds a passkey, which the session cookie's sign-in hint is written from.
    """
    user_id: int
    session_id: str
    redirect_target: str
    registered: bool
    leads_with_passkey: bool


@dataclass(frozen=True)
class LinkResult:
    """A provider account successfully attached to the account in session."""
    user_id: int
    redirect_target: str


async def complete_provider_login(
    *,
    identity: auth.ProviderIdentity,
    handshake,
    request: Request,
    settings: Settings,
    already_linked: str,
    service: str,
    vouched: bool = False,
    provider_sid: str | None = None,
    refresh_token: str | None = None,
) -> LoginResult | Refusal:
    """Sign in (or register) with a provider identity a completed handshake
    produced. See this module's docstring for the sequence and the refusals.

    `already_linked` is the message for an identity that belongs to another
    account here; it names the provider, which is the one thing this function
    cannot say for itself; `service` is the provider's name as the sign-in
    button showed it, for the no-invite refusal (`no_account`) — required, so a
    way in cannot be written that forgets it. `vouched` is the operator's own identity provider
    standing in for an invite (identities.login_with_provider_identity says
    when); only the OIDC callback ever passes True. `provider_sid` is the
    provider session the sign-in happened in (`oidc.session_of`), written on
    the session row so a back-channel logout naming it ends this session alone;
    only the OIDC callback passes one. `refresh_token` is the provider's, kept on
    the session row to ask about the person later (oidc_recheck); again the OIDC
    callback's alone — every other service's tokens belong to the identity.
    """
    outcome = await _sign_in(identity=identity, handshake=handshake, request=request,
                             settings=settings, already_linked=already_linked,
                             service=service, vouched=vouched, provider_sid=provider_sid,
                             refresh_token=refresh_token)
    if isinstance(outcome, Refusal):
        await end_unkept_grant(identity)
    return outcome


async def _sign_in(*, identity: auth.ProviderIdentity, handshake, request: Request,
                   settings: Settings, already_linked: str, service: str,
                   vouched: bool, provider_sid: str | None,
                   refresh_token: str | None) -> LoginResult | Refusal:
    ip = auth.client_ip(request, settings)
    token = handshake["invite_token"]
    # Only a REGISTRATION is throttled — see the module docstring. `find_identity`
    # is what tells the two apart, and it runs before the throttle so a returning
    # user never spends any of that budget.
    if await auth.find_identity(identity.provider, identity.provider_user_id) is None:
        if await auth.registration_rate_limited(ip, token):
            return Refusal(THROTTLED, TOO_MANY_REGISTRATIONS, 429)
    try:
        outcome = await auth.login_with_provider_identity(
            identity=identity, invite_token=token, ip_address=ip, settings=settings,
            vouched=vouched,
        )
    except auth.RegistrationRefused:
        # An unknown provider account with no usable invite. The failed attempt
        # is recorded so the throttle above sees it.
        await auth.record_registration_attempt(ip, token, False)
        return Refusal(REGISTRATION_REFUSED, INVALID_INVITE if token else no_account(service), 403)
    except auth.IdentityInUse:  # pragma: no cover — needs a concurrent registration
        return Refusal(IDENTITY_IN_USE, already_linked, 409)
    except auth.AccountUnavailable:
        # A disabled account, reported exactly like a failed password sign-in so
        # that a provider completion is not an oracle for account state.
        return Refusal(ACCOUNT_UNAVAILABLE, INVALID_CREDENTIALS, 403)

    if outcome.kind == "registered":
        await auth.record_registration_attempt(ip, token, True)
        # INSIDE THIS BRANCH, NOT BESIDE IT, AND THE DIFFERENCE IS TWO RULES AT
        # ONCE. A REGISTRATION is a new account with no picture; an ordinary
        # sign-in is the same person arriving again, and seeding there would
        # spend an outbound image fetch on every login forever to replace a
        # picture that almost never changed — and would quietly bring back an
        # avatar its owner had deleted, since deleting it is exactly what makes
        # `only_if_missing` true again. Linking a service seeds too (see
        # complete_provider_link); refreshing on demand is the account page's
        # button. Signing in does neither.
        await seed_provider_avatar(outcome.user_id, identity)

    try:
        session_id = await auth.create_session(
            outcome.user_id, replacing=auth.read_session_cookie(request, settings),
            user_agent=request.headers.get("user-agent"), ip_address=ip,
            signed_in_with=identity.provider, provider_sid=provider_sid,
            refresh_token=refresh_token,
        )
    except sso_lock.Locked:
        return Refusal(SSO_REQUIRED, sso_lock.sentence(settings), 403)
    return LoginResult(
        user_id=outcome.user_id,
        session_id=session_id,
        # An account still waiting on approval has nothing to see on the calendar,
        # so it lands on its own account page instead of on an empty month.
        redirect_target="/" if outcome.calendar_approved else "/me",
        registered=outcome.kind == "registered",
        leads_with_passkey=await passkeys.holds_any(outcome.user_id),
    )


async def complete_provider_link(
    *,
    identity: auth.ProviderIdentity,
    current,
    already_linked: str,
    holds_another: str,
    key_unhealthy: str,
) -> LinkResult | Refusal:
    """Attach a provider identity to the account already in session.

    The same shape one layer smaller: no registration, so no throttle and no
    invite, but the same refusals with the same meanings. There are two extra.
    IdentityWritesBlocked, because linking WRITES a token pair, and a link is
    the only one of the two paths that can be asked to overwrite tokens that are
    already sealed at rest. And ANOTHER_ACCOUNT_HELD: the account in session
    already holds a different account of this service (auth.AnotherAccountHeld
    says why that is refused rather than added), and `holds_another` is the
    service's sentence telling the person to unlink that one first. 409.

    `current` is the signed-in user. None means the handshake was consumed
    without one, which the consumption itself already required, so it is refused
    here rather than trusted.
    """
    outcome = await _link(identity=identity, current=current, already_linked=already_linked,
                          holds_another=holds_another, key_unhealthy=key_unhealthy)
    if isinstance(outcome, Refusal):
        await end_unkept_grant(identity)
    return outcome


async def _link(*, identity: auth.ProviderIdentity, current, already_linked: str,
                holds_another: str, key_unhealthy: str) -> LinkResult | Refusal:
    if current is None:  # pragma: no cover — consume_handshake already required it
        return Refusal(NO_SESSION, auth.HANDSHAKE_REJECTED, 400)
    try:
        await auth.link_provider_identity(identity=identity, user_id=current.user_id)
    except auth.IdentityInUse:
        return Refusal(IDENTITY_IN_USE, already_linked, 409)
    except auth.AnotherAccountHeld:
        return Refusal(ANOTHER_ACCOUNT_HELD, holds_another, 409)
    except auth.AccountUnavailable:
        return Refusal(ACCOUNT_UNAVAILABLE, auth.HANDSHAKE_REJECTED, 403)
    except auth.IdentityWritesBlocked:
        return Refusal(KEY_UNHEALTHY, key_unhealthy, 409)
    await seed_provider_avatar(current.user_id, identity)
    # The account page's Sign-in tab, where the service just linked is listed.
    return LinkResult(user_id=current.user_id, redirect_target="/me?tab=sign-in")


# The instance's own token for a service, where it has one, by Settings field —
# a token this instance is using that is no refused completion's to revoke.
# Every linkable service has an entry (tests/auth/test_provider_login.py holds
# it), so a service added to revocation's table must say here whether it has
# one. Simkl's operator field is a legacy V1 token the app never loads
# (config.OPERATOR_SECRETS_NOT_LOADED), so it has none.
INSTANCE_TOKEN_FIELDS: dict[str, str | None] = {
    "trakt": "trakt_access_token",
    "simkl": None,
    "plex": None,
    "tmdb": None,
    "oidc": None,
}


async def end_unkept_grant(identity: auth.ProviderIdentity) -> None:
    """Revoke, at the service, the token a refused completion was handed.

    UNLESS SOMETHING HERE STILL HOLDS THAT VERY TOKEN. A service may answer a
    second authorization with the token it already issued — nothing in Trakt's
    or Simkl's documentation promises a fresh one — and revoking it then would
    end the link that already works: the other account's, in IdentityInUse, or
    the instance's own Trakt token. So a token any row of the same service
    account holds, or the instance's own, is left alone; and so is every token
    whenever one of those rows cannot be read (sealed, with the key missing),
    because then nobody can say it is not the same one. Plex publishes no
    revocation (revocation's table), so for it this asks nothing.

    A FAILURE ONLY LOGS: the refusal is the answer either way, and the person
    has nothing to do about a service that could not be reached.
    """
    token = (identity.access_token or "").strip()
    if not token or revocation.revoker(identity.provider) is None:
        return
    if await _still_held(identity, token):
        return
    if await revocation.revoke(identity.provider, token):
        logger.warning("A refused %s completion's token could not be revoked there.",
                       identity.provider)


async def _still_held(identity: auth.ProviderIdentity, token: str) -> bool:
    field = INSTANCE_TOKEN_FIELDS[identity.provider]
    if field and (getattr(await config.load_settings(), field) or "").strip() == token:
        return True
    rows = await db.fetch_all(
        "SELECT access_token FROM linked_identities WHERE provider = ? AND provider_user_id = ?",
        (identity.provider, identity.provider_user_id))
    for row in rows:
        stored = row["access_token"]
        if not stored:
            continue
        try:
            opened = secrets_box.open_(stored)
        except secrets_box.SealedButWrongKey:
            return True
        if opened is None or opened == token:
            return True
    return False


async def seed_provider_avatar(user_id: int, identity: auth.ProviderIdentity) -> None:
    """Fill this provider's picture slot, and the account's avatar if it has none.

    HERE RATHER THAN IN EACH ROUTE, for the reason this whole module exists: one
    sequence, three providers. Written in one place, a rule about when an avatar
    may be overwritten is a rule; written in three, it is three near-copies with
    the drift that follows.

    IT RUNS ON REGISTRATION AND ON LINK, AND ON NOTHING ELSE. An ordinary
    sign-in is deliberately not a refresh: a slot filled at those two moments,
    plus an explicit refresh button on the account page, is the difference
    between paying for one outbound image fetch when a service is connected and
    paying for one on every sign-in forever, to replace a picture that almost
    never changed.

    IT CANNOT FAIL A SIGN-IN. The callback that reaches here has already spent a
    token exchange and an account lookup; a slow or broken image CDN must not be
    what holds that open or turns it into an error page. `provider_avatars.fetch`
    already answers None for every failure it can see, and the belt-and-braces
    catch below covers the rest — including a picture that arrives and turns out
    not to be an image, which is `save_provider_avatar` raising ValidationError.
    A person whose avatar did not seed has no idea anything was attempted, which
    is correct.

    THE ORDER MATTERS. The slot is written first and the avatar is adopted from
    it second, so `avatar.webp` is only ever a copy of bytes that have already
    been through the same validation an upload gets. `only_if_missing=True` is
    what makes this safe to run on every link: it is checked inside the write
    (see user_images.adopt_avatar_source) so two completions racing cannot land
    a provider picture on top of one somebody uploaded.
    """
    raw = await provider_avatars.fetch(identity.provider, identity.avatar_url)
    if raw is None:
        return
    try:
        await user_images.save_provider_avatar(user_id, identity.provider, raw)
        await user_images.adopt_avatar_source(user_id, identity.provider, only_if_missing=True)
    except Exception as exc:  # noqa: BLE001 — see the docstring: never fatal
        logger.debug("Could not store the %s avatar for user %s: %s",
                     identity.provider, user_id, exc)


def attach_session(
    response: Response, result: LoginResult, settings: Settings, request: Request,
) -> None:
    """Put the new session on the response and take the handshake cookie off it.

    ONE function for the pair because they belong together: the handshake has
    done its job the moment a session exists, and a completion that set the
    session and left the handshake cookie behind would pair a spent state value
    with whatever the browser does next. Every refusal path clears it too — the
    route modules do that in their own notice/error helpers, because a refusal
    has no session to set and would otherwise be calling this for half of it.
    """
    auth.set_session_cookie(response, result.session_id, settings, request,
                            leads_with_passkey=result.leads_with_passkey)
    auth.clear_handshake_cookie(response, settings, request)
