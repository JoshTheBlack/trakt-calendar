"""Keeping each viewer's stored watch history current: which pass each of their
history sources is owed, one at a time, at most hourly, started by their own
visits and never by a timer.

WHAT A PASS IS, IS THE PORT'S; WHICH PASS AND WHEN IS THIS MODULE'S. A source
whose history the app keeps a copy of (providers.remote_history — a linked
service whose port declares a remote pass) is read by its port's own pass
(base.HistoryPassPort), which knows its service's calls, pages and quota and
writes through a SINK (`_Sink`) made here for that one pass. This module decides
the mode from what it holds (watch_sweeps, one row per viewer and source):

  no row, or a first read not finished  -> FIRST, behind the page, never waited
                                           for; it resumes where it was cut short
  finished, and its hour is up (or the  -> NEWS, which a tracker page waits for
  viewer pressed Refresh)                  so its counts draw fresh
  the viewer pressed "Re-read my whole  -> WHOLE, behind the page
  history"

ONE PASS AT A TIME PER VIEWER AND SOURCE (`_running`). A second visit while one
runs JOINS it — a tracker page waits for a running NEWS pass rather than starting
another — and never waits for a FIRST or WHOLE one, which take minutes; until a
FIRST pass finishes, that source is NOT YET READ (`first_reads`): the tracker
counts nothing of it, and decides nothing while one runs. The plays' own writer relies on this: it decides what to write OUTSIDE
the writer queue and takes no turn when nothing would change
(app/metadata/plays.py's `_write_turn`), which is sound only while nothing else
writes the same viewer's plays from the same source in between. The writes no
pass makes — the app's own plays, marked, undone and deleted here — hold the
same rule through a writer lock of their own (`writing`).

AT MOST HOURLY, AND NEVER WITHOUT A VISIT (the owner's cadence, and Simkl's rule
that no client polls on a timer nobody's visit started). `watch_sweeps.passed_at`
is the hourly clock; an in-process note per viewer (`_quiet_until`) lets a page
load that owes nothing ask nothing of the database, and is only a shortcut — a
restart forgets it and the next visit reads the rows. A pass that failed is not
asked again for `RETRY_SECONDS`, so a service that is down is not asked on every
page.

WHAT A PASS WRITES IS NEWS OR HISTORY BY ITS MODE (watch_plays.fresh): a NEWS
pass's new plays and dates moved later are news the tracker has not acted on; a
WHOLE re-read's are history. A FIRST read is history too, EXCEPT what the
tracker's old record had not yet handed it: plays dated on or after the day its
old cursor reached (`watch_sweeps.handed_until`, carried there by migration 53
from the old record's per-source cursor) were never seen by the tracker, and
are news. So a play made between the upgrade and the first read finishing still
raises its question.

A NEW SERVICE ACCOUNT IS NOT READ OVER AN OLD ONE. A row records the account it
read (the linked identity's own id, and what it was called); a viewer who links
a different account at a service is asked before that account's history
replaces the other (`changed_accounts`, the tracker's Replace question), and
nothing is read from it until they answer — no pass, no title re-read, and no
other reach the tracker makes through that source (`withheld`).

FORGETTING A SOURCE'S HISTORY HOLDS THE SOURCE (`forgetting`): any pass running
is stopped and waited out, and none starts until the delete is done, because a
pass writing plays while they are being deleted would leave half of a history
nobody asked for. Unlinking stops a running pass too (`stop`) — the link is
withdrawn, and a pass holding the token in memory would otherwise read on.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from typing import Any, NamedTuple

from . import removals
from .. import after_response, auth, db, http_pool, logging_setup, providers
from ..auth import viewer
from ..metadata import plays as stored_plays
from ..perftrace import span
from ..providers.base import HistoryPlay, PassMode, SourceUnavailable

logger = logging.getLogger(__name__)

# How long a NEWS pass stands: a page loaded within the hour of the last one asks
# nothing. Plays may be up to this stale unless the viewer presses Refresh.
HOUR = 3_600

# How long a pass that failed waits before a page may start it again.
RETRY_SECONDS = 300


class Sweep(NamedTuple):
    """A viewer's row for one source: the service account read, when its first
    read finished (None while it runs), when the last pass ran, what the port
    keeps between passes — which nothing here reads — what the account was
    called when it was last read (None where it had no name), and the instant a
    first read's plays are news from (None: all of it history; the module
    docstring)."""
    account_id: str
    completed_at: int | None
    passed_at: int | None
    kept: dict | None
    account_label: str | None = None
    handed_until: int | None = None


async def sweeps(user_id: int) -> dict[str, Sweep]:
    """Every row of `user_id`'s, by source."""
    rows = await db.fetch_all(
        "SELECT source, account_id, account_label, completed_at, passed_at, port_json, "
        "handed_until FROM watch_sweeps WHERE user_id = ?", (user_id,))
    return {str(row["source"]): Sweep(str(row["account_id"]), row["completed_at"],
                                      row["passed_at"], _kept(row["port_json"]),
                                      row["account_label"], row["handed_until"])
            for row in rows}


