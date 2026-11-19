"""The tracker's record store: two tables, and the shape of what they hold.

ONE JOB — read and write `distrakt_months`, `distrakt_month_records`,
`distrakt_user_seasons` and `distrakt_prompt_dismissals`. No Trakt calls, no
bucketing decisions, no lifecycle. Deciding what a season's record BECOMES as its
life proceeds lives beside this module, not in it, so a store operation can be
tested against a database and nothing else.

MONTH FACTS AND VIEWER FACTS ARE DIFFERENT RECORDS, STORED SEPARATELY. "This
season premiered in July" is true of July for ever; "you are four episodes into
it" is true only right now and of no month at all. Keeping both on one row meant
the second could only be kept current by copying the row onto every month the
season was live in, and answering "what am I behind on?" meant unioning every
month and deduping — so a title's presence on today's list depended on which
month had last copied it forward.

  distrakt_months         the month-level state: whether the month is frozen,
                          when its totals were last refreshed, the films
                          snapshotted at freeze time. Keyed (user_id, month).
  distrakt_month_records  what a month announced or settled, keyed
                          (user_id, month, kind, identity, season). `kind` is IN
                          the key on purpose: a season that premiered AND was
                          settled in the same month holds two rows on it, which
                          is two different statements rather than a duplicate.
  distrakt_user_seasons   what the viewer is in the middle of, keyed
                          (user_id, identity, season) and belonging to no month.
                          keepup and catchup are two STATES of one row, so a
                          season finishing its run is an UPDATE.

A SEASON LIVES IN UP TO TWO OF THREE PLACES AT ONCE: the month it premiered in,
the viewer's list, and the month that settled it.

A PREMIERE RECORD CARRIES NO VIEWER PROGRESS. `watched` is meaningless on one and
neither written nor read there — it is a snapshot of the show as it premiered,
which is what makes it safe to keep for ever and safe to correct when a later
season lookup reports a different episode total.

WHAT NAMES A RECORD. A season is identified by (media, match_source, match_id) —
the shared id namespace the identity waterfall landed in, plus the id in it (see
app/providers/base.py). NOT by the id of whichever service happened to report it:
keying on that would make the same season arriving from a second service a second
record for ever, with nothing to say the two were the same. The service's own ids
travel on the record as ordinary attributes, because they are still what you need
to CALL that service — `record["ids"]["trakt"]` is how you ask Trakt about a
season, and `record["match_id"]` is how you find it here.

In memory a month is the same `doc` dict the renderers have always consumed —
    {month, closed, totals_refreshed_at, movies?, shows: [record, ...]}
— so load_month assembles that shape from distrakt_months plus that month's
records, and save_month writes it back.
"""
from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Iterable, Mapping
from typing import NamedTuple
from datetime import date
from enum import StrEnum

from .. import clock, db, metadata
from ..metadata import descriptions
from ..metadata import labels as title_labels
from ..metadata import panel as store_panel
from ..providers.base import ItemKey, Media, collect_ids, item_key, resolve_key

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


class RecordKind(StrEnum):
    """What a stored record IS — the STORAGE vocabulary.

    A StrEnum, so the member IS the stored string: it goes into the `kind` column
    and out into the browser's JSON with no conversion at either boundary.

    Four kinds belong to a month and two belong to the viewer, and which table a
    kind lives in is not a second fact to remember — MONTH_KINDS and USER_KINDS
    below are derived from this set and are what every caller asks.

    Separate from Bucket, which is the RENDER vocabulary: what a SECTION of the
    page and of the Discord notices is called. The two are mapped once, in
    BUCKET_OF_KIND, and nowhere else.
    """
    SERIES_PREMIERE = "series_premiere"
    SEASON_PREMIERE = "season_premiere"
    COMPLETED = "completed"
    ABANDONED = "abandoned"
    KEEPUP = "keepup"
    CATCHUP = "catchup"


class Bucket(StrEnum):
    """The closed set of section names the month and the Discord notices group
    by — the RENDER vocabulary.

    A StrEnum for the same reason RecordKind is: `row["bucket"]` reaches
    templates/_distrakt_rows.html and the notice headers as a plain string with no
    conversion. The template COMPARES against these spellings — `show.bucket ==
    'keepup'` and `in ('new', 'returning')` decide what a row draws — so they
    cannot change without changing it too.

    CATCHUP RENDERS AS "Cleanup", which is why this enum is not simply RecordKind
    under another name: what the viewer's own notices call that section is
    established and renaming it would be a user-visible change to something nobody
    asked to have renamed.
    """
    NEW = "new"
    RETURNING = "returning"
    KEEPUP = "keepup"
    CLEANUP = "cleanup"
    COMPLETED = "completed"
    ABANDONED = "abandoned"


# The ONE mapping between the two vocabularies. Every renderer, every section
# header and every grouping in the browser resolves through this; a second copy of
# it anywhere is how a kind would come to render under two different headings.
BUCKET_OF_KIND: dict[RecordKind, Bucket] = {
    RecordKind.SERIES_PREMIERE: Bucket.NEW,
    RecordKind.SEASON_PREMIERE: Bucket.RETURNING,
    RecordKind.KEEPUP: Bucket.KEEPUP,
    RecordKind.CATCHUP: Bucket.CLEANUP,
    RecordKind.COMPLETED: Bucket.COMPLETED,
    RecordKind.ABANDONED: Bucket.ABANDONED,
}

# Which kinds each table may hold. Named as sets rather than restated at each
# query, because "is this a month record?" is asked by the lifecycle, the
# renderers and the two migrate verbs below, and a disagreement between two of
# them would file a record in the wrong table.
PREMIERE_KINDS = frozenset({RecordKind.SERIES_PREMIERE, RecordKind.SEASON_PREMIERE})
SETTLED_KINDS = frozenset({RecordKind.COMPLETED, RecordKind.ABANDONED})
MONTH_KINDS = PREMIERE_KINDS | SETTLED_KINDS
USER_KINDS = frozenset({RecordKind.KEEPUP, RecordKind.CATCHUP})


class MonthStanding(StrEnum):
    """Where a month stands relative to the calendar: over, in progress, or not
    yet begun.

    Named here with month_key because it is the same fact — a month is addressed
    by a "YYYY-MM" string, and everything that has to know whether that string is
    behind, around or ahead of today asks the same question of it. It was being
    asked with an inline comparison at each place that needed it, in slightly
    different words, which is how a month that was over came to be rendered as
    one still in progress.

    Not a stored value: nothing in either table holds it, because it changes
    without anything being written. It is derived from the key and the clock every
    time it is wanted.
    """
    PAST = "past"
    CURRENT = "current"
    FUTURE = "future"


def month_standing(month: str, today: date | None = None) -> MonthStanding:
    """Where `month` ("YYYY-MM") stands relative to `today`.

    Whole months, not days: a month is in progress from its 1st to its last, and
    the tracker's rules — what freezes, what previews, what a notice may say — all
    turn on the month rather than on where inside it we are.
    """
    today = today or clock.today()
    here = (today.year, today.month)
    there = parse_month_key(month)
    if there < here:
        return MonthStanding.PAST
    return MonthStanding.CURRENT if there == here else MonthStanding.FUTURE


def bucket_of_kind(kind: RecordKind | str) -> Bucket:
    """The section a record of `kind` renders under. The only reader of
    BUCKET_OF_KIND that callers outside this module should need."""
    return BUCKET_OF_KIND[RecordKind(kind)]


def premiere_kind(season: int | None) -> RecordKind:
    """Which premiere a season number is: a SERIES premiere (a first season) or a
    SEASON premiere (a later one).

    The two are separate record kinds rather than one kind sorted by season number
    when something renders. They are two distinct sections of the month's first
    notice, and deriving the split at every render is how the two come to
    disagree — so the split is decided ONCE, here, at the moment a record is made.
    """
    return RecordKind.SERIES_PREMIERE if int(season or 1) <= 1 else RecordKind.SEASON_PREMIERE


# The identity columns, in key order. Named once because both record tables, the
# dismissals table and every lookup in this package are built from them.
IDENTITY_COLUMNS = ("media", "match_source", "match_id")

# The columns that hold ids, and which ID_KEYS namespace each one holds. Both
# directions read from this one mapping: the column names carry the historical
# `_id` suffix that Trakt's did, while `ids` uses the namespace names an Item
# uses, and a second table of the same fact would drift.
ID_COLUMNS = {
    "trakt_id": "trakt", "simkl_id": "simkl", "tmdb": "tmdb",
    "tvdb": "tvdb", "imdb": "imdb", "mal": "mal",
    # A SLUG IS PER SERVICE, and these two are why. Both services call a title's
    # readable name `slug` and disagree on it, so the single shared column that
    # came before them held whichever one wrote last — and a link built from it
    # was wrong for the other service, in both directions. That column is gone.
    "trakt_slug": "trakt_slug", "simkl_slug": "simkl_slug",
}

# The fields both tables share, in insert order. Split out because the two record
# tables differ only at their ends — a month record adds `month` and
# `abandoned_form`, a user record adds `came_back` — and writing the common part
# twice is how one of them would quietly stop storing a field.
#
# NO SEASON FACTS. A season's cadence, premiere and finale dates and whether it
# has started or finished airing are facts about the SHOW, which the title store
# holds for every service side by side (app/metadata/panel.py's season_summaries)
# and which change after a record is written — a season announced at four
# episodes airs thirteen. A record's copy of them could only ever be the answer
# at the moment it was written, so a record keeps none; every reader takes them
# from the store. Both tables still HAVE the columns until a migration drops
# them: nothing reads or writes them, and their defaults fill an insert.
# `total` stays: a settled record's x/y is what the viewer's verdict was reached
# on, and a listed row's is read by every question that asks how long a season
# is.
#
# SEASON_FACTS names the five, for the readers of something older than this rule
# — a backup taken while records still carried them is restored with them
# dropped (app/distrakt/backup.py).
SEASON_FACTS = ("cadence", "premiere", "finale", "started_airing", "finished_airing")
_SHARED_COLUMNS = (
    "kind", *IDENTITY_COLUMNS, "season", *ID_COLUMNS,
    "watched", "total", "added_by", "created_at",
)

# THE WORDS A MONTH RECORD KEEPS: what the title was called and who carried it,
# AS THE MONTH RECORDED THEM. A frozen month is a record, never recomputed, and a
# show renamed or moved since must still read the way the month announced it —
# so a month record stores its words, kept current from the title store while
# its month is open and fixed from the moment it freezes. A row on the viewer's
# OWN list stores none: it is drawn with the title store's words for its title,
# read in the same query (app/metadata/labels.py, `_USER_SELECT` below).
_SNAPSHOT_COLUMNS = ("title", "network")

