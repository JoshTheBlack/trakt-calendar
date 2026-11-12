"""Where a request's time went, and whether it was even ITS time being spent.

Three instruments, all logging to the "app.perf" logger, all cheap enough to
leave switched on in production:

    span()            how long one labelled block took
    install()         how long each whole request took, with its spans attached
    watch_event_loop  whether the single event loop was blocked while it ran

THE THIRD ONE IS WHY THIS MODULE EXISTS IN ITS CURRENT SHAPE. This app is one
process with one event loop serving every request, so a handler doing synchronous
work — a zlib inflate, an SSL handshake, an SQLite read that skipped its worker
thread, a Pillow encode — stalls every OTHER request in flight for exactly as
long as it runs. From inside those requests that is indistinguishable from being
slow themselves: their own spans all report small numbers and the total is huge.
A stall line printed alongside them is what tells the two apart, and no
per-request timing can substitute for it.

LEVELS ARE CHOSEN SO THIS IS USEFUL WITHOUT LOG_LEVEL=DEBUG. At DEBUG every span
and every request prints, which is the tracing mode and is far too loud for a
running instance. Above that, only the things that were actually SLOW print, at
WARNING, against the thresholds below. An operator with the default LOG_LEVEL=INFO
therefore sees nothing until something takes too long, and then sees the request,
its breakdown, and any loop stall that overlapped it.

Thresholds are environment variables so they can be tightened on a box that is
misbehaving without a rebuild:

    SLOW_REQUEST_MS   default 1500 — a whole request worth reporting
    SLOW_SPAN_MS      default  750 — one labelled block worth reporting
    LOOP_STALL_MS     default  250 — the loop was blocked this long by something

Set any of them to 0 to report every occurrence.
"""
from __future__ import annotations

import asyncio
import bisect
import contextvars
import logging
import os
import time
from contextlib import contextmanager
from functools import wraps

import anyio.to_thread
from starlette.middleware import Middleware

logger = logging.getLogger("app.perf")


