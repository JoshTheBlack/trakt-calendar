"""Simkl's history pass: one person's library dates, kept current — by the rules
Simkl writes for a client that wants to keep its id.

Simkl keeps NO LOG: its library holds one date per episode, so a play here is an
EPISODE of an ENTRY, spelled by the entry's own id and the episode as the ENTRY
numbers it (base.entry_play_id) — one row per episode, which is all Simkl can
say. An entry that is one season of its title (Simkl files a later anime season as
a title of its own, numbered from 1) states the title's own coordinate on each
episode as a `tvdb` block; that rides on the play as `stated`, and the store
decides from it which season of the title the play is (app/metadata/plays.py).

SIMKL'S RULES, read 2026-11-11 (api.simkl.org's sync guide): no polling timer
nobody's visit started — every pass here is started by the viewer loading a page,
at most hourly; gate on /sync/activities and ask for nothing when it has not
moved; read only the lists that moved, each with `date_from` its own previous
stamp, never a whole list for one change; find removals with the ids-only listing
(`extended=simkl_ids_only`), never by inferring them from a delta's silence; read
the whole library ONCE, after taking the activities snapshot the first delta will
start from; make the calls one at a time (transport.SYNC_POOL admits one, and
every call here is awaited before the next is made); and a `400 max_items` —
Simkl refusing to list a library past 20,000 items at once — is a read that FAILED.
Breaking them gets an application's client id suspended without warning.

THE THREE PASSES (base.PassMode):
  FIRST — the snapshot, then the whole library in one call, every play stored.
  NEWS — the gate; the lists that moved, each item they name being that title
    WHOLE (`date_from` bounds which items come back, never which episodes inside
    one), so the title's plays are replaced by it; and, where a removal stamp
    moved, the ids-only listing, every title it no longer holds emptied.
  WHOLE — the snapshot, the whole library, stored as exactly what it holds.

WHAT A PASS MAY NOT CONCLUDE FROM AN ITEM THAT DOES NOT ITEMIZE. A finished title
can arrive as counts with no episodes (`include_all_episodes` is asked for, and
measured to itemize every one now, but a payload that did not would otherwise
read as a title with nothing watched): its stored plays are left as they are, and
it is still a title the library holds.

A FAILURE RAISES, and a pass that raised has stored what it read before it and
kept the activities it last confirmed — so the next pass asks again.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

import anyio.to_thread

from ...config import Settings
from ...perftrace import span
from .. import base
from ..base import HistoryPlay, HistorySink, PassMode
from . import _ids, sync

logger = logging.getLogger(__name__)

# What a library answer files each catalogue's items under, and which kind of
# title each is.
_MEDIA = {"shows": "show", sync.ANIME_TYPE: "show", "movies": "movie"}


def _epoch(watched_at: Any) -> int | None:
    if not watched_at:
        return None
    try:
        return int(datetime.fromisoformat(str(watched_at).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _own(body: Mapping[str, Any]) -> tuple[str | None, dict]:
    ids = _ids.normalize((body or {}).get("ids") or {})
    own = ids.get("simkl")
    return (None if own in (None, "") else str(int(own))), ids


class _Title:
    """What one library item says about its title: its plays, or that it says
    nothing per episode (`itemized` False) and so leaves stored plays alone."""
    __slots__ = ("key", "plays", "itemized")

    def __init__(self, key: tuple[str, str], plays: list[HistoryPlay], itemized: bool):
        self.key, self.plays, self.itemized = key, plays, itemized


def _says_none_watched(item: Mapping[str, Any]) -> bool:
    """An item listing no episodes that says, in its own counts, that none have
    been watched — in any list. MEASURED on one library, 2026-11-12: nine titles
    in `watching` with `watched_episodes_count` 0, no `seasons` and no last date.
    That is the item saying "nothing", not a finished title withholding its
    episodes, so what is stored of the title goes."""
    count = item.get("watched_episodes_count")
    if item.get("seasons") or item.get("last_watched_at") or count is None:
        return False
    try:
        return int(count) == 0
    except (TypeError, ValueError):
        return False


def _show(item: Mapping[str, Any], status: str) -> _Title | None:
    own, ids = _own(item.get("show") or {})
    if own is None:
        return None
    if sync.holds_no_watches(dict(item), status) or _says_none_watched(item):
        return _Title(("show", own), [], True)
    plays = []
    for season in item.get("seasons") or []:
        for episode in season.get("episodes") or []:
            if not sync.was_watched(episode):
                continue
            if season.get("number") is None or episode.get("number") is None:
                continue
            number_s, number_e = int(season["number"]), int(episode["number"])
            tvdb = episode.get("tvdb")
            stated = ((int(tvdb["season"]), int(tvdb["episode"]))
                      if isinstance(tvdb, dict) and tvdb.get("season") is not None
                      and tvdb.get("episode") is not None else None)
            plays.append(HistoryPlay(
                base.entry_play_id(own, number_s, number_e), "show",
                _epoch(episode.get("watched_at") or episode.get("last_watched_at")),
                ids=ids, own_id=own, season=number_s, number=number_e, stated=stated))
    return _Title(("show", own), plays, bool(plays) or bool(item.get("seasons")))


def _movie(item: Mapping[str, Any], status: str) -> _Title | None:
    """A film is watched once it has a date or sits in the finished list — one
    play, its entry's, which is all one library date can say."""
    own, ids = _own(item.get("movie") or {})
    if own is None:
        return None
    watched = item.get("last_watched_at")
    if not watched and status != sync.COMPLETED_STATUS:
        return _Title(("movie", own), [], True)
    return _Title(("movie", own), [HistoryPlay(base.entry_play_id(own, None, None), "movie",
                                               _epoch(watched), ids=ids, own_id=own)], True)