# Every distrakt_month_records column except user_id, in insert order.
#
# `watched_by_source` / `total_by_source` are JSON objects keyed by source, held
# only on a MONTH record: a month that froze while two services disagreed has to
# keep both numbers, because it will never be recomputed and a single number
# would claim one of them was the answer. A user record has no such need — it is
# recomputed on every load, from whatever the services say now. `watched` and
# `total` beside them keep holding one number, the primary source's, so every
# reader that asks for one still gets one.
MONTH_RECORD_COLUMNS = ("month", *_SHARED_COLUMNS, *_SNAPSHOT_COLUMNS, "abandoned_form",
                        "watched_by_source", "total_by_source")

# Every distrakt_user_seasons column except user_id, in insert order.
#
# `history_from` is where the viewer's own history starts for this season — the
# watermark that tells a re-watch from the tracker meeting an old completion for
# the first time. It is here rather than only in the schema because it is a
# DECISION somebody made, not a derived count: nothing recomputes it, so a
# backup that omitted it would restore a tracker that had forgotten it and start
# counting a finished run's episodes all over again.
USER_RECORD_COLUMNS = (*_SHARED_COLUMNS, "came_back", "missing_sources_json",
                       "history_from")

# Columns whose value is coerced on the way to the database. Everything else
# passes through as the caller stated it.
_INT_COLUMNS = frozenset(("season", "watched", "total"))
_BOOL_COLUMNS = frozenset(("came_back",))
_TEXT_COLUMNS = frozenset(("title", "network", "added_by", "history_from"))
# Columns whose value is a small mapping in a record and JSON text in the
# database. Named here rather than serialized at each call site so a record can
# be handed around as a record — every reader of `watched_by_source` gets a dict,
# and only the two functions below ever see the text form. An empty mapping is
# stored as NULL, which is what "nobody wrote a breakdown down" already looks
# like on every row written before these columns existed.
_JSON_COLUMNS = frozenset(("watched_by_source", "total_by_source"))

# Who put a record there. Only CALENDAR records mean "the calendar says you're
# watching this", which is why removing one marks the show turned away there and
# removing any other kind does not. "" is a record written before the column
# existed.
ADDED_BY_CALENDAR = "calendar"
ADDED_BY_HISTORY = "history"
ADDED_BY_MANUAL = "manual"
ADDED_BY_VALUES = (ADDED_BY_CALENDAR, ADDED_BY_HISTORY, ADDED_BY_MANUAL)

# What an in-place update may touch. The identity, the season, the month and the
# kind are excluded because changing one of them addresses a DIFFERENT record —
# moving a season between kinds is a migration, not an update, and has its own
# verbs below. `added_by` is excluded because it records who FIRST filed the
# record and a live-counts write must not turn a calendar record into a manual
# one. `created_at` is excluded for the same reason.
_UPDATABLE_MONTH_COLUMNS = frozenset(MONTH_RECORD_COLUMNS) - {
    "month", "kind", *IDENTITY_COLUMNS, "season", "added_by", "created_at"}
# The user set differs twice over. `kind` IS updatable here, because keepup and
# catchup are two states of one record rather than two records — a season
# finishing its run changes the record it already has. `came_back` is not: it is
# the marker for a season that turned out not to have been finished, and only the
# viewer acknowledging it clears it, so a routine counts refresh written back
# without the flag must not dismiss a marker nobody has read.
#
# `missing_sources_json` is excluded for the same shape of reason and a different
# one: it is written by the removal check alone (see set_missing_sources), which
# is the only thing that has asked a service what it still holds. Every other
# write of a user record is a counts refresh built from a roster that carries no
# opinion on the matter, so leaving it updatable would have each of those quietly
# clear a mark by omission — the mark would appear after a removal check and
# vanish on the very next page load, which reads as the check not working.
#
# `history_from` is excluded on the `came_back` reasoning exactly: it is the
# viewer's answer to a question, and every other write of a user record is a
# counts refresh built from a roster that has no opinion about it. Leaving it
# updatable would have each of those clear the watermark by omission, so a
# re-watch the viewer had just declared would last until the next page load.
_UPDATABLE_USER_COLUMNS = frozenset(USER_RECORD_COLUMNS) - {
    *IDENTITY_COLUMNS, "season", "added_by", "created_at", "came_back",
    "missing_sources_json", "history_from"}


def _insert_sql(table: str, columns: tuple[str, ...]) -> str:
    return (f"INSERT INTO {table} (user_id, " + ", ".join(columns) + ") "
            "VALUES (" + ", ".join(["?"] * (1 + len(columns))) + ")")


_INSERT_MONTH_SQL = _insert_sql("distrakt_month_records", MONTH_RECORD_COLUMNS)
_INSERT_USER_SQL = _insert_sql("distrakt_user_seasons", USER_RECORD_COLUMNS)

# EVERY READ OF THE VIEWER'S LIST, with the words the title store has for each
# row's title beside it — one query for both, so no reader can be written that
# holds a row and not what it is called (app/metadata/labels.py).
_USER_SELECT = ("SELECT *, " + title_labels.tracker_columns("distrakt_user_seasons")
                + " FROM distrakt_user_seasons")

# The WHERE clauses that address one record. Written once each because every
# single-record read, update and delete below shares one of them, and a mismatch
# between two of them would be a cross-record write.
_IDENTITY_MATCH = " AND ".join(f"{c} = ?" for c in IDENTITY_COLUMNS)
_MONTH_ROW_WHERE = f"WHERE user_id = ? AND month = ? AND kind = ? AND {_IDENTITY_MATCH} AND season = ?"
# Addresses one season of one user in EITHER table: it is the whole key of a user
# record, and the part of a month record's key that is not the month and the kind.
_SEASON_WHERE = f"WHERE user_id = ? AND {_IDENTITY_MATCH} AND season = ?"


class UnkeyableRecord(ValueError):
    """A record that names no shared id, so nothing can tell it apart from
    another title of the same name. Raised rather than stored under a made-up
    identity — see app/providers/base.py's MATCH_SOURCES."""


def month_key(year: int, month: int) -> str:
    """The key a month is stored and addressed under: zero-padded "YYYY-MM".

    Here rather than in whichever caller needed one first, because the format is
    a STORAGE fact — it is the key half of distrakt_months' identity, and
    _MONTH_RE above is the same fact stated as a validator.

    THE ZERO-PADDING IS LOAD-BEARING, not cosmetic: several callers compare month
    keys with `<` and `>=` to decide which months are past, and the backward walk
    below orders by the column. String comparison only agrees with chronological
    order while every key is the same width, so "2026-7" would sort after
    "2026-12" and silently mis-file a month.
    """
    return f"{int(year):04d}-{int(month):02d}"


def parse_month_key(month: str) -> tuple[int, int]:
    """month_key's inverse: "YYYY-MM" back to (year, month).

    Beside month_key because it is the same fact read the other way, and the
    format has exactly one owner in this module — _MONTH_RE states it, month_key
    writes it, this reads it. Without an inverse every caller sliced the string
    itself, which came to nine copies of `int(key[:4]), int(key[5:7])` plus one
    written a second way as `key.split("-")`.

    Validates rather than slicing blindly. A caller handing this a date, an empty
    string or a "2026-7" gets a ValueError naming the value, instead of a plausible
    (2026, 0) that goes wrong somewhere further along.
    """
    _validate_month(month)
    return int(month[:4]), int(month[5:7])


def month_first_day(month: str) -> date:
    """The 1st of "YYYY-MM", for the callers that want a date rather than a pair.

    Several of them built `date(int(key[:4]), int(key[5:7]), 1)` inline. Named
    here so "the month starts on its first day" is stated once next to the format
    it is derived from.
    """
    year, month_number = parse_month_key(month)
    return date(year, month_number, 1)


def _validate_month(month: str) -> str:
    if not isinstance(month, str) or not _MONTH_RE.match(month):
        raise ValueError(f"month must be 'YYYY-MM', got {month!r}")
    return month


def _validate_kind(kind, allowed: frozenset[RecordKind], where: str) -> RecordKind:
    """`kind` as a RecordKind, refused if it cannot live in `where`.

    Checked at the boundary rather than left to the primary key, because a kind
    in the wrong table is not a constraint violation — both tables would accept
    the string quite happily, and the record would simply never be found again by
    the reader that expected it in the other one.
    """
    try:
        resolved = RecordKind(kind)
    except ValueError:
        raise ValueError(
            f"{kind!r} is not one of the tracker's record kinds "
            f"({', '.join(sorted(RecordKind))})") from None
    if resolved not in allowed:
        raise ValueError(
            f"{resolved} is not a {where} kind; those are "
            f"{', '.join(sorted(allowed))}")
    return resolved


def record_key(rec: dict) -> ItemKey:
    """The identity of a stored (or about-to-be-stored) record.

    Takes the triple when the record already carries one and otherwise runs the
    waterfall over its `ids`, so a caller building a record from a provider's
    payload does not have to resolve the key itself — and cannot resolve it a
    second, different way.
    """
    if rec.get("match_source") and rec.get("match_id"):
        return ItemKey(str(rec.get("media") or Media.SHOW),
                       str(rec["match_source"]), str(rec["match_id"]))
    key = resolve_key(rec.get("media") or Media.SHOW, rec.get("ids") or {})
    if key is None:
        raise UnkeyableRecord(
            f"{rec.get('title') or 'This title'} carries none of the shared ids "
            "the tracker files records under."
        )
    return key


def row_params(rec: dict) -> tuple:
    """(media, match_source, match_id, season) for a record — the tuple every
    single-record statement in this module ends with."""
    key = record_key(rec)
    return (key.media, key.match_source, key.match_id, int(rec["season"]))


def new_month_doc(month: str) -> dict:
    """A fresh, empty month document (not persisted until save_month)."""
    return {
        "month": _validate_month(month),
        "closed": False,
        "totals_refreshed_at": None,
        "shows": [],
    }


