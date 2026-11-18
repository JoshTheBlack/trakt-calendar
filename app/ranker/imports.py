"""The optional import of titles somebody has already finished.

THE ONLY MODULE IN THIS FEATURE THAT KNOWS THE OTHER ONE EXISTS. Everything else
— the board data layer, the routes, the renderer — works identically for an
account that has never touched it, which is the whole point of the separation:
this file could be deleted and the rankings feature would lose one convenience
button and nothing else.

That is also why the queries below read those tables directly instead of the
aggregation living beside them. Confining the coupling to one module makes it
visible and removable; spreading a ranker-shaped query into the other feature's
data layer would make each one harder to change without thinking about the
other.

WHAT COUNTS AS FINISHED is not re-derived here, and no longer depends on whether
the month is still open: finishing a season WRITES a record onto the month it was
finished in, in every standing, so the import reads the same stored verdict the
other feature's own screen renders from. It used to recompute an open month live,
because an open month had no stored verdict — that cost the import a history sync
and a season lookup per title, and it was a second copy of the rule that could
disagree with what the user was looking at.

AVAILABILITY IS ABSENCE, NOT REFUSAL. An account without the other feature is
told nothing about it — no disabled button, no explanatory error. The route
answers 404, exactly as it would for a source that does not exist.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from .sources import Media, TitleRef, int_or_none
from .. import auth, db, distrakt
from ..distrakt import episode_progress
from ..providers.base import ItemKey
from ..providers.trakt import TraktError, calendar as trakt_calendar, detail as trakt_detail
from ..config import load_settings
from ..media import artwork

logger = logging.getLogger(__name__)

# A movie row carries no tmdb of its own, so importing movies costs one id
# lookup apiece the first time. Bounded so a large library cannot turn one click
# into hundreds of provider calls; the rest import on the next run, by which
# time the first batch is cached.
MAX_MOVIE_LOOKUPS = 200

# How many of those lookups are in flight at once. Matches the fan-out the rest
# of the app settled on for provider calls; higher just spends the same rate
# limit faster.
_LOOKUP_FAN_OUT = 4


async def tracker_available(user_id: int) -> bool:
    """Whether to offer the import at all: the account must be approved for the
    other feature AND actually have finished something in it. Approval without
    data would offer a button that imports nothing."""
    user = await auth.get_user(user_id)
    if user is None or not user["distrakt_approved"]:
        return False
    return bool(await _has_data(user_id))


async def _has_data(user_id: int) -> bool:
    show = await db.fetch_value(
        "SELECT 1 FROM distrakt_month_records WHERE user_id = ? LIMIT 1", (user_id,))
    if show:
        return True
    return bool(await _watched_films(user_id))


async def _watched_films(user_id: int, year: int | None = None) -> list[dict]:
    """The films the other feature says this account has watched — every history
    source it counts, read in the instance's own zone (what the tracker files a
    play's day by) — newest first, one per film."""
    settings = await load_settings()
    return await distrakt.films_watched(user_id, distrakt.viewer_tz(settings), year)


async def network_emojis(user_id: int) -> tuple[dict[str, str], str]:
    """This account's network -> emoji map and its default, or nothing at all.

    The Markdown export decorates each line with the emoji its author already
    chose for that network rather than inventing a second set of preferences for
    the same thing. It lives here for the same reason everything else in this
    file does: an account without the other feature must get plain text, not an
    error, and the rankings feature itself must not know that any of this
    exists.
    """
    user = await auth.get_user(user_id)
    if user is None or not user["distrakt_approved"]:
        return {}, ""
    return await distrakt.get_emoji_prefs(user_id)


async def available_years(user_id: int, media: Media) -> list[int]:
    """The years this account has finished something in, newest first.

    The filter offers only these because a year with nothing behind it is a
    choice that can only disappoint. The year is the one it was WATCHED in, not
    the one the title came out — see finished_titles.
    """
    if media is Media.MOVIE:
        settings = await load_settings()
        tz = distrakt.viewer_tz(settings)
        rows = [{"y": distrakt.local_day(film.get("watched_at"), tz)[:4]}
                for film in await distrakt.films_watched(user_id, tz)]
    else:
        rows = await db.fetch_all(
            "SELECT DISTINCT substr(month, 1, 4) AS y FROM distrakt_month_records "
            "WHERE user_id = ?",
            (user_id,),
        )
    years = {int(row["y"]) for row in rows if (row["y"] or "").isdigit()}
    return sorted(years, reverse=True)


