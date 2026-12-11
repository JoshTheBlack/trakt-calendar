"""Log in with Trakt — the redirect authorization flow.

Three entry points and one exit:

  GET /auth/trakt/start     public. Begins a SIGN-IN (or, with an invite, a
                            registration) and sends the browser to Trakt.
  POST /auth/trakt/link     signed in, json-enc. Begins a LINK of a Trakt account
                            onto the account already in session.
  GET /auth/trakt/callback  public. Where Trakt sends the browser back.

The callback is the sensitive one, and everything it does before touching Trakt
is about proving the request belongs to the visitor who started the flow. It is
a top-level GET navigation, which SameSite=Lax deliberately sends cookies on, so
without that proof an attacker could hand a signed-in victim a callback URL
carrying the ATTACKER's authorization code — and the victim's account would end
up permanently linked to the attacker's Trakt identity. The handshake row and
its cookie, both handled in app.auth, are what make that impossible; this module
refuses with one generic message the moment either fails, and never falls back
to treating an unrecognized callback as an ordinary sign-in.

The administrator's device-code flow in Settings is unaffected and stays as the
break-glass path for the app-wide connection: it needs no redirect URI, so it
still works when the registered one is wrong or the public base URL is unset.
"""
from __future__ import annotations

import logging
import time

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import auth, authz, db, secrets_box
from ..config import Settings, load_settings, save_settings
from ..templating import templates
# Bound as `trakt_auth` because inside app/auth/ a bare `trakt` would read as the
# Trakt SOURCE (app/providers/trakt/); this is the login flow.
from . import provider_login
from . import routes as auth_routes
from . import trakt as trakt_auth
from .levels import AuthLevel
from .routes import TRAKT_RECONNECT_NOTICE

logger = logging.getLogger(__name__)

router = APIRouter()
guard = authz.Guard(router)

PROVIDER = "trakt"

# Shown when the operator hasn't finished setting the integration up. Distinct
# from every refusal below because it is addressed to the operator, describes a
# state they can fix, and reveals nothing about any account.
NOT_CONFIGURED = (
    "Signing in with Trakt isn't set up on this instance. An administrator needs "
    "to add the Trakt client ID, client secret, and public base URL in Settings."
)

# One message for a Trakt account that belongs to somebody else here. The link
# is refused rather than moved: whoever authorized last must not be able to take
# an identity away from the account holding it.
ALREADY_LINKED = (
    "That Trakt account is already linked to another user on this instance."
)
HOLDS_ANOTHER = (
    "A different Trakt account is already linked to yours. Unlink it on your "
    "account page first, then connect this one."
)

UPSTREAM_FAILED = (
    "Trakt could not complete the sign-in. Please try again in a moment."
)

TOO_MANY_STARTS = (
    "Too many sign-in attempts from this address. Try again in a few minutes."
)

# Refusing a LINK rather than a sign-in: the visitor already has an account and
# came from its page, so that is where "back" belongs.
KEY_UNHEALTHY = (
    "This instance's stored secrets are encrypted, but the key is currently "
    "missing or wrong, so linking is refused rather than writing a fresh token "
    "in the clear. An administrator needs to restore ENCRYPTION_KEY (see "
    "Settings) before linking can continue."
)

_BACK_TO_ACCOUNT = {"back": "/me?tab=sign-in", "back_label": "Back to your account"}

# What each shared refusal looks like as a PAGE. The message and the status ride
# on the refusal itself — this is only the chrome around them. Two tables rather
# than one because "back" genuinely differs: a refused link returns the visitor
# to the account page they started from, while a refused sign-in has no account
# page to return them to.
_LOGIN_NOTICES = {
    provider_login.THROTTLED: ("Too many attempts", {}),
    provider_login.REGISTRATION_REFUSED: ("Invite required", {"invite_via": PROVIDER}),
    provider_login.IDENTITY_IN_USE: ("Already linked", {}),
    provider_login.ACCOUNT_UNAVAILABLE: ("Sign-in failed", {}),
    provider_login.SSO_REQUIRED: ("Single sign-on needed", {}),
}

