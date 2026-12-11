"""Sign in with the instance's own OpenID Connect provider.

  GET  /auth/oidc/start        public. Begins a SIGN-IN (or, with an invite, a
                               registration) and sends the browser to the provider.
  POST /auth/oidc/link         signed in, json-enc. Begins a LINK of a provider
                               account onto the account in session.
  GET  /auth/oidc/callback     public. Where the provider sends the browser back.
  GET  /auth/oidc/signed-out   public. Where the provider sends the browser after
                               signing it out there too (RP-initiated logout).
  POST /auth/oidc/backchannel-logout
                               public, server to server, form-encoded. The
                               provider ends sessions here
                               (app/auth/oidc_backchannel.py).

The same shape as Simkl's flow (app/auth/simkl_routes.py), and for the same
reasons: a handshake row and its cookie prove the callback belongs to the browser
that started it, PKCE's verifier rides the row sealed, and who may sign in or
register is provider_login's. What is this module's own:

THE ISSUER, CHECKED BEFORE THE CODE IS SPENT. A callback's RFC 9207 `iss` must be
the provider's issuer exactly whenever it is present, and must be present when
discovery says the provider sends it — so a callback another authorization
server produced, replayed here, is refused without an exchange.

THE NONCE IS NOT STORED. It is derived from the PKCE verifier on the handshake
row (oidc.nonce_for, which says why OIDC Core allows it), so the callback works
it out again from the row it consumed.

USERINFO ONLY WHEN NEEDED: when the ID token names nobody to display, or when a
group decides something (the allowed group, the administrator group) and the
ID token does not carry the group claim. Its `sub` must be the ID token's, or the
sign-in is refused.

WHAT THE PROVIDER'S CLAIMS DECIDE is app/auth/oidc_claims.py's: whether an
unknown person is VOUCHED for (an account without an invite) and whether they
administer. Nothing else is read from a claim: no email is believed, so nothing
links two accounts by an address.

NO TOKEN IS KEPT except the ID token, sealed, and only while signing out at the
provider is on — it is that sign-out's hint (identities.store_id_token).
"""
from __future__ import annotations

import logging
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from .. import auth, authz, secrets_box
from ..config import Settings, load_settings
from ..templating import templates
from . import identities, oidc, oidc_backchannel, oidc_claims, provider_login
from . import routes as auth_routes
from .levels import AuthLevel

logger = logging.getLogger(__name__)

router = APIRouter()
guard = authz.Guard(router)

PROVIDER = oidc.PROVIDER

NOT_CONFIGURED = (
    "Single sign-on isn't set up on this instance. An administrator needs to add "
    "the issuer, client ID, client secret and public base URL in Settings."
)
UPSTREAM_FAILED = (
    "The sign-in provider could not complete the sign-in. Please try again in a moment."
)
TOO_MANY_STARTS = (
    "Too many sign-in attempts from this address. Try again in a few minutes."
)
KEY_UNHEALTHY = (
    "This instance's stored secrets are encrypted, but the key is currently missing "
    "or wrong, so linking is refused. An administrator needs to restore "
    "ENCRYPTION_KEY (see Settings) before linking can continue."
)


def _label(settings: Settings) -> str:
    return settings.oidc_label


def _already_linked(settings: Settings) -> str:
    return f"That {_label(settings)} account is already linked to another user on this instance."


def _holds_another(settings: Settings) -> str:
    return (f"A different {_label(settings)} account is already linked to yours. Unlink it on "
            "your account page first, then connect this one.")


_BACK_TO_ACCOUNT = {"back": "/me?tab=sign-in", "back_label": "Back to your account"}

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
    """A dead-end page; every one ends the flow, so the handshake cookie goes."""
    response = templates.TemplateResponse(request, "auth_notice.html", {
        "request": request, "title": title, "message": message,
        "back": back, "back_label": back_label, "invite_via": invite_via,
    }, status_code=status)
    auth.clear_handshake_cookie(response, await load_settings(), request)
    return response


async def _handshake_refused(request: Request):
    return await _notice(request, "Sign-in link not valid", auth.HANDSHAKE_REJECTED, status=400)