def _kept(document: str | None) -> dict | None:
    """What a port kept, or None — a document that will not parse reads as kept
    nothing, which costs the port asking again rather than a viewer's history."""
    if not document:
        return None
    try:
        parsed = json.loads(document)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


class Account(NamedTuple):
    """A linked service account: its own id, and what it is called."""
    id: str
    label: str | None


async def _accounts(user_id: int) -> dict[str, Account]:
    """The service account each linked service is, by service."""
    return {str(row["provider"]): Account(str(row["provider_user_id"]),
                                          row["display_name"] or None)
            for row in await auth.list_identities(user_id)}


class Changed(NamedTuple):
    """A source whose stored history is another account's than the one linked
    now: the account read (id, name) and the one linked (id, name)."""
    source: str
    read: Account
    linked: Account


async def changed_accounts(user_id: int) -> list[Changed]:
    """Every source whose stored history was read from a different account at
    the service than the one `user_id` has linked there now, in declared order —
    the tracker asks the viewer about each before anything is read from the new
    account. A source not linked at all is not here: its history is simply an
    unlinked source's."""
    held, accounts = await sweeps(user_id), await _accounts(user_id)
    out = []
    for source in providers.history_sources():
        sweep, account = held.get(source), accounts.get(source)
        if sweep is not None and account is not None and sweep.account_id != account.id:
            out.append(Changed(source, Account(sweep.account_id, sweep.account_label), account))
    return out


async def withheld(user_id: int) -> frozenset[str]:
    """The sources nothing may be asked of for `user_id` until they answer the
    question `changed_accounts` raises: linked, but to another account than the
    one their history was read from. Every reach the tracker makes into a
    service's record of the viewer asks this (watch_history.tracker_ports), so
    linking a different account calls nothing until the viewer has chosen."""
    return frozenset(changed.source for changed in await changed_accounts(user_id))


# ---------------------------------------------------------------------------
# where a pass writes
# ---------------------------------------------------------------------------

