"""Every play a viewer's history sources report, stored — and the two writes that
store them.

ONE ROW PER PLAY (`watch_plays`, app/db.py's migration 52), for every title a
history source reports, not only the tracker's: a source's own spelling of the
play (`play_id`), the title store's key for the title plus the episode's
coordinate, and when. A play points at its episode by (title key, season,
number) and never needs an `episodes` row — most plays have none (91% of one
real history) — so the coordinate is the reference and the row a join where it
exists.

WHY IT LIVES IN THE TITLE STORE. A play is filed under the store's key, moved by
the store's re-keys (app/metadata/holders.py) and by its entry moves
(merge.entry, by the service's own id the play keeps), and re-filed when the
store learns which season of its title a service's entry is (`refile_named`) —
all of them the store's own writes, inside its own transactions. And every
feature that reads plays (the tracker, a details panel, the rankings board's
film import) already reads the store.

THE TWO WRITES, and every caller is one of them: `upsert` — these plays, by
their play ids — and `replace_titles` — these titles' plays for one source,
exactly, so a play the source no longer holds goes. A sweep is one caller; a
mark made here or a scrobble is another. EACH IS SET-BASED AND WRITTEN IN
BOUNDED TURNS (`TURN_PLAYS`): every read and every decision — which title each
play is (`metadata.plan_registering`, the store's one way in), which season, and
what would change — is made before the write lock, and a turn writes its rows in
a fixed number of statements however many plays it holds (app/db.py's
`transaction` says why the count must not grow). AND THEY WRITE ONLY WHAT WOULD
CHANGE: a play stored as it arrives is not written again, so a pass that
re-reads a day it already read, or a title's re-read that finds nothing new,
writes nothing at all.

`fresh` IS NEWS, AND ONLY A CHANGE MAKES IT. A caller says whether what it writes
is news (`news`): an incremental pass, a title's re-read or a mark is; a first
fill or a re-read of the whole history is history. Even then only an INSERTED
play or a date moved LATER (a service's "watched again") is fresh — a play that
arrives as it is stored, or whose date moved earlier, raises nothing, or every
pass would re-ask yesterday's questions. A flag already set is never cleared
here: clearing is the tracker's, in the transaction that writes the questions
it raised.
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple

import anyio.to_thread

from .. import db, metadata, providers
from . import descriptions, groups, tables

# HOW MANY PLAYS A TURN WRITES. A turn holds the writer queue for its deciding's
# check and its statements; a whole history (26,353 plays for one real viewer) in
# one turn would hold every other write in the process behind it, and a turn per
# play would be a turn per row. A title's plays are never split across turns
# (`replace_titles`), so one large title is a turn of its own.
TURN_PLAYS = 1_000

_MEDIA = ("show", "movie")


# ONE PLAY AS A SOURCE REPORTS IT — the shape a history port's pass hands over,
# declared beside the port contract (providers.HistoryPlay says what each field
# is) because a port builds it and cannot import the store. The store's own name
# for it.
Play = providers.HistoryPlay


class Written(NamedTuple):
    """What a write did: plays inserted, rewritten and removed, how many of them
    it marked fresh — and the play ids of exactly the plays it INSERTED
    (`inserted_ids`), in the order given, never one that was already stored. A
    mark's Undo takes back what its press added and nothing it found there: the
    same mark pressed twice inserts nothing the second time, and so has nothing
    to undo."""
    inserted: int = 0
    updated: int = 0
    removed: int = 0
    fresh: int = 0
    inserted_ids: tuple[str, ...] = ()

    def __add__(self, other: "Written") -> "Written":  # type: ignore[override]
        return Written(*(mine + theirs for mine, theirs in zip(self, other)))


# ---------------------------------------------------------------------------
# what a source's play says
# ---------------------------------------------------------------------------

def known_date(source: str, watched_at: int | None) -> int | None:
    """`watched_at` as a date, or None for "watched, day unknown" — THE ONE
    PLACE a source's way of not knowing becomes no date at all. Each source
    declares where its placeholder dates end (HistoryDeclaration.unknown_before:
    Trakt dates a dateless play in 1970, Simkl anything before 2000); a play filed
    on its placeholder would be a season finished in January 1970, a real month
    sorted before everything."""
    return _dated(providers.history_source(source).declared, watched_at)


def _dated(declared: providers.HistoryDeclaration, watched_at: int | None) -> int | None:
    """`known_date` for a source whose declaration the caller already holds — a
    write resolves it once, not once for each of a whole history's plays."""
    if watched_at is None:
        return None
    before = declared.unknown_before
    watched_at = int(watched_at)
    return None if before is not None and watched_at < before else watched_at


def _checked(declared: providers.HistoryDeclaration, play: Play) -> Play:
    """`play` refused where it cannot be stored, its date read by `known_date`'s
    rule for the source that `declared` describes."""
    if play.media not in _MEDIA:
        raise ValueError(f"a play is of a show or a movie, not {play.media!r}")
    if not play.play_id:
        raise ValueError("a play needs the source's id for it")
    if play.media == "movie" and (play.season is not None or play.number is not None):
        raise ValueError("a film's play has no episode")
    if play.media == "show" and play.number is None:
        raise ValueError("an episode's play needs its number")
    if play.own_id is None and play.title_key is None and not play.ids:
        raise ValueError("a play must name its title")
    return play._replace(watched_at=_dated(declared, play.watched_at),
                         own_id=None if play.own_id in (None, "") else str(play.own_id))


# ---------------------------------------------------------------------------
# which title and which season — decided before the lock
# ---------------------------------------------------------------------------

def _title_of(play: Play) -> tuple:
    """The plays that name ONE title, for registering it once: a service's entry
    by its own id; otherwise the key and ids the play states."""
    if play.own_id is not None:
        return (play.media, "own", play.own_id)
    return (play.media, "key", play.title_key or "",
            json.dumps(dict(play.ids or {}), sort_keys=True, default=str))


