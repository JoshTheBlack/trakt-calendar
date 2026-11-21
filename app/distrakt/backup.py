"""Per-user JSON export / restore of the whole tracker dataset.

The export is one user's complete distrakt data — every month, roster row, the
films each open month hides, emoji mapping, the shows each month's share picture
features, and every play only this app holds — as a single document carrying a
schema version. Restore is the inverse: REPLACE (not merge), in one transaction,
scoped to the requesting user — except the plays, which are ADDED (below).

A SERVICE'S PLAYS ARE NOT BACKED UP. They are tens of thousands of rows (26k for
one real viewer) and every one can be read from the service again: a restore
leaves the stored plays as they are, and a source with nothing stored is read
whole by its next pass. THE PLAYS ONLY THIS APP HOLDS ARE — a film the viewer
said they watched — because nothing could give them back. Which sources those
are is each source's declaration (`readable_back`), never a name here.
"""
from __future__ import annotations

import logging

from .. import db, metadata, providers
from ..calendar import share_highlights
from ..metadata import descriptions
from ..metadata import labels as title_labels
from ..metadata import plays as stored_plays
from ..providers.base import Media, collect_ids, item_key, parse_item_key, resolve_key
from . import discord_fmt, store
from .store import IDENTITY_COLUMNS, MONTH_RECORD_COLUMNS, USER_RECORD_COLUMNS

logger = logging.getLogger(__name__)

# Bump only on an incompatible change to the exported shape. Restore refuses a
# version it doesn't understand rather than guessing at an older/newer layout.
# 2 added distrakt_prefs (the network->emoji map). 3 re-keyed the roster and the
# two caches onto (media, match_source, match_id) — see MIGRATION_18 in app/db.py.
# 4 split the single roster table into month records and user records — see
# MIGRATION_19. 5 gave every cached row and every sync cursor the SERVICE that
# reported it — see MIGRATION_22. 6 stopped carrying those caches (the watch
# state, per-season progress and film watches — what the stored plays replaced;
# a service's plays are read from the service again) and carries the plays only
# this app holds (`plays`) and the films an open month hides instead; and neither
# a month record nor a list record carries a copy of its season's facts
# (store.SEASON_FACTS — cadence, premiere, finale and the airing flags), which
# are the title store's. Version 1 to 5 documents still restore; see
# _upgrade_legacy for what that takes and what it cannot carry across — a
# version-5 document's caches are dropped as caches. A document of ANY version
# that carries the season facts on its records — every one before 6, and a 6
# taken before records stopped keeping them — restores with them dropped
# (`_restorable_records`).
EXPORT_SCHEMA = 6
SUPPORTED_EXPORT_SCHEMAS = (1, 2, 3, 4, 5, 6)

# The sections a document before 6 carried that held nothing but a copy of what
# a service had said — the watch state, per-season progress and film watches,
# named for the tables they came from, which migration 53 dropped. They are
# DROPPED from such a document rather than restored: the stored plays replaced
# them, and a service's plays are read from the service again.
_CACHE_TABLES = ("distrakt_watch_state", "distrakt_show_progress", "distrakt_movie_watches")

# Where a document carries the plays only this app holds: a section of its own,
# not a table — a restore ADDS them (by each play's own id, so restoring twice
# adds nothing) rather than replacing anything, and leaves every play a service
# reported alone.
_PLAYS = "plays"
_PLAY_FIELDS = ("source", "play_id", "media", "title_key", "season", "number", "watched_at")

