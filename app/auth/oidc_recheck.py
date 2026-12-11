"""Asking the identity provider whether the people it signed in are still welcome.

A session made by single sign-on outlives whatever the provider thinks of the
person a minute later: disabling somebody there changed nothing here until the
session ran out. So, when the operator switches it on (`oidc_session_recheck`), a
sign-in also asks for a REFRESH TOKEN (`offline_access`), the session keeps it,
and spending it now and then is the question. A provider that has disabled the
person refuses it.

WHEN. Behind a request where the session's last yes is IN_USE_SECONDS old, and
from a loop of this module's own for sessions nobody is using (IDLE_SECONDS). The
page never waits for it: a person cut off at the provider loses the session one
request after the check, and everybody else is spared a provider's worst ten
seconds. Not on every request, because a provider may replace the token on every
use and refuse the old one, so each check is also a chance to lose an answer. The
first comes sessions.FIRST_RECHECK_SECONDS after the sign-in.

ONLY `invalid_grant` IS A NO, AND ONLY TO A TOKEN THAT HAS WORKED. A provider
that is down, slow, misconfigured or answering with anything else leaves the
session alone and is asked again after RETRY_SECONDS — a provider's restart must
sign nobody out. And a provider where the refresh grant was never switched on
(Authentik, read in its source) answers `invalid_grant` as well, so a refusal of
a token that was NEVER accepted is a set-up mistake: the token is dropped, a
warning says what to look at, and the session carries on unchecked, as it would
with the check off. Once accepted, a no ends the session and holds the account
(app/auth/sso_lock.py) — unless a newer sign-in or a newer yes for the same
account says otherwise, when only the refused session goes.

ONE CHECK OF A SESSION AT A TIME, and the row is what says so: `recheck_at` is
both when it is next due and the claim. Claiming moves it CLAIM_SECONDS on, only
if it still holds the value the caller decided by, and the answer is written only
while it holds the claim — so a token is never spent twice by two checks, and an
answer arriving after a sign-out, an unlink or a change of provider writes
nothing. An answer already on its way is waited for at shutdown (`stop`): the
provider may have replaced the token by then, and losing the new one would sign
that person out for a restart.

THE TOKEN IS SEALED, lives on the session's own row and so goes when the session
does, and is never logged. Nothing else the answer carries is believed or kept:
this asks only whether the provider still answers for the person.
"""
from __future__ import annotations

import asyncio
import logging

from .. import after_response, db, secrets_box
from ..config import load_settings
from . import encryption_flow, oidc, sso_lock

logger = logging.getLogger(__name__)

IN_USE_SECONDS = 5 * 60
IDLE_SECONDS = 3600
RETRY_SECONDS = 5 * 60
# Longer than a check can take: discovery and the refresh, each under
# oidc.TIMEOUT_SECONDS. A process that died holding a claim costs this long.
CLAIM_SECONDS = 2 * 60
LOOP_SECONDS = 60
# Sessions asked about in one pass of the loop, one after another; the rest are
# still due at the next.
PASS_SESSIONS = 200

# No check is started before this: the provider could not be asked a moment ago,
# so asking it about the next session would only wait again.
_quiet_until = 0
# Checks under way, held so `stop` can wait for their answers.
_under_way: set[asyncio.Task] = set()


def _due_in_use(recheck_at: int | None, rechecked_at: int | None, now: int) -> bool:
    """Whether a session being used is worth asking about now. Its next idle
    check must be exactly the one the last yes set: any other value is a claim
    somebody holds or a retry being waited for."""
    if recheck_at is None:
        return False
    if recheck_at <= now:
        return True
    return (rechecked_at is not None and recheck_at == rechecked_at + IDLE_SECONDS
            and now - rechecked_at >= IN_USE_SECONDS)


def on_use(user) -> None:
    """A request was made with this session: ask behind it, if it is time.
    Reads only the row the request already read."""
    now = db.now()
    if now < _quiet_until or not _due_in_use(user.recheck_at, user.rechecked_at, now):
        return
    session_id, seen = user.session_id, user.recheck_at

    async def _ask() -> None:
        cfg = await _config()
        if cfg is not None:
            await _checked(cfg, session_id, seen)
    after_response.write(_ask)


async def _config() -> oidc.Config | None:
    """What to ask with, or None where nothing may be asked: switched off, not
    configured, or the at-rest key unhealthy — the provider's answer may be a new
    token, and there would be no way to keep it."""
    settings = await load_settings()
    if not sso_lock.enforced(settings) or encryption_flow.secret_writes_blocked():
        return None
    return oidc.Config.from_settings(settings)


async def run_pass() -> None:
    """Ask about every session that is due, until the provider stops answering."""
    now = db.now()
    if now < _quiet_until:
        return
    due = await db.fetch_all(
        "SELECT id, recheck_at FROM sessions WHERE recheck_at IS NOT NULL AND recheck_at <= ? "
        "AND expires_at > ? AND absolute_expires_at > ? ORDER BY recheck_at LIMIT ?",
        (now, now, now, PASS_SESSIONS))
    if not due:
        return
    cfg = await _config()
    if cfg is None:
        return
    for row in due:
        if not await _checked(cfg, row["id"], int(row["recheck_at"])):
            return


async def run_forever() -> None:
    """The loop, beside the heartbeat rather than a job of it: a heartbeat's pass
    waits for every service the app talks to, and how soon a disabled person is
    noticed must not depend on how slow the others are."""
    while True:
        try:
            await run_pass()
        except Exception:  # noqa: BLE001 — the loop outlives one bad pass
            logger.exception("A pass over the single sign-on sessions failed")
        await asyncio.sleep(LOOP_SECONDS)


