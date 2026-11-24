"""Backfilling ONE month that is over from the viewer's stored watch history:
what it would gain, and writing what the viewer ticks.

The tracker only ever grows forward: a month is created when it is reached, and a
month nobody was tracking at the time stays permanently empty (see
rollover.can_initialize). That is the right default — it stops backward month-nav
from silently inventing history — but it leaves an account that started tracking
in July with no January to June at all, and nothing for the ranker import to read
for the first half of the year. A past month's ⤓ Backfill fills it in from the one
record that does go back: the plays every history source has reported
(app/metadata/plays.py), which the app already keeps current
(app/distrakt/history_passes.py). Nothing here calls a service for a history.

WHAT A MONTH IS OFFERED, by the tracker's own rules so the two cannot disagree:
  - each season FINISHED in it — every episode watched by the count the tracker
    settles a season on (`counts.primary_count` over `watch_history.watched_map`,
    in the viewer's source order), on the day it became whole
    (`watch_history.season_completed_map`, the one finish day). Unfloored: a
    viewer's floor is about the run they are in NOW, and a month that is over is
    asked when the season FIRST became whole;
  - each season WATCHED RIGHT THROUGH AGAIN in it — a later run
    (`watch_history.passes`) whose episodes hold the season's whole total and
    that ended in this month. Only a whole run: one that holds part of the
    season says nothing finished. Two runs ending in the same month, or a re-watch
    ending in the month the season first became whole, are ONE record — a month
    records a season completed once;
  - each film watched in it (`watch_history.films_in_month`, the month's own
    hides honoured).
Each is NEW (ticked), REPLACES the record the month holds at the same address
(unticked: an overwrite can undo a correction made by hand, so it takes a
deliberate tick), or IDENTICAL to it — counted, never offered. A re-watch is
unticked whichever it is, because recording a season finished again is the
viewer's call (the tracker's own "finale again — record it in this month too?"
offer asks the same).

NOTHING IS TAKEN OFF A MONTH AND NOTHING IS NOTED. A record the history no longer
backs is the unbacked-verdict question's (lifecycle), wherever it sits; the
backfill only adds and replaces.

NO STORED PLAN. The dialog is the survey drawn; the press surveys AGAIN and writes
what the ticked ADDRESSES name (`Offer.ref`) — so the page never hands back a
record to store, and an address the fresh survey no longer offers is skipped and
said. It is a function of what is stored, so two surveys of an unchanged history
are one offer.

THE BACKFILL WRITES NO PLAY. A film it files is already a play; the month's 🎬
list is written from them, as a month tracked and frozen has its own.
"""
from __future__ import annotations

import enum
import logging
from collections.abc import Collection, Mapping, Sequence
from typing import NamedTuple
from zoneinfo import ZoneInfo

from . import arrival, counts, history_passes, live, watch_history
# The roster is reached through this package's own public surface, the same names
# an outside caller uses, rather than through the modules those names are defined
# in — a backfill has no business knowing which half of the tracker `load_month`
# or `add_month_record` lives in.
from .. import distrakt
from .. import db, providers
from ..metadata import identity as title_identity, labels, plays as stored_plays
from ..providers.base import Media

logger = logging.getLogger(__name__)


class Standing(enum.Enum):
    """What writing one offer would do to the month."""
    NEW = "new"
    REPLACES = "replaces"
    IDENTICAL = "identical"


class Finished(NamedTuple):
    """One season a month records as completed: which title and season, and the
    run number when it is the season watched right through AGAIN (None for the
    season first becoming whole)."""
    key: str
    season: int
    rewatch: int | None


class Offer(NamedTuple):
    """One thing the dialog offers: the ADDRESS the page posts back (`ref`), what
    it is called, what writing it would do, and the record it would write — which
    never leaves the server."""
    ref: str
    title: str
    season: int | None
    standing: Standing
    rewatch: int | None
    record: dict

    @property
    def ticked(self) -> bool:
        """Drawn ticked: only what adds to the month and is not a re-watch."""
        return self.standing is Standing.NEW and self.rewatch is None

    @property
    def film(self) -> bool:
        return self.season is None


