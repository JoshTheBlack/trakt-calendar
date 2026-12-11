"""Server-side sessions: the `sessions` row and the CurrentUser it resolves to.

The cookie holds nothing but an opaque random id and every fact about the
session lives in the `sessions` table. Revoking one is a row delete — instant,
rather than waiting out a signed token's lifetime.

Two clocks, and both are enforced on every validate:
  - a sliding window, refreshed on use but at most once an hour so an active
    session doesn't cause a database write on every single request;
  - an absolute cap measured from creation, which sliding can never extend, so
    a session cannot live forever just by being used forever.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass

from .. import after_response, db, providers, secrets_box
from . import encryption_flow, sso_lock

# TEN DAYS WITHOUT USE, so somebody who opens the app once a week, a little later
# each time, stays signed in; seven would sign them out for being an hour late.
SESSION_SLIDING_SECONDS = 10 * 24 * 3600
# THIRTY AT MOST, and no longer than an identity provider's refresh token commonly
# lives: a session that outlived its own could no longer be checked
# (app/auth/oidc_recheck.py).
SESSION_ABSOLUTE_SECONDS = 30 * 24 * 3600
SESSION_REFRESH_INTERVAL = 3600
# How long after a sign-in the identity provider is first asked about it. Soon,
# because a refusal counts only once a token has worked (oidc_recheck): until
# then nobody disabled there can be noticed.
FIRST_RECHECK_SECONDS = 60


def holds_tracker_identity(linked_providers) -> bool:
    """Whether an account linked to `linked_providers` holds an identity at a
    service that keeps a person's watch history — THE ONE ANSWER, asked of a
    session (`CurrentUser.has_tracker_identity`) and of a stored account
    (identities.tracker_access) alike.

    AN IDENTITY ROW, NOT A USABLE TOKEN: a link whose stored credential cannot be
    read still counts, so what an account is offered never flips because a key
    went wrong. The registry answers which sources keep a history at all
    (providers.tracker_sources — never TMDB), so a source gaining one widens this
    by being registered rather than by an edit here."""
    return bool(frozenset(str(name) for name in linked_providers) & providers.tracker_sources())


@dataclass(frozen=True)
class CurrentUser:
    """The authenticated caller, as every dependency in app/auth/levels.py
    returns it."""
    user_id: int
    session_id: str
    username: str | None
    # The chosen label, or None when none is set. Display only — never look an
    # account up by it. Use `.label` rather than reading this directly when what
    # you want is "what to call this person on screen".
    display_name: str | None
    is_admin: bool
    calendar_approved: bool
    distrakt_approved: bool
    # The ranker is a standalone feature with its own grant. Unlike
    # distrakt_approved it carries no provider requirement: a ranker user builds
    # their lists by searching, so an account with no linked identity at all is
    # a fully working one.
    ranker_approved: bool
    timezone: str | None
    # WHICH SERVICES THIS ACCOUNT HAS LINKED, as bare provider names. A SET
    # rather than a flag per service, because the two things that read it ask
    # different questions of it — the tracker gate asks whether ANY source that
    # can read a watch history is linked, and the source preferences ask which
    # ones to follow — and a flag per provider would have to be added to this
    # row, to the query and to every construction site each time a service is
    # added.
    linked_providers: frozenset[str]
    expires_at: int
    absolute_expires_at: int
    # WHICH WAY IN MADE THIS SESSION, where it was a service ("oidc", "trakt",
    # ...); None for a password or passkey sign-in and for a session older than
    # the column. Read by sign-out alone: only a session the identity provider
    # made is one whose sign-out may also end the provider's (routes.logout).
    signed_in_with: str | None = None
    # When the identity provider is next asked about this session and when it
    # last said yes (app/auth/oidc_recheck.py, the only reader); None for every
    # session that is not checked.
    recheck_at: int | None = None
    rechecked_at: int | None = None

    @property
    def has_trakt_identity(self) -> bool:
        """Whether this account is linked to Trakt specifically.

        Still asked by name in the places that genuinely mean Trakt and not "a
        service": the Settings screen's warning about an operator with no Trakt
        link, and the account page's own row. Derived rather than stored, so
        there is one answer to "what is linked" and not two that can disagree.
        """
        return "trakt" in self.linked_providers

    @property
    def has_tracker_identity(self) -> bool:
        """Whether any linked service can read this person's own watch history —
        `holds_tracker_identity` over this session's links."""
        return holds_tracker_identity(self.linked_providers)

    @property
    def label(self) -> str:
        """What to call this person on screen: their chosen display name, else
        their username, else nothing. One place so every surface agrees, rather
        than each one spelling out its own `or` chain and drifting."""
        return self.display_name or self.username or ""