_LINK_NOTICES = {
    provider_login.NO_SESSION: ("Sign-in link not valid", {}),
    provider_login.IDENTITY_IN_USE: ("Already linked", _BACK_TO_ACCOUNT),
    provider_login.ANOTHER_ACCOUNT_HELD: ("Already connected", _BACK_TO_ACCOUNT),
    provider_login.ACCOUNT_UNAVAILABLE: ("Sign-in failed", {}),
    provider_login.KEY_UNHEALTHY: ("Encryption needs attention", _BACK_TO_ACCOUNT),
}


async def _notice(request: Request, title: str, message: str, *, status: int = 400,
            back: str = "/login", back_label: str = "Back to sign in",
            invite_via: str = ""):
    """A dead-end page for a navigation that cannot continue.

    A navigation gets a page rather than a JSON body — the visitor is a person
    looking at a browser, and an unstyled status code tells them nothing about
    what to do next.

    Every one of these ends the flow, so the handshake cookie goes with it —
    leaving it behind would pair a dead state value with whatever comes next.
    """
    response = templates.TemplateResponse(request, "auth_notice.html", {
        "request": request,
        "title": title,
        "message": message,
        "back": back,
        "back_label": back_label,
        # A refusal an invite would answer draws the field for one.
        "invite_via": invite_via,
    }, status_code=status)
    auth.clear_handshake_cookie(response, await load_settings(), request)
    return response


async def _handshake_refused(request: Request):
    return await _notice(request, "Sign-in link not valid", auth.HANDSHAKE_REJECTED, status=400)


async def _refusal_notice(request: Request, refusal: provider_login.Refusal, pages: dict):
    """Render a shared refusal as this medium's dead-end page."""
    title, back = pages[refusal.kind]
    return await _notice(request, title, refusal.message, status=refusal.status, **back)


async def _begin(
    request: Request,
    *,
    purpose: str,
    session_id: str | None = None,
    invite_token: str | None = None,
):
    """Create a handshake and send the browser to Trakt's approval screen.

    Throttled per address on the same counter Plex's start route uses, so an
    unauthenticated caller cannot mint handshake rows in a loop — or get a second
    budget by alternating between the two providers.

    A SIGN-IN is a navigation, answered with a 303 (or a notice page); a LINK is
    a json-enc POST from the account page, answered with 204 + HX-Redirect (or a
    sentence) — templates/_link_start.html says why. Either way the browser
    reaches Trakt as a top-level navigation.
    """
    by_post = purpose == "link"
    settings = await load_settings()
    if await auth.handshake_start_limited(request, settings):
        if by_post:
            return auth_routes.refused(request, TOO_MANY_STARTS)
        return await _notice(request, "Too many attempts", TOO_MANY_STARTS, status=429)
    if not settings.trakt_login_configured:
        if by_post:
            return auth_routes.refused(request, NOT_CONFIGURED)
        return await _notice(request, "Not available", NOT_CONFIGURED, status=provider_login.SERVER_SIDE_FAILURE)
    state = await auth.create_handshake(
        provider=PROVIDER, purpose=purpose, session_id=session_id,
        invite_token=invite_token or None,
    )
    target = trakt_auth.authorize_url(settings.trakt_client_id, settings.public_base_url, state)
    response = auth_routes.go_to(target) if by_post else RedirectResponse(target, status_code=303)
    # Pins the handshake to this browser as well as to this row, so a callback
    # completed in a different browser than the one that left is refused.
    auth.set_handshake_cookie(response, state, settings, request)
    return response


@guard.get("/auth/trakt/start", AuthLevel.PUBLIC)
async def trakt_start(request: Request):
    """Begin a sign-in. An `invite` query parameter is carried in the handshake
    row so that a first-time Trakt user can register — it travels server-side
    precisely so that nothing in the browser can substitute a different one
    part-way through."""
    return await _begin(
        request, purpose="login",
        invite_token=(request.query_params.get("invite") or "").strip(),
    )


