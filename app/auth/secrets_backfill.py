"""Convert already-stored plaintext secrets to their sealed form in place.

When at-rest encryption is turned on for an instance that has been running without
it, the credentials, the per-user tokens and any sign-in in flight are sitting in
the clear. This walks every column sealed_stores.STORES declares once and
re-writes every not-yet-sealed value as `enc:v1:` ciphertext under the configured
key, leaving the rest of the app — which reads through seal()/open_() either way —
untouched.

Two properties matter and are both load-bearing:
  - Idempotent. An already-sealed value (it starts with the `enc:v1:` prefix) is
    skipped, so a second run touches nothing and re-running after a partial failure
    just finishes the job. It is also the same routine the "encrypt now" opt-in in
    Settings runs, so there is one conversion path, not two.
  - Never destructive. It only ever turns plaintext INTO ciphertext; it never
    decrypts, blanks, or rewrites a value that is already sealed (including one
    sealed under a different key — moving a value between keys is the rotation's
    job, key_rotation.py). With no key configured it is a no-op, because sealing
    without a key would only rewrite plaintext as plaintext.

The whole walk is written in one transaction, so a crash midway leaves every row
either its original plaintext or fully sealed, never half-encrypted; and it writes
by compare-and-swap (sealed_stores.write), so a value rewritten meanwhile is left
as its writer left it.
"""
from __future__ import annotations

import logging

from .. import db, secrets_box
from . import sealed_stores

logger = logging.getLogger(__name__)


def _needs_sealing(value: str | None) -> bool:
    """A stored value that should be converted: present, and not already sealed.

    NULL means the column holds no token, and an `enc:v1:`-prefixed value is
    already sealed (possibly under another key) — neither is touched."""
    return value is not None and not value.startswith(secrets_box.PREFIX)


async def unsealed_present() -> bool:
    """Whether at least one declared sealed column holds a genuinely plaintext
    value right now — checked against the rows themselves, not against whether a
    key happens to be configured.

    Those two questions are not the same: a key can be set without every row
    being sealed under it yet (the backfill runs on confirmation, not the
    instant a key appears), and a row written while the key was absent stays
    plaintext until something seals it — including a row that OVERWRITES a
    previously-sealed one via a write path with no guard of its own. This is
    the shared check behind the startup warning and the Settings panel's
    "still needs sealing" state; both want the same real answer.
    """
    like_prefix = secrets_box.PREFIX + "%"
    for store in sealed_stores.STORES:
        for column in store.columns:
            if await db.fetch_value(
                    f"SELECT 1 FROM {store.table} WHERE {column} IS NOT NULL "
                    f"AND {column} NOT LIKE ? LIMIT 1", (like_prefix,)):
                return True
    return False


def _plan(conn: db.Connection) -> list[sealed_stores.Change]:
    """Every plaintext value, sealed — decided before the write lock."""
    return [sealed_stores.Change(value, secrets_box.seal(value.stored))
            for value in sealed_stores.read(conn) if _needs_sealing(value.stored)]


async def seal_plaintext_in_place() -> dict[str, int]:
    """Seal every plaintext value of every declared column under the configured key.

    Returns how many rows of each declared table were converted. A no-op — and an
    all-zero count — when no key is configured or everything is already sealed, so
    it is safe to call unconditionally and safe to call again.
    """
    if not secrets_box.is_enabled():
        # No key: sealing is a pass-through, so there is nothing to convert. Return
        # rather than rewrite every row with an identical plaintext value.
        return sealed_stores.rows_by_table(())

    def _work(conn: db.Connection, changes: list[sealed_stores.Change]) -> dict[str, int]:
        sealed_stores.write(conn, changes)
        return sealed_stores.rows_by_table(change.value for change in changes)

    result = await db.transaction(_work, prepare=_plan)
    if any(result.values()):
        logger.info("Sealed stored secrets at rest: %s.", sealed_stores.summary(result))
    return result
