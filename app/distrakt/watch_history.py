"""The tracker's reading of one viewer's watch history: what each history source
says they have watched, shaped for the counts, dates and questions a month draws.

THE PLAYS ARE STORED ELSEWHERE AND KEPT CURRENT ELSEWHERE. Every play a source
reports is a row of `watch_plays` (app/metadata/plays.py), and a source's rows
are kept current by its own pass, started by the viewer's visits and at most
hourly (app/distrakt/history_passes.py). This module reads them — it makes no
call to any service and writes no play a service reported. Its one write of a
play is the app's own: a film the viewer says they watched (`record_film`).

THE STATE IS ONE SHAPE FOR EVERY READER, built per request for the titles the
caller names (`load_state`), never stored:

    {shows:  {key: {ids: {...},
                    seasons: {season: {source: {episode: watched_at}}},
                    plays:   {season: {source: {episode: [watched_at, ...]}}},
                    watched_all: [source, ...],
                    answered: [source, ...]}},
     movies: {key: {ids, title, year, watched_at, source, plays: [(watched_at, source)]}},
     hides:  {(month, key): epoch seconds}}

`watched_at` is the UTC instant as text ("" when the day is unknown). `seasons`
holds each episode's LATEST play per source — most readers below ask "watched,
and when last". `plays` holds EVERY play of each episode per source, oldest
first (undated first): how many times one was watched and on which days
(`season_plays`, `times_watched`), the day a season became whole
(`became_whole`) and where one run through it ended and the next began
(`passes`) are questions the latest play cannot answer. It is the same
facts, so the two are built in one pass and floored by one rule
(`apply_history_floor`). A source read from the tracker's old record has a
latest play per episode and no plays: it never kept a log. The pure readers
(watched_map, season_completed_map, movies_in_range, ...) read only this, so
what a source is and how it is stored stay this module's business.

TWO SOURCES ARE KEPT APART, NEVER MATCHED. Each source's episodes per season are
its own (`seasons[season][source]`), because the point of reading two services is
that they can legitimately know different things: unioning them would invent a
viewing nobody reported, and picking one would hide the disagreement that is the
only honest thing to show (app/distrakt/counts.py owns what to do with it).

A SOURCE WHOSE FIRST READ HAS NOT FINISHED IS READ FROM THE TABLES THE PLAYS
REPLACE. A source's plays are authoritative once its first pass has read its
whole history (watch_sweeps.completed_at); until then a half-read history would
draw a season half-watched, so that source is read from the tracker's old record
of it (distrakt_show_progress, distrakt_movie_watches), which nothing writes any
more and which goes with the tables. A source with no remote history (the app's
own plays) has no first read, and its plays are always its whole story.

WHAT A SOURCE ANSWERS ABOUT. A source read from its plays has read its whole
history, so a season it holds nothing of is a season it has seen none of — but
only of a title it speaks about: one it holds any play of, or, for a source that
logs every viewing, one whose record carries that source's own id (a log that
identifies the title and holds no play of it has seen none of it). A source that
keeps one date per episode (Simkl's library) speaks only about the titles it
holds: its ids reach the tracker from the calendar for titles never put in that
library (app/distrakt/removals.py measured it), so an id alone is not a zero.
That is what a settled verdict is checked against (`answered`, `season_counts`):
a service that retracted a season says zero, one that never spoke says nothing.
THE PRICE, PAID KNOWINGLY: a title wholly unmarked at a library-date source leaves
that source saying nothing rather than zero, so a verdict only it backed is not
questioned by it (lifecycle.unbacked_verdicts) — the stored plays cannot tell a
library that still holds the title from one that dropped it. Reading every
calendar id as a zero instead would split rows across a whole roster.

WHAT A ROW DRAWS AS A ZERO is narrower: a source that HOLDS PLAYS of the title
answers zero for each season the row asks about and each season another source
holds — it has read its whole history, it knows the title, and it has none of
that season. An own id alone draws no zero: a log's silence about a title it
holds nothing of is drawn as silence, not as a split against the other service.
The tracker's old record drew zeros by different and unrepeatable rules — Trakt's
progress record listed whichever seasons Trakt's own catalogue numbered for a
show, watched or not, and a library's zeros were filled for the seasons present
on the day it was last read whole — so MEASURED on a copy of dev against it (user
1, 79 rows) twelve rows draw a zero differently, each of those two kinds, and
none a count of anything watched.

A TRACKED TITLE'S PLAYS ARE THOSE UNDER ITS KEY, OR UNDER ITS OWN SERVICE IDS. A
service re-points its shared ids and never its own: Simkl moved The Great British
Bake Off between TMDB's two titles, and its plays stopped reaching the season the
tracker held. So a play of an entry whose own id exactly one asked-about title
holds is that title's, wherever the store files the entry (`_owned_by`).
"""
from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import arrival, counts, film_snapshots, history_passes, naming, store
from .store import ID_COLUMNS, record_key
from .. import db, providers
from ..metadata import (descriptions, identity as title_identity, labels,
                        plays as stored_plays)
from ..perftrace import span
from ..providers.base import ItemKey, Media, collect_ids, parse_item_key
from ..sources import prefs as source_prefs

logger = logging.getLogger(__name__)

# Where an entry names the sources that reported the WHOLE TITLE watched without
# itemizing any of it. Only the tracker's old record holds such a claim (a
# service that filed a finished show under a "completed" list carrying counts
# and no episodes); how many episodes it comes to per season is settled where
# the totals are (watched_map, app/distrakt/counts.py).
_WATCHED_ALL = "watched_all"

# Where an entry names the sources that speak about the title — asked and
# answered, whether or not they had anything watched (the module docstring says
# which). A source with a slot or a whole-title claim speaks by having it.
_ANSWERED = "answered"

# Where a state carries the sources a waited-for pass could not read this time,
# and the films hidden from a month. Neither is stored here: the first describes
# one request, the second is the tracker's table (distrakt_month_film_hides).
_UNREADABLE = "unreadable"
_HIDES = "hides"

# Where an entry keeps every play of each episode (the module docstring's shape).
_PLAYS = "plays"

# THE TRACKER'S OLD RECORD's two season numbers that are not seasons: a title
# the service was asked about and had nothing watched of (-1), and a service's
# claim that the whole title was watched (-2). Read only, from a source whose
# first read has not finished; nothing writes them any more.
_OLD_NO_SEASONS = -1
_OLD_ALL_SEASONS = -2

# The source an old row with no source named was written by — every row before
# the record was per source was this one's, which is what its migration wrote.
_OLD_DEFAULT_SOURCE = "trakt"

# One spelling for an instant: the one Trakt writes its own in, so a stored day
# and a reported one read the same.
_STAMP = "%Y-%m-%dT%H:%M:%S.000Z"


def _stamp(epoch: int | None) -> str:
    return "" if epoch is None else datetime.fromtimestamp(int(epoch), timezone.utc).strftime(_STAMP)


# ---------------------------------------------------------------------------
# which titles a reader asks about
# ---------------------------------------------------------------------------

class Wanted(NamedTuple):
    """One title a reader asks about: its key, the ids its records carry (each
    source's own id among them — what places a play by the own-id rule), and the
    seasons its records are about."""
    key: str
    ids: Mapping[str, object]
    seasons: frozenset[int] = frozenset()


def wanted(records: Iterable[Mapping]) -> list[Wanted]:
    """The titles `records` (tracker rows, or anything carrying a key and ids)
    are about, one per title, their ids and seasons merged."""
    by_key: dict[str, tuple[dict, set[int]]] = {}
    for record in records or ():
        key = str(record.get("key") or record_key(dict(record)))
        ids, seasons = by_key.setdefault(key, ({}, set()))
        ids.update({name: value for name, value in (record.get("ids") or {}).items()
                    if value not in (None, "")})
        if record.get("season") is not None:
            seasons.add(int(record["season"]))
    return [Wanted(key, ids, frozenset(seasons)) for key, (ids, seasons) in by_key.items()]


def _owned_by(titles: Iterable[Wanted], sources: Iterable[str],
              media: str) -> dict[tuple[str, str], str]:
    """{(source, its own id): the key of the one asked-about title of `media`
    holding it} — for every own id EXACTLY ONE of them holds: an id two titles
    hold says nothing about which of them a play is (the title store's own rule
    for a lower id joining a title, identity.settle).

    ONE MEDIUM AT A TIME, because a service numbers its shows and its films apart:
    Trakt's show 123 and Trakt's film 123 are two titles, and a reader asking
    about a film and a show at once must not hand a play of one to the other."""
    holders: dict[tuple[str, str], set[str]] = {}
    names = set(sources)
    for title in titles:
        if not str(title.key).startswith(f"{media}:"):
            continue
        for source in names:
            own = (title.ids or {}).get(source)
            if own not in (None, ""):
                holders.setdefault((source, str(own)), set()).add(title.key)
    return {own: next(iter(keys)) for own, keys in holders.items() if len(keys) == 1}


# ---------------------------------------------------------------------------
# the load
# ---------------------------------------------------------------------------