def _titles(document: Mapping[str, Any], status: str | None = None) -> list[_Title]:
    """Every title a library answer — a whole library or one list of it — names.
    `status` is the list asked for; a whole-library answer says each item's own."""
    out: list[_Title] = []
    for catalogue, media in _MEDIA.items():
        for item in document.get(catalogue) or []:
            if not isinstance(item, dict):
                continue
            listed = str(status or item.get("status") or "")
            if media == "movie":
                found = _movie(item, listed)
            elif listed in sync.WATCHED_STATUSES:
                found = _show(item, listed)
            else:
                found = None
            if found is not None:
                out.append(found)
    return out


def _replacing(titles: Iterable[_Title]) -> dict[tuple[str, str], list[HistoryPlay]]:
    """{title: its plays} for each title that itemized — two items of one entry
    (an anime entry also filed as television) pooled."""
    out: dict[tuple[str, str], list[HistoryPlay]] = {}
    for title in titles:
        if title.itemized:
            out.setdefault(title.key, []).extend(title.plays)
    return out


def _held(titles: Iterable[_Title]) -> set[tuple[str, str]]:
    """The titles a complete read says the library holds watches of: each with a
    play, and each that said nothing per episode (whose stored plays stand)."""
    return {title.key for title in titles if title.plays or not title.itemized}


# ---------------------------------------------------------------------------
# the passes
# ---------------------------------------------------------------------------

async def pass_history(settings: Settings, sink: HistorySink,
                       kept: Mapping[str, Any] | None, *, mode: PassMode) -> dict:
    """One pass of `mode` (the module docstring says what each is)."""
    with span("simkl.history_pass", mode=str(mode)):
        if mode is PassMode.NEWS and (kept or {}).get("activities") is not None:
            return await _news(settings, sink, dict(kept or {}))
        return await _whole(settings, sink, mode)


async def reread_title(settings: Settings, sink: HistorySink, kept: Mapping[str, Any] | None,
                       *, media: str, own_id: str) -> dict:
    """ONE TITLE MADE CURRENT, which for Simkl is its ordinary delta pass made
    whatever the hour: Simkl answers no per-title history worth the call (one
    library date per episode, and its per-title read speaks for one entry of a
    title Simkl may file as several), while the delta names every title whose list
    moved — this one among them if anything about it changed. A source with no
    delta yet to carry on from has nothing to re-read: its first pull is the read."""
    kept = dict(kept or {})
    if kept.get("activities") is None:
        return kept
    with span("simkl.history_reread", media=media):
        return await _news(settings, sink, kept)


async def _whole(settings: Settings, sink: HistorySink, mode: PassMode) -> dict:
    """The documented first pull: the activities snapshot FIRST — the point the
    next delta starts from, so a change landing during the pull is in that delta —
    then the whole library in one call."""
    activities = await sync.fetch_last_activities(settings)
    document = await sync.read_whole_library(settings)
    # A whole library is every episode anybody watched (19k on one account) — a
    # walk for a worker thread, not the loop.
    titles = await anyio.to_thread.run_sync(lambda: _titles(document))
    dated = [play.watched_at for title in titles for play in title.plays
             if play.watched_at is not None]
    await sink.reading(pages=1, plays=sum(len(title.plays) for title in titles),
                       oldest=min(dated) if dated else None)
    if mode is PassMode.FIRST:
        await sink.upsert([play for title in titles for play in title.plays])
    else:
        await sink.replace_titles(_replacing(titles))
    await sink.retire_absent(_held(titles))
    # Every title this read names is one the library holds; it reads only the
    # lists that hold watches, so a title it does not name says nothing.
    await sink.listed({own for _media, own in (title.key for title in titles)}, whole=False)
    logger.info("simkl history: the whole library read (%s), %d title(s), %d play(s)",
                mode, len(titles), sum(len(title.plays) for title in titles))
    return {"activities": activities}


async def _news(settings: Settings, sink: HistorySink, kept: dict) -> dict:
    activities = await sync.fetch_last_activities(settings)
    before = kept["activities"]
    if activities == before:
        return kept
    wanted, _complete = sync.wanted_buckets(activities, before)
    titles: list[_Title] = []
    for catalogue, status, date_from in wanted:
        document = await sync.read_list(settings, catalogue, status, date_from)
        titles.extend(await anyio.to_thread.run_sync(
            lambda document=document, status=status: _titles(document, status)))
    replaced = _replacing(titles)
    if replaced:
        await sink.replace_titles(replaced)
    removed = _removal_moved(before, activities)
    if removed:
        held = {(_MEDIA[catalogue], str(simkl_id))
                for catalogue, simkl_id, _slug in await sync.read_library_ids(settings)}
        await sink.retire_absent(held)
        # The ids-only listing is the whole library, every list a title can sit
        # in — the one read that can say a title has gone from it.
        await sink.listed({own for _media, own in held}, whole=True)
    elif titles:
        # The lists that moved name titles the library holds; a title they do
        # not name says nothing.
        await sink.listed({own for _media, own in (title.key for title in titles)}, whole=False)
    logger.info("simkl history: %d list(s) moved, %d title(s) read again%s", len(wanted),
                len(replaced), "; the library's ids listed for removals" if removed else "")
    return {"activities": activities}


def _removal_moved(before: Mapping[str, Any], now: Mapping[str, Any]) -> bool:
    """Whether Simkl says something left a list since `before` — the one thing a
    delta cannot show, because a title removed is not in any list to be read."""
    return any((before.get(kind) or {}).get("removed_at") != (now.get(kind) or {}).get("removed_at")
               for kind in ("episodes", "movies"))