def _registering(source: str, plays: list[Play]) -> tuple[list[tuple], list[metadata.Registering]]:
    """Each title the plays name, once, as the store registers it — every id
    its plays state merged, the first play's winning."""
    order: list[tuple] = []
    titles: dict[tuple, metadata.Registering] = {}
    for play in plays:
        title = _title_of(play)
        held = titles.get(title)
        if held is None:
            order.append(title)
            titles[title] = metadata.Registering(
                play.media, dict(play.ids or {}), play.title_key,
                None if play.own_id is None else (source, play.own_id))
        else:
            titles[title] = held._replace(
                ids={**dict(play.ids or {}), **dict(held.ids or {})},
                filed_under=held.filed_under or play.title_key)
    return order, [titles[title] for title in order]


# Each title's group of one service: the entry it is, where the store has one.
def _groups_sql(source: str) -> str:
    return (f"SELECT json_group_array(json_array(title_key, {groups.column(tables.TITLES, source, 'id')})) "
            f"FROM {tables.TITLES} WHERE title_key IN (SELECT value FROM json_each(?))")


def _coordinates(conn: db.Connection, source: str, plays: list[Play],
                 keys: list[str]) -> list[tuple[int | None, int | None]]:
    """Each play's episode IN ITS TITLE'S NUMBERING — (season, number) — or a
    season of None for a play whose title's season is not known yet.

    A SERVICE CAN FILE A LATER SEASON AS A TITLE OF ITS OWN, numbering it from
    season 1 (Simkl does, for anime, and says which season it is in its season
    list — descriptions.named_season). A play of such an entry filed at the
    entry's own S1E5 would tick the TITLE's season 1, on every panel and in every
    count. So for a service that names seasons, an episode is the title's:
      1. where the service itself states the title's coordinate (`Play.stated`);
      2. else, where the store holds which season the entry is: that season, the
         entry's own season 1 (or that season itself) read as it;
      3. else, where the entry is not its title's group (the title's group of the
         service is ANOTHER entry): unknown — held with no season, drawn and
         counted nowhere, until the store learns which season it is
         (`refile_named`, from the service's season list);
      4. else the entry's own numbering, which is its title's: the entry IS the
         title's group, or the title has no group of the service at all.
    A service that never names seasons files its entries in the title's own
    numbering, and its coordinate is the title's."""
    out: list[tuple[int | None, int | None]] = [(play.season, play.number) for play in plays]
    if not descriptions.names_seasons(source):
        for at, play in enumerate(plays):
            if play.stated is not None:
                out[at] = (int(play.stated[0]), int(play.stated[1]))
        return out
    asking = [at for at, play in enumerate(plays)
              if play.media == "show" and play.stated is None and play.own_id is not None]
    named = descriptions.named_seasons(conn, source, "show", (plays[at].own_id for at in asking))
    group_of: dict[str, Any] = {}
    if asking:
        (found,) = conn.execute(_groups_sql(source), (json.dumps(
            sorted({keys[at] for at in asking})),)).fetchone()
        group_of = {str(key): entry for key, entry in json.loads(found)}
    asked = set(asking)
    for at, play in enumerate(plays):
        if play.stated is not None:
            out[at] = (int(play.stated[0]), int(play.stated[1]))
        elif at in asked:
            season = named.get(str(play.own_id))
            group = group_of.get(keys[at])
            if season is not None:
                out[at] = (season if play.season in (1, season) else None, play.number)
            elif group is not None and str(group) != play.own_id:
                out[at] = (None, play.number)
    return out


# ---------------------------------------------------------------------------
# what would change — decided before the lock
# ---------------------------------------------------------------------------

_COLUMNS = ("media", "title_key", "own_id", "season", "number", "watched_at")


class _Stored(NamedTuple):
    rowid: int
    play_id: str
    media: str
    title_key: str
    own_id: str | None
    season: int | None
    number: int | None
    watched_at: int | None


_STORED = ("json_group_array(json_array(rowid, play_id, media, title_key, own_id, season, "
           "number, watched_at))")
_BY_PLAY_SQL = (f"SELECT {_STORED} FROM watch_plays WHERE user_id = ? AND source = ? "
                "AND play_id IN (SELECT value FROM json_each(?))")
_BY_TITLE_SQL = (f"SELECT {_STORED} FROM watch_plays WHERE user_id = ? AND source = ? "
                 "AND own_id IN (SELECT value FROM json_each(?))")


def _stored(conn: db.Connection, sql: str, user_id: int, source: str,
            values: Iterable[str]) -> list[_Stored]:
    (found,) = conn.execute(sql, (user_id, source, json.dumps(sorted(set(values))))).fetchone()
    return [_Stored(*row) for row in json.loads(found)]


def _later(new: int | None, old: int | None) -> bool:
    """Whether a play's date MOVED LATER — a service saying it was watched again.
    A date where there was none counts: the play is newly placed in time."""
    return new is not None and (old is None or new > old)


class _Planned(NamedTuple):
    """One turn, decided: the rows to insert and rewrite (each a JSON array in
    `_INSERT_SQL` / `_UPDATE_SQL`'s layout), the rowids to remove, and the titles
    to register."""
    inserts: list[list]
    updates: list[list]
    removes: list[int]
    registration: metadata.Registration
    fresh: int

    @property
    def empty(self) -> bool:
        return not (self.inserts or self.updates or self.removes) and self.registration.empty