# (table, columns-excluding-user_id). The export lists rows verbatim so an
# export -> restore round trip is an identity; restore always writes user_id from
# the session, never from the file.
_EXPORT_TABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("distrakt_months", ("month", "closed", "totals_refreshed_at", "movies_json", "created_at")),
    ("distrakt_month_records", MONTH_RECORD_COLUMNS),
    ("distrakt_user_seasons", USER_RECORD_COLUMNS),
    # `kind` TRAVELS, AND `created_at` STOPS BEING DECORATION. A refusal used to
    # be one thing and permanent, so the timestamp was only ever a record of when.
    # It is now the WATERMARK a history refusal is measured against, and `kind` is
    # what says whether it is one — a restore that dropped either would turn every
    # history refusal into a permanent veto, or every permanent one into a
    # watermark that the next play lifts. See store.dismiss_prompt.
    # `covered_json` travels for the same reason: it is what a history refusal is
    # now measured against, and a restore without it would fall back to the
    # clock and silence plays the refusal never answered.
    ("distrakt_prompt_dismissals", (*IDENTITY_COLUMNS, "season", "created_at", "kind",
                                    "covered_json")),
    # THE QUESTIONS STILL OUTSTANDING, and they are backed up because they CANNOT
    # BE REBUILT. The plays behind them were acted on when the questions were
    # written (watch_plays.fresh), so a restore without these is a tracker that
    # has quietly forgotten every question the viewer had not got round to
    # answering, with nothing anywhere to raise them again until the show is
    # watched some more. A handful of rows against losing them for good.
    ("distrakt_open_prompts", (*IDENTITY_COLUMNS, "season", "number", "title",
                               "ids_json", "watched_at", "created_at")),
    # THE FILMS AN OPEN MONTH HIDES, with the month rows they belong to: the
    # viewer's own decisions about what a month shows, which nothing could make
    # again (watch_history.hide_film). A document without them leaves them alone.
    ("distrakt_month_film_hides", ("month", "title_key", "covered_until", "created_at")),
    # The emoji map travels with the backup: it is the only copy there is now
    # that nothing seeds it, so a restore that dropped it would lose work that
    # cannot be recovered from anywhere else.
    ("distrakt_prefs", ("network_emojis_json", "default_network_emoji", "updated_at")),
    # THE SHOWS EACH MONTH'S SHARE PICTURE FEATURES (app/calendar/share_highlights.py),
    # chosen on the tracker's own rows. They travel because they are the viewer's
    # choices, like the emoji map, and nothing could choose them again; a restore
    # files each under the key its title answers to now (see `_work` below).
    # Not a version bump: a document without the table leaves the highlights
    # alone, and an older instance ignores a table it does not know.
    ("share_highlights", ("year", "month", "title_key", "position", "created_at")),
)
# DELIBERATELY NOT HERE, AND SO NEITHER EXPORTED NOR REPLACED BY A RESTORE:
#   watchlist_targets and watchlist_writes (app/distrakt/watchlist_writes.py) —
#     what the viewer switched on, and what the tracker has written to their
#     own lists at those services. Both are facts about the SERVICE, which a
#     restore does not change: a show written stays written there whatever file
#     is loaded here. Replacing them from a file would forget writes that were
#     made (so an undo could no longer put back what the viewer had) or claim
#     writes that never were (so a show would never be written). Kept, the next
#     pass compares them with the restored tracker like any other: a restored
#     show no row covers is written, and a row whose show the file does not hold
#     is let go.
#   distrakt_listed_ids (app/distrakt/removals.py) — every id a service's
#     listing has ever named, a fact about that service's library and not about
#     anything tracked here.
# A table missing from this list is one a restore leaves alone, which is what
# `restore_user_data` does with every table it is not handed.


class RestoreError(ValueError):
    """A restore document that cannot be applied (unknown schema, wrong shape)."""


# THE WORDS A TABLE NO LONGER KEEPS, written into the document anyway. A row on
# the viewer's own list is drawn with the title store's words for its title and
# stores none (store._SNAPSHOT_COLUMNS), but a backup is SELF-CONTAINED — it is
# read by a person and restored onto an instance that may never have seen the
# title — so each such row carries the title and network it was drawn with when
# the backup was taken. A restore files the title by its ids
# (metadata.register) and reads nothing back from these; the store describes
# the title again on that instance.
_EXPORTED_WORDS = {
    "distrakt_user_seasons": title_labels.tracker_columns("distrakt_user_seasons"),
}
# The words each such row carries in the document, read from those columns.
WORDS_FROM_THE_STORE = ("title", "network")