def _from_plays(sweeps: Mapping[str, history_passes.Sweep]) -> tuple[list[str], list[str]]:
    """(the sources read from their plays, the sources read from the old record):
    a source's plays are its whole story unless it has a remote history whose
    first read has not finished (the module docstring)."""
    plays, old = [], []
    for name, source in providers.history_sources().items():
        sweep = sweeps.get(name)
        if not source.declared.has_remote_pass or (sweep is not None
                                                   and sweep.completed_at is not None):
            plays.append(name)
        else:
            old.append(name)
    return plays, old


def _entry(shows: dict, key: str) -> dict:
    return shows.setdefault(key, {"ids": {}, "seasons": {}})


def _fold(entry: dict, season: int, source: str, number: int, when: str) -> None:
    """One play into a title's entry: its season's slot keeps its source's LATEST
    play of the episode, a dated play never giving way to an undated one, and its
    season's plays keep it beside every other (sorted once the load is done,
    `_sort_plays`)."""
    eps = entry["seasons"].setdefault(str(int(season)), {}).setdefault(source, {})
    n = str(int(number))
    if n not in eps or when > eps[n]:
        eps[n] = when
    (entry.setdefault(_PLAYS, {}).setdefault(str(int(season)), {})
     .setdefault(source, {}).setdefault(n, []).append(when))


def _sort_plays(shows: dict) -> None:
    """Every episode's plays oldest first, an undated play ("") before them all."""
    for entry in shows.values():
        for slots in (entry.get(_PLAYS) or {}).values():
            for episodes in slots.values():
                for whens in episodes.values():
                    whens.sort()


def _shows_from_plays(found: list[stored_plays.Stored], titles: list[Wanted],
                      owned: Mapping[tuple[str, str], str], shows: dict,
                      sources: Iterable[str]) -> None:
    """The plays of the asked-about titles folded into `shows`, and each source
    that speaks about a title given its slot on every season asked about."""
    asked = {title.key: title for title in titles}
    held: dict[str, set[str]] = {}
    own_ids: dict[str, dict[str, set[str]]] = {}
    for play in found:
        if play.media != "show":
            continue
        key = owned.get((play.source, str(play.own_id))) if play.own_id is not None else None
        key = key or (play.title_key if play.title_key in asked else None)
        if key is None:
            continue
        held.setdefault(key, set()).add(play.source)
        if play.own_id is not None:
            own_ids.setdefault(key, {}).setdefault(play.source, set()).add(str(play.own_id))
        # A play whose season of its title is not known yet (a service's entry
        # that is a later season, before the store learns which) is counted
        # nowhere until it is (app/metadata/plays.py's `_coordinates`).
        if play.season is None or play.number is None:
            continue
        _fold(_entry(shows, key), play.season, play.source, play.number,
              _stamp(play.watched_at))
    _sort_plays(shows)
    logs = {name for name, source in providers.history_sources().items()
            if source.declared.keeps_play_log}
    for key, title in asked.items():
        entry = _entry(shows, key)
        # THE SOURCE'S OWN ID, learned from its plays where the title has
        # exactly one — what places that source's calls and links for the row.
        for source, owns in (own_ids.get(key) or {}).items():
            if len(owns) == 1:
                entry["ids"].setdefault(source, next(iter(owns)))
        speaking = {source for source in sources
                    if source in held.get(key, ())
                    or (source in logs and (title.ids or {}).get(source) not in (None, ""))}
        if not speaking:
            continue
        entry[_ANSWERED] = sorted(set(entry.get(_ANSWERED) or ()) | speaking)
        # THE ZEROS A ROW DRAWS: a source holding plays of the title, for each
        # season asked about and each season another source holds.
        seasons = entry["seasons"]
        zeroing = {source for source in speaking if source in held.get(key, ())}
        for season in {str(s) for s in title.seasons} | set(seasons):
            slots = seasons.setdefault(season, {})
            for source in zeroing:
                slots.setdefault(source, {})
            if not slots:
                del seasons[season]


def _old_rows(conn: db.Connection, user_id: int, sources: list[str], keys: set[str],
              shows: dict) -> None:
    """The tracker's old record of `sources`, for the asked-about titles —
    read-only, for a source whose first read has not finished."""
    if not sources:
        return
    wanted_sources = json.dumps(sorted(sources))
    for row in conn.execute(
            "SELECT * FROM distrakt_show_progress WHERE user_id = ? AND "
            "COALESCE(source, ?) IN (SELECT value FROM json_each(?))",
            (user_id, _OLD_DEFAULT_SOURCE, wanted_sources)).fetchall():
        key = f"{row['media']}:{row['match_source']}:{row['match_id']}"
        if key not in keys:
            continue
        source = str(row["source"] or _OLD_DEFAULT_SOURCE)
        entry = _entry(shows, key)
        for column in ("trakt_id", "simkl_id"):
            if row[column] not in (None, ""):
                entry["ids"].setdefault(ID_COLUMNS[column], row[column])
        season = int(row["season"])
        if season == _OLD_NO_SEASONS:
            entry[_ANSWERED] = sorted(set(entry.get(_ANSWERED) or ()) | {source})
            continue
        if season == _OLD_ALL_SEASONS:
            entry[_WATCHED_ALL] = sorted(_watched_all_sources(entry) | {source})
            continue
        episodes = episode_watches(json.loads(row["watched_episodes_json"] or "{}"))
        entry["seasons"].setdefault(str(season), {})[source] = episodes


def forget_old_record(conn: db.Connection, user_id: int, source: str) -> None:
    """Inside a forget's transaction: the tracker's old record of `source` for
    `user_id` deleted with its plays. It is the same history, an older copy, and
    a source with no finished first read is read FROM it — so a forgotten source
    whose old rows stayed would come straight back the moment its plays were
    gone. Two statements, however many rows."""
    for table in ("distrakt_show_progress", "distrakt_movie_watches"):
        conn.execute(f"DELETE FROM {table} WHERE user_id = ? AND COALESCE(source, ?) = ?",
                     (user_id, _OLD_DEFAULT_SOURCE, str(source)))


def _old_films(conn: db.Connection, user_id: int, sources: list[str], movies: dict) -> None:
    if not sources:
        return
    for row in conn.execute(
            "SELECT * FROM distrakt_movie_watches WHERE user_id = ? AND "
            "COALESCE(source, ?) IN (SELECT value FROM json_each(?))",
            (user_id, _OLD_DEFAULT_SOURCE, json.dumps(sorted(sources)))).fetchall():
        key = f"{row['media']}:{row['match_source']}:{row['match_id']}"
        film = movies.setdefault(key, {"ids": {}, "title": "", "year": None, "plays": []})
        for column in ("trakt_id", "simkl_id"):
            if row[column] not in (None, ""):
                film["ids"].setdefault(ID_COLUMNS[column], row[column])
        film["title"] = film["title"] or str(row["title"] or "")
        film["year"] = film["year"] if film["year"] is not None else row["year"]
        film["plays"].append((str(row["watched_at"] or ""), str(row["source"] or _OLD_DEFAULT_SOURCE)))


def _films_from_plays(conn: db.Connection, found: list[stored_plays.Stored], movies: dict,
                      owned: Mapping[tuple[str, str], str]) -> None:
    """Each film's plays, named and identified by the title store — a film the
    tracker keeps no row for is drawn in the store's words. A play of an entry
    whose own id one asked-about film holds is that film's (`owned`, the own-id
    rule the shows follow)."""
    placed = [((owned.get((play.source, str(play.own_id))) if play.own_id is not None
                else None) or play.title_key, play) for play in found]
    keys = {key for key, _play in placed}
    words = labels.title_words(conn, keys)
    ids = title_identity.every_ids(conn, keys)
    for key, play in placed:
        film = movies.setdefault(key, {"ids": {}, "title": "", "year": None, "plays": []})
        title, year = words.get(key, ("", None))
        film["ids"] = {**ids.get(key, {}), **film["ids"]}
        if play.own_id is not None:
            film["ids"].setdefault(play.source, play.own_id)
        film["title"] = film["title"] or title
        film["year"] = film["year"] if film["year"] is not None else year
        film["plays"].append((_stamp(play.watched_at), play.source))


def _hides(conn: db.Connection, user_id: int) -> dict[tuple[str, str], int]:
    return {(str(row["month"]), str(row["title_key"])): int(row["covered_until"])
            for row in conn.execute(
                "SELECT month, title_key, covered_until FROM distrakt_month_film_hides "
                "WHERE user_id = ?", (user_id,)).fetchall()}


def span_epochs(first_day: str, last_day: str) -> tuple[int, int]:
    """The UTC instants a span of the viewer's own days can hold plays from — a
    day either side, so a play near midnight anywhere on earth is read and the
    reader decides it in the viewer's zone (`local_day`)."""
    start = datetime.fromisoformat(first_day[:10]).replace(tzinfo=timezone.utc) - timedelta(days=1)
    end = datetime.fromisoformat(last_day[:10]).replace(tzinfo=timezone.utc) + timedelta(days=2)
    return int(start.timestamp()), int(end.timestamp()) - 1