def _plan(conn: db.Connection, user_id: int, source: str, plays: list[Play], *,
          news: bool, scope: list[tuple[str, str]] | None, now: int) -> _Planned:
    """One turn's decisions: every play's title and season, and what writing them
    would change. `scope`, for a replace, is the (media, own id) titles whose
    stored plays not among `plays` are removed."""
    order, registering = _registering(source, plays)
    registration = metadata.plan_registering(conn, registering, now=now)
    key_of = {title: found.key for title, found in zip(order, registration.identities)
              if found is not None}
    keys = []
    for play in plays:
        key = key_of.get(_title_of(play))
        if key is None:
            raise ValueError(f"a {source} play names no title the store can register: "
                             f"{play.play_id}")
        keys.append(key)
    coordinates = _coordinates(conn, source, plays, keys)

    stored = {row.play_id: row for row in _stored(conn, _BY_PLAY_SQL, user_id, source,
                                                  (play.play_id for play in plays))}
    removes: list[int] = []
    if scope:
        owned = set(scope)
        arriving = {play.play_id for play in plays}
        for row in _stored(conn, _BY_TITLE_SQL, user_id, source, (own for _m, own in scope)):
            if (row.media, row.own_id) in owned and row.play_id not in arriving:
                removes.append(row.rowid)
    inserts: list[list] = []
    updates: list[list] = []
    fresh = 0
    for play, key, (season, number) in zip(plays, keys, coordinates):
        values = [play.media, key, play.own_id, season, number, play.watched_at]
        row = stored.get(play.play_id)
        if row is None:
            inserts.append([play.play_id, *values, int(news)])
            fresh += int(news)
            continue
        if values == [getattr(row, column) for column in _COLUMNS]:
            continue
        marks = news and _later(play.watched_at, row.watched_at)
        updates.append([row.rowid, *values, int(marks)])
        fresh += int(marks)
    return _Planned(inserts, updates, removes, registration, fresh)


# ---------------------------------------------------------------------------
# the writes — a fixed number of statements a turn
# ---------------------------------------------------------------------------

_INSERT_SQL = (
    "INSERT INTO watch_plays (user_id, source, play_id, media, title_key, own_id, season, "
    "number, watched_at, fresh) SELECT :user, :source, "
    + ", ".join(f"json_extract(r.value, '$[{at}]')" for at in range(8))
    + " FROM json_each(:rows) r WHERE true ORDER BY r.key")
# By rowid, read before the lock — the payload drives (CROSS JOIN), a seek per
# row, as every payload-driven write in the store does.
_UPDATE_SQL = (
    "UPDATE watch_plays SET "
    + ", ".join(f"{column} = json_extract(r.value, '$[{at + 1}]')"
                for at, column in enumerate(_COLUMNS))
    + ", fresh = CASE WHEN json_extract(r.value, '$[7]') THEN 1 ELSE watch_plays.fresh END "
    "FROM json_each(:rows) r WHERE watch_plays.rowid = json_extract(r.value, '$[0]')")
_REMOVE_SQL = "DELETE FROM watch_plays WHERE rowid IN (SELECT value FROM json_each(:rows))"


def _apply(conn: db.Connection, planned: _Planned, *, user_id: int, source: str) -> Written:
    """One turn written, inside its transaction: the removals, the new plays,
    the rewritten ones, then the titles registered — after the rows, so a title
    that answers to another key moves the rows just written with it."""
    if planned.removes:
        conn.execute(_REMOVE_SQL, {"rows": json.dumps(planned.removes)})
    if planned.inserts:
        conn.execute(_INSERT_SQL, {"user": user_id, "source": source,
                                   "rows": json.dumps(planned.inserts)})
    if planned.updates:
        conn.execute(_UPDATE_SQL, {"rows": json.dumps(planned.updates)})
    planned.registration.apply(conn)
    return Written(len(planned.inserts), len(planned.updates), len(planned.removes),
                   planned.fresh, tuple(str(row[0]) for row in planned.inserts))


async def _write_turn(user_id: int, source: str, plays: list[Play], *, news: bool,
                      scope: list[tuple[str, str]] | None) -> Written:
    """One bounded turn: decided outside the writer queue (db.decide) and used in
    the turn while what it read reads the same — and A TURN THAT WOULD CHANGE
    NOTHING TAKES NO TURN AT ALL. That much is safe to decide outside the queue
    because the passes that write one viewer's plays from one source run one at
    a time, so nothing else writes these rows between the deciding and the turn;
    a re-key landing meanwhile moves stored rows and changes none of what they
    say."""
    now = db.now()

    def prepare(conn: db.Connection) -> _Planned:
        return _plan(conn, user_id, source, plays, news=news, scope=scope, now=now)

    decided = await db.decide(prepare)
    if decided.value.empty:
        return Written()

    def write(conn: db.Connection, planned: _Planned) -> Written:
        return _apply(conn, planned, user_id=user_id, source=source)

    return await db.transaction(write, prepare=prepare, decided=decided)


async def upsert(user_id: int, source: str, plays: Iterable[Play], *, news: bool) -> Written:
    """These plays for (`user_id`, `source`), by play id: each new one inserted,
    each stored one rewritten where it says something else, nothing else touched
    — the write a pass reading newer plays makes, and a mark. `news` says whether
    a new play or a date moved later is fresh (the module docstring). In bounded
    turns of `TURN_PLAYS`; a turn that fails raises, and the turns before it stay
    written — an upsert again is the same upsert."""
    declared = providers.history_source(source).declared
    # A whole history is tens of thousands of plays, and checking them is a pass
    # over each (MEASURED: 75 ms for 26,357) — on a worker thread, not the loop.
    checked = await anyio.to_thread.run_sync(
        lambda: _deduped([_checked(declared, play) for play in plays]))
    out = Written()
    for at in range(0, len(checked), TURN_PLAYS):
        out += await _write_turn(user_id, source, checked[at:at + TURN_PLAYS], news=news,
                                 scope=None)
    return out


