"""Trakt's history pass: one person's whole watch log, kept current.

Trakt keeps a LOG — every viewing is a history entry with an id of its own — so a
play is stored by that id and the store holds exactly the entries Trakt holds.
Three passes (base.PassMode), each a different question:

  FIRST, THE WHOLE LOG, RESUMABLY. Pages newest first, each one stored before the
  next is asked for, and the point it reached kept after it (`resume`): cut short,
  the next pass carries on from there and can neither miss a play nor store one
  twice. Before the first page, what the NEXT pass compares against is taken —
  the activity gate and both play-count sweeps — so a change made while the log
  is being read is a change the first ordinary pass sees.

  NEWS, WHAT CHANGED. The gate first (one call); unchanged, that is the pass. Then
  the log since the newest stored play, less a day, stored by entry id (the day
  read again writes nothing); then the play-count sweeps, compared with the
  PREVIOUS sweep — never with the stored plays, which disagree with Trakt's own
  counter for some titles for ever (MEASURED: 13 of one viewer's 1,066 shows, by
  as much as six plays) — and each title whose count moved has its own history
  read and REPLACES what is stored for it. That covers what the log alone cannot
  say: a play removed, a backdated add, a re-dated one.

  WHOLE, EVERYTHING AGAIN. The log read whole into memory, then stored as exactly
  what Trakt holds — every title read replaced, every title stored and not read
  emptied. Nothing is written until the read is complete, so cut short it has
  changed nothing.

EVERY PAGE IS ASKED FOR BY INSTANT, NOT BY PAGE NUMBER (`_log`). A page number is
an offset, and an offset moves when a play is removed part-way through a read —
skipping a play no later page will ever show. `end_at` names an instant instead,
and Trakt answers it INCLUSIVELY (MEASURED 2026-11-12: the four plays a bulk add
filed at 17:07:00 all came back for end_at=17:07:00), so the next page starts at
the oldest instant the last one reached and the plays it shares with that page
are stored again as themselves. One instant can hold more plays than a page (a
"watched on this day" add files them all at one second: 90 instants of one
viewer's log carry 20 or more each), so a page that reached no older instant is
followed by the next page OF THAT INSTANT.

A PASS SPENDS AT MOST HALF A PERSON'S READS. Trakt allows each person 500 reads
in five minutes and every page they load spends from the same 500; a history
read is a hundred pages and more, so every read a pass makes is paced at half of
transport.GET_LIMIT (`_paced`) and the pages keep the rest. An account too large
for one window carries on in the next, which costs only time.

A FAILURE RAISES, as every read in sync.py does. What a pass wrote before it
stays — every write is true on its own — and what it keeps (`kept`) is only ever
advanced past what it confirmed.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator, Mapping
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

import anyio.to_thread

from ... import http_pool
from ...config import Settings
from ...perftrace import span
from ..base import HistoryPlay, HistorySink, PassMode, PlayCounts
from . import _ids, sync, transport

logger = logging.getLogger(__name__)

# A HISTORY PAGE HOLDS 250. Trakt clamps `limit` there whatever is asked for
# (MEASURED: 106 pages for 26,353 plays) — and the page count it answers with is
# what decides when a read is over (`_log`), so a different clamp later reads
# more pages rather than fewer plays.
PAGE = 250

# HALF A PERSON'S READS, for every read a pass makes: transport.GET_LIMIT is what
# this app allows one person in Trakt's five-minute window, and a pass leaves the
# other half to whatever pages that person loads meanwhile. Half the up-front
# burst too, so a pass starting does not empty the bucket a page's own reads
# leave from.
PASS_GET_LIMIT = transport.GET_LIMIT // 2
PASS_GET_BURST = transport.GET_BURST // 2

# How far back a pass reads before the newest play it has: a day, so a play
# Trakt filed late (a scrobble that reached it after a later one) is not
# missed. What it reads again is stored as itself, which writes nothing.
_OVERLAP_SECONDS = 86_400

# The count a NEWS pass keeps for a title whose count it could not trust (a new
# play the counter may not show yet, or a re-read that failed): one no sweep
# reports, so the next sweep finds it moved whatever it says — and finds it moved
# too when the title is gone from the sweep, which a title with no count kept at
# all would not be (`_news`).
_UNSETTLED = -1

# One pacer per person, keyed by a digest of their token like transport's own
# buckets, and dropped once full for the same reason (a token rotates; the
# process runs for weeks).
_pass_pacers: dict[str, http_pool.Pacer] = {}


async def _paced(settings: Settings) -> None:
    """Wait for this person's pass to be allowed one more read."""
    for idle in [key for key, pacer in _pass_pacers.items() if pacer.full()]:
        del _pass_pacers[idle]
    key = hashlib.sha256(settings.trakt_access_token.encode()).hexdigest()
    pacer = _pass_pacers.get(key)
    if pacer is None:
        pacer = _pass_pacers[key] = http_pool.Pacer(
            "trakt history pass", limit=PASS_GET_LIMIT, period=transport.GET_PERIOD,
            burst=PASS_GET_BURST)
    wait = pacer.claim(float("inf"))
    if wait:
        await asyncio.sleep(wait)