def _build(conn: db.Connection, user_id: int, titles: list[Wanted],
           films_between: tuple[str, str] | None,
           sweeps: Mapping[str, history_passes.Sweep]) -> dict:
    from_plays, from_old = _from_plays(sweeps)
    shows: dict = {}
    remote = [name for name in from_plays
              if providers.history_sources()[name].declared.has_remote_pass]
    owned_shows = _owned_by(titles, remote, str(Media.SHOW))
    owned_films = _owned_by(titles, remote, str(Media.MOVIE))
    films: dict[int, stored_plays.Stored] = {}
    if titles:
        found = stored_plays.read_titles(conn, user_id, from_plays,
                                         (title.key for title in titles),
                                         [*owned_shows, *owned_films])
        _shows_from_plays(found, titles, owned_shows, shows, from_plays)
        _old_rows(conn, user_id, from_old, {title.key for title in titles}, shows)
        # A FILM ASKED ABOUT BY NAME — a details panel's — is read whole, every
        # play it has, whatever `films_between` spans. Only a film's own plays:
        # an own id the read matched is a film's only where a FILM holds it.
        asked_films = {title.key for title in titles
                       if str(title.key).startswith(f"{Media.MOVIE}:")}
        films.update({play.rowid: play for play in found if play.media == str(Media.MOVIE)
                      and (play.title_key in asked_films
                           or (play.source, str(play.own_id)) in owned_films)})
    for title in titles:
        entry = _entry(shows, title.key)
        entry["ids"] = {**{name: value for name, value in (entry.get("ids") or {}).items()},
                        **collect_ids(title.ids or {})}
    movies: dict = {}
    if films_between is not None:
        start, end = span_epochs(*films_between)
        # De-duplicated by row with the films asked about by name, so a play
        # both reads found is one play.
        films.update({play.rowid: play for play in
                      stored_plays.read_films(conn, user_id, from_plays, start, end)})
    _films_from_plays(conn, list(films.values()), movies, owned_films)
    if films_between is not None:
        _old_films(conn, user_id, from_old, movies)
    for film in movies.values():
        film["plays"].sort()
        film["watched_at"], film["source"] = max(film["plays"], key=lambda play: play[0])
    return {"shows": shows, "movies": movies, _HIDES: _hides(conn, user_id)}


async def load_state(user_id: int, titles: Iterable[Wanted], *,
                     films_between: tuple[str, str] | None = None) -> dict:
    """This viewer's watch state for `titles` — and, with `films_between` (the
    viewer's own first and last day, 'YYYY-MM-DD'), every film watched in that
    span — read in one pass off the event loop. A film among `titles` is read
    with every play it has (a details panel's "watched N times"), whatever the
    span.

    THE TITLES ARE REQUIRED. A whole history is tens of thousands of plays (26k
    for one real viewer), and a state of all of it is a cost no reader needs:
    each asks about the titles it draws, so each names them.

    A title asked about with nothing watched is still in the state, its ids and
    each source that speaks about it — that is what a season count of zero is
    read from (season_counts)."""
    titles = list(titles)
    sweeps = await history_passes.sweeps(user_id)
    with span("wh.load", titles=len(titles), films=films_between is not None):
        return await db.run(lambda conn: _build(conn, user_id, titles, films_between, sweeps))


# ---------------------------------------------------------------------------
# what has happened since the tracker last looked
# ---------------------------------------------------------------------------

class EpisodePlay(NamedTuple):
    """One episode the history reported as watched, and nothing beyond what the
    play itself says.

    DELIBERATELY THIN. The shared identity of the title, the season, the episode
    number, the title's name and its ids — nothing fetched. That is exactly what
    makes it safe to raise a play for a season the tracker has never heard of:
    looking one of those up would cost a provider call for every unmatched
    episode of a viewing life, which is the cost the whole ask-the-viewer path
    exists to avoid.

    `ids` IS NOT A SECOND IDENTITY. `key` is what the tracker files a record
    under; these are the service ids that travel with it, and they are here for
    one reason — a season the viewer asks to be added has to be LOOKED UP, and a
    lookup needs the id of the service being asked.
    """
    key: ItemKey
    season: int
    number: int
    title: str
    ids: dict
    # WHEN, as the service reported it — UTC, like every other watched_at here.
    # Carried for one reason: a refusal to add a season is a watermark rather
    # than a permanent veto (see store.dismiss_prompt), so telling a play the
    # viewer has already declined from a later one is the whole of what decides
    # whether the question comes back. Defaulted so a caller that builds a play
    # without one — a test, or a stored row written before this existed — is a
    # play that simply cannot argue it is new.
    watched_at: str = ""


class Fresh(NamedTuple):
    """The plays the tracker has not acted on yet (`watch_plays.fresh`): the
    episodes, earliest first, and every row they and the films beside them came
    from — cleared, once acted on, in the transaction that writes what they
    raised (`settle_fresh`)."""
    plays: list[EpisodePlay]
    rowids: list[int]


def _fresh(conn: db.Connection, user_id: int, owned: Mapping[tuple[str, str], str]) -> Fresh:
    found = stored_plays.read_fresh(conn, user_id)
    # A play waiting for its title's season to be known is not acted on yet:
    # it stays fresh, and raises its question once the store files it.
    acted = [play for play in found if play.media == "movie" or play.season is not None]
    episodes = sorted((play for play in acted if play.media == "show"),
                      key=lambda play: (play.watched_at is None, play.watched_at or 0,
                                        play.rowid))
    keys = {play.title_key for play in episodes}
    words = labels.title_words(conn, keys)
    ids = title_identity.every_ids(conn, keys)
    plays = []
    for play in episodes:
        pinned = owned.get((play.source, str(play.own_id))) if play.own_id is not None else None
        key = pinned or play.title_key
        known = dict(ids.get(play.title_key) or {})
        if play.own_id is not None:
            known[play.source] = play.own_id
        plays.append(EpisodePlay(parse_item_key(key), int(play.season), int(play.number),
                                 words.get(play.title_key, ("", None))[0], collect_ids(known),
                                 _stamp(play.watched_at)))
    return Fresh(plays, [play.rowid for play in acted])


async def fresh_plays(user_id: int, titles: Iterable[Wanted]) -> Fresh:
    """Every play waiting for the tracker to act on it, each keyed as the tracker
    files its title — by a service's own id where exactly one of `titles` (the
    month's roster) holds it, else where the store files it."""
    titles = list(titles)
    remote = [name for name, source in providers.history_sources().items()
              if source.declared.has_remote_pass]
    # Only an episode play is placed by its own id here; a fresh film play is
    # acted on with no question (`_fresh`).
    owned = _owned_by(titles, remote, str(Media.SHOW))
    return await db.run(lambda conn: _fresh(conn, user_id, owned))


def settle_fresh(conn: db.Connection, fresh: Fresh) -> None:
    """`fresh`'s plays acted on, inside the caller's transaction — the one that
    writes the questions they raised, so a failure before it commits leaves them
    fresh and the next load raises them again."""
    stored_plays.clear_fresh(conn, fresh.rowids)


def episode_plays(state: dict) -> list[EpisodePlay]:
    """The fresh episode plays a caller put on `state` — the plays the payload
    reconciles. Empty on a state that came from `load_state` alone."""
    fresh = state.get("fresh")
    return list(fresh.plays) if isinstance(fresh, Fresh) else []


async def own_id_locator(user_id: int) -> Callable[[str, Mapping], ItemKey | None]:
    """A lookup, `locate(media, ids)`, answering which tracked title a service's
    own id in `ids` names — or None when none does, or when two of them name
    different titles.

    FOR A PLAY ALREADY WRITTEN DOWN (lifecycle.standing_questions). A question
    stored before a service's own id placed its plays names whatever title the
    service's shared ids pointed at, while it is about the title the tracker
    holds by that service's id — the module docstring says why that one wins. A
    stored play does not say which service reported it, so every history
    source's own id it carries is tried, and they must agree.

    THE TRACKER'S IDS ARE READ ONCE, here — every title it has ever filed — and
    the lookup is pure: it is asked once per stored question that nothing else
    placed, on every month load."""
    held = await store.tracked_ids(user_id)
    sources = [name for name, source in providers.history_sources().items()
               if source.declared.has_remote_pass]
    indexes: dict[str, dict[tuple[str, str], str]] = {}
    titles = [Wanted(key, ids) for key, ids in held.items()]
    for media in (Media.SHOW, Media.MOVIE):
        indexes[str(media)] = _owned_by(titles, sources, str(media))

    def locate(media: str, ids: Mapping) -> ItemKey | None:
        index = indexes.get(str(media)) or {}
        found = {index.get((source, str(own)))
                 for source in sources
                 if (own := (ids or {}).get(source)) not in (None, "")}
        found.discard(None)
        return parse_item_key(found.pop()) if len(found) == 1 else None

    return locate


# ---------------------------------------------------------------------------
# pure readers (no I/O — unit-tested directly)
# ---------------------------------------------------------------------------

def episode_watches(stored) -> dict[str, str]:
    """A stored season's episodes as {episode: watched_at}.

    Accepts the pre-dates shape (a bare list of episode numbers) and reads it as
    dates-unknown, so a backup taken before dates existed still restores rather
    than being refused or silently losing its counts. The one reader of what
    `distrakt_show_progress.watched_episodes_json` holds.
    """
    if isinstance(stored, dict):
        return {str(int(k)): str(v or "") for k, v in stored.items()}
    return {str(int(n)): "" for n in (stored or [])}


