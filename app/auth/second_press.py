"""The second press of a delete nobody can take back: what the first press is
answered with, and the only thing that lets the second one act.

DELETING WHAT THE APP HOLDS FOR A VIEWER IS ALWAYS THEIR OWN, CONFIRMED ACT — a
watch history read from a service costs minutes of that service's allowance to
read again, and only if the service still has it. So such a delete takes TWO
presses, and the first one does nothing but answer with the question: "are you
sure?", naming exactly what will go. The second press carries a token this
module SEALED into that answer, and that token is the only thing that lets it
act — nothing in a request a browser could make up on its own does.

WHY A TOKEN AND NOT A FIELD. A field the second step posts ("confirmed": "1") is
a field any one request can carry beside the first step's, and then a single
press — or a single forged request — deletes. A token is minted by this server
in the first press's ANSWER, so reaching the delete takes a request that was
answered first; and every route that deletes refuses a request that ALSO
carries the first press's own field, so the two steps cannot be folded into
one request even by a caller holding a token (the routes say so beside the
check).

WHAT A TOKEN NAMES, and each must still be true when it is spent, or it is
refused and the question asked again with what is true now:
  - the account it was answered to (one viewer's token deletes nothing of
    another's);
  - the ACT — unlinking and deleting, replacing one account's history, or
    forgetting an unlinked source's — and the service;
  - the service ACCOUNT it is about (an unlink's linked account, a replace's old
    and new accounts), so a token outlives none of them: once the link it names
    is gone it names nothing linked, which is what keeps it from being spent
    twice;
  - HOW MUCH WAS SHOWN: the count the question named. A delete removes exactly
    what the viewer was told; if a pass has read more since, or an earlier
    delete was cut short, they are asked again with the number as it is now.
And it lasts `TOKEN_SECONDS`: a question left open over lunch is asked again.

Sealed by app/signed_tokens.py (the key, the signature, the one spelling), for a
purpose of its own, so no other token this instance mints opens as one.
"""
from __future__ import annotations

import time
from collections.abc import Mapping
from typing import NamedTuple

from .. import signed_tokens

# How long the question stands: long enough to read it, short enough that an
# answer left on a forgotten tab is not a delete waiting to happen.
TOKEN_SECONDS = 600

_PURPOSE = "second press of a delete"
_VERSION = 1
_TEXT_MAX = 256


class Press(NamedTuple):
    """What a first press was answered about. `accounts` are the service
    accounts the act is about, in the act's own order; `counts` what the
    question named, by what will go (an unlink consequence's name)."""
    user_id: int
    act: str
    service: str
    accounts: tuple[str, ...]
    counts: Mapping[str, int]


def mint(press: Press, *, now: float | None = None) -> str:
    """The token the first press's answer carries for the second."""
    issued = int(time.time() if now is None else now)
    counts = sorted((str(name), int(count)) for name, count in press.counts.items())
    return signed_tokens.seal(_PURPOSE, b"".join((
        bytes((_VERSION,)), signed_tokens.varint(int(press.user_id)),
        signed_tokens.varint(issued), signed_tokens.text(press.act),
        signed_tokens.text(press.service),
        signed_tokens.varint(len(press.accounts)),
        *(signed_tokens.text(account) for account in press.accounts),
        signed_tokens.varint(len(counts)),
        *(signed_tokens.text(name) + signed_tokens.varint(count) for name, count in counts))))


def read(text: str, *, now: float | None = None) -> Press | None:
    """What a token says, when this instance sealed it within `TOKEN_SECONDS` —
    None for anything else. Reading is not permission: what it says is asked
    of what is true now with `holds` before anything acts on it."""
    now = time.time() if now is None else now
    payload = signed_tokens.opened(_PURPOSE, text)
    if payload is None:
        return None
    try:
        reader = signed_tokens.Reader(payload)
        if reader.byte() != _VERSION:
            return None
        user_id, issued = reader.varint(), reader.varint()
        act, service = reader.text(_TEXT_MAX), reader.text(_TEXT_MAX)
        accounts = tuple(reader.text(_TEXT_MAX) for _ in range(reader.varint()))
        counts = {}
        for _ in range(reader.varint()):
            name = reader.text(_TEXT_MAX)
            counts[name] = reader.varint()
        reader.end()
    except (ValueError, UnicodeDecodeError):
        return None
    if not issued <= now < issued + TOKEN_SECONDS:
        return None
    return Press(user_id, act, service, accounts, counts)


def holds(text: str, press: Press, *, now: float | None = None) -> bool:
    """Whether `text` is a token this instance sealed, within `TOKEN_SECONDS`,
    for exactly `press` — the viewer, the act, the service, its accounts and the
    counts AS THEY ARE NOW, which the caller reads before asking. Anything else,
    forged, stale or simply about something that has changed, is False."""
    opened = read(text, now=now)
    if opened is None:
        return False
    return (opened.user_id == int(press.user_id) and opened.act == press.act
            and opened.service == press.service
            and opened.accounts == tuple(press.accounts)
            and dict(opened.counts) == {str(name): int(count)
                                        for name, count in press.counts.items()})