class _Sink:
    """base.HistorySink for ONE pass of one viewer's one source — every write is
    news or history by the pass's mode (the module docstring), never by the port."""

    def __init__(self, user_id: int, source: str, mode: PassMode, handed_until: int | None):
        self.user_id, self.source, self.mode = user_id, source, mode
        self.handed_until = handed_until
        self.written = stored_plays.Written()

    @property
    def news(self) -> bool:
        return self.mode is PassMode.NEWS

    async def upsert(self, plays: Sequence[HistoryPlay]) -> None:
        if self.mode is PassMode.FIRST and self.handed_until is not None:
            parts: dict[bool, list[HistoryPlay]] = {False: [], True: []}
            for play in plays:
                parts[play.watched_at is not None
                      and play.watched_at >= self.handed_until].append(play)
            for news, part in parts.items():
                self.written += await stored_plays.upsert(self.user_id, self.source, part,
                                                          news=news)
            return
        self.written += await stored_plays.upsert(self.user_id, self.source, plays,
                                                  news=self.news)

    async def replace_titles(self, titles: Mapping[tuple[str, str], Sequence[HistoryPlay]]) -> None:
        if self.mode is PassMode.WHOLE:
            shown = _state().progress.get((self.user_id, self.source))
            if shown is not None:
                shown.storing = True
        self.written += await stored_plays.replace_titles(self.user_id, self.source, titles,
                                                          news=self.news)

    async def retire_absent(self, held: Collection[tuple[str, str]]) -> None:
        """A FLOOR UNDER THE DESTRUCTIVE WRITE, deliberately redundant: a read
        that says it is whole and names NOT ONE of the titles stored is not
        believed. Every one of this source's plays going on the strength of one
        read is the most damaging thing a pass could do — they are not
        re-derivable from anything held here, and the page would go on looking
        healthy beside the other service's — and a read that reported itself
        whole while every call under it was refused has happened before, against
        the tracker's old record of a history, which kept the same floor).
        A viewer who really did empty their history keeps it here until one title
        is watched again, which they can see; the other mistake nobody could."""
        stored = await stored_plays.stored_titles(self.user_id, self.source)
        held = {(str(media), str(own)) for media, own in held}
        if stored and not stored & held:
            logger.error("history pass: refusing to remove %s's %d stored title(s) for user %s "
                         "— a whole read named none of them", self.source, len(stored),
                         self.user_id)
            return
        gone = stored - held
        if gone:
            self.written += await stored_plays.replace_titles(
                self.user_id, self.source, {title: [] for title in sorted(gone)}, news=False)

    async def newest(self) -> int | None:
        return await stored_plays.newest(self.user_id, self.source)

    async def listed(self, held: Collection[str], *, whole: bool) -> None:
        """What the service's LIBRARY lists, by its own ids, handed to the
        tracker's removal marks (app/distrakt/removals.py): a title listed clears
        its mark, and a listing of the whole library marks a title it has stopped
        listing. A pass is the one place that reads a library now, so it is where
        the marks learn what the library holds."""
        await removals.listed(self.user_id, self.source, held, whole=whole)

    async def checkpoint(self, kept: Mapping[str, Any]) -> None:
        await db.execute("UPDATE watch_sweeps SET port_json = ? WHERE user_id = ? AND source = ?",
                         (json.dumps(kept), self.user_id, self.source))

    async def reading(self, *, pages: int, plays: int, oldest: int | None) -> None:
        """How far this pass's read has got, onto its `Progress` — in process, for
        the page's status line, and nothing written."""
        shown = _state().progress.get((self.user_id, self.source))
        if shown is not None and shown.ended is None:
            shown.pages, shown.plays, shown.oldest = pages, plays, oldest


# ---------------------------------------------------------------------------
# one pass
# ---------------------------------------------------------------------------