async def export_user_data(user_id: int) -> dict:
    """The requesting user's complete distrakt dataset as one JSON-able document.
    Contains no tokens and no other user's data."""
    doc: dict = {"schema": EXPORT_SCHEMA, "exported_at": db.now()}
    for table, cols in _EXPORT_TABLES:
        words = _EXPORTED_WORDS.get(table)
        rows = await db.fetch_all(
            f"SELECT {', '.join(cols)}{', ' + words if words else ''} FROM {table} "
            "WHERE user_id = ?",
            (user_id,),
        )
        doc[table] = [{**{c: row[c] for c in cols},
                       **({word: row[f"label_{word}"] for word in WORDS_FROM_THE_STORE}
                          if words else {})}
                      for row in rows]
    doc[_PLAYS] = [{"source": name, **{field: play[field] for field in _PLAY_FIELDS
                                       if field != "source"}}
                   for name in _held_here_alone()
                   for play in await stored_plays.of_source(user_id, name)]
    return doc


def _held_here_alone() -> list[str]:
    """The history sources whose plays nothing but this app holds — what a backup
    must carry, by each source's own declaration."""
    return [name for name, source in providers.history_sources().items()
            if not source.declared.readable_back]


def _rekey_roster(doc: dict) -> list[dict]:
    """The `distrakt_shows` rows of a schema 1 or 2 document, re-keyed.

    Those documents pre-date the re-key: their rows name a title by Trakt's own
    id. Roster rows carry `tmdb` as well, so the identity waterfall can be run
    over what each row already holds — the same resolution MIGRATION_18 does to a
    live database, deliberately, so a backup and a database of the same vintage
    come out the same.

    A roster row that resolves to no shared id at all REFUSES the whole restore
    rather than being dropped or given an invented key. It is somebody's roster,
    and a partial restore that silently omitted rows would be worse than one that
    says what it cannot do.
    """
    rows = []
    unkeyable: list[str] = []
    for row in doc.get("distrakt_shows") or []:
        if not isinstance(row, dict):
            raise RestoreError("distrakt_shows rows must be objects")
        ids = collect_ids({"trakt": row.get("trakt_id"), "tmdb": row.get("tmdb")})
        media = str(row.get("media") or Media.SHOW)
        key = resolve_key(media, ids)
        if key is None:
            unkeyable.append(str(row.get("title") or "an untitled entry"))
            continue
        rows.append({
            **{k: v for k, v in row.items()
               if k not in {"trakt_id", "tmdb", "slug", "source"}},
            "media": key.media,
            "match_source": key.match_source,
            "match_id": key.match_id,
            "trakt_id": ids.get("trakt"),
            "tmdb": ids.get("tmdb"),
            "added_by": row.get("source") or "",
        })
    if unkeyable:
        raise RestoreError(
            f"{len(unkeyable)} row(s) in this backup name none of the shared ids "
            "the tracker files rows under, so they cannot be restored without "
            f"inventing an identity for them (first: {unkeyable[0]}). Nothing was "
            "changed."
        )
    return rows


def _premiered_in(row: dict) -> bool:
    """Whether a legacy row's "M/D" premiere date falls in the month it sits on.

    The format is two integers either side of a slash, and a row that does not
    carry one simply did not premiere in a month anybody can name.
    """
    premiere = str(row.get("premiere") or "")
    month = str(row.get("month") or "")
    try:
        premiere_month = int(premiere.split("/", 1)[0])
        return premiere_month == int(month[5:7])
    except (IndexError, ValueError):
        return False


