"""Deleting a viewer's stored watch history from one source — and the tracker's
declaration of what an unlink leaves behind.

THREE WAYS IN, ONE DELETE (`forget`), and every one is the viewer's own act,
confirmed twice (app/auth/second_press.py): unlinking a service with "also delete
my watch history here" ticked (the account page, through the declaration below);
the tracker's Replace question, when a different account is linked at a service
than the one its history was read from (`replace`); and "Forget <service>'s
history" in the tracker's settings, for a source already unlinked. Never a sweep
a later page load makes: reading a history back costs half a five-minute Trakt
allowance, and only while the service still holds it.

WHAT KEEPING IT MEANS, AND WHY IT IS ALLOWED. Unlinking stops every call this app
makes to the service for the account (history_passes.stop, through
identities.unlink_identity): Trakt's terms ask an application to stop accessing an
account when its authorization is withdrawn, and it does. The plays already read
stay, counted and marked as a source nobody asks, because keeping them is the
VIEWER's choice — they may relink tomorrow, and getting them back is a whole
history's read — and deleting them is one press away, offered at the unlink
itself and in the tracker's settings for as long as they are kept.

WHAT A DELETE TAKES: every play the source has stored for the viewer, in bounded
turns (metadata.plays.forget); then, in one last turn, the source's pass row (so
the next account linked there is read from the start) and the tracker's older
record of the same history (which a source with no pass row is read from, so it
would otherwise come straight back). The source is held while it runs
(history_passes.forgetting): no pass starts, and one running is stopped first.
A delete cut short leaves what it had not reached — the plays first, the row
last — and pressing again finishes it. No other source is touched: the app's own
plays and every other service's stay exactly as they are.
"""
from __future__ import annotations

import logging
import time
from typing import NamedTuple

from . import history_passes, watch_history
from .. import db, providers
from ..auth import unlink_consequences
from ..metadata import plays as stored_plays

logger = logging.getLogger(__name__)


def _remote(source: str) -> bool:
    """Whether `source` is a history source the app READS from somewhere — the
    only kind an unlink, a replace or a forget is about. The app's own plays are
    no service's, and a service that keeps no history (TMDB, Plex) holds none."""
    found = providers.history_sources().get(str(source))
    return found is not None and found.declared.has_remote_pass


async def held(user_id: int, source: str) -> int:
    """How many plays `source` has stored for `user_id` — 0 for anything that is
    not a remote history source, so its unlink offers nothing."""
    return await stored_plays.count(user_id, source) if _remote(source) else 0


async def stop(user_id: int, source: str) -> None:
    """The link to `source` has gone: no pass reads it for `user_id` from now."""
    if _remote(source):
        await history_passes.stop(user_id, source)


async def forget(user_id: int, source: str) -> int:
    """Every play `source` has stored for `user_id` deleted (the module
    docstring), and how many went."""
    if not _remote(source):
        raise ValueError(f"{source!r} is not a history this app reads from a service")
    begun = time.monotonic()
    async with history_passes.forgetting(user_id, source):
        gone = await stored_plays.forget(user_id, source)

        def last_turn(conn: db.Connection) -> None:
            history_passes.drop_sweep(conn, user_id, source)
            watch_history.forget_old_record(conn, user_id, source)

        await db.transaction(last_turn)
    logger.info("history forgotten: %s for user %s — %d play(s) in %.1f s", source, user_id,
                gone, time.monotonic() - begun)
    return gone


async def replace(settings, user_id: int, source: str) -> int:
    """The account read before at `source` forgotten, and the first read of the
    account linked there now started behind the page. Returns how many plays
    went. `settings` is the viewer's (auth.viewer.settings_for_user)."""
    gone = await forget(user_id, source)
    await history_passes.ensure_current(settings, user_id, wait=False)
    return gone


class Replacing(NamedTuple):
    """The tracker's question about one source linked to another account than
    its history was read from: which source, the sentence asking it, and what a
    second press's token must still name (the two accounts, the plays)."""
    source: str
    sentence: str
    accounts: tuple[str, str]
    count: int


def _name(account: history_passes.Account, label: str, *, before: bool) -> str:
    """How the question names an account: its own name where the service gave
    one, else which of the two it is."""
    if account.label:
        return account.label
    return f"your previous {label} account" if before else f"the {label} account linked now"


async def replacing(user_id: int) -> list[Replacing]:
    """One question for each source whose stored history is another account's
    than the one linked there now (history_passes.changed_accounts). It stays
    until the viewer presses Replace: nothing is read from the new account
    meanwhile, and the old account's plays read as an unlinked source's."""
    out = []
    for changed in await history_passes.changed_accounts(user_id):
        label = providers.history_sources()[changed.source].label
        old = _name(changed.read, label, before=True)
        new = _name(changed.linked, label, before=False)
        count = await stored_plays.count(user_id, changed.source)
        plays = f"{count:,} play{'' if count == 1 else 's'}"
        out.append(Replacing(
            changed.source,
            f"Your {label} account changed from {old} to {new}. Replace {old}'s {plays} "
            f"with {new}'s history?",
            (changed.read.id, changed.linked.id), count))
    return out


async def forgettable(user_id: int, linked) -> list[tuple[str, int]]:
    """The remote sources `user_id` has NOT linked that still hold plays, as
    (source, how many), in declared order — what the tracker's settings offer to
    forget. A linked source is forgotten by unlinking it, where the question is
    asked with the unlink."""
    out = []
    for source, history in providers.history_sources().items():
        if history.declared.has_remote_pass and source not in linked:
            count = await stored_plays.count(user_id, source)
            if count:
                out.append((source, count))
    return out


# WHAT AN UNLINK LEAVES BEHIND, as the tracker declares it to auth — registered
# by the composition root (app/main.py), since auth may not name a feature.
CONSEQUENCE = unlink_consequences.Consequence(
    name="watch_history", what="watch history", unit="play",
    held=held, stop=stop, forget=forget)