def normalize_show(show: dict) -> dict:
    """Build a full record from `show`, filling schema defaults.

    Resolves the identity here rather than at each call site, so a record that
    cannot be keyed is refused at the moment it is built and not two layers
    further on, where the caller no longer knows which title it came from.

    THE KIND IS REQUIRED AND IS NOT GUESSED. It decides which table the record
    lives in and, for a month record, is half of what addresses it — a default
    would file somebody's completed season as a premiere, and nothing downstream
    would ever notice. premiere_kind() is there for the callers that genuinely are
    making a premiere and want the series/season split made for them.
    """
    incoming = dict(show or {})
    key = record_key(incoming)
    kind = _validate_kind(incoming.get("kind"), frozenset(RecordKind), "stored")
    return {
        "media": key.media,
        "match_source": key.match_source,
        "match_id": key.match_id,
        "key": str(key),
        "season": int(incoming["season"]),
        "ids": collect_ids(incoming.get("ids") or {}),
        "title": str(incoming.get("title") or ""),
        "network": str(incoming.get("network") or ""),
        "kind": str(kind),
        "bucket": str(bucket_of_kind(kind)),
        "abandoned": kind is RecordKind.ABANDONED,
        "abandoned_form": incoming.get("abandoned_form"),
        "came_back": bool(incoming.get("came_back", False)),
        # EMPTY UNLESS A REMOVAL CHECK SAYS OTHERWISE. A caller stating a record
        # is describing what a title IS, never what a service has stopped holding
        # — only set_missing_sources has asked that question — so this is a
        # default here rather than a field a caller may supply.
        "missing_sources_json": "[]",
        "watched": int(incoming.get("watched") or 0),
        "total": int(incoming.get("total") or 0),
        "added_by": str(incoming.get("added_by") or ""),
        "created_at": incoming.get("created_at"),
        # Carried through as mappings; only a MONTH record has columns for them,
        # and a user record simply drops them on the way to the database because
        # MONTH_RECORD_COLUMNS is what names them.
        "watched_by_source": dict(incoming.get("watched_by_source") or {}),
        "total_by_source": dict(incoming.get("total_by_source") or {}),
    }


def _column_value(column: str, rec: dict):
    """One column's stored value from a record dict.

    One mapping for both tables and for both the insert and the update path, so
    "how is `watched` coerced?" has a single answer rather than one per statement.
    """
    if column in ID_COLUMNS:
        return (rec.get("ids") or {}).get(ID_COLUMNS[column])
    if column in _BOOL_COLUMNS:
        return 1 if rec.get(column) else 0
    if column in _INT_COLUMNS:
        return int(rec.get(column) or 0)
    if column in _TEXT_COLUMNS:
        return str(rec.get(column) or "")
    if column == "kind":
        return str(rec["kind"])
    if column in _JSON_COLUMNS:
        value = rec.get(column)
        return json.dumps(value) if value else None
    return rec.get(column)


def _insert_params(user_id: int, columns: tuple[str, ...], rec: dict) -> list:
    return [user_id, *(_column_value(c, rec) for c in columns)]


def _coerce_update(fields: dict, updatable: frozenset[str]) -> dict:
    """The subset of `updatable` present in `fields`, coerced for an in-place
    update. Anything that is not an updatable column is dropped.

    `ids` is expanded into its columns: a record learning an id it did not have
    when it was written is the one way an identity can be improved later, and the
    caller states it the same way it states one on an insert.
    """
    out: dict = {}
    for column, id_key in ID_COLUMNS.items():
        if column in updatable and id_key in (fields or {}).get("ids", {}):
            out[column] = fields["ids"][id_key]
    for name in (fields or {}):
        if name in updatable and name not in ID_COLUMNS:
            out[name] = _column_value(name, fields)
    return out


def _differences(existing, updates: dict) -> dict:
    """The subset of `updates` whose value the stored row does not already hold.

    EVERY LOAD RE-WRITES WHAT IT READ, otherwise. The live pass hands the same
    counts and dates back for every record on the page whether or not anything
    moved, so an unconditional update turned a plain read of a month into one
    write per row — a page of fifty seasons cost fifty pointless UPDATEs, every
    time anybody looked at it.

    A bool compares equal to the 0/1 SQLite stores it as, so no coercion is
    needed here; a column genuinely changing type would show up as a difference,
    which is the safe direction to be wrong in.
    """
    return {name: value for name, value in updates.items()
            if existing[name] != value}


def _stored_json(document) -> dict:
    """A JSON column back as a mapping, or an empty one.

    Unreadable reads as empty rather than raising: these columns hold a
    BREAKDOWN of numbers the row also carries in full, so the cost of not
    understanding one is a row that shows a single number, and refusing to render
    somebody's month over it would be far worse.
    """
    if not document:
        return {}
    try:
        parsed = json.loads(document)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _stored_list(document) -> list:
    """A JSON column back as a list, or an empty one.

    SEPARATE FROM `_stored_json` ABOVE BECAUSE THAT ONE ANSWERS `{}` TO EVERYTHING
    IT DOES NOT RECOGNISE, arrays included. Reading a stored array through it
    returns empty and raises nothing, so the column reads as "no value" no matter
    what is in it — which is the same silence as a working empty column, and
    exactly the failure a caller cannot see. Same tolerance for genuinely
    unreadable content, and same reason: a row that cannot be parsed should render
    without its extra rather than take the page down.
    """
    if not document:
        return []
    try:
        parsed = json.loads(document)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def row_to_record(row) -> dict:
    """A stored row from either table back into the record shape the renderers
    consume.

    One reader for both tables because the shape they hand out is the same one:
    the columns they do not share are read only when the row actually has them, so
    a month record carries `month` and `abandoned_form` while a user record
    carries `came_back`, and neither has to pretend to the other's fields.

    `key` and `bucket` are DERIVED rather than stored. `key` is the flat form of
    the three identity columns beside it and is what a client names a record by;
    `bucket` is what section the record renders under, which BUCKET_OF_KIND
    already answers from `kind`. Storing either would be a second copy of a fact
    that can go stale.
    """
    columns = set(row.keys())
    kind = RecordKind(row["kind"])
    ids = collect_ids({id_key: row[column] for column, id_key in ID_COLUMNS.items()})
    rec = {
        "media": row["media"],
        "match_source": row["match_source"],
        "match_id": row["match_id"],
        "key": item_key(row["media"], row["match_source"], row["match_id"]),
        "season": row["season"],
        "ids": ids,
        # THE STORE'S WORDS FOR A LISTED ROW, the record's own for a month record
        # (see _SNAPSHOT_COLUMNS above for why the two differ).
        "title": (row["label_title"] if "label_title" in columns else row["title"]) or "",
        "network": (row["label_network"] if "label_network" in columns
                    else row["network"]) or "",
        "kind": str(kind),
        "bucket": str(BUCKET_OF_KIND[kind]),
        # The manual "I gave up on this" the renderers ask about. Derived from the
        # kind, which IS that statement now that giving up moves the record onto
        # the month rather than setting a flag on it.
        "abandoned": kind is RecordKind.ABANDONED,
        "watched": row["watched"],
        "total": row["total"],
        "added_by": row["added_by"] or "",
        "created_at": row["created_at"],
    }
    if "month" in columns:
        rec["month"] = row["month"]
    # WHAT EACH SOURCE SAID, on a month that recorded it. A month frozen while
    # two services disagreed keeps both numbers here and can still render the
    # disagreement years later; a month frozen with one service linked has one
    # entry, which reads back identically to a single number. NULL — every row
    # written before the columns existed — reads as "no breakdown was written
    # down", not as "the sources agreed on nothing".
    for column in ("watched_by_source", "total_by_source"):
        if column in columns:
            rec[column] = _stored_json(row[column])
    if "abandoned_form" in columns:
        rec["abandoned_form"] = row["abandoned_form"]
    if "came_back" in columns:
        rec["came_back"] = bool(row["came_back"])
    # WHICH LINKED SERVICES HAVE STOPPED LISTING THIS TITLE. A list rather than a
    # flag because a title dropped at one service may still be held at the other,
    # and a row that only said "missing" could not say whose statement that was.
    # A row written before the column existed reads as an empty list — every
    # service still holds it, which is the right answer for a row nothing has
    # checked yet.
    if "missing_sources_json" in columns:
        rec["missing_sources"] = [
            str(name) for name in _stored_list(row["missing_sources_json"])]
    # WHERE THIS VIEWER'S CURRENT PASS THROUGH THE SEASON BEGINS, carried onto
    # the record because the live pass builds its history floors out of the rows
    # it is already holding rather than querying for them again
    # (watch_history.history_floors). "" is "no pass has been declared", which is
    # what every row starts as and is not the same as a floor at the epoch.
    if "history_from" in columns:
        rec["history_from"] = row["history_from"] or ""
    return rec


def _kind_filter(kinds: Iterable[RecordKind | str] | None) -> tuple[str, list[str]]:
    """An optional `AND kind IN (...)` clause and its parameters.

    Returns an empty clause for None rather than listing every kind, so "all of
    them" costs no query text and cannot fall behind a kind being added.
    """
    if kinds is None:
        return "", []
    values = [str(RecordKind(k)) for k in kinds]
    if not values:
        # An explicit empty selection is a caller asking for nothing, which is a
        # legitimate thing to ask for and must not silently mean "everything".
        return " AND 0", []
    return " AND kind IN (" + ", ".join(["?"] * len(values)) + ")", values


# ---------------------------------------------------------------------------
# the month row: whether it is frozen, when it refreshed, what films it kept
# ---------------------------------------------------------------------------

async def load_month(user_id: int, month: str) -> dict | None:
    """Return this user's stored month doc, or None if it has not been created.

    None — rather than an empty default — lets the callers distinguish an
    uninitialized month from an initialized-but-empty one.

    `shows` is every record the month holds, of every kind, in the order they
    were written. A reader that wants one kind asks month_records for it rather
    than filtering this, so the filter is stated once.
    """
    month = _validate_month(month)
    mrow = await db.fetch_one(
        "SELECT closed, totals_refreshed_at, movies_json FROM distrakt_months "
        "WHERE user_id = ? AND month = ?",
        (user_id, month),
    )
    if mrow is None:
        return None
    doc = {
        "month": month,
        "closed": bool(mrow["closed"]),
        "totals_refreshed_at": mrow["totals_refreshed_at"],
        "shows": await month_records(user_id, month),
    }
    # `movies` only exists on a frozen month (snapshotted at freeze time). Mirror
    # the file model, where the key was simply absent until then.
    if mrow["movies_json"] is not None:
        doc["movies"] = json.loads(mrow["movies_json"])
    return doc


async def save_month(user_id: int, doc: dict) -> None:
    """Persist a whole month doc for `user_id` in one transaction: upsert the
    month-level row, then replace the month's records with the doc's.

    Whole-doc replace matches how the freeze pass and the lazy init build a doc
    (from scratch, or by recomputing every record); the per-record verbs below
    write one record instead. Every record in `shows` must name a MONTH kind —
    the viewer's own list is not part of any month and is written through
    add_user_record.
    """
    month = _validate_month((doc or {}).get("month"))
    closed = 1 if doc.get("closed") else 0
    totals = doc.get("totals_refreshed_at")
    movies = doc.get("movies")
    movies_json = None if movies is None else json.dumps(movies)
    # Normalized before the transaction opens, so a record that cannot be keyed or
    # names no kind refuses the save without having deleted the month's records
    # first.
    records = [normalize_show(rec) for rec in (doc.get("shows") or [])]
    for rec in records:
        _validate_kind(rec["kind"], MONTH_KINDS, "month record")
    now = db.now()
    held = _films_held(movies)

    def _plan(conn: db.Connection):
        return metadata.plan_registering(conn, held, now=now)

    def _work(conn: db.Connection, registering) -> None:
        conn.execute(
            "INSERT INTO distrakt_months "
            "(user_id, month, closed, totals_refreshed_at, movies_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, month) DO UPDATE SET "
            "closed = excluded.closed, totals_refreshed_at = excluded.totals_refreshed_at, "
            "movies_json = excluded.movies_json",
            (user_id, month, closed, totals, movies_json, now),
        )
        conn.execute("DELETE FROM distrakt_month_records WHERE user_id = ? AND month = ?",
                     (user_id, month))
        for rec in records:
            conn.execute(_INSERT_MONTH_SQL, _insert_params(
                user_id, MONTH_RECORD_COLUMNS,
                {**rec, "month": month, "created_at": rec.get("created_at") or now}))
        registering.apply(conn)

    await db.transaction(_work, prepare=_plan)