def _season_slots(stored) -> dict[str, dict[str, str]]:
    """One season's watches as {source: {episode: watched_at}}. A state is
    always per source; a bare {episode: watched_at} (a caller holding only a
    play, a test) is read as the old record's default source's."""
    if isinstance(stored, dict) and stored and all(
            not str(key).lstrip("-").isdigit() for key in stored):
        return {str(source): episode_watches(eps or {}) for source, eps in stored.items()}
    return {_OLD_DEFAULT_SOURCE: episode_watches(stored or {})} if stored else {}


def _seasons_by_source(entry: dict) -> dict[str, dict[str, dict[str, str]]]:
    """One title's whole seasons map, every season per source."""
    return {str(season): _season_slots(stored)
            for season, stored in (entry.get("seasons") or {}).items()}


class _SeasonRecord(NamedTuple):
    """One season's plays split by what each source can say: `logs`, {source:
    {episode: [watched_at, ...]}}, from sources that log every viewing; `dates`,
    {source: {episode: watched_at}}, from sources holding one date per episode —
    a library (Simkl's), or any source still read from the tracker's old record,
    which kept each episode's latest play and no log."""
    logs: dict[str, dict[str, list[str]]]
    dates: dict[str, dict[str, str]]


def _season_record(entry: dict, season) -> _SeasonRecord:
    seasons = entry.get("seasons") or {}
    stored = seasons.get(str(season), seasons.get(season))
    kept = (entry.get(_PLAYS) or {}).get(str(int(season))) or {}
    logging_sources = play_logs()
    logs, dates = {}, {}
    for source, episodes in _season_slots(stored).items():
        if source in kept and source in logging_sources:
            logs[source] = {str(number): list(whens) for number, whens in kept[source].items()}
        else:
            dates[source] = dict(episodes)
    return _SeasonRecord(logs, dates)


def _watched_all_sources(entry: dict) -> set[str]:
    """The services claiming every episode of this title is watched."""
    return {str(source) for source in (entry.get(_WATCHED_ALL) or [])}


def _answered_sources(entry: dict) -> set[str]:
    """Which sources speak about this title — answered, whether or not they had
    anything watched to report: one named as answering, one with a whole-title
    claim, and one with a slot in any season."""
    sources = {str(source) for source in (entry.get(_ANSWERED) or [])}
    sources |= _watched_all_sources(entry)
    for stored in (entry.get("seasons") or {}).values():
        sources.update(_season_slots(stored))
    return sources


def watched_at_epoch(watched_at: str) -> int | None:
    """One `watched_at` as epoch seconds, or None when it cannot be read.

    LIVES HERE BECAUSE THIS IS WHERE `watched_at` MEANS SOMETHING. Every service
    reports it in UTC, so the conversion is a parse rather than a timezone
    question — but the exact spelling is theirs: some send a trailing "Z", some an
    explicit "+00:00", some carry milliseconds. fromisoformat handles the offset
    forms directly and the "Z" is swapped for one it accepts.

    None RATHER THAN A GUESS. A caller comparing this against a clock of its own
    needs to know it could not be read, because "treat an unreadable timestamp as
    now" and "treat it as the beginning of time" are opposite mistakes and only
    the caller knows which one is safe for it.
    """
    text = (watched_at or "").strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp())


def unreadable_sources(state: dict) -> list[str]:
    """The sources a pass this request waited for could not read, in the order
    they were asked.

    Empty is the ordinary answer, and empty is also what a state from
    `load_state` alone says — the fact is about one attempt, not about the
    account, so it is never stored. A caller renders it as "that service could
    not be read" beside numbers that are therefore one service's alone; without
    it, a season the two services normally disagree about would silently render
    as agreement the moment one of them went down.
    """
    return list(state.get(_UNREADABLE) or [])


def apply_history_floor(state: dict, floors: dict, tz: ZoneInfo) -> dict:
    """`state` with every episode watched BEFORE its season's floor dropped.

    WHAT A FLOOR IS. `distrakt_user_seasons.history_from` records where THIS
    viewer's current pass through a season begins. Somebody who finished a show
    years ago and is now watching it again has a history full of plays that are
    about the old run, and counting them would report the new pass as finished
    before it started — the season would settle onto the month the ORIGINAL
    viewing ended in, which is exactly the complaint this exists to answer.

    ONE FILTER OVER THE STATE, NOT A PARAMETER ON EVERY READER. `watched_map`,
    `season_completed_map` and `season_dates_by_source` all read the same episode
    maps, and threading a floor through each would be three chances to apply it
    inconsistently — a season could come out "finished" by one reader and
    "in progress" by another, which is not a state the page can render. Filtering
    once, before any of them is built, means a reader added later inherits the
    rule without knowing it exists.

    AN EPISODE WITH NO DATE IS KEPT. "Watched, day unknown" is an ordinary state
    in both services' history, and dropping it would silently shrink a count over
    a fact nobody stated; a floor is a claim about WHEN, and it can only act on
    plays that say when.

    A PLAY'S DAY IS THE VIEWER'S (`local_day`, in `tz`), because the floor is one
    of the viewer's own days — the add that sets it spells it with local_day —
    and the first ten characters of a UTC instant put a play made late in the
    evening west of UTC on the day after.

    EVERY PLAY IS FLOORED BY THE SAME RULE AS THE LATEST, so a reader of a floored
    state reading `plays` sees the same pass a reader of `seasons` does. An
    episode whose every play is under the floor leaves both.

    A SERVICE CLAIMING THE WHOLE TITLE WATCHED IS ALSO KEPT, and this is the
    honest limit of the mechanism rather than an oversight: that claim carries no
    dates at all, so there is nothing here to compare against a floor. Such a
    season reads as complete however the floor is set, and the page says so.

    RETURNS A NEW STATE and never mutates the one handed in, because a filtered
    view must not be read as though it were the whole history.
    """
    if not floors:
        return state
    shows = state.get("shows") or {}
    if not shows:
        return state

    def above(when, floor: str) -> bool:
        # An undated play is kept -- see the docstring.
        return not when or local_day(when, tz) >= floor

    filtered_shows = {}
    for key, entry in shows.items():
        seasons = entry.get("seasons") or {}
        rewritten, replayed = {}, dict(entry.get(_PLAYS) or {})
        touched = False
        for season, stored in seasons.items():
            floor = floors.get((str(key), int(season)))
            if not floor:
                rewritten[season] = stored
                continue
            rewritten[season] = {
                source: {episode: when for episode, when in (eps or {}).items()
                         if above(when, floor)}
                for source, eps in _season_slots(stored).items()}
            replayed[season] = {
                source: {episode: kept for episode, whens in episodes.items()
                         if (kept := [when for when in whens if above(when, floor)])}
                for source, episodes in (replayed.get(season) or {}).items()}
            touched = True
        filtered_shows[key] = ({**entry, "seasons": rewritten, _PLAYS: replayed}
                               if touched else entry)
    return {**state, "shows": filtered_shows}


def history_floors(records) -> dict:
    """{(item key, season): 'YYYY-MM-DD'} from roster rows that state one.

    BUILT FROM THE ROWS THE CALLER ALREADY HAS rather than from a query of its
    own: `history_from` is a column on the roster, so a pass that is about to
    compute a month's standing is holding every floor it needs. A row that states
    none is absent rather than dated "", which keeps "this pass starts here" and
    "no pass has been declared" apart.
    """
    out: dict[tuple[str, int], str] = {}
    for record in records or ():
        floor = str(record.get("history_from") or "").strip()
        if not floor:
            continue
        key = record.get("key") or record.get("item_key")
        season = record.get("season")
        if key is None or season is None:
            continue
        out[(str(key), int(season))] = floor[:10]
    return out


def watched_map(state: dict) -> dict[tuple[str, int], dict[str, int]]:
    """{(item key, season): {source: watched_episode_count}} from the state.

    A DICT PER SEASON RATHER THAN A NUMBER, because with two services asked there
    may be two answers and neither is wrong — see app/distrakt/counts.py, which
    owns what to do with them. An account reading one service gets a
    single-entry dict and every reader collapses it to the one number, which is
    why this needed no second code path for the overwhelmingly common case.

    A SERVICE THAT REPORTED THE WHOLE TITLE WATCHED ANSWERS counts.ALL_EPISODES
    FOR EVERY SEASON, because that is the honest translation of what it said and
    the number it comes to is not knowable here — the season's total is catalogue
    data this state does not hold. A season this service DID itemize keeps its
    real count.

    IT IS BOUNDED TO THE SEASONS ALREADY IN THE STATE, exactly as a recorded zero
    is: a season nobody is asking about would render nowhere anyway.
    """
    out: dict[tuple[str, int], dict[str, int]] = {}
    for key, entry in (state.get("shows") or {}).items():
        whole = _watched_all_sources(entry)
        for season_s, slots in _seasons_by_source(entry).items():
            season = {source: len(eps or {}) for source, eps in slots.items()}
            for source in whole:
                season.setdefault(source, counts.ALL_EPISODES)
            if season:
                out[(key, int(season_s))] = season
    return out


