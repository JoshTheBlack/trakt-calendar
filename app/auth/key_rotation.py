"""Rotating ENCRYPTION_KEY: moving every sealed value from the keys being retired
(ENCRYPTION_KEY_PREVIOUS) to the current one, and telling the operator when the
old keys are no longer needed.

THE OPERATOR'S STEPS ARE THREE, and only the middle one is this module's: put the
new key in ENCRYPTION_KEY and the old one in ENCRYPTION_KEY_PREVIOUS and restart;
the re-seal pass runs at that start; once the count of values needing a previous
key reads 0, remove ENCRYPTION_KEY_PREVIOUS and restart again. While both are set
every value opens (app/secrets_box.py's MultiFernet) and every new value is sealed
under the new key, so nothing waits on the pass and nothing is gated.

THE PASS RUNS AT STARTUP, whenever a previous key is configured and the canary
opens (`reseal_at_startup`, from app/main.py's lifespan). Setting the variable
is the operator's consent, so a button would be one more step to forget, and a
start is when the keys change anyway. It is:
  - IDEMPOTENT: a value the current key already opens is not rewritten, so a
    second start writes nothing;
  - ATOMIC: one transaction, decided before the lock and written by
    compare-and-swap (sealed_stores.write) — an interrupted pass leaves every
    value as it was, and the next start does the whole job;
  - SAFE TWICE AT ONCE: the web process runs one lifespan (Hypercorn's default is
    one worker, and the read pool's workers run no lifespan), but two processes
    starting together would still do no harm — each writes only where a value
    still reads as it read it, and a re-sealed value never reads the same again;
  - NEVER DESTRUCTIVE: a value NO configured key opens is left byte for byte as it
    is, counted by `table.column` and reported, and everything else is re-sealed
    regardless. An older key found later and added to ENCRYPTION_KEY_PREVIOUS
    recovers it at the next start, because nothing ever touched it.

"ENCRYPTION_KEY_PREVIOUS CAN BE REMOVED" depends on one count alone: values a
previous key opens and the current one does not (`Census.needs_previous`). The
values no key opens are no reason to keep a previous key — none of the configured
ones opens them either — and are reported apart.

NO KEY OR VALUE IS EVER LOGGED OR SHOWN: counts, and where they are.
"""
from __future__ import annotations

import logging
import traceback
from collections import Counter
from dataclasses import dataclass, field

from .. import db, secrets_box
from . import encryption_flow, sealed_stores

logger = logging.getLogger(__name__)

# How the canary is named in a count, beside the `table.column` of the stores.
CANARY_PLACE = f"app_meta.{encryption_flow.CANARY_KEY}"


@dataclass(frozen=True)
class Census:
    """Where the sealed values stand against the configured keys, by
    `table.column` (the canary as CANARY_PLACE)."""
    needs_previous: Counter[str] = field(default_factory=Counter)
    no_key_opens: Counter[str] = field(default_factory=Counter)

    @property
    def needing_previous(self) -> int:
        return sum(self.needs_previous.values())

    @property
    def opened_by_none(self) -> int:
        return sum(self.no_key_opens.values())


@dataclass(frozen=True)
class _Planned:
    """A pass's decision: what to rewrite, and what no key opens."""
    changes: list[sealed_stores.Change]
    canary: tuple[str, str] | None  # (as stored, resealed) when it needs it
    no_key_opens: Counter[str]


def _canary(conn: db.Connection) -> str | None:
    row = conn.execute("SELECT value FROM app_meta WHERE key = ?",
                       (encryption_flow.CANARY_KEY,)).fetchone()
    return row["value"] if row else None


def census_of(conn: db.Connection) -> Census:
    """The census, read on `conn`."""
    needs: Counter[str] = Counter()
    none_opens: Counter[str] = Counter()
    found = [(value.place, value.stored) for value in sealed_stores.read(conn)]
    if (canary := _canary(conn)) is not None:
        found.append((CANARY_PLACE, canary))
    for place, stored in found:
        standing = secrets_box.standing(stored)
        if standing is secrets_box.Standing.PREVIOUS:
            needs[place] += 1
        elif standing is secrets_box.Standing.NO_KEY_OPENS:
            none_opens[place] += 1
    return Census(needs, none_opens)


async def census() -> Census:
    """Where the sealed values stand now. With no key configured nothing can be
    told, and the census is empty — the key-missing state says what matters."""
    if not secrets_box.is_enabled():
        return Census()
    return await db.run(census_of)