async def _run(settings, user_id: int, source: str, port, mode: PassMode,
               sweep: Sweep | None, account: Account,
               title: tuple[str, str] | None = None) -> bool:
    """One pass, its row written after it — or, with `title` (media, the
    source's own id), that one title's re-read, which is news like a NEWS pass
    and moves no clock: it says nothing about the rest of the history, so the
    hourly pass is still owed. True when it finished; a source that could not be
    read is logged and False, its row as the pass last confirmed."""
    if sweep is None:
        await db.execute(
            "INSERT INTO watch_sweeps (user_id, source, account_id, account_label) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(user_id, source) DO NOTHING",
            (user_id, source, account.id, account.label))
    sink = _Sink(user_id, source, mode,
                 sweep.handed_until if mode is PassMode.FIRST and sweep is not None else None)
    # Recorded by `_start`, so the answer that started the pass already draws it.
    shown = _state().progress.get((user_id, source)) if title is None else None
    if shown is not None and (shown.mode is not mode or not shown.running):
        shown = None
    kept = sweep.kept if sweep else None
    what = str(mode) if title is None else "title re-read"
    begun = time.monotonic()
    try:
        with http_pool.tally() as sent, span("history.pass", source=source, mode=what):
            if title is None:
                kept = await port.pass_history(settings, sink, kept, mode=mode)
            else:
                kept = await port.reread_title(settings, sink, kept, media=title[0],
                                               own_id=title[1])
    except SourceUnavailable as exc:
        logger.warning("history pass: %s %s for user %s could not finish: %s (sent %s)",
                       source, what, user_id, exc, dict(sent))
        _state().failed[(user_id, source)] = time.time()
        if shown is not None:
            shown.ended = time.time()
        return False
    _state().failed.pop((user_id, source), None)
    if title is None:
        now = db.now()
        completed = now if mode is PassMode.FIRST else sweep.completed_at
        # `handed_until` goes with the first read it split: nothing after it reads it.
        await db.execute(
            "UPDATE watch_sweeps SET account_id = ?, account_label = ?, completed_at = ?, "
            "passed_at = ?, port_json = ?, handed_until = NULL "
            "WHERE user_id = ? AND source = ?",
            (account.id, account.label, completed, now, json.dumps(kept), user_id, source))
    else:
        await sink.checkpoint(kept)
    written = sink.written
    if shown is not None:
        shown.written, shown.finished, shown.ended = written, True, time.time()
    logger.info("history pass: %s %s for user %s in %.1f s — sent %s; %d inserted, %d "
                "rewritten, %d removed, %d fresh", source, what, user_id,
                time.monotonic() - begun, dict(sent), written.inserted, written.updated,
                written.removed, written.fresh)
    return True


# ---------------------------------------------------------------------------
# what is running, and the clock — in process, per event loop
# ---------------------------------------------------------------------------

class _Running(NamedTuple):
    mode: PassMode
    task: asyncio.Task


# How long a finished read's outcome stays on the page's status line.
SHOWN_AFTER_SECONDS = 600


class Progress:
    """One long read — a FIRST or a WHOLE pass — as the page's status line draws
    it while it runs and for a while after (`SHOWN_AFTER_SECONDS`): how far the
    read has got (`_Sink.reading`, which the port calls per page) and, once it has
    ended, whether it finished and what it wrote. In process and per event loop,
    like everything else here: a restart forgets it, and the read it described
    was stopped by the restart anyway."""

    def __init__(self, source: str, mode: PassMode):
        self.source, self.mode = source, mode
        self.started = time.time()
        self.pages = self.plays = 0
        self.oldest: int | None = None
        self.ended: float | None = None
        self.finished = False
        self.written: stored_plays.Written | None = None

        # A WHOLE read has finished reading and is writing what it read — the
        # step after its last page, a while for a large history (`_Sink`).
        self.storing = False

    @property
    def running(self) -> bool:
        return self.ended is None


class _State:
    """Everything in process, for one event loop: the passes running, the
    sources whose last pass failed, each viewer's quiet time, and the visits
    whose check is under way. Every entry leaves when it stops meaning anything
    — a pass when it ends, a failure or a quiet time when its moment passes — so
    a process that runs for weeks holds only what the last hour put here."""

    def __init__(self) -> None:
        self.running: dict[tuple[int, str], _Running] = {}
        self.failed: dict[tuple[int, str], float] = {}
        self.quiet_until: dict[int, float] = {}
        # A viewer whose check is under way — None between a page asking for one
        # and its answer having gone, when the check's task starts.
        self.checking: dict[int, asyncio.Task | None] = {}
        # The (viewer, source) pairs whose history is being deleted: no pass
        # starts for one until the delete is done (`forgetting`).
        self.forgetting: set[tuple[int, str]] = set()
        # Each viewer's long reads, running or lately ended (`Progress`).
        self.progress: dict[tuple[int, str], Progress] = {}
        # The writes of a (viewer, source) that no pass makes, one at a time
        # (`writing`) — present only while one holds or waits.
        self.writers: dict[tuple[int, str], _Writer] = {}

    def prune(self, now: float) -> None:
        for key in [key for key, at in self.failed.items() if at + RETRY_SECONDS <= now]:
            del self.failed[key]
        for user in [user for user, until in self.quiet_until.items() if until <= now]:
            del self.quiet_until[user]
        for key in [key for key, shown in self.progress.items()
                    if shown.ended is not None and shown.ended + SHOWN_AFTER_SECONDS <= now]:
            del self.progress[key]