class Survey(NamedTuple):
    """One month's offer. `identical` holds the addresses of what the month
    already records exactly as it would be written; `reading` the labels of the
    linked services whose first read of the history has not finished, whose
    plays this survey therefore could not see; and `held` whether that leaves
    nothing to decide from (history_passes.FirstReads.holds) — then nothing is
    offered at all, rather than a month judged from part of a history."""
    month: str
    offers: list[Offer]
    identical: list[str]
    reading: list[str]
    held: bool = False


class Applied(NamedTuple):
    """What a press wrote: seasons and films, the ticked addresses the fresh
    survey no longer offered, and those of them now identical to the month."""
    seasons: int
    films: int
    gone: int
    already: int


# ---------------------------------------------------------------------------
# the decision — pure, over a watch state
# ---------------------------------------------------------------------------

def _whole(episodes: Sequence[int], total: int) -> bool:
    return total > 0 and len(set(episodes)) >= total


def due(state: dict, month_key: str, tz: ZoneInfo) -> list[tuple[str, int]]:
    """The seasons of `state` that may have finished in `month_key` — became whole
    in it, or have a later run ending in it — the ones whose episode totals the
    decision needs. Asked before the totals so only these are looked up."""
    finished = watch_history.season_completed_map(state, tz)
    out = []
    for key, entry in (state.get("shows") or {}).items():
        for season_s in entry.get("seasons") or {}:
            season = int(season_s)
            day = finished.get((key, season), "")
            runs = watch_history.passes(state, key, season, tz)
            if day[:7] == month_key or any(
                    run.last[:7] == month_key and run.last > day for run in runs):
                out.append((key, season))
    return out


def finished_in(state: dict, month_key: str, tz: ZoneInfo, order: Sequence[str],
                totals: Mapping[tuple[str, int], int]) -> list[Finished]:
    """THE ONE DECISION: the seasons `month_key` records as completed, from an
    UNFLOORED watch state and each season's episode total (`totals`; a season
    with none is never finished — the module docstring says why each)."""
    became = watch_history.season_completed_map(state, tz)
    watched = watch_history.watched_map(state)
    out = []
    for (key, season), total in totals.items():
        if not total:
            continue
        day = became.get((key, season), "")
        count = counts.primary_count(watched.get((key, season)), order)
        if day[:7] == month_key and count >= total:
            out.append(Finished(key, season, None))
            continue
        again = [number for number, run in enumerate(
                     watch_history.passes(state, key, season, tz), start=1)
                 if run.last[:7] == month_key and run.last > day
                 and _whole(run.episodes, total)]
        if again:
            out.append(Finished(key, season, again[-1]))
    return out


def _address(record: dict) -> tuple:
    """What add_month_record would write this record OVER, if anything — kind,
    identity and season, which is how a month's records are addressed."""
    key = distrakt.record_key(record)
    return (str(record.get("kind")), key.media, key.match_source, key.match_id,
            int(record.get("season") or 0))


def _season_standing(record: dict, held: Mapping[tuple, dict]) -> Standing:
    """A COMPLETED record the month holds at the record's address with the same
    count and total is the record again; any other at that address is replaced."""
    found = held.get(_address(record))
    if found is None:
        return Standing.NEW
    same = (int(found.get("watched") or 0), int(found.get("total") or 0))
    return (Standing.IDENTICAL if same == (record["watched"], record["total"])
            else Standing.REPLACES)


def _film_standing(film: dict, held: Mapping[str, dict]) -> Standing:
    found = held.get(str(film["key"]))
    if found is None:
        return Standing.NEW
    return Standing.IDENTICAL if found == film else Standing.REPLACES


def season_ref(key: str, season: int) -> str:
    """How the dialog names one season it offers: the title's key and the
    season, and nothing a lookup could be aimed with."""
    return f"{key}|{int(season)}"