def _env_ms(name: str, default: float) -> float:
    """A millisecond threshold from the environment, falling back on anything
    unparseable rather than refusing to start over a typo in a diagnostic knob."""
    try:
        return max(0.0, float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


SLOW_REQUEST_MS = _env_ms("SLOW_REQUEST_MS", 1500.0)
SLOW_SPAN_MS = _env_ms("SLOW_SPAN_MS", 750.0)
LOOP_STALL_MS = _env_ms("LOOP_STALL_MS", 250.0)

# How many spans one request's breakdown keeps. A pathological request — a board
# export resolving hundreds of posters — must not turn its own trace into the
# memory problem, and the first few dozen labels have always already said which
# phase ran long.
MAX_SPANS_PER_REQUEST = 48
# How many tallied steps (`tally`) one request keeps one by one. Their sums are
# kept whatever the count.
MAX_TALLIED_PER_REQUEST = 1024
# How many separate stretches the time covered by spans and steps PAST those caps
# is kept as. Past the caps a span loses its label and its place in the list,
# never the time it covered: a slow line's `unspanned=` that counted only what
# was kept read 2.75 s of a 5.4 s tracker month on prod as uncovered, with 657
# spans dropped. The stretches are merged as they arrive — spans that touch or
# overlap are one — and past this many the two closest are joined, the time
# between them counted as `bridged` and said on the line.
MAX_COVERED_STRETCHES = 1024
# A stretch of a request no timing covers is placed — the timings either side
# of the longest one named — once it is this long.
UNSPANNED_NAMED_MS = 50.0


# ---------------------------------------------------------------------------
# the request a span belongs to
# ---------------------------------------------------------------------------
# A contextvar rather than a parameter threaded through every call, because the
# span call sites are deep inside the poster chain, the HTTP transport and the
# calendar cache, and none of those has any business taking a request object just
# so a log line can name one.

class _Request:
    """One in-flight request, the spans that have finished inside it, and the
    steps it took many times (`tally`)."""

    __slots__ = ("rid", "method", "path", "spans", "t0", "dropped", "tallies", "tallied",
                 "answered", "covered", "bridged")

    def __init__(self, rid: str, method: str, path: str):
        self.rid = rid
        self.method = method
        self.path = path
        # (label, ms, ended at): when each ended, so the breakdown can say how
        # much of the request no span covers (`unspanned_ms`).
        self.spans: list[tuple[str, float, float]] = []
        self.t0 = time.perf_counter()
        self.dropped = 0
        # label -> [ms, times]: one entry in the breakdown however many times.
        self.tallies: dict[str, list] = {}
        # (label, ms, ended at) of each tallied step, for what is covered alone.
        self.tallied: list[tuple[str, float, float]] = []
        # When the routes handed back the answer's start (`_StackCrossing`).
        self.answered: float | None = None
        # (start, end, first label, last label): the time covered by spans and
        # steps past the caps, as disjoint stretches in order (`_cover`).
        self.covered: list[tuple[float, float, str, str]] = []
        # Seconds between stretches joined to keep their number bounded.
        self.bridged = 0.0

    def record(self, label: str, dt_ms: float, ended: float | None = None) -> None:
        ended = time.perf_counter() if ended is None else ended
        if len(self.spans) < MAX_SPANS_PER_REQUEST:
            self.spans.append((label, dt_ms, ended))
        else:
            self.dropped += 1
            self._cover(ended - dt_ms / 1000.0, ended, label)

    def tally(self, label: str, dt_ms: float, ended: float) -> None:
        entry = self.tallies.get(label)
        if entry is None:
            self.tallies[label] = [dt_ms, 1]
        else:
            entry[0] += dt_ms
            entry[1] += 1
        if len(self.tallied) < MAX_TALLIED_PER_REQUEST:
            self.tallied.append((label, dt_ms, ended))
        else:
            self._cover(ended - dt_ms / 1000.0, ended, label)

    def _cover(self, start: float, end: float, label: str) -> None:
        """Add [start, end] to the stretches covered past the caps, merging it
        with every stretch it touches. The stretches are disjoint and in order,
        so their ends are in order too and the first one it can touch is found
        by bisecting on them."""
        covered = self.covered
        first = bisect.bisect_left(covered, start, key=lambda stretch: stretch[1])
        last = first
        lo, hi, lo_label, hi_label = start, end, label, label
        while last < len(covered) and covered[last][0] <= end:
            s, e, s_label, e_label = covered[last]
            if s < lo:
                lo, lo_label = s, s_label
            if e > hi:
                hi, hi_label = e, e_label
            last += 1
        covered[first:last] = [(lo, hi, lo_label, hi_label)]
        if len(covered) > MAX_COVERED_STRETCHES:
            # Join the two stretches with the least time between them, which is
            # the least this can overstate what is covered by.
            at = min(range(len(covered) - 1),
                     key=lambda i: covered[i + 1][0] - covered[i][1])
            (s, e, s_label, _), (s2, e2, _, e2_label) = covered[at], covered[at + 1]
            self.bridged += s2 - e
            covered[at:at + 2] = [(s, e2, s_label, e2_label)]

    def unspanned_ms(self, until: float) -> float:
        """How much of the request, from its start to `until`, no recorded span
        or tallied step covers — the union of them all, which overlap wherever
        one nests in another or several run at once."""
        return self._gaps(until)[0]

    def _gaps(self, until: float) -> tuple[float, float, str, str]:
        """(uncovered ms in all, the longest uncovered stretch's ms, what ended
        just before it, what began just after it) — "the start" and "the end"
        for a stretch at either edge."""
        uncovered, longest, before, after = 0.0, 0.0, "", ""
        reach, reached_by = self.t0, "the start"
        stretches = [(ended - dt / 1000.0, ended, label, label)
                     for label, dt, ended in [*self.spans, *self.tallied]]
        stretches += self.covered
        for start, end, first_label, last_label in sorted(
                (min(until, max(self.t0, start)), min(until, end), first_label, last_label)
                for start, end, first_label, last_label in stretches):
            if end <= reach:
                continue
            if start > reach:
                uncovered += start - reach
                if start - reach > longest:
                    longest, before, after = start - reach, reached_by, first_label
            reach, reached_by = end, last_label
        if until > reach:
            uncovered += until - reach
            if until - reach > longest:
                longest, before, after = until - reach, reached_by, "the end"
        return uncovered * 1000.0, longest * 1000.0, before, after

    def breakdown(self, until: float | None = None) -> str:
        """The spans this request finished, longest first — which is the order the
        question "where did the time go" is actually asked in — each tallied
        step summed among them (`db.run=812ms×9`), then the time none of them
        accounts for, so a gap in the instrumentation names itself rather than
        reading as a fast request."""
        if not self.spans and not self.tallies:
            return "(no spans)"
        entries = [(label, dt, "") for label, dt, _ended in self.spans]
        entries += [(label, ms, f"×{times}") for label, (ms, times) in self.tallies.items()]
        ranked = sorted(entries, key=lambda entry: entry[1], reverse=True)
        out = " ".join(f"{label}={dt:.0f}ms{times}" for label, dt, times in ranked)
        uncovered, longest, before, after = self._gaps(time.perf_counter() if until is None else until)
        out += f" | unspanned={uncovered:.0f}ms"
        if longest >= UNSPANNED_NAMED_MS:
            # WHERE THE LONGEST GAP FELL, so the line says what to span next.
            out += f" (longest {longest:.0f}ms, after {before}, before {after})"
        if self.dropped:
            out += f" (+{self.dropped} spans past the {MAX_SPANS_PER_REQUEST} kept)"
        if self.bridged:
            out += f" ({self.bridged * 1000.0:.0f}ms between spans past the caps counted as covered)"
        return out


_current: contextvars.ContextVar[_Request | None] = contextvars.ContextVar(
    "perftrace_request", default=None,
)


def detach() -> None:
    """Stop attributing anything further on this task to the request that spawned
    it.

    asyncio.create_task COPIES the spawning context, so a background job started
    from a request path inherits that request's identity and would go on appending
    spans to it — after the response has been sent, and interleaved with whatever
    else is running. A fire-and-forget job calls this first and its spans then
    stand alone, which is also the honest picture: nobody is waiting on them.
    """
    _current.set(None)


# ---------------------------------------------------------------------------
# who asked
# ---------------------------------------------------------------------------

# WHAT BACKGROUND JOB THE CURRENT TASK IS, if any. Every outbound call this app
# makes logs one netGET line, and on a busy heartbeat those interleave: three
# season lookups, a title enrichment and a calendar refill land in the same
# second looking identical apart from their paths. Reading a path back to the job
# that wanted it is guesswork, and it is guesswork exactly when something is
# looping and somebody is trying to work out which loop.
#
# A CONTEXTVAR RATHER THAN A PARAMETER, for the same reason `_current` above is
# one: the label would otherwise have to be threaded through every transport,
# every provider and every helper between the job and the socket, and every one
# of those signatures exists for a different reason.
_activity: contextvars.ContextVar[str] = contextvars.ContextVar(
    "perftrace_activity", default="",
)


@contextmanager
def activity(label: str):
    """Name the background job running in this task, for the log lines its
    outbound calls emit.

        with perftrace.activity("episode drain"):
            ...

    Nests by restoring the previous label rather than clearing it, so a job that
    calls another one does not leave the outer one anonymous on the way out.
    """
    token = _activity.set(label)
    try:
        yield
    finally:
        _activity.reset(token)


def job(label: str):
    """Decorator form of `activity`, for a coroutine that IS one job.

    On the function rather than at the call site because a drain is called from
    the heartbeat, from a fill that has just stored records, and from tests —
    and a label attached at one of those is a label missing from the other two,
    which is precisely the case (something running when nobody expected it) the
    label exists to explain.
    """
    def decorate(fn):
        @wraps(fn)
        async def wrapper(*args, **kwargs):
            with activity(label):
                return await fn(*args, **kwargs)
        return wrapper
    return decorate


def activity_tag() -> str:
    """The current job's label as a log suffix, or "" when a request or the
    heartbeat itself is the caller and there is nothing to disambiguate."""
    label = _activity.get()
    return f"  [{label}]" if label else ""


# ---------------------------------------------------------------------------
# spans
# ---------------------------------------------------------------------------

class _Span:
    __slots__ = ("fields",)

    def __init__(self, fields: dict):
        self.fields = fields

    def set(self, **kw) -> None:
        self.fields.update(kw)


@contextmanager
def span(label: str, **fields):
    """Time an awaited block and attribute it to the request that ran it.

        with span("phase", n=len(records)) as sp:
            rows = await fetch()
            sp.set(rows=len(rows))

    The elapsed time covers the awaits, which means it covers any time the block
    spent SUSPENDED while the loop was busy elsewhere — a span reading 900ms is
    not proof that the work inside it took 900ms. That ambiguity is deliberate and
    is what the stall watchdog resolves; a span that tried to subtract other
    people's time would need to know about them.
    """
    sp = _Span(dict(fields))
    t0 = time.perf_counter()
    try:
        yield sp
    finally:
        ended = time.perf_counter()
        dt_ms = (ended - t0) * 1000.0
        attribute(label, dt_ms, ended=ended)
        report(label, dt_ms, **sp.fields)


def attribute(label: str, dt_ms: float, *, ended: float | None = None) -> None:
    """Put `dt_ms` into the breakdown of the request this task serves, under
    `label`, without a log line of its own — for a block whose one line says
    more than a line per part would (db.py's write, which is a wait for its
    turn and then the turn)."""
    if (req := _current.get()) is not None:
        req.record(label, dt_ms, ended)


def tally(label: str, dt_ms: float, *, ended: float) -> None:
    """Add `dt_ms` to the request's sum under `label`, without a log line —
    for a step a request takes MANY times, which a span apiece would crowd out
    of its breakdown (`MAX_SPANS_PER_REQUEST`): db.run, every read a page makes.
    The sum is ONE entry in the breakdown, and each step still counts toward
    what the request's spans cover, so a request that waited in its reads says
    so rather than calling it unspanned."""
    if (req := _current.get()) is not None:
        req.tally(label, dt_ms, ended)


def report(label: str, dt_ms: float, **fields) -> None:
    """One timed block's log line: DEBUG, or a WARNING once it is SLOW_SPAN_MS
    — the line a span prints, for a block timed some other way. The fields are
    spelled only when the line is printed, so a running instance at INFO pays
    for none of it."""
    slow = dt_ms >= SLOW_SPAN_MS
    if not logger.isEnabledFor(logging.WARNING if slow else logging.DEBUG):
        return
    req = _current.get()
    extra = " ".join(f"{k}={v}" for k, v in fields.items())
    rid = f"[{req.rid}] " if req is not None else ""
    if slow:
        logger.warning("%s⏱ SLOW %-26s %7.1fms  %s", rid, label, dt_ms, extra)
    else:
        logger.debug("%s⏱ %-26s %7.1fms  %s", rid, label, dt_ms, extra)


class Laps:
    """One block's time split into named phases, for a single log line saying
    where it went: `lap(name)` closes the phase that has run since the last lap
    (or since the block began) under that name, adding to it if it ran before.

    FOR A BLOCK THAT MUST NOT GROW MORE LOG LINES THAN IT HAS: a write holding
    the database's lock is timed whole by db.transaction, and a span per phase
    inside it would be a line per phase per write, interleaved with every other
    writer's. One line per hold keeps the phases of one hold together."""

    __slots__ = ("_at", "phases")

    def __init__(self) -> None:
        self._at = time.perf_counter()
        self.phases: dict[str, float] = {}

    def lap(self, name: str) -> None:
        now = time.perf_counter()
        self.phases[name] = self.phases.get(name, 0.0) + (now - self._at)
        self._at = now

    @property
    def total(self) -> float:
        return sum(self.phases.values())

    def __str__(self) -> str:
        return ", ".join(f"{name} {seconds:.3f} s" for name, seconds in self.phases.items())


# ---------------------------------------------------------------------------
# per-request timing
# ---------------------------------------------------------------------------

def _short_id(counter: list[int]) -> str:
    counter[0] = (counter[0] + 1) % 100000
    return f"r{counter[0]:05d}"


class RequestTimingMiddleware:
    """Times every request end to end and gives it an id the spans inside it
    carry.

    RAW ASGI rather than BaseHTTPMiddleware: this wraps every request on the
    instance including the streamed static files, and BaseHTTPMiddleware puts a
    task and a queue around each response body to do it — measurable overhead to
    measure overhead with, and a second place for a slow response to behave
    differently. This one touches the response only to read its status.

    OUTERMOST OF THE STACK, so what it measures is what the client waited for:
    the authorization gates, the route, the template render, and gzip. A timing
    middleware installed inside those would exonerate whichever of them was
    actually slow.
    """

    def __init__(self, app):
        self.app = app
        self._counter = [0]

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        req = _Request(_short_id(self._counter), scope.get("method", "?"), path)
        token = _current.set(req)
        status = 0

        async def _send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, _send)
        finally:
            _current.reset(token)
            ended = time.perf_counter()
            if req.answered is not None:
                req.record("asgi.out", (ended - req.answered) * 1000.0, ended)
            dt_ms = (ended - req.t0) * 1000.0
            if dt_ms >= SLOW_REQUEST_MS:
                logger.warning(
                    "[%s] SLOW %s %s -> %s in %.0fms | %s",
                    req.rid, req.method, path, status or "-", dt_ms, req.breakdown(ended),
                )
            else:
                logger.debug(
                    "[%s] %s %s -> %s in %.0fms", req.rid, req.method, path, status or "-", dt_ms,
                )