async def replace_titles(user_id: int, source: str,
                         titles: Mapping[tuple[str, str], Iterable[Play]], *,
                         news: bool) -> Written:
    """Each title's plays for (`user_id`, `source`) made exactly these — keyed
    by (media, the source's own id for the title) — the plays given upserted as
    `upsert` does and every other stored play of that title removed, so a play
    the source no longer holds (deleted there, re-dated, a backdated add moved)
    goes. An empty list removes the title's plays. A title is never split across
    turns, so each is replaced whole or not at all; a turn holds titles until it
    holds `TURN_PLAYS` plays.

    BY THE SOURCE'S OWN ID, because a title's re-read is a question the source
    answers about ITS entry — and that is what the plays keep (`own_id`)
    wherever the store files them. A source with no ids of its own has no
    re-read, so it has nothing to replace."""
    declared = providers.history_source(source).declared
    # On a worker thread, as `upsert`'s checks are: a whole re-read is every play.
    batches = await anyio.to_thread.run_sync(lambda: _batched(declared, titles))
    out = Written()
    for scope, plays in batches:
        out += await _write_turn(user_id, source, plays, news=news, scope=scope)
    return out


def _batched(declared: providers.HistoryDeclaration,
             titles: Mapping[tuple[str, str], Iterable[Play]]
             ) -> list[tuple[list[tuple[str, str]], list[Play]]]:
    """`replace_titles`' turns: each title's plays checked, and titles gathered
    into turns of up to `TURN_PLAYS` plays without splitting one."""
    batches: list[tuple[list[tuple[str, str]], list[Play]]] = []
    for (media, own), given in titles.items():
        own = str(own)
        checked = _deduped([_checked(declared, play) for play in given])
        for play in checked:
            if (play.media, play.own_id) != (media, own):
                raise ValueError(f"a play of {play.media} {play.own_id} given as {media} {own}")
        if not batches or (batches[-1][1] and len(batches[-1][1]) + len(checked) > TURN_PLAYS):
            batches.append(([], []))
        batches[-1][0].append((str(media), own))
        batches[-1][1].extend(checked)
    return batches


def _deduped(plays: list[Play]) -> list[Play]:
    """One play per play id, the last given standing — a play id is the play."""
    return list({play.play_id: play for play in plays}.values())


# ---------------------------------------------------------------------------
# what a pass asks of what is stored
# ---------------------------------------------------------------------------

# One row however many titles: the (user_id, source, own_id) index answers it.
_TITLES_SQL = ("SELECT json_group_array(json_array(media, own_id)) FROM "
               "(SELECT DISTINCT media, own_id FROM watch_plays "
               "WHERE user_id = ? AND source = ? AND own_id IS NOT NULL)")
_NEWEST_SQL = "SELECT MAX(watched_at) FROM watch_plays WHERE user_id = ? AND source = ?"


async def stored_titles(user_id: int, source: str) -> set[tuple[str, str]]:
    """Every title (media, the source's own id for it) `source` has plays of
    stored for `user_id` — what a complete re-read of the source is compared
    with, so a title it no longer holds is the one whose plays go."""
    def read(conn: db.Connection) -> set[tuple[str, str]]:
        (found,) = conn.execute(_TITLES_SQL, (user_id, str(source))).fetchone()
        return {(str(media), str(own)) for media, own in json.loads(found)}
    return await db.run(read)


async def newest(user_id: int, source: str) -> int | None:
    """When the newest DATED play `source` has stored for `user_id` was watched
    (epoch seconds), or None when it has none — where a pass reading only what is
    new carries on from."""
    def read(conn: db.Connection) -> int | None:
        (found,) = conn.execute(_NEWEST_SQL, (user_id, str(source))).fetchone()
        return None if found is None else int(found)
    return await db.run(read)


# ---------------------------------------------------------------------------
# a source's plays forgotten — only ever the viewer's own, confirmed act
# ---------------------------------------------------------------------------

# Both answered by the (user_id, source, own_id) index's leading columns.
_COUNT_SQL = "SELECT COUNT(*) FROM watch_plays WHERE user_id = ? AND source = ?"
_NEXT_ROWIDS_SQL = ("SELECT json_group_array(rowid) FROM (SELECT rowid FROM watch_plays "
                    "WHERE user_id = ? AND source = ? LIMIT ?)")
_FORGET_SQL = ("DELETE FROM watch_plays WHERE user_id = ? AND source = ? "
               "AND rowid IN (SELECT value FROM json_each(?))")


async def count(user_id: int, source: str) -> int:
    """How many plays `source` has stored for `user_id`."""
    def read(conn: db.Connection) -> int:
        (found,) = conn.execute(_COUNT_SQL, (int(user_id), str(source))).fetchone()
        return int(found)
    return await db.run(read)


class NotHeldHere(ValueError):
    """A play of a source the app does not hold alone — one a pass reads back
    from its service, which no removal here could make stick."""


def _refuse_unless_held(source: str) -> None:
    """Refuse a removal of `source`'s plays unless the app holds them ALONE
    (`readable_back` false: the app's own plays, `providers.LOCAL_HISTORY`). A
    service's play is that service's record and its next pass would read it
    straight back, so asking to remove one is refused (NotHeldHere) rather than
    quietly undone later."""
    if providers.history_source(source).declared.readable_back:
        raise NotHeldHere(f"{source}'s plays are read back from {source}")


# One of the app's own plays, by everything that names it. `IS` because a
# film's season and number are NULL, and a film named is a film's play only.
_REMOVE_DATED_SQL = ("DELETE FROM watch_plays WHERE user_id = ? AND source = ? "
                     "AND title_key = ? AND season IS ? AND number IS ? AND watched_at = ?")
_REMOVE_UNDATED_SQL = ("DELETE FROM watch_plays WHERE user_id = ? AND source = ? "
                       "AND title_key = ? AND season IS ? AND number IS ? "
                       "AND watched_at IS NULL AND play_id = ?")