def _films_held(movies: list[dict] | None) -> list[tuple[str, dict, str]]:
    """`(media, ids, key)` for every film a month's list names by key — what the
    title store registers as the list is written (metadata.plan_registering), as
    every path that meets a title registers it. A frozen film is otherwise named
    by a key no title answers to, and a re-key of its title would not reach it.
    An entry in the shape written before films had keys names none, and is keyed
    later (app/distrakt/film_snapshots.py)."""
    held = []
    for film in movies or ():
        key = film.get("key") if isinstance(film, dict) else None
        if isinstance(key, str) and key.count(":") == 2:
            ids = film.get("ids")
            held.append((key.split(":", 1)[0], ids if isinstance(ids, dict) else {}, key))
    return held


async def list_months(user_id: int) -> list[str]:
    """Sorted list of 'YYYY-MM' this user has a month row for."""
    rows = await db.fetch_all(
        "SELECT month FROM distrakt_months WHERE user_id = ? ORDER BY month",
        (user_id,),
    )
    return [r["month"] for r in rows]


async def month_is_tracked(user_id: int, month: str) -> bool:
    """Whether this user already has a month row for `month`.

    NOT list_months WITH AN `in`, because the caller asking this is deciding about
    ONE month and does not want a viewing life's worth of keys read to answer it.
    Indexed on the primary key, so it is a lookup rather than a scan.

    "Has a row" and "holds something" are different questions, and this is the
    first: a month that exists and is empty is still a month the tracker knows
    about, and settling a verdict onto it is not inventing history.
    """
    row = await db.fetch_one(
        "SELECT 1 FROM distrakt_months WHERE user_id = ? AND month = ? LIMIT 1",
        (user_id, month),
    )
    return row is not None


async def _month_movies(user_id: int, month: str) -> list[dict] | None:
    """The films a month has stored, or None when it has never snapshotted any.

    None and [] are different answers: an OPEN month has no stored list at all and
    recomputes its films on every load, while a closed month with an empty list is
    a month that recorded no films. A caller that wrote [] over the first would
    make an open month look settled.
    """
    row = await db.fetch_one(
        "SELECT movies_json FROM distrakt_months WHERE user_id = ? AND month = ?",
        (user_id, _validate_month(month)),
    )
    if row is None or row["movies_json"] is None:
        return None
    return list(json.loads(row["movies_json"]) or [])


async def add_month_movie(user_id: int, month: str, movie: dict) -> bool:
    """Put ONE film into a closed month's stored list. True if it wrote.

    ONE FILM, NOT A RE-DERIVED LIST, and that distinction is the whole reason this
    exists. A closed month's films used to be rebuilt from live watch history
    whenever one was added or forgotten — so an edit to one film silently
    replaced the month's whole record with whatever history happened to say at
    that moment. MEASURED on a live account: a month holding three films, with
    history reporting two for the same window, lost TWO of them when one was
    forgotten. The snapshot is the month's own record (see
    routes._closed_month_payload, which says exactly that), and a record is
    amended rather than recomputed.

    A film already in the list is REPLACED rather than doubled: it is held once
    per identity carrying its latest play, which is the same rule watch history
    itself keeps.

    A MONTH THAT HAS NEVER SNAPSHOTTED ONE STARTS A LIST. `None` from
    _month_movies means "no stored list", which for a closed month is simply a
    month that recorded no films — a frozen month with nothing in it is the
    ordinary case, not a reason to refuse. WHETHER THE MONTH IS CLOSED IS THE
    CALLER'S to establish — routes._amend_closed_month_films has already read the
    month, and backfill closes it in the same pass — because writing a list onto
    an OPEN month would give it a stored answer it is supposed to recompute.
    """
    held = await _month_movies(user_id, month) or []
    key = str(movie.get("key") or "")
    rest = [m for m in held if str(m.get("key") or "") != key] if key else list(held)
    await set_month_movies(user_id, month, [*rest, dict(movie)])
    return True


async def remove_month_movie(user_id: int, month: str, key) -> bool:
    """Drop ONE film from a closed month's stored list. True if it removed one.

    The counterpart to add_month_movie, and here for its reason: forgetting a film
    must take that film out rather than re-derive the month from today's history.
    """
    held = await _month_movies(user_id, month)
    if held is None:
        return False
    wanted = str(key)
    left = [m for m in held if str(m.get("key") or "") != wanted]
    if len(left) == len(held):
        return False
    await set_month_movies(user_id, month, left)
    return True


async def months_with_unkeyed_films(user_id: int) -> list[tuple[str, list[dict]]]:
    """(month, its stored film list) for every month whose list still holds a
    film in the shape written before films had keys — `{trakt_id, title, year,
    watched_at}`, no `key` — which migration 18 deliberately left alone.

    Found by the one field only that shape has, so a month already repaired costs
    nothing to skip: the current shape carries its ids in an `ids` map.
    """
    rows = await db.fetch_all(
        "SELECT month, movies_json FROM distrakt_months "
        "WHERE user_id = ? AND movies_json LIKE '%\"trakt_id\"%'", (user_id,))
    return [(row["month"], list(json.loads(row["movies_json"]) or [])) for row in rows]


async def months_with_unnamed_films(user_id: int) -> list[tuple[str, list[dict]]]:
    """(month, its stored film list) for every month whose list holds a film with
    no title — film_snapshots.name_untitled's work. Found by how
    `set_month_movies` spells those (json.dumps' own separators), so a month with
    every film named costs nothing to skip."""
    rows = await db.fetch_all(
        "SELECT month, movies_json FROM distrakt_months WHERE user_id = ? "
        "AND movies_json LIKE '%\"title\": \"\"%'",
        (user_id,))
    return [(row["month"], list(json.loads(row["movies_json"]) or [])) for row in rows]


async def set_month_movies(user_id: int, month: str, movies: list[dict]) -> None:
    """Replace just the films a CLOSED month snapshotted, leaving its records and
    its closed flag alone.

    Targeted rather than a save_month round trip because the caller (the history
    backfill) has learned about films for a month that was already frozen: the
    verdicts in it were settled and must not be rewritten, but the **Movies**
    section is a record of what was seen, and leaving it stale would make the
    month contradict the plan that just told the user what it found.

    Each film's title is registered as the list is written (`_films_held`).
    """
    movies = list(movies or [])
    month = _validate_month(month)
    held = _films_held(movies)
    now = db.now()

    def _plan(conn: db.Connection):
        return metadata.plan_registering(conn, held, now=now)

    def _work(conn: db.Connection, registering) -> None:
        conn.execute(
            "UPDATE distrakt_months SET movies_json = ? WHERE user_id = ? AND month = ?",
            (json.dumps(movies), user_id, month))
        registering.apply(conn)

    await db.transaction(_work, prepare=_plan)


async def set_month_closed(user_id: int, month: str) -> None:
    """Mark a month closed and stamp it refreshed, leaving its records and its
    films exactly as they are.

    The counterpart to add_month_record, and here for the same reason a film edit
    stopped going through save_month: a caller that has just written records one
    at a time must not then hand save_month a whole doc to close the month with,
    because that deletes every record the month holds and re-inserts only the ones
    the doc happens to carry. Closing is two columns on the month row.

    The month row is created if it is missing, so closing a month does not depend
    on whether anything has been written onto it yet.
    """
    month = _validate_month(month)
    now = db.now()
    await db.execute(
        "INSERT INTO distrakt_months "
        "(user_id, month, closed, totals_refreshed_at, movies_json, created_at) "
        "VALUES (?, ?, 1, ?, NULL, ?) "
        "ON CONFLICT(user_id, month) DO UPDATE SET closed = 1, totals_refreshed_at = ?",
        (user_id, month, now, now, now),
    )


async def stamp_refreshed(user_id: int, month_key: str) -> None:
    """Record that a user's open month totals were just refreshed."""
    await db.execute(
        "UPDATE distrakt_months SET totals_refreshed_at = ? WHERE user_id = ? AND month = ?",
        (db.now(), user_id, _validate_month(month_key)),
    )


def frozen_shows(doc: dict) -> list[dict]:
    """A month's records as shows, straight from its document — NO provider call
    and nothing laid on. A record carries what the MONTH decided (which seasons
    it announced, completed or gave up on, and the counts a verdict was reached
    on) and no copy of a season's air dates, cadence or airing flags: those are
    facts about the show, the title store's in every standing (see
    SEASON_FACTS), and the month's payload lays them on as it draws
    (live.month_facts)."""
    return [dict(rec) for rec in doc.get("shows") or []]


# ---------------------------------------------------------------------------
# month records — what a month announced, and what it settled
# ---------------------------------------------------------------------------

async def held_premiere_seasons() -> list[store_panel.SeasonWanted]:
    """Every season any month of any viewer holds as a PREMIERE, once each, as
    the title store names it — newest month first — for the heartbeat to have
    described (app/metadata/refresh.py's `queue_owed_seasons`).

    THE TRACKER SAYS WHAT IT HOLDS; THE TITLE STORE DECIDES WHAT IS OWED. A
    premiere's facts are drawn from the store in every standing, and a season
    gets there when something reads it — so a month nobody opens would draw its
    premieres as not known for good. Which of these seasons a service still owes
    a description of is the store's walk, not a rule of the tracker's.

    ONE AGGREGATED READ ON A WORKER THREAD, the seasons and the SeasonWanted
    built from them there too: a row a step wins the interpreter lock back at
    every step, and every viewer's every month is read. A season held by two
    viewers, or on two months, is one season, its ids each column's any stated
    value (a record's ids are its title's, so they agree where both state one).
    """
    id_columns = list(ID_COLUMNS)
    picked = ", ".join(f"MAX({column}) AS {column}" for column in id_columns)
    row = ", ".join(("media", "match_source", "match_id", "season", *id_columns))
    kinds = sorted(str(kind) for kind in PREMIERE_KINDS)
    sql = (f"SELECT json_group_array(json_array({row})) FROM ("
           f"SELECT media, match_source, match_id, season, {picked} "
           "FROM distrakt_month_records "
           f"WHERE kind IN ({', '.join('?' * len(kinds))}) AND media = ? AND season IS NOT NULL "
           "GROUP BY media, match_source, match_id, season ORDER BY MAX(month) DESC)")

    def _read(conn) -> list[store_panel.SeasonWanted]:
        (found,) = conn.execute(sql, (*kinds, str(Media.SHOW))).fetchone()
        out = []
        for media, match_source, match_id, season, *ids in json.loads(found):
            out.append(store_panel.SeasonWanted(
                item_key(media, match_source, match_id), str(media),
                collect_ids({ID_COLUMNS[column]: value
                             for column, value in zip(id_columns, ids)}),
                int(season)))
        return out

    return await db.run(_read)