# ---------------------------------------------------------------------------
# the survey — the reads around the decision
# ---------------------------------------------------------------------------

async def survey(user_id: int, settings, month_key: str) -> Survey:
    """What backfilling `month_key` would do, WITHOUT writing any of it.

    Its reads: the titles the month's show plays are filed under, their whole
    histories (`watch_history.load_state`, every source's every play), each due
    season described by `arrival.describe` — the same for every way onto the
    tracker, the title store's totals first — and the month's own records and
    films. Its one decision is `finished_in`.
    """
    distrakt.parse_month_key(month_key)  # a malformed key is refused here, not read as none
    reads = await history_passes.first_reads(settings, user_id)
    found = providers.history_sources()
    reading = [found[name].label for name in reads.owed]
    if reads.holds:
        return Survey(month_key, [], [], reading, held=True)
    tz = watch_history.viewer_tz(settings)
    first, last = watch_history.month_bounds(month_key)
    start, end = watch_history.span_epochs(first, last)
    order = await watch_history.history_sources(settings, user_id)
    every_source = list(providers.history_sources())

    def titles(conn: db.Connection) -> list[watch_history.Wanted]:
        keys = stored_plays.shows_played_between(conn, user_id, every_source, start, end)
        ids = title_identity.every_ids(conn, keys)
        return [watch_history.Wanted(key, ids.get(key) or {}) for key in sorted(keys)]

    state = await watch_history.load_state(user_id, await db.run(titles))
    wanted = due(state, month_key, tz)
    described = await _described(user_id, settings, wanted)
    finished = finished_in(state, month_key, tz, order,
                           {address: total for address, (_record, total) in described.items()})

    held_records = {_address(record): record for record in await distrakt.month_records(
        user_id, month_key, [distrakt.RecordKind.COMPLETED])}
    offers, identical = [], []
    for found in finished:
        record, total = described[(found.key, found.season)]
        planned = _completed_record(record, total)
        try:
            standing = _season_standing(planned, held_records)
        except ValueError:
            # Named by no shared id the tracker files records under: there is no
            # address to write it at, so it is not offered (record_key says why).
            continue
        ref = season_ref(found.key, found.season)
        if standing is Standing.IDENTICAL:
            identical.append(ref)
            continue
        offers.append(Offer(ref, str(planned.get("title") or ""), found.season,
                            standing, found.rewatch, planned))

    doc = await distrakt.load_month(user_id, month_key)
    # AN OPEN MONTH HOLDS NO FILM LIST: it works its films out from the plays on
    # every load. Closing it (which a press does) keeps only what is written, so
    # every film it shows is offered as new.
    held_films = ({str(film.get("key") or ""): film for film in doc.get("movies") or ()}
                  if doc and doc.get("closed") else {})
    for film in await watch_history.films_in_month(user_id, month_key, tz):
        standing = _film_standing(film, held_films)
        if standing is Standing.IDENTICAL:
            identical.append(str(film["key"]))
            continue
        offers.append(Offer(str(film["key"]), _film_label(film), None, standing, None, film))

    offers.sort(key=lambda offer: (offer.film, offer.title.casefold(), offer.season or 0))
    return Survey(month_key, offers, identical, reading)


async def _described(user_id: int, settings,
                     wanted: Sequence[tuple[str, int]]) -> dict[tuple[str, int], tuple[dict, int]]:
    """{(key, season): (the record arrival.describe files it as, its episode
    total)} for every due season — a season whose lookup failed has total 0 and
    is finished nowhere. Each record carries every id the store knows for its
    title and the store's name for it, as a history play names a title by its
    key alone."""
    if not wanted:
        return {}
    keys = sorted({key for key, _season in wanted})

    def words(conn: db.Connection) -> tuple[dict, dict]:
        return title_identity.every_ids(conn, keys), labels.title_words(conn, keys)

    ids, names = await db.run(words)
    arrivals = await arrival.describe(
        settings, [{"media": Media.SHOW, "ids": dict(ids.get(key) or {}),
                    "title": (names.get(key) or ("", None))[0], "season": int(season)}
                   for key, season in wanted],
        order=await live.totals_order(user_id))
    return {address: (arrived.record, int(arrived.detail.get("total") or 0))
            for address, arrived in zip(wanted, arrivals)}


