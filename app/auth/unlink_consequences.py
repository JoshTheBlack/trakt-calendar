"""What a feature holds for a linked service, and what unlinking it does to that —
declared BY the feature, INTO auth.

WHY A REGISTRY. Unlinking is auth's: the account page offers it, and every way
of unlinking goes through identities.unlink_identity. But what a link LEAVES
BEHIND is a feature's — a watch history read from the service, today — and auth
is a layer every feature depends on and that depends on no feature
(tests/kernel/test_layering.py). So the dependency is turned round: a feature
declares here what it holds for a service, how many, how to stop asking the
service and how to forget what it holds, and the composition root (app/main.py)
registers that declaration at start. Auth asks this module and never names a
feature; a feature registered later is offered by the same dialog with no edit
here.

TWO THINGS AN UNLINK OWES A FEATURE, and they differ in who decides:
  - STOP (`Consequence.stop`), on every unlink, by whoever made it — the account
    page or an administrator. A link withdrawn is a service no longer to be
    asked anything for that account, including by work already under way
    (identities.unlink_identity calls `unlinked`).
  - FORGET (`Consequence.forget`), ONLY when the viewer asked for it, twice
    (app/auth/second_press.py). What a feature read from a service is kept by
    default: the viewer may relink, and reading it back costs the service's
    allowance. Never a sweep a later page load makes.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import NamedTuple

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Consequence:
    """One feature's declaration. `name` keys it — the field a page posts and a
    second press's token names; `what` and `unit` are how a page says it ("watch
    history", "play"). `held(user_id, service)` is how many units the feature
    holds for that service; `stop(user_id, service)` ends anything it is doing
    with the service for that account; `forget(user_id, service)` deletes what it
    holds and answers how many went."""
    name: str
    what: str
    unit: str
    held: Callable[[int, str], Awaitable[int]]
    stop: Callable[[int, str], Awaitable[None]]
    forget: Callable[[int, str], Awaitable[int]]


class Holding(NamedTuple):
    """Something a feature holds for one service: its declaration and how many."""
    consequence: Consequence
    count: int


_registered: dict[str, Consequence] = {}


def register(consequence: Consequence) -> None:
    """Declare `consequence`. Registering the same declaration again is nothing
    (a test client builds the app more than once); a second, DIFFERENT one under
    a name already taken is refused, because a page would then offer one and
    the route act on the other."""
    held = _registered.get(consequence.name)
    if held is not None and held is not consequence:
        raise ValueError(f"an unlink consequence is already called {consequence.name!r}")
    _registered[consequence.name] = consequence


def registered() -> tuple[Consequence, ...]:
    """Every declaration, in the order registered."""
    return tuple(_registered.values())


async def holdings(user_id: int, service: str) -> list[Holding]:
    """What the features hold for `user_id`'s `service`, each that holds any."""
    found = []
    for consequence in registered():
        count = await consequence.held(int(user_id), str(service))
        if count > 0:
            found.append(Holding(consequence, count))
    return found


async def unlinked(user_id: int, service: str) -> None:
    """A link has gone: every feature stops asking the service for the account.
    One feature's failure does not keep the others asking — the link is gone
    whatever any of them says — and is logged."""
    for consequence in registered():
        try:
            await consequence.stop(int(user_id), str(service))
        except Exception:  # every feature is still owed its stop; this one is logged
            logger.exception("unlink: %s could not stop asking %s for user %s",
                             consequence.name, service, user_id)


async def forget(user_id: int, service: str, names) -> dict[str, int]:
    """What the features named in `names` hold for `service`, deleted — by name,
    how many went. A name nothing is registered under is refused, never
    skipped: a page offering a delete nobody performs would say it happened."""
    wanted = [str(name) for name in names]
    unknown = sorted(set(wanted) - set(_registered))
    if unknown:
        raise ValueError(f"no unlink consequence is called {', '.join(unknown)}")
    return {name: await _registered[name].forget(int(user_id), str(service))
            for name in wanted}