# ---------------------------------------------------------------------------
# reading the log
# ---------------------------------------------------------------------------

def _instant(watched_at: str) -> float:
    return datetime.fromisoformat(str(watched_at).replace("Z", "+00:00")).timestamp()


def _epoch(watched_at: Any) -> int | None:
    try:
        return int(_instant(watched_at))
    except (TypeError, ValueError):
        return None


def _stamp(epoch: int) -> str:
    """An instant in the spelling Trakt writes its own."""
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


async def _page(settings: Settings, path: str, params: dict) -> tuple[list[dict], int | None]:
    """One page of a history read, and how many pages Trakt says the read has."""
    await _paced(settings)
    url = f"{transport.API_BASE}/{path}?{urlencode(params)}"
    resp = await transport.send_or_unavailable(
        transport.shared_client(), "GET", url,
        headers=transport.api_headers(settings, paginate=False))
    if resp.status_code != 200:
        logger.warning("trakt history %s: HTTP %s: %s", path, resp.status_code, resp.text[:200])
        raise transport.TraktError(f"Trakt API returned HTTP {resp.status_code}.",
                                   resp.status_code)
    try:
        events = resp.json()
    except ValueError:
        raise transport.TraktError("Trakt API returned an unreadable response.") from None
    try:
        pages = int(resp.headers.get("x-pagination-page-count") or 0) or None
    except (TypeError, ValueError):
        pages = None
    return (events if isinstance(events, list) else []), pages


async def _log(settings: Settings, path: str, *, start_at: str | None = None,
               resume: Mapping[str, Any] | None = None
               ) -> AsyncIterator[tuple[list[dict], dict | None]]:
    """Every page of a history read, newest first: (its entries, where the read
    goes on from after it — None once it is over). `resume` is a point an
    earlier read reached; `start_at` bounds the read at its oldest.

    ASKED BY INSTANT (the module docstring says why): a full page whose oldest
    entry is older than the instant it was asked up to goes on from that oldest
    instant, page 1 — Trakt's `end_at` is inclusive, so nothing at it is skipped;
    a full page that reached no older instant goes on to the next page of the
    same instant. A read is over when Trakt says this was its last page, or a page
    comes back empty."""
    end_at = (resume or {}).get("end_at")
    number = int((resume or {}).get("page") or 1)
    while True:
        params = {"limit": str(PAGE), "page": str(number)}
        if start_at:
            params["start_at"] = start_at
        if end_at:
            params["end_at"] = end_at
        events, pages = await _page(settings, path, params)
        last = (not events or (number >= pages if pages is not None
                               else len(events) < PAGE))
        if last:
            yield events, None
            return
        oldest = min((event["watched_at"] for event in events), key=_instant)
        after = ({"end_at": oldest, "page": 1}
                 if end_at is None or _instant(oldest) < _instant(end_at)
                 else {"end_at": end_at, "page": number + 1})
        yield events, after
        end_at, number = after["end_at"], after["page"]


def _play(event: Mapping[str, Any]) -> HistoryPlay | None:
    """One history entry as a play: Trakt's own id for the entry, and its own id
    for the title. None for an entry that names no Trakt title or no episode."""
    kind = event.get("type")
    if kind == "episode":
        body, media = event.get("show") or {}, "show"
        episode = event.get("episode") or {}
        season, number = episode.get("season"), episode.get("number")
        if season is None or number is None:
            return None
    elif kind == "movie":
        body, media, season, number = event.get("movie") or {}, "movie", None, None
    else:
        return None
    ids = _ids.normalize(body.get("ids"))
    own = ids.get("trakt")
    if own in (None, "") or event.get("id") is None:
        return None
    return HistoryPlay(str(event["id"]), media, _epoch(event.get("watched_at")), ids=ids,
                       own_id=str(int(own)),
                       season=None if season is None else int(season),
                       number=None if number is None else int(number))


def _plays(events) -> list[HistoryPlay]:
    return [play for event in events if (play := _play(event)) is not None]