def season_counts(state: dict, key, season: int, sources=()) -> dict[str, int]:
    """What each of `sources` says RIGHT NOW about one season of one title, ZERO
    included.

    A SECOND READER RATHER THAN A WIDER watched_map, because the two answer
    opposite questions about a season the state holds nothing for. watched_map is
    deliberately bounded to the seasons somebody is asking about. This one is
    asked ABOUT a named season — one a settled verdict already named — and for
    that season "no slot" is a real answer, not an absence, provided the service
    speaks about the title at all. That distinction is the whole point: a season
    set back to unwatched at both services leaves no play anywhere, so a reader
    that treated a missing season as "nothing known" could never see the
    retraction it was asked to look for.

    A SERVICE THAT DOES NOT SPEAK ABOUT THE TITLE IS ABSENT rather than zero
    (the module docstring says which do). Zero and never-asked are the two answers
    that must never be confused here: one of them retracts a verdict and the other
    says nothing whatsoever.

    A WHOLE-TITLE CLAIM ANSWERS counts.ALL_EPISODES, exactly as watched_map has
    it.
    """
    entry = (state.get("shows") or {}).get(str(key))
    if entry is None:
        return {}
    answered = _answered_sources(entry)
    whole = _watched_all_sources(entry)
    stored = (entry.get("seasons") or {}).get(str(int(season)))
    slots = _season_slots(stored) if stored else {}
    out: dict[str, int] = {}
    for source in (sources or sorted(answered)):
        name = str(source)
        if name not in answered:
            continue
        if name in slots:
            out[name] = len(slots[name] or {})
        else:
            out[name] = counts.ALL_EPISODES if name in whole else 0
    return out


def season_plays(state: dict, key, season: int) -> dict[str, dict[int, list[str]]]:
    """{source: {episode: [watched_at, ...]}} — EVERY play of one season of one
    title, each source's own, oldest first ("" for a play with no day, first).

    THE ONE READING OF THE PLAY LIST, for every reader that needs more than the
    latest play: how many times an episode was watched and on which days (the
    details panel), and where a re-watch began (the run a play goes back over).
    A source read from the tracker's old record has none: it held a latest play
    per episode and no log."""
    entry = (state.get("shows") or {}).get(str(key)) or {}
    slots = (entry.get(_PLAYS) or {}).get(str(int(season))) or {}
    return {str(source): {int(number): list(whens) for number, whens in episodes.items()}
            for source, episodes in slots.items() if episodes}


def film_plays(state: dict, key) -> list[tuple[str, str]]:
    """[(watched_at, source), ...] — every play of one film the state holds,
    oldest first."""
    film = (state.get("movies") or {}).get(str(key)) or {}
    return [(str(when or ""), str(source)) for when, source in film.get("plays") or ()]


def play_logs() -> frozenset[str]:
    """The history sources that log each viewing (`keeps_play_log`), as against
    those keeping one stand-in date per thing watched (Simkl's library)."""
    return frozenset(name for name, source in providers.history_sources().items()
                      if source.declared.keeps_play_log)


def times_watched(plays_by_source: Mapping[str, Sequence[object]], tz: ZoneInfo) -> int:
    """How many times one thing was watched, from {source: its plays of it}, in
    the viewer's zone `tz` — 0 where no source that logs each viewing holds a play.

    WITHIN ONE SOURCE, PLAYS WITHIN AN HOUR ARE ONE VIEWING (SAME_VIEWING_SECONDS,
    as `passes` reads a log): a scrobble and then a "watched" mark of the same
    evening. Two plays further apart in one log are two viewings, the same day or
    not — an episode watched twice in a row is twice.

    ACROSS SOURCES, VIEWINGS ON THE SAME DAY ARE ONE (the owner's rule,
    2026-11-18): two services are two records of one person's viewing, and they
    log it at different times — one scrobbles at 2pm, another picks the play up
    at 5pm — so a day counts the most viewings any ONE source logged on it, and
    the days add up. A viewing one source logged in 2013 and another in 2026 is
    two; the most any one source logged, which this replaced, called that once.

    A SOURCE KEEPING ONE DATE PER THING (Simkl's library) NEVER COUNTS: its one
    date is when the thing was marked, not a viewing, and a bulk mark years later
    would read as one more. Every play is still listed beside the count, so
    nothing the count leaves out is hidden. An undated play has no day or time to
    compare: each source's undated plays are viewings of their own, the most any
    one source holds counted once beside the dated days."""
    logs = play_logs()
    by_day: dict[str, int] = {}
    undated = 0
    for source, plays in plays_by_source.items():
        if source not in logs:
            continue
        days, blank = _viewings(plays, tz)
        undated = max(undated, blank)
        for day, count in days.items():
            by_day[day] = max(by_day.get(day, 0), count)
    return sum(by_day.values()) + undated


def _viewings(plays: Sequence[object], tz: ZoneInfo) -> tuple[dict[str, int], int]:
    """One source's plays of one thing as viewings: {the viewer's day a viewing
    began: how many began that day}, and how many plays carry no time
    (`times_watched`)."""
    epochs = sorted(epoch for when in plays
                    if (epoch := watched_at_epoch(str(when or ""))) is not None)
    days: dict[str, int] = {}
    previous = None
    for epoch in epochs:
        if previous is None or epoch - previous > SAME_VIEWING_SECONDS:
            day = local_day(_stamp(epoch), tz)
            days[day] = days.get(day, 0) + 1
        previous = epoch
    return days, len(plays) - len(epochs)


def season_dates_by_source(state: dict, tz: ZoneInfo) -> dict[tuple[str, int], dict[str, str]]:
    """{(item key, season): {source: 'YYYY-MM-DD'}} — the day EACH service's
    record of that season became whole (`became_whole`, over that service's plays
    alone), in the viewer's own zone.

    `tz` HAS NO DEFAULT, for season_completed_map's reason: the two are drawn side
    by side ("finished 11 November" beside each service's day), and a day cut from
    the UTC instant put an evening's viewing west of UTC on the next day — drawn
    as 12 November beside "finished 11 November" (measured, I Kill the Bear, on a
    viewer in New York). `local_day` is the one place a play becomes a day.

    A SECOND READER RATHER THAN A WIDER season_completed_map, because the two
    answer different questions. That one asks "when was this season finished",
    which has one answer whichever service saw it become whole. This one asks
    "what does each service say", which is what a row has to show when it is
    naming services — the same reason watched_map is a dict per season. ONE RULE
    FOR BOTH (`became_whole`), so a row cannot draw "finished 11 November" beside
    a service's day that was worked out some other way.

    A SERVICE WITH NO DATED EPISODE IS ABSENT rather than dated "". "I have not
    said when" and "I said the epoch" must not be confused, and a service that
    holds a season with no dates at all is exactly the case a reader wants to
    show: it is why such a season counts in full and still never settles.
    """
    out: dict[tuple[str, int], dict[str, str]] = {}
    for key, entry in (state.get("shows") or {}).items():
        for season_s in (entry.get("seasons") or {}):
            record = _season_record(entry, season_s)
            per_source = {source: day for source, episodes in record.logs.items()
                          if (day := became_whole({source: episodes}, {}, tz))}
            per_source.update({source: day for source, episodes in record.dates.items()
                               if (day := became_whole({}, {source: episodes}, tz))})
            if per_source:
                out[(key, int(season_s))] = per_source
    return out


# A REPEAT THIS SOON AFTER AN EPISODE'S PREVIOUS PLAY IS THE SAME VIEWING LOGGED
# TWICE, not a run begun again (`passes`). MEASURED on one viewer's whole Trakt
# log (26k plays, 1,941 seasons): of 2,297 places a play went back onto an
# episode its run already held, 1,129 came within an hour of that episode's
# previous play — 704 a scrobble and then a "watched" mark of the same evening —
# and 230 seasons were split by nothing else. Nobody watches an episode twice in
# under an hour often enough to set against that. It is a rule about one
# viewing's log entries, not about how long a gap makes a restart: a run begun
# again a day, a month or ten years later is cut exactly where it begins.
SAME_VIEWING_SECONDS = 3600


class Pass(NamedTuple):
    """One run through a season, as ONE source recorded it: the viewer's day of
    its first play and of its last, and the episodes it holds.

    `library` says the days are a LIBRARY's (Simkl's: one date per episode, when it
    was marked) and not a log's, so whoever draws a pass can say so — the same
    label the panel's list of plays gives such a date (episode_progress.Viewing)."""
    source: str
    first: str
    last: str
    episodes: tuple[int, ...]
    library: bool