async def month_records(user_id: int, month: str,
                        kinds: Iterable[RecordKind | str] | None = None) -> list[dict]:
    """One month's records, optionally narrowed to some kinds, in write order.

    The kinds filter is here rather than in each caller because "which records
    does this month's page show?" is asked three times with three different
    answers (a month not begun, one in progress, one that is over), and each of
    those is a list of kinds — not a different query.
    """
    clause, params = _kind_filter(kinds)
    rows = await db.fetch_all(
        "SELECT * FROM distrakt_month_records WHERE user_id = ? AND month = ?"
        + clause + " ORDER BY rowid",
        (user_id, _validate_month(month), *params),
    )
    return [row_to_record(r) for r in rows]


async def records_from(user_id: int, month: str,
                       kinds: Iterable[RecordKind | str] | None = None) -> list[dict]:
    """Every month record on `month` and every month after it, optionally
    narrowed to some kinds, oldest month first.

    One query rather than a month_records call per month, because the question
    it answers — what does the month under way, and whatever has been built
    ahead of it, still hold — spans a number of months nobody has to know first.
    Relies on month_key's zero-padding, like every other comparison of keys.
    """
    clause, params = _kind_filter(kinds)
    rows = await db.fetch_all(
        "SELECT * FROM distrakt_month_records WHERE user_id = ? AND month >= ?"
        + clause + " ORDER BY month, rowid",
        (user_id, _validate_month(month), *params),
    )
    return [row_to_record(r) for r in rows]


async def find_month_record(user_id: int, month: str, kind: RecordKind | str,
                            key: ItemKey, season: int) -> dict | None:
    """One month record, or None if that month holds no record of that kind for
    that season."""
    row = await db.fetch_one(
        f"SELECT * FROM distrakt_month_records {_MONTH_ROW_WHERE}",
        (user_id, _validate_month(month),
         str(_validate_kind(kind, MONTH_KINDS, "month record")),
         key.media, key.match_source, key.match_id, int(season)),
    )
    return None if row is None else row_to_record(row)


async def add_month_record(user_id: int, month: str, record: dict) -> dict:
    """Upsert one record onto `user_id`'s `month`, creating the month row if
    needed. Returns the stored record.

    Addressed by (month, kind, identity, season): a record that is not there is
    inserted whole, and one that is gets the updatable fields `record` carries
    written over it, so this doubles as the live-counts writer. Writing a
    DIFFERENT kind for the same season adds a second record rather than replacing
    the first — that is the premiered-and-settled-in-one-month case, and it is
    what having `kind` in the key is for.
    """
    month = _validate_month(month)
    kind = _validate_kind(record.get("kind"), MONTH_KINDS, "month record")
    key_params = row_params(record)
    address = (user_id, month, str(kind), *key_params)
    now = db.now()

    def _work(conn: db.Connection) -> dict:
        conn.execute(
            "INSERT INTO distrakt_months "
            "(user_id, month, closed, totals_refreshed_at, movies_json, created_at) "
            "VALUES (?, ?, 0, NULL, NULL, ?) ON CONFLICT(user_id, month) DO NOTHING",
            (user_id, month, now),
        )
        existing = conn.execute(
            f"SELECT * FROM distrakt_month_records {_MONTH_ROW_WHERE}", address,
        ).fetchone()
        if existing is None:
            conn.execute(_INSERT_MONTH_SQL, _insert_params(
                user_id, MONTH_RECORD_COLUMNS,
                {**normalize_show(record), "month": month,
                 "created_at": record.get("created_at") or now}))
        else:
            updates = _differences(
                existing, _coerce_update(record, _UPDATABLE_MONTH_COLUMNS))
            if updates:
                set_clause = ", ".join(f"{c} = ?" for c in updates)
                conn.execute(
                    f"UPDATE distrakt_month_records SET {set_clause} {_MONTH_ROW_WHERE}",
                    [*updates.values(), *address])
        return row_to_record(conn.execute(
            f"SELECT * FROM distrakt_month_records {_MONTH_ROW_WHERE}", address).fetchone())

    return await db.transaction(_work)


async def remove_month_record(user_id: int, month: str, kind: RecordKind | str,
                              key: ItemKey, season: int) -> bool:
    """Delete one record from one month. True if there was one to delete."""
    result = await db.execute(
        f"DELETE FROM distrakt_month_records {_MONTH_ROW_WHERE}",
        (user_id, _validate_month(month),
         str(_validate_kind(kind, MONTH_KINDS, "month record")),
         key.media, key.match_source, key.match_id, int(season)),
    )
    return result.rowcount > 0


async def walk_settled(user_id: int, *,
                       before: str | None = None) -> AsyncIterator[tuple[str, list[dict]]]:
    """This user's months that settled something, NEWEST FIRST, each with its
    completed and abandoned records. Yields (month, records).

    A GENERATOR because the caller stops as soon as it finds what it is looking
    for. When an episode is seen for a season nothing currently holds, the search
    walks back one month at a time until it matches or the data runs out — and the
    match is usually one or two months back, so reading every month first would
    load a viewing life to answer a question about last month.

    `before` excludes that month and everything after it, which is how the search
    skips the months it has already asked about by other means.

    Ordered by the month KEY, which is why month_key's zero-padding is
    load-bearing: string order is chronological order only while every key is the
    same width.
    """
    clause = " AND month < ?" if before else ""
    params: tuple = (user_id, _validate_month(before)) if before else (user_id,)
    kinds = [str(k) for k in sorted(SETTLED_KINDS)]
    months = await db.fetch_all(
        "SELECT DISTINCT month FROM distrakt_month_records WHERE user_id = ?"
        + clause
        + " AND kind IN (" + ", ".join(["?"] * len(kinds)) + ")"
        + " ORDER BY month DESC",
        (*params, *kinds),
    )
    for row in months:
        yield row["month"], await month_records(user_id, row["month"], SETTLED_KINDS)


# ---------------------------------------------------------------------------
# user records — what the viewer is in the middle of, on no month at all
# ---------------------------------------------------------------------------

async def user_records(user_id: int,
                       kinds: Iterable[RecordKind | str] | None = None) -> list[dict]:
    """Everything this viewer is in the middle of, optionally narrowed to keepup
    or catchup, in write order.

    THIS IS THE VIEWER'S OWN LIST, read from one table. What somebody is behind on
    is a fact about the person and true of no particular month, so it is stored as
    one and not derived by unioning every month they have ever had.
    """
    clause, params = _kind_filter(kinds)
    rows = await db.fetch_all(
        _USER_SELECT + " WHERE user_id = ?" + clause + " ORDER BY rowid",
        (user_id, *params),
    )
    return [row_to_record(r) for r in rows]


async def find_user_record(user_id: int, key: ItemKey, season: int) -> dict | None:
    """This viewer's record for one season, or None if it is not on their list.

    No month is named because there is none to name: a season is on the list at
    most once, whichever month it premiered in and whichever month is on screen.
    """
    row = await db.fetch_one(
        f"{_USER_SELECT} {_SEASON_WHERE}",
        (user_id, key.media, key.match_source, key.match_id, int(season)),
    )
    return None if row is None else row_to_record(row)


async def add_user_record(user_id: int, record: dict) -> dict:
    """Upsert one season onto the viewer's list. Returns the stored record.

    Addressed by (identity, season) alone, so keepup and catchup can never both
    hold the same season: a record already on the list is UPDATED, which includes
    its kind changing when the season finishes airing.

    `came_back` is written on an INSERT and left alone on an update — see
    set_came_back for why only the viewer clears it.
    """
    _validate_kind(record.get("kind"), USER_KINDS, "user record")
    key_params = row_params(record)
    address = (user_id, *key_params)
    now = db.now()

    def _work(conn: db.Connection) -> dict:
        existing = conn.execute(
            f"{_USER_SELECT} {_SEASON_WHERE}", address,
        ).fetchone()
        if existing is None:
            conn.execute(_INSERT_USER_SQL, _insert_params(
                user_id, USER_RECORD_COLUMNS,
                {**normalize_show(record), "created_at": record.get("created_at") or now}))
        else:
            updates = _differences(
                existing, _coerce_update(record, _UPDATABLE_USER_COLUMNS))
            if updates:
                set_clause = ", ".join(f"{c} = ?" for c in updates)
                conn.execute(
                    f"UPDATE distrakt_user_seasons SET {set_clause} {_SEASON_WHERE}",
                    [*updates.values(), *address])
        return row_to_record(conn.execute(
            f"{_USER_SELECT} {_SEASON_WHERE}", address).fetchone())

    return await db.transaction(_work)


async def set_user_kind(user_id: int, key: ItemKey, season: int,
                        kind: RecordKind | str) -> bool:
    """Move a season between keepup and catchup. True if it was on the list.

    Its own verb rather than an add_user_record call carrying only a kind, because
    this is the one transition that happens with no new information: the season
    lookup made for every listed season on every load already reports the last
    episode's air date, and a date in the past means the season has finished
    airing. Nothing extra is fetched to decide it.
    """
    result = await db.execute(
        f"UPDATE distrakt_user_seasons SET kind = ? {_SEASON_WHERE}",
        (str(_validate_kind(kind, USER_KINDS, "user record")),
         user_id, key.media, key.match_source, key.match_id, int(season)),
    )
    return result.rowcount > 0


async def set_came_back(user_id: int, key: ItemKey, season: int, came_back: bool) -> bool:
    """Set or clear the marker that says this season had been finished and grew.
    True if the season was on the viewer's list.

    SET AS THE RECORD IS RE-ADDED AND BEFORE THE OLD MONTH RECORD GOES, because
    that completed record is what proved the season was ever finished and it is
    about to stop existing — "completed in July" has turned out not to be true, so
    the month no longer settled it. The flag is the only thing that survives the
    move, and it is what the page draws the marker from.

    CLEARED BY THE VIEWER PRESSING THE ACKNOWLEDGE CONTROL and by nothing else —
    not by time, not by the next load. That is why it is a stored flag with its
    own verb rather than something computed from the record's dates.
    """
    result = await db.execute(
        f"UPDATE distrakt_user_seasons SET came_back = ? {_SEASON_WHERE}",
        (1 if came_back else 0,
         user_id, key.media, key.match_source, key.match_id, int(season)),
    )
    return result.rowcount > 0