# LOOP-KEYED, like the transports' pacers and lanes: the suite runs every test on
# a fresh loop, and a task held from a closed one must not be read as running.
_held: tuple[asyncio.AbstractEventLoop, _State] | None = None


def _state() -> _State:
    global _held
    loop = asyncio.get_running_loop()
    if _held is None or _held[0] is not loop:
        _held = (loop, _State())
    return _held[1]


def _start(settings, user_id: int, source: str, port, mode: PassMode,
           sweep: Sweep | None, account: Account,
           title: tuple[str, str] | None = None) -> asyncio.Task:
    state = _state()
    if title is None and mode in (PassMode.FIRST, PassMode.WHOLE):
        state.progress[(user_id, source)] = Progress(source, mode)
    task = asyncio.ensure_future(_run(settings, user_id, source, port, mode, sweep, account,
                                      title))
    state.running[(user_id, source)] = _Running(mode, task)

    def ended(done: asyncio.Task) -> None:
        held = state.running.get((user_id, source))
        if held is not None and held.task is done:
            del state.running[(user_id, source)]
        shown = state.progress.get((user_id, source))
        if shown is not None and shown.ended is None and title is None:
            shown.ended = time.time()
        if not done.cancelled() and done.exception() is not None:
            logger.error("history pass: %s %s for user %s failed", source, mode, user_id,
                         exc_info=done.exception())
            state.failed[(user_id, source)] = time.time()
        # This viewer's next pass of this source is due an hour from now (or a
        # retry's wait, after a failure) — sooner than a quiet time that assumed
        # it would still be running.
        due = time.time() + (HOUR if not state.failed.get((user_id, source)) else RETRY_SECONDS)
        if user_id in state.quiet_until:
            state.quiet_until[user_id] = min(state.quiet_until[user_id], due)

    task.add_done_callback(ended)
    return task


async def _awaited(task: asyncio.Task) -> bool:
    """A pass's task waited for: True when it finished, False when it could not
    read, raised (logged where it ended) or was stopped (`stop`). Only a stop of
    THE PASS reads as False — the waiter's own cancellation still cancels it."""
    try:
        return bool(await asyncio.shield(task))
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if not task.cancelled() or (current is not None and current.cancelling()):
            raise
        return False
    except Exception:  # logged where the pass ended; a waiting page reads the rest
        return False


async def stop(user_id: int, source: str) -> None:
    """Stop the pass running for `user_id`'s `source`, if one is, and wait for it
    to have stopped — the link it reads through has been withdrawn. A first read
    cut here resumes from what it kept, should the same account be linked
    again; a whole re-read cut here changed what its finished turns wrote."""
    running = _state().running.get((user_id, source))
    if running is None:
        return
    running.task.cancel()
    await _awaited(running.task)
    logger.info("history pass: %s %s for user %s stopped — the link was withdrawn",
                source, running.mode, user_id)