async def _read(settings: Settings, path: str, **bounds) -> list[HistoryPlay]:
    """A whole history read, into memory."""
    out: list[HistoryPlay] = []
    async for events, _after in _log(settings, path, **bounds):
        out.extend(_plays(events))
    return out


def _title_path(media: str, own: str) -> str:
    return f"users/me/history/{'shows' if media == 'show' else 'movies'}/{own}"


# ---------------------------------------------------------------------------
# the gate and the counts
# ---------------------------------------------------------------------------

def _gate(activities: Mapping[str, Any]) -> dict:
    """What the gate compares: when Trakt last changed this person's episode and
    film history. A play removed moves the same stamp as a play added (MEASURED:
    removing a season's plays moved `episodes.watched_at`; Trakt keeps no
    "removed" stamp for history at all)."""
    return {kind: ((activities or {}).get(kind) or {}).get("watched_at")
            for kind in ("episodes", "movies")}


_COUNT_KINDS = {"show": "shows", "movie": "movies"}


async def _counts(settings: Settings) -> dict[str, PlayCounts]:
    """Both play-count sweeps, by media."""
    return {media: await sync.fetch_play_counts(settings, kind=kind,
                                                paced=lambda: _paced(settings))
            for media, kind in _COUNT_KINDS.items()}


async def _snapshot(settings: Settings) -> dict:
    """What the next NEWS pass compares against — the gate and both sweeps — as
    they stand BEFORE a whole read begins, so a change landing during it is one
    that pass sees. A sweep that lost a page is not a snapshot: compared later,
    every title on the lost page would read as having lost its plays."""
    await _paced(settings)
    gate = _gate(await sync.fetch_last_activities(settings))
    counts = await _counts(settings)
    if not all(sweep.complete for sweep in counts.values()):
        raise transport.TraktError("Trakt's play counts could not be read whole.")
    return {"gate": gate, "counts": {media: dict(sweep.counts) for media, sweep in counts.items()}}


def _moved(before: Mapping[str, Mapping[str, int]],
           now: Mapping[str, PlayCounts]) -> set[tuple[str, str]]:
    """The titles whose play count moved since the previous sweep: a count that
    changed either way, a title new to the sweep, and — only where this sweep is
    whole — a title gone from it, which is what a title's last play removed looks
    like (Trakt stops listing it rather than listing it at zero). A media the
    previous sweep has no answer for at all compares nothing."""
    moved: set[tuple[str, str]] = set()
    for media, sweep in now.items():
        if media not in before:
            continue
        held = before[media]
        moved |= {(media, own) for own, plays in sweep.counts.items() if held.get(own) != plays}
        if sweep.complete:
            moved |= {(media, own) for own in held if own not in sweep.counts}
    return moved


# ---------------------------------------------------------------------------
# the passes
# ---------------------------------------------------------------------------

async def pass_history(settings: Settings, sink: HistorySink,
                       kept: Mapping[str, Any] | None, *, mode: PassMode) -> dict:
    """One pass of `mode` (the module docstring says what each is)."""
    kept = dict(kept or {})
    with span("trakt.history_pass", mode=str(mode)):
        if mode is PassMode.FIRST:
            return await _first(settings, sink, kept)
        if mode is PassMode.WHOLE:
            return await _whole(settings, sink)
        return await _news(settings, sink, kept)


async def reread_title(settings: Settings, sink: HistorySink, kept: Mapping[str, Any] | None,
                       *, media: str, own_id: str) -> dict:
    """ONE TITLE'S OWN HISTORY, read whole and REPLACING what is stored for it —
    which is how a stored date nothing else will correct is corrected (a bulk
    "watched on this day" add Trakt has since undone leaves the log's plays where
    they were; this restates the title as Trakt holds it now). One call for most
    titles, paged by instant past a page. What is kept is left as it was: the next
    ordinary pass compares Trakt's counts with ITS previous sweep, which this
    read does not touch."""
    with span("trakt.history_reread", media=media):
        found = await _read(settings, _title_path(media, own_id))
        await sink.replace_titles({(media, str(own_id)): found})
    return dict(kept or {})


