"""The Undo a mark's answer carries: one signed token naming the viewer and the
plays that press inserted, and nothing else.

AN UNDO TAKES BACK EXACTLY WHAT ITS PRESS ADDED. A mark returns the play ids it
INSERTED (marks.Marked.inserted_ids) — never one already stored, so "on its air
date" pressed a second time inserts nothing and its Undo takes nothing — and the
token names those ids. The server minted them; a page sending ids of its own
could name any play of the viewer's, and a page keeping them in its markup would
be the DOM holding the data an undo needs.

WHAT IT NAMES, sealed by app/signed_tokens.py for a purpose of its own (so no
other token this instance mints opens as one):
  - the account it was answered to — another viewer's token removes nothing,
    because the account is checked here and the delete is that viewer's rows;
  - when it was minted — it lasts `TOKEN_SECONDS`, a day: an Undo is for the
    press just made, not a standing permission;
  - the play ids, each as the 16 bytes of the UUID it is (marks.play_id names
    every mark by a name-based UUID). A mark of several hundred episodes at once
    would not fit; it is minted no token, and its answer says to remove the
    season's marks instead.

The token travels in a request body (a json-enc post), never an address, so its
length is bounded by `MAX_TEXT` here rather than by the address-sized limit
signed_tokens applies by default.
"""
from __future__ import annotations

import time
import uuid
from collections.abc import Sequence

from .. import signed_tokens

TOKEN_SECONDS = 24 * 60 * 60
MAX_TEXT = 8192

_PURPOSE = "undo a mark"
_VERSION = 1
_ID_BYTES = 16
# The most ids a token of MAX_TEXT can carry: its text is base64 of the payload
# and the signature, the payload a version byte, two varints and the ids.
MOST_IDS = (MAX_TEXT * 3 // 4 - signed_tokens.SIGNATURE_BYTES - 24) // _ID_BYTES


def mint(user_id: int, play_ids: Sequence[str], *, now: float | None = None) -> str | None:
    """The Undo token for `play_ids`, inserted by `user_id`'s press — None where
    there is nothing to undo, an id is not a UUID (no mark spells one so), or
    there are more than one token carries (`MOST_IDS`)."""
    if not play_ids or len(play_ids) > MOST_IDS:
        return None
    try:
        raw = b"".join(uuid.UUID(str(play_id)).bytes for play_id in play_ids)
    except ValueError:
        return None
    issued = int(time.time() if now is None else now)
    return signed_tokens.seal(_PURPOSE, b"".join((
        bytes((_VERSION,)), signed_tokens.varint(int(user_id)),
        signed_tokens.varint(issued), signed_tokens.varint(len(play_ids)), raw)))


def read(text: str, user_id: int, *, now: float | None = None) -> tuple[str, ...] | None:
    """The play ids `text` names, when this instance minted it for `user_id`
    within `TOKEN_SECONDS` — None for anything else: forged, expired, malformed
    or another viewer's alike."""
    now = time.time() if now is None else now
    payload = signed_tokens.opened(_PURPOSE, text, max_text=MAX_TEXT)
    if payload is None:
        return None
    try:
        reader = signed_tokens.Reader(payload)
        if reader.byte() != _VERSION:
            return None
        owner, issued, count = reader.varint(), reader.varint(), reader.varint()
        if count > MOST_IDS:
            return None
        ids = tuple(str(uuid.UUID(bytes=reader.take(_ID_BYTES))) for _ in range(count))
        reader.end()
    except ValueError:
        return None
    if owner != int(user_id) or not issued <= now < issued + TOKEN_SECONDS:
        return None
    return ids