def _film_label(film: dict) -> str:
    text = str(film.get("title") or "Untitled")
    return f"{text} ({film['year']})" if film.get("year") else text


def _completed_record(described: dict, total: int) -> dict:
    """One finished, described season as that month's COMPLETED record.

    The kind is stated outright rather than left to be worked out later: this row
    exists precisely because the history proves every episode was watched by the
    month's end, which is the whole of what "completed in M" means.

    watched == total by construction, for the same reason, and a settled record's
    counts are never recomputed — so writing anything else would render as a
    part-watched season forever.
    """
    return {
        **described,
        "kind": distrakt.RecordKind.COMPLETED,
        "abandoned_form": None,
        "watched": total,
        "total": total,
        "added_by": distrakt.ADDED_BY_HISTORY,
    }


# ---------------------------------------------------------------------------
# the press
# ---------------------------------------------------------------------------

async def apply(user_id: int, settings, month_key: str, chosen: Collection[str]) -> Applied:
    """Survey `month_key` again and write what `chosen` — the dialog's ticked
    addresses — names: each season record upserted at its own address (a record
    the month holds that the offer does not name is left exactly where it is),
    the month closed, then each film put onto its list.

    RECORD BY RECORD, NEVER MONTH BY MONTH: handing save_month a whole doc
    replaces a month's records with the doc's, which is why the month is closed
    through its own verb and its films written one at a time (add_month_movie
    says why). Closed BEFORE the films, because a film list is a closed month's
    own record and an open month's is worked out on every load.

    A MONTH THAT GAINS NOTHING IS NOT TOUCHED: a press whose every address has
    gone is no reason to create or close a month nobody tracked.
    """
    return await _write(user_id, month_key, await survey(user_id, settings, month_key), chosen)


async def fill(user_id: int, settings, month_key: str, *,
               also: Collection[str] = ()) -> Applied:
    """Backfill `month_key` with everything its dialog would draw ticked, and the
    addresses `also` names whatever their tick — the dialog's press without the
    dialog, made by a finished season's "Fill in that month" on the tracker's
    list (routes' api_distrakt_fill_month).

    THAT SEASON RIDES IN `also` because it is the reason for the press: the
    dialog draws a season watched right through again unticked, and the season
    the row names is written either way. Everything else is the dialog's own
    default, so filling a month from a row and from its page's dialog, ticks
    untouched, write the same records. One survey, as the dialog's press makes."""
    found = await survey(user_id, settings, month_key)
    return await _write(user_id, month_key, found,
                        [*(offer.ref for offer in found.offers if offer.ticked), *also])


async def _write(user_id: int, month_key: str, found: Survey,
                 chosen: Collection[str]) -> Applied:
    """Write what `chosen` names of `found` onto `month_key` — `apply`'s rules."""
    offered = {offer.ref: offer for offer in found.offers}
    picked = [offered[ref] for ref in dict.fromkeys(chosen) if ref in offered]
    unmatched = set(chosen) - set(offered)
    already = len(unmatched & set(found.identical))
    seasons = [offer for offer in picked if not offer.film]
    films = [offer for offer in picked if offer.film]
    for offer in seasons:
        await distrakt.add_month_record(user_id, month_key, offer.record)
    if picked:
        await distrakt.set_month_closed(user_id, month_key)
    for offer in films:
        await distrakt.add_month_movie(user_id, month_key, offer.record)
    logger.info("distrakt backfill: user %s, %s, %d season(s), %d film(s), %d gone",
                user_id, month_key, len(seasons), len(films), len(unmatched) - already)
    return Applied(len(seasons), len(films), len(unmatched) - already, already)