@guard.post("/auth/trakt/link", AuthLevel.SESSION)
async def trakt_link(request: Request):
    """Begin linking a Trakt account to the account already signed in.

    Signed-in only, and bound to this exact session: linking from a logged-out
    page is what would let a callback attach an identity to whoever happened to
    be signed in when it arrived.

    A POST, and the shape guard's json-only rule is what makes it one no other
    site can start: templates/_link_start.html says what a GET let through.
    It was a GET only because a link was the first shape a start took
    (/auth/trakt/start beside it); nothing about Trakt asked for one — its
    authorize URL just has to be reached by a top-level navigation, which the
    HX-Redirect answer is.
    """
    user = await auth.require_session(request)
    await authz.json_body(request)
    return await _begin(request, purpose="link", session_id=user.session_id)


@guard.get("/auth/trakt/callback", AuthLevel.PUBLIC)
async def trakt_callback(request: Request):
    """Where Trakt returns the browser after the user approves or declines.

    Order matters here. The handshake is validated and consumed BEFORE the
    authorization code is exchanged, so a replayed or forged callback costs one
    database lookup and never reaches Trakt at all.
    """
    settings = await load_settings()
    state = request.query_params.get("state")

    if request.query_params.get("error"):
        # The user pressed "deny" on Trakt's screen, or Trakt refused. Nothing
        # was authorized, so there is nothing to undo.
        return await _notice(request, "Sign-in cancelled",
                       "You didn't authorize this app on Trakt. Nothing has changed.",
                       status=400)

    if not auth.handshake_cookie_matches(request, settings, state):
        return await _handshake_refused(request)

    current = await auth.current_user(request)
    try:
        handshake = await auth.consume_handshake(
            state, provider=PROVIDER,
            session_id=current.session_id if current else None,
        )
    except auth.HandshakeError:
        return await _handshake_refused(request)

    code = (request.query_params.get("code") or "").strip()
    if not code:
        return await _handshake_refused(request)
    if not settings.trakt_login_configured:  # pragma: no cover — cleared mid-flow
        return await _notice(request, "Not available", NOT_CONFIGURED, status=provider_login.SERVER_SIDE_FAILURE)

    try:
        token = await trakt_auth.exchange_code(
            settings.trakt_client_id, settings.trakt_client_secret, code,
            settings.public_base_url,
        )
        account = await trakt_auth.fetch_account(
            settings.trakt_client_id, token.get("access_token") or "",
        )
    except (httpx.HTTPError, trakt_auth.TraktRateLimitError, trakt_auth.AccountLookupError) as exc:
        # Deliberately vague to the visitor and specific in the log: the
        # exception text can carry the request URL, and that carries the code.
        logger.warning("Trakt authorization exchange failed: %s", type(exc).__name__)
        return await _notice(request, "Sign-in failed", UPSTREAM_FAILED, status=provider_login.SERVER_SIDE_FAILURE)

    identity = auth.ProviderIdentity(
        provider=PROVIDER,
        # The account UUID — Trakt exposes no numeric user id at all. A username
        # or slug can be released by its owner and re-registered by somebody
        # else, who would inherit this link along with it.
        provider_user_id=str(account["id"]),
        display_name=account.get("name"),
        avatar_url=account.get("avatar"),
        access_token=token.get("access_token"),
        refresh_token=token.get("refresh_token") or None,
        token_expires_at=_expires_at(token),
    )

    if handshake["purpose"] == "link":
        return await _finish_link(request, settings, identity, current)
    return await _finish_login(request, settings, identity, handshake)


def _expires_at(token: dict) -> int | None:
    """When the access token stops working, as a unix timestamp."""
    expires_in = token.get("expires_in")
    if not expires_in:
        return None
    return int(token.get("created_at") or time.time()) + int(expires_in)