class _Writer:
    """One (viewer, source)'s writer lock, and how many hold it or wait for it."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


@contextlib.asynccontextmanager
async def writing(user_id: int, source: str) -> AsyncIterator[None]:
    """Hold `user_id`'s `source` for one write of its plays that no pass makes —
    a mark, an undo, a play's ✕, a season's marks wiped, a forget — so each runs
    alone: a second waits for the first to have written.

    WHY THERE MUST BE ONE. The plays' writer decides what to write OUTSIDE the
    writer queue and takes no turn at all when nothing would change
    (app/metadata/plays.py's `_write_turn`), which is sound only while one
    writer at a time writes a viewer's plays from one source — a pass has that
    from `_running`, and the app's own plays have no pass. A mark also READS
    before it writes (is there a play of this episode within the hour?), and
    two marks pressed together would each read the other absent and both write.
    Held in the event loop, like every pass's own: one process writes.

    BOUNDED: an entry exists only while somebody holds or waits for it, and goes
    as the last one lets go — a process runs for weeks, and a lock per viewer
    and source that ever wrote would be held for all of them."""
    state = _state()
    key = (user_id, source)
    writer = state.writers.get(key)
    if writer is None:
        writer = state.writers[key] = _Writer()
    writer.users += 1
    try:
        async with writer.lock:
            yield
    finally:
        writer.users -= 1
        if not writer.users and state.writers.get(key) is writer:
            del state.writers[key]


@contextlib.asynccontextmanager
async def forgetting(user_id: int, source: str) -> AsyncIterator[None]:
    """Hold `user_id`'s `source` for a delete of its history: any pass running is
    stopped first, and none starts — no page's, no Refresh's, no title re-read —
    until the block is done, and its writer is held (`writing`), so no mark or
    undo of the app's own plays writes while they are being deleted. In process,
    like every pass's own lock."""
    state = _state()
    key = (user_id, source)
    state.forgetting.add(key)
    try:
        await stop(user_id, source)
        async with writing(user_id, source):
            yield
    finally:
        state.forgetting.discard(key)
        state.failed.pop(key, None)
        # The viewer's quiet time assumed this source's clock; it has none now.
        state.quiet_until.pop(user_id, None)


def drop_sweep(conn: db.Connection, user_id: int, source: str) -> None:
    """Inside a forget's last turn: `source`'s row for `user_id` gone — and the
    old record's cursor with it (`handed_until`) — so the next account linked
    there is read from the start, as a first read, all of it history."""
    conn.execute("DELETE FROM watch_sweeps WHERE user_id = ? AND source = ?",
                 (user_id, source))


def _due_at(sweep: Sweep | None, failed_at: float | None) -> float:
    """When this source next owes a pass (epoch seconds; now or earlier: owed)."""
    if sweep is None or sweep.completed_at is None:
        due = 0.0
    else:
        due = float(sweep.passed_at or 0) + HOUR
    if failed_at is not None:
        due = max(due, failed_at + RETRY_SECONDS)
    return due


async def ensure_current(settings, user_id: int, *, force: bool = False,
                         wait: bool = True) -> list[str]:
    """Start every pass `user_id`'s sources owe — `force` (the tracker's Refresh)
    owes a NEWS pass whatever the hour — and, with `wait`, wait for the NEWS
    passes this starts or finds running, never for a FIRST one. Returns the
    sources a pass waited for could not read this time.

    `settings` is the VIEWER's (auth.viewer.settings_for_user): a pass reads one
    person's history with their own token."""
    state = _state()
    now = time.time()
    state.prune(now)
    remote = providers.remote_history(settings)
    if not remote:
        state.quiet_until[user_id] = now + HOUR
        return []
    held, accounts = await sweeps(user_id), await _accounts(user_id)
    waiting: list[tuple[str, asyncio.Task]] = []
    quiet = now + HOUR
    for source, port in remote:
        key = (user_id, source)
        account, sweep = accounts.get(source), held.get(source)
        if account is None or key in state.forgetting:
            continue
        if sweep is not None and sweep.account_id != account.id:
            # The viewer has linked a different account at this service. Its
            # history replaces the stored one only when they say so (the
            # tracker's Replace question, `changed_accounts`), and nothing is
            # read from it until then — said once, not on every page.
            logging_setup.once(logger, logging.WARNING,
                               "history pass: user %s's %s account is not the one its "
                               "history was read from — nothing read until they choose",
                               user_id, source)
            continue
        running = state.running.get(key)
        if running is not None:
            if running.mode is PassMode.NEWS:
                waiting.append((source, running.task))
            continue
        due = _due_at(sweep, state.failed.get(key))
        if sweep is None or sweep.completed_at is None:
            if due <= now:
                _start(settings, user_id, source, port, PassMode.FIRST, sweep, account)
            else:
                quiet = min(quiet, due)
            continue
        if not force and due > now:
            quiet = min(quiet, due)
            continue
        waiting.append((source, _start(settings, user_id, source, port, PassMode.NEWS,
                                       sweep, account)))
    state.quiet_until[user_id] = quiet
    unreadable: list[str] = []
    if wait:
        for source, task in waiting:
            if not await _awaited(task):
                unreadable.append(source)
    return unreadable


class FirstReads(NamedTuple):
    """Where a viewer's history services stand on their FIRST read — each linked
    service a pass reads (a usable credential, and the account its history was
    read from), by name: `reading` (a first read running, or about to start),
    `failed` (its last attempt could not finish, and is waiting to try again)
    and `read` (finished).

    A SOURCE WHOSE FIRST READ HAS NOT FINISHED IS NOT YET READ — never zero, and
    never an older copy: watch_history leaves its plays out of every state, a
    half-read history counting as nothing rather than as a season half watched.
    WHETHER THE TRACKER MAY DECIDE ANYTHING meanwhile is `holds`, the one rule
    every reader that writes a verdict, a question or a frozen month asks."""
    reading: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    read: tuple[str, ...] = ()

    @property
    def owed(self) -> tuple[str, ...]:
        """Every service whose first read has not finished, running or not."""
        return (*self.reading, *self.failed)

    @property
    def holds(self) -> bool:
        """Whether nothing may be decided from the history now: while a first
        read runs — the services' counts are compared in the viewer's order and
        the first with a number decides (counts.primary_count), so one missing
        would hand the decision to the next — and while every service whose
        first read was tried has failed and none has finished, when what is left
        to decide from (the app's own plays, at most) is no account of what the
        viewer has watched. Once a first read has failed and another service's
        has finished, the month is decided from what was read and names the one
        that could not be."""
        return bool(self.reading) or (bool(self.failed) and not self.read)


async def first_reads(settings, user_id: int) -> FirstReads:
    """Where `user_id`'s linked history services stand on their first read
    (`FirstReads`), in the registry's order. `settings` is the viewer's
    (auth.viewer.settings_for_user): a service whose credential cannot be read is
    one no pass reads, and is in none of the three."""
    state = _state()
    state.prune(time.time())
    held, accounts = await sweeps(user_id), await _accounts(user_id)
    reading, failed, read = [], [], []
    for source, _port in providers.remote_history(settings):
        account, sweep = accounts.get(source), held.get(source)
        if account is None or (sweep is not None and sweep.account_id != account.id):
            # Not linked, or linked to another account than its history was read
            # from — withheld until the viewer answers the Replace question.
            continue
        if sweep is not None and sweep.completed_at is not None:
            read.append(source)
        elif (user_id, source) not in state.running and (user_id, source) in state.failed:
            failed.append(source)
        else:
            reading.append(source)
    return FirstReads(tuple(reading), tuple(failed), tuple(read))


def progress(user_id: int) -> list[Progress]:
    """`user_id`'s long reads — running, or ended within `SHOWN_AFTER_SECONDS` —
    in the registry's order: what the page's status line draws."""
    state = _state()
    state.prune(time.time())
    order = list(providers.history_sources())
    found = [shown for (user, _source), shown in state.progress.items() if user == user_id]
    return sorted(found, key=lambda shown: order.index(shown.source)
                  if shown.source in order else len(order))


async def reread_whole(settings, user_id: int) -> tuple[list[str], list[str]]:
    """Start a WHOLE re-read of every source `user_id`'s history holds, behind
    the page. Returns (the sources started, the sources busy with a pass already
    — a first read still running among them — which the viewer may ask again)."""
    state = _state()
    started: list[str] = []
    busy: list[str] = []
    held, accounts = await sweeps(user_id), await _accounts(user_id)
    for source, port in providers.remote_history(settings):
        account, sweep = accounts.get(source), held.get(source)
        if account is None or sweep is None or sweep.account_id != account.id:
            continue
        if ((user_id, source) in state.running or (user_id, source) in state.forgetting
                or sweep.completed_at is None):
            busy.append(source)
            continue
        _start(settings, user_id, source, port, PassMode.WHOLE, sweep, account)
        started.append(source)
    return started, busy


async def reread_title(settings, user_id: int, media: str, ids: Mapping[str, Any]) -> list[str]:
    """Re-read ONE title from every source `user_id`'s history holds and knows it
    by — `ids` carrying each source's own id for it — and wait for it. Returns the
    sources that could not be read.

    THROUGH THE SAME ONE-AT-A-TIME RULE AS EVERY PASS. A NEWS pass already running
    for a source is waited for first — it may not re-read this title, and two
    writers of one source's plays at once is what the plays' writer cannot have —
    and the re-read is then held as that source's running pass, so a page
    arriving meanwhile joins it. A source whose first read is still running, or a
    whole re-read, is not asked: that read is restating the title anyway, and
    until a first read finishes the tracker reads nothing of the source."""
    state = _state()
    held, accounts = await sweeps(user_id), await _accounts(user_id)
    waiting: list[tuple[str, asyncio.Task]] = []
    for source, port in providers.remote_history(settings):
        own = (ids or {}).get(source)
        account, sweep = accounts.get(source), held.get(source)
        key = (user_id, source)
        if (own in (None, "") or account is None or sweep is None or key in state.forgetting
                or sweep.completed_at is None or sweep.account_id != account.id):
            continue
        while (running := state.running.get(key)) is not None and running.mode is PassMode.NEWS:
            await _awaited(running.task)
            # What the pass just kept is what the re-read carries on from — and
            # reading it is a wait, during which another pass may have started,
            # or the source been unlinked or forgotten.
            sweep = (await sweeps(user_id)).get(source)
        if (key in state.running or key in state.forgetting or sweep is None
                or sweep.account_id != account.id):
            continue
        waiting.append((source, _start(settings, user_id, source, port, PassMode.NEWS, sweep,
                                       account, (str(media), str(own)))))
    unreadable: list[str] = []
    for source, task in waiting:
        if not await _awaited(task):
            unreadable.append(source)
    return unreadable


def start_due(user_id: int) -> bool:
    """After a page `user_id` loaded, start whatever passes they owe — behind the
    page's answer (after_response.later), never on it. Returns whether a check
    was started. Asks nothing while this viewer's quiet time lasts, or while a
    check of theirs is already under way."""
    state = _state()
    now = time.time()
    state.prune(now)
    if state.quiet_until.get(user_id, 0.0) > now or user_id in state.checking:
        return False

    def start() -> None:
        state.checking[user_id] = task = asyncio.ensure_future(_check(user_id))
        task.add_done_callback(lambda done: _checked(state, user_id, done))

    # Held as checking from now, so a second page answered before this one's
    # check starts does not queue another.
    state.checking[user_id] = None
    after_response.later(start)
    return True


async def _check(user_id: int) -> None:
    await ensure_current(await viewer.settings_for_user(user_id), user_id, wait=False)


def _checked(state: _State, user_id: int, done: asyncio.Task) -> None:
    state.checking.pop(user_id, None)
    if not done.cancelled() and done.exception() is not None:
        logger.error("history pass: user %s's passes could not be started", user_id,
                     exc_info=done.exception())
        # Not again on the very next page: a check that cannot start is asked
        # again once a failed pass would be.
        state.quiet_until[user_id] = time.time() + RETRY_SECONDS