async def set_history_from(user_id: int, key: ItemKey, season: int,
                           history_from: str) -> bool:
    """Say where this viewer's CURRENT pass through the season begins. True if
    the season was on their list.

    A DECISION, NOT A DERIVED VALUE, which is why it has a verb of its own and
    why nothing recomputes it. Somebody adding a season they finished years ago
    is asked whether this is a fresh run; answering yes is the only thing that
    writes this, and it stays written until they say otherwise.

    EMPTY CLEARS IT, and empty is what every row starts with — "no pass has been
    declared" rather than "a pass beginning at the epoch". The two must not be
    confused: a floor of "" would drop nothing, but storing one would make a row
    that had been asked about indistinguishable from one that never had.

    THE FLOOR IS A DAY, NOT AN INSTANT. Watch history dates a play to a day, the
    completion map compares days, and a viewer choosing "start fresh" is making a
    statement about a day rather than about a moment.
    """
    result = await db.execute(
        f"UPDATE distrakt_user_seasons SET history_from = ? {_SEASON_WHERE}",
        (str(history_from or "")[:10],
         user_id, key.media, key.match_source, key.match_id, int(season)),
    )
    return result.rowcount > 0


async def set_missing_sources(user_id: int, key: ItemKey, missing: Iterable[str]) -> int:
    """Record which services have stopped listing this title. Returns rows changed.

    PER TITLE, NOT PER SEASON, because that is what the statement is about: a
    service drops a TITLE from a library, and every season of it stops being
    listed at the same moment. Addressing a season would have the caller repeat
    one service's answer once per row and leave the rows it did not name
    disagreeing with the ones it did.

    THE WHOLE LIST IS WRITTEN, NOT ADDED TO, and that is what makes the mark clear
    itself. The caller has just asked every linked service what it still holds, so
    what it passes is the complete current answer — a service missing from that
    list is one that named the title, and its mark going away is the correct
    outcome rather than something needing its own verb. Contrast `set_came_back`
    above, which only the viewer may clear: that marker remembers something no
    later read can restate, where this one is a claim about what a service holds
    right now and should be overwritten by the next thing the service says.

    NOTHING IS DELETED HERE OR ANYWHERE THIS IS CALLED FROM. Simkl's guide
    prescribes deleting local rows a removal diff does not name; this app records
    the removal instead, because watch history is not re-derivable from anything
    it holds and the two mistakes are not symmetrical — a wrong deletion is
    permanent and silent, a wrong mark is visible and free to undo. Purging is a
    separate, explicit act of the viewer's (see remove_user_record).
    """
    names = sorted({str(name) for name in (missing or ()) if str(name)})
    result = await db.execute(
        "UPDATE distrakt_user_seasons SET missing_sources_json = ? "
        f"WHERE user_id = ? AND {_IDENTITY_MATCH}",
        (json.dumps(names), user_id, key.media, key.match_source, key.match_id),
    )
    return result.rowcount


async def remove_user_record(user_id: int, key: ItemKey, season: int) -> bool:
    """Take one season off the viewer's list. True if it was there."""
    result = await db.execute(
        f"DELETE FROM distrakt_user_seasons {_SEASON_WHERE}",
        (user_id, key.media, key.match_source, key.match_id, int(season)),
    )
    return result.rowcount > 0


# ---------------------------------------------------------------------------
# moving a season between the two tables
# ---------------------------------------------------------------------------

async def migrate_to_month(user_id: int, key: ItemKey, season: int, *, month: str,
                           kind: RecordKind | str,
                           abandoned_form: str | None = None,
                           by_source: dict | None = None) -> dict | None:
    """Move a season OFF the viewer's list and onto `month` as a completed or
    abandoned record. Returns the record written, or None if it was not on the
    list.

    ONE TRANSACTION, because the two halves are one statement: a season that had
    been removed from the list without its verdict being recorded would vanish
    from the tracker entirely, and one recorded twice would be settled on a month
    while still being listed as in progress.

    The record's fields come from the row that was on the list — its counts, its
    dates, who first filed it — because the verdict is about that season as the
    viewer last had it, and re-deriving any of it here would be a second opinion.

    `by_source` IS THE ONE THING THE LIST ROW CANNOT SUPPLY: what each service
    said, which only a MONTH record has columns for. It is passed in by the caller
    that had the live show in hand rather than re-fetched here, and it is what
    lets a month frozen while two services disagreed still render the
    disagreement years later. Absent, the record keeps its single number and
    reads back exactly as every record written before this existed.
    """
    settled = _validate_kind(kind, SETTLED_KINDS, "settled")
    month = _validate_month(month)
    address = (user_id, key.media, key.match_source, key.match_id, int(season))
    now = db.now()

    def _work(conn: db.Connection) -> dict | None:
        row = conn.execute(
            f"{_USER_SELECT} {_SEASON_WHERE}", address).fetchone()
        if row is None:
            return None
        record = {**row_to_record(row), **(by_source or {}), "kind": str(settled),
                  "month": month,
                  "abandoned_form": abandoned_form if settled is RecordKind.ABANDONED else None,
                  "created_at": now}
        conn.execute(
            "INSERT INTO distrakt_months "
            "(user_id, month, closed, totals_refreshed_at, movies_json, created_at) "
            "VALUES (?, ?, 0, NULL, NULL, ?) ON CONFLICT(user_id, month) DO NOTHING",
            (user_id, month, now),
        )
        conn.execute(f"DELETE FROM distrakt_month_records {_MONTH_ROW_WHERE}",
                     (user_id, month, str(settled), *address[1:]))
        conn.execute(_INSERT_MONTH_SQL,
                     _insert_params(user_id, MONTH_RECORD_COLUMNS, record))
        conn.execute(f"DELETE FROM distrakt_user_seasons {_SEASON_WHERE}", address)
        return row_to_record(conn.execute(
            f"SELECT * FROM distrakt_month_records {_MONTH_ROW_WHERE}",
            (user_id, month, str(settled), *address[1:])).fetchone())

    return await db.transaction(_work)


async def migrate_to_user(user_id: int, key: ItemKey, season: int, *, month: str,
                          from_kind: RecordKind | str, kind: RecordKind | str,
                          came_back: bool = False) -> dict | None:
    """Move a season OFF `month`'s settled record and back onto the viewer's list.
    Returns the record written, or None if that month held no such record.

    THE MONTH RECORD DOES NOT SURVIVE. A month records what it settled, and this
    one no longer settled it: un-abandoning says the viewer did not give up after
    all, and a season that turned out to have more episodes was never finished in
    that month. A record that has turned out to be false is worse than an absent
    one.

    `came_back` is written as part of this same transaction, which is the whole
    reason it is a parameter here rather than a separate call afterwards — the
    completed record it replaces is the only other thing that remembered the
    season had once been finished, and between the two writes there would be a
    moment when nothing did.
    """
    settled = _validate_kind(from_kind, SETTLED_KINDS, "settled")
    listed = _validate_kind(kind, USER_KINDS, "user record")
    month = _validate_month(month)
    address = (user_id, key.media, key.match_source, key.match_id, int(season))
    month_address = (user_id, month, str(settled), *address[1:])
    now = db.now()

    def _work(conn: db.Connection) -> dict | None:
        row = conn.execute(
            f"SELECT * FROM distrakt_month_records {_MONTH_ROW_WHERE}",
            month_address).fetchone()
        if row is None:
            return None
        # A RECORD ARRIVING FROM THE MONTH TABLE HAS NO REMOVAL ANSWER OF ITS OWN.
        # It is a settled verdict being put back on the list, and no service has
        # been asked what it currently holds — so the honest starting state is
        # "nothing missing", which the next removal check will correct if it is
        # wrong. Stated here because `row_to_record` hands out the PARSED list for
        # renderers and the insert wants the stored column.
        record = {**row_to_record(row), "kind": str(listed),
                  "came_back": came_back, "missing_sources_json": "[]",
                  "created_at": now}
        # THE MONTH RECORDED THE TITLE'S WORDS AND THE LIST KEEPS NONE: where the
        # title store has none for it yet, the record's go there, until the
        # title's own service describes it (descriptions.seed_words).
        descriptions.seed_words(conn, record["media"], record["ids"],
                                title=record["title"], network=record["network"], now=now)
        conn.execute(f"DELETE FROM distrakt_user_seasons {_SEASON_WHERE}", address)
        conn.execute(_INSERT_USER_SQL,
                     _insert_params(user_id, USER_RECORD_COLUMNS, record))
        conn.execute(f"DELETE FROM distrakt_month_records {_MONTH_ROW_WHERE}", month_address)
        return row_to_record(conn.execute(
            f"{_USER_SELECT} {_SEASON_WHERE}", address).fetchone())

    return await db.transaction(_work)


async def remove_season_everywhere(user_id: int, key: ItemKey, season: int) -> list[str]:
    """Delete one season from the viewer's list AND from every month that holds a
    record of it. Returns the months that actually held one, sorted.

    NOT WHAT THE ✕ DOES ANY MORE, and the docstring said it was for long enough to
    be worth stating outright. A removal now reaches the month it was pressed on
    and, on the month under way, the viewer's list — see routes.api_distrakt_remove
    for why. This stayed because "forget this season entirely" is a real thing to
    be able to ask for in one statement, and because the months it reports are
    worth having; what it must not be read as is the behaviour of a button.
    """
    address = (user_id, key.media, key.match_source, key.match_id, int(season))

    def _work(conn: db.Connection) -> list[str]:
        months = sorted({
            r["month"] for r in conn.execute(
                f"SELECT DISTINCT month FROM distrakt_month_records {_SEASON_WHERE}",
                address).fetchall()
        })
        conn.execute(f"DELETE FROM distrakt_month_records {_SEASON_WHERE}", address)
        conn.execute(f"DELETE FROM distrakt_user_seasons {_SEASON_WHERE}", address)
        return months

    return await db.transaction(_work)