async def _finish_link(request: Request, settings: Settings,
                       identity: auth.ProviderIdentity, current):
    """Render provider_login's link completion as a browser redirect.

    The policy — who may link what, and the refusals — is in
    app/auth/provider_login.py, shared with Plex. What is left here is this
    medium's rendering plus the reconnect notice, which is about the app-wide
    Trakt token and has no counterpart at any other provider.
    """
    outcome = await provider_login.complete_provider_link(
        identity=identity, current=current,
        already_linked=ALREADY_LINKED, holds_another=HOLDS_ANOTHER,
        key_unhealthy=KEY_UNHEALTHY,
    )
    if isinstance(outcome, provider_login.Refusal):
        return await _refusal_notice(request, outcome, _LINK_NOTICES)
    await _clear_reconnect_notice(current.is_admin)
    response = RedirectResponse(outcome.redirect_target, status_code=303)
    auth.clear_handshake_cookie(response, settings, request)
    return response


async def _finish_login(request: Request, settings: Settings,
                        identity: auth.ProviderIdentity, handshake):
    """Render provider_login's sign-in completion as a browser redirect."""
    outcome = await provider_login.complete_provider_login(
        identity=identity, handshake=handshake, request=request, settings=settings,
        already_linked=ALREADY_LINKED, service="Trakt",
    )
    if isinstance(outcome, provider_login.Refusal):
        return await _refusal_notice(request, outcome, _LOGIN_NOTICES)
    if not outcome.registered:
        # A returning user, which is what the reconnect notice was asking for
        # when an admin is the one returning. A registration cannot be: the
        # account is seconds old and never held the app-wide token.
        await _clear_reconnect_notice(await _is_admin(outcome.user_id))
    response = RedirectResponse(outcome.redirect_target, status_code=303)
    provider_login.attach_session(response, outcome, settings, request)
    return response


async def _is_admin(user_id: int) -> bool:
    user = await auth.get_user(user_id)
    return bool(user and user["is_admin"])


async def _clear_reconnect_notice(is_admin: bool) -> None:
    """Take down the "reconnect your Trakt account" prompt in Settings.

    That notice is raised at first-run setup when the Trakt token already in
    settings.json could not be resolved to an account id, and an administrator
    completing this flow is exactly the reconnection it was asking for. A
    non-admin linking their own account is not, so it stays up for them.
    """
    if is_admin:
        await db.set_meta(TRAKT_RECONNECT_NOTICE, "")


