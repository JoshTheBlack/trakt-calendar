"""Shared pytest fixtures for the app's test suite.

TRAKT_DATA_DIR is set to a fresh temp directory HERE, at collection time,
before any test module imports anything from app/ — app/config.py reads it
once, at import, into config.DATA_DIR, and a value set after that first import
has no effect on the rest of the process. Every existing test file guards for
exactly this today with its own `os.environ.setdefault("TRAKT_DATA_DIR",
tempfile.mkdtemp(...))` line before its app imports, each hoping to be first.
Setting it here, before collection touches any of them, means that guard is no
longer needed by anything written from here on: this file lands before every
test module pytest collects, so it always wins the race the individual
setdefault calls were each trying to win alone.

The fixtures below extract the per-test setup — a migrated database, saved
settings, an app client — that most test files currently rebuild by hand in
setUp/tearDown (see e.g. tests/calendar/test_routes.py). Existing files are NOT
rewritten to use these; only tests written against this file adopt them.

The outbound-network guard below is the one thing here that applies to every
test whether it asks for it or not — see its own docstring for why.
"""
from __future__ import annotations

import asyncio
import asyncio.selector_events
import ipaddress
import itertools
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# A pytest-xdist worker gets a directory of its OWN rather than the inherited one:
# the controller imports this file first and sets the variable, every worker is
# started from its environment, and a shared directory is one settings.json,
# one user_data/ and one posters/ that eight processes write at once.
if os.environ.get("PYTEST_XDIST_WORKER"):
    os.environ["TRAKT_DATA_DIR"] = tempfile.mkdtemp(
        prefix=f"tns-test-{os.environ['PYTEST_XDIST_WORKER']}-")
else:
    os.environ.setdefault("TRAKT_DATA_DIR", tempfile.mkdtemp(prefix="tns-test-"))

# THE CALENDAR'S READS RUN ON A WORKER THREAD IN THE SUITE (app/read_pool.py with
# no pool): every test client's lifespan would otherwise start processes of its
# own, a few per client across thousands of clients. The functions a pool runs
# are the same functions either way; tests/kernel/test_read_pool.py runs them in
# a real pool.
os.environ["READ_PROCESSES"] = "0"

ORIGIN = "https://testserver"
_db_counter = itertools.count(1)


# ---------------------------------------------------------------------------
# password hashing cost
# ---------------------------------------------------------------------------

def _use_cheap_password_hashing() -> None:
    """Run Argon2id at the lowest cost that still exercises every code path.

    The app hashes at the library's defaults, which are memory-hard BY DESIGN
    and cost half a second of CPU per call on a developer machine. Nearly three
    hundred places in this suite create an account, and each one paid that in
    full: measured, the defaults were the single largest line item in the whole
    run, larger than every other cause combined.

    What the suite actually asserts about hashing is the SHAPE of the result and
    the BEHAVIOUR around it — that the stored value is argon2id and not argon2i,
    that a hash made with outdated parameters is transparently upgraded on a
    correct password, that a wrong password fails and an absent one still burns
    a verify. None of that reads the cost parameters; it only requires a real
    Argon2id hash, which this still produces. The one thing that would be lost
    is a measurement of how EXPENSIVE the defaults are, and no test makes one.

    Deliberately not (time_cost=1, memory_cost=8, parallelism=1): the rehash
    test in tests/auth/test_accounts.py hashes with exactly those to stand for
    "outdated", and check_needs_rehash compares parameters for equality, so
    matching them here would make that upgrade look unnecessary and quietly
    delete the assertion's meaning.

    Swapped on the module rather than passed in, because the hasher is a private
    module global with no injection seam — and it should stay that way. Test
    cost is not a reason to grow production configuration that a real
    deployment would then be able to set wrong.
    """
    from argon2 import PasswordHasher

    from app.auth import passwords
    from tests import support

    # Handed to support before it is replaced, because swapping it away removes
    # the last place the real cost parameters are visible — and how strong they
    # are is the security property here. tests/auth/test_accounts.py asserts on
    # it, cheaply, without hashing anything.
    support.PRODUCTION_HASHER = passwords._hasher

    passwords._hasher = PasswordHasher(time_cost=1, memory_cost=512, parallelism=1)
    passwords._dummy_hash = None  # built from the old hasher if anything cached it


_use_cheap_password_hashing()


# ---------------------------------------------------------------------------
# the shared schema template
# ---------------------------------------------------------------------------

def _build_schema_template() -> None:
    """Migrate the shared empty database once, here, before any test runs.

    support.migrated_db() copies that file instead of replaying the migrations,
    which is measured at 1.1ms against 49ms — but it BUILDS the template on
    first use, and the build calls asyncio.run. A class whose setUp is `async`
    therefore could not be the one to trigger it: asyncio.run raises inside a
    running loop, so those classes each replayed the migrations by hand
    instead. Building it here means the first caller is never inside a loop, and
    an async setUp can reach for a fresh database as cheaply as a sync one.
    """
    from tests import support

    support._schema_template()


_build_schema_template()


# ---------------------------------------------------------------------------
# outbound network guard
# ---------------------------------------------------------------------------