async def remove_season_from_month(user_id: int, month: str, key: ItemKey,
                                   season: int) -> int:
    """Delete one season's records from ONE month, of every kind. Returns how
    many rows went.

    THE MONTH-SCOPED COUNTERPART to remove_season_everywhere, and the difference
    between them is the difference between a live row and a record. A season on
    the month under way is a thing the viewer is tracking, held in as many places
    as its life needs — a premiere record here, a roster row there — so taking it
    off the tracker has to be blunt or the row comes back on the next load. A
    season on a month that is OVER is a statement about what happened that month,
    and the only thing removing it can mean is that the statement is wrong. The
    other months are separate statements and are none of this one's business.

    EVERY KIND ON THAT MONTH, THOUGH, because "off this month" has to be true
    afterwards: a month draws its verdicts on the page and its premieres in the
    first notice, so clearing one and leaving the other would take a title off the
    list and leave it in the announcement.

    The viewer's own list is untouched. What somebody is part-way through is a
    fact about them and about no month at all, so a month's record going says
    nothing about it.
    """
    result = await db.execute(
        f"DELETE FROM distrakt_month_records {_SEASON_WHERE} AND month = ?",
        (user_id, key.media, key.match_source, key.match_id, int(season),
         _validate_month(month)),
    )
    return result.rowcount


# ---------------------------------------------------------------------------
# an id a record did not have when it was written
# ---------------------------------------------------------------------------

# What a stored record can be short of that the stored calendar may know, as
# ID_KEYS spell each one with its column beside it: each service's own id and
# its own name for the title, and each shared id the row is not filed under.
# THE FILING ID NEVER APPEARS OWED: it is what the row is addressed by, so it is
# present by definition — and `learn_ids` could not reach it anyway.
_OWABLE_IDS = {"trakt": "trakt_id", "simkl": "simkl_id",
               "trakt_slug": "trakt_slug", "simkl_slug": "simkl_slug",
               "tmdb": "tmdb", "tvdb": "tvdb", "imdb": "imdb", "mal": "mal"}
NETWORK = "network"


class Owed(NamedTuple):
    """One identity's debt: what it is short of, and every id its rows already
    hold (merged across rows and tables) — what decides which service's words
    it should carry, and what a stored-calendar match may only add to — and the
    network one of its rows states, "" when none does."""
    key: ItemKey
    names: tuple[str, ...]
    ids: dict
    network: str = ""


async def identities_owing(user_id: int) -> list[Owed]:
    """Every identity this viewer holds a row for that is short of an id, a
    service's name for the title, or a network — with WHICH of them.

    THE NAMES ARE PART OF THE ANSWER, not something the caller may assume: a
    title only one service lists is the ordinary case, and a caller handed the
    identity alone would write whatever it found.

    A SERVICE'S ID IS OWED WHEREVER IT IS MISSING, not only its name, and so is
    every shared id. It used to be names alone — owed only where the row already
    held that service's id — which left every row filed off one service
    permanently half-linked although the stored calendar held the other
    service's own record of the same title. MEASURED on a live instance: 69
    identities owing a service id, 29 of them answerable from the stored
    calendar; and history-written rows missing tvdb and imdb on 13 of the 14
    titles that other paths had filed with both.

    PER IDENTITY, NOT PER ROW, because that is the unit an id or a name is true of
    and the unit `learn_ids` writes. BOTH RECORD TABLES, and the settled half is
    the point: a verdict is never recomputed, so no live pass visits it.
    """
    # THE FLAG COLUMNS ARE ALIASED AWAY FROM THE COLUMNS THEY ARE ABOUT. SQLite
    # resolves a name in HAVING against the source columns before the select
    # aliases, so `... AS trakt_slug ... HAVING trakt_slug = 1` compares the raw
    # column and matches nothing — a silent empty answer that reads exactly like
    # "no work to do".
    owable = {**_OWABLE_IDS, NETWORK: NETWORK}
    selected = ", ".join(IDENTITY_COLUMNS)
    having = " OR ".join(f"owes_{name} = 1" for name in owable)

    def _select(table: str, columns: dict[str, str | None]) -> str:
        # A column the table does not keep owes nothing and holds nothing.
        flags = ", ".join(
            (f"MAX(CASE WHEN {column} IS NULL OR {column} = '' THEN 1 ELSE 0 END)"
             if column else "0") + f" AS owes_{name}"
            for name, column in columns.items())
        held = ", ".join(f"{f'MAX({column})' if column else 'NULL'} AS has_{name}"
                         for name, column in columns.items())
        return (f"SELECT {selected}, {flags}, {held} FROM {table} WHERE user_id = ? "
                f"GROUP BY {selected} HAVING {having}")

    # A LISTED ROW OWES NO NETWORK: it keeps no words of its own and is drawn with
    # the title store's (_SNAPSHOT_COLUMNS says why a month record differs), and a
    # title the store has no network for is described when it is drawn
    # (app/metadata/refresh.py). Only a month record's own snapshot can be short.
    sql = " UNION ALL ".join((
        _select("distrakt_month_records", owable),
        _select("distrakt_user_seasons", {**_OWABLE_IDS, NETWORK: None})))
    rows = await db.fetch_all(sql, (user_id, user_id))

    names: dict[tuple, set[str]] = {}
    ids: dict[tuple, dict] = {}
    networks: dict[tuple, str] = {}
    for row in rows:
        address = tuple(str(row[column]) for column in IDENTITY_COLUMNS)
        names.setdefault(address, set()).update(
            name for name in owable if row[f"owes_{name}"])
        for name in _OWABLE_IDS:
            if row[f"has_{name}"] not in (None, ""):
                ids.setdefault(address, {}).setdefault(name, row[f"has_{name}"])
        if row[f"has_{NETWORK}"]:
            networks.setdefault(address, str(row[f"has_{NETWORK}"]))
    return [Owed(ItemKey(*address), tuple(sorted(owed)), ids.get(address, {}),
                 networks.get(address, ""))
            for address, owed in names.items()]


async def learn_network(user_id: int, key: ItemKey, network: str) -> int:
    """Fill a blank network on every MONTH RECORD of one title. Returns rows
    changed.

    ADD-ONLY, for `learn_ids`' reason: a network already stored came off the
    payload the record was built from, and one arriving here is a join. A
    network is a fact about the SHOW, so it addresses the identity, not a season.
    A row on the viewer's own list keeps no network to fill — it draws the title
    store's (_SNAPSHOT_COLUMNS).
    """
    if not str(network or "").strip():
        return 0
    return (await db.execute(
        f"UPDATE distrakt_month_records SET network = ? WHERE user_id = ? AND {_IDENTITY_MATCH} "
        "AND (network IS NULL OR network = '')",
        (network, user_id, key.media, key.match_source, key.match_id))).rowcount


async def learn_ids(user_id: int, key: ItemKey, ids: Mapping) -> int:
    """Fill in ids a stored record was written without, on EVERY row of one title.
    Returns how many rows changed, which is 0 on every pass after the first.

    The verb for a caller that has LEARNED an id with no record in hand to write.
    `_coerce_update` is the same rule on the upsert path — a record learning an id
    it did not have when it was written is the one way an identity can be improved
    later — and it can only improve a record something is already writing. A title
    whose record nothing on this pass is rewriting (a month's premiere record is
    corrected from the catalogue fields alone, and a settled verdict is not
    rewritten at all) would never learn one through it.

    AN ID IS A FACT ABOUT THE TITLE, so this addresses the IDENTITY and not a
    season: a title's `simkl` id is as true of the premiere record on last March
    as it is of the row on the viewer's list today. Teaching one row and not the
    others leaves the same title answering "who can be asked about this" differently
    depending on which section of the page it was drawn in.

    NOTHING IS EVER OVERWRITTEN — only a column that is NULL or empty is filled,
    and that is the WHERE clause rather than a check the caller could forget. A
    value already stored is what every per-title path has been calling with, and it
    is usually the service's own statement about the title, taken straight off the
    payload the record was built from. A value arriving here has been matched
    across services on the shared identity, which is a JOIN rather than a
    statement: one service can list a series as several titles that all resolve to
    one tracker key, so a match can legitimately name a different title from the
    one the record came from. Adding what is missing cannot make a working record
    worse; replacing what is there can.

    THE IDENTITY COLUMNS ARE NOT REACHABLE FROM HERE. `media`, `match_source` and
    `match_id` are what a row is ADDRESSED by, so they are in the WHERE clause and
    never in the SET, and a record learning an id stays filed exactly where it was.
    That is what makes this a repair rather than a re-identification.
    """
    fillable = {column: value for column, id_key in ID_COLUMNS.items()
                if (value := (ids or {}).get(id_key)) not in (None, "")}
    if not fillable:
        return 0
    address = (user_id, key.media, key.match_source, key.match_id)

    def _work(conn: db.Connection) -> int:
        changed = 0
        for table in ("distrakt_month_records", "distrakt_user_seasons"):
            for column, value in fillable.items():
                changed += conn.execute(
                    f"UPDATE {table} SET {column} = ? "
                    f"WHERE user_id = ? AND {_IDENTITY_MATCH} "
                    f"AND ({column} IS NULL OR {column} = '')",
                    (value, *address)).rowcount
        return changed

    return await db.transaction(_work)


async def tracked_ids(user_id: int) -> dict[str, dict]:
    """{title key: the ids its rows carry} for every title this viewer's tracker
    has ever filed — on their list or on any month — the ids of every row of one
    title merged. What tells which tracked title a service's own id names
    (watch_history.own_id_locator)."""
    columns = ", ".join(ID_COLUMNS)
    rows = await db.fetch_all(
        f"SELECT media, match_source, match_id, {columns} FROM distrakt_user_seasons "
        f"WHERE user_id = ? UNION ALL "
        f"SELECT media, match_source, match_id, {columns} FROM distrakt_month_records "
        f"WHERE user_id = ?", (user_id, user_id))
    out: dict[str, dict] = {}
    for row in rows:
        ids = out.setdefault(item_key(row["media"], row["match_source"], row["match_id"]), {})
        for column, id_key in ID_COLUMNS.items():
            if row[column] not in (None, "") and id_key not in ids:
                ids[id_key] = row[column]
    return out


# ---------------------------------------------------------------------------
# the prompt for an episode nothing knows about
# ---------------------------------------------------------------------------

# WHAT A REFUSAL MEANS, AND IT IS TWO DIFFERENT THINGS. See migration 34 for the
# full reasoning; in short, the page asks questions of two kinds and NO means
# something different in each.
#
#   HISTORY — an episode was watched and the tracker could not place it (or the
#   viewer had given the season up). The question is an EVENT, so declining
#   settles that viewing and nothing more: an episode watched afterwards is fresh
#   evidence and asks again. The refusal is a WATERMARK.
#
#   VERDICT — a completed record no service backs any more. The question is a
#   STANDING CONDITION, true on every load until something changes it, so
#   declining has to be permanent or it returns for ever.
#
#   FOR THIS MONTH — a history question the viewer asked to stop hearing about
#   until the month turns. Chosen for the re-watch offers, where an occasional
#   episode watched again is exactly what somebody does not want to answer every
#   evening. It covers every play in the month it was made in and none in a later
#   one, so it lapses by the calendar rather than by anything being watched.
DISMISSAL_HISTORY = "history"
DISMISSAL_VERDICT = "verdict"
DISMISSAL_MONTH = "month"