async def adopt_app_token(user_id: int, settings: Settings) -> tuple[bool, str | None]:
    """Link settings.json's app-wide Trakt token to `user_id` as a personal
    identity. Returns (linked, why_it_did_not).

    First-run setup does this too, but it can only try once, and it fails
    whenever Trakt is unreachable or the stored token has already expired —
    leaving the operator with the reconnect notice up and no way to clear it,
    because the device-code flow in Settings renews the app-wide token without
    ever touching `linked_identities`. Running the same adoption after a
    successful device authorization is what closes that loop: the token is
    known-good at that exact moment, so the account lookup behind it is as
    likely to succeed as it will ever be.

    The reason is RETURNED, not only logged. Every failure here leaves the same
    unexplained notice on the Settings screen, and its causes want different
    actions — authorize again, or free the Trakt account from the other login on
    this instance. Sending the operator to a log file to find out which is what
    made a clearable notice look permanent.

    Best effort by design — the caller has already saved a working token and must
    not fail on this.
    """
    token = (settings.trakt_access_token or "").strip()
    client_id = (settings.trakt_client_id or "").strip()
    if not (token and client_id):
        return False, "No Trakt Client ID and access token are saved yet."
    try:
        account = await trakt_auth.fetch_account(client_id, token)
    except trakt_auth.AccountLookupError as exc:
        logger.warning("Could not adopt the app-wide Trakt token: %s", exc)
        return False, (
            f"Trakt would not say which account this token belongs to ({exc}) — "
            "authorize again to get a fresh one."
        )
    try:
        await auth.link_provider_identity(
            identity=auth.ProviderIdentity(
                provider=PROVIDER,
                provider_user_id=str(account["id"]),
                display_name=account.get("name"),
                access_token=token,
                refresh_token=settings.trakt_refresh_token or None,
                token_expires_at=settings.trakt_token_expires_at or None,
            ),
            user_id=user_id,
        )
    except auth.IdentityInUse:
        # Somebody else already holds this Trakt account here. Never moved —
        # and the notice stays up, because this login is still unlinked.
        logger.warning("The app-wide Trakt account is already linked to another user.")
        return False, (
            "The Trakt account this token belongs to is already linked to "
            f"{await _identity_owner_label(str(account['id']))} on this instance. "
            "Unlink it there first, then try again."
        )
    except auth.AnotherAccountHeld:
        # This login already holds a DIFFERENT Trakt account: one account of a
        # service per login, so the app-wide one is not added beside it.
        logger.warning("This login already holds a different Trakt account than the "
                       "app-wide token's.")
        return False, (
            "This login already has a different Trakt account linked than the one "
            "this token belongs to. Unlink that one on your account page first, then "
            "try again."
        )
    except auth.AccountUnavailable:
        return False, "This login can't be linked to right now."
    except auth.IdentityWritesBlocked:
        return False, (
            "Stored secrets are encrypted, but the key is currently missing or wrong, "
            "so this login was not linked to the app-wide token — that would have "
            "written a fresh, unsealed one over it. Restore ENCRYPTION_KEY, then "
            "authorize again."
        )
    await db.set_meta(TRAKT_RECONNECT_NOTICE, "")
    return True, None


async def _identity_owner_label(provider_user_id: str) -> str:
    """Which local login already holds this Trakt account, named well enough to
    act on. Falls back to a bare description when the row has no username, which
    an account created through Plex or Trakt legitimately may not."""
    row = await db.fetch_one(
        "SELECT u.username AS username FROM linked_identities li "
        "JOIN users u ON u.id = li.user_id "
        "WHERE li.provider = ? AND li.provider_user_id = ?",
        (PROVIDER, provider_user_id),
    )
    username = (row["username"] if row else None) or ""
    return f'the "{username}" account' if username else "another account here"


REVOKE_FAILED_NOTICE = (
    "Unlinked here, but this instance could not tell Trakt to forget the "
    "authorization. Remove it yourself under Settings > Connected apps on trakt.tv."
)


async def stored_access_token(user_id: int) -> str | None:
    """`user_id`'s Trakt token exactly as stored, with no refresh attempted.

    Read this BEFORE unlinking — the token lives on the row an unlink deletes,
    so afterwards there is nothing left to revoke.
    """
    row = await db.fetch_one(
        "SELECT access_token FROM linked_identities WHERE user_id = ? AND provider = ?",
        (user_id, PROVIDER),
    )
    # Opened at this point of use — the row stores it sealed — so the revoke call
    # posts the real token to Trakt rather than `enc:v1:...`.
    token = secrets_box.readable(row["access_token"]) if row else None
    return token or None


async def revoke_token_value(token: str | None, settings: Settings | None = None) -> str | None:
    """Invalidate a Trakt token at Trakt's end. Returns None on success (or when
    there was nothing to revoke), else a notice to show the user.

    Call this only once the unlink has actually gone through. A failure here is
    never allowed to undo it: the local row going away is what stops this
    instance using the token, and rolling an unlink back because a third party
    was unreachable would leave the user stuck with a link they asked to remove.
    """
    cfg = settings or await load_settings()
    if not token:
        return None
    if not (cfg.trakt_client_id and cfg.trakt_client_secret):
        # Revocation is authenticated with the app's own credentials. Without
        # them there is no call to make, and saying so is more useful than
        # silently doing nothing.
        return REVOKE_FAILED_NOTICE
    try:
        await trakt_auth.revoke_token(cfg.trakt_client_id, cfg.trakt_client_secret, token)
    except (httpx.HTTPError, trakt_auth.TraktRateLimitError) as exc:
        logger.warning("Trakt token revocation failed for a linked account: %s", exc)
        return REVOKE_FAILED_NOTICE
    return None


