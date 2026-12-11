"""Where this app keeps values sealed by app/secrets_box — the ONE list — and the
one way a pass over them writes.

THREE PASSES WALK THE SAME COLUMNS: the seal-in-place backfill (plaintext ->
sealed, secrets_backfill.py), the key rotation's re-seal (a previous key ->
the current one, key_rotation.py) and the lost-key reset (unopenable -> cleared,
encryption_flow.destructive_reset). Each used to name its own tables, and when
migration 49 added `linked_identities.session_token` none of them learned it. So
every pass reads `STORES`, and tests/encryption/test_sealed_stores.py runs the
code that seals and fails on a sealed value in any column this list does not
name, and on a module calling `secrets_box.seal` that it does not know about.

NOT HERE, ON PURPOSE:
  - the key-health canary (app_meta `encryption_canary`), which belongs to
    encryption_flow.py and which each pass treats in its own way — the backfill
    never writes it, the reset re-seals it, the rotation rotates it;
  - a Trakt device pairing waiting to be approved (settings_routes.py), sealed
    inside a compressed response-cache entry that lives at most ten minutes. A
    pass does not open the cache; an entry no configured key opens is forgotten
    by the code that reads it, and the administrator starts pairing again.

A PASS DECIDES BEFORE IT WRITES AND WRITES BY COMPARE-AND-SWAP. `read` and the
pass's deciding run before the write lock (`db.transaction`'s `prepare`), and
`write` changes a value only where the row still holds exactly what was read —
one set-based statement per column, so the lock is held for a fixed number of
statements however many rows there are (CLAUDE.md's write-transaction rule). A
row rewritten meanwhile (a re-link sealing a fresh token) is left as its writer
left it, and two passes running at once cannot undo each other: Fernet tokens
are never equal twice, so the second finds nothing it read still there.
"""
from __future__ import annotations

import enum
import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from .. import db


class Clear(enum.Enum):
    """How the lost-key reset clears a value no configured key opens."""
    # An unset app secret is the absence of its row (config.write_settings).
    DELETE_ROW = "delete_row"
    # The row stays — an identity keeps its link and fails open to "re-link", a
    # handshake simply fails its callback — and the column goes NULL.
    NULL = "null"


@dataclass(frozen=True)
class Store:
    """A table holding sealed values: the column naming a row, the sealed
    columns, and what the lost-key reset does to one it cannot open."""
    table: str
    key: str
    columns: tuple[str, ...]
    clear: Clear


STORES: tuple[Store, ...] = (
    # The operator's credentials (config.SECRET_FIELDS).
    Store("app_secrets", "name", ("value",), Clear.DELETE_ROW),
    # Each account's tokens at a linked service; session_token is TMDB's v3
    # session, NULL until a link needs one (migration 49); id_token is an OIDC
    # provider's last ID token, kept only while signing out there too is on
    # (migration 54, app/auth/oidc_routes.py).
    Store("linked_identities", "id",
          ("access_token", "refresh_token", "session_token", "id_token"), Clear.NULL),
    # The identity provider's refresh token for the sign-in that made a session
    # (migration 55, app/auth/oidc_recheck.py). Cleared, the session is simply
    # not checked any more.
    Store("sessions", "id", ("refresh_token",), Clear.NULL),
    # A sign-in in flight: its PKCE verifier, or TMDB's request token
    # (handshakes.hold_on_handshake). Lives ten minutes, but a start that
    # rotates the key while a sign-in is out would otherwise strand it under a
    # key about to be removed, so it is re-sealed like the rest.
    Store("auth_handshakes", "id", ("pkce_verifier",), Clear.NULL),
)


@dataclass(frozen=True)
class Value:
    """One stored value of a declared column, as read."""
    store: Store
    column: str
    key: object
    stored: str

    @property
    def place(self) -> str:
        """`table.column` — how a count names where values are. Never the value."""
        return f"{self.store.table}.{self.column}"


@dataclass(frozen=True)
class Change:
    """Make `value` read `new` (None: NULL), only if it still reads as it did."""
    value: Value
    new: str | None


def read(conn: db.Connection) -> list[Value]:
    """Every non-NULL value of every declared column, in declaration order."""
    found: list[Value] = []
    for store in STORES:
        for column in store.columns:
            rows = conn.execute(
                f"SELECT {store.key} AS k, {column} AS v FROM {store.table} "
                f"WHERE {column} IS NOT NULL").fetchall()
            found.extend(Value(store, column, row["k"], row["v"]) for row in rows)
    return found


def write(conn: db.Connection, changes: Iterable[Change]) -> int:
    """Apply `changes` inside the caller's transaction, each only where its row
    still holds the value read; returns how many were applied. One UPDATE per
    column, whatever the count."""
    by_column: dict[tuple[Store, str], list[list]] = {}
    for change in changes:
        value = change.value
        by_column.setdefault((value.store, value.column), []).append(
            [value.key, value.stored, change.new])
    applied = 0
    for (store, column), rows in by_column.items():
        applied += conn.execute(
            f"UPDATE {store.table} SET {column} = json_extract(j.value, '$[2]') "
            "FROM json_each(?) AS j "
            f"WHERE {store.table}.{store.key} = json_extract(j.value, '$[0]') "
            f"AND {store.table}.{column} = json_extract(j.value, '$[1]')",
            (json.dumps(rows),)).rowcount
    return applied


def delete_rows(conn: db.Connection, values: Iterable[Value]) -> int:
    """Delete the rows `values` were read from, each only where the value still
    reads as it did; returns how many went. One DELETE per column."""
    by_column: dict[tuple[Store, str], list[list]] = {}
    for value in values:
        by_column.setdefault((value.store, value.column), []).append(
            [value.key, value.stored])
    deleted = 0
    for (store, column), rows in by_column.items():
        deleted += conn.execute(
            f"DELETE FROM {store.table} WHERE EXISTS (SELECT 1 FROM json_each(?) AS j "
            f"WHERE {store.table}.{store.key} = json_extract(j.value, '$[0]') "
            f"AND {store.table}.{column} = json_extract(j.value, '$[1]'))",
            (json.dumps(rows),)).rowcount
    return deleted


def rows_by_table(values: Iterable[Value]) -> dict[str, int]:
    """How many ROWS of each declared table `values` fall in, every table named —
    the count a pass reports, since an identity whose two tokens were both sealed
    is one identity."""
    touched = Counter(table for table, _key in {(v.store.table, v.key) for v in values})
    return {store.table: touched[store.table] for store in STORES}


def summary(counts: dict[str, int]) -> str:
    """`counts` (by table, or by `table.column`) as one line for a log: the
    non-zero ones, `name ×n`, or "none"."""
    return ", ".join(f"{name} ×{count}" for name, count in counts.items() if count) or "none"


def places(values: Iterable[Value]) -> Counter[str]:
    """How many of `values` sit in each `table.column`."""
    return Counter(value.place for value in values)