def _settled_kind(row: dict) -> str | None:
    """The verdict a legacy row recorded, or None if its month settled nothing.

    The `abandoned` flag and the frozen `bucket` are both read because either
    alone is enough: the flag is what the viewer pressed and the bucket is what
    the month wrote down when it froze, and a row carrying one without the other
    is still a row about giving something up.
    """
    if row.get("abandoned") or row.get("bucket") == store.RecordKind.ABANDONED:
        return str(store.RecordKind.ABANDONED)
    if row.get("bucket") == store.RecordKind.COMPLETED:
        return str(store.RecordKind.COMPLETED)
    return None


def _split_roster(rows: list[dict], stamp: int) -> tuple[list[dict], list[dict]]:
    """A schema-3 document's single roster list as (month records, user records).

    The same classification MIGRATION_19 applies to a live database, so a backup
    and a database of the same vintage come out the same. It is written twice —
    once in SQL there, once here — because a document is not a database and
    neither form can call the other; when the rule changes, both change.

    A row can produce TWO records: one that premiered in its month AND was settled
    there gets a premiere record and a verdict, which is two statements about that
    month rather than a duplicate.
    """
    month_records: list[dict] = []
    # Keyed by (identity, season) with the latest month winning, because the same
    # season had a copy on every month it was live in and the most recent one
    # carries the most recent counts.
    listed: dict[tuple, dict] = {}
    settled_seasons = {
        (r.get("media"), r.get("match_source"), r.get("match_id"), r.get("season"))
        for r in rows if _settled_kind(r)
    }
    for row in rows:
        season_key = (row.get("media"), row.get("match_source"),
                      row.get("match_id"), row.get("season"))
        # `created_at` is new in this shape. A legacy row never recorded when it
        # was written, so it is stamped with the moment the backup was TAKEN
        # rather than the moment of the restore: that is the closest thing the
        # document knows to when the row existed. The row's season facts DECIDE
        # here — whether it premiered in its month, which list it is on, its
        # abandoned line — and are not carried onto a record, which keeps none
        # (store.SEASON_FACTS).
        shared = {"created_at": stamp,
                  **{k: v for k, v in row.items()
                     if k not in {"bucket", "abandoned", *store.SEASON_FACTS}}}
        if _premiered_in(row):
            # A premiere record carries no viewer progress: it is a snapshot of
            # the show as it premiered, which is what makes it safe to keep.
            month_records.append({**shared, "watched": 0, "abandoned_form": None,
                                  "kind": str(store.premiere_kind(row.get("season")))})
        kind = _settled_kind(row)
        if kind:
            month_records.append(_with_abandoned_form({**shared, "kind": kind}, row))
        elif season_key not in settled_seasons:
            # Giving up on a season in March is a statement about the season, so a
            # copy of it left on February must not put it back on the list.
            previous = listed.get(season_key)
            if previous is None or str(row.get("month")) >= str(previous.get("month")):
                listed[season_key] = row
    user_records = [
        {"created_at": stamp}
        | {k: v for k, v in row.items() if k not in {"bucket", "abandoned", "month",
                                                     "abandoned_form", *store.SEASON_FACTS}}
        | {"kind": str(_listed_kind_stated(_stated_facts(row))), "came_back": 0}
        for row in listed.values()
    ]
    return month_records, user_records


# The two tables whose rows carried a season's facts before records stopped
# keeping them.
_SEASONAL_TABLES = ("distrakt_month_records", "distrakt_user_seasons")


def _stated_facts(row: dict) -> dict:
    """A document's own row, its season facts read as KNOWN.

    A FILE'S ROW IS A PRODUCER OF FACTS: written before records stopped keeping
    a season's facts, it STATES whether the season had started and finished
    airing and its cadence — what the season was when the backup was taken. A
    show with no marker is NOT KNOWN (discord_fmt.season_known), so every read
    of the file's flags reads them through this, or an abandoned season that
    never started would be given the started line."""
    return {**row, discord_fmt.SEASON_KNOWN: True}