async def create_session(
    user_id: int,
    *,
    replacing: str | None,
    user_agent: str | None = None,
    ip_address: str | None = None,
    now: int | None = None,
    signed_in_with: str | None = None,
    provider_sid: str | None = None,
    refresh_token: str | None = None,
) -> str:
    """Create a session row and return its opaque id, which is the cookie value.

    `signed_in_with` names the service whose sign-in made it (provider_login
    passes the identity's provider); see CurrentUser.signed_in_with.
    `provider_sid` names the identity provider's own session that made it
    (`oidc.session_of`, from the validated ID token), which is what lets a
    back-channel logout end this session alone (`revoke_provider_session`).
    `refresh_token` is the provider's, kept sealed on the row so the provider can
    be asked later whether the person is still welcome (oidc_recheck). Not kept
    while the at-rest key is unhealthy: a token is never written in the clear
    beside sealed ones, and the session is then simply not checked.

    RAISES sso_lock.Locked for an account the identity provider has refused,
    unless this is a sign-in through that provider, which lifts the hold. Asked
    in the write that makes the session, so every way of signing in is held to
    it and none can slip in between the question and the row.

    `replacing` IS REQUIRED: the session id the browser ARRIVED with (its
    session cookie, `cookies.read_session_cookie`), or None. That row is deleted
    in the same transaction the new one is written in. A sign-in always issues a
    fresh, server-made id, so a planted cookie never becomes the session — but
    the cookie it overwrites used to stay valid on the server, and anyone holding
    a copy of it (a shared computer's previous user, a cookie read before this
    sign-in) went on being whoever it named. Every way of signing in ends here,
    so a way of signing in cannot be written that forgets it — the keyword has
    no default for the same reason `set_session_cookie`'s `leads_with_passkey`
    has none (tests/auth/test_session_rotation.py holds every way in to it).
    """
    ts = db.now() if now is None else now
    session_id = secrets.token_urlsafe(32)
    absolute = ts + SESSION_ABSOLUTE_SECONDS
    expires = min(ts + SESSION_SLIDING_SECONDS, absolute)
    by_provider = signed_in_with == sso_lock.PROVIDER
    holds_apply = not by_provider and await sso_lock.in_force()
    kept = (secrets_box.seal(refresh_token)
            if refresh_token and not encryption_flow.secret_writes_blocked() else None)
    recheck_at = ts + FIRST_RECHECK_SECONDS if kept else None

    def _write(conn: db.Connection) -> None:
        if holds_apply and sso_lock.is_marked(conn, user_id):
            raise sso_lock.Locked()
        if by_provider:
            sso_lock.clear(conn, user_id)
        if replacing:
            conn.execute("DELETE FROM sessions WHERE id = ?", (replacing,))
        conn.execute(
            "INSERT INTO sessions (id, user_id, created_at, expires_at, absolute_expires_at, "
            "last_seen_at, user_agent, ip_address, signed_in_with, provider_sid, "
            "refresh_token, recheck_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (session_id, user_id, ts, expires, absolute, ts, (user_agent or "")[:400],
             ip_address, signed_in_with, provider_sid, kept, recheck_at),
        )

    await db.transaction(_write)
    return session_id


_SESSION_SELECT = """
SELECT s.id                AS session_id,
       s.user_id           AS user_id,
       s.expires_at        AS expires_at,
       s.absolute_expires_at AS absolute_expires_at,
       s.last_seen_at      AS last_seen_at,
       s.signed_in_with    AS signed_in_with,
       s.recheck_at        AS recheck_at,
       s.rechecked_at      AS rechecked_at,
       u.username          AS username,
       u.display_name      AS display_name,
       u.is_admin          AS is_admin,
       u.calendar_approved AS calendar_approved,
       u.distrakt_approved AS distrakt_approved,
       u.ranker_approved   AS ranker_approved,
       u.is_disabled       AS is_disabled,
       u.timezone          AS timezone,
       -- Every provider this account has linked, comma-separated. One
       -- correlated subquery rather than one EXISTS per service: the set is what
       -- both readers want (see CurrentUser.linked_providers), and adding a
       -- service to a list of EXISTS clauses is an edit nobody would remember to
       -- make. NULL when nothing is linked, which reads as the empty set.
       (SELECT group_concat(li.provider) FROM linked_identities li
         WHERE li.user_id = u.id)                                 AS linked_providers
  FROM sessions s
  JOIN users u ON u.id = s.user_id
 WHERE s.id = ?
"""