async def remove_held(user_id: int, source: str, title_key: str, watched_at: int | None, *,
                      season: int | None = None, number: int | None = None,
                      play_id: str | None = None) -> int:
    """Delete ONE play `source` holds — the viewer taking back a play they made
    here — and say how many went (0 where it had gone already).

    WHAT NAMES IT: the viewer, the source, the title, the episode (`season` and
    `number`; neither, for a film) and the instant. Two episodes watched in one
    go share an instant — a catch-up stamps every episode with one — so the
    episode is part of the name, and a film's call (no episode) names a film's
    play only. A play with NO DATE has no instant to be named by: `watched_at`
    None, and its `play_id` names it — a source spells one undated play per
    episode, so the id is the play (refused without one, never read as "every
    undated play of the title").

    ONLY A SOURCE THE APP HOLDS ALONE (`_refuse_unless_held`). ONE STATEMENT in
    the writer's turn, by everything above — so a row re-filed meanwhile by a
    re-key is still the title's, and nothing of another viewer's, another
    source's or another episode's can be named."""
    _refuse_unless_held(source)
    named = (int(user_id), str(source), str(title_key),
             None if season is None else int(season), None if number is None else int(number))
    if watched_at is None:
        if not play_id:
            raise ValueError("a play with no date is named by its play id")
        result = await db.execute(_REMOVE_UNDATED_SQL, (*named, str(play_id)))
    else:
        result = await db.execute(_REMOVE_DATED_SQL, (*named, int(watched_at)))
    return int(result.rowcount or 0)


# The plays a list of play ids names, for one viewer and source — what they were
# filed under, then the delete: the (user_id, source, play_id) unique key's own
# columns, the ids a payload.
_NAMED_WHERE = ("WHERE user_id = ? AND source = ? "
                "AND play_id IN (SELECT value FROM json_each(?))")
_NAMED_SEASONS_SQL = ("SELECT json_group_array(json_array(title_key, season)) "
                      f"FROM watch_plays {_NAMED_WHERE}")


async def remove_held_ids(user_id: int, source: str,
                          play_ids: Iterable[str]) -> list[tuple[str, int | None]]:
    """Delete the plays `source` holds for `user_id` among `play_ids`, and say
    what each was a play of — (title key, season; None for a film) per play
    removed — so the caller can tell the tracker which seasons changed.

    WHAT AN UNDO TAKES BACK: the plays one press inserted, named by the ids the
    write returned (`Written.inserted_ids`). A play gone already is simply not
    there; one the viewer marked again since under the same id is the same play
    and goes. ONLY A SOURCE THE APP HOLDS ALONE (`_refuse_unless_held`), and only
    this viewer's rows, so ids copied from somebody else name nothing here.
    TWO STATEMENTS, one transaction, however many ids — the read of what they
    were filed under, then the delete."""
    _refuse_unless_held(source)
    named = (int(user_id), str(source), json.dumps(sorted({str(i) for i in play_ids})))

    def work(conn: db.Connection) -> list[tuple[str, int | None]]:
        (found,) = conn.execute(_NAMED_SEASONS_SQL, named).fetchone()
        conn.execute(f"DELETE FROM watch_plays {_NAMED_WHERE}", named)
        return [(str(key), None if season is None else int(season))
                for key, season in json.loads(found)]
    return await db.transaction(work)


# A season's plays of one source, for one viewer: the (user_id, title_key,
# season) index's three columns, then the source.
_SEASON_WHERE = "WHERE user_id = ? AND title_key = ? AND season = ? AND source = ?"


async def count_held_season(user_id: int, source: str, title_key: str, season: int) -> int:
    """How many plays `source` holds of one season of a title for `user_id` —
    the number a removal of them all asks the viewer to confirm, and what the
    confirming press checks is still true (app/auth/second_press.py)."""
    _refuse_unless_held(source)

    def read(conn: db.Connection) -> int:
        (found,) = conn.execute(f"SELECT COUNT(*) FROM watch_plays {_SEASON_WHERE}", (
            int(user_id), str(title_key), int(season), str(source))).fetchone()
        return int(found)
    return await db.run(read)


async def remove_held_season(user_id: int, source: str, title_key: str, season: int) -> int:
    """Delete every play `source` holds of one season of a title for `user_id`,
    and say how many went — the viewer clearing their own marks of a season.

    ONLY A SOURCE THE APP HOLDS ALONE (`_refuse_unless_held`), so a service's
    plays of the same season are never touched. ONE STATEMENT, however many: a
    season is at most a few dozen plays a viewing, never a history, so it needs
    no turns (`forget` takes a whole source in turns). Who may call it is the
    caller's question — a removal of history is the viewer's own act, confirmed
    with the count `count_held_season` read."""
    _refuse_unless_held(source)
    result = await db.execute(f"DELETE FROM watch_plays {_SEASON_WHERE}", (
        int(user_id), str(title_key), int(season), str(source)))
    return int(result.rowcount or 0)


async def forget(user_id: int, source: str) -> int:
    """Every play `source` has stored for `user_id` deleted, and how many went.

    IN BOUNDED TURNS, like every write here: which rows go is read BEFORE the
    lock — the next `TURN_PLAYS` of them — and a turn is a transaction of ONE
    statement deleting exactly those, through the writer queue, so a whole history
    (26k plays for one real viewer) never holds the write lock for more than a
    turn and the count of statements never grows with it. The rows a turn names
    are re-checked against the viewer and the source as it deletes them, so a
    row gone or re-filed meanwhile is simply not there to delete.

    CUT SHORT, IT LEAVES WHAT IT HAD NOT REACHED and calling it again finishes:
    nothing here is undone by stopping half way, and nothing is half-written.
    Who may call it is the caller's question — deleting a history is only ever
    the viewer's own, twice-confirmed act (app/auth/second_press.py)."""
    def next_rows(conn: db.Connection) -> list[int]:
        (found,) = conn.execute(_NEXT_ROWIDS_SQL,
                                (int(user_id), str(source), TURN_PLAYS)).fetchone()
        return json.loads(found)

    def delete(rows: list[int]):
        return lambda conn: conn.execute(
            _FORGET_SQL, (int(user_id), str(source), json.dumps(rows))).rowcount

    gone = 0
    while rows := await db.run(next_rows):
        gone += await db.transaction(delete(rows))
    return gone