def passes(state: dict, key, season: int, tz: ZoneInfo) -> list[Pass]:
    """The runs a viewer has made through one season, oldest first — what the
    re-watch question offers, one answer each. [] where nothing of it is dated.

    READ IT FROM A STATE NOBODY FLOORED. A floor (`apply_history_floor`) is what
    choosing a pass SETS, so a reader handed a floored state would offer only the
    passes after a choice already made, and never one before it.

    A PASS ENDS WHERE A PLAY GOES BACK ONTO AN EPISODE THE PASS HAS ALREADY
    PLAYED, and nowhere else. That is a fact about the log — a second viewing of
    something in this run means a new run has begun — and not a judgement about
    how long a gap is, which no threshold can make for everybody (a four-month
    gap is a hiatus for one person and an abandonment for another). So:
      - OUT-OF-ORDER VIEWING IS ONE PASS. E1, E3, E2 played nothing twice. A test
        reading only the ORDER (a lower episode after a higher one) split it, and
        measured over one viewer's whole log 72 of the 327 seasons that test
        flagged were exactly this: no episode played twice, no restart.
      - A SINGLE REPLAYED EPISODE IS A PASS OF ITS OWN. A finale watched again a
        year later is listed as it is, one episode, and the viewer decides what
        it was; nothing here guesses it away.
      - BUT ONE VIEWING LOGGED TWICE IS ONE: a play within SAME_VIEWING_SECONDS
        of that episode's previous play in the run (a scrobble and then a
        "watched" mark) leaves the run as it was.
      - AN UNDATED PLAY HAS NO PLACE IN AN ORDER. It counts as watched everywhere
        else, and is in no pass here.
    Plays at one instant (a service's bulk "watched on this day" add stamps a
    whole season with one time) are taken in episode order, so a season marked in
    one go is one pass.

    PER SOURCE, NEVER MIXED. Two services date the same viewing differently, so
    interleaving their plays would invent an order neither reported. Each source
    is split on its own, and the one shown is the source whose latest pass began
    latest — the one that can see furthest into where the viewer is now.

    A SOURCE WITH NO PLAY LOG CANNOT SHOW PASSES, and this is the honest limit of
    the rule rather than an oversight: Simkl keeps one library date per episode,
    and a source still read from the tracker's old record one latest play per
    episode, so a re-watch has overwritten the run it repeated and there is no
    log to split. A season only such sources hold keeps the ORDER TEST that came
    before this one — read the latest plays by day, and the last time the
    episode number goes DOWN is where the current run began — giving at most two
    passes, and out-of-order viewing can still read as a restart there. A season
    any log-keeping source dated is split by the log alone.
    """
    record = _season_record((state.get("shows") or {}).get(str(key)) or {}, season)

    def dated(episodes: Mapping[str, Sequence[str]]) -> list[tuple[int, int, str]]:
        return sorted((epoch, int(number), when)
                      for number, whens in episodes.items() for when in whens
                      if (epoch := watched_at_epoch(when)) is not None)

    split = {source: _split_log(source, plays, tz)
             for source, episodes in record.logs.items() if (plays := dated(episodes))}
    unlogged = {source: _split_by_order(source, plays, tz)
                for source, episodes in record.dates.items()
                if (plays := dated({number: [when] for number, when in episodes.items()}))}
    found = split or unlogged
    if not found:
        return []
    # The latest pass's first play decides; `found` is built in the state's
    # source order, so a tie keeps the first source it holds.
    return max(found.values(), key=lambda runs: runs[-1].first)


def _pass(source: str, plays: list[tuple[int, int, str]], tz: ZoneInfo, library: bool) -> Pass:
    return Pass(source, local_day(plays[0][2], tz), local_day(plays[-1][2], tz),
                tuple(sorted({number for _epoch, number, _when in plays})), library)


def _split_log(source: str, plays: list[tuple[int, int, str]], tz: ZoneInfo) -> list[Pass]:
    """A log, (epoch, episode, watched_at) oldest first, cut wherever a play goes
    back onto an episode its pass already holds (`passes`) — unless it came
    within `SAME_VIEWING_SECONDS` of that episode's play before it, which is the
    same viewing logged twice and leaves the run as it was.

    A REPLAY IN THE MIDDLE OF A RUN IS NOT A NEW RUN (the owner's rule, 2026-11-18).
    The cut is where a replay COULD begin one; it stands only where the run it
    interrupted or the run it began is WHOLE — holding every episode this log
    holds of the season. Two neighbours neither of which is whole are one viewing
    with an episode watched again inside it, and are folded back together: one
    viewer's Anna Pigeon S1, an episode replayed twice on the way through, read as
    three runs. A restart that goes on to finish the season still stands beside
    the partial run it abandoned, and a re-watch begun after a whole run stands
    as the run in progress."""
    runs: list[list[tuple[int, int, str]]] = [[]]
    held: dict[int, int] = {}
    for play in plays:
        epoch, number, _when = play
        if number in held:
            if epoch - held[number] <= SAME_VIEWING_SECONDS:
                held[number] = epoch
                continue
            runs.append([])
            held = {}
        runs[-1].append(play)
        held[number] = epoch
    every = {number for _epoch, number, _when in plays}

    def whole(run: list[tuple[int, int, str]]) -> bool:
        return {number for _epoch, number, _when in run} >= every

    kept: list[list[tuple[int, int, str]]] = []
    for run in runs:
        if kept and not whole(kept[-1]) and not whole(run):
            kept[-1] = kept[-1] + run
        else:
            kept.append(run)
    return [_pass(source, run, tz, library=False) for run in kept]


def _split_by_order(source: str, plays: list[tuple[int, int, str]], tz: ZoneInfo) -> list[Pass]:
    """The latest play of each episode, oldest first, cut where the episode
    number last went DOWN — the order test, for a source with no log (`passes`).

    AGAINST THE PLAY BEFORE IT, NOT AGAINST THE HIGHEST SO FAR: every episode of a
    new run is lower than the old run's finale, so comparing with the maximum
    would date the run to its most recent episode instead of its first. ONE CUT,
    THE LAST: a re-watch overwrote the latest play of every episode it reached,
    so only the run the viewer is in now can be told apart from what is left of
    the ones before it.

    COMPARED BY DAY, AS THE ORDER TEST ALWAYS WAS: a library stamps a season
    marked in one go with times a few seconds apart and in no particular episode
    order, and a cut inside one day would split that into passes nobody made."""
    library = source not in play_logs()
    ordered = sorted(plays, key=lambda play: (local_day(play[2], tz), play[1]))
    cut = 0
    for index in range(1, len(ordered)):
        if ordered[index][1] < ordered[index - 1][1]:
            cut = index
    runs = [ordered[:cut], ordered[cut:]] if cut else [ordered]
    return [_pass(source, run, tz, library) for run in runs]


def viewer_tz(settings) -> ZoneInfo:
    """The zone a play's timestamp is read in, falling back to UTC when the
    configured name is unusable — a settings.json predating a tzdata rename must
    not take the tracker down."""
    for name in (getattr(settings, "timezone", None), "UTC"):
        if not name:
            continue
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return ZoneInfo("UTC")


def local_day(when, tz: ZoneInfo) -> str:
    """A play's 'YYYY-MM-DD' IN THE VIEWER'S OWN ZONE, or "" if unreadable.

    THE ONE PLACE A TIMESTAMP BECOMES A DAY, and it exists because taking the
    first ten characters of the string is wrong for everybody west of UTC. Every
    service reports `watched_at` in UTC, so an episode watched at 22:24 on 31
    August in New York arrives as 2026-09-01T02:24Z, and a truncated string files
    it under September. MEASURED on a live account, and confirmed identically by
    both services: two seasons finished at 22:24 and 23:59 on the last day of
    August were recorded as September's.

    NOT clock.today()'s business. That answers "what day is it here" from the
    process's own clock; this converts a moment somebody else recorded.

    A DATE WITH NO TIME IS TAKEN AS IT IS. Some services report a bare day, and
    there is no hour in it to move — reading one as midnight UTC and shifting it
    back would turn a stated day into the day before.
    """
    text = str(when or "").strip()
    if not text:
        return ""
    if len(text) <= 10:
        return text[:10]
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:10]
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(tz).date().isoformat()


def day_label(iso) -> str:
    """A stored day as a person reads one — "5 September 2026", or "" for
    anything unreadable. The server spells it because the server already holds
    the day; the tracker's questions and the backfill's confirmation both spell
    days with it."""
    try:
        day = date.fromisoformat(str(iso)[:10])
    except (TypeError, ValueError):
        return ""
    # Built rather than strftime`d: the no-leading-zero day is "%-d" on Linux and
    # "%#d" on Windows, and this app runs on both.
    return f"{day.day} {day.strftime('%B')} {day.year}"


def day_span_label(first, last) -> str:
    """Two stored days as one stretch a person reads — "2 April 2020",
    "2 – 14 February 2020", "3 January – 14 March 2020", "3 December 2020 –
    14 March 2021" — spelled as `day_label` spells one, saying each part once."""
    try:
        start, end = date.fromisoformat(str(first)[:10]), date.fromisoformat(str(last)[:10])
    except (TypeError, ValueError):
        return day_label(first) or day_label(last)
    if start == end:
        return day_label(start.isoformat())
    if (start.year, start.month) == (end.year, end.month):
        return f"{start.day} – {day_label(end.isoformat())}"
    if start.year == end.year:
        return f"{start.day} {start.strftime('%B')} – {day_label(end.isoformat())}"
    return f"{day_label(start.isoformat())} – {day_label(end.isoformat())}"