async def latest_finished_season(user_id: int, title: ItemKey) -> int | None:
    """The newest numbered season of one show this account has finished, or None.

    WHAT A SHOW ROW'S SEASON CONTROL SUGGESTS FIRST: a season somebody has
    finished is the one they are most likely ranking. It lives here for the
    reason everything in this file does — an account without the other feature
    gets None, exactly as an account that has finished nothing does, and the
    control falls back to the latest aired season without knowing why.

    The same stored verdict the import reads (a COMPLETED record per season, in
    whatever month it was finished), matched on the identity triple both
    features key a title on. Specials are not "the latest season" and are left
    out.
    """
    user = await auth.get_user(user_id)
    if user is None or not user["distrakt_approved"]:
        return None
    season = await db.fetch_value(
        "SELECT MAX(season) FROM distrakt_month_records "
        " WHERE user_id = ? AND kind = ? AND media = ? AND match_source = ? "
        "   AND match_id = ? AND season > 0",
        (user_id, str(distrakt.RecordKind.COMPLETED), title.media, title.match_source,
         title.match_id),
    )
    return None if season is None else int(season)


async def viewer_plays(user_id: int, title: ItemKey, season: int | None,
                       ids: dict[str, Any]):
    """What this account watched of one board title, for its details panel: a
    film's plays ("Watched N times" and the days), a season's ticks with every
    play behind them — or None.

    THE SAME RECORD EVERY SIGNED-IN PANEL DRAWS (the calendar's and the
    tracker's, through episode_progress), read from the plays this app stores and
    asking nobody, so a title reads the same here as there. It lives here for
    the reason everything in this file does: an account without the other
    feature gets None, and the panel draws exactly what it drew before, without
    knowing why. A whole-show row opens on a season like any panel, and that
    season is the one asked about."""
    user = await auth.get_user(user_id)
    if user is None or not user["distrakt_approved"]:
        return None
    if title.media == Media.MOVIE:
        return await episode_progress.for_film(user_id, title, ids)
    if season is None:
        return None
    return await episode_progress.for_season(user_id, title, season, ids, plays=True)


class TrackerFinishedTitles:
    """`FinishedTitlesSource` over the other feature's own records."""

    async def finished_titles(
        self, user_id: int, *, media: Media, year: int | None = None,
    ) -> list[TitleRef]:
        if media is Media.MOVIE:
            return await _finished_movies(user_id, year)
        return await _finished_shows(user_id, year)


def finished_titles_source() -> TrackerFinishedTitles:
    """The seam a route asks for, so no route names the implementation."""
    return TrackerFinishedTitles()


# ---------------------------------------------------------------------------
# shows
# ---------------------------------------------------------------------------

async def _finished_shows(user_id: int, year: int | None) -> list[TitleRef]:
    """One TitleRef per FINISHED SEASON — the unit somebody finishes, and the unit
    a board row can now be.

    A show finished across three seasons arrives as three season rows, each
    carrying THAT season's own episode total, rather than one row for the show
    with the seasons and episodes summed: what was finished is a season, and a
    board ranks what was watched. Arriving through the board's arrival rule
    (ranker.add_titles), a season of a show the board already holds as its
    whole-show row takes that row over in place instead of landing beside it.

    Keyed by (title, season), so the same season finished across two months (a
    split cour, or a correction) is one row rather than two. Months are read in
    order, so a later month's record overwrites an earlier one's — a title's
    name, network and ids are things the other feature refreshes as it goes,
    and the newest record is the one that saw them last.
    """
    months = await distrakt.list_months(user_id)
    wanted = [month for month in months
              if year is None or str(month).startswith(f"{year:04d}")]

    finished: dict[tuple[str, int], TitleRef] = {}
    for month in wanted:
        for record in await _completed_in(user_id, month):
            season = int(record["season"])
            finished[(str(distrakt.record_key(record)), season)] = TitleRef(
                media=Media.SHOW,
                # The record's own title for its season: a service that files
                # each season as a title of its own names it that way.
                title=record.get("title") or "",
                # The whole map the roster row carries, which is already the
                # shape a TitleRef wants — the tracker resolved these ids once
                # and there is nothing here to translate.
                ids=dict(record.get("ids") or {}),
                network=record.get("network") or "",
                episode_count=int(record.get("total") or 0),
                season=season,
            )

    refs = list(finished.values())
    logger.info("tracker import: %d finished season(s) for user %s (year=%s)",
                len(refs), user_id, year)
    return refs