# ---------------------------------------------------------------------------
# what a reader asks of what is stored — inside the caller's read (db.run)
# ---------------------------------------------------------------------------

class Stored(NamedTuple):
    """One stored play as a reader sees it: which row (for clearing its `fresh`
    flag), whose, what title and episode, and when (None: day unknown)."""
    rowid: int
    source: str
    media: str
    title_key: str
    own_id: str | None
    season: int | None
    number: int | None
    watched_at: int | None


_READ = ("json_group_array(json_array(p.rowid, p.source, p.media, p.title_key, p.own_id, "
         "p.season, p.number, p.watched_at))")

# A title's plays: those filed under its key, and those of a service's entry the
# reader names by that service's own id (a service re-points its shared ids,
# never its own, so a play the store files elsewhere can still be the title the
# reader holds by that id). Each half a seek — (user_id, title_key, season), then
# (user_id, source, own_id) — the payload driving (CROSS JOIN), the halves
# de-duplicated by rowid, one row however many.
_TITLES_READ_SQL = f"""
SELECT {_READ} FROM watch_plays p WHERE p.rowid IN (
    SELECT p.rowid FROM json_each(:keys) k CROSS JOIN watch_plays p
    WHERE p.user_id = :user AND p.title_key = k.value
    UNION
    SELECT p.rowid FROM json_each(:owns) o CROSS JOIN watch_plays p
    WHERE p.user_id = :user AND p.source = json_extract(o.value, '$[0]')
      AND p.own_id = json_extract(o.value, '$[1]'))
  AND p.source IN (SELECT value FROM json_each(:sources))
"""

_FILMS_READ_SQL = f"""
SELECT {_READ} FROM watch_plays p
WHERE p.user_id = :user AND p.media = 'movie' AND p.watched_at BETWEEN :start AND :end
  AND p.source IN (SELECT value FROM json_each(:sources))
"""

# The titles a span's show plays are filed under: the span's plays are read, not
# its titles' whole histories, so the reader asks for those whole afterwards by
# key. The user's plays are walked once (no index orders them by instant; one
# viewer's 26k rows), and the answer is one aggregated row.
_SHOWS_PLAYED_SQL = """
SELECT json_group_array(title_key) FROM (
    SELECT DISTINCT p.title_key FROM watch_plays p
    WHERE p.user_id = :user AND p.media = 'show' AND p.watched_at BETWEEN :start AND :end
      AND p.source IN (SELECT value FROM json_each(:sources)))
"""

# The handful waiting: the partial index on (user_id) WHERE fresh = 1 answers it.
_FRESH_READ_SQL = f"SELECT {_READ} FROM watch_plays p WHERE p.user_id = ? AND p.fresh = 1"
_CLEAR_FRESH_SQL = ("UPDATE watch_plays SET fresh = 0 "
                    "WHERE rowid IN (SELECT value FROM json_each(?)) AND fresh = 1")
_HOLDS_SQL = ("SELECT EXISTS (SELECT 1 FROM watch_plays "
              "WHERE user_id = ? AND source = ? AND media = ?)")


def _read(conn: db.Connection, sql: str, params) -> list[Stored]:
    (found,) = conn.execute(sql, params).fetchone()
    return [Stored(*row) for row in json.loads(found)]


def read_titles(conn: db.Connection, user_id: int, sources: Iterable[str],
                keys: Iterable[str], owns: Iterable[tuple[str, str]]) -> list[Stored]:
    """Every play of `sources` filed under one of `keys`, or of an entry named
    (source, its own id) in `owns` — one read."""
    return _read(conn, _TITLES_READ_SQL, {
        "user": int(user_id), "sources": json.dumps(sorted(set(map(str, sources)))),
        "keys": json.dumps(sorted(set(map(str, keys)))),
        "owns": json.dumps(sorted({(str(source), str(own)) for source, own in owns}))})


def read_films(conn: db.Connection, user_id: int, sources: Iterable[str],
               start: int, end: int) -> list[Stored]:
    """Every film play of `sources` watched between `start` and `end` (epoch
    seconds, inclusive) — one read. A film with no date is in no span."""
    return _read(conn, _FILMS_READ_SQL, {
        "user": int(user_id), "sources": json.dumps(sorted(set(map(str, sources)))),
        "start": int(start), "end": int(end)})


def shows_played_between(conn: db.Connection, user_id: int, sources: Iterable[str],
                         start: int, end: int) -> set[str]:
    """The keys of the shows `sources` hold a play of between `start` and `end`
    (epoch seconds, inclusive) — one read. A play with no date is in no span."""
    (found,) = conn.execute(_SHOWS_PLAYED_SQL, {
        "user": int(user_id), "sources": json.dumps(sorted(set(map(str, sources)))),
        "start": int(start), "end": int(end)}).fetchone()
    return set(json.loads(found))


def read_fresh(conn: db.Connection, user_id: int) -> list[Stored]:
    """Every play still marked fresh — news the tracker has not acted on."""
    return _read(conn, _FRESH_READ_SQL, (int(user_id),))


def clear_fresh(conn: db.Connection, rowids: Iterable[int]) -> None:
    """The plays named acted on, inside the caller's transaction — the one that
    writes what they raised, so a failure before it commits leaves them fresh and
    the next read raises them again. One statement however many."""
    wanted = sorted({int(rowid) for rowid in rowids})
    if wanted:
        conn.execute(_CLEAR_FRESH_SQL, (json.dumps(wanted),))