def _listed_kind_stated(row: dict) -> store.RecordKind:
    """Which list a schema-3 row's season goes back on, from what the row
    states: a season that finished airing, or dropped all at once, is a pile to
    catch up on; anything else is kept up with — the rule migration 19 applies in
    SQL to a live database, which a document must match."""
    if discord_fmt.season_known(row) and (row.get("finished_airing")
                                          or row.get("cadence") == "b"):
        return store.RecordKind.CATCHUP
    return store.RecordKind.KEEPUP


def _with_abandoned_form(record: dict, old: dict) -> dict:
    """`record`, an abandoned one given the line its month draws it with where it
    has none — worked out from `old`, the document's own row, by the rule the
    abandon itself follows (discord_fmt.freeze_form).

    THE LINE IS FROZEN BECAUSE NOTHING CAN DRAW IT AGAIN. It reads whether the
    season had started airing and its cadence, and a record keeps neither
    (store.SEASON_FACTS) — so a file whose abandoned row never had its line
    written down (one taken before the line existed) is the last place those
    facts are, and the line is made from them here, before they are dropped.
    """
    if record.get("kind") != store.RecordKind.ABANDONED or record.get("abandoned_form"):
        return record
    return {**record, "abandoned_form": discord_fmt.freeze_form(_stated_facts(old))}


def _restorable_records(table: str, rows: list) -> list:
    """A document's month records or list records as this schema stores them:
    an abandoned record's line made where it has none (`_with_abandoned_form`),
    then the season's facts DROPPED (store.SEASON_FACTS).

    DROPPED BY NAME, NOT LEFT TO FALL OUT. The insert names only the columns a
    record has, so the keys would be skipped anyway — but that is the branch for
    a column the document does not mention, the opposite case, and a document
    that names a field the record no longer keeps is a statement this restore
    ignores on purpose: a copy of what a season looked like when the backup was
    taken, which the title store now answers for. A row that is not an object is
    left for the insert to refuse, in its own words."""
    if table not in _SEASONAL_TABLES:
        return rows
    return [{k: v for k, v in _with_abandoned_form(row, row).items()
             if k not in store.SEASON_FACTS} if isinstance(row, dict) else row
            for row in rows]


def _split_legacy_roster(doc: dict, upgraded: dict) -> None:
    """The pre-4 half of the upgrade, applied in place to `upgraded`.

    Each step is applied only to the documents that need it, so a schema-3 backup
    is split without being re-keyed and a schema-1 one gets both.

    Films in months that were already FROZEN live on the month row, which this
    carries across untouched.
    """
    schema = doc.get("schema")
    rows = list(doc.get("distrakt_shows") or [])
    if schema < 3:
        rows = _rekey_roster(doc)
    for row in rows:
        if not isinstance(row, dict):
            raise RestoreError("distrakt_shows rows must be objects")
    upgraded.pop("distrakt_shows", None)
    month_records, user_records = _split_roster(rows, int(doc.get("exported_at") or db.now()))
    upgraded["distrakt_month_records"] = month_records
    upgraded["distrakt_user_seasons"] = user_records
    logger.info(
        "Restoring a schema-%s tracker backup: %d roster row(s) became %d month "
        "record(s) and %d user record(s).",
        schema, len(rows), len(month_records), len(user_records),
    )


def _upgrade_legacy(doc: dict) -> dict:
    """A schema 1 to 5 document read into the current shape: a roster from before
    4 split into its two record tables, and the caches every document before 6
    carried dropped as caches (`_CACHE_TABLES`) — the plays a service holds are
    read from it again, and a restore leaves the stored ones alone."""
    schema = doc.get("schema")
    upgraded = dict(doc)
    if schema < 4:
        _split_legacy_roster(doc, upgraded)
    for table in _CACHE_TABLES:
        upgraded.pop(table, None)
    return upgraded