async def _failed(request: Request, exc: oidc.OIDCError, *, back: dict | None = None):
    """The provider (or its answer) failed a step. The log names the step and
    this module's own reason; the page says one plain sentence."""
    logger.warning("OIDC sign-in failed at %s: %s", exc.stage, exc.reason)
    return await _notice(request, "Sign-in failed", UPSTREAM_FAILED,
                         status=provider_login.SERVER_SIDE_FAILURE, **(back or {}))


async def _begin(request: Request, *, purpose: str, session_id: str | None = None,
                 invite_token: str | None = None):
    """Create a handshake and send the browser to the provider. A sign-in is a
    navigation answered with a 303; a link is a json-enc POST answered with
    204 + HX-Redirect (templates/_link_start.html says why)."""
    by_post = purpose == "link"
    settings = await load_settings()
    if await auth.handshake_start_limited(request, settings):
        if by_post:
            return auth_routes.refused(request, TOO_MANY_STARTS)
        return await _notice(request, "Too many attempts", TOO_MANY_STARTS, status=429)
    if not settings.oidc_login_configured:
        if by_post:
            return auth_routes.refused(request, NOT_CONFIGURED)
        return await _notice(request, "Not available", NOT_CONFIGURED,
                             status=provider_login.SERVER_SIDE_FAILURE)
    cfg = oidc.Config.from_settings(settings)
    # Discovery BEFORE the handshake row: a provider that cannot be read leaves
    # nothing behind.
    try:
        disco = await oidc.discover(cfg)
    except oidc.OIDCError as exc:
        logger.warning("OIDC start failed at %s: %s", exc.stage, exc.reason)
        if by_post:
            return auth_routes.refused(request, UPSTREAM_FAILED)
        return await _notice(request, "Sign-in failed", UPSTREAM_FAILED,
                             status=provider_login.SERVER_SIDE_FAILURE)
    verifier, _challenge = oidc.pkce_pair()
    state = await auth.create_handshake(
        provider=PROVIDER, purpose=purpose, session_id=session_id,
        invite_token=invite_token or None, pkce_verifier=verifier,
    )
    try:
        target = await oidc.authorization_url(
            cfg, disco, redirect_to=oidc.redirect_uri(settings.public_base_url),
            state=state, verifier=verifier, prompt_login=purpose == "link")
    except oidc.OIDCError as exc:
        logger.warning("OIDC start failed at %s: %s", exc.stage, exc.reason)
        if by_post:
            return auth_routes.refused(request, UPSTREAM_FAILED)
        return await _notice(request, "Sign-in failed", UPSTREAM_FAILED,
                             status=provider_login.SERVER_SIDE_FAILURE)
    response = auth_routes.go_to(target) if by_post else RedirectResponse(target, status_code=303)
    auth.set_handshake_cookie(response, state, settings, request)
    return response


@guard.get("/auth/oidc/start", AuthLevel.PUBLIC)
async def oidc_start(request: Request):
    """Begin a sign-in; an `invite` travels on the handshake row, server-side.
    No return address is taken from the request: a sign-in lands where every
    sign-in does."""
    return await _begin(request, purpose="login",
                        invite_token=(request.query_params.get("invite") or "").strip())


@guard.post("/auth/oidc/link", AuthLevel.SESSION)
async def oidc_link(request: Request):
    """Begin linking a provider account to the account signed in — bound to
    this session, and asking the provider to ask who is there (prompt=login)."""
    user = await auth.require_session(request)
    await authz.json_body(request)
    return await _begin(request, purpose="link", session_id=user.session_id)