# ---------------------------------------------------------------------------
# a viewer's recent viewings, newest first, a page at a time
# ---------------------------------------------------------------------------

class Recent(NamedTuple):
    """One dated play as the recent-viewings list draws it. Its REFERENCE is
    (`source`, `play_id`) — the table's own unique key for the viewer — and
    never the row's rowid: watch_plays has no INTEGER PRIMARY KEY, so VACUUM
    renumbers its rowids, and a pass's `replace_titles` deletes and re-inserts a
    title's plays under new ones. A choice posted as a rowid could come back
    naming another play, or nobody's; a play id names the same play for as long
    as it exists (`viewed`)."""
    source: str
    play_id: str
    media: str
    title_key: str
    season: int | None
    number: int | None
    watched_at: int


class Cursor(NamedTuple):
    """Where the next page starts: just older than the last play drawn. The
    rowid is a TIE-BREAK between plays of one instant and nothing more — a
    cursor lives for one scroll, and its worst case, a pass re-inserting plays
    mid-scroll under new rowids, is a viewing drawn twice in the list, never a
    wrong write, since a choice is posted by reference."""
    watched_at: int
    rowid: int


class RecentPage(NamedTuple):
    """One page of `recent`: its plays, newest first, and the cursor of the
    page after it (None: this is the oldest)."""
    plays: list[Recent]
    after: Cursor | None


# THE SHAPE A (user_id, watched_at) INDEX SERVES WITH NO SORT: equality on the
# viewer, a range on the instant — the index's entries end with the rowid, so the
# cursor's (watched_at, rowid) and the order are both the index's own — and the
# sources filtered row by row. Without the index it is the same answer, the
# planner sorting one viewer's plays instead (MEASURED on a copy of dev, 45,779
# dated plays: about 10 ms a page). A page fetches one row more than it draws, to
# know whether another follows.
_RECENT_SQL = (
    "SELECT rowid, source, play_id, media, title_key, season, number, watched_at "
    "FROM watch_plays WHERE user_id = :user "
    "AND source IN (SELECT value FROM json_each(:sources)) AND watched_at IS NOT NULL{after} "
    "ORDER BY watched_at DESC, rowid DESC LIMIT :limit")
_RECENT_FIRST_SQL = _RECENT_SQL.format(after="")
_RECENT_AFTER_SQL = _RECENT_SQL.format(after=" AND (watched_at, rowid) < (:at, :rowid)")


def recent(conn: db.Connection, user_id: int, sources: Iterable[str], *,
           after: Cursor | None, limit: int) -> RecentPage:
    """`user_id`'s DATED plays of `sources`, newest first, `limit` at a time —
    the first page with `after` None, each later one from the page before's
    cursor. ONE STATEMENT a page, keyset-paged — never an offset, which reads
    every play it skips and shifts by one whenever a play arrives above it: a
    play added while the viewer scrolls lands where its instant puts it, above
    the cursor or in a page still to come, so no page repeats a play or skips
    one. A play with no date has no place in an order by time and is not
    listed. Inside the caller's read (db.run)."""
    wanted = sorted({str(source) for source in sources})
    if not wanted or limit <= 0:
        return RecentPage([], None)
    params: dict[str, Any] = {"user": int(user_id), "sources": json.dumps(wanted),
                              "limit": int(limit) + 1}
    sql = _RECENT_FIRST_SQL
    if after is not None:
        sql = _RECENT_AFTER_SQL
        params.update(at=int(after.watched_at), rowid=int(after.rowid))
    rows = [tuple(row) for row in conn.execute(sql, params).fetchall()]
    drawn = rows[:limit]
    last = drawn[-1] if len(rows) > limit else None
    return RecentPage([Recent(*row[1:]) for row in drawn],
                      None if last is None else Cursor(int(last[7]), int(last[0])))


_VIEWED_SQL = ("SELECT source, play_id, media, title_key, season, number, watched_at "
               "FROM watch_plays WHERE user_id = ? AND source = ? AND play_id = ? "
               "AND watched_at IS NOT NULL")


def viewed(conn: db.Connection, user_id: int, source: str, play_id: str) -> Recent | None:
    """The dated play `(source, play_id)` names FOR `user_id` — what a choice
    from `recent` posted, read back — or None: gone since it was drawn, undated,
    or ANOTHER VIEWER'S. The viewer is part of the key, so a reference copied
    from someone else's list names nothing here; a caller answers None by asking
    again, never by guessing which play was meant."""
    row = conn.execute(_VIEWED_SQL, (int(user_id), str(source), str(play_id))).fetchone()
    return None if row is None else Recent(*tuple(row))


_SOURCE_READ_SQL = ("SELECT json_group_array(json_object('play_id', play_id, 'media', media, "
                    "'title_key', title_key, 'own_id', own_id, 'season', season, "
                    "'number', number, 'watched_at', watched_at)) "
                    "FROM watch_plays WHERE user_id = ? AND source = ?")


async def of_source(user_id: int, source: str) -> list[dict]:
    """Every play `source` holds for `user_id`, as plain fields — what a backup
    carries of a source this app alone holds (a service's plays can be read from
    the service again; the app's own cannot)."""
    def read(conn: db.Connection) -> list[dict]:
        (found,) = conn.execute(_SOURCE_READ_SQL, (int(user_id), str(source))).fetchone()
        return json.loads(found)
    return await db.run(read)


def holds(conn: db.Connection, user_id: int, source: str, media: str) -> bool:
    """Whether `source` has any play of a `media` title stored for `user_id`."""
    (found,) = conn.execute(_HOLDS_SQL, (int(user_id), str(source), str(media))).fetchone()
    return bool(found)


# ---------------------------------------------------------------------------
# a season the store learns
# ---------------------------------------------------------------------------