class _StackCrossing:
    """INNERMOST of the stack, just outside the routes: how long a request took
    to cross every middleware on its way in (`asgi.in`, from the timer's start
    to here), each read of its body through them (`asgi.receive`, tallied), and
    its answer's way back out (`asgi.out`, from the routes handing back the
    answer's start to the timer's end).

    THE CROSSING IS NOT FREE, AND NOTHING ELSE COULD SAY SO. Every
    `@app.middleware("http")` layer runs what is inside it as a task of its own
    and hands each message across a stream, and each hand-over is a turn of the
    event loop — which, while a restart's refills and their upstream answers
    keep it busy, is a turn behind everything else waiting. MEASURED on a harness
    copy's live restart, after every read and write had its timing: a mark's
    longest unaccounted stretch (1.6 s) lay between its session read and its
    write, where the only step is reading its body; an unmark's (0.9 s) and a
    late day's (0.7 s) after the page was drawn, before the answer had gone.
    With this, the next restart's slow requests left 4-36 ms unaccounted, and
    named the crossing: a mark's body 1.18 s in, a filter save's answer
    0.79-1.11 s out, a late day's up to 0.81 s."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        req = _current.get()
        if scope["type"] != "http" or req is None:
            await self.app(scope, receive, send)
            return
        entered = time.perf_counter()
        req.record("asgi.in", (entered - req.t0) * 1000.0, entered)

        async def _receive():
            asked = time.perf_counter()
            try:
                return await receive()
            finally:
                ended = time.perf_counter()
                req.tally("asgi.receive", (ended - asked) * 1000.0, ended)

        async def _send(message):
            if message["type"] == "http.response.start" and req.answered is None:
                req.answered = time.perf_counter()
            await send(message)

        await self.app(scope, _receive, _send)


def install(app) -> None:
    """Add the request timer outside every middleware that works on a request,
    and the crossing's marker inside them all (`_StackCrossing`).

    Starlette reverses registration order, so the timer must be added after
    them — see the class docstring for why being outermost is the whole point.
    The one middleware added after it, app/after_response.py's, does nothing
    until the response has been sent, so it adds nothing to what this measures.
    The marker goes at the far end of the list Starlette builds the stack from
    (`user_middleware`, outermost first), which is the innermost place, whatever
    was registered before this.
    """
    app.add_middleware(RequestTimingMiddleware)
    app.user_middleware.append(Middleware(_StackCrossing))


# ---------------------------------------------------------------------------
# the event-loop stall watchdog
# ---------------------------------------------------------------------------

# How often the watchdog wakes to check. Short enough to catch a stall inside a
# single slow request, long enough that the check itself is free — the whole cost
# is one timer and one subtraction per interval.
_WATCH_INTERVAL = 0.25


async def watch_event_loop(*, interval: float = _WATCH_INTERVAL) -> None:
    """Report every time the event loop was blocked longer than LOOP_STALL_MS.

    HOW IT KNOWS: a sleep that was asked for 250ms and came back after 3s did not
    oversleep — the loop could not get back to it, because something synchronous
    was running on it. The overshoot IS the block, measured from the one vantage
    point that can see it, and it is the difference between "this request is slow"
    and "this request was starved by someone else's".

    THE THREAD-POOL NUMBERS RIDE ALONG because the commonest cause here is the
    opposite mistake: work correctly pushed to a worker thread, but more of it
    than there are threads, so callers queue on the limiter instead. Borrowed at
    the ceiling next to a stall says the pool is the constraint; borrowed near
    zero next to a stall says something ran on the loop that should not have.

    Runs for the process lifetime and is cancelled with it. Nothing depends on it,
    and it must never be able to fail the app it is observing.
    """
    while True:
        t0 = time.perf_counter()
        await asyncio.sleep(interval)
        lag_ms = (time.perf_counter() - t0 - interval) * 1000.0
        if lag_ms < LOOP_STALL_MS:
            continue
        try:
            limiter = anyio.to_thread.current_default_thread_limiter()
            threads = f"{limiter.borrowed_tokens}/{limiter.total_tokens}"
        except Exception:
            # The numbers are context on a line that is already worth printing;
            # failing to read them must not cost us the stall report itself.
            threads = "?"
        logger.warning(
            "⚠ event loop blocked %.0fms (worker threads busy %s) — a request was "
            "running synchronous work on the loop, or waiting for a worker",
            lag_ms, threads,
        )
