"""A service that has stopped listing a title, recorded rather than acted on.

A DELTA READ CANNOT SEE A REMOVAL. Simkl says so outright: `date_from` returns
what changed, and a title that is gone does not change — it simply stops being
mentioned. The prescribed detection is to re-read the library with
`extended=simkl_ids_only`, a payload of nothing but ids, and diff it against what
is held locally.

WHAT IS PRESCRIBED NEXT IS DELETING THE LOCAL ROWS, AND THIS APP DOES NOT DO IT.
The two mistakes are not symmetrical. Watch history is not re-derivable from
anything here — no other record of it exists — so a wrong deletion is permanent,
silent, and discovered long after the read that caused it. A wrong MARK is
visible on the row, costs nothing, and is undone by the next read that names the
title. Given a diff that can be wrong for reasons outside this app's control (a
sync hiccup, a re-catalogued title, a bucket that failed in a way the partial-read
logic did not catch), recording the service's statement is the only version of
this that a viewer can recover from.

SO NOTHING HERE DELETES ANYTHING. The mark rides on the viewer's own list, rolls
forward month to month, clears itself when the service names the title again, and
is removed for good only by the viewer purging the row.
"""
from __future__ import annotations

import logging

from .. import db
from ..providers.base import ItemKey
from . import store

logger = logging.getLogger(__name__)


# EVERY ID A SERVICE'S LISTING HAS EVER NAMED, per account — what makes "no longer
# lists" a claim about something that WAS listed. A row carries a service's id
# whenever anything supplied one, and the calendar supplies them for titles the
# viewer never put in that library at all: MEASURED on the owner's account, Line
# of Fire and TRINITY (added from the calendar, Simkl ids from its listings, Simkl
# holding nothing for either) were both marked "dropped", and the mark's own
# tooltip says to remove the row — which is what happened to TRINITY. So a title
# is marked only once its id has been seen in a listing and has since gone.
#
# THE SET ONLY GROWS: a title removed stays remembered as once held, which is
# what keeps its mark; one put back is cleared by clear_named.
#
# IT IS A TABLE, `distrakt_listed_ids`, AND NOT A CACHE ROW, which it once was.
# The response cache evicts its least recently stored row first when it is over
# its size cap, and this set is rewritten only when a removal is announced — so
# it was exactly the row an eviction would take, and losing it silently cost the
# next real removal its mark.
async def _ever_listed(user_id: int, name: str) -> set[int]:
    rows = await db.fetch_all(
        "SELECT service_id FROM distrakt_listed_ids WHERE user_id = ? AND source = ?",
        (int(user_id), name))
    return {int(row["service_id"]) for row in rows}


async def _remember_listed(user_id: int, name: str, service_ids) -> None:
    """Add ids a listing named to what every listing has named. Only the new ones
    are written, so an unchanged library costs no writes."""
    if not service_ids:
        return
    await db.executemany(
        "INSERT OR IGNORE INTO distrakt_listed_ids (user_id, source, service_id) "
        "VALUES (?, ?, ?)",
        [(int(user_id), name, int(service_id)) for service_id in sorted(service_ids)])


def _held_by_us(records: list[dict], source: str) -> dict[int, list[ItemKey]]:
    """{that service's id: the identities holding it} across the viewer's list.

    KEYED ON THE SERVICE'S OWN ID because that is the only thing the ids-only
    payload carries. It names no shared id space, so the identity waterfall has
    nothing to run on and a match has to be made on the one id both sides have.
    A row that does not carry this service's id was never listed there and cannot
    be missing from it.
    """
    out: dict[int, list[ItemKey]] = {}
    for record in records or []:
        raw = (record.get("ids") or {}).get(source)
        if raw in (None, ""):
            continue
        try:
            out.setdefault(int(raw), []).append(store.record_key(record))
        except (TypeError, ValueError):
            continue
    return out


def _may_believe(ours: dict, held: dict) -> bool:
    """Whether a library listing may be believed about what is ABSENT from it.

    THE SAME SHAPE AS THE FLOOR UNDER A HISTORY PASS'S REMOVALS
    (history_passes' sink, `retire_absent`), AND DELIBERATELY SO. What
    makes a listing obviously wrong is not how many titles it names but that it
    names NOT ONE of the titles this viewer is known to hold there — a read like
    that has demonstrated nothing about the library it claims to describe, and
    believing it would mark an entire tracker as gone from a single answer.

    The failure it guards against is milder here than there, because nothing is
    deleted: the cost is a page covered in marks that are all wrong, which is
    useless and alarming rather than destructive. It is still worth refusing.

    A viewer who genuinely holds nothing at the service reaches this too, and
    keeps their rows unmarked until they add one thing back. That is a wrong
    answer they caused and can see.
    """
    return bool(held) and bool(set(ours) & set(held))


