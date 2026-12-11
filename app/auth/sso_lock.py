"""An account the identity provider no longer vouches for, held until it does.

THE PROBLEM IT ANSWERS: somebody whose account is disabled at the single sign-on
provider loses the session that provider made here (app/auth/oidc_recheck.py),
and could still walk back in with a password, a passkey or another linked
service. So a definite refusal also marks the account (`users.sso_refused_at`),
and while it is marked the ONLY sign-in accepted is one through that provider.

A MARK, NEVER `is_disabled`. The provider's refusal (`invalid_grant`) does not
say why: a disabled person, a token lost on the wire, an expired one and a
provider whose refresh grant was switched off all answer alike. Disabling would
need an administrator to undo each mistake by hand. This undoes itself — one
sign-in at the provider proves the account is still welcome there and clears it
(sessions.create_session), and a person the provider disabled cannot make one.

WHO IS NEVER MARKED: the instance's owner and the last administrator able to
sign in, for the reason neither can be demoted by the provider's group
(admin.set_admin_from_group) — a provider that is wrong, or gone, must not be
able to lock everybody out of the admin screen.

IN FORCE ONLY WHILE SINGLE SIGN-ON CAN LIFT IT: the session check is switched on
and single sign-on is fully configured. Otherwise the one way out would be a
button that is not there. Every sign-in asks in ONE place, the write that makes
a session, so a way of signing in cannot be written that forgets it.
"""
from __future__ import annotations

from .. import db
from ..config import Settings, load_settings

# The way in that lifts a mark: oidc.PROVIDER, spelled here because oidc reaches
# sessions (through the handshake cookie) and sessions asks this module
# (tests/auth/test_oidc_recheck.py holds the two to one value).
PROVIDER = "oidc"


class Locked(Exception):
    """This account may only sign in through the identity provider for now.
    Raised only once the caller has proved whose account it is, so saying so
    tells a stranger nothing."""


def sentence(settings: Settings) -> str:
    """What every refused sign-in says, whichever way in was tried."""
    return (f"This account needs to sign in with {settings.oidc_label} right now. "
            "Once you have, your other ways of signing in work again. If that doesn't "
            "work, ask the admin.")


def enforced(settings: Settings) -> bool:
    return bool(settings.oidc_session_recheck and settings.oidc_login_configured)


async def in_force() -> bool:
    return enforced(await load_settings())


def is_marked(conn: db.Connection, user_id: int) -> bool:
    """SYNCHRONOUS, inside the caller's transaction."""
    row = conn.execute("SELECT sso_refused_at FROM users WHERE id = ?", (user_id,)).fetchone()
    return row is not None and row["sso_refused_at"] is not None


def may_mark(conn: db.Connection, user_id: int) -> bool:
    """SYNCHRONOUS. Whether this account may be held at all — see the module's
    "who is never marked"."""
    row = conn.execute("SELECT is_admin, is_bootstrap FROM users WHERE id = ?",
                       (user_id,)).fetchone()
    if row is None or row["is_bootstrap"]:
        return False
    if not row["is_admin"]:
        return True
    return conn.execute(
        "SELECT 1 FROM users WHERE is_admin = 1 AND is_disabled = 0 "
        "AND sso_refused_at IS NULL AND id != ? LIMIT 1", (user_id,)).fetchone() is not None


def mark(conn: db.Connection, user_id: int, now: int) -> None:
    """SYNCHRONOUS. Hold the account: the mark, and the end of every session it
    has, since one a password made would otherwise go on working."""
    conn.execute("UPDATE users SET sso_refused_at = ?, updated_at = ? WHERE id = ?",
                 (now, now, user_id))
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def clear(conn: db.Connection, user_id: int) -> None:
    """SYNCHRONOUS. Let the account sign in any way it has again."""
    conn.execute("UPDATE users SET sso_refused_at = NULL WHERE id = ? "
                 "AND sso_refused_at IS NOT NULL", (user_id,))


async def lift(user_id: int) -> None:
    """An administrator's own decision to let the account back in."""
    await db.transaction(lambda conn: clear(conn, user_id))