async def validate_session(
    session_id: str | None,
    *,
    now: int | None = None,
    touch: bool = True,
) -> CurrentUser | None:
    """Resolve a cookie value to a CurrentUser, sliding the expiry if it is due.

    Returns None for unknown, expired on either clock, and disabled alike. The
    caller can't tell which, and neither can anyone probing it.
    """
    if not session_id:
        return None
    ts = db.now() if now is None else now

    def _work(conn: db.Connection) -> tuple[CurrentUser | None, bool]:
        row = conn.execute(_SESSION_SELECT, (session_id,)).fetchone()
        if row is None:
            return None, False
        # The index lookup already matched; this repeats the comparison in
        # constant time, so the one equality check done in Python on a secret
        # isn't a byte-at-a-time one.
        if not secrets.compare_digest(str(row["session_id"]), session_id):
            return None, False  # pragma: no cover — would need a collation/affinity surprise
        if row["is_disabled"]:
            return None, False
        if ts >= int(row["expires_at"]) or ts >= int(row["absolute_expires_at"]):
            return None, False

        expires_at = int(row["expires_at"])
        absolute = int(row["absolute_expires_at"])
        slides = touch and (ts - int(row["last_seen_at"])) >= SESSION_REFRESH_INTERVAL
        if slides:
            # Clamped to the absolute cap: sliding extends the window, never the
            # ceiling.
            expires_at = min(ts + SESSION_SLIDING_SECONDS, absolute)
        return CurrentUser(
            user_id=int(row["user_id"]),
            session_id=str(row["session_id"]),
            username=row["username"],
            display_name=row["display_name"],
            is_admin=bool(row["is_admin"]),
            calendar_approved=bool(row["calendar_approved"]),
            distrakt_approved=bool(row["distrakt_approved"]),
            ranker_approved=bool(row["ranker_approved"]),
            timezone=row["timezone"],
            linked_providers=frozenset(
                name for name in str(row["linked_providers"] or "").split(",") if name),
            expires_at=expires_at,
            absolute_expires_at=absolute,
            signed_in_with=row["signed_in_with"],
            recheck_at=row["recheck_at"],
            rechecked_at=row["rechecked_at"],
        ), slides

    user, slides = await db.run(_work)
    if slides:
        # THE SLIDE IS A WRITE, SO IT TAKES ITS TURN with every other write
        # (db.execute) rather than being made from inside the read, where it
        # waited in SQLite's busy handler and could fail a page at the busy
        # timeout behind a run of other writes — and it is made once the answer
        # has been sent (after_response.write): the page this request is drawing
        # depends on the session being valid, which the read decided, not on its
        # new expiry being stored.
        expires_at = user.expires_at
        after_response.write(lambda: db.execute(
            "UPDATE sessions SET expires_at = ?, last_seen_at = ? WHERE id = ?",
            (expires_at, ts, session_id)))
    return user


async def revoke_session(session_id: str) -> None:
    """Hard delete on logout — no tombstone, no waiting for an expiry to pass."""
    await db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))


async def revoke_user_sessions(user_id: int) -> int:
    """Log a user out everywhere. Returns how many sessions were deleted."""
    result = await db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    return result.rowcount


async def revoke_sessions_made_by(user_id: int, provider: str) -> int:
    """End this account's sessions that `provider`'s sign-in made, and no other:
    a provider saying a person signed out there speaks for the sessions it
    started, never for one a password, a passkey or another service made
    (`signed_in_with`). Returns how many were deleted."""
    result = await db.execute(
        "DELETE FROM sessions WHERE user_id = ? AND signed_in_with = ?", (user_id, provider))
    return result.rowcount


async def revoke_provider_session(provider: str, provider_sid: str, *,
                                  user_id: int | None) -> int:
    """End the sessions ONE provider session made (`provider_sid`, spelled by
    `oidc.provider_session_id`), and nothing else; how many ended.

    `user_id`, where the provider also named the account, narrows it to that
    account's — and only then is there a fallback: when no session here holds
    that sid, the account's sessions this provider made that hold NO sid (made
    before the column, or from an ID token that named none) end instead, since
    any of them may be the one the provider means. Never a session holding a
    DIFFERENT sid — that is the same person signed in elsewhere, which the
    provider did not end — and never one a password, a passkey or another
    service made (`signed_in_with`). Without `user_id` there is no account to
    fall back within, so a sid nothing holds ends nothing. One transaction, so
    the fallback is decided against the same rows it deletes."""
    def _work(conn: db.Connection) -> int:
        if user_id is None:
            return conn.execute(
                "DELETE FROM sessions WHERE provider_sid = ? AND signed_in_with = ?",
                (provider_sid, provider)).rowcount
        ended = conn.execute(
            "DELETE FROM sessions WHERE provider_sid = ? AND signed_in_with = ? "
            "AND user_id = ?", (provider_sid, provider, user_id)).rowcount
        if ended:
            return ended
        return conn.execute(
            "DELETE FROM sessions WHERE user_id = ? AND signed_in_with = ? "
            "AND provider_sid IS NULL", (user_id, provider)).rowcount

    return await db.transaction(_work)


async def sweep_expired_sessions(now: int | None = None) -> int:
    """Delete rows dead on either clock. Run periodically from the heartbeat loop
    in app/main.py, since nothing else would ever remove them."""
    ts = db.now() if now is None else now
    result = await db.execute(
        "DELETE FROM sessions WHERE expires_at <= ? OR absolute_expires_at <= ?", (ts, ts),
    )
    return result.rowcount