# ---------------------------------------------------------------------------
# one Trakt grant, possibly held in two places
# ---------------------------------------------------------------------------
#
# THE APP-WIDE TOKEN AND AN ADMINISTRATOR'S LINKED IDENTITY CAN BE ONE GRANT.
# `adopt_app_token` links the token pair Settings holds to the administrator who
# authorized it, so the same refresh token is stored twice — and Trakt issues a
# NEW refresh token on every refresh and retires the old one at once. Two
# refreshers each storing the new pair only where they found the old one meant
# whichever refreshed first left the other holding a dead refresh token: the
# app-wide copy then failed every heartbeat with Trakt's 400 until somebody ran
# "Authorize with Trakt" again (measured on a dev instance: the identity and
# Settings held identical tokens, and the heartbeat logged a 400 a minute until
# a re-authorization). So a rotation is stored wherever the old token was held.


async def _identities_holding(refresh_token: str, *, besides: int | None = None) -> list:
    """The Trakt identity rows whose stored refresh token is `refresh_token`,
    other than row `besides`. Few rows — one per linked Trakt account — so each
    is opened and compared.

    TOLERANT OF A ROW THAT CANNOT BE OPENED. A row sealed under a key this
    instance no longer has raises SealedButWrongKey; it is skipped and logged by
    its id and user, never its contents, because one unreadable row must not
    stop a renewal being stored for the rows that can be read.
    """
    if not refresh_token:
        return []
    rows = await db.fetch_all(
        "SELECT id, user_id, refresh_token FROM linked_identities WHERE provider = ?",
        (PROVIDER,))
    holding = []
    for row in rows:
        if besides is not None and int(row["id"]) == besides:
            continue
        try:
            stored = secrets_box.open_(row["refresh_token"])
        except secrets_box.SealedButWrongKey:
            logger.warning("Trakt identity %s (user %s) could not be opened with the "
                           "configured key; it is left as it is", row["id"], row["user_id"])
            continue
        if stored == refresh_token:
            holding.append(row)
    return holding


async def store_rotated_tokens(old_refresh_token: str, token: dict, *,
                               identity_id: int | None) -> None:
    """Store a refreshed Trakt pair EVERYWHERE the refresh token it replaced was
    held — the app-wide Settings copy and every linked identity — because Trakt
    has just retired that refresh token for all of them. THE ONE PLACE a Trakt
    rotation is written; both the heartbeat's app-wide refresh and a user's own
    refresh call it.

    THE COPY THAT WAS RENEWED IS WRITTEN FIRST AND UNCONDITIONALLY: the identity
    row `identity_id` names, by its id, or — with None — the app-wide copy in
    Settings. Nothing about matching may stand between Trakt retiring the old
    token and the new pair being kept by the holder that asked; a renewal lost
    there is an account that has to be linked again. Only then are the OTHER
    holders found, by matching the old refresh token, tolerantly.
    """
    if identity_id is not None:
        await _store_on_identity(identity_id, token)
        settings = await load_settings()
        if old_refresh_token and settings.trakt_refresh_token == old_refresh_token:
            await _store_in_settings(settings, token)
    else:
        await _store_in_settings(await load_settings(), token)
    for row in await _identities_holding(old_refresh_token, besides=identity_id):
        await _store_on_identity(int(row["id"]), token)


async def _store_on_identity(identity_id: int, token: dict) -> None:
    await auth.store_identity_tokens(
        identity_id, access_token=token.get("access_token"),
        refresh_token=token.get("refresh_token") or None,
        token_expires_at=_expires_at(token))