async def _completed_in(user_id: int, month: str) -> list[dict[str, Any]]:
    """The seasons this account finished during one month.

    ONE READ, WHATEVER THE MONTH'S STANDING. Finishing a season writes a record
    onto the month the watch history says it was finished in, so a month that is
    still running holds its verdicts exactly as a frozen one does. Nothing is
    recomputed and nothing is fetched: the counts on the record are the ones the
    other feature's own screen shows, which is what stops this import ever
    disagreeing with it.
    """
    return await distrakt.month_records(user_id, month, [distrakt.RecordKind.COMPLETED])


# ---------------------------------------------------------------------------
# movies
# ---------------------------------------------------------------------------

async def _finished_movies(user_id: int, year: int | None) -> list[TitleRef]:
    """Watched movies, each resolved to a real id map.

    Each film carries every id the title store knows it by, a title and a year,
    and no runtime or poster — so each still gets a summary lookup, which is also
    where those come from. The lookups are cached and happen ONCE per movie at
    import time, never at render time, and the poster URL that comes back with
    them is recorded so the tile it will need later is a lookup already paid for.
    """
    wanted = await _watched_films(user_id, year)
    if len(wanted) > MAX_MOVIE_LOOKUPS:
        logger.info("tracker import: capping %d movie lookups at %d for user %s",
                    len(wanted), MAX_MOVIE_LOOKUPS, user_id)
        wanted = wanted[:MAX_MOVIE_LOOKUPS]

    # The instance credential: a movie summary is public catalogue data, and the
    # per-user token this import runs under says nothing extra about it.
    settings = await load_settings()
    # Fanned out rather than walked one at a time — a hundred sequential lookups
    # would be a minute-long request the first time an account imports. Bounded
    # so an import is a burst the provider can absorb rather than a flood that
    # earns the whole instance a rate limit.
    limit = asyncio.Semaphore(_LOOKUP_FAN_OUT)

    async def _one(row):
        async with limit:
            return await _movie_ref(settings, row)

    resolved = await asyncio.gather(*(_one(row) for row in wanted))
    refs = [ref for ref, _ in resolved]
    sightings = [sighting for _, sighting in resolved if sighting]
    if sightings:
        await artwork.record_poster_urls(sightings)
    logger.info("tracker import: %d watched movie(s) for user %s (year=%s)",
                len(refs), user_id, year)
    return refs


async def _movie_ref(settings, film: dict) -> tuple[TitleRef, tuple | None]:
    """One watched film as a TitleRef, plus any poster URL worth recording.

    A lookup that fails degrades to the ids the film already carries rather than
    dropping it: it still ranks perfectly well, it just has no poster until
    something else discovers its tmdb.
    """
    # The id the film is FILED under, plus every other id the store knows it by
    # — a film with no Trakt id simply skips the lookup.
    media, match_source, match_id = str(film["key"]).split(":", 2)
    ids: dict[str, Any] = {match_source: match_id, **(film.get("ids") or {})}
    trakt_id = int_or_none(ids.get("trakt"))
    title, year, runtime, poster = film.get("title") or "", int_or_none(film.get("year")), None, None
    summary = None
    if trakt_id:
        try:
            summary = await trakt_detail.fetch_movie_summary(settings, trakt_id)
        except TraktError as exc:
            logger.info("tracker import: no summary for movie %s (%s)", trakt_id, exc)
    if summary:
        ids = trakt_detail.ids_map(summary) or ids
        title = summary.get("title") or title
        year = int_or_none(summary.get("year")) or year
        runtime = int_or_none(summary.get("runtime"))
        # The same extraction the calendar's own recording path uses, so a URL
        # observed here is stored identically to one observed there.
        poster = trakt_calendar.poster(summary)
    tmdb = int_or_none(ids.get("tmdb"))
    sighting = ("movie", tmdb, "trakt", poster) if (tmdb and poster) else None
    return TitleRef(media=Media.MOVIE, title=title, ids=ids, year=year, runtime=runtime), sighting