def _own_season(row: str) -> str:
    """The season a play's id names in `providers.entry_play_id`'s spelling —
    what follows the entry's own id and a colon is 'S<season>E<number>' — on the
    row `row`."""
    rest = f"substr({row}.play_id, length({row}.own_id) + 2)"
    return f"CAST(substr({rest}, 2, instr({rest}, 'E') - 2) AS INTEGER)"


_OWN_SEASON = _own_season("p")

# A held play of each named entry, given the season its title knows it as —
# every viewer's at once. The rows are found by the named entries driving the
# join (CROSS JOIN fixes the order), each viewer a seek into (user_id, source,
# own_id) — a handful of seeks, where letting the planner choose walked every
# play of the instance — and the rowids they answer are a list the update
# seeks into (an IN subquery is never flattened back into a scan).
_REFILE_SQL = f"""
UPDATE watch_plays SET season = (
    SELECT json_extract(n.value, '$[1]') FROM json_each(:named) n
    WHERE json_extract(n.value, '$[0]') = watch_plays.own_id)
WHERE rowid IN (
    SELECT p.rowid FROM json_each(:named) n CROSS JOIN users u CROSS JOIN watch_plays p
    WHERE p.user_id = u.id AND p.source = :source
      AND p.own_id = json_extract(n.value, '$[0]')
      AND p.media = 'show' AND p.season IS NULL
      AND p.play_id GLOB p.own_id || ':S[0-9]*E[0-9]*'
      AND {_OWN_SEASON} IN (1, json_extract(n.value, '$[1]')))
"""


def refile_named(conn: db.Connection, source: str,
                 named: Iterable[tuple[str, str, int | None]]) -> None:
    """Each held play of an entry the store has just learned the season of —
    (title key, the entry's own id, the season of its title it is) as
    descriptions.write_named files them — given that season, inside the caller's
    transaction, in one statement however many. `_coordinates` held them: a play
    of an entry that is not its title's group, whose season the store did not
    know, would have ticked the title's own season 1. Its own coordinate is read
    back from its play id (`providers.entry_play_id`). Only a HELD play is re-filed: a play
    filed under a season the service stated, or the entry's own numbering, said
    so at the time, and the next re-read of the title restates it."""
    known = [[str(own), int(season)] for _key, own, season in named if season is not None]
    if known:
        conn.execute(_REFILE_SQL, {"named": json.dumps(known), "source": str(source)})


# ---------------------------------------------------------------------------
# an entry whose title's group changed
# ---------------------------------------------------------------------------

# Every show entry of one service filed under the titles named, with the entry
# the title's group of that service is (or NULL, it has none).
def _entries_sql(source: str) -> str:
    return (f"SELECT json_group_array(json_array(i.service_id, "
            f"{groups.column(tables.TITLES, source, 'id', 't')})) "
            f"FROM json_each(?) k CROSS JOIN {tables.SERVICE_IDS} i "
            f"ON i.title_key = k.value AND i.source = ? AND i.media = 'show' "
            f"JOIN {tables.TITLES} t ON t.title_key = i.title_key")


# Each play of the entries given — every viewer's, found as `_REFILE_SQL` finds
# them — given the season `_coordinates` decides from its own coordinate: the
# season the store names for its entry ([1]) where it names one, none where the
# entry is not its title's group ([2]), else its own. Only a play whose season is
# unknown or its own: one filed under any other season had it stated by the
# service, or named by the store, and neither depends on which entry is the group.
_REDECIDE_SQL = f"""
UPDATE watch_plays SET season = (
    SELECT CASE
        WHEN json_extract(e.value, '$[1]') IS NOT NULL THEN
            CASE WHEN {_own_season('watch_plays')} IN (1, json_extract(e.value, '$[1]'))
                 THEN json_extract(e.value, '$[1]') END
        WHEN json_extract(e.value, '$[2]') THEN NULL
        ELSE {_own_season('watch_plays')} END
    FROM json_each(:entries) e WHERE json_extract(e.value, '$[0]') = watch_plays.own_id)
WHERE rowid IN (
    SELECT p.rowid FROM json_each(:entries) e CROSS JOIN users u CROSS JOIN watch_plays p
    WHERE p.user_id = u.id AND p.source = :source
      AND p.own_id = json_extract(e.value, '$[0]')
      AND p.media = 'show'
      AND p.play_id GLOB p.own_id || ':S[0-9]*E[0-9]*'
      AND (p.season IS NULL OR p.season = {_OWN_SEASON}))
"""


def redecide_entries(conn: db.Connection, source: str, keys: Iterable[str]) -> None:
    """Every play of every entry `source` files under the titles `keys`, its
    season decided again by `_coordinates`' rule — inside the caller's
    transaction, after a write that changed WHICH ENTRY IS A TITLE'S GROUP.

    `_coordinates` decides a play's season once, and part of what it reads is
    whether the play's entry is its title's group: the group's own numbering is
    the title's, any other entry's is not. A merge can change that afterwards —
    two titles that both had a group of the service become one, and one of the
    two entries is no longer the group (merge.titles); an entry moves onto a title
    whose group is another entry, or off a title that is left with none
    (merge.entry). Left as they were, a demoted entry's own S1E5 would tick the
    title's real season 1, and a play held because its entry was not the group
    would stay held when nothing else is. A play filed under a season the service
    stated is not told from its play id where the two agree — and there they say
    the same thing."""
    if not descriptions.names_seasons(source):
        return
    (found,) = conn.execute(_entries_sql(source),
                            (json.dumps(sorted(set(map(str, keys)))), str(source))).fetchone()
    group_of = {str(own): group for own, group in json.loads(found)}
    if not group_of:
        return
    named = descriptions.named_seasons(conn, source, "show", group_of)
    entries = [[own, named.get(own), int(group is not None and str(group) != own)]
               for own, group in group_of.items()]
    conn.execute(_REDECIDE_SQL, {"entries": json.dumps(entries), "source": str(source)})