async def _store_in_settings(settings: Settings, token: dict) -> None:
    settings.trakt_access_token = token["access_token"]
    settings.trakt_refresh_token = token.get("refresh_token") or ""
    settings.trakt_token_expires_at = _expires_at(token) or 0
    await save_settings(settings)


async def holders_note(refresh_token: str, *, app_wide: bool) -> str:
    """Who a failing Trakt token belongs to, in words for a log line: the
    app-wide token in Settings, a user's linked account, or both at once."""
    users = [int(row["user_id"]) for row in await _identities_holding(refresh_token)]
    who = []
    if app_wide:
        who.append("the app-wide token in Settings > Trakt")
    who += [f"user {user}'s linked Trakt account" for user in users]
    return " and ".join(who) if who else "a Trakt token no longer stored anywhere"


def refusal_reason(exc: Exception) -> str:
    """Trakt's own reason for refusing a refresh — its `error` field, such as
    `invalid_grant` for a refresh token it has already retired — or the bare
    failure. Never the request, which carries the credentials."""
    response = getattr(exc, "response", None)
    try:
        error = (response.json() or {}).get("error") if response is not None else None
    except ValueError:
        error = None
    status = getattr(response, "status_code", None)
    return f"HTTP {status} {error}" if status and error else type(exc).__name__


async def access_token_for_user(user_id: int, settings: Settings | None = None) -> str | None:
    """A currently-valid Trakt access token for `user_id`, or None.

    This is what reads a user's own Trakt data on their behalf, rather than the
    app-wide token in settings.json — that one belongs to the operator and says
    nothing about anybody else's watch history.

    Renewal is serialized through the identity row's refresh lease, so two
    concurrent requests can't both spend the same single-use refresh token and
    invalidate each other. The request that loses the race falls back to the
    token already stored, which is either still valid or about to be replaced by
    the request that won.
    """
    cfg = settings or await load_settings()
    row = await db.fetch_one(
        "SELECT * FROM linked_identities WHERE user_id = ? AND provider = ?",
        (user_id, PROVIDER),
    )
    if row is None:
        return None
    # Both tokens are stored sealed; open them here, at the point they are used.
    # With no key set they pass through unchanged; a sealed value whose key is
    # missing opens to None, so the row degrades to "no usable token" (fail open)
    # and — because the refresh guard below then short-circuits — nothing is
    # written back over the intact ciphertext. A value no configured key opens
    # reads the same way (`secrets_box.readable`).
    access_token = secrets_box.readable(row["access_token"])
    expires_at = row["token_expires_at"]
    if not expires_at or time.time() < int(expires_at) - 60:
        return access_token
    if access_token is None and row["access_token"]:
        # STORED, AND NO CONFIGURED KEY OPENS IT: a renewal would write the new
        # pair over that ciphertext, and nobody asked for it to go — this runs
        # behind whatever request needed a token. Linking the account again is
        # the explicit act that replaces it.
        return None
    refresh_token = secrets_box.readable(row["refresh_token"])
    if not (refresh_token and cfg.trakt_client_id and cfg.trakt_client_secret):
        return access_token
    if not await auth.claim_identity_refresh(int(row["id"])):
        return access_token
    try:
        token = await trakt_auth.refresh_access_token(
            cfg.trakt_client_id, cfg.trakt_client_secret, refresh_token,
        )
    except (httpx.HTTPError, trakt_auth.TraktRateLimitError) as exc:
        logger.warning("Trakt token refresh failed for %s: %s",
                       await holders_note(refresh_token,
                                          app_wide=cfg.trakt_refresh_token == refresh_token),
                       refusal_reason(exc))
        await auth.release_identity_refresh(int(row["id"]))
        return access_token
    # Wherever this grant is held — this identity, and the app-wide copy in
    # Settings when it is the token this account adopted — or the copy not
    # refreshed is left with a refresh token Trakt has just retired.
    await store_rotated_tokens(refresh_token, token, identity_id=int(row["id"]))
    return token.get("access_token")