def _plan(conn: db.Connection) -> _Planned:
    """Every value a previous key opens, resealed under the current one; every
    value nothing opens, counted and left out. Decided before the write lock."""
    changes: list[sealed_stores.Change] = []
    none_opens: Counter[str] = Counter()
    for value in sealed_stores.read(conn):
        standing = secrets_box.standing(value.stored)
        if standing is secrets_box.Standing.PREVIOUS:
            changes.append(sealed_stores.Change(value, secrets_box.resealed(value.stored)))
        elif standing is secrets_box.Standing.NO_KEY_OPENS:
            none_opens[value.place] += 1
    canary = _canary(conn)
    canary_change = None
    if secrets_box.standing(canary) is secrets_box.Standing.PREVIOUS:
        canary_change = (canary, secrets_box.resealed(canary))
    return _Planned(changes, canary_change, none_opens)


def _write(conn: db.Connection, planned: _Planned) -> int:
    """`planned`'s rewrites, each only where the value still reads as it was read;
    how many were written."""
    written = sealed_stores.write(conn, planned.changes)
    if planned.canary is not None:
        was, now = planned.canary
        written += conn.execute(
            "UPDATE app_meta SET value = ? WHERE key = ? AND value = ?",
            (now, encryption_flow.CANARY_KEY, was)).rowcount
    return written


async def reseal() -> int:
    """Re-seal under the current key every value a previous key sealed, the canary
    included; returns how many were rewritten. Writes nothing when no rotation is
    configured."""
    if not secrets_box.rotating():
        return 0
    return await db.transaction(_write, prepare=_plan)


def _values(count: int) -> str:
    return f"{count} sealed value{'' if count == 1 else 's'}"


def status_lines(standing: Census) -> list[tuple[int, str]]:
    """What the operator is told about a rotation, as (log level, sentence) —
    the startup log's lines; the encryption panel draws the same counts."""
    lines: list[tuple[int, str]] = []
    previous = secrets_box.PREVIOUS_ENV_VAR
    if standing.needing_previous:
        lines.append((logging.WARNING, (
            f"Key rotation: {_values(standing.needing_previous)} still need{'s' if standing.needing_previous == 1 else ''} {previous} "
            f"({sealed_stores.summary(standing.needs_previous)}). Keep it set; the next "
            "start re-seals them.")))
    elif secrets_box.rotating():
        lines.append((logging.INFO, (
            f"Key rotation: nothing sealed still needs {previous}; it can be removed "
            "— keep the old key somewhere outside the app while "
            "any backup made before the rotation is kept.")))
    if standing.opened_by_none:
        lines.append((logging.WARNING, (
            f"{_values(standing.opened_by_none)} open{'s' if standing.opened_by_none == 1 else ''} under no configured key "
            f"({sealed_stores.summary(standing.no_key_opens)}); left untouched. If an older "
            f"key turns up, add it to {previous} and restart.")))
    return lines


async def reseal_at_startup() -> None:
    """The startup half: when a previous key is configured and the canary opens,
    re-seal, then log where things stand.

    NEVER RAISES, WHATEVER GOES WRONG — a database error, a bug, a value nobody
    expected. A start in the middle of a rotation must not be one the app fails:
    the pass is one transaction, so a failure has written nothing, every value
    still opens under the configured keys, the app runs on both, and the next
    start tries again — which the census on the encryption panel shows. Broad on
    purpose, around one call whose every failure means the same thing.

    THE TRACEBACK IS LOGGED REDACTED (`secrets_box.redacted`), with no exc_info
    for the formatter to print again unredacted: an unforeseen failure's chain of
    messages is text this app did not write, and it must not carry a key out into
    the log. Ciphertext in it is harmless."""
    if not secrets_box.rotating() or encryption_flow.health() != encryption_flow.HEALTHY:
        return
    try:
        written = await reseal()
        standing = await census()
    except Exception as exc:  # noqa: BLE001 — see the docstring
        trace = "".join(traceback.format_exception(exc))
        logger.error("Key rotation: the re-seal pass failed; nothing was changed. It runs "
                     "again at the next start.\n%s", secrets_box.redacted(trace))
        return
    if written:
        logger.info("Key rotation: re-sealed %d value(s) under %s.",
                    written, secrets_box.ENV_VAR)
    for level, line in status_lines(standing):
        logger.log(level, line)