def became_whole(logs: Mapping[str, Mapping[object, Sequence[str]]],
                 dates: Mapping[str, Mapping[object, str]], tz: ZoneInfo) -> str:
    """The day a season BECAME WHOLE, in the viewer's zone — or "" when nothing in
    it is dated. `logs` is {source: {episode: [watched_at, ...]}} from sources that
    log every viewing; `dates` is {source: {episode: watched_at}} from sources
    holding one date per episode (a library, the tracker's old record).

    THE ONE FINISH DAY, read by `season_completed_map` (which month a finished
    season is recorded on) and `season_dates_by_source` (each service's day beside
    it), so the two cannot disagree about what finishing means.

    FROM A LOG IT IS THE LATEST OF THE EPISODES' FIRST PLAYS, and the difference
    is somebody watching again. A season is finished the moment its last unseen
    episode is seen; an episode watched again later says nothing about when that
    was. Dated by any latest play, one replayed episode dragged a season finished
    in February onto July's record (measured on a real account); dated by the
    finale's latest play, a finale watched again did the same — 266 of one
    viewer's 1,941 seasons. Which episode came last does not matter either: a
    finale watched before an episode it skipped is not the end of the season, and
    the episode filled in later is (41 of the same 1,941). An episode's first
    play is the earliest any log gives it; an episode no log dated takes its one
    date from a source that has one.

    INSIDE A CHOSEN PASS, by the floor: a viewer who said their current run
    begins on a day (`apply_history_floor`) has the plays before it removed first,
    so this answers when THAT run became whole. Unfloored, it is when the season
    first became whole across the whole history.

    WITH NO LOG IT IS THE FINALE'S DAY, and that is the honest limit of the rule
    rather than an oversight. One date per episode is its LATEST — a re-watch has
    overwritten the first viewing — so "the latest first play" read from those
    dates is "the latest play of any episode", the very rule that moved February's
    season to July. The finale's day is what such a record can say: the highest
    episode any source holds, at the latest day any source gives it (falling back
    to the latest play of the season where no source dated the finale). It still
    carries a replayed finale's day, and still reads an episode filled in after
    the finale as finished at the finale; only a log can tell either apart.
    """
    first: dict[int, str] = {}
    for episodes in logs.values():
        for number, whens in (episodes or {}).items():
            days = [day for when in whens if (day := local_day(when, tz))]
            if days:
                n = int(number)
                first[n] = min([*days, first[n]]) if n in first else min(days)
    if not first:
        return _finale_day(dates, tz)
    for episodes in dates.values():
        for number, when in (episodes or {}).items():
            if int(number) not in first and (day := local_day(when, tz)):
                first[int(number)] = day
    return max(first.values())


def _finale_day(dates: Mapping[str, Mapping[object, str]], tz: ZoneInfo) -> str:
    """The latest day any source gives the season's highest episode, or the
    latest dated play of the season where none dated it — `became_whole`'s rule
    for a season no log dated."""
    dated: dict[int, str] = {}
    for episodes in dates.values():
        for number, when in (episodes or {}).items():
            day = local_day(when, tz)
            if day and day > dated.get(int(number), ""):
                dated[int(number)] = day
    if not dated:
        return ""
    watched = {int(number) for episodes in dates.values() for number in (episodes or {})}
    return dated.get(max(watched)) or max(dated.values())


def episodes_watched_since(state: dict, key, season: int, day: str,
                           tz: ZoneInfo) -> list[int]:
    """The episodes of one season whose latest play, by any service, falls on or
    after `day` — what a re-watch offer names when it covers more than the one
    play that raised it."""
    entry = (state.get("shows") or {}).get(str(key)) or {}
    slots = _seasons_by_source(entry).get(str(season)) or {}
    return sorted({int(number) for episodes in slots.values()
                   for number, when in (episodes or {}).items()
                   if when and local_day(when, tz) >= day})


def latest_plays(state: dict, key, season: int) -> dict[int, int]:
    """{episode number: epoch seconds of its latest play, by any service} for one
    season, from the watch state. An episode with no dated play is left out."""
    entry = (state.get("shows") or {}).get(str(key)) or {}
    slots = _seasons_by_source(entry).get(str(season)) or {}
    out: dict[int, int] = {}
    for episodes in slots.values():
        for number, when in (episodes or {}).items():
            epoch = watched_at_epoch(when) if when else None
            if epoch is not None:
                out[int(number)] = max(epoch, out.get(int(number), epoch))
    return out


def season_completed_map(state: dict, tz: ZoneInfo) -> dict[tuple[str, int], str]:
    """{(item key, season): 'YYYY-MM-DD'} — the day the season became whole,
    which is the day it was finished (see became_whole).

    Says nothing about whether the season is actually complete: that needs the
    episode total, which lives on the show record, so the caller decides (see
    compute_live_shows, which only keeps this for a season it has just bucketed
    as completed). A season with no dated episodes is absent rather than dated
    ""; "I don't know when" and "finished on the epoch" must never be confused.

    `tz` HAS NO DEFAULT, deliberately. This date decides which month a completed
    season is recorded on, and a default would let a call site that never thought
    about the question file somebody's late-evening viewing a month late — see
    local_day for the measurement.
    """
    out: dict[tuple[str, int], str] = {}
    for key, entry in (state.get("shows") or {}).items():
        for season_s in (entry.get("seasons") or {}):
            day = became_whole(*_season_record(entry, season_s), tz)
            if day:
                out[(key, int(season_s))] = day
    return out


def movies_in_range(state: dict, start_date: str, end_date: str,
                    tz: ZoneInfo) -> list[dict]:
    """Films with a play whose day falls within [start_date, end_date]
    (YYYY-MM-DD, inclusive, the viewer's own days), as [{key, ids, title, year,
    watched_at}] — one entry per film, carrying its latest play in the range.

    EVERY PLAY COUNTS, not only a film's latest: a film watched in January and
    again in March was watched in both months.

    A FILM TAKEN OFF A MONTH STAYS OFF IT for the plays it was taken off over
    (distrakt_month_film_hides.covered_until): a later play in that month is a
    real re-watch, and shows it again. No play is deleted for it — the plays are
    the record of what was watched; the month's films are what the month shows.

    The bounds are the viewer's own days, so every play is read in the viewer's
    own zone to be compared against them (see local_day).
    """
    hides = state.get(_HIDES) or {}
    out = []
    for key, film in (state.get("movies") or {}).items():
        latest = ""
        for when, _source in film.get("plays") or [(film.get("watched_at"), "")]:
            day = local_day(when, tz)
            if not day or not start_date <= day <= end_date:
                continue
            hidden = hides.get((day[:7], str(key)))
            epoch = watched_at_epoch(when)
            if hidden is not None and (epoch is None or epoch <= hidden):
                continue
            latest = max(latest, str(when))
        if latest:
            # The identity travels with it: the page needs something to name when
            # a film has to be removed, and the title is not an identifier.
            out.append({"key": key, "ids": dict(film.get("ids") or {}),
                        "title": film.get("title") or "", "year": film.get("year"),
                        "watched_at": latest})
    return out


async def films_in_month(user_id: int, month_key: str, tz: ZoneInfo) -> list[dict]:
    """The films this viewer watched in one month of their own days — read for
    that month alone, the films it hides left off (movies_in_range)."""
    first, last = month_bounds(month_key)
    state = await load_state(user_id, [], films_between=(first, last))
    return movies_in_range(state, first, last, tz)


async def films_watched(user_id: int, tz: ZoneInfo, year: int | None = None) -> list[dict]:
    """Every film this viewer has watched — in `year` of their own days, or ever
    — newest play first, one entry per film carrying its latest play: what the
    rankings board's film import offers.

    A FILM TAKEN OFF A MONTH IS STILL HERE: taking it off changed what that
    month shows, and the film was still watched (and the app's own play of a film
    added by mistake is still a play — it is never deleted)."""
    first, last = ((f"{year:04d}-01-01", f"{year:04d}-12-31") if year is not None
                   else ("1971-01-01", f"{date.today().year + 1:04d}-12-31"))
    state = await load_state(user_id, [], films_between=(first, last))
    films = movies_in_range({**state, _HIDES: {}}, first, last, tz)
    return sorted(films, key=lambda film: film["watched_at"], reverse=True)


def month_bounds(month_key: str) -> tuple[str, str]:
    """('YYYY-MM-01', 'YYYY-MM-<last>') for a 'YYYY-MM' key."""
    import calendar as _calendar
    year, month = store.parse_month_key(month_key)
    last = _calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last:02d}"


# ---------------------------------------------------------------------------
# which sources count, for one account
# ---------------------------------------------------------------------------

async def tracker_ports(settings, user_id: int) -> list:
    """Every (source, port) pair this account has linked whose port reads one
    person's viewing, MOST TRUSTED FIRST — for a caller that asks the service
    itself something (the recently-watched read a rollover offers from).

    THE ORDER IS THE ACCOUNT'S AND IT IS LOAD-BEARING IN ONE NARROW PLACE: the
    FIRST entry that has a number for a season is the source whose count the
    bucket rule acts on and a frozen month keeps (counts.primary_count). Registry
    order answered that for everybody, and did not follow a LINK: a service
    unlinked long ago went on deciding from the number it last left behind.
    Narrowing to the linked ports fixes that; `prefs.tracker_order` is where the
    viewer says which way round they want what remains.

    WHICH SERVICES COUNT AS LINKED IS WHICH ONES THIS SETTINGS OBJECT CARRIES A
    USABLE CREDENTIAL FOR: `auth.viewer.settings_for_user` builds it by replacing
    every source's token with THIS account's own, so a source configured on it is
    one this account has an identity for.

    LESS A SOURCE LINKED TO ANOTHER ACCOUNT THAN ITS HISTORY WAS READ FROM
    (history_passes.withheld): nothing is asked of the new account until the
    viewer has answered whether its history replaces the old one, and meanwhile
    the old account's plays read as an unlinked source's — counted, and marked
    as nobody asked.
    """
    prefs = await source_prefs.load(user_id)
    withheld = await history_passes.withheld(user_id)
    linked = frozenset(str(source) for source, provider in providers.registered().items()
                       if provider.is_configured(settings) and str(source) not in withheld)
    ports = providers.for_tracker_ports(prefs, linked, settings)
    order = prefs.tracker_order([source for source, _port in ports])
    return sorted(ports, key=lambda pair: order.index(str(pair[0])))