async def restore_user_data(user_id: int, doc: dict) -> None:
    """Replace `user_id`'s distrakt data with the document's, in one transaction.

    REPLACE, not merge: the user's existing rows in the file's tables are deleted
    and the file's inserted. Any `user_id` present in the file is IGNORED — every
    row is written under the session user. Refuses an unknown schema version.

    A table the document does not carry at all is LEFT ALONE rather than emptied,
    which is what lets an older export restore onto a newer schema: a version-1
    backup predates the emoji map and says nothing about it, and reading that
    silence as "delete my map" would destroy data the file never claimed to
    describe.
    """
    if not isinstance(doc, dict):
        raise RestoreError("restore document must be an object")
    schema = doc.get("schema")
    if schema not in SUPPORTED_EXPORT_SCHEMAS:
        raise RestoreError(f"unsupported distrakt export schema: {schema!r}")
    if schema < EXPORT_SCHEMA:
        doc = _upgrade_legacy(doc)
    payload: dict[str, list] = {}
    for table, _cols in _EXPORT_TABLES:
        if table not in doc:
            continue
        rows = doc.get(table)
        if not isinstance(rows, list):
            raise RestoreError(f"{table} must be a list")
        payload[table] = _restorable_records(table, rows)
    if "share_highlights" in payload:
        payload["share_highlights"] = _restored_highlights(payload["share_highlights"])
    plays = _restored_plays(doc.get(_PLAYS))
    titles = _restored_titles(payload)

    def _work(conn: db.Connection) -> None:
        for table in payload:
            conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
        for table, cols in _EXPORT_TABLES:
            if table not in payload:
                continue
            for row in payload[table]:
                if not isinstance(row, dict):
                    raise RestoreError(f"{table} rows must be objects")
                # A COLUMN THE BACKUP DOES NOT MENTION TAKES THE SCHEMA'S DEFAULT,
                # which means it is left OUT of the insert rather than written as
                # NULL. Every backup is a snapshot of the columns that existed when
                # it was taken, so a restore of an older one is guaranteed to be
                # short of any column added since — and passing NULL for one
                # declared NOT NULL turns "this file predates that feature" into a
                # failed restore of the viewer's whole tracker.
                stated = [column for column in cols if row.get(column) is not None]
                collist = ", ".join(("user_id", *stated))
                placeholders = ", ".join(["?"] * (1 + len(stated)))
                conn.execute(
                    f"INSERT INTO {table} ({collist}) VALUES ({placeholders})",
                    [user_id, *(row[column] for column in stated)])
        # EVERY RESTORED TITLE GOES THROUGH THE TITLE STORE (metadata.register),
        # in the same transaction as the rows. A backup is self-contained — ids
        # and words, no reference to anything stored here — and it may name a
        # title by a key the store has since retired; registering it moves the
        # restored rows to the key the title answers to now, exactly as a re-key
        # moves every other holder.
        for key, (media, ids) in titles.items():
            metadata.register(conn, media, ids, filed_under=key)  # moves rows if re-keyed
        # AND THE WORDS THE FILE DREW EACH LISTED ROW WITH, where this instance's
        # title store has none for the title: the list keeps no words of its own,
        # and a restore onto an instance that has never seen a title would
        # otherwise draw it nameless until it is described
        # (descriptions.seed_words, which never overrides the store's own).
        now = db.now()
        for row in payload.get("distrakt_user_seasons") or []:
            key = item_key(*(str(row.get(c) or "") for c in IDENTITY_COLUMNS))
            if key in titles:
                descriptions.seed_words(conn, titles[key][0], titles[key][1],
                                        title=str(row.get("title") or ""),
                                        network=str(row.get("network") or ""), now=now)

    await db.transaction(_work)
    # THE PLAYS ONLY THIS APP HOLDS, ADDED after the tables: through the plays'
    # own writer (each title registered through the store's one way in, in its
    # bounded turns), by each play's id — so restoring twice adds nothing — and
    # history, not news: a restored play raises no question.
    for source, held in plays.items():
        await stored_plays.upsert(user_id, source, held, news=False)