@guard.get("/auth/oidc/callback", AuthLevel.PUBLIC)
async def oidc_callback(request: Request):
    """Where the provider returns the browser. Everything that proves the
    request is this browser's flow — the handshake, the issuer — comes before
    the code is spent."""
    settings = await load_settings()
    params = request.query_params
    state = params.get("state")

    if params.get("error"):
        logger.info("OIDC sign-in not authorized at the provider (%s)",
                    oidc.known_error(params.get("error")))
        return await _notice(request, "Sign-in cancelled",
                             f"You didn't sign in at {_label(settings)}. Nothing has changed.",
                             status=400)

    if not auth.handshake_cookie_matches(request, settings, state):
        return await _handshake_refused(request)
    current = await auth.current_user(request)
    try:
        handshake = await auth.consume_handshake(
            state, provider=PROVIDER, session_id=current.session_id if current else None)
    except auth.HandshakeError:
        return await _handshake_refused(request)
    link_back = _BACK_TO_ACCOUNT if handshake["purpose"] == "link" else {}

    if not settings.oidc_login_configured:  # pragma: no cover — cleared mid-flow
        return await _notice(request, "Not available", NOT_CONFIGURED,
                             status=provider_login.SERVER_SIDE_FAILURE)
    cfg = oidc.Config.from_settings(settings)
    try:
        disco = await oidc.discover(cfg)
    except oidc.OIDCError as exc:
        return await _failed(request, exc, back=link_back)

    # RFC 9207 §2.4: the issuer, before the code is spent.
    iss = params.get("iss")
    if iss is not None and iss != disco.issuer:
        logger.warning("OIDC callback refused: its iss is not the provider's")
        return await _handshake_refused(request)
    if iss is None and disco.iss_parameter_supported:
        logger.warning("OIDC callback refused: the provider sends iss and this has none")
        return await _handshake_refused(request)
    code = (params.get("code") or "").strip()
    if not code:
        return await _handshake_refused(request)

    verifier = secrets_box.readable(handshake["pkce_verifier"]) or ""
    if not verifier:
        return await _handshake_refused(request)
    try:
        tokens = await oidc.exchange_code(
            cfg, disco, code=code, redirect_to=oidc.redirect_uri(settings.public_base_url),
            verifier=verifier)
        claims = await oidc.validate_id_token(
            cfg, disco, tokens.id_token, nonce=oidc.nonce_for(verifier),
            access_token=tokens.access_token)
    except oidc.OIDCError as exc:
        return await _failed(request, exc, back=link_back)

    claim = (settings.oidc_group_claim or "").strip() or "groups"
    wants_groups = (handshake["purpose"] != "link" and oidc_claims.needs_groups(settings)
                    and oidc.groups_in(claims, claim) is None)
    userinfo = None
    userinfo_read = False
    if wants_groups or oidc.display_name(claims) is None:
        try:
            userinfo = await oidc.fetch_userinfo(cfg, disco, tokens.access_token,
                                                 sub=claims["sub"])
        except oidc.OIDCError as exc:
            return await _failed(request, exc, back=link_back)
        userinfo_read = userinfo is not None
    groups = oidc_claims.read_groups(claim, claims, userinfo, userinfo_read=userinfo_read)

    identity = auth.ProviderIdentity(
        provider=PROVIDER,
        provider_user_id=oidc.provider_user_id(disco.issuer, claims["sub"]),
        display_name=oidc.display_name(claims, userinfo),
        avatar_url=None,
        access_token=None,
        refresh_token=None,
        token_expires_at=None,
    )
    if handshake["purpose"] == "link":
        return await _finish_link(request, settings, identity, current)
    return await _finish_login(request, settings, identity, handshake, groups,
                               id_token=tokens.id_token,
                               provider_sid=oidc.session_of(claims, disco.issuer),
                               refresh_token=tokens.refresh_token)


async def _finish_link(request: Request, settings: Settings,
                       identity: auth.ProviderIdentity, current):
    outcome = await provider_login.complete_provider_link(
        identity=identity, current=current,
        already_linked=_already_linked(settings), holds_another=_holds_another(settings),
        key_unhealthy=KEY_UNHEALTHY,
    )
    if isinstance(outcome, provider_login.Refusal):
        return await _notice_for(request, outcome, _LINK_NOTICES)
    response = RedirectResponse(outcome.redirect_target, status_code=303)
    auth.clear_handshake_cookie(response, settings, request)
    return response


