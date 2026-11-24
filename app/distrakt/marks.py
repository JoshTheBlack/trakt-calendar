"""Marking something watched HERE: the one path every mark of the app's own
history takes — an episode, several at once, or a film.

A MARK IS A PLAY OF THE APP'S OWN HISTORY (providers.LOCAL_HISTORY), which no
service holds and no pass reads back, stored through the plays' own writer like
every play (app/metadata/plays.py's `upsert`) and drawn, counted and settled by
the tracker exactly as a service's play is. ONE FUNCTION, `mark`, writes it,
whichever control was pressed — a details panel's episode, a catch-up, a
tracker row's next episode, a film's panel, the tracker's "add a film" — so a
mark has one id, one "when", one hour rule and one lock. Where a mark could
instead be sent to a linked service is decided HERE and nowhere else: a control
asks for a mark, and what a mark becomes is this module's answer.

WHEN (`When`), resolved to an instant PER ITEM by one pure function
(`instants`), from what the store and the viewer's own plays say, read first:
  NOW            the press itself;
  AIRED          each episode's own air time, as the service whose panel
                 describes its season states it (metadata.panel's
                 `episode_air_times` — the walk a card's line and a tracker row
                 make); a film's release, from its description. An item with no
                 known date, or one not aired yet, is refused with the reason;
  UNKNOWN        no date: watched, day unknown (watched_at NULL) — it counts as
                 watched everywhere and finishes a season in no month;
  At(instant)    a moment the viewer named, refused while it is still ahead;
  On(day)        a DAY the viewer named — the tracker's "add a film" picks one
                 — filed at noon UTC (`day_instant`), refused while it is ahead;
  Between(a, b)  between two of the viewer's own dated plays, each named by its
                 (source, play_id): their midpoint, or with no `b`, a minute after
                 `a` and never later than now. A reference that names no play of
                 this viewer's — gone, undated, another's — refuses the mark.
NOW, At, On and Between stamp every item of one mark with ONE instant: the
tracker reads plays at one instant in episode order (watch_history.passes), so a
catch-up marked in one press is one run through the season, not a re-watch per
episode. Which episodes a catch-up names is its caller's to decide; a mark marks
what it is handed.

THE PLAY'S ID IS THE THING AND ITS INSTANT (`play_id`), a name-based UUID: a
film keeps the spelling every hand-added film was stored with, byte for byte; an
episode adds its coordinate; an undated play is `@unknown`, one per episode. So a
retried request, a double tap or "on its air date" pressed again is one play.

ONE VIEWING LOGGED TWICE IS ONE (`already_marked`): an item within
SAME_VIEWING_SECONDS of another of the APP'S OWN plays of the same episode or
film, instant to instant, is refused "Already marked" and writes nothing — the
tracker's own rule for one source's log (watch_history.times_watched); a play of
a service's history nearby does not refuse, because it is another source's log.
Later than that is a re-watch: a play of its own. AND A DAY IS A DAY: where
either side names a day and no time of it — a day the viewer picked (On, the
tracker's "add a film"), an air date stated without a time — the hour means
nothing, since noon UTC is only where a day is filed (`day_instant`), so any of
the app's own plays of the same thing on the same VIEWER-LOCAL day
(watch_history.local_day) is that viewing: "just now" and then the same film
added for today is one play, either way round. Two days are two plays, and two
real times an hour apart still two. An air date the service states WITH a time
is a real time — the broadcast's moment, the one instant the play is filed at —
and keeps the hour rule. The check reads and then writes, so it runs inside the
viewer's writer lock for the app's own plays (history_passes.writing).

WHAT THE TRACKER DOES WITH IT is what it does with a service's play: an episode's
mark is NEWS, raising whatever question a new play raises on the next load
(lifecycle.reconcile_history); a film's is not, since the tracker asks nothing
about a film.
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from . import history_passes, watch_history
from .. import auth, clock, db, providers
from ..metadata import descriptions
from ..metadata import identity as title_identity
from ..metadata import panel as metadata_panel
from ..metadata import plays as stored_plays
from ..providers.base import Media, collect_ids, parse_item_key

logger = logging.getLogger(__name__)

LOCAL = providers.LOCAL_HISTORY

# How long after the latest of the viewer's viewings "after it" is filed, when
# there is no later viewing to put the mark before.
AFTER_LATEST_SECONDS = 60


# ---------------------------------------------------------------------------
# what is marked, and when
# ---------------------------------------------------------------------------

class Film(NamedTuple):
    """A film, by its key in the title store, and any ids the caller holds for
    it (the store's are added)."""
    key: str
    ids: Mapping[str, Any] | None = None


class Episodes(NamedTuple):
    """Episodes of one season of a show, by number."""
    key: str
    season: int
    numbers: tuple[int, ...]
    ids: Mapping[str, Any] | None = None


Target = Film | Episodes


class Moment(Enum):
    """The three "when"s that name no value."""
    NOW = "now"
    AIRED = "aired"
    UNKNOWN = "unknown"


NOW, AIRED, UNKNOWN = Moment.NOW, Moment.AIRED, Moment.UNKNOWN


class At(NamedTuple):
    """A moment the viewer named: epoch seconds UTC."""
    instant: int


class On(NamedTuple):
    """A day the viewer named, with no time of day."""
    day: date


class PlayRef(NamedTuple):
    """One of the viewer's plays, by the table's own key for it."""
    source: str
    play_id: str


class Between(NamedTuple):
    """Between two of the viewer's dated plays — `before` None: after the latest."""
    after: PlayRef
    before: PlayRef | None = None


When = Moment | At | On | Between


class Item(NamedTuple):
    """One thing a mark writes a play of: an episode, or a film (no season, no
    number)."""
    season: int | None
    number: int | None


class Refused(NamedTuple):
    """An item a mark wrote nothing for, and why — a sentence for the viewer."""
    item: Item
    why: str


class Marked(NamedTuple):
    """What a mark did: the play ids it INSERTED, in the order its items were
    given — never one already stored, so an Undo of this press takes back exactly
    these — and each item it refused, with why."""
    inserted_ids: tuple[str, ...]
    refused: tuple[Refused, ...]


ALREADY_MARKED = "Already marked."
NOT_YET = "That hasn't happened yet."
NO_AIR_DATE = "No air date is known for it."
NOT_AIRED = "It hasn't aired yet."
VIEWING_GONE = "That viewing has changed — pick again."
OUT_OF_ORDER = "Those two viewings are not in order — pick again."


# ---------------------------------------------------------------------------
# who is offered a mark
# ---------------------------------------------------------------------------

async def offered(user_id: int) -> bool:
    """Whether `user_id` is offered a mark — THE ONE ANSWER, asked by every
    surface that draws a mark control and by every route that makes one.

    THE TRACKER GRANT, AND NO LINKED SERVICE THAT KEEPS A WATCH HISTORY
    (auth.tracker_access). The grant because a mark is a tracker play, and one
    made by an account with no tracker would never be drawn anywhere it could be
    seen. No such service because a viewer who has one records their viewing
    there, and a mark here beside it would be a second log of the same viewing
    that no counting rule adds up (each source is read on its own): a Trakt
    viewer marking an episode here would read one short at Trakt for good. So:
      - a service linked to ANOTHER account than its history was read from,
        waiting on the Replace question, is linked: no marks;
      - a service UNLINKED whose plays are still stored is not: marks are
        offered, and its old plays stay readable beside them until forgotten;
      - TMDB keeps no history and is no tracker source, so a TMDB link alone
        offers marks;
      - a link whose stored credential cannot be read is still linked — what is
        offered never flips because a key went wrong.
    TAKING BACK one's own marks is NOT asked this: a viewer who links a service
    after marking keeps the marks as a second source and may always remove
    them, which is how they tidy up after linking."""
    access = await auth.tracker_access(user_id)
    return access.granted and not access.has_tracker_identity


# ---------------------------------------------------------------------------
# the pure rules
# ---------------------------------------------------------------------------

def day_instant(day: date) -> int:
    """THE ONE INSTANT A DAY THE VIEWER NAMED IS FILED AT: noon UTC of it.

    A day carries no time, and the instant must put the play on that day in
    every zone a viewer can be in — the day a play is drawn on is the viewer's
    (watch_history.local_day). Noon UTC is that day from UTC−11 to UTC+11, which
    is every zone anybody watches television in but the date line's edges, where
    no midnight-based instant would be right either. Every hand-added film was
    filed this way, so the instants — and the play ids they spell — agree."""
    return int(datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc).timestamp())