class OutboundNetworkBlocked(RuntimeError):
    """A test tried to open a connection to something that is not this machine.

    Always a bug in the test, never in the app: every provider call this suite
    exercises is supposed to be patched out, and a patch that does not patch
    what it names leaves a real call behind. That failure is otherwise INVISIBLE
    — the transport swallows the provider's refusal and the test passes on it —
    so the suite silently starts depending on whether the machine running it has
    a network and whether the provider happens to be reachable.

    The address is in the message because the host names which call escaped:
    api.trakt.tv is a Trakt patch, image.tmdb.org an artwork one.
    """


def _host_is_local(host) -> bool:
    """Whether `host` is this machine talking to itself.

    Loopback has to stay open: asyncio's own event loop wakes itself through a
    127.0.0.1 socket pair on Windows, so blocking it would take down every async
    test rather than the outbound calls this guard is about. AF_UNIX addresses
    are a filesystem path, not a host, and are local by definition.
    """
    if not isinstance(host, str):  # an AF_UNIX path arrives as bytes
        return True
    if host in ("", "localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _connect_target_is_local(address) -> bool:
    return _host_is_local(address[0] if isinstance(address, tuple) else address)


@pytest.fixture(autouse=True)
def no_outbound_network(monkeypatch):
    """Fail any test that opens a connection off this machine.

    Blocks below every HTTP client rather than at httpx, so it catches whatever
    the app reaches for — and RECORDS each refusal as well as raising, since the
    app's transports deliberately swallow provider failures and would otherwise
    turn a blocked call straight back into a passing test.

    THREE CHOKE POINTS, NOT ONE, and each covers a hole the others leave:
      - socket.connect / connect_ex   blocking clients (httpx's sync transport).
      - the event loops' sock_connect  async clients, which is what the app
        actually uses. On Windows the proactor loop reaches the network through
        overlapped IO and NEVER calls socket.connect, so a guard with only the
        first choke point silently passes every async call through — measured,
        not assumed.
      - socket.getaddrinfo             names the HOST for a call made by name,
        which is the useful half of the report ("api.trakt.tv" says which patch
        is wrong; an IP does not). A literal-IP call skips resolution entirely,
        which is why it cannot be the only one either.

    Yields the list of targets it refused, so the tests that exercise the guard
    itself can assert on it and then clear it; every other test wants the list
    to stay empty and the teardown assertion enforces that.
    """
    refused: list[str] = []

    def _refuse(target, description) -> None:
        refused.append(str(description))
        raise OutboundNetworkBlocked(
            f"This test tried to reach {target}. Something it means to patch is "
            f"not patched — see tests/conftest.py."
        )

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def _guarded_connect(self, address):
        if not _connect_target_is_local(address):
            _refuse(repr(address), address)
        return real_connect(self, address)

    def _guarded_connect_ex(self, address):
        if not _connect_target_is_local(address):
            _refuse(repr(address), address)
        return real_connect_ex(self, address)

    def _guarded_getaddrinfo(host, *args, **kwargs):
        if not _host_is_local(host):
            _refuse(repr(host), host)
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", _guarded_getaddrinfo)

    # Patched on the loop CLASSES rather than on a running loop: each test makes
    # its own loop (asyncio.run, IsolatedAsyncioTestCase), so there is no loop
    # instance to reach for at fixture time.
    for loop_class in (asyncio.selector_events.BaseSelectorEventLoop,
                       getattr(asyncio, "proactor_events", None)
                       and asyncio.proactor_events.BaseProactorEventLoop):
        if loop_class is None:  # pragma: no cover — POSIX has no proactor loop
            continue
        real_sock_connect = loop_class.sock_connect

        def _guarded_sock_connect(self, sock, address, *, _real=real_sock_connect):
            if not _connect_target_is_local(address):
                _refuse(repr(address), address)
            return _real(self, sock, address)

        monkeypatch.setattr(loop_class, "sock_connect", _guarded_sock_connect)

    yield refused
    assert not refused, f"outbound network calls escaped this test: {refused}"


@pytest.fixture(autouse=True)
def no_background_episode_lookups(monkeypatch):
    """Stop the per-episode drain reaching the network in tests that never asked
    for it.

    THE DRAIN IS FIRE AND FORGET, so almost every test that stores a calendar
    window starts one without meaning to — a fill schedules it, and unlike the
    other two passes this one finds work in the ordinary fixtures (they store
    SHOWS with seasons, which is exactly what it looks up). The outbound guard
    above caught it as 55 errors across the route tests, which is the guard doing
    its job and not a reason to weaken it.

    THE PROVIDER CALL IS STUBBED, NOT THE DRAIN, so the drain's own logic still
    runs — what is owed, what gets written, that a season with no episodes still
    counts as answered. Only the request is removed. A test about the lookup
    itself patches `fetch_season_episodes` with what it wants and gets that
    instead, exactly as it would without this.
    """
    async def _nothing(settings, trakt_id, season, client=None, *,
                       only_if_cached=False):
        # [] rather than None even under `only_if_cached`: None means "not
        # without a request", which would send the drain on to make the very
        # call this fixture exists to prevent.
        return []

    from app.providers.trakt import detail as trakt_detail
    monkeypatch.setattr(trakt_detail, "fetch_season_episodes", _nothing)


@pytest.fixture(autouse=True)
def no_background_title_refresh(monkeypatch):
    """Stop a page view's title-store refresh starting in tests that never asked
    for it.

    A PAGE THAT DRAWS TITLES QUEUES THE STALE ONES AND STARTS A PASS, behind the
    page as a task of its own (app/metadata/refresh.py's `viewed` and `start`) —
    so every test that draws a tracker month, a board, a calendar or a details
    panel would leave one running past its own end, asking real services about
    whatever it found. A test about what a page queues replaces `refresh.viewed`
    and reads what it was handed; a test about the queue drives
    `refresh.queue_viewed` and `refresh.drain` itself."""
    from app.metadata import refresh
    monkeypatch.setattr(refresh, "start", lambda work: work.close())
    # And each test starts with every service's minute unspent, no heal under
    # way, and no picture report checked or title healed yet.
    monkeypatch.setattr(refresh, "_asked", {})
    monkeypatch.setattr(refresh, "_heals", {})
    from app.metadata import pictures
    monkeypatch.setattr(pictures, "_checked", {})
    monkeypatch.setattr(pictures, "_healed", {})
    from collections import deque
    monkeypatch.setattr(pictures, "_checks", deque())


@pytest.fixture(autouse=True)
def no_history_pass_started(monkeypatch):
    """Stop a viewer's watch-history passes starting in tests that never asked
    for them.

    EVERY TRACKER MONTH WAITS FOR ONE, AND EVERY PAGE A TRACKER VIEWER LOADS
    STARTS ONE BEHIND IT (app/distrakt/history_passes.py, app/distrakt/
    history_trigger.py) — so every test that draws a tracker month would read a
    whole history from a real service, and every page test would leave a pass
    running past its own end on a loop the test client stops. A test about the
    passes takes the real `ensure_current`, `start_due` and `reread_title` back
    (tests/distrakt/test_history_passes.py). A title's re-read, which an add and
    "work this out again" ask for, is stood down the same way."""
    from app.distrakt import history_passes

    async def _nothing_owed(settings, user_id, *, force=False, wait=True):
        return []

    async def _nothing_reread(settings, user_id, media, ids):
        return []

    monkeypatch.setattr(history_passes, "ensure_current", _nothing_owed)
    monkeypatch.setattr(history_passes, "start_due", lambda user_id: False)
    monkeypatch.setattr(history_passes, "reread_title", _nothing_reread)


@pytest.fixture(autouse=True)
def nothing_said_yet(monkeypatch):
    """Each test starts with the log having said nothing (app/logging_setup.py's
    `once`): a line an earlier test in the same worker said is not one this test
    has seen."""
    from collections import OrderedDict

    from app import logging_setup
    monkeypatch.setattr(logging_setup, "_said", OrderedDict())


@pytest.fixture(autouse=True)
def no_answer_still_being_worked_out(monkeypatch):
    """Each test starts with no source's answer being worked out and no window
    waiting on one: TMDB's season-premieres derivation and the calendar's
    follow-ups of it live in process (app/providers/tmdb/premieres.py,
    app/calendar/cache.py's `_pending`), and a test's loop ends with them."""
    from app.calendar import cache as calendar_cache
    from app.providers.tmdb import premieres
    monkeypatch.setattr(calendar_cache, "_pending", {})
    monkeypatch.setattr(premieres, "_waiting", {})
    monkeypatch.setattr(premieres, "_worker", None)
    monkeypatch.setattr(premieres, "_loop", None)


@pytest.fixture(autouse=True)
def no_service_resting_from_matching(monkeypatch):
    """Each test starts with every service askable by the background matcher:
    a service it could not ask is left alone in process for a quarter hour
    (app/calendar/completion.py's `_resting_until`)."""
    from app.calendar import completion
    monkeypatch.setattr(completion, "_resting_until", {})


@pytest.fixture
def db_path(tmp_path):
    """A freshly migrated, test-only database, distinct from every other test's."""
    from app import db

    from tests import support

    path = tmp_path / f"test-{next(_db_counter)}.db"
    shutil.copyfile(support._schema_template(), path)
    db.set_db_path(path)
    yield path
    db.close_thread_connection()


@pytest.fixture
def settings(db_path):
    """A saved Settings row pointing at ORIGIN, the base URL `client` uses."""
    from app.config import Settings
    from tests.support import save_settings

    s = Settings(public_base_url=ORIGIN)
    save_settings(s)
    return s


@pytest.fixture
def client(settings):
    """A TestClient wired to the real app, with the Origin header the app's
    CSRF check requires on state-changing requests.

    Not entered as a context manager — same as every existing test file — so
    the app's lifespan (the startup heartbeat) does not run during a route
    test that has no reason to exercise it.
    """
    from app.main import app
    from tests.support import settling

    c = TestClient(settling(app), base_url=ORIGIN, headers={"Origin": ORIGIN})
    yield c
    c.close()