async def stop() -> None:
    """Wait, for as long as one can take, for the answers on their way."""
    if _under_way:
        await asyncio.wait(set(_under_way), timeout=2 * oidc.TIMEOUT_SECONDS)


async def _checked(cfg: oidc.Config, session_id: str, seen: int) -> bool:
    """`check`, as a task that outlives its caller being cancelled."""
    task = asyncio.ensure_future(check(cfg, session_id, seen))
    _under_way.add(task)
    task.add_done_callback(_under_way.discard)
    return await asyncio.shield(task)


async def check(cfg: oidc.Config, session_id: str, seen: int) -> bool:
    """Ask about one session whose `recheck_at` read `seen`. False when the
    provider could not be asked, so a caller with more to ask stops."""
    global _quiet_until
    started = db.now()
    claim = started + CLAIM_SECONDS
    if claim == seen:  # a claim has to change the value it is taken by
        claim += 1

    def _claim(conn: db.Connection):
        if not conn.execute("UPDATE sessions SET recheck_at = ? WHERE id = ? AND recheck_at = ?",
                            (claim, session_id, seen)).rowcount:
            return None
        return conn.execute("SELECT user_id, refresh_token, rechecked_at FROM sessions "
                            "WHERE id = ?", (session_id,)).fetchone()

    row = await db.transaction(_claim)
    if row is None:
        return True  # somebody else is asking, or the session is gone
    token = secrets_box.readable(row["refresh_token"])
    if not token:
        # Sealed under a key not configured now. Left as it is: the key may come
        # back, and only the lost-key reset clears what nothing opens.
        await _release(session_id, claim, started + IDLE_SECONDS)
        return True
    try:
        disco = await oidc.discover(cfg)
        replacement = await oidc.refresh(cfg, disco, token)
    except oidc.GrantRefused:
        await _refused(session_id, int(row["user_id"]), claim, started,
                       worked_before=row["rechecked_at"] is not None)
        return True
    except oidc.OIDCError as exc:
        now = db.now()
        _quiet_until = now + RETRY_SECONDS
        await _release(session_id, claim, now + RETRY_SECONDS)
        logger.warning("Single sign-on sessions could not be checked at %s (%s). Nobody is "
                       "signed out; trying again in %d minutes.",
                       exc.stage, exc.reason, RETRY_SECONDS // 60)
        return False
    now = db.now()
    # A provider that does not replace its tokens answers without one, and the
    # one held goes on working (RFC 6749 §6).
    await db.execute(
        "UPDATE sessions SET refresh_token = ?, rechecked_at = ?, recheck_at = ? "
        "WHERE id = ? AND recheck_at = ?",
        (secrets_box.seal(replacement or token), now, now + IDLE_SECONDS, session_id, claim))
    return True


async def _release(session_id: str, claim: int, due: int) -> None:
    await db.execute("UPDATE sessions SET recheck_at = ? WHERE id = ? AND recheck_at = ?",
                     (due, session_id, claim))


async def _refused(session_id: str, user_id: int, claim: int, started: int, *,
                   worked_before: bool) -> None:
    """The provider said `invalid_grant`: what that ends."""
    if not worked_before:
        changed = await db.execute(
            "UPDATE sessions SET refresh_token = NULL, recheck_at = NULL "
            "WHERE id = ? AND recheck_at = ?", (session_id, claim))
        if changed.rowcount:
            logger.warning(
                "The single sign-on provider refused account %s's refresh token the first time "
                "it was used, so that session will not be checked again. Check that the refresh "
                "token grant is enabled for this app at the provider.", user_id)
        return

    def _end(conn: db.Connection) -> str | None:
        if not conn.execute("DELETE FROM sessions WHERE id = ? AND recheck_at = ?",
                            (session_id, claim)).rowcount:
            return None
        # A NEWER YES OUTRANKS AN OLDER NO: the person signed in there again, or
        # another of their sessions was accepted, since this was asked.
        if conn.execute(
                "SELECT 1 FROM sessions WHERE user_id = ? AND signed_in_with = ? "
                "AND (created_at >= ? OR rechecked_at >= ?) LIMIT 1",
                (user_id, oidc.PROVIDER, started, started)).fetchone() is not None:
            return "its other sessions stand, the provider having accepted it since"
        if not sso_lock.may_mark(conn, user_id):
            return ("its other sessions and ways in stand, as it is the owner or the last "
                    "administrator")
        sso_lock.mark(conn, user_id, db.now())
        return "so have its others, and it must sign in there again"

    outcome = await db.transaction(_end)
    if outcome is not None:
        logger.warning("The single sign-on provider no longer accepts a session of account %s. "
                       "That session has ended; %s.", user_id, outcome)


async def forget_all() -> None:
    """Drop every kept token and lift every hold: the check was switched off, or
    the provider is a different one, so nothing held here answers to it."""
    def _work(conn: db.Connection) -> None:
        conn.execute("UPDATE sessions SET refresh_token = NULL, recheck_at = NULL, "
                     "rechecked_at = NULL WHERE recheck_at IS NOT NULL "
                     "OR refresh_token IS NOT NULL")
        conn.execute("UPDATE users SET sso_refused_at = NULL WHERE sso_refused_at IS NOT NULL")
    await db.transaction(_work)


def forget_account(conn: db.Connection, user_id: int) -> None:
    """SYNCHRONOUS, inside an unlink's transaction: the account no longer belongs
    to anybody at the provider, so there is nobody left to ask about, and no
    sign-in there that could lift a hold."""
    conn.execute("UPDATE sessions SET refresh_token = NULL, recheck_at = NULL, "
                 "rechecked_at = NULL WHERE user_id = ?", (user_id,))
    sso_lock.clear(conn, user_id)