def names_a_day(at: int) -> bool:
    """Whether a stored play's instant is `day_instant`'s spelling of a day —
    noon UTC exactly — and so says a day and no time of it. What a play already
    stored has to be read by, since only its instant is kept: a moment pressed
    or typed at exactly noon UTC reads as a day too, which can only ever make
    `already_marked` call one more same-day mark the same viewing."""
    return int(at) % 86400 == 43200


def _states_a_day(text: str) -> bool:
    """A service's stated air date with no time of day: `YYYY-MM-DD`."""
    return len(text) == 10


def aired_instant(stated: str | None) -> int | None:
    """When a service says something aired, as an instant: its own instant where
    it states one, its day filed by `day_instant` where it states only a date,
    None where it states nothing readable."""
    text = (stated or "").strip()
    if not text:
        return None
    if _states_a_day(text):
        try:
            return day_instant(date.fromisoformat(text))
        except ValueError:
            return None
    return watch_history.watched_at_epoch(text)


class Resolved(NamedTuple):
    """One item and the instant it is filed at (None: day unknown), or why not;
    `day_only` where the instant stands for a day with no time of it (a day the
    viewer named, an air date stated without a time)."""
    item: Item
    at: int | None
    why: str = ""
    day_only: bool = False


def instants(items: Sequence[Item], when: When, *, now: int, today: date,
             aired: Mapping[Item, int | None] | None = None,
             aired_days: Collection[Item] = (),
             bounds: tuple[int, int | None] | None = None) -> list[Resolved]:
    """`when` resolved for each item — the one rule, pure: what the store says an
    item aired (`aired`, for AIRED; `aired_days` the items whose air date states
    no time) and the instants of the plays a Between names (`bounds`: None where
    either has gone) are read by the caller first.

    ONE INSTANT FOR A WHOLE MARK unless it is AIRED, which is each item's own;
    see the module docstring for why."""
    def every(at: int | None, why: str = "", day_only: bool = False) -> list[Resolved]:
        return [Resolved(item, None if why else at, why, day_only) for item in items]

    if when is Moment.NOW:
        return every(now)
    if when is Moment.UNKNOWN:
        return every(None)
    if when is Moment.AIRED:
        out = []
        for item in items:
            at = (aired or {}).get(item)
            if at is None:
                out.append(Resolved(item, None, NO_AIR_DATE))
            elif at > now:
                out.append(Resolved(item, None, NOT_AIRED))
            else:
                out.append(Resolved(item, at, day_only=item in aired_days))
        return out
    if isinstance(when, At):
        return every(int(when.instant), NOT_YET if int(when.instant) > now else "")
    if isinstance(when, On):
        return every(day_instant(when.day), NOT_YET if when.day > today else "", True)
    if isinstance(when, Between):
        if bounds is None:
            return every(None, VIEWING_GONE)
        after, before = bounds
        if before is None:
            return every(min(after + AFTER_LATEST_SECONDS, now))
        if before <= after:
            return every(None, OUT_OF_ORDER)
        return every((after + before) // 2)
    raise ValueError(f"not a way of saying when: {when!r}")


def play_id(key: str, item: Item, at: int | None) -> str:
    """A mark's play id: a name-based UUID of the title, the episode and the
    instant (`@unknown` with no date) — a film's spelled exactly as every film
    added by hand was, `distrakt-hand-play:{key}@{instant}`, so a stored one is
    the same play."""
    when = "unknown" if at is None else str(int(at))
    episode = "" if item.number is None else f":S{int(item.season)}E{int(item.number)}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"distrakt-hand-play:{key}{episode}@{when}"))


def already_marked(at: int | None, held: Sequence[int | None], *, day_only: bool,
                   tz: ZoneInfo) -> bool:
    """Whether a play at `at` is one the app's own history already has of the
    same thing (`held`, its instants): one within SAME_VIEWING_SECONDS, instant
    to instant; one on the same day in the viewer's zone (`tz`) where either
    names a day and no time of it — this mark (`day_only`) or the play held
    (`names_a_day`); or, with no date, one with no date (the same `@unknown`
    play). The module docstring says why a day is a day."""
    if at is None:
        return any(other is None for other in held)
    day = _local_day(at, tz)
    return any(other is not None and (
                   abs(at - other) <= watch_history.SAME_VIEWING_SECONDS
                   or ((day_only or names_a_day(other)) and _local_day(other, tz) == day))
               for other in held)


def _local_day(at: int, tz: ZoneInfo) -> str:
    return watch_history.local_day(datetime.fromtimestamp(at, timezone.utc).isoformat(), tz)


# ---------------------------------------------------------------------------
# the mark
# ---------------------------------------------------------------------------

def _items(target: Target) -> list[Item]:
    if isinstance(target, Film):
        return [Item(None, None)]
    return [Item(int(target.season), int(number)) for number in dict.fromkeys(target.numbers)]


async def mark(user_id: int, target: Target, when: When, *, settings,
               title: str = "", year=None) -> Marked:
    """Mark `target` watched by `user_id` at `when` — the ONE path a mark takes
    (the module docstring says what each part means). Returns what it inserted
    and what it refused.

    `settings` is the viewer's (auth.viewer.settings_for_user): AIRED asks the
    store which service describes the title, among the services this viewer may
    reach. `title` and `year` are words the caller found a film by, SEEDING the
    store where no service states them yet (descriptions.seed_words) — a month's
    films are drawn in the store's words, and a film nobody has described would
    otherwise draw nameless."""
    key = parse_item_key(str(target.key))
    media = str(key.media)
    if isinstance(target, Film) != (media == str(Media.MOVIE)):
        raise ValueError(f"{target.key} is not a {'film' if isinstance(target, Film) else 'show'}")
    if when is Moment.AIRED and settings is None:
        raise ValueError("marking on an air date needs the viewer's settings")
    items = _items(target)
    # THE PLAY CARRIES THE TARGET'S OWN IDS, whatever "when" says: what a play
    # registers in the title store must not depend on which button was pressed.
    # AIRED alone also needs every id the store knows (identity.every_id), and
    # only to find the service that dates the season — a lookup, not a fact
    # about the play.
    ids = collect_ids(target.ids or {})
    lookup_ids = (await title_identity.every_id(media, ids, key=str(key))
                  if when is Moment.AIRED else ids)
    now, today = db.now(), clock.today()
    tz = watch_history.viewer_tz(settings)

    def read(conn: db.Connection):
        held = stored_plays.read_titles(conn, user_id, [LOCAL], [str(key)], [])
        aired, aired_days = None, frozenset()
        if when is Moment.AIRED:
            aired, aired_days = _aired(conn, settings, target, str(key), lookup_ids)
        bounds = _bounds(conn, user_id, when) if isinstance(when, Between) else None
        return held, aired, aired_days, bounds

    async with history_passes.writing(user_id, LOCAL):
        held, aired, aired_days, bounds = await db.run(read)
        resolved = instants(items, when, now=now, today=today, aired=aired,
                            aired_days=aired_days, bounds=bounds)
        by_item: dict[Item, list[int | None]] = {}
        for play in held:
            by_item.setdefault(Item(play.season, play.number), []).append(play.watched_at)
        refused: list[Refused] = []
        writing: list[stored_plays.Play] = []
        for found in resolved:
            if found.why:
                refused.append(Refused(found.item, found.why))
            elif already_marked(found.at, by_item.get(found.item, []),
                                day_only=found.day_only, tz=tz):
                refused.append(Refused(found.item, ALREADY_MARKED))
            else:
                writing.append(stored_plays.Play(
                    play_id(str(key), found.item, found.at), media, found.at, ids=ids,
                    season=found.item.season, number=found.item.number, title_key=str(key)))
        written = (await stored_plays.upsert(user_id, LOCAL, writing,
                                             news=media == str(Media.SHOW))
                   if writing else stored_plays.Written())
    if media == str(Media.MOVIE) and (title or year not in (None, "")):
        stamp = db.now()
        await db.transaction(lambda conn: descriptions.seed_words(
            conn, media, ids, title=title, year=year, now=stamp))
    logger.info("tracker: user %s marked %s — %d play(s) written, %d refused",
                user_id, key, len(written.inserted_ids), len(refused))
    return Marked(tuple(written.inserted_ids), tuple(refused))


def _aired(conn: db.Connection, settings, target: Target, key: str,
           ids: Mapping[str, Any]) -> tuple[dict[Item, int | None], frozenset[Item]]:
    """When each item aired, as the service that describes it states it — the
    store alone, in the declared order, as every details panel asks it, so a
    mark made in a panel is filed on the day that panel draws — and the items
    whose stated air date carries no time of day."""
    if isinstance(target, Film):
        stated = {Item(None, None): metadata_panel.film_released(conn, settings, ids, order=None)}
    else:
        (times,) = metadata_panel.episode_air_times(
            conn, settings, [metadata_panel.SeasonWanted(key, str(Media.SHOW), ids,
                                                         int(target.season))], order=None)
        stated = {item: (times or {}).get(item.number) for item in _items(target)}
    return ({item: aired_instant(text) for item, text in stated.items()},
            frozenset(item for item, text in stated.items()
                      if _states_a_day(str(text or "").strip())))


def _bounds(conn: db.Connection, user_id: int, when: Between) -> tuple[int, int | None] | None:
    """The instants of the plays a Between names, read back as this viewer's —
    None where either names no dated play of theirs."""
    after = stored_plays.viewed(conn, user_id, when.after.source, when.after.play_id)
    if after is None:
        return None
    if when.before is None:
        return after.watched_at, None
    before = stored_plays.viewed(conn, user_id, when.before.source, when.before.play_id)
    return None if before is None else (after.watched_at, before.watched_at)