class Refusal(NamedTuple):
    """One stored refusal: which kind, when, and — for a history refusal made
    since the plays were recorded — the latest play of each episode it answered,
    as {episode number: epoch seconds}. None where the row predates that, which
    leaves `when` as its watermark."""
    kind: str
    when: int
    covered: dict[int, int] | None = None


async def dismiss_prompt(user_id: int, key: ItemKey, season: int,
                         kind: str = DISMISSAL_VERDICT,
                         covered: dict[int, int] | None = None) -> None:
    """Record that the viewer declined one of the page's questions about a season.

    `kind` SAYS WHICH QUESTION, and therefore how long the refusal lasts — see the
    pair above. It defaults to the permanent one because that is what every row
    written before this argument existed meant, and because a refusal that lasts
    too long is a question that goes unasked, while one that lapses too early is a
    question somebody already answered being put to them again.

    THE TIMESTAMP IS THE WATERMARK for a history refusal, which is why the write
    REFRESHES it rather than leaving the first one standing. Declining the same
    season a second time has to move the mark, or the play that prompted the
    second refusal would still read as newer than the first and ask a third time.

    `covered` IS WHAT A HISTORY REFUSAL ANSWERED, per episode, and when given it
    replaces the timestamp as the mark: a play of an episode it does not name,
    or a later play of one it does, asks again. A clock cannot tell apart two
    plays a service stamped in the same minute, or a play logged with an earlier
    date, and both are watching more. Also refreshed on every write, for the
    same reason as the timestamp.
    """
    covered_json = (json.dumps({str(n): int(t) for n, t in covered.items()})
                    if covered is not None else None)
    await db.execute(
        "INSERT INTO distrakt_prompt_dismissals "
        "(user_id, media, match_source, match_id, season, created_at, kind, covered_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id, media, match_source, match_id, season) DO UPDATE SET "
        "created_at = excluded.created_at, kind = excluded.kind, "
        "covered_json = excluded.covered_json",
        (user_id, key.media, key.match_source, key.match_id, int(season),
         db.now(), str(kind), covered_json),
    )


async def clear_prompt_dismissal(user_id: int, key: ItemKey, season: int) -> None:
    """Forget that the viewer declined this season, because they have just put it
    ON their list.

    A DISMISSAL SAYS "DO NOT PUT THIS SEASON BACK ON MY LIST, STOP ASKING" — one
    sentence, shared by all three prompts that can be refused (see
    lifecycle.unbacked_verdicts). Adding the season is the viewer doing the very
    thing that refusal refused, so the refusal has been withdrawn by the clearest
    means available and keeping it would silence questions about a season they
    have visibly changed their mind about. That is not hypothetical: a verdict
    re-added by hand went on being unquestionable afterwards, because a refusal
    made about the row that used to be there still applied to the one that
    replaced it.

    CLEARED ON THE WAY IN RATHER THAN ON THE WAY OUT, deliberately. Removing a
    season is the viewer saying they do not want it, and clearing the refusal
    there would set the history prompt asking about it again on the next load —
    the opposite of what removing it meant.
    """
    await db.execute(
        f"DELETE FROM distrakt_prompt_dismissals {_SEASON_WHERE}",
        (user_id, key.media, key.match_source, key.match_id, int(season)),
    )


async def dismissed_prompts(user_id: int) -> dict[tuple[str, int], Refusal]:
    """What this viewer has said no to: {(item key, season): Refusal}.

    A MAPPING RATHER THAN A SET, and every existing caller is unaffected by that:
    `address in declined` reads a dict exactly as it read a set, which is what
    the verdict question still wants — it asks only whether a refusal exists. The
    history question needs more, because its refusal is a watermark rather than a
    veto, and it is the only caller that looks at the value.

    ONE FUNCTION FOR BOTH so there is one query and one place that knows how this
    table is shaped. Two readers wanting different amounts of the same row is not
    two questions.
    """
    rows = await db.fetch_all(
        "SELECT media, match_source, match_id, season, kind, created_at, covered_json "
        "FROM distrakt_prompt_dismissals WHERE user_id = ?",
        (user_id,),
    )
    return {
        (item_key(r["media"], r["match_source"], r["match_id"]), int(r["season"])):
            Refusal(str(r["kind"] or DISMISSAL_VERDICT), int(r["created_at"]),
                    _covered(r["covered_json"]))
        for r in rows
    }


def _covered(stored) -> dict[int, int] | None:
    """A refusal's stored coverage, or None for a row that has none. A value
    that does not read as {episode: epoch} is treated as absent, so the
    refusal falls back to the timestamp it was written with rather than failing
    the page."""
    if not stored:
        return None
    try:
        return {int(n): int(t) for n, t in json.loads(stored).items()}
    except (ValueError, TypeError, AttributeError):
        return None


# ---------------------------------------------------------------------------
# the questions the viewer has not answered yet
# ---------------------------------------------------------------------------
#
# WHY THESE ARE STORED AT ALL, when the dismissals beside them are stored for the
# opposite reason. A dismissal is remembered so a question is NOT asked again; an
# open prompt is remembered so it still CAN be. The prompts are derived from what
# one incremental history sync folded in, and that sync happens once — so a
# question nobody has answered yet disappeared from the very next payload, and
# every answer route ends by building one. Answering one question threw the rest
# away.
#
# WHAT IS KEPT IS THE PLAY, NOT THE QUESTION. Whether a season is still worth
# asking about is re-decided on every read, by app/distrakt/lifecycle.py's
# reconcile_history, from these rows — so a season since placed, settled or
# declined stops being asked by the rules that already say so rather than by a
# second copy of them here. Persist the fact, re-derive the judgement.


async def open_prompt(user_id: int, key: ItemKey, season: int, number: int,
                      title: str, ids: dict, watched_at: str = "", *,
                      supersede: bool = False) -> None:
    """Remember one unanswered play, so the question survives the request that
    raised it.

    FIRST WRITER WINS, per season, matching how the question itself is reduced:
    reconcile_history keeps the FIRST play it saw for a season, so a later
    episode of a season already being asked about must not overwrite the episode
    number the viewer is looking at on screen.

    `supersede` IS THE ONE EXCEPTION: a play that changes WHICH question is being
    asked. A finished season's finale watched again is an offer to record the
    season completed, not to start a re-watch, so it replaces a re-watch offer
    still waiting for an answer rather than queuing behind it.
    """
    on_conflict = ("DO UPDATE SET number = excluded.number, title = excluded.title, "
                   "ids_json = excluded.ids_json, watched_at = excluded.watched_at"
                   if supersede else "DO NOTHING")
    await db.execute(
        "INSERT INTO distrakt_open_prompts "
        "(user_id, media, match_source, match_id, season, number, title, ids_json, "
        " watched_at, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        f"ON CONFLICT(user_id, media, match_source, match_id, season) {on_conflict}",
        (user_id, key.media, key.match_source, key.match_id, int(season), int(number),
         str(title or ""), json.dumps(dict(ids or {})), str(watched_at or ""), db.now()),
    )


class Prompt(NamedTuple):
    """One unanswered play to remember (`open_prompt`'s arguments)."""
    key: ItemKey
    season: int
    number: int
    title: str
    ids: Mapping
    watched_at: str = ""
    supersede: bool = False


def _prompts_sql(supersede: bool) -> str:
    on_conflict = ("DO UPDATE SET number = excluded.number, title = excluded.title, "
                   "ids_json = excluded.ids_json, watched_at = excluded.watched_at"
                   if supersede else "DO NOTHING")
    picked = ", ".join(f"json_extract(p.value, '$[{at}]')" for at in range(9))
    return ("INSERT INTO distrakt_open_prompts "
            "(user_id, media, match_source, match_id, season, number, title, ids_json, "
            " watched_at, created_at) "
            f"SELECT :user, {picked} FROM json_each(:rows) p WHERE true ORDER BY p.key "
            f"ON CONFLICT(user_id, media, match_source, match_id, season) {on_conflict}")


def open_prompts_in(conn: db.Connection, user_id: int, prompts: Iterable[Prompt]) -> None:
    """`open_prompt` for several plays at once, inside the caller's transaction —
    the one that also marks the plays behind them acted on, so the questions and
    the record that they were raised land together or not at all. Two statements
    however many (one per conflict rule)."""
    now = db.now()
    prompts = list(prompts)
    for supersede in (False, True):
        rows = [[p.key.media, p.key.match_source, p.key.match_id, int(p.season), int(p.number),
                 str(p.title or ""), json.dumps(dict(p.ids or {})), str(p.watched_at or ""), now]
                for p in prompts if bool(p.supersede) is supersede]
        if rows:
            conn.execute(_prompts_sql(supersede), {"user": int(user_id), "rows": json.dumps(rows)})


async def close_prompt(user_id: int, key: ItemKey, season: int) -> None:
    """Forget an unanswered play, because the viewer has just answered it.

    CALLED BY ALL THREE ANSWERS — added, resumed, declined — because what it
    records is "this is still outstanding", and every one of those three settles
    it. A decline ALSO writes a dismissal, which is the separate, longer-lived
    statement that it must not be raised again.
    """
    await db.execute(
        f"DELETE FROM distrakt_open_prompts {_SEASON_WHERE}",
        (user_id, key.media, key.match_source, key.match_id, int(season)),
    )


async def open_prompts(user_id: int) -> list[dict]:
    """Every unanswered play this viewer still has, oldest first.

    Oldest first so the page keeps a stable order as questions are answered out
    of it — a list that reshuffles under the pointer is how the wrong one gets
    ticked.

    Returned as plain dicts rather than as EpisodePlay: this module does not
    import app/distrakt/watch_history.py (that one imports this), and the caller
    rebuilds the play it needs. A row whose stored ids will not parse is handed
    back with none rather than dropped — the ids are what a LOOKUP needs, and a
    question worth asking is still worth asking with less to answer it by.
    """
    rows = await db.fetch_all(
        "SELECT media, match_source, match_id, season, number, title, ids_json, "
        "       watched_at "
        "FROM distrakt_open_prompts WHERE user_id = ? ORDER BY created_at, rowid",
        (user_id,),
    )
    out: list[dict] = []
    for row in rows:
        try:
            ids = json.loads(row["ids_json"])
        except (TypeError, ValueError):
            ids = {}
        out.append({
            # An ItemKey, not the flat string `item_key` builds: the caller hands
            # this straight to find_season and onto an EpisodePlay, and both want
            # the triple. The flat form is what a dict key or a client reference
            # needs, which is a different job.
            "key": ItemKey(row["media"], row["match_source"], row["match_id"]),
            "season": int(row["season"]),
            "number": int(row["number"]),
            "title": str(row["title"] or ""),
            "ids": ids if isinstance(ids, dict) else {},
            "watched_at": str(row["watched_at"] or ""),
        })
    return out