async def _finish_login(request: Request, settings: Settings, identity: auth.ProviderIdentity,
                        handshake, groups: oidc_claims.Groups, *, id_token: str,
                        provider_sid: str | None, refresh_token: str | None):
    outcome = await provider_login.complete_provider_login(
        identity=identity, handshake=handshake, request=request, settings=settings,
        already_linked=_already_linked(settings), service=_label(settings),
        vouched=oidc_claims.registration_vouched(settings, groups),
        provider_sid=provider_sid, refresh_token=refresh_token,
    )
    if isinstance(outcome, provider_login.Refusal):
        return await _notice_for(request, outcome, _LOGIN_NOTICES)
    await oidc_claims.apply_admin_group(outcome.user_id, settings, groups)
    # Kept only while signing out at the provider is on; dropped otherwise, so
    # a hint never outlives the setting it served.
    await identities.store_id_token(PROVIDER, identity.provider_user_id,
                                    id_token if settings.oidc_provider_logout else None)
    response = RedirectResponse(outcome.redirect_target, status_code=303)
    provider_login.attach_session(response, outcome, settings, request)
    return response


async def _notice_for(request: Request, refusal: provider_login.Refusal, pages: dict):
    title, back = pages[refusal.kind]
    return await _notice(request, title, refusal.message, status=refusal.status, **back)


FORM_TYPE = "application/x-www-form-urlencoded"


def _logout_answer(status: int) -> Response:
    """Back-Channel Logout 1.0 §2.8: 200 when received, 400 when not, never
    cached — and nothing in the body, so a caller learns nothing about why."""
    return Response(status_code=status, headers={"Cache-Control": "no-store"})


async def _logout_token(request: Request) -> str | None:
    """The one `logout_token` of a form-encoded body no larger than the cap, or
    None. Read here, not by a form parser, so the cap holds before anything is
    buffered whole."""
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type != FORM_TYPE:
        return None
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > oidc_backchannel.MAX_BODY_BYTES:
            return None
    try:
        fields = parse_qs(body.decode("ascii"), strict_parsing=True)
    except (UnicodeDecodeError, ValueError):
        return None
    tokens = fields.get("logout_token") or []
    return tokens[0] if len(tokens) == 1 and tokens[0] else None


@guard.post(oidc.BACKCHANNEL_PATH, AuthLevel.PUBLIC)
async def oidc_backchannel_logout(request: Request):
    """The provider ends a session here, server to server
    (app/auth/oidc_backchannel.py). No session and no shape guard
    (authz.SHAPE_GUARD_EXEMPT_PATHS says why); a per-address budget, then the
    token, then the sessions it speaks for."""
    settings = await load_settings()
    if not oidc_backchannel.BUDGET.spend(auth.client_ip(request, settings)):
        logger.warning("Back-channel logout refused: too many from this address")
        return _logout_answer(400)
    if not (settings.oidc_backchannel_logout and settings.oidc_login_configured):
        return _logout_answer(400)
    token = await _logout_token(request)
    if token is None:
        logger.warning("Back-channel logout refused: not one logout_token in a form body")
        return _logout_answer(400)
    cfg = oidc.Config.from_settings(settings)
    try:
        disco = await oidc.discover(cfg)
        logout = await oidc_backchannel.validate_logout_token(cfg, disco, token)
    except oidc.OIDCError as exc:
        logger.warning("Back-channel logout refused at %s: %s", exc.stage, exc.reason)
        return _logout_answer(400)
    await oidc_backchannel.end_sessions(logout)
    return _logout_answer(200)


@guard.get("/auth/oidc/signed-out", AuthLevel.PUBLIC)
async def oidc_signed_out(request: Request):
    """Where the provider sends the browser after its own sign-out. A static
    page: it reads no parameter, so nothing in the address can send anybody
    anywhere."""
    settings = await load_settings(open_secrets=False)
    return templates.TemplateResponse(request, "auth_notice.html", {
        "request": request,
        "title": "Signed out",
        "message": f"You're signed out of this app and of {_label(settings)}.",
        "back": "/login",
        "back_label": "Sign in again",
    })