def _restored_plays(rows) -> dict[str, list[stored_plays.Play]]:
    """A document's `plays` section, by source — refused where it names a source
    whose plays are not this app's alone to hold (a service's are read from the
    service), or a play the store could not hold. None (a document before 6, or
    one without the section) restores none and leaves the stored plays alone."""
    if rows is None:
        return {}
    if not isinstance(rows, list):
        raise RestoreError(f"{_PLAYS} must be a list")
    allowed = set(_held_here_alone())
    out: dict[str, list[stored_plays.Play]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise RestoreError(f"{_PLAYS} rows must be objects")
        source = str(row.get("source") or "")
        if source not in allowed:
            raise RestoreError(f"a backup's plays come only from this app, not {source!r}")
        if not row.get("play_id") or not row.get("title_key") or row.get("media") not in ("show", "movie"):
            raise RestoreError(f"a play in this backup does not say what it is: {row!r}")
        try:
            spelled = parse_item_key(str(row["title_key"]))
        except ValueError:
            raise RestoreError(f"a play in this backup names no title: {row!r}") from None
        # The key is a shared id in its own space ("movie:tmdb:603" is tmdb 603),
        # which is what the store registers the title by on an instance that has
        # never seen it.
        out.setdefault(source, []).append(stored_plays.Play(
            str(row["play_id"]), str(row["media"]),
            None if row.get("watched_at") is None else int(row["watched_at"]),
            ids={spelled.match_source: spelled.match_id}, title_key=str(spelled),
            season=None if row.get("season") is None else int(row["season"]),
            number=None if row.get("number") is None else int(row["number"])))
    return out


# The id columns a restored row may carry, and the id space each is in.
_RESTORED_IDS = {"trakt_id": "trakt", "simkl_id": "simkl", "tmdb": "tmdb", "tvdb": "tvdb",
                 "imdb": "imdb", "mal": "mal", "trakt_slug": "trakt_slug",
                 "simkl_slug": "simkl_slug"}


def _restored_titles(payload: dict[str, list]) -> dict[str, tuple[str, dict]]:
    """{key a restored row is filed under: (media, every id those rows state)}.

    A FEATURED SHOW is filed by its title key alone (share_highlights.title_key),
    and so is a film a month hides; that key is a shared id in its own space —
    "show:tmdb:1396" is tmdb 1396 — so it is registered by the id it spells,
    beside whatever the tracker's own rows state of the same title."""
    out: dict[str, tuple[str, dict]] = {}
    for rows in payload.values():
        for row in rows:
            if not isinstance(row, dict) or not all(row.get(c) for c in IDENTITY_COLUMNS):
                continue
            key = item_key(*(str(row[c]) for c in IDENTITY_COLUMNS))
            held = out.setdefault(key, (str(row["media"]), {}))[1]
            for column, name in _RESTORED_IDS.items():
                if row.get(column) not in (None, ""):
                    held.setdefault(name, row[column])
    for row in [*(payload.get("share_highlights") or []),
                *(payload.get("distrakt_month_film_hides") or [])]:
        if not isinstance(row, dict):
            continue
        try:
            spelled = parse_item_key(row.get("title_key"))
        except ValueError:
            continue
        held = out.setdefault(str(spelled), (spelled.media, {}))[1]
        held.setdefault(spelled.match_source, spelled.match_id)
    return out


def _restored_highlights(rows: list) -> list:
    """The featured shows a document restores: at most the most a month may
    feature (share_highlights.MAX_HIGHLIGHTS) for each month, in the order they
    were chosen — a document is a file a person can edit, and the write that
    holds the limit everywhere else is not the one a restore makes."""
    kept: dict[tuple, list] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise RestoreError("share_highlights rows must be objects")
        kept.setdefault((row.get("year"), row.get("month")), []).append(row)
    return [row for month in kept.values()
            for row in sorted(month, key=lambda r: (r.get("position") or 0))
            [:share_highlights.MAX_HIGHLIGHTS]]