async def clear_named(user_id: int, source, keys) -> int:
    """Drop `source`'s mark from every identity in `keys`. Returns rows changed.

    THE CHEAP HALF, AND THE ONE THAT MUST RUN CONSTANTLY. A title a library read
    NAMED is one the service holds — that is the whole proof, it costs nothing
    because the read happened anyway, and it is true of a bounded delta read as
    much as a full one.

    IT IS SEPARATE FROM `check` BECAUSE THE TRIGGERS ARE OPPOSITE, and collapsing
    them is precisely the bug this was written to fix. Marking is expensive and
    waits for the service to announce a removal. Clearing was originally done
    inside that same pass — so a title PUT BACK stayed marked for ever, because
    re-adding moves the watched stamp and never `removed_from_list`, and the
    check that would have cleared it never ran again. Measured live, by removing
    a title and restoring it.

    ONLY ROWS THAT ACTUALLY CARRY THE MARK ARE WRITTEN. A library read names
    hundreds of titles and almost none of them are marked, so the marked set is
    read first and the write is skipped entirely when it is empty — which on
    every ordinary pass it is.
    """
    name = str(source)
    wanted = {str(key) for key in keys or ()}
    if not wanted:
        return 0
    marked = [record for record in await store.user_records(user_id)
              if name in (record.get("missing_sources") or [])]
    changed = 0
    for record in marked:
        key = store.record_key(record)
        if str(key) not in wanted:
            continue
        remaining = [held for held in (record.get("missing_sources") or [])
                     if held != name]
        changed += await store.set_missing_sources(user_id, key, remaining)
    if changed:
        logger.info("distrakt removals: %s lists %d previously-missing title(s) "
                    "again; %d row(s) cleared", name, len(marked), changed)
    return changed


async def listed(user_id: int, source, held, *, whole: bool) -> int:
    """What one service's library lists — `held`, its own ids for the titles —
    recorded against the viewer's rows. Returns how many rows changed.

    A LISTING OF PART OF THE LIBRARY (`whole` False: a delta read, a library read
    of only the lists that hold watches) only CLEARS: a title it names is one the
    service holds, and a title it does not name says nothing (`clear_named`).

    A LISTING OF THE WHOLE LIBRARY ALSO MARKS — the ids-only listing a history
    pass reads when the service says something left a list (app/providers/
    simkl/history.py), which is the one read that can say a title is gone. A
    listing that could not be read whole raises before it gets here, because
    every title in an unread bucket would be absent from it, and absence is the
    entire signal."""
    name = str(source)
    ids: set[int] = set()
    for own in held or ():
        try:
            ids.add(int(own))
        except (TypeError, ValueError):
            continue
    records = await store.user_records(user_id)
    if not whole:
        named = [key for service_id, keys in _held_by_us(records, name).items()
                 if service_id in ids for key in keys]
        return await clear_named(user_id, name, named)
    return await _check(user_id, name, ids, records)


async def _check(user_id: int, name: str, held: set[int], records: list[dict]) -> int:
    """Record what a whole-library listing no longer holds, and clear what it
    does. Returns how many rows changed."""
    ours = _held_by_us(records, name)
    if not ours:
        return 0
    if not _may_believe(ours, held):
        logger.error(
            "distrakt removals: refusing to mark %s's titles missing — its "
            "library listing named none of the %d title(s) this viewer holds "
            "there. Nothing is marked and the next pass asks again.",
            name, len(ours))
        return 0

    # WHAT THIS LISTING ADDS TO EVERYTHING EARLIER ONES NAMED, kept before any
    # row is judged. A title is gone only if an earlier listing named it and this
    # one does not; a title no listing ever named was never held there, and a mark
    # on it is cleared (see _ever_listed).
    listed_before = await _ever_listed(user_id, name)
    await _remember_listed(user_id, name, set(held) - listed_before)

    # WHAT EACH IDENTITY CURRENTLY SAYS, so a service being added to or removed
    # from the list leaves the OTHER service's answer untouched. A row marked
    # missing at Simkl and still held at Trakt has to keep saying both.
    current: dict[str, set[str]] = {}
    for record in records:
        current.setdefault(str(store.record_key(record)),
                           set(record.get("missing_sources") or []))
    # A PASS THAT MARKS MOST OF A TRACKER IS SAID OUT LOUD, EVEN WHEN IT IS
    # BELIEVED. `_may_believe` refuses a listing that names NOT ONE of the
    # viewer's titles; it cannot refuse one that names a few, and it should not
    # try — a threshold high enough to catch a broken read would refuse a viewer
    # who genuinely cleared out their library, and refuse it again on every pass,
    # which is a worse failure than the marks it prevents.
    # SO THIS REPORTS RATHER THAN REFUSES. A real removal of two thirds of a
    # tracker in one pass is rare enough to be worth a line in the log; a bucket
    # nobody asked about is not rare at all, and left the operator with a page of
    # wrong marks and nothing to read. That is exactly how `plantowatch` went
    # unnoticed — see simkl/sync.py's LIBRARY_STATUSES.
    missing_now = sum(len(keys) for ident, keys in ours.items()
                      if ident not in held and ident in listed_before)
    total = sum(len(keys) for keys in ours.values())
    if total and missing_now * 2 > total:
        logger.warning(
            "distrakt removals: %s's listing names only %d of the %d title(s) this "
            "viewer holds there, so %d row(s) are about to be marked missing. That "
            "is believable if they really were removed, and otherwise means this "
            "listing is not covering every bucket the library keeps.",
            name, total - missing_now, total, missing_now)

    changed = 0
    for service_id, keys in ours.items():
        gone = service_id not in held and service_id in listed_before
        for key in keys:
            was = current.get(str(key), set())
            now = (was | {name}) if gone else (was - {name})
            if now == was:
                continue
            changed += await store.set_missing_sources(user_id, key, now)
            current[str(key)] = now
    if changed:
        logger.info("distrakt removals: %s no longer lists %d of %d title(s) this "
                    "viewer holds there; %d row(s) updated",
                    name, sum(1 for i in ours if i not in held and i in listed_before),
                    len(ours), changed)
    return changed