async def history_sources(settings, user_id: int) -> list[str]:
    """The history sources whose plays count for this account's tracker, most
    trusted first: every service it has linked that reads one person's viewing
    (`tracker_ports`, in the viewer's order), then the app's own plays where it
    holds any of a SHOW — what a season's counts are asked of, and what a row
    says was read. The app's own history holds only films a viewer added by hand
    today; named beside every season, it would read as a service that knows none
    of them."""
    names = [str(source) for source, _port in await tracker_ports(settings, user_id)]
    local = providers.LOCAL_HISTORY
    if await db.run(lambda conn: stored_plays.holds(conn, user_id, local, "show")):
        names.append(local)
    return names


# ---------------------------------------------------------------------------
# a month's reading, made current
# ---------------------------------------------------------------------------

async def current_state(settings, user_id: int, roster: list[dict], *, force: bool = False,
                        films_between: tuple[str, str] | None = None,
                        also: Iterable[Mapping] = ()) -> dict:
    """The watch state a page draws `roster` (its records) from, made current:
    every pass the viewer's sources owe run first and waited for
    (history_passes.ensure_current — `force`, the tracker's Refresh or a month
    being frozen, owes one whatever the hour), then the state read for the
    roster's titles — and `also`'s, records a page asks about without drawing
    them live (a month's settled verdicts) — and `films_between`'s films with it.

    THE VIEWER'S OWN FLOOR IS APPLIED HERE AND NOWHERE ELSE. A season somebody is
    watching AGAIN has a history full of plays about the previous run; counting
    those reports the new pass as finished before it began, and settles it onto
    the month the ORIGINAL viewing ended in. Every pass that reads a state and
    asks whether a season is complete — the live month, the payload's history
    read, the unsettled drain, the freeze — comes through here with its roster,
    which is where the floors are stored, so a reader added later inherits the
    rule without having to know it exists.
    """
    with span("wh.passes", force=force):
        unreadable = await history_passes.ensure_current(settings, user_id, force=force)
    state = await load_state(user_id, wanted([*(roster or ()), *also]),
                             films_between=films_between)
    state[_UNREADABLE] = unreadable
    # THE SERVICE IDS THE PLAYS NAME GO BACK TO THE ROSTER, because the state
    # answers "what has been watched" and the record answers "who can be asked".
    with span("wh.learn_source_ids", roster=len(roster or ())):
        await _learn_source_ids(user_id, state, roster)
    # AND WHAT THE ROSTER CANNOT REACH comes off the stored calendar: ids, names
    # and networks. See naming.py. Costs one indexed count when there is nothing
    # owed, and no network ever.
    with span("wh.fill_names"):
        await naming.fill_from_calendar(user_id, settings)
    # WHAT DISK COULD NOT ANSWER IS ASKED, a title at a time and at most daily,
    # ONLY FOR WHAT THIS LOAD IS DRAWING (`roster`): a viewer's rows across every
    # month they ever filed grow without end, and asked of all of them an
    # ordinary load's cost grew with the account's history rather than its page.
    with span("wh.ask_what_disk_cannot"):
        drawn = {str(record_key(record)) for record in roster or ()}
        await arrival.ask_for_missing_ids(user_id, settings, within=drawn)
        await arrival.ask_for_missing_networks(user_id, settings, within=drawn)
        await film_snapshots.repair(user_id, settings)
        await film_snapshots.name_untitled(user_id)
    return apply_history_floor(state, history_floors(roster), viewer_tz(settings))


async def _learn_source_ids(user_id: int, state: dict, roster: list[dict]) -> None:
    """Write onto each roster record the SERVICE IDS its plays have named.

    A PLAY IS HOW A SERVICE'S OWN ID ARRIVES for a title that was filed from
    somewhere else, and the ROSTER RECORD is what decides who can be asked about
    a title: live.detail_source and live.named_sources both read `ids[source]`
    off the record. So a row whose watch history one service was answering for
    could report that service unconfigured the moment the OTHER service's
    credential went away, because nothing had written down what the plays
    already proved. ONLY A HISTORY SOURCE'S OWN ID, add-only: the shared ids are
    what a record is KEYED on, and improving one of those is the identity
    waterfall's business."""
    shows = state.get("shows") or {}
    learnable = [name for name, source in providers.history_sources().items()
                 if source.declared.has_remote_pass]
    written: set[str] = set()
    for record in roster or []:
        key = record_key(record)
        if str(key) in written:
            continue
        known = (shows.get(str(key)) or {}).get("ids") or {}
        carried = record.get("ids") or {}
        learned = {name: known[name] for name in learnable
                   if known.get(name) not in (None, "")
                   and carried.get(name) in (None, "")}
        if learned:
            # Every row of this identity is written at once, so the other seasons
            # of the same title need no pass of their own.
            written.add(str(key))
            await store.learn_ids(user_id, key, learned)


async def refresh_title(settings, user_id: int, record: dict) -> list[str]:
    """Re-read ONE title from every source this viewer's history holds — its own
    history where a source has one, otherwise that source's pass made whatever
    the hour (history_passes.reread_title) — and wait for it. Returns the sources
    that could not be read.

    FOR A TITLE THE VIEWER HAS JUST PUT ON THE TRACKER, and for "work this out
    again" on a settled verdict: both want that title as each service holds it
    NOW, which the hourly pass may not have read yet. It is also how a stored
    date nothing else will move is corrected — a play a bulk import re-dated and
    the service has since put back is restated by the title's own history.

    Each source's own id for the title is the store's (identity.every_id) beneath
    the record's own, so a title the record knows by one service only is still
    re-read from the other."""
    key = record_key(record)
    ids = await title_identity.every_id(key.media, record.get("ids") or {}, key=str(key))
    return await history_passes.reread_title(settings, user_id, str(key.media), ids)


# ---------------------------------------------------------------------------
# the app's own plays: films the viewer adds by hand
# ---------------------------------------------------------------------------

def _hand_play_id(key: str, watched_at: int) -> str:
    """A hand-added play's id: a name-based UUID of the film's key and the
    instant, so one film on one instant is one play however often it is added
    (`record_film`)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"distrakt-hand-play:{key}@{int(watched_at)}"))


async def record_film(user_id: int, key: str, ids: Mapping, watched_at: int, *,
                      title: str = "", year=None) -> None:
    """A film the viewer says they watched at `watched_at` (epoch seconds UTC),
    stored as a play of the app's OWN history — which no service holds, so it is
    never filed as one: a film added here and filed as Trakt's would be counted
    by Trakt's rules and vanish the moment Trakt's history was read again.

    THE PLAY'S ID IS THE FILM AND ITS INSTANT (`_hand_play_id`), so the same
    film added on two days is two viewings, and added again on the same day —
    taken off a month and put back, or a second press — is the same play rather
    than a second line of the panel's list. Every hand add is filed at noon of its
    day, so two adds on one day were always one viewing by SAME_VIEWING_SECONDS;
    a fresh id each time only drew it twice. A backup restored twice is still one
    play (the id is the play).
    The title is registered through the store's one way in, like every writer of
    plays, and the words the add found it by (`title`, `year`) SEED the store
    where no service states them yet (descriptions.seed_words) — a month's films
    are drawn in the store's words, and a film nobody has described would
    otherwise draw nameless until it is. It is NEWS for nothing: the tracker
    raises no question about a film."""
    ids = collect_ids(ids or {})
    play = stored_plays.Play(_hand_play_id(key, watched_at), "movie", int(watched_at),
                             ids=ids, title_key=str(key))
    await stored_plays.upsert(user_id, providers.LOCAL_HISTORY, [play], news=False)
    if title or year not in (None, ""):
        now = db.now()
        await db.transaction(lambda conn: descriptions.seed_words(
            conn, "movie", ids, title=title, year=year, now=now))


async def hide_film(user_id: int, key: str, month: str) -> None:
    """Take a film off an open month's films: every play of it in that month up
    to now stops showing there, and a play made later in the month — a real
    re-watch — shows it again.

    NO PLAY IS DELETED, OF ANY SOURCE. The plays are the record of what was
    watched; a month's films are what the month shows, and this changes only
    that. Deleting a service's play would leave the store no longer mirroring the
    service until the title happened to be re-read — and bring the play back as
    news when it was."""
    store.parse_month_key(month)
    now = db.now()
    await db.execute(
        "INSERT INTO distrakt_month_film_hides (user_id, month, title_key, covered_until, "
        "created_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id, month, title_key) "
        "DO UPDATE SET covered_until = excluded.covered_until",
        (int(user_id), str(month), str(key), now, now))


async def unhide_film(user_id: int, key: str, month: str) -> None:
    """Undo `hide_film` for one month: the viewer has added the film back to it
    by hand, which says it was watched then."""
    await db.execute(
        "DELETE FROM distrakt_month_film_hides WHERE user_id = ? AND month = ? AND title_key = ?",
        (int(user_id), str(month), str(key)))