async def _first(settings: Settings, sink: HistorySink, kept: dict) -> dict:
    if "counts" not in kept:
        kept = {**await _snapshot(settings), "resume": None}
        await sink.checkpoint(kept)
    pages = 0
    oldest: int | None = None
    # By id: a page asked by instant repeats the plays it shares with the page
    # before it (the module docstring), and a count of entries would count them
    # twice.
    seen: set[str] = set()
    async for events, after in _log(settings, "users/me/history", resume=kept.get("resume")):
        found = _plays(events)
        pages = pages + 1
        seen.update(play.play_id for play in found)
        oldest = _oldest(found, oldest)
        await sink.reading(pages=pages, plays=len(seen), oldest=oldest)
        if found:
            await sink.upsert(found)
        if after is None:
            break
        kept["resume"] = after
        await sink.checkpoint(kept)
    kept.pop("resume", None)
    logger.info("trakt history: the first read stored %d play(s) over %d page(s)", len(seen),
                pages)
    return kept


def _by_title(plays: list[HistoryPlay]) -> dict[tuple[str, str], list[HistoryPlay]]:
    titles: dict[tuple[str, str], list[HistoryPlay]] = {}
    for play in plays:
        titles.setdefault((play.media, play.own_id), []).append(play)
    return titles


def _oldest(found: list[HistoryPlay], before: int | None) -> int | None:
    """The oldest dated instant among `found` and `before`."""
    dated = [play.watched_at for play in found if play.watched_at is not None]
    if before is not None:
        dated.append(before)
    return min(dated) if dated else None


async def _whole(settings: Settings, sink: HistorySink) -> dict:
    snapshot = await _snapshot(settings)
    found: list[HistoryPlay] = []
    seen: set[str] = set()
    pages, oldest = 0, None
    async for events, _after in _log(settings, "users/me/history"):
        page = _plays(events)
        found.extend(page)
        seen.update(play.play_id for play in page)
        pages, oldest = pages + 1, _oldest(page, oldest)
        await sink.reading(pages=pages, plays=len(seen), oldest=oldest)
    # Every play of a whole history, on a worker thread rather than the loop.
    titles = await anyio.to_thread.run_sync(lambda: _by_title(found))
    await sink.replace_titles(titles)
    await sink.retire_absent(titles)
    logger.info("trakt history: read whole again, %d title(s)", len(titles))
    return snapshot


async def _news(settings: Settings, sink: HistorySink, kept: dict) -> dict:
    await _paced(settings)
    gate = _gate(await sync.fetch_last_activities(settings))
    if kept.get("gate") == gate and "counts" in kept:
        return kept
    newest = await sink.newest()
    start_at = None if newest is None else _stamp(newest - _OVERLAP_SECONDS)
    found = await _read(settings, "users/me/history", start_at=start_at)
    if found:
        await sink.upsert(found)
    counts = await _counts(settings)
    before = kept.get("counts") or {}
    moved = sorted(_moved(before, counts))
    replaced: dict[tuple[str, str], list[HistoryPlay]] = {}
    unread: set[tuple[str, str]] = set()
    for media, own in moved:
        try:
            replaced[(media, own)] = await _read(settings, _title_path(media, own))
        except transport.TraktError as exc:
            if transport.is_credential_failure(exc):
                raise
            logger.warning("trakt history: %s %s could not be read again: %s", media, own, exc)
            unread.add((media, own))
    if replaced:
        await sink.replace_titles(replaced)
    logger.info("trakt history: %d new or re-read play(s) since %s; %d title(s) moved, %d "
                "re-read", len(found), start_at, len(moved), len(replaced))
    # WHAT THE NEXT PASS COMPARES AGAINST. A sweep that lost a page keeps the
    # previous one AND the previous gate, so the next pass asks again rather than
    # being gated out of finding what that page held. A title whose re-read
    # failed keeps no count, so the next sweep re-reads it. And so does every
    # title the log showed a NEW play of — one dated after the newest this pass
    # began with: Trakt's counter can lag its log by seconds (MEASURED, a season
    # marked watched appeared in the log at once and in the count some seconds
    # later), and a count stored mid-lag could equal the count after the plays
    # were taken away again, so that change would never be seen. Such a title
    # keeps `_UNSETTLED` rather than no count: dropped, a title whose every play
    # was then removed before the next pass would be in neither that pass's
    # previous counts nor its sweep, `_moved` would never name it, and its plays
    # would stand until a whole re-read. The day read again is not new: its
    # titles' counts were settled by the pass that first saw it, and re-reading
    # them would re-read every title watched in the last day on every pass.
    if not all(sweep.complete for sweep in counts.values()):
        return {**kept, "counts": before}
    touched = {(play.media, play.own_id) for play in found
               if newest is None or (play.watched_at or 0) > newest} | unread
    return {"gate": gate,
            "counts": {media: {**{own: plays for own, plays in sweep.counts.items()},
                               **{own: _UNSETTLED for kind, own in touched if kind == media}}
                       for media, sweep in counts.items()}}
