"""The hidden Discord tracker: its page shell, its rendered fragments, and the
whole /api/distrakt/* API.

Every route here is DISTRAKT_APPROVED, and every one of them reads ONE person's
private Trakt history — their progress, their plays, their films. That is why
every route builds its settings with auth/viewer.py's `settings_for_user` and
nothing here uses the app-wide token: the operator's token would hand every
user the operator's viewing instead of their own.

Most of the mutating routes end by returning the whole recomputed month, so the
page never has to guess what its change did. That shared body is
`_distrakt_month_payload`, and it comes in three shapes depending on what can be
reached: a frozen past month rendered from its own snapshot, an open month
computed live against Trakt, and — when a shared Trakt prerequisite fails — the
last-known stored totals plus a notice, at HTTP 200. The third one is why the
tracker stays usable through a rate-limit window instead of showing 0/0.
"""
from __future__ import annotations

import calendar as _calendar
import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from typing import NamedTuple
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from . import (arrival, backfill, counts, discord_fmt, episode_progress, film_snapshots,
               history_forgetting,
               history_passes, lifecycle, live, mark_undo, marks, post_memo, prefs, rollover, slug_repair, tracker_settings,
               unsettled, watch_history, watchlist_writes)
# The data layer is reached through this package's own public surface, the same
# names an outside caller uses, rather than through the six modules those names
# are defined in: a route handler has no business knowing which half of the
# tracker `load_month` or `compute_live_shows` lives in.
from .. import distrakt as distrakt_store
from .. import auth, authz, chrome, clock, db, details_panel, metadata, providers, route_params
from ..auth import AuthLevel, second_press, viewer
from ..calendar import share_highlights, share_links
from ..config import load_settings
from ..metadata import identity as title_identity
from ..metadata import labels as title_labels
from ..metadata import panel as metadata_panel
from ..metadata import pictures as metadata_pictures
from ..metadata import plays as stored_plays
from ..metadata import refresh as metadata_refresh
from ..metadata import rows as title_rows
from ..metadata import typed_search
from ..endpoints import endpoint_choices
from ..media import artwork, logos, posters
from ..perftrace import span
# The catalogue search every feature shares — the fan-out, the merge and reading
# a chosen result back out of it. What a result DOES once chosen is this file's.
from ..providers import detail_source, season_choices, title_search
from ..providers.base import (ItemKey, Media, Source, SourceUnavailable,
                              parse_item_key, proxied_image, resolve_key)
from ..providers.trakt import TraktError
# Reached through the MODULE rather than by importing the functions off it. A name
# bound at import time is a second reference to the same function that patching
# the owning module cannot reach, so a test double installed on
# app.providers.trakt.sync would leave this file calling the real one — a live
# network call in a test that then passes for the wrong reason.
from ..providers.trakt import sync as trakt_sync
from ..sources import prefs as source_prefs
from ..templating import templates

logger = logging.getLogger(__name__)


async def _write_watchlists_after(request: Request) -> None:
    """Start the viewer's watchlist pass, once their answer has gone, with the
    departures this request said now whole. See `_owe_watchlist_pass`."""
    user = await auth.current_user(request)
    if user is not None:
        await watchlist_writes.after_request(
            user.user_id, getattr(request.state, "watchlist_departures", ()))


def _departing(request: Request, user_id: int, key: ItemKey,
               departure: watchlist_writes.Departure) -> watchlist_writes.Pending:
    """Say, before a request changes anything, that it is taking a season of
    `key` off the tracker by the viewer's hand (watchlist_writes.expect), and
    keep the answer on the request so the hook above can say when the request
    is whole."""
    pending = watchlist_writes.expect(user_id, key, departure)
    request.state.watchlist_departures = [
        *getattr(request.state, "watchlist_departures", ()), pending]
    return pending


async def _owe_watchlist_pass(request: Request, background: BackgroundTasks) -> None:
    """EVERY REQUEST TO THE TRACKER ENDS WITH A WATCHLIST PASS, and this is the one
    place that says so — a dependency of the router itself, so no route is
    written without it.

    WHY EVERY REQUEST AND NOT A LIST OF THE ONES THAT ADD. The tracker's rows are
    written by this router's handlers and by nothing else in the app, and not
    only by the routes that look like adds: opening a month builds it and seeds
    the viewer's list from their viewing, a refresh moves seasons between the
    list and the months, a restore replaces the lot. A list of routes would be a
    second statement of which requests change the tracker, and the next route
    to change it would not be on it. The pass itself decides what is owed from
    the tables (watchlist_writes), so a request that changed nothing costs one
    query for whether the viewer switched anything on, and one more for what the
    tracker holds when they have.

    AFTER THE ANSWER, AND NOT EVEN THEN INSIDE IT. A background task runs once
    the response has been sent, and all it does is start the pass as a task of
    its own and return — so neither this response nor the next request on the
    same connection waits for a service. A dependency that fails the request
    (the access level refusing it) sends no answer that carries this, so a
    refused request starts nothing.
    """
    background.add_task(_write_watchlists_after, request)


router = APIRouter(dependencies=[Depends(_owe_watchlist_pass)])
guard = authz.Guard(router)

# Which ids arriving in a request body are read as integers. imdb ids are not
# numbers and slugs are words, so those stay text; everything else is a numeric id
# in its own namespace and is coerced rather than stored as whatever the client
# happened to send, or the same title would key differently on two adds.
# What an empty month that has not begun says for itself. There is only ever one
# sentence for it now, at any distance ahead: every future month is waiting to be
# asked, and the ask is a button on the page saying this.
MONTH_AWAITS_IMPORT = ("This month hasn't begun yet, so nothing has been gathered for it. "
                       "Press ⤓ Import to build it from what premieres in it.")


class RequestError(ValueError):
    """A request body the caller has to fix. Its message is what the client is
    told, so it says what is wrong rather than naming a field type."""


def _row_target(data: dict) -> tuple[ItemKey, int]:
    """The (identity, season) a mutating request names, or a RequestError.

    ONE parser for every route that changes a roster row, because they all address
    a row the same way — the flat item key the month payload handed the client,
    plus the season. The key is validated against the same closed sets the ranker's
    is (see providers.base.parse_item_key), so a malformed one is refused here
    rather than reaching a query.
    """
    try:
        key = parse_item_key(data.get("key"))
    except ValueError as exc:
        raise RequestError(str(exc)) from None
    try:
        season = int(data["season"])
    except (KeyError, TypeError, ValueError):
        raise RequestError("Missing or invalid season.") from None
    return key, season


def _viewed_month(request: Request) -> tuple[int, int]:
    """The year and month the page is looking at, off the request's own address.

    ONE READER FOR EVERY ROUTE, and it reads the QUERY STRING on a POST as well
    as on a GET. Which month a control acts on is a REFERENCE the server
    resolves — not data the browser hands over — so it rides in the address the
    way templates/_add_all.html puts the calendar's month there, and the body is
    left carrying nothing but the row's own identity. Out-of-range and missing
    both fall back to today, which is route_params' rule everywhere else.
    """
    today = clock.today()
    return (route_params.valid_year(request.query_params.get("year"), today.year),
            route_params.valid_month(request.query_params.get("month"), today.month))


def _this_month() -> str:
    """The month key the clock is standing in."""
    today = clock.today()
    return distrakt_store.month_key(today.year, today.month)


def _import_due(month_key: str, today: date, premieres: list[dict]) -> bool:
    """Whether the Import button asks to be pressed on `month_key`: the month
    under way or the one after it, with nothing taken from its calendar yet.

    THE MONTH AHEAD TOO, because that is when its premieres are worth a look: the
    calendar already lists them, and choosing ahead of the 1st is what somebody
    tidying their month does. Further out the calendar is still thin, and a
    button lit on every month ahead would stop meaning anything.

    One rule for both ways a month is drawn (built, or ahead and not built yet),
    since a month is no longer filled by opening it (rollover._initialize_month)
    and this is the only thing that says its premieres are waiting.
    """
    this_month = distrakt_store.month_key(today.year, today.month)
    if month_key != this_month and rollover.prev_month_key(month_key) != this_month:
        return False
    return not any(record.get("added_by") == distrakt_store.ADDED_BY_CALENDAR
                   for record in premieres)


async def _distrakt_user_id(request: Request) -> int:
    """The signed-in user whose tracker this request is for. Every distrakt route
    is gated DISTRAKT_APPROVED, so a user is always present by the time a handler
    runs; current_user is cached on the request by the dependency that gated it."""
    user = await auth.current_user(request)
    return user.user_id


def _point_at(payload: dict, key, season) -> dict:
    """Name the row a mutation just wrote, so the page can scroll to it and say
    which one it is.

    THE SERVER NAMES IT BECAUSE THE SERVER IS THE ONE THAT KNOWS. A caller posts
    ids and a season number; which roster row or month record that became is
    worked out here, from the title's own ids, and a page re-deriving it from the
    payload would be a second implementation of `resolve_key` written in
    JavaScript — wrong for exactly the titles the first one exists to get right.

    ADVISORY, AND THE PAGE TREATS IT THAT WAY. An add whose season settles
    somewhere the current month does not draw leaves nothing to point at, and a
    highlight that finds no row is simply not drawn. So this makes no promise
    that the row is on the page; it says which row it would be.
    """
    payload["highlight"] = {"key": str(key), "season": int(season)}
    return payload


async def _rewatch_question(user_id, settings, record, key, season: int, total,
                            data, *, title: str) -> tuple[dict | None, str]:
    """`(what to ask before writing anything, whether they answered "count
    everything" about a season the history says is finished)`.

    ONE IMPLEMENTATION BECAUSE THERE IS ONE QUESTION. A season reaches the roster
    two ways — somebody searches for it, or the history reports a play nothing
    could place and they say yes to the row — and "have you already finished
    this, and does the earlier viewing count" is the same question on both. It
    was asked on the first and not the second, which meant re-watching something
    the tracker had never heard of added it silently at its full episode count:
    the case the question exists for, arrived at by the other door.

    THE TITLE IS RE-READ HERE AND NOT BY THE CALLER, AND THAT PLACEMENT IS THE
    WHOLE POINT OF THE ARGUMENT. This question is asked of STORED plays, and the
    question is about the history as each service holds it NOW — so a caller that
    asks before re-reading can compare a finished season against plays the
    service has since moved, and conclude wrongly. Asking before the read was
    once fixed in the search route and then reproduced EXACTLY in the
    untracked-episode route. Reading inside the question makes the two
    inseparable, so a third caller cannot get the order wrong because there is no
    order to get wrong.

    A FIRST ADD IS THE ONLY ADD THE QUESTION HAS. A season finished years ago is
    by definition not on the list, so every add of one is a first add.

    THIS IS A WRITE BEFORE THE QUESTION AND IT IS ALLOWED. What the callers'
    "write nothing until it is answered" rule protects is the ROSTER ROW and the
    MONTH RECORD — the writes that put a season on the list and let the recompute
    settle it where the answer can no longer reach. A title's plays are neither:
    they name no month, put nothing on any list, and are the services' own.

    IT COSTS ONE READ PER SERVICE: the title's own history where a service has
    one, its ordinary pass made whatever the hour where it does not.

    THE ANSWER IS READ BACK FROM THE HISTORY, NEVER TAKEN FROM THE BODY. A floor
    in the request is the viewer saying "this pass starts here"; the absence of
    one is the other answer, and whether that answer MEANS anything is a fact
    about their plays. A request claiming a season is finished cannot make it so.

    AN ANSWER NAMES WHERE THE RUN BEGINS — `history_from`, the day a pass began,
    today's for a fresh start, or "" for no floor at all — and an answer naming
    none is no answer: the question is asked again rather than read as "count
    everything", which is a choice about whose viewing gets recorded and is not
    made by a body that left a field out.

    WHETHER THE ANSWER FINISHES THE SEASON IS READ BACK FROM THE HISTORY UNDER
    THE FLOOR IT CHOSE: a pass that holds every episode — the first, which counts
    everything, or a later one watched right through — finishes it, and the
    caller files it as completed here; any other floor is a run in progress.

    `(None, "")` FOR ALMOST EVERY ADD, which is the case that must stay cheap: a
    season with no history at all fails the count test on its first comparison.

    AND WHILE A HISTORY IS STILL BEING READ FOR THE FIRST TIME
    (history_passes.FirstReads.holds): nothing is decided from part of one, so
    the season goes onto the list unasked, and the month under way finishes it
    once the read has, if the history says it is whole (lifecycle.advance).
    """
    if (await history_passes.first_reads(settings, user_id)).holds:
        return None, ""
    try:
        await watch_history.refresh_title(settings, user_id, record)
    # Deliberately broad: this is what the question is asked OF, not the add
    # itself. Whatever went wrong — a service refusing, a malformed history row,
    # a database hiccup — the caller can still proceed, and the question is then
    # asked of the history already stored.
    except Exception:
        logger.warning("refresh_title failed for %s", key, exc_info=True)
    tz = watch_history.viewer_tz(settings)
    if not data.get("decided") or "history_from" not in data:
        finished = await _completed_before_add(user_id, key, season, total, tz)
        if finished is None:
            return None, ""
        return {
            "key": str(key), "season": season, "title": title,
            "total": int(total or 0),
            "completed_on": finished.on,
            # WHAT THE VIEWER NEEDS TO SEE TO ANSWER: every run they have made
            # through the season, each one an answer. The question was once a
            # date and nothing else, which meant answering it from memory.
            "passes": finished.passes,
        }, ""
    chosen = await _completed_before_add(user_id, key, season, total, tz,
                                         chosen=_valid_day(data.get("history_from")))
    return None, chosen.on if chosen else ""


async def _file_finished(user_id, month_key: str, record: dict, detail) -> dict:
    """Record a season as FINISHED on the month being looked at.

    THE VIEWER WAS ASKED AND ANSWERED THAT EVERYTHING THEY HAVE WATCHED COUNTS,
    about a season every episode of which has been seen — so it is done, and a
    done season belongs in Completed rather than sitting on the list at 18/18 for
    ever.

    THIS MONTH AND NOT THE MONTH THE HISTORY NAMES, which is the author's
    decision. `lifecycle.finish_if_done` settles onto the month the last play
    dates and REFUSES when that month was never tracked, for a good reason: it is
    reached from an ordinary read of some other month, and settling there would
    conjure an untracked month out of merely looking at one. That refusal is what
    left a season finished in 2023 stuck on the list. A MANUAL ADD IS NOT AN
    ORDINARY READ — somebody is standing on a month saying "this one, now" — so
    nothing is inferred and no month is invented. Filling in a past month
    deliberately is still api_distrakt_add_completed's job, and it still refuses
    to touch the current one.

    NO ROSTER ROW GOES WITH IT. A completed season is not on anybody's list, and
    writing both would draw it twice and leave the roster row for the live pass
    to settle a second time.

    THE TOTAL, NOT THE HISTORY'S COUNT. Getting here means every episode has been
    seen — `_completed_before_add` will not answer otherwise — and a service that
    reports a title finished without itemizing it would otherwise write a
    completed season at 11/13.
    """
    total = int((detail or {}).get("total") or 0)
    return await distrakt_store.add_month_record(user_id, month_key, {
        **record,
        "kind": distrakt_store.RecordKind.COMPLETED,
        "watched": total,
        "total": total,
    })


async def _record_past(user_id, month_key: str, show: dict, detail, settings) -> str:
    """Put one season onto a month that is OVER, as a completion. Returns why it
    could not, or "" when it was filed; the caller closes the month and answers
    once every season it was asked for is filed.

    THE WHOLE OF WHAT ADDING TO A PAST MONTH MEANS, in one place, because two
    routes reach it: the ordinary add when the viewer has navigated back, and the
    add-a-finished-show route the page uses on a month it is drawing read-only.
    Written twice they would drift on the only two decisions there are — what the
    record says and whether the month ends up closed — and drift there is
    invisible until somebody compares two months filled in by different buttons.

    NOTHING IS INFERRED AND NOTHING IS RECOMPUTED. A past month draws completions
    and abandons and nothing else, so the record is a completion; the viewer named
    the month, so it goes on that month; and the season is not put on their list
    as well, because a finished season is not something anybody is part-way
    through and both records would draw it twice. There is no re-watch question
    and no snapshot — see api_distrakt_add for why naming a month that has ended
    is itself the answer that question was asking for.

    THE EPISODE TOTAL MUST BE REAL, so a lookup that could not answer REFUSES
    rather than degrading. A settled record's counts are never recomputed, which
    makes a wrong one wrong for ever: it renders as a part-watched season on a
    month nothing will ever revisit, and reaches the ranker import as a wrong
    episode count.
    """
    total = int((detail or {}).get("total") or 0)
    if not total:
        return (f"No source lists any episodes for season {show['season']}, so it cannot "
                "be recorded as finished.")
    try:
        await distrakt_store.add_month_record(user_id, month_key, {
            **show,
            "kind": distrakt_store.RecordKind.COMPLETED,
            "watched": total,
            "total": total,
        })
    except distrakt_store.UnkeyableRecord as exc:
        return str(exc)
    await arrival.write_missing_premieres(settings, show)
    # THE MONTH IS CLOSED BY THE CALLER, once, after the last season: a
    # hand-filled past month ends up closed like every other past month, so it
    # renders and imports from its own rows with no further provider calls —
    # closed THROUGH ITS OWN VERB (distrakt_store.set_month_closed), because
    # closing is two columns on the month row and a save_month round trip to set
    # them would delete the month's records and re-insert only the ones the doc
    # handed over.
    return ""


def _ticked_seasons(data) -> list[int] | None:
    """The seasons an add names, as numbers, in the order the checklist drew
    them (season_choices.ticked) — or a single `season`, which is how the
    re-watch question's answers and a season that names itself post. None when
    one of them is not a number."""
    raw = season_choices.ticked(data) or ([data["season"]] if "season" in data else [])
    try:
        return [int(value) for value in raw]
    except (TypeError, ValueError):
        return None


def _added_message(title: str, seasons: list[int], *, finished: bool) -> str:
    """What an add says it did: "Added Title S01" or "… S01, S03"."""
    numbers = ", ".join(f"S{season:02d}" for season in seasons)
    return (f"Recorded {title} {numbers} as finished" if finished
            else f"Added {title} {numbers}")


async def _distrakt_post_link(user_id: int, settings, year: int, month: int) -> str | None:
    """The public calendar link this user's announcement post embeds, or None when
    they have nothing publishable — no configured public base URL, or every link
    form switched off. Omitted rather than rendered empty in that case.

    Pinned to the month the post announces, so a post read in September still
    opens on the August it is about."""
    row = await share_links.get_or_create(user_id)
    user = await auth.get_user(user_id)
    return share_links.post_link_with_view(
        row, user["username"] if user else None, settings.public_base_url,
        year=year, month=month,
    )


def _chooser_months(year: int, tracked: set[str]) -> list[dict]:
    """The twelve tiles the chooser draws for `year`: which month each one is, and
    whether it is one the user already has.

    EVERY month is offered, in every year. Opening one costs nothing on its own —
    a month behind the calendar that was never tracked renders empty and
    read-only, and one ahead renders empty with the ⤓ Import control that is the
    only thing that builds it — so there is no month the grid can advertise and
    the month view then refuse to show. The tiles used to be bounded by how far
    ahead the tracker would build, which meant a month the user could legitimately
    ask for was drawn as unavailable.
    """
    return [
        {
            "num": month,
            "name": _calendar.month_name[month],
            "tracked": distrakt_store.month_key(year, month) in tracked,
        }
        for month in range(1, 13)
    ]


@guard.get("/distrakt", AuthLevel.DISTRAKT_APPROVED)
async def distrakt(request: Request):
    """Hidden Discord-tracker page, reached through an easter egg rather than any
    link in the UI.

    WITH NO MONTH IN THE QUERY THIS IS A CHOOSER, and that is the whole point of
    it. Opening a month is expensive — it can pull a month of premieres, sweep
    recent viewing and write a roster's worth of rows — and the page used to
    inherit its month from whichever view the easter egg was triggered on, so
    which month paid that cost was an accident of where somebody happened to be.
    Naming a month is now a deliberate act, exactly as it is on the calendar's own
    landing page (see calendar.routes.home, whose picker shape this follows).
    Nothing here loads or builds a month: the chooser reads which months this user
    already has and renders a grid.

    WITH a month it renders the shell for the requested {year, month}; the page's
    JS then fetches the computed month via /api/distrakt/month (which lazily rolls
    the month over). Month-nav prev/next mirror the main calendar's nav."""
    today = clock.today()
    user = await auth.current_user(request)
    year = route_params.valid_year(request.query_params.get("year"), today.year)
    if not route_params.month_given(request.query_params.get("month")):
        tracked = set(await distrakt_store.list_months(user.user_id))
        return templates.TemplateResponse(request, "distrakt_pick.html", {
            "request": request,
            "year": year,
            "months": _chooser_months(year, tracked),
            "current_month": today.month if year == today.year else None,
            "today_month": today.month,
            "today_year": today.year,
            **chrome.page_context(user),
        })
    month = route_params.valid_month(request.query_params.get("month"), today.month)
    _network_emojis, default_network_emoji = await distrakt_store.get_emoji_prefs(user.user_id)
    settings = await viewer.settings_for_user(user.user_id)
    context = {
        "request": request,
        "year": year,
        "month": month,
        "nav": route_params.adjacent_months(year, month),
        # WHICH MONTH EVERY CONTROL ON THIS PAGE ACTS ON, spelled once. It rides
        # in each address rather than in a body, because it is a REFERENCE the
        # server resolves and not data the browser is handing over — the shape
        # templates/_add_all.html gives the calendar's own month action.
        "month_query": f"?year={year}&month={month}",
        # For the announcement post's "which calendar view does the embedded link
        # open on" selector; the same list the calendar's endpoint picker uses.
        "endpoints": endpoint_choices(),
        **chrome.page_context(user),
        # This user's OWN default emoji, for the settings dialog's field — it
        # renders into their Discord posts and nobody else's. A network's own code
        # is drawn on its rows, with the month.
        "default_network_emoji": default_network_emoji,
        # The rest of that dialog: the orders and the retired list, as stored.
        "settings_panel": await tracker_settings.load(user.user_id, settings),
        "restore_ack": RESTORE_ACK,
        # Which share-link forms would actually resolve, so the selector offers
        # only the ones that produce a working link.
        "post_link": await _post_link_choices(user.user_id),
        # The header's list switches, one per service this viewer could write
        # the tracker's shows to (watchlist_writes.switches).
        "watchlists": await watchlist_writes.switches(user.user_id, settings),
        **_modal_context(settings, year, month),
    }
    return templates.TemplateResponse(request, "distrakt.html", context)


def _empty_month_payload(month_key: str, emojis: dict, default_emoji: str,
                         standing: distrakt_store.MonthStanding,
                         readonly: bool = False, link_url: str | None = None,
                         empty_note: str = "") -> dict:
    """Headers-only render for a month with no roster + no Trakt call: an
    unconfigured/uninitialized month (readonly=False) or a never-tracked past
    month reached by navigating backward (readonly=True). The tracker only
    ever rolls a month's snapshot forward, never backfills one after the fact,
    so an old month nobody was tracking at the time stays permanently empty
    and read-only rather than retroactively populating from Trakt.

    `empty_note` replaces the page's generic "nothing here yet" line. An empty
    month is not self-explanatory — the same blank list means "waiting for you to
    ask", "the calendar isn't there yet" and "nobody was tracking that far back" —
    so when the reason is known it is said, in the sentence the state owns."""
    return {
        "ok": True, "month": month_key, "closed": False, "readonly": readonly, "shows": [],
        "movies": [],
        "empty_note": empty_note,
        **_posts(discord_fmt.PostInputs([], [], [], None, standing, link_url),
                 emojis, default_emoji),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _posts(inputs: discord_fmt.PostInputs, emojis: dict, default_emoji: str) -> dict:
    """A payload's two posts, and what they were rendered from.

    THE INPUTS TRAVEL WITH THE PAYLOAD so `_month_answer` can keep them for the
    month (post_memo) whichever of the four shapes built it: an emoji code
    saved on a row renders both posts again from them with the new map, rather
    than working the whole month out again to change one line's emoji.
    """
    post1, post2 = discord_fmt.render_posts(inputs, emojis, default_emoji)
    return {"post1": post1, "post2": post2, "post_inputs": inputs}


def _untracked(show: Mapping, tracked_by: Sequence[str] | None,
               marks_offered: bool = False) -> bool:
    """Whether NO source this viewer's tracker reads can ever hold the title — so
    no viewing of it will ever be counted, and the row says so.

    A TITLE CAN BE ADDED THAT NO TRACKING SERVICE LISTS: the search finds it in
    a catalogue that keeps no watch history (TMDB), and the lookups by shared id
    that teach a new row its Trakt and Simkl ids (metadata.ensure) found it
    at neither. The add is allowed — the season is real and the viewer asked for
    it — but a row that silently stays at zero reads as "not watched yet". The
    answer is read off the row's own ids, so a later lookup that finds the title
    (arrival.ask_for_missing_ids, once a day) clears the mark with no step of its
    own.

    A HISTORY THE VIEWER CAN ADD TO HOLDS EVERY TITLE — decided by whether they
    can add to it, never by its name. The app's own history files a play under
    the title's own key, so it can hold any title; but only where the viewer is
    offered marks (`marks_offered`, marks.offered, asked once a page). A viewer
    with a linked service and leftover marks from before they linked it counts
    those marks and can make no more, so for a title their service has no id
    for, nothing can ever fill the row — and the row says so. Otherwise a row is
    judged by the ids of the services that are read from."""
    if tracked_by is None:
        return False
    services = [source for source in tracked_by
                if providers.history_source(source).declared.has_remote_pass]
    if marks_offered and len(services) < len(tracked_by):
        return False
    if not services:
        return False
    ids = show.get("ids") or {}
    return not any(ids.get(str(source)) not in (None, "") for source in services)


# The buckets the viewer's own list draws in — what a row's "watched the next
# one" is offered on; a premiere not begun has nothing to watch yet, and a
# settled row nothing left.
_LISTED_BUCKETS = frozenset({distrakt_store.Bucket.KEEPUP, distrakt_store.Bucket.CLEANUP})


def _with_season_facts(shape: lifecycle.MonthShape,
                       facts: Mapping[tuple[str, int], Mapping]) -> lifecycle.MonthShape:
    """`shape` with every premiere's and every listed season's facts laid on —
    total, cadence, premiere and finale, whether it has started and finished
    airing — from ONE mapping (live.month_facts: this load's answer where it has
    one, the title store's otherwise, NOT KNOWN where neither says).

    THE ONE OVERLAY, FOR EVERY STANDING. A record keeps no copy of a season's
    facts (store.SEASON_FACTS): what a month premiered is the month's, and what
    those seasons turned out to be is the show's, followed for ever — so a closed
    month's first notice, re-drawn a year on, prints what is known about each
    premiere now. The page's rows and the first notice both read the shape this
    returns, which is why the overlay is laid on the shape and not on the rows
    alone: the notice announces premieres the page leaves out.

    A PREMIERE'S TOTAL IS THE STORE'S, NEVER ITS RECORD'S. The record's `total`
    is what it was imported with, and nothing writes it again; drawn beside the
    store's dates it would be a count from one moment and a schedule from
    another. A premiere nothing knows draws none ("x/0") until it is described.
    A LISTED season's total is its record's where nothing knows the season: the
    list writes it on every load that does (lifecycle.follow), so it is the last
    count read, which is what the row's note says.

    SETTLED RECORDS ARE LEFT AS THEY ARE: a verdict is drawn with the counts it
    was reached on and no dates."""
    def premiere(rec: dict) -> dict:
        return {**rec, "total": 0, **facts.get(live.live_key(rec), live.NOT_KNOWN)}

    def listed(rec: dict) -> dict:
        return {**rec, **facts.get(live.live_key(rec), live.NOT_KNOWN)}

    return shape._replace(
        series_premieres=[premiere(rec) for rec in shape.series_premieres],
        season_premieres=[premiere(rec) for rec in shape.season_premieres],
        listed=[listed(rec) for rec in shape.listed])


def _rows_for(shape: lifecycle.MonthShape,
              standing: distrakt_store.MonthStanding,
              tracked_by: Sequence[str] | None = None, *,
              marks_offered: bool = False,
              next_up: Mapping[tuple[str, int], int] | None = None) -> list[dict]:
    """The rows the page's list draws from, in this month's standing — from a
    shape whose seasons' facts are already laid on (`_with_season_facts`).

    `tracked_by` names the services whose watch history this viewer's tracker
    reads (watch_history.history_sources), for a month still being kept; a row
    holding an id for none of them is marked `untracked` — see
    `_untracked`. None for a frozen month, which reads no service.
    `marks_offered` is marks.offered's answer for the viewer, asked once for the
    page and handed to every row. `next_up` is the episode each listed row's
    "watched the next one" marks, by (key, season) — only where marks are offered
    on the month under way; a row it does not name draws no such control.

    THREE COLLECTIONS, JOINED HERE AND NOWHERE EARLIER. What began in the month,
    what the month settled, and what the viewer has in hand are separate all the
    way through the layer below this one, because the first notice answers only
    the first of those questions and joining them earlier is how one filtered list
    came to be shared between readers who wanted different things from it.

    THIS IS THE PAGE'S OWN LIST, NOT A SHARED ONE. The second notice reads from
    it too (routes.py hands it the very same rows), but it decides what to keep
    from them through its own half of discord_fmt.READER_BUCKETS rather than
    through the filtering this function already did — the page and the second
    notice legitimately disagree about premieres, and the one declaration in
    READER_BUCKETS is what lets them without a second table restating it.

    A PREMIERE THAT HAS BEGUN AIRING AND IS ON THE VIEWER'S LIST IS NOT LISTED
    HERE, since showing both copies would put the same season on the page twice
    under two different headings. Its premiere record is untouched and still
    carries the month's announcement — that is what the first notice reads. One
    the list does not hold is drawn as the premiere, or nothing would.

    NOR IS ONE THE MONTH HAS ALREADY SETTLED. A season that premiered and was
    settled in the same month genuinely holds TWO records on it — the
    announcement and the verdict — and that is the shape working as intended
    rather than a duplicate. But they are two statements about the same season
    made at different times, and the verdict is the later one: a title turned away
    before it ever aired was showing up on the page both as something still to
    come and as something given up on. Only the page is filtered this way. The
    first notice announces what began in the month whatever became of it since,
    which is a different question and is answered from the premiere records
    directly.

    Which buckets the page may present at all is discord_fmt.READER_BUCKETS,
    read rather than restated: a month that is over settled its verdicts and has
    no work in hand to report, and one that has not begun has nothing but its
    premieres.
    """
    allowed = discord_fmt.READER_BUCKETS[standing].page
    decided = {(s["key"], int(s["season"])) for s in shape.settled}
    # ON THE LIST, CHECKED RATHER THAN ASSUMED. A premiere that has begun airing
    # is left out because the list shows it, so it is left out only when the list
    # does. And one that IS drawn is drawn as what it was filed as — New or
    # Returning, its record's kind — not as the Keepup or Cleanup its airing
    # would make a listed season, because a month ahead shows only its premieres.
    # Measured: a premiere filed on the month ahead whose describing service says
    # it has already aired (Gnomes: Simkl's calendar dates S01E01 7 October,
    # Trakt 7 September) was drawn nowhere — only the first notice named it, and
    # it could not be removed.
    # A premiere NOTHING KNOWS the facts of right now is left out on the same
    # terms: the list holding it is the evidence it began, and its flag being
    # None says nothing against that.
    held = {(s["key"], int(s["season"])) for s in shape.listed}
    announced = [{**s, "bucket": distrakt_store.bucket_of_kind(s["kind"])}
                 for s in shape.premieres()
                 if (s["key"], int(s["season"])) not in decided
                 and not ((s.get("started_airing") or not discord_fmt.season_known(s))
                          and (s["key"], int(s["season"])) in held)]
    rows = []
    for show in (*announced, *shape.listed, *shape.settled):
        if show["bucket"] not in allowed:
            continue
        # A FINISHED SEASON THE TRACKER COULD NOT FILE (lifecycle.finish_of, the
        # decision `advance` made and left on the row as `unfiled`): its row says
        # why, and offers taking it off the list and — for a month that is over —
        # filling that month in. Only a listed row: nothing else is waiting.
        unfiled = show.get("unfiled") if show["bucket"] in _LISTED_BUCKETS else None
        show = {**show,
                "unfiled_said": lifecycle.unfiled_sentence(unfiled) if unfiled else "",
                "unfiled_fills": bool(unfiled and unfiled.month and distrakt_store.month_standing(
                    unfiled.month) is distrakt_store.MonthStanding.PAST)}
        # The stored flag under the name the browser draws the marker from, and
        # the counts string the row draws — which a live show already carries and
        # a row read straight out of storage does not. Built here rather than in
        # the browser because a frozen month keeps what each service said and has
        # to be able to render that disagreement years later, from the same rule
        # that wrote it (app/distrakt/counts.py).
        per_source = show.get("watched_by_source") or show.get("watched")
        if "count_label" not in show:
            # The row's one number, which a live show already carries
            # (live._apply_counts) and a stored one is given here from the same
            # rule.
            row_count = counts.row_count(per_source, show.get("total"), live.source_order())
            show = {**show, "count_label": row_count.label, "count_split": row_count.split}
        rows.append({**show, "returned": bool(show.get("came_back")),
                     "untracked": _untracked(show, tracked_by, marks_offered),
                     "next_episode": (next_up or {}).get((str(show["key"]), int(show["season"])))
                     if show["bucket"] in _LISTED_BUCKETS else None,
                     "counts": show.get("counts") or counts.counts_label(
                         per_source, show.get("total"), live.source_labels(),
                         live.source_order()),
                     # THE SAME BREAKDOWN IN FULL, for the row's tooltip — a peek
                     # at what this month actually recorded, which is the most
                     # useful thing a frozen row can offer.
                     #
                     # WITH NO FRESHNESS AND NO DATES, deliberately. Nothing was
                     # asked this pass, so "not asked" would be true of every
                     # service and would say nothing; and the dates live on the
                     # watch state, which a frozen month deliberately does not
                     # consult — it renders what it froze.
                     "counts_detail": show.get("counts_detail") or counts.counts_detail(
                         per_source, show.get("total"), live.source_labels(),
                         live.source_order())})
    return rows


async def _stale_month_payload(user_id: int, month_key: str, emojis: dict, default_emoji: str,
                               link_url: str | None, rate_limited: bool,
                               standing: distrakt_store.MonthStanding,
                               settings,
                               reads: history_passes.FirstReads | None = None) -> dict:
    """Render a month WITHOUT any provider call, from whatever is last persisted —
    the top-level fallback when a shared refresh prerequisite hit a rate limit or
    was unreachable. Stored records carry each show's last-known counts, and the
    title store each season's facts (live.month_facts, asking nobody), so this
    projects them offline, attaching a visible notice so stale-but-real beats a
    false 0/0 or a 500. `rate_limited` only chooses the notice wording; both
    cases degrade identically and return HTTP 200.

    AND THE MONTH HELD WHILE A HISTORY IS STILL BEING READ FOR THE FIRST TIME
    (`reads`, history_passes.FirstReads.holds): nothing is decided from a history
    one of whose services has not been read, so the month is drawn exactly as it
    stood, saying why — with the read's own progress beside it while one runs
    (`history_reading`, which asks for itself every two seconds and fetches the
    month again once the read has ended), or that it could not finish.

    THE VIEWER'S OWN LIST IS RENDERED TOO, and it used to be left out. The stated
    reason was that every row on it would need the season lookup that had just
    failed — true, and it does not follow that the rows cannot be drawn: each one
    carries its own last-known counts, and the store its season's facts
    (live.stored_shows), which is what the degraded LIVE path draws for a single
    failed title. What
    the old shape produced instead was a page whose whole list vanished on a
    refresh and came back on a reload, which reads as data loss rather than as a
    service being briefly unreachable.

    ONLY FOR THE MONTH UNDER WAY, the same rule the live path follows: what
    somebody is keeping up with belongs to no month, so a month that is over or
    has not begun has no list to show.

    THE FILMS WATCHED IN THE MONTH ARE RENDERED TOO, for the same reason. A month
    that has frozen carries them in its own snapshot; one that has not keeps them
    only in the stored watch state, which is what the live path reads them from
    (watch_history.movies_in_range) — so they are read from there, with no call,
    rather than from a snapshot that does not exist yet. Taking them from the
    snapshot alone emptied the month's Films on every refresh a service could not
    answer, and filled it again on the next one that could.
    """
    doc = await distrakt_store.load_month(user_id, month_key)
    movies = (doc or {}).get("movies")
    if movies is None:
        movies = await watch_history.films_in_month(user_id, month_key,
                                                    watch_history.viewer_tz(settings))
    listed = (await distrakt_store.user_records(user_id)
              if standing is distrakt_store.MonthStanding.CURRENT else [])
    records = distrakt_store.frozen_shows(doc) if doc else []
    order = await live.totals_order(user_id)
    facts = await live.month_facts(
        settings, [*lifecycle.shape_of(records).premieres(), *listed], order=order)
    labels = live.source_labels()
    held = reads is not None and reads.holds
    shape = _with_season_facts(
        lifecycle.shape_of(records, live.stored_shows(
            listed, settings, order=order, facts=facts,
            note=_first_read_note(reads, labels) if held else "")),
        facts)
    trackers = [str(source) for source in await watch_history.history_sources(settings, user_id)]
    shows = _rows_for(shape, standing, trackers,
                      marks_offered=await marks.offered(user_id))
    # EVERY SERVICE THE TRACKER READS IS NAMED, because this page is only drawn
    # when none of them answered — naming Trakt alone told a Simkl account the
    # wrong thing. A SERVICE, NOT THE APP'S OWN HISTORY: what the viewer marked
    # here is read from this app's own storage and cannot go quiet, so only a
    # source read from somewhere (`has_remote_pass`) can be the one that did.
    named = [labels.get(source, source) for source in trackers
             if providers.history_source(source).declared.has_remote_pass]
    services = live.and_list(named) or "The services this tracker reads"
    if held:
        notice = _first_read_notice(reads, labels)
    elif rate_limited:
        notice = (f"{services} {'is' if len(named) == 1 else 'are'} rate-limiting us right "
                  "now — showing last-known totals. Refresh again in a moment.")
    else:
        notice = (f"Couldn't reach {services} just now — showing last-known totals. "
                  "Try refreshing again shortly.")
    return {
        "ok": True,
        "month": month_key,
        "closed": bool(doc and doc.get("closed")),
        "readonly": False,
        "shows": shows,
        # The films watched that month travel WITH the month, not just inside the
        # POST 2 text: they were being recorded, counted and imported while never
        # appearing anywhere on the page, which reads as them not being there.
        "movies": movies or [],
        # The first notice gets the month's PREMIERE records and nothing else: it
        # announces what began in the month, which is true of a month in any
        # standing and whatever each of those titles has since become.
        **_posts(discord_fmt.PostInputs(shape.series_premieres, shape.season_premieres,
                                        shows, movies, standing, link_url),
                 emojis, default_emoji),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        # Reports the ACTUAL cause: True only when Trakt rate-limited us, False when
        # it was simply unreachable. The client shows the banner off `notice`
        # (present only on this degraded payload), not off this flag, so both cases
        # still surface — this stays accurate metadata rather than a banner trigger.
        "rate_limited": rate_limited,
        "notice": notice,
        # A FIRST READ STILL RUNNING draws its progress beside the month, and the
        # month fetches itself again once it has ended (_distrakt_month.html).
        "history_reading": bool(reads is not None and reads.reading),
    }


def _first_read_notice(reads: history_passes.FirstReads, labels: Mapping[str, str]) -> str:
    """What a month held for a first read says: which services are still being
    read, or which could not finish — the month as it stood until they are."""
    if reads.reading:
        names = live.and_list([labels.get(source, source) for source in reads.reading])
        return (f"Reading your history from {names} for the first time — this month is "
                "shown as it stood until that's done.")
    names = live.and_list([labels.get(source, source) for source in reads.failed])
    return (f"Couldn't finish reading your history from {names} yet — this month is shown "
            "as it stood; trying again in a few minutes.")


def _first_read_note(reads: history_passes.FirstReads, labels: Mapping[str, str]) -> str:
    """The same reason, as one held row's own tooltip says it."""
    names = live.and_list([labels.get(source, source) for source in reads.owed])
    state = ("is being read for the first time" if reads.reading
             else "hasn't been read in full yet")
    return (f"Your history from {names} {state} — these are the last counts recorded, and "
            "nothing is decided from them until it has been.")


def _owed_source(found: metadata_panel.SeasonSummary | None) -> str | None:
    """The service a season's store walk is still waiting for (the summary's
    `owed`), or None — a season some service answers for, or one not read."""
    return str(found.owed.source) if found is not None and found.owed is not None else None


def _closed_month_payload(doc: dict, month_key: str, emojis: dict, default_emoji: str,
                          link_url: str | None,
                          standing: distrakt_store.MonthStanding,
                          facts: Mapping[tuple[str, int], Mapping]) -> dict:
    """A frozen past month, rendered straight from its own records with NO
    provider call and no write: a pure projection of the records and `facts`,
    what the title store says now about each premiere's season (the caller
    reads them, live.store_summaries).

    WHAT THE MONTH FROZE IS ITS MEMBERSHIP — which seasons it premiered,
    completed or gave up on, and the counts a verdict was reached on — and that
    is drawn as recorded: recomputing it against today's watch history would
    rewrite history every time it was opened. What a premiere's season turned
    out to be is the show's, and is drawn as known today."""
    shape = _with_season_facts(lifecycle.shape_of(distrakt_store.frozen_shows(doc)), facts)
    shows = _rows_for(shape, standing)
    return {
        "ok": True, "month": month_key, "closed": True, "readonly": False, "shows": shows,
        "movies": doc.get("movies") or [],
        # A closed month's announcement is still every premiere it had, whatever
        # each one has since become.
        **_posts(discord_fmt.PostInputs(shape.series_premieres, shape.season_premieres,
                                        shows, doc.get("movies"), standing, link_url),
                 emojis, default_emoji),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


async def _sync_watch_history(settings, user_id: int, records: list[dict],
                              month_key: str, force_fresh: bool,
                              today: date) -> tuple[dict, dict, dict, list[dict], list, list[str]]:
    """Bring this user's incremental watch-history cache up to date ONCE, and take
    the four answers the month needs out of it: how much of each season they have
    watched, when each season was finished, which films they watched in the month,
    and which episode plays the pull actually reported.

    THE STATE ITSELF COMES BACK BESIDE THEM, because one reader asks a question the
    four cannot answer. A settled verdict names a season nothing on the page is
    asking about any more, and watched_map is deliberately bounded to the seasons
    that ARE being asked about — so "what does each service say about that season
    now" has to be put to the state directly (watch_history.season_counts). It is
    the same object all four were derived from, already in memory, so handing it
    back costs nothing and re-reading it would be a second load of the same rows.

    One read for all four because they all read the same history. `force_fresh`
    is the viewer's Refresh: a pass owed whatever the hour — a routine load waits
    only for a pass its hour has made due.

    THE PLAYS ARE THE ONE ANSWER THAT IS USUALLY EMPTY, and that is what makes the
    reconciliation they drive free: they are only the plays a pass wrote as news
    and the tracker has not acted on yet, so an ordinary load reconciles nothing
    and writes nothing.
    """
    # THE STORED HISTORY'S PASS FIRST, waited for when one is owed (an hour since
    # the last, or Refresh pressed) so what is drawn is current; a first read of a
    # source runs behind the page and is never waited for (history_passes says
    # why). Joins a pass a page load already started rather than making another.
    with span("payload.watch_history_sync", roster=len(records), force=force_fresh) as sp:
        mstart, mend = watch_history.month_bounds(month_key)
        # THE MONTH'S SETTLED RECORDS ARE READ TOO, though nothing recomputes
        # them: whether each verdict is still backed is asked of the state
        # (season_counts, below the live pass), and a title the state was not
        # asked about answers nothing.
        state = await watch_history.current_state(
            settings, user_id, records, force=force_fresh, films_between=(mstart, mend),
            also=await distrakt_store.month_records(user_id, month_key))
        # THE PLAYS NOTHING HAS ACTED ON YET, every title's — a play of a season
        # the tracker has never heard of is exactly the one to ask about — keyed
        # by this roster's own ids where one holds the playing service's own id.
        state["fresh"] = await watch_history.fresh_plays(user_id,
                                                         watch_history.wanted(records))
        watched_lookup = watch_history.watched_map(state)
        # When each season was finished, for the "Completed means completed THIS
        # month" rule compute_live_shows applies.
        completed_lookup = watch_history.season_completed_map(
            state, watch_history.viewer_tz(settings))
        # PER SERVICE, beside the one above and answering a different question:
        # that one is "when was this season finished", which has one answer; this
        # is "what does each service say", which is what a tooltip naming
        # services needs. See watch_history.season_dates_by_source.
        dates_lookup = watch_history.season_dates_by_source(
            state, watch_history.viewer_tz(settings))
        movies = watch_history.movies_in_range(
            state, mstart, mend, watch_history.viewer_tz(settings))
        plays = watch_history.episode_plays(state)
        # Which sources this pass could not read, so the page can say a number is
        # one service's alone rather than presenting it as what everybody agrees.
        unreadable = watch_history.unreadable_sources(state)
        sp.set(watched_keys=len(watched_lookup), movies=len(movies), plays=len(plays))
    return (state, watched_lookup, completed_lookup, dates_lookup, movies, plays,
            unreadable)


def _season_lookup(settings, order=None) -> lifecycle.SeasonLookup:
    """How a reopening asks what a season looks like NOW, as a callable the
    lifecycle can use without knowing a provider exists.

    Handed in rather than reached for, because the transitions are otherwise
    derived from facts already in hand and this is the single exception — see
    lifecycle.SeasonLookup. It is paid once per season that reopened, never once
    per episode seen.

    A record no source can be asked about, or a lookup that fails, answers {}:
    the season still comes back onto the viewer's list, on the counts the
    withdrawn verdict had, and the next load re-derives them anyway. Failing the
    whole month over a season that grew would be the worse trade.

    ASKED OF WHOEVER THE RECORD'S OWN IDS NAME, through `live.season_detail`,
    rather than of Trakt off a bare `ids["trakt"]`. "How long is this season" is
    one question with one answer and one place that decides who answers it — a
    premiere correction that only ever asked Trakt simply never happened on an
    instance reading its catalogue from somewhere else. `order` is the viewer's
    own (live.totals_order): the lookup asks the catalogues in the order they want.
    """
    async def look_up(record: dict, season: int) -> dict:
        rec = {**record, "season": season}
        # THE EMPTY ANSWER IS CHECKED FOR RATHER THAN FETCHED. `season_detail`
        # answers a zeroed season when nobody can be asked, which is right for a
        # caller that has nothing else to draw; here it would overwrite a real
        # withdrawn verdict's counts with zeros, and {} is what says "keep them".
        if live.detail_source(rec, settings, order) is None:
            return {}
        try:
            return await live.season_detail(settings, rec, order=order)
        except SourceUnavailable:
            return {}
    return look_up


def _unknown_episode_rows(plays) -> list[dict]:
    """The plays that matched no record anywhere, in the flat shape the page
    reads: the title and the episode the history event named, and the identity to
    address them by. Nothing is looked up to build these — see
    lifecycle.reconcile_history for why that is the whole point of them.

    The service ids ride along because saying yes to one of these rows means
    LOOKING THE SEASON UP, and a lookup needs the id of the service being asked.
    The plays themselves live only as long as the request that produced them, so
    by the time the answer comes back there is nothing left here to read them
    off — the row has to carry them or the answer cannot be acted on without
    fetching a whole history again to find them a second time.
    """
    return [{"key": str(play.key), "season": play.season, "number": play.number,
             "title": play.title, "ids": dict(play.ids or {})} for play in plays]


def _month_label(month_key: str) -> str:
    """"2026-02" as "February 2026", for a sentence."""
    year, month = (int(part) for part in str(month_key).split("-")[:2])
    return f"{_calendar.month_name[month]} {year}"


def _rewatch_rows(offers, state: dict, tz) -> dict[str, list[dict]]:
    """The re-watch offers in the flat shape the page's question row reads, under
    the payload field each kind is drawn from.

    THE SENTENCE NAMES EVERY EPISODE WATCHED AGAIN SINCE THE PLAY THAT RAISED IT,
    not only that one. One offer per season is the whole point — four episodes
    watched in an evening are one question — so the row says it covers four,
    read from the watch state already in hand rather than stored beside the
    question as a second copy of the viewing.

    NO IDS TRAVEL, like the unbacked verdict's row: the answer acts on a record
    that exists, and a caller handing its own in could only aim it elsewhere.
    """
    rows: dict[str, list[dict]] = {"rewatch_offers": [], "finale_offers": []}
    for offer in offers:
        play = offer.play
        day = watch_history.local_day(play.watched_at, tz)
        finished = _month_label(offer.month)
        if offer.finale:
            note = (f"finished in {finished}, and you watched its finale again on "
                    f"{watch_history.day_label(day)}. Record it as completed in "
                    f"{_month_label(day[:7])} too?")
        else:
            since = watch_history.episodes_watched_since(
                state, play.key, play.season, day, tz) or [play.number]
            watched = (f"E{since[0]:02d} again on {watch_history.day_label(day)}"
                       if len(since) == 1 else
                       f"{len(since)} episodes of it again since "
                       f"{watch_history.day_label(day)}")
            note = (f"finished in {finished}, and you've watched {watched}. "
                    f"Start a re-watch from that day?")
        rows["finale_offers" if offer.finale else "rewatch_offers"].append({
            "key": str(play.key), "season": int(play.season),
            "title": play.title, "note": note})
    return rows


def _unbacked_note(question: lifecycle.UnbackedVerdict) -> str:
    """The sentence a settled row nothing stands behind any more is offered with.

    IT SAYS BOTH NUMBERS, not just that something changed. "This no longer adds
    up" leaves the viewer to open the row, remember what it used to say and work
    out which service moved; the whole cost of the question is theirs to pay
    otherwise. Both sides are written through counts.counts_label — the same
    function the row itself is drawn with — so the two can never disagree about
    how a per-service reading is spelled.

    TWO SENTENCES, BECAUSE THERE ARE TWO REASONS AND THEY ARE NOT THE SAME NEWS.
    A RETRACTION is a service changing its mind: it said you had finished this and
    now says you have not, and the viewer may well want to know which one. A
    DECIDER CHANGE is nobody changing their mind at all — the verdict stands
    exactly as the service that made it left it, and what moved is which service
    this account counts first. Telling somebody "Trakt no longer reports finishing
    this" when Trakt never reported it in the first place would be a plain
    falsehood, which is why the shape is chosen here rather than the two being
    forced into one wording.

    Written here for the reason MONTH_AWAITS_IMPORT is: it is a sentence this page
    says about its own state, and the page's states are this module's.
    """
    labels, order = live.source_labels(), live.source_order()
    total = question.record.get("total")
    if question.decider and not question.sources:
        was = counts.counts_label(question.record.get("watched_by_source") or {},
                                  total, labels, order)
        now = counts.counts_label(question.now, total, labels, order)
        return (f"{labels.get(question.decider, question.decider)} is the service "
                f"you count first now, and it does not report this finished. "
                f"{question.month} recorded it as {was}, and it now reads {now}.")
    # Named in the registry's declared order, which is the order every other
    # per-service reading on the page is written in (counts.counts_label takes the
    # same one). The rule that produced them answers alphabetically because a set
    # has to be ordered somehow; that is not an order anybody chose.
    withdrew = ([name for name in order if name in question.sources]
                + [name for name in question.sources if name not in order])
    named = " and ".join(labels.get(name, name) for name in withdrew)
    verb = "no longer reports" if len(question.sources) == 1 else "no longer report"
    was = counts.counts_label(question.record.get("watched_by_source") or {},
                              total, labels, order)
    now = counts.counts_label(question.now, total, labels, order)
    return (f"{named} {verb} finishing this. "
            f"{question.month} recorded it as {was}, and it now reads {now}.")


def _unbacked_rows(questions: list[lifecycle.UnbackedVerdict]) -> list[dict]:
    """The settled verdicts nothing backs any more, in the flat shape the page's
    question row reads.

    NO IDS TRAVEL, unlike an unmatched play's row, and the difference is that this
    question is about a record that EXISTS. Saying yes re-derives a season the
    tracker is already holding, so the ids it needs to look one up are on the
    stored record where they have always been; a caller handing its own in could
    only point the answer at a different title.
    """
    return [{"key": question.record["key"], "season": int(question.record["season"]),
             "title": question.record.get("title") or "",
             "note": _unbacked_note(question)} for question in questions]


async def _live_month_payload(user_id: int, doc: dict, month_key: str, settings,
                              emojis: dict, default_emoji: str, link_url: str | None,
                              force_fresh: bool, today: date) -> tuple[dict, int]:
    """Compute an OPEN month against Trakt: read what the month announced and what
    the viewer has in hand, let the season's life move on where the facts say it
    has, and render the page's rows and the two notices.

    TWO DIFFERENT KINDS OF FACT COME OUT OF THIS, and they are read from two
    different places because they are two different things. The MONTH's — what
    premiered in it, what it settled, what films were watched during it — are its
    own records. The VIEWER's — what they are keeping up with and what they are
    behind on — belong to no month at all and are their own list, which only the
    month actually in progress shows: a month that is over settled its verdicts,
    and one that has not begun has nothing in hand yet.

    Everything here may reach Trakt, and the caller is what turns a failure into
    the stale-but-real fallback — this function does not degrade, so that decision
    lives in exactly one place.
    """
    standing = distrakt_store.month_standing(month_key, today)
    # NOTHING IS IMPORTED BY LOOKING. A month that has not begun is populated when
    # somebody ASKS — the Import control, which is also the only thing that builds
    # such a month in the first place (see rollover.can_initialize, which says the
    # ask is the safeguard). This load used to re-import a preview month's
    # premieres on every visit, on the reasoning that a preview should track the
    # calendar; what that meant in practice is that the calendar's list for a month
    # goes on growing right up to the 1st, so opening next month filed everything
    # the calendar had learned since the last look — 85 titles in one visit on the
    # instance this was found on, none of them chosen. Reading a month must not
    # decide what is in it.
    #
    # AND A TURN-AWAY ON THE CALENDAR NO LONGER REACHES A MONTH THAT EXISTS. It is
    # read where premieres are IMPORTED — app/distrakt/calendar_import.py's
    # premiere_records skips a marked title, so one is never offered — and
    # nowhere else. A record already on a month is the tracker's, and ending its run is
    # what the row's own ✕ and Abandon are for.
    premieres = await distrakt_store.month_records(
        user_id, month_key, distrakt_store.PREMIERE_KINDS)
    under_way = standing is distrakt_store.MonthStanding.CURRENT
    listed = await distrakt_store.user_records(user_id) if under_way else []
    # One live pass over both, because they share every read: the watch state is
    # read for the whole set, and splitting them would fetch each season twice
    # and read the history twice for no gain. The
    # month's SETTLED records are deliberately not in it — a verdict carries the
    # counts it was reached on, and re-deriving them from today's history would let
    # a rewatch months later rewrite what a month recorded.
    everything = premieres + listed
    # WHETHER ANY SOURCE CAN BE ASKED AT ALL, rather than whether one named
    # service is configured. An account signed in with Simkl alone has a perfectly
    # readable history and used to be refused here for not having Trakt.
    sources = await watch_history.history_sources(settings, user_id)
    if everything and not sources:
        return {"ok": False, "error": "Not configured"}, 400

    # Two INDEPENDENT freshness knobs (they were wrongly coupled, which made every
    # stale load re-read the whole watch history):
    #   season_fresh -> bypass the 24h season cache for `y`. Only on explicit
    #                   Refresh; routine loads let the 24h TTL refresh `y` daily.
    #   force        -> a history pass owed whatever the hour. ONLY on explicit
    #                   Refresh; normal loads wait only for a pass that is due.
    season_fresh = force_fresh

    state: dict = {}
    watched_lookup: dict = {}
    completed_lookup: dict = {}
    dates_lookup: dict = {}
    movies: list[dict] = []
    questions = lifecycle.HistoryQuestions([], [], [])
    unreadable: list[str] = []
    if sources:
        (state, watched_lookup, completed_lookup, dates_lookup, movies, plays,
         unreadable) = await _sync_watch_history(
            settings, user_id, everything, month_key, force_fresh, today)
        # NOTHING IS DECIDED FROM A HISTORY STILL BEING READ FOR THE FIRST TIME
        # (history_passes.FirstReads.holds): no finish, no question, no verdict
        # questioned — the month is drawn as it stood, and says why.
        reads = watch_history.first_reads(state)
        if reads.holds:
            return await _stale_month_payload(
                user_id, month_key, emojis, default_emoji, link_url, rate_limited=False,
                standing=standing, settings=settings, reads=reads), 200
        # A FIRST READ THAT FAILED, with another service read: the month is
        # decided without it, and names it beside every other service that could
        # not be read this time.
        unreadable = [*unreadable, *(source for source in reads.failed
                                     if source not in unreadable)]
        if under_way:
            # The history has moved, so what it reported is folded back into the
            # records: a season the viewer had finished and has now watched more
            # of comes back onto their list, and anything it could not place
            # anywhere is handed on to be asked about. Only on the month under
            # way — a season coming back is a statement about what the viewer has
            # in hand, and only that month has a list to put it on.
            #
            # ASKED EVEN WHEN NOTHING NEW ARRIVED, which is the difference between
            # a question that survives and one that does not. A play is news
            # once — acted on, it is no longer fresh — so a payload built after
            # that (a reload, or the rebuild every answer route ends with) finds
            # no plays and therefore no new questions. `standing_questions` reads
            # what is still outstanding from the store; `reconcile_history` is
            # what puts it there, and clears the plays it acted on in the same
            # transaction, so a failure before then raises them again.
            fresh = state.get("fresh")
            if plays:
                questions = await lifecycle.reconcile_history(
                    user_id, plays, month=month_key, look_up=_season_lookup(settings, await live.totals_order(user_id)),
                    tz=watch_history.viewer_tz(settings), settle=fresh)
            else:
                if fresh is not None and fresh.rowids:
                    # Only films, or plays still waiting for their season: the
                    # films raise nothing and are acted on.
                    await db.transaction(lambda conn: watch_history.settle_fresh(conn, fresh))
                questions = await lifecycle.standing_questions(
                    user_id, month=month_key, tz=watch_history.viewer_tz(settings))
            # The viewer's list was read BEFORE the history was pulled, so a
            # season that has just come back onto it is not in it. Read again
            # rather than render this load against the state before its own
            # change — the row would otherwise be missing from the page entirely
            # until somebody loaded it a second time.
            listed = await distrakt_store.user_records(user_id)
            everything = premieres + listed

    with span("payload.compute_live_shows", n=len(everything), fresh=season_fresh):
        # allow_degrade: a per-show season 429 marks THAT show unavailable and
        # renders the rest, instead of failing every title at once.
        computed = await distrakt_store.compute_live_shows(
            user_id, everything, settings, fresh=season_fresh, watched_lookup=watched_lookup,
            allow_degrade=True, completed_lookup=completed_lookup,
            # WITHOUT THIS EVERY SERVICE REPORTS "no watch dates". The lookup is
            # only built inside compute_live_shows' own sync branch, and this
            # caller does its own sync and hands the results in — so a caller
            # that passes `watched_lookup` has to pass this too.
            dates_lookup=dates_lookup,
            # The services this pass actually read, which is what tells a season
            # only one of them knows about from one they agree on — and which of
            # them went quiet, which is what stops a row claiming its counts are
            # current when one service's history could not be read at all.
            sources_read=sources,
            sources_unread=unreadable) if everything else []
    # compute_live_shows answers in the order it was asked, so the split is where
    # the two inputs were joined.
    live_premieres, live_listed = computed[:len(premieres)], computed[len(premieres):]

    # A SERVICE CAN GO QUIET IN TWO WAYS AND THE BANNER MUST NAME IT EITHER WAY.
    # The sync above reports one whose HISTORY could not be read; the live pass
    # reports one whose EPISODE COUNTS could not be read, which is a public
    # catalogue lookup made per record and so fails on its own schedule (see
    # live.unreadable_detail_sources). Joined here rather than rendered as two
    # notices because they say the same thing to a reader — that service could
    # not be reached — and a row can be short of either number.
    for name in live.unreadable_detail_sources(computed):
        if name not in unreadable:
            unreadable.append(name)

    # The transitions, all of them, off the facts just gathered and with no further
    # provider call — see lifecycle.advance. A month that is not the one under way
    # has no viewer list to move anything on or off, so it only reports what it
    # holds.
    with span("payload.lifecycle", n=len(computed)):
        if under_way:
            shape = await lifecycle.advance(
                user_id, month_key, premieres=live_premieres, listed=live_listed,
                completed_on=completed_lookup)
        else:
            shape = await lifecycle.announce(user_id, month_key)

    # WHETHER WHAT THIS MONTH SETTLED IS STILL BACKED BY THE SERVICES. A verdict is
    # never recomputed — it keeps the numbers it was reached on, which is why the
    # settled records are kept out of the live pass above — but it can come to
    # assert something no service says any more, and then the row silently claims a
    # viewing nobody reports. So the record is left exactly as it is and the
    # DIFFERENCE is offered to the viewer instead.
    #
    # ONLY THE MONTH UNDER WAY. A month that is over is history and answers "what
    # did that month decide", which today's watch state cannot make wrong; a month
    # that has not begun has settled nothing. `under_way` is the same test the
    # viewer's own list is read under, a few lines up, for the same reason.
    #
    # AND ONLY THE SERVICES THAT ANSWERED THIS PASS. One that could not be read
    # said nothing, and silence is not a retraction — see counts.no_longer_finished.
    unbacked: list[lifecycle.UnbackedVerdict] = []
    if under_way and sources:
        answered = [str(source) for source in sources if str(source) not in unreadable]
        live_counts = (lambda record, season: watch_history.season_counts(
            state, record["key"], season, answered))
        # A SETTLED ROW MAY STILL LEARN A COUNT THAT WENT UP, while its month is
        # open. A season finished at 8/8 by one service and 7/8 by the other goes
        # on reading 7 for the second long after it caught up, because a settled
        # record does not recompute itself — and the panel behind the row, which
        # reads the watch state directly, showed the eight ticks all along. The
        # two were reading different things. Upward only: a count going DOWN is a
        # withdrawal and belongs to the question below, never to a silent rewrite.
        #
        # BEFORE THE WITHDRAWAL CHECK, deliberately. A service that has caught up
        # is one the verdict now credits with finishing, so a later retraction by
        # that service is a real withdrawal and this is what makes it visible.
        if await lifecycle.catch_up_settled(user_id, month_key, shape.settled, live_counts):
            shape = lifecycle.shape_of(
                await distrakt_store.month_records(user_id, month_key), shape.listed)
        unbacked = await lifecycle.unbacked_verdicts(
            user_id, month_key, shape.settled,
            # The record's own flat identity, which is the key the watch state
            # files everything under — not re-resolved from its ids, which would
            # be a second answer to a question the record already carries.
            live_counts,
            # Which services this account trusts, most first — the same list the
            # rows' own numbers were picked with, so a verdict is only ever
            # questioned against the service the page is already showing.
            order=list(sources))

    # WHAT EACH SEASON IS, laid on once for the rows and the first notice: this
    # load's answers — the very facts the transitions above decided by — and the
    # title store's for a premiere or listed season the load did not answer.
    with span("payload.season_facts"):
        facts = await live.month_facts(
            settings, [*shape.premieres(), *shape.listed],
            order=await live.totals_order(user_id), answered=computed)
    shape = _with_season_facts(shape, facts)
    offered = await marks.offered(user_id)
    # THE NEXT EPISODE EACH LISTED ROW WOULD MARK, for a viewer offered marks on
    # the month under way: the lowest of the season's episodes (its total, as the
    # row draws it) that no source in this load's watch state holds — the same
    # state, the viewer's floors applied, the row's own count was read from.
    next_up = ({live.live_key(rec): found for rec in shape.listed
                if (found := episode_progress.next_episode(
                    rec.get("total"), watch_history.held_episodes(
                        state, live.live_key(rec)[0], int(rec["season"]))))}
               if under_way and offered else {})
    shows = _rows_for(shape, standing, [str(source) for source in sources],
                      marks_offered=offered, next_up=next_up)
    if premieres and season_fresh:
        await distrakt_store.stamp_refreshed(user_id, month_key)

    if sources and (shows or movies):
        # And every row's picture, the same way — the watched films' as well as
        # the shows': a title nothing has recorded a picture for gets its one
        # lookup here, ahead of the render, and the answer — or the fact that
        # there is none — is recorded for every later load. A title already
        # known costs one read for the whole page.
        with span("payload.ensure_posters"):
            _, unknown = await _row_pictures(user_id, shows, movies)
            if unknown:
                await posters.ensure_addresses(settings, unknown, await _poster_order(user_id))
        # ROWS DRAWN ARE TITLES VIEWED: each row's description, and the season it
        # is, that is past its clock — or that no service has given yet — is
        # re-read behind the page (app/metadata/refresh.py). The rows draw what
        # the store holds now.
        metadata_refresh.viewed(
            settings,
            [metadata_refresh.Wanted(str(show.get("media") or Media.SHOW),
                                     show.get("ids") or {}, show.get("season"))
             for show in shows]
            + [metadata_refresh.Wanted(str(Media.MOVIE), film.get("ids") or {})
               for film in movies or []],
            budget=metadata_refresh.ROWS_BUDGET)

    with span("payload.render"):
        # The first notice takes the PREMIERE records alone. It announces what
        # began in the month and nothing else, in every standing, which is a
        # different question from the one the page and the second notice ask.
        posts = _posts(discord_fmt.PostInputs(shape.series_premieres, shape.season_premieres,
                                              shows, movies, standing, link_url),
                       emojis, default_emoji)
    rewatch_state: dict = {}
    if questions.rewatched:
        # A re-watch offer is about a season an EARLIER month settled, which the
        # month's own state was not asked about — its sentence counts the
        # episodes watched again from these titles' own.
        rewatch_state = await watch_history.load_state(user_id, watch_history.wanted(
            {"key": str(offer.play.key), "ids": offer.play.ids, "season": offer.play.season}
            for offer in questions.rewatched))
    return {
        "ok": True,
        "month": month_key,
        "closed": False,
        "readonly": False,
        "shows": shows,
        "movies": movies,
        # The two things a history pull can turn up that only the viewer can
        # settle: something nothing here has heard of, and something they gave up
        # on and have gone back to. Both cost nothing to carry — they are what the
        # event already said — and both are only ever present on the load whose
        # history pull produced them.
        "unknown_episodes": _unknown_episode_rows(questions.unknown),
        "given_up_episodes": _unknown_episode_rows(questions.given_up),
        # A season an earlier month finished, watched again: one offer per season
        # however many episodes the pull carried, split by which offer it is.
        **_rewatch_rows(questions.rewatched, rewatch_state, watch_history.viewer_tz(settings)),
        # The third thing only the viewer can settle, and the only one of the
        # three that is about a row already on the page: a verdict this month
        # reached that the services have stopped backing. Present only on the
        # month under way, and only until it is answered either way.
        "unbacked_verdicts": _unbacked_rows(unbacked),
        "import_due": _import_due(month_key, today, premieres),
        # WHAT THE PAGE SAYS ABOUT WHAT IT COULD NOT REFRESH, as finished
        # sentences rather than as names for the browser to build one from. A
        # season showing one number has to say WHY that is all there is, instead
        # of reading as two services agreeing — and there is more than one why:
        # a service that could not be read, one this instance has no credential
        # for, and a title no registered service can look up. Composed here
        # because the rule for choosing between them is the same rule the row's
        # own tooltip is written from (app/distrakt/live.py), and a second copy
        # in JavaScript could not be tested against it.
        "source_notices": live.unavailable_notices(computed, unreadable=unreadable),
        **posts,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }, 200


async def _distrakt_month_payload(user_id: int, year: int, month: int, settings,
                                  force_fresh: bool = False) -> tuple[dict, int]:
    """Shared body for GET /api/distrakt/month + POST /api/distrakt/refresh, for
    ONE user's tracker.

    Lazily rolls the month over (ensure_month), then either renders a CLOSED
    month from its frozen snapshot (no Trakt) or computes the OPEN month live
    (or always when force_fresh). A never-tracked PAST/gap month (backward nav)
    is rendered empty + read-only and never created; a month that has not BEGUN is
    rendered empty and not created either, because building that one is something
    the user asks for with ⤓ Import — see the branch below. Returns
    (json_payload, http_status).

    This is also where Trakt failing is turned into an answer. A 429 on a SHARED
    prerequisite (anything but the per-show season fan-out, which degrades itself)
    can't be attributed to one show, so rather than a false 0/0 or a 500 the whole
    month falls back to its last-known stored totals plus a notice at HTTP 200 —
    the user refreshes again once the window clears. A plain reachability failure
    degrades the same way; only the notice wording differs.
    """
    today = clock.today()
    # BEFORE ANYTHING IS READ, and before ensure_month's freeze and turn-away
    # reconciliation in particular. The roster split leaves the rows of a month
    # that never froze held rather than guessed at (app/distrakt/unsettled.py), and
    # until they are settled the viewer's list is missing seasons and a month is
    # missing its announcements. Reconciling turn-aways against that half-built
    # list is what would read a held announcement as a season the viewer gave up
    # on. Costs one indexed lookup once the rows are drained, which is every call
    # but the first.
    await unsettled.settle(user_id, settings)
    month_key = distrakt_store.month_key(year, month)
    # Where this month stands relative to the calendar decides which sections it
    # may show at all (discord_fmt.READER_BUCKETS), so every shape below is
    # handed the same answer rather than working one out for itself.
    standing = distrakt_store.month_standing(month_key, today)
    link_url = await _distrakt_post_link(user_id, settings, year, month)
    # This user's own map, fetched once and handed to every render below. It is
    # not on `settings` any more — see app/auth/viewer.py's settings_for_user.
    emojis, default_emoji = await distrakt_store.get_emoji_prefs(user_id)
    existing = await distrakt_store.load_month(user_id, month_key)
    if existing is None:
        blocked = await distrakt_store.is_backfill_blocked(user_id, month_key, today)
        # WHETHER A MONTH CAN BE BUILT IS WHETHER THERE IS A CALENDAR TO BUILD IT
        # FROM, the same question rollover.ensure_month asks before creating one —
        # and it has to be the same question, because this decides whether that
        # one is ever reached. Asking `trakt_configured` of the per-account
        # Settings the tracker builds reads as "did this viewer link Trakt", so an
        # account signed in with Simkl alone was handed an unpersisted empty month
        # on every load and everything it then imported or added went into a
        # document nobody kept.
        if blocked or not settings.calendar_source_configured:
            # Backward/gap past month (blocked) OR nothing to build from: empty,
            # NOT persisted, nothing fetched. `readonly` hides the add/edit
            # affordances.
            return _empty_month_payload(
                month_key, emojis, default_emoji, standing,
                readonly=blocked, link_url=link_url,
            ), 200
        if standing is distrakt_store.MonthStanding.FUTURE:
            # A MONTH THAT HAS NOT BEGUN IS NOT BUILT BY BEING LOOKED AT. Building
            # one is the expensive act — a month of premieres read, a roster's
            # worth of rows written — and out here it is also a guess: nothing has
            # aired, so there is no state to catch up with. Opening it therefore
            # shows an empty month that says what it is waiting for, and ⤓ Import
            # is what builds it (api_distrakt_import). The month UNDER WAY is
            # built on sight, since what has been watched in it is already there
            # to catch up with, but its premieres wait for Import like these.
            # Not persisted and no Trakt call either way.
            payload = _empty_month_payload(
                month_key, emojis, default_emoji, standing, link_url=link_url,
                empty_note=MONTH_AWAITS_IMPORT,
            )
            payload["import_due"] = _import_due(month_key, today, [])
            return payload, 200

    try:
        with span("payload.ensure_month", month=month_key, force=force_fresh):
            doc = await distrakt_store.ensure_month(user_id, year, month, settings, today=today)
        month_key = doc["month"]
        if doc.get("closed"):
            # A film frozen onto the month before anybody had described it was
            # stored untitled; it is named from the title store before it is drawn.
            doc["movies"] = await film_snapshots.name_month(user_id, month_key,
                                                            list(doc.get("movies") or []))
            # WHAT EACH PREMIERE'S SEASON IS NOW, from the title store alone, in
            # the viewer's totals order — the facts its first notice prints.
            shows = distrakt_store.frozen_shows(doc)
            summaries = await live.store_summaries(
                settings, lifecycle.shape_of(shows).premieres(),
                order=await live.totals_order(user_id))
            # AND ITS ROWS DRAWN ARE TITLES VIEWED, as an open month's are below: a
            # film still untitled is described behind the page, so a later load
            # names it without anybody opening its panel (app/metadata/refresh.py).
            # A PREMIERE THE STORE CANNOT DESCRIBE YET NAMES THE SERVICE ITS WALK
            # IS WAITING FOR, and that one alone, as a calendar card's season line
            # does: asking every service would spend the others' allowance on a
            # season the walk will not read from them.
            metadata_refresh.viewed(
                settings,
                [metadata_refresh.Wanted(
                    str(show.get("media") or Media.SHOW), show.get("ids") or {},
                    show.get("season"),
                    source=_owed_source(summaries.get(live.live_key(show))))
                 for show in shows]
                + [metadata_refresh.Wanted(str(Media.MOVIE), film.get("ids") or {})
                   for film in doc["movies"]],
                budget=metadata_refresh.ROWS_BUDGET)
            return _closed_month_payload(
                doc, month_key, emojis, default_emoji, link_url, standing,
                {key: live.facts_of(found.summary) for key, found in summaries.items()}), 200
        return await _live_month_payload(
            user_id, doc, month_key, settings, emojis, default_emoji, link_url,
            force_fresh, today)
    except SourceUnavailable as exc:
        # THE CONTRACT, NOT ONE SERVICE'S ERROR. A read the month cannot do
        # without that no service could answer raises, promising that this handler
        # draws last-known totals at 200 — and this caught TraktError alone, so an
        # account whose first-read service is Simkl got a 500 and a page stuck on
        # "Loading…" whenever the network was down (measured with every outbound
        # connection refused). Any source's failure is degraded the same way.
        # A rate limit is told apart by its status, which both transports raise
        # their rate-limit errors with.
        rate_limited = getattr(exc, "status", None) == 429
        logger.warning("distrakt month %s degraded to stale (%s): %s", month_key,
                       "rate-limited" if rate_limited else "unreachable", exc)
        return await _stale_month_payload(user_id, month_key, emojis, default_emoji, link_url,
                                          rate_limited=rate_limited, standing=standing,
                                          settings=settings), 200


# THE QUESTIONS THE PAGE CAN ASK, and what differs between them. They read
# the same way and are answered the same way — so they share one row
# (templates/_distrakt_rows.html's `ask_row`) and one refusal — and only the
# sentence, the tick's title and the route the tick posts to are their own.
#
# THE UNBACKED ONE IS THE ODD ONE OUT TWICE OVER. It is not raised by a play, so
# there is no episode to name and its sentence is composed per row
# (`_unbacked_note`) rather than being a constant here. And it CONFIRMS before
# acting: the other two ADD something and the row's own remove undoes them, while
# this one takes a verdict apart and the month's record of having finished that
# season does not survive it.
# `no_title` IS HOW LONG ✗ LASTS, said on the button. A question a play raised is
# declined for what has been watched so far and asks again when more is (see
# lifecycle._still_declined); a verdict nothing backs any more is a standing
# condition, and declining it is for good.
_ASK_KINDS = {
    "unknown": {
        "no_title": "Not now. Ask again if I watch more of it",
        "sentence": "Should we add this to Distrakt?",
        "yes_title": "Add this season",
        "yes_url": "/api/distrakt/unknown-add",
        "confirm": "",
    },
    "given_up": {
        "no_title": "Not now. Ask again if I watch more of it",
        "sentence": "You'd given this up. Add it back to Distrakt?",
        "yes_title": "Put this season back on your list",
        "yes_url": "/api/distrakt/unknown-resume",
        "confirm": "",
    },
    "unbacked": {
        "no_title": "Don't ask about this again",
        "sentence": "",
        "yes_title": "Work this season out again from what the services say now",
        "yes_url": "/api/distrakt/verdict-readd",
        "confirm": ("Work this season out again from what your accounts say now? "
                    "This month stops recording that you finished it."),
    },
    # THE RE-WATCH PAIR, and the only two that can also be put off for the rest of
    # the month: an episode watched again for old times' sake is the one question
    # somebody may reasonably not want to answer every evening it happens.
    "rewatch": {
        "no_title": "Not now. Ask again if I watch more of it",
        "sentence": "",
        "yes_title": "Put this season back on your list, counting from that day",
        "yes_url": "/api/distrakt/rewatch-start",
        "confirm": "",
        "snooze": True,
    },
    "finale_again": {
        "no_title": "Not now. Ask again if I watch more of it",
        "sentence": "",
        "yes_title": "Record this season as completed in that month too",
        "yes_url": "/api/distrakt/rewatch-complete",
        "confirm": "",
        "snooze": True,
    },
}

# The order the questions are asked in: the ones nothing knows about first — a
# title the tracker has never heard of is a bigger gap than one it holds a
# verdict on, and a verdict that has lost its backing is the smallest of them,
# because the row it is about is on the page just below saying exactly what it
# has always said. A re-watch sits between: its season is known, and the offers
# are about viewing the page does not otherwise show.
_ASK_ORDER = (("unknown", "unknown_episodes"), ("given_up", "given_up_episodes"),
              ("finale_again", "finale_offers"), ("rewatch", "rewatch_offers"),
              ("unbacked", "unbacked_verdicts"))


def _ask_rows(payload: dict) -> list[dict]:
    """Every outstanding question in the payload, as the row template reads them:
    what the history event said, plus this kind's own sentence and verb."""
    return [{"snooze": False, **_ASK_KINDS[kind], "kind": kind, **ask}
            for kind, field in _ASK_ORDER for ask in payload.get(field) or []]


# What a read-only month says for itself, keyed by whether it was NEVER TRACKED
# (as opposed to tracked and since frozen). Neither state is a dead end any more
# — a finished show can be recorded by hand, and Backup then Backfill fills whole
# months in from watch history — so each names the way in that still works.
_BANNERS = {
    True: ("🕗 Past month — never tracked. Nothing is bucketed here, but you can "
           "record a finished show with ➕ Add show, or fill months in from watch history "
           "under Backup."),
    False: ("🔒 Past month — frozen snapshot. ➕ Add show records something "
            "as finished during it."),
}


def _modal_context(settings, year: int, month: int) -> dict:
    """What the add flow's three overlays need drawing: which catalogues the
    search fields name (those every search asks — providers.for_search; a
    service the viewer adds is offered under the results, not in the label),
    whether an add into this month records something as FINISHED, and the day a
    film defaults to.

    `settings` MUST BE THE VIEWER'S OWN, not the instance-wide one, for every
    search surface's reason: what a viewer may add is whom they linked.

    THE MONTH BEING PAST IS THE ONE TEST, and it is the clock's alone. A month
    behind the clock is filled in by hand and is what `add-completed` is for; the
    month under way and anything ahead is an ordinary add. Both routes already
    enforce exactly that for themselves, so asking it here cannot disagree with
    them — and it needs no month read, which is what lets the page draw the right
    wording before the month has even been fetched.

    THE FILM'S DEFAULT DAY IS THE SERVER'S because the server knows both the
    clock and the month on screen: today when they are the same month, and
    otherwise the 1st of the month being filled in. It was `new Date()`
    arithmetic against the month the page had put on `window`, which is a
    second calendar.
    """
    today = clock.today()
    viewing_now = (today.year, today.month) == (year, month)
    return {
        # A service once however many of its catalogues are asked.
        "catalogue_sources": list(dict.fromkeys(
            str(entry.source) for entry in providers.for_search(settings).asked)),
        "as_finished": distrakt_store.month_key(year, month) < _this_month(),
        "film_day": today.isoformat() if viewing_now else f"{year:04d}-{month:02d}-01",
        "film_max": today.isoformat(),
        # WHICH MONTH THE SEARCH IS FOR, and it has to start in these overlays.
        # Everything the add flow does afterwards resolves the month from the
        # ADDRESS it was reached by (`_viewed_month`), and the search form is the
        # first link in that chain: search -> results -> seasons -> the post. The
        # month page states this for its own controls, but an overlay is drawn
        # from this context and was getting an empty string — so filling in a
        # past month searched, listed and posted against TODAY, which ran the
        # current month's re-watch evaluation and put the row on the viewer's
        # list instead of recording it finished on the month on screen.
        "month_query": f"?year={year}&month={month}",
    }


def _emoji_context(emojis: dict, default_emoji: str, network_logos: dict[str, logos.Logo],
                   is_admin: bool) -> dict:
    """What a row's network badge and emoji code are drawn from.

    ONE BUILDER FOR THE MONTH AND FOR AN ANSWER THAT REDRAWS ONE NETWORK'S CELLS,
    because an answer's cell replaces the month's copies out of band and has to
    be the same markup, drawn from the same rule, to do that invisibly.

    `emoji_for` is the code the network posts as — its own, or the default — and
    `emoji_own` whether it has one (prefs.own_code: an entry equal to the default
    is none). `logo_for` is the network's badge — the logo's address through the
    image proxy and whether it is light — or None where the network has none
    (media/logos.known); a regenerated logo is a new path and so a new address the
    browser has not cached. `net_ref` is what an answer addresses the cells by.
    """
    return {
        "emoji_for": lambda network: prefs.own_code(emojis, default_emoji, network) or default_emoji,
        "emoji_own": lambda network: bool(prefs.own_code(emojis, default_emoji, network)),
        "net_ref": prefs.network_ref,
        "logo_for": lambda network: network_logos.get(network or ""),
        "is_admin": is_admin,
    }


def _featurable(inputs: discord_fmt.PostInputs | None) -> frozenset[str]:
    """The titles a month premiered that its page draws a row of — its premiere
    records, whatever bucket a row of them is drawn in now — from what the month
    was drawn from (the rows are `inputs.shows`, the page's own list). A
    premiere the page draws no row of has no star to press, so it is not one a
    press may feature either."""
    if inputs is None:
        return frozenset()
    drawn = {str(show.get("key")) for show in inputs.shows}
    return frozenset(str(show["key"]) for show in
                     (*inputs.series_premieres, *inputs.season_premieres)
                     if show.get("key") and str(show["key"]) in drawn)


async def _month_premiere_keys(user_id: int, year: int, month: int) -> frozenset[str]:
    """Every title the month premiered, read from its records — for a press or a
    removal with no drawn month in hand: one read, no service asked."""
    records = await distrakt_store.month_records(
        user_id, distrakt_store.month_key(year, month), distrakt_store.PREMIERE_KINDS)
    return frozenset(str(record["key"]) for record in records)


def _feature_context(featurable: frozenset[str], featured: Sequence[str]) -> dict:
    """What a row's feature control and the month's feature line are drawn from
    (templates/_distrakt_rows.html's `feature`, `feature_line`).

    ONE BUILDER FOR THE MONTH AND FOR A PRESS'S ANSWER, for `_emoji_context`'s
    reason: the answer's controls replace the month's out of band, so they are
    drawn from the same rule.

    A TITLE THE MONTH PREMIERED is what may be featured — the choice is among the
    month's new and returning shows — and every row of it carries the control,
    whatever bucket it is drawn in now: a premiere that began airing and moved to
    Keep-up is the same show on the same month's card. `feature_ref` is what an
    answer addresses every copy by: a digest, because a key holds colons and an
    imdb id whatever a service spelled it with, and an out-of-band selector must
    hold neither a space nor a quote."""
    shown = [key for key in featured if key in featurable]
    return {
        "featurable": featurable,
        "featured": frozenset(shown),
        "featured_count": len(shown),
        "featured_full": len(shown) >= share_highlights.MAX_HIGHLIGHTS,
        "featured_most": share_highlights.MAX_HIGHLIGHTS,
        "feature_ref": lambda key: hashlib.blake2s(str(key).encode("utf-8"),
                                                   digest_size=8).hexdigest(),
    }


def _month_context(request: Request, payload: dict, year: int, month: int,
                   emojis: dict, default_emoji: str, settings, *,
                   message: str = "", ok: bool = True,
                   pictures: dict | None = None, is_admin: bool = False,
                   network_logos: dict[str, logos.Logo] | None = None,
                   featured: Sequence[str] = ()) -> dict:
    """The month fragment's whole context, out of the payload and nothing else.

    ONE READER OF THE PAYLOAD. Every mutating route answers through this, so what
    a month LOOKS like is decided once rather than per route — which is what the
    page's own renderer used to be, in a second language, reading the same dict.
    """
    shows = payload.get("shows") or []
    highlight = payload.get("highlight") or {}
    closed = bool(payload.get("closed") or payload.get("readonly"))
    return {
        "request": request,
        "sections": discord_fmt.page_sections(shows),
        "films": discord_fmt.page_films(payload.get("movies")),
        # Whether any row draws a "watched the next one" control, so every other
        # row holds its room and the columns before it line up
        # (_distrakt_rows.html's `next_room`).
        "next_room": any(show.get("next_episode") for show in shows),
        "asks": _ask_rows(payload),
        "import_due": bool(payload.get("import_due")),
        "empty_note": payload.get("empty_note") or "",
        # The degraded-month sentence and every unreadable source's, in one list:
        # they say the same thing to a reader, which is that something on this
        # page could not be refreshed.
        "notice_lines": [line for line in
                         [payload.get("notice"), *(payload.get("source_notices") or [])]
                         if line],
        "banner": _BANNERS[bool(payload.get("readonly"))] if closed else "",
        "post1": payload.get("post1") or "",
        "post2": payload.get("post2") or "",
        "highlight_key": highlight.get("key"),
        "highlight_season": highlight.get("season"),
        "message": message,
        "message_ok": ok,
        "closed": closed,
        "month_query": f"?year={year}&month={month}",
        # A film drawn untitled is being described behind the page; the month asks
        # until it is named, and fetches itself again then (`_naming_url`).
        "naming_url": _naming_url(year, month, payload.get("movies")),
        "naming_every": NAMING_EVERY_SECONDS,
        # A month held for a first read draws the read's progress beside it, and
        # fetches itself again once the read has ended (distrakt_history_reading).
        "history_reading": bool(payload.get("history_reading")),
        # Which networks have a badge is asked once for the whole response rather
        # than once per row, and never of the browser.
        **_emoji_context(emojis, default_emoji, network_logos or {}, is_admin),
        # Which of the month's premieres its share card features.
        **_feature_context(_featurable(payload.get("post_inputs")), featured),
        # A row's picture, resolved for the whole page before it is drawn
        # (_row_pictures) — "" where nothing is known yet.
        "poster_for": lambda show: (pictures or {}).get((str(show.get("key")),
                                                         show.get("season")), ""),
        **_modal_context(settings, year, month),
    }


# HOW OFTEN AND HOW LONG A MONTH WITH AN UNTITLED FILM ASKS WHETHER IT HAS BEEN
# NAMED. A film drawn with no title is queued for description as the month is
# drawn (refresh.viewed), and the pass behind the page names it within seconds —
# MEASURED, a backfilled August's three films five seconds after the first draw.
# Twenty asks three seconds apart is a minute: a film no service can describe
# stops asking then, and the next load asks again.
NAMING_EVERY_SECONDS = 3
NAMING_TRIES = 20


def _naming_url(year: int, month: int, movies, tries: int = 0) -> str:
    """Where a month drawing untitled films asks whether one has been named —
    carrying how many it drew untitled, which is what "named since" is measured
    against — or "" when every film has a title, or after `NAMING_TRIES` asks."""
    untitled = sum(1 for film in movies or () if not film.get("title"))
    if not untitled or tries >= NAMING_TRIES:
        return ""
    return (f"/distrakt/fragments/naming?year={year}&month={month}"
            f"&untitled={untitled}&tries={tries + 1}")


async def _untitled_films(user_id: int, month_key: str, settings) -> list[dict]:
    """The films the month on screen draws with no title: a closed month's
    snapshot (named from the store first, `film_snapshots.name_month`), else the
    films its plays draw — each in the store's words as they are now."""
    doc = await distrakt_store.load_month(user_id, month_key)
    if doc is not None and doc.get("closed"):
        films = await film_snapshots.name_month(user_id, month_key, list(doc.get("movies") or []))
    else:
        films = await watch_history.films_in_month(user_id, month_key,
                                                   watch_history.viewer_tz(settings))
    return [film for film in films if not film.get("title")]


async def _poster_order(user_id: int) -> tuple[str, ...]:
    """Whose artwork this viewer's rows draw: their own metadata preference, the
    question the calendar asks of the same title (posters.order_for)."""
    return posters.order_for((await source_prefs.load(user_id)).source_order(list(Source)))


def _row_tmdb(row: dict) -> int | None:
    """The tmdb id a row's picture is found by: the row's own ids' where they
    name one, else its KEY's where the key is a tmdb one.

    THE KEY IS THE FALLBACK BECAUSE OF FILMS. A watched film's ids are what the
    service whose history reported the play said, and that is usually only its
    own id — measured on the owner's data, 20 of 21 frozen film rows carried no
    tmdb id among their ids while every one of their keys was `movie:tmdb:N`,
    the identity the watch was filed under. A row keyed by another service's id
    and naming no tmdb one has nothing a lookup could be made by; the calendar's
    own record of it can still give it a picture."""
    try:
        tmdb = int((row.get("ids") or {}).get("tmdb") or 0)
    except (TypeError, ValueError):
        tmdb = 0
    if tmdb > 0:
        return tmdb
    try:
        key = parse_item_key(str(row.get("key") or ""))
        return int(key.match_id) if key.match_source == "tmdb" and int(key.match_id) > 0 else None
    except ValueError:
        return None


async def _row_pictures(user_id: int, shows: list[dict], films: list[dict] | None = None,
                        ) -> tuple[dict[tuple[str, int | None], str], list[tuple[str, int]]]:
    """Each row's picture as a browser draws it — {(key, season): proxied
    address, or ""}, a film's season being None — and the (media, tmdb) of the
    titles nothing has any picture recorded for, which are the ones worth a
    lookup.

    FROM WHAT IS STORED, AND NOTHING ELSE. The season's own artwork where the
    season registry has it (a row IS a season), else the title's: the picture
    the calendar's own record of the title carries, and the poster registry's
    sightings beside it — every source in the VIEWER's order, the one question
    artwork.pick answers for every surface. A film is the same question with no
    season. A handful of reads for the whole page, and never a request, so this
    is safe to call while drawing it.

    THE ADDRESS, NEVER THE IMAGE: nothing here puts a picture on disk. The row
    draws the address through the image proxy with this app's report address
    behind it, so a picture that will not load is replaced at once by the next
    recorded one and its title healed (app/metadata/pictures.py).

    THE REGISTRY'S ADDRESS FOR A SERVICE WINS over the title store's own row of
    it, which only fills a service the registry holds nothing for — and never with
    an address the registry has capped, or a picture confirmed dead would be
    drawn again from the copy.
    """
    rows = ([(Media.SHOW, show) for show in shows if show.get("key")]
            + [(Media.MOVIE, film) for film in films or [] if film.get("key")])
    order = await _poster_order(user_id)
    settings = await load_settings()
    stored = {media: await title_rows.posters_for(
                  [row["key"] for kind, row in rows if kind == media], media)
              for media in (Media.SHOW, Media.MOVIE)}
    refs = [(str(media), tmdb, row.get("season")) for media, row in rows
            if (tmdb := _row_tmdb(row))]
    # A title with no tmdb id: the registry's pictures of it are filed under its
    # key (artwork's title_posters), which is the row's own key.
    known = await artwork.known(refs, [(str(media), str(row["key"])) for media, row in rows
                                       if not _row_tmdb(row)])
    pictures: dict[tuple[str, int | None], str] = {}
    unknown: set[tuple[str, int]] = set()
    for media, row in rows:
        tmdb = _row_tmdb(row)
        pair = (str(media), tmdb)
        season = row.get("season")
        own = known.seasons.get((*pair, season), {}) if tmdb and season is not None else {}
        # The picture and, behind it, every other one in the same order: an
        # address recorded here can die at its host (artwork.ranked).
        filed = (known.shows.get(pair, {}) if tmdb
                 else known.titles.get((str(media), str(row["key"])), {}))
        kept = {source: url for source, url in stored[media].get(row["key"], {}).items()
                if url not in known.capped}
        choices = artwork.ranked_choices({**kept, **filed}, own, order, season)
        title = metadata_pictures.Title(str(media), tmdb, "" if tmdb else str(row["key"]),
                                        season)
        pictures[(str(row["key"]), season)] = metadata_pictures.drawn(
            settings, title, choices, order)
        if not choices and tmdb and pair not in known.missed:
            unknown.add(pair)
    return pictures, sorted(unknown)


async def _month_answer(request: Request, user_id: int, year: int, month: int,
                        settings, *, message: str = "", ok: bool = True,
                        force_fresh: bool = False,
                        point_at: tuple | None = None,
                        overlays: bool = True, undo: str = "") -> Response:
    """The month, recomputed and drawn: the one answer every mutating tracker
    route gives.

    A ROUTE THAT CHANGED SOMETHING HANDS BACK THE WHOLE MONTH, because a row that
    moved between buckets, a verdict withdrawn or a film forgotten all change what
    the page says about the rest of it. That was already true when this was JSON;
    what is new is that there is no second representation of it to keep in step.

    `overlays` is whether the answer also brings the add flow's dialogs back
    closed and empty (_distrakt_modals.html). Every answer to a press does; the
    page's own load of its month passes False — distrakt_month_fragment says why.

    `undo` is a mark's Undo token (mark_undo), drawn as the message's button.

    ALWAYS 200, WHATEVER THE PAYLOAD SAYS. A non-200 is never swapped
    (static/js/boost.js's `noSwap`), so a status code would leave the page holding
    the month it had and no explanation of why nothing happened.
    """
    payload, _status = await _distrakt_month_payload(user_id, year, month, settings,
                                                     force_fresh=force_fresh)
    if point_at is not None and payload.get("ok"):
        _point_at(payload, *point_at)
    # A service linked to another account than its history was read from: asked on
    # every month, since it is about the history every month reads, and until the
    # viewer answers (history_forgetting.replacing).
    replacing = await history_forgetting.replacing(user_id)
    if not payload.get("ok"):
        if replacing:
            # NO SOURCE CAN BE ASKED BECAUSE EVERY ONE WAITS ON THIS QUESTION — a
            # viewer whose one service is now another account. The question is
            # then all the month can draw, and answering it is what lets the
            # month be read; refusing with "not configured" would leave them no
            # way to answer it at all.
            return templates.TemplateResponse(request, "_distrakt_replacing.html", {
                "request": request, "replacing": replacing,
                "month_query": f"?year={year}&month={month}"})
        # The one payload shape that is not a month: no source can be asked at
        # all. There is nothing to draw, so it is said and the list is left alone.
        return _month_refusal(request, payload.get("error") or "Not configured")
    # What the posts this answer carries were rendered from, kept for the next
    # emoji code saved on this month (api_distrakt_emoji).
    post_memo.remember(user_id, payload["month"], payload["post_inputs"])
    emojis, default_emoji = await distrakt_store.get_emoji_prefs(user_id)
    pictures, _ = await _row_pictures(user_id, payload.get("shows") or [],
                                      payload.get("movies") or [])
    # EVERY ROW'S BADGE IS ONE READ for the whole page, and the networks nobody
    # has resolved yet are resolved behind this response (logos.for_page), so a
    # show added before logos existed does not depend on some OTHER show
    # requesting its network's logo first — and a first load never waits on TMDB.
    with span("payload.logos"):
        network_logos = await logos.for_page(settings, [
            (show.get("network"), (show.get("ids") or {}).get("tmdb"))
            for show in payload.get("shows") or []])
    user = await auth.current_user(request)
    featured = await share_highlights.for_month(user_id, year, month)
    return templates.TemplateResponse(
        request, "_distrakt_month.html",
        {**_month_context(request, payload, year, month, emojis, default_emoji, settings,
                          message=message, ok=ok, pictures=pictures, is_admin=user.is_admin,
                          network_logos=network_logos, featured=featured),
         "replacing": replacing,
         "overlays": overlays,
         "undo_token": undo})


def _rewatch_answer(request: Request, ask: dict, resubmit_url: str,
                    vals: dict) -> Response:
    """The re-watch question, drawn open, over a month left exactly as it was.

    NOTHING HAS BEEN WRITTEN and the answer is what performs the add, so the
    request that raised the question travels with the question — `resubmit_url`
    and the body that produced it — and the form re-posts it with the chosen
    run's day attached as `history_from`.

    EVERY ANSWER IS A RUN THE HISTORY HOLDS, OR TODAY. One radio per pass
    (watch_history.passes), its value the day that pass began — which is the
    floor choosing it sets — and "Start fresh from today". Nothing is pre-chosen:
    which run the viewer is in is the one thing only they know, and a default
    would be a guess about recency the rule refuses to make (a season watched
    through in 2020 and begun again a month later is, in 2026, a fresh start).

    THE DAYS ARE SPELLED HERE, every one of them the viewer's (the passes'
    days are `local_day`'s), so nothing in the browser formats a date.

    THE WHOLE ANSWER IS OUT OF BAND, so the list keeps the month it is showing:
    the question is about an add that has not happened.
    """
    total = int(ask.get("total") or 0)
    choices = [{"value": run.first,
                "label": (f"Pass {number}: {watch_history.day_span_label(run.first, run.last)}, "
                          f"{_episode_ranges(run.episodes)}"),
                "whole": total > 0 and len(run.episodes) >= total,
                "source": run.source, "library": run.library}
               for number, run in enumerate(ask.get("passes") or (), start=1)]
    return templates.TemplateResponse(request, "_distrakt_rewatch_answer.html", {
        "request": request,
        "prompt": {**ask, "choices": choices,
                   "completed_on_label": watch_history.day_label(ask.get("completed_on")),
                   # TODAY BY THE TRACKER'S OWN CLOCK, the one every month it
                   # draws is decided by — so "today" here is the day the month
                   # being added to calls today.
                   "today": clock.today().isoformat()},
        "resubmit_url": resubmit_url,
        "vals": {**vals, "decided": True},
    })


def _episode_ranges(numbers) -> str:
    """Episode numbers as a reader scans them: "E01–E10", "E01–E03, E05"."""
    spans: list[list[int]] = []
    for number in sorted(set(numbers)):
        if spans and number == spans[-1][1] + 1:
            spans[-1][1] = number
        else:
            spans.append([number, number])
    return ", ".join(f"E{start:02d}" if start == end else f"E{start:02d}–E{end:02d}"
                     for start, end in spans)


def _and_the_month(response: Response) -> Response:
    """`response`, plus a nudge that makes the month list fetch itself again.

    FOR AN ANSWER THAT CHANGES WHAT THE LIST LOOKS LIKE WITHOUT BEING ABOUT IT:
    a new default emoji changes every row and post line without a code of its
    own, and restoring a backup replaces the month outright. Recomputing a month inside those answers would
    spend a season lookup per listed title in a response nobody asked a month of,
    and it would put a second month-drawing path beside the one the page already
    has. THE LIST ALREADY KNOWS HOW TO FETCH ITSELF (distrakt.html's hidden
    loader, `hx-trigger="load, month-changed from:body"`); this only says when.

    The event is aimed at `body` explicitly rather than left to bubble from
    whatever was pressed, because the loader listens there and a control inside a
    swapped-away fragment is not a reliable place to fire from.
    """
    response.headers["HX-Trigger"] = json.dumps({"month-changed": {"target": "body"}})
    return response


def _month_refusal(request: Request, message: str) -> Response:
    """A route declining to act, said in a line and nothing else.

    THE LIST IS NOT REDRAWN AND THAT IS THE POINT. Nothing changed, and
    recomputing a month to report that would spend a season lookup per listed
    title. The controls ask for `swapEmpty:false` so an answer whose only content
    went out of band leaves their target exactly as it was —
    templates/_distrakt_rows.html's `month_post` says why that has to be spelled.

    200, LIKE EVERY OTHER DRAWN REFUSAL IN THIS APP: a status code is never
    swapped, so a 404 here would be a button that silently does nothing.
    """
    return templates.TemplateResponse(request, "_distrakt_refusal.html",
                                      {"request": request, "message": message})


@guard.get("/distrakt/fragments/month", AuthLevel.DISTRAKT_APPROVED)
async def distrakt_month_fragment(request: Request):
    """The month this page is showing, as the page's own list.

    FETCHED ON LOAD RATHER THAN DRAWN WITH THE PAGE. Opening a month can pull a
    month of premieres, sweep recent viewing and write a roster's worth of rows,
    which is seconds — so the shell paints, says it is working, and this
    fills it in, exactly as it did when the page fetched JSON for itself.

    OPEN month: live x/y plus cadence and dates recomputed (one watch-history read
    plus a season call per show), auto-refreshed if totals are stale over 24h.
    CLOSED or past month: rendered from its own records with NO provider calls,
    each premiere's season drawn as the title store knows it now. Opening an uninitialized month lazily rolls it over first (see
    ensure_month).

    THIS ANSWER LEAVES THE ADD FLOW'S DIALOGS ALONE (`overlays=False`), because
    nobody pressed anything in them to ask for it. It arrives on the page's own
    `load`, which can take seconds, and on `month-changed`; the dialogs are open
    to the person from the moment the shell paints. Redrawn closed by this answer,
    a dialog opened while the month was still being worked out shut in the
    middle of being typed into and took the query with it — measured in Chromium
    and Firefox. The shell already draws them closed and empty, and none of the
    routes that raise `month-changed` (_and_the_month) is pressed from inside one.
    """
    user_id = await _distrakt_user_id(request)
    today = clock.today()
    year = route_params.valid_year(request.query_params.get("year"), today.year)
    month = route_params.valid_month(request.query_params.get("month"), today.month)
    with span("GET /distrakt/fragments/month", ym=f"{year}-{month:02d}"):
        settings = await viewer.settings_for_user(user_id)
        return await _month_answer(request, user_id, year, month, settings,
                                   overlays=False)


@guard.get("/distrakt/fragments/naming", AuthLevel.DISTRAKT_APPROVED)
async def distrakt_naming(request: Request):
    """Whether a film the month drew untitled has been named since — what the
    month's naming element asks every few seconds (_distrakt_month.html).

    NAMED, AND THE MONTH FETCHES ITSELF AGAIN (`_and_the_month`): the answer
    takes the asker away, and the month's own load draws the names — and a new
    asker, should another film still be untitled. NOT YET, the asker comes back
    one try further on, until `NAMING_TRIES`, when it stops asking. It reads the
    month's films and the store's words, and asks no service: the describing is
    the refresh pass's, started by the month's own drawing."""
    user_id = await _distrakt_user_id(request)
    year, month = _viewed_month(request)
    params = request.query_params
    drawn = _count_param(params.get("untitled"))
    tries = _count_param(params.get("tries"))
    settings = await viewer.settings_for_user(user_id)
    untitled = await _untitled_films(user_id, distrakt_store.month_key(year, month), settings)
    if len(untitled) < drawn:
        return _and_the_month(HTMLResponse('<div id="distraktNaming" hidden></div>'))
    return templates.TemplateResponse(request, "_distrakt_naming.html", {
        "naming_url": _naming_url(year, month, untitled, tries),
        "naming_every": NAMING_EVERY_SECONDS,
    })


def _count_param(value) -> int:
    """A small non-negative count from the query string; 0 for anything else."""
    try:
        return max(0, min(int(str(value or "0")), 1_000))
    except ValueError:
        return 0


@guard.post("/api/distrakt/refresh", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_refresh(request: Request):
    """Force a fresh totals refresh: bypass the 24h season cache + re-stamp
    totals_refreshed_at for the OPEN month, then answer with the month drawn.
    CLOSED months are frozen (nothing to refresh)."""
    user_id = await _distrakt_user_id(request)
    await authz.json_body(request)
    year, month = _viewed_month(request)
    settings = await viewer.settings_for_user(user_id)
    frozen = distrakt_store.month_key(year, month) < _this_month()
    return await _month_answer(
        request, user_id, year, month, settings, force_fresh=True,
        message="Past month (read-only)" if frozen else "Refreshed totals")


@guard.post("/api/distrakt/import", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_import(request: Request):
    """Pull this month's calendar premieres into the OPEN month (shows/new -> New,
    shows/premieres minus new -> Returning; skips existing + not-watching). The
    manual "Import from calendar" action — e.g. to seed the current month when its
    doc already exists (so lazy-init's one-shot premiere seeding was skipped).
    Returns the same shape as GET /api/distrakt/month.

    THIS IS ALSO HOW A MONTH THAT HAS NOT BEGUN GETS BUILT AT ALL. Opening one no
    longer builds it (see _distrakt_month_payload), so for the month ahead this
    button is the ask: it creates the month, which takes that month's premieres
    and nothing carried in from before it (see rollover._initialize_month).

    ANY month ahead, however far, and it does not matter whether the months
    between have been built: this is somebody pressing a button on the month they
    are looking at, which is the deliberate act a bound on how far ahead it may
    point was standing in for. What it gathers is only what this instance already
    holds for that month's calendar, so a month nothing is known about yet builds
    empty rather than expensively. A PAST month never tracked is the one refusal
    left — see rollover.can_initialize for why that one stays."""
    user_id = await _distrakt_user_id(request)
    settings = await viewer.settings_for_user(user_id)
    # WHETHER THERE IS A CALENDAR TO IMPORT FROM, asked of the INSTANCE's own
    # settings rather than of `settings`, which carries this viewer's tokens.
    # The import reads the month's premieres out of the shared calendar cache and
    # this account's not-watching marks, spending no viewer's credential — so
    # asking either "did this viewer link Trakt" or "can this viewer's tokens
    # fill a calendar" refused the button to somebody signed in with Simkl alone
    # over a token the import never uses. calendar_import.premiere_records reads
    # under the same instance settings, for the same reason.
    if not (await load_settings()).calendar_source_configured:
        return _month_refusal(request, "No calendar is configured, so there is nothing to import.")
    data = await authz.json_body(request)
    # WHICH TITLES, BY REFERENCE: one `pick:<key>|<season>` field per ticked row
    # of the dialog (calendar_import.candidate_ref). What they name is checked
    # against the offer the server reads now, so nothing arrives here as data.
    chosen = {name[len(_IMPORT_PICK):] for name, value in data.items()
              if name.startswith(_IMPORT_PICK) and value}
    today = clock.today()
    year, month = _viewed_month(request)
    month_key = distrakt_store.month_key(year, month)
    if await distrakt_store.is_backfill_blocked(user_id, month_key, today):
        return _month_refusal(request, "Can't import into a past month that was never tracked.")
    # BUILT ON THE PRESS, BEFORE THE TICKS ARE COUNTED: building a month takes
    # nothing from its calendar any more, so pressing Import on a month ahead
    # makes it whether or not anything was chosen.
    doc = await distrakt_store.ensure_month(user_id, year, month, settings, today=today)
    if doc.get("closed"):
        return _month_refusal(request, "Past month is frozen (read-only).")
    if not chosen:
        return _month_refusal(request, "Tick at least one title to import.")
    # The instance's settings, for the reason the gate above gives.
    added = await distrakt_store.import_premieres(user_id, month_key, await load_settings(), chosen)
    return await _month_answer(
        request, user_id, year, month, settings,
        message=f"Imported {added} premiere{'' if added == 1 else 's'} from the calendar")


# The dialog's field prefix for one offered premiere — see api_distrakt_import.
_IMPORT_PICK = "pick:"


@guard.get("/distrakt/fragments/import", AuthLevel.DISTRAKT_APPROVED)
async def import_fragment(request: Request):
    """What the Import dialog offers: the premieres this month's calendar shows
    this viewer that the month does not hold yet, each with a box to untick.

    IT LOOKS NOTHING UP AND BUILDS NOTHING. The list is the stored calendar
    through the viewer's own filters and marks (calendar_import.import_candidates)
    — so a month of five hundred premieres costs a read of what is held, and the
    reader can see what they would be taking before a single title is described.
    A month that has not been built is read as an empty one rather than created:
    building it is the import's, on the press.
    """
    user_id = await _distrakt_user_id(request)
    year, month = _viewed_month(request)
    month_key = distrakt_store.month_key(year, month)
    # Every box starts ticked, so importing everything is one press; `ticked=none`
    # is the dialog's Untick all, drawing the same list with every box clear.
    context = {"request": request, "month_query": f"?year={year}&month={month}",
               "rows": [], "undescribed": [], "note": "",
               "ticked": request.query_params.get("ticked") != "none"}
    settings = await load_settings()
    if not settings.calendar_source_configured:
        context["note"] = "No calendar is configured, so there is nothing to import."
    elif await distrakt_store.is_backfill_blocked(user_id, month_key, clock.today()):
        context["note"] = "Can't import into a past month that was never tracked."
    else:
        doc = (await distrakt_store.load_month(user_id, month_key)
               or distrakt_store.new_month_doc(month_key))
        if doc.get("closed"):
            context["note"] = "This month is frozen (read-only)."
        else:
            offer = await distrakt_store.import_candidates(user_id, doc, settings)
            context["rows"] = sorted(
                ({"ref": distrakt_store.candidate_ref(rec), "title": rec.get("title") or "",
                  "season": int(rec["season"]), "network": rec.get("network") or "",
                  "kind": "New" if int(rec["season"]) <= 1 else "Returning"}
                 for rec in offer.offered),
                key=lambda row: (row["kind"] != "New", row["title"].casefold()))
            context["undescribed"] = sorted(offer.undescribed, key=str.casefold)
    return templates.TemplateResponse(request, "_distrakt_import_list.html", context)



@guard.get("/distrakt/fragments/details", AuthLevel.DISTRAKT_APPROVED)
async def details_fragment(request: Request):
    """The details panel for one tracker row: a roster show, drawn with THIS
    user's own record of that season, or a watched film (`_film_details`)."""
    return await _details_view(request, episodes_only=False)


@guard.get("/distrakt/fragments/details/season", AuthLevel.DISTRAKT_APPROVED)
async def details_season_fragment(request: Request):
    """One season's episode rows for a roster show — what a season tab fetches.

    THE ROW IT IS AUTHORIZED BY IS NOT THE SEASON IT DESCRIBES, and that is the
    whole reason this needs saying. A roster row is a title AND a season, and the
    seasons worth paging back through are exactly the ones somebody who started
    tracking a show at season 4 does NOT have a row for. So the address a tab
    carries pins the season the panel was opened from (`row`, put there by
    app/details_panel.py's `season_tabs`) and asks about another one: the
    permission stays "this title is on your roster", which is a thing the caller
    could already see, while the question moves.
    """
    return await _details_view(request, episodes_only=True)


async def _details_view(request: Request, *, episodes_only: bool) -> Response:
    """The details panel for one roster show, or one season of its episode rows,
    drawn with THIS user's own record of that season.

    A VIEW, NOT AN API: it answers with the same panel the calendar and the share
    page open — templates/_details.html — plus the per-service ticks only this
    route can supply. What varies is a parameter, not a copy of the markup.

    A separate route from the calendar's rather than a parameter on it: that one
    is CALENDAR_APPROVED, and a distrakt-approved account need not be calendar
    approved. It also answers a different question — which episodes this
    particular person has seen — that the calendar has no business knowing.

    THE SOURCE ID AND THE SLUG BOTH COME FROM THE USER'S OWN ROSTER ROW, not from
    the query string: the caller names a row it can already see, and everything
    this looks up follows from that row. So the Trakt links it builds — and the
    title it fetches — cannot be pointed somewhere else by the caller.

    NEITHER HALF OF THIS NEEDS THE VIEWER'S TRAKT TOKEN, which is why the gate
    asks the catalogue question. The detail half is public catalogue data cached
    for the whole instance (overview, cast, the season's episode list); the
    watched half is read out of this app's own stored plays (watch_plays),
    written by whichever services the account's history is read from. An account
    that signs in with Simkl alone therefore opens the modal on any roster row
    that carries a Trakt id, and sees its own watched episodes on it.

    THE WATCHED HALF IS EVERY SERVICE'S ANSWER, NOT ONE OF THEM — see the read
    below for what it used to do and why the union is the honest reply.

    THE DETAIL HALF ASKS WHICHEVER SERVICE THE ROW CARRIES AN ID FOR, through the
    same `detail_source` the calendar's modal uses. It used to ask Trakt and only
    Trakt, and that was recorded here as a known gap until an account hit it.

    A ROSTER ROW DOES NOT NEED A TRAKT ID TO EXIST. The roster keys on the shared
    identity waterfall (app/providers/base.py's MATCH_SOURCES — tmdb, tvdb, imdb,
    mal) and never on a Trakt id, so a season baselined from a Simkl library read
    is filed perfectly well with none: Simkl's id map carries `traktslug` but
    never a numeric `trakt` (0 of 7768 catalogue records measured), and
    `collect_ids` drops the slug. The old refusal therefore caught rows the
    tracker was happy to create and told the viewer they were "Not on your
    roster" about a row that demonstrably was.

    TWO REFUSALS NOW, WHERE THERE WAS ONE, because they are different facts and a
    reader can act on only one of them. A row the page cannot find at all is
    still "Not on your roster". A row that is on the roster and that no
    registered, configured source can describe says so instead — the calendar's
    wording, because it is the calendar's situation.

    THE CHOICE IS NOT GATED ON WHAT THIS VIEWER LINKED, and `detail_source` is
    where that reasoning lives: a season's description is catalogue data, the
    same for everyone, so a Simkl-only title is asked of Simkl whether or not
    this account signed in with it.
    """
    user_id = await _distrakt_user_id(request)
    settings = await viewer.settings_for_user(user_id)
    # NO CONFIGURATION GATE OF ITS OWN. Which services can answer is exactly what
    # `detail_source.choose` decides, and it already treats "no source recognises
    # this title" and "the ones that do are not configured" as one answer — so a
    # gate naming Trakt here would refuse, in Trakt's name, a row Simkl could
    # have described.
    season = route_params.season(request.query_params.get("season"))
    # THE SEASON THE ROSTER ROW IS, which is the panel's own season on the first
    # request and rides on every season tab's address afterwards. It is what the
    # roster is searched by; `season` is what gets described.
    row_season = route_params.season(request.query_params.get("row")) or season
    try:
        key = parse_item_key(request.query_params.get("key"))
    except ValueError as exc:
        return details_panel.gap(request, str(exc))
    if key.media == Media.MOVIE:
        # A film has no season and no tabs, so a tab's address never names one.
        if episodes_only:
            return details_panel.gap(request, "Missing season")
        return await _film_details(request, user_id, key, settings)
    if season is None or row_season is None:
        return details_panel.gap(request, "Missing season")

    # Searched over everywhere the page can draw a row from — the viewer's own
    # list, this month's premieres, what this month settled, and back over what
    # earlier months settled — so a row the page drew is a row this route can
    # answer about, wherever the tracker happens to be holding it. It asks
    # lifecycle.find_shown_season rather than find_season because the latter is
    # written for a reconciliation and steps over the month under way's own
    # verdicts, which is exactly the case the modal reported "could not load" for:
    # a season finished this month has left the viewer's list and is not a
    # premiere, so all three of that search's places miss it.
    #
    # FROM THE MONTH ON SCREEN, NOT TODAY'S. The row names that month in its
    # address (templates/_distrakt_rows.html), and the search walks the viewer's
    # list, that month's premieres and what it and every month before it
    # settled. Asked from today's month instead, a premiere on a month still
    # ahead — every row an import files onto next month — was never searched,
    # and each one opened on "Not on your roster". Nothing is widened by it: the
    # search reads only this viewer's own records, whichever month it starts at.
    year, month = _viewed_month(request)
    placed = await lifecycle.find_shown_season(
        user_id, key, row_season, month=distrakt_store.month_key(year, month))
    if placed is None:
        return details_panel.gap(request, "Not on your roster")
    ids = placed.record.get("ids") or {}
    chosen = detail_source.choose(settings, ids)
    if chosen is None:
        return details_panel.gap(request, "Nothing here can describe this item.")
    source = chosen.source
    try:
        # See the calendar's own modal: with nobody reachable, what this
        # instance already holds beats a blank card, and None is the case where
        # it holds nothing either. A season the chosen service has no episodes
        # of is answered by the next service that does (detail_source.for_season).
        # A whole panel also pools every service's videos; a season tab draws
        # none, so it asks for none.
        describe = (metadata_panel.describe_season if episodes_only
                    else metadata_panel.describe_panel)
        chosen, details = await describe(settings, chosen, ids, Media.SHOW, season)
        source = chosen.source
        if details is None:
            return details_panel.gap(request, "Nothing here can describe this item.")
    except Exception:
        # A FAILURE IS SOMETHING THE SERVER DRAWS. A non-200 is not swapped
        # (static/js/boost.js's `noSwap`), so a status code here would leave the
        # panel on its loading line; and the service's own words are logged
        # rather than shown, because an upstream rate-limit message is not
        # something the reader can act on. Every source's failure is one case
        # now: this route can be answered by either of two of them, and passing
        # one service's status on meant catching one service's error type.
        logger.warning("Detail lookup failed for %s", source, exc_info=True)
        return details_panel.gap(request, "⚠️ Could not load details for this item.")
    # THE ANSWER CARRIES THE SERVICE'S OWN NAME FOR THE TITLE, and a record short
    # of it is being looked at from a payload that has it. This used to render
    # the stored value and throw the fresh one away, so a row written without a
    # name stayed without one for ever however often it was opened — and its
    # episode ticks kept falling back to the numeric id.
    #
    # NO EXTRA CALL IS MADE. `describe` above already asked, through the pooled,
    # rate-limited client every read in that package shares; this only stops
    # discarding what came back. The write is add-only (store.learn_ids), and it
    # is logged because needing it at all means something stored the record
    # without a name it had been handed.
    fresh_ids = (details.get("ids") or {}) if isinstance(details, dict) else {}
    learned = slug_repair.recoverable_names(ids, fresh_ids)
    if learned:
        await slug_repair.learn_and_log(
            user_id, key, learned, slug_repair.EVIDENCE_DETAIL_LOOKUP,
            str(placed.record.get("title") or ""))
        ids = {**ids, **learned}
    # AND EVERY ID THE TITLE STORE KNOWS beneath the row's (identity.every_id),
    # so a service a lookup by shared id found the show at gets its button and
    # its ticks though the row never named it.
    ids = await title_identity.every_id(Media.SHOW, ids)
    # THIS VIEWER'S OWN RECORD OF THE SEASON, read by identity rather than by
    # roster row: the same call the calendar's panel makes for a title this
    # person tracks, so the two surfaces cannot come to different conclusions
    # about who watched what. The ids handed over are the row's own, learned
    # ones included — the same map the outbound buttons are built from, so a
    # service with a working tick has a working button.
    # A PANEL OPENED IS A TITLE VIEWED (app/metadata/refresh.py).
    metadata_refresh.viewed(
        settings, [metadata_refresh.Wanted(str(Media.SHOW), {**ids, **fresh_ids}, season)],
        budget=metadata_refresh.PANEL_BUDGET)
    progress = await episode_progress.for_season(user_id, key, season, ids,
                                                  plays=True)
    if episodes_only:
        return details_panel.season_pane(request, details, media=str(Media.SHOW),
                                         season=season, progress=progress)
    # NO POSTER IS PASSED AND ONE IS STILL DRAWN. A roster row identifies a show
    # by its network logo and carries no picture of its own, so there is nothing
    # better to hand over than what the describing service already answered with —
    # which the panel falls back to on its own.
    return details_panel.panel(request, details, media=str(Media.SHOW), season=season,
                               title=str(placed.record.get("title") or ""),
                               # THE ROW'S OWN IDS, learned ones included — the
                               # same map the ticks are addressed by, so a service
                               # with a working tick has a working button.
                               links=detail_source.outbound_links(ids, Media.SHOW),
                               progress=progress,
                               # NO COUNT FROM THE ROW: its season is a tab of its
                               # own (details_panel.panel) and the earlier ones are
                               # the describing service's count — a season's number
                               # is not how many came before it (Simkl numbers a
                               # daily show's seasons by year).
                               # THE ROW, AND THE ROW'S SEASON, AND NOTHING ELSE.
                               # Everything this route looks up follows from the
                               # key, so a tab needs nothing more — and a
                               # parameter the caller invented must not be
                               # rendered back into the panel, which is the rule
                               # the tick links already follow.
                               carry=("key",),
                               # AND THE MONTH IT WAS FOUND FROM, so a tab asks
                               # the same search the panel did.
                               pinned={"row": str(row_season),
                                       "year": str(year), "month": str(month)})


async def _film_details(request: Request, user_id: int, key: ItemKey, settings) -> Response:
    """The details panel for one watched film on the tracker.

    THE ROW NEVER OPENED ONE: a film row was drawn without `data-details-open`,
    and this route answered only for a roster show and its season, so a film was
    the one row on the page that did nothing when pressed.

    THE SAME RULE AS A SHOW ROW ABOUT WHERE THE IDS COME FROM: the viewer's own
    record of watching the film (`_watched_film`), never the query string, so the
    lookup cannot be pointed at a title the page does not show. The title store
    adds the ids the other services know the film by (identity.known) — a play
    only Simkl reported carries Simkl's id and the key's, and TMDB describes it
    by the key's while the outbound buttons need the rest.

    NO TICKS AND NO TABS: a film is a play on a day, and its row says which. The
    panel says how many times it was watched and lists every play
    (episode_progress.for_film), as the calendar's panel on the same film does.
    The picture is the row's own, through the same `_row_pictures` that drew it.
    """
    year, month = _viewed_month(request)
    film = await _watched_film(user_id, key, distrakt_store.month_key(year, month),
                               watch_history.viewer_tz(settings))
    if film is None:
        return details_panel.gap(request, "Not among your watched films")
    known = await title_identity.known(str(key))
    ids = {key.match_source: key.match_id, **(known.ids if known is not None else {}),
           **(film.get("ids") or {})}
    chosen = detail_source.choose(settings, ids)
    if chosen is None:
        return details_panel.gap(request, "Nothing here can describe this item.")
    try:
        chosen, details = await metadata_panel.describe_panel(
            settings, chosen, ids, Media.MOVIE, None)
    except Exception:
        # Drawn rather than answered with a status, for the reason the show
        # path above gives.
        logger.warning("Detail lookup failed for %s", chosen.source, exc_info=True)
        return details_panel.gap(request, "⚠️ Could not load details for this item.")
    if details is None:
        return details_panel.gap(request, "Nothing here can describe this item.")
    metadata_refresh.viewed(
        settings, [metadata_refresh.Wanted(str(Media.MOVIE), {**ids, **(details.get("ids") or {})})],
        budget=metadata_refresh.PANEL_BUDGET)
    pictures, _ = await _row_pictures(user_id, [], [{"key": str(key), "ids": ids}])
    return details_panel.panel(
        request, details, media=str(Media.MOVIE), season=None,
        title=str(film.get("title") or ""), poster=pictures.get((str(key), None), ""),
        # The row's ids first and the answer's beside them, as the rankings board
        # builds its film panel's buttons: which services know a title is a fact
        # about the row.
        links=detail_source.outbound_links({**ids, **(details.get("ids") or {})},
                                           Media.MOVIE),
        progress=await episode_progress.for_film(user_id, key, ids),
        carry=("key",))


async def _watched_film(user_id: int, key: ItemKey, month_key: str, tz) -> dict | None:
    """The viewer's own record of watching `key`: the films the month on screen
    draws from the plays, else its frozen snapshot of them — the two places a
    film row on the page can have come from (_distrakt_month_payload). None when
    the viewer has no such film."""
    film = next((film for film in await watch_history.films_in_month(user_id, month_key, tz)
                 if str(film.get("key")) == str(key)), None)
    if film is not None:
        return film
    doc = await distrakt_store.load_month(user_id, month_key)
    return next((movie for movie in (doc or {}).get("movies") or []
                 if str(movie.get("key")) == str(key)), None)


async def _post_link_choices(user_id: int) -> dict:
    """What the announcement post's two selectors offer and which entries are
    currently chosen.

    ONLY FORMS THAT WOULD ACTUALLY RESOLVE ARE OFFERED — an entry that silently
    produces no link is worse than not being there — and with nothing publishable
    at all the selectors are not drawn, because the post omits the link. That
    decision, and the human names for the three kinds, used to live in the
    browser beside `share_links.PREFERRED_KINDS`, which names the same three for
    code; this is the one place they are named for people.
    """
    payload = await _share_link_payload(user_id)
    available = payload["available"]
    return {
        "usable": not payload["base_url_missing"] and any(available.values()),
        "kinds": [(kind, label) for kind, label in share_links.KIND_LABELS.items()
                  if available.get(kind)],
        "kind": payload["kind"] or "",
        "endpoint": payload["endpoint"] or "",
        "preferred_label": share_links.KIND_LABELS.get(payload["preferred_kind"],
                                                payload["preferred_kind"]),
    }


@guard.post("/api/distrakt/emoji", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_emoji(request: Request):
    """Save ONE network's Discord emoji code, from the field on a row.

    DISTRAKT_APPROVED rather than ADMIN: the map is this account's own and
    decides how this account's Discord posts render (distrakt/prefs.py).

    ONE KEY, IN A TRANSACTION (prefs.set_network_emoji), so two tabs editing two
    networks keep both. An empty code puts the network back on the default.

    THE ANSWER IS SMALL AND OUT OF BAND: every row's cell for that network, and
    both posts rendered again from the month's kept inputs with the new map
    (post_memo) — a code is edited in order to be posted, so a post copied after
    the edit has to carry it. Nothing else on the page depends on the code, so
    the month is not worked out again for it. Where nothing is kept for this
    month (a restart since it was drawn), the page is asked to fetch its month
    instead, which is the one answer that still brings the posts.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    network = str(data.get("network") or "").strip()
    if not network or len(network) > prefs.MAX_NETWORK_LENGTH:
        return _month_refusal(request, "That isn't a network this page shows.")
    emojis, default_emoji = await prefs.set_network_emoji(user.user_id, network,
                                                          data.get("code"))
    year, month = _viewed_month(request)
    kept = post_memo.recall(user.user_id, distrakt_store.month_key(year, month))
    post1, post2 = (discord_fmt.render_posts(kept, emojis, default_emoji)
                    if kept else (None, None))
    response = templates.TemplateResponse(request, "_distrakt_emoji_answer.html", {
        "request": request,
        "network": network,
        "month_query": f"?year={year}&month={month}",
        "post1": post1, "post2": post2,
        **_emoji_context(emojis, default_emoji, await logos.known([network]), user.is_admin),
    })
    return response if kept else _and_the_month(response)


@guard.post("/api/distrakt/feature", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_feature(request: Request):
    """A row's star: feature one of the month's premieres on the picture a share
    link of the month unfurls into, or stop featuring it
    (app/calendar/share_highlights.py).

    THE ANSWER IS SMALL AND OUT OF BAND, as a saved emoji code's is: every star
    on the month and the line counting them (_distrakt_feature_answer.html),
    drawn from the month the page was drawn from (post_memo) — a feature changes
    no row's counts or bucket and no post, so the month is not worked out again.
    Where nothing is kept for the month (a restart since it was drawn), the
    month's records say what it premiered and the whole month is the answer,
    which is the one that still draws every star — and which keeps the month for
    the next press.

    THAT ANSWER SAYS WHERE IT GOES. The star is `hx-swap="none"`, and htmx drops
    a "none" swap's main content: only what is out of band lands. The whole
    month's stars are drawn in place, not out of band, so without HX-Retarget /
    HX-Reswap the highlight was saved while the star stayed hollow and the line
    unchanged until a reload — on every tab left open across a deploy. They aim
    it where every other month answer goes (`#distraktShowList`, as
    _distrakt_rows.html's `month_post` controls do).

    THE MOST A MONTH MAY FEATURE IS DECIDED WHERE IT IS WRITTEN
    (share_highlights.feature, in one transaction). The page disables the other
    stars at the most, so a refusal here is two tabs pressing at once, and it is
    said in a line with every star redrawn as it now stands.
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    year, month = _viewed_month(request)
    try:
        key = str(parse_item_key(data.get("key")))
    except ValueError:
        return _month_refusal(request, "That isn't a show this month premiered.")
    on = data.get("on") is True
    kept = post_memo.recall(user_id, distrakt_store.month_key(year, month))
    featurable = (_featurable(kept) if kept is not None
                  else await _month_premiere_keys(user_id, year, month))
    if key not in featurable:
        return _month_refusal(request, "That isn't a show this month premiered.")
    written = await share_highlights.feature(user_id, year, month, key, on, eligible=featurable)
    message = (f"This month’s share picture already features {share_highlights.MAX_HIGHLIGHTS} "
               "shows — unstar one first." if written.full else "")
    if kept is None:
        settings = await viewer.settings_for_user(user_id)
        answer = await _month_answer(request, user_id, year, month, settings,
                                     message=message, ok=not written.full)
        answer.headers["HX-Retarget"] = "#distraktShowList"
        answer.headers["HX-Reswap"] = "innerHTML swapEmpty:false"
        return answer
    return templates.TemplateResponse(request, "_distrakt_feature_answer.html", {
        "request": request,
        "month_query": f"?year={year}&month={month}",
        "message": message, "message_ok": not written.full,
        **_feature_context(featurable, written.featured),
    })


@guard.post("/api/distrakt/emoji-default", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_emoji_default(request: Request):
    """Save the code a network with none of its own posts as, from the settings
    dialog's field. Empty means the app's own default (prefs.set_default_emoji).

    THE FIELD COMES BACK OUT OF BAND, and the month is asked to fetch
    itself: every network without a code of its own, on every row and in both
    posts, changes with the default, which is the whole month's markup — and a
    default changes rarely enough that the refetch is the right cost.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    _emojis, default_emoji = await prefs.set_default_emoji(user.user_id, data.get("code"))
    year, month = _viewed_month(request)
    return _and_the_month(templates.TemplateResponse(request, "_distrakt_emoji_default_answer.html", {
        "request": request, "default_network_emoji": default_emoji,
        "month_query": f"?year={year}&month={month}",
    }))


async def _settings_answer(request: Request, user_id: int, settings, section: str,
                           message: str = "", **notes) -> Response:
    """One section of the tracker settings dialog, drawn from what is stored now.

    A SAVE ASKS THE PAGE TO FETCH ITS MONTH AGAIN (`_and_the_month`): every
    control here changes what the rows count or are measured against, and a
    recomputed month inside this answer would spend a season lookup per listed
    title in a response nobody asked a month of. A REFUSAL DOES NOT — nothing
    changed — and says why as a sentence in its section, at 200, because a
    non-200 is never swapped.
    """
    response = templates.TemplateResponse(request, "_distrakt_settings_answer.html", {
        "request": request, "section": section,
        "panel": await tracker_settings.load(user_id, settings),
        "order_kind": section, "order_message": message, "retired_message": message,
        **notes,
    })
    return response if message else _and_the_month(response)


@guard.post("/api/distrakt/settings/order/{kind}", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_settings_order(kind: str, request: Request):
    """Move one service a place up or down in one of the settings dialog's two
    lists — which linked tracker decides a season, and which catalogue a season's
    episode total is asked of — and answer with that list.

    WHICH CATALOGUE IS ASKED CHANGES WHO IS ASKED AND NOTHING ELSE: a frozen
    month keeps the totals it recorded, and the details panel is not this order's
    (tracker_settings.move and sources/prefs.py's `totals_order` say why).
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    settings = await viewer.settings_for_user(user_id)
    source, direction = str(data.get("source") or ""), str(data.get("direction") or "")
    message = await tracker_settings.move(user_id, settings, kind, source, direction)
    # A list this version does not have is answered as the first one's section,
    # which is where its sentence is drawn.
    section = kind if kind in tracker_settings.ORDER_FIELDS else "tracker_order"
    return await _settings_answer(request, user_id, settings, section, message,
                                  order_moved="" if message else f"{kind}:{source}-{direction}")


@guard.post("/api/distrakt/settings/retired", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_settings_retired(request: Request):
    """State which services' stored numbers this account no longer counts, from
    the dialog's boxes (`counted:<service>`, each with a hidden "0" before it so
    an unticked box is mentioned rather than absent)."""
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    prefix = "counted:"
    mentioned = {key[len(prefix):]: route_params.ticked(value)
                 for key, value in data.items() if key.startswith(prefix)}
    settings = await viewer.settings_for_user(user_id)
    message = await tracker_settings.set_retired(user_id, mentioned)
    return await _settings_answer(request, user_id, settings, "retired", message)


@guard.get("/distrakt/fragments/history-reading", AuthLevel.DISTRAKT_APPROVED)
async def distrakt_history_reading(request: Request):
    """The history section's status block, drawn again — what it asks for every
    two seconds while one of the viewer's long reads runs. In process alone
    (history_passes.progress): it reads no table and asks no service, so asking
    often costs nothing, and the block drawn once every read has ended asks no
    more.

    `where=month` is the block beside a month held for a first read
    (_distrakt_month.html): once no read of the viewer's runs, its answer takes
    the block away and has the month fetch itself again (`_and_the_month`), which
    then draws what the finished read says — or, where it could not finish, the
    month as it stood with that said."""
    user_id = await _distrakt_user_id(request)
    settings = await viewer.settings_for_user(user_id)
    panel = tracker_settings.Reading(tracker_settings.reading_now(user_id, settings))
    month_query = ""
    if request.query_params.get("where") == "month":
        year, month = _viewed_month(request)
        if not panel.reading:
            return _and_the_month(HTMLResponse('<div id="monthReading" hidden></div>'))
        month_query = f"?year={year}&month={month}"
    return templates.TemplateResponse(request, "_distrakt_history_reading.html", {
        "request": request,
        "panel": panel,
        "month_query": month_query,
    })


@guard.post("/api/distrakt/history/reread", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_history_reread(request: Request):
    """Read the viewer's whole history again from every linked service a pass
    reads, behind the answer, and say whether it started — the settings dialog's
    "Re-read my whole history". A service whose first read, or another pass, is
    still running is named rather than queued behind it."""
    user_id = await _distrakt_user_id(request)
    await authz.json_body(request)
    settings = await viewer.settings_for_user(user_id)
    started, busy = await history_passes.reread_whole(settings, user_id)
    message = tracker_settings.reread_sentence(started, busy)
    return await _settings_answer(request, user_id, settings, "history", message,
                                  history_message=message)


# ---------------------------------------------------------------------------
# deleting a source's history: Replace and Forget, each pressed twice
# ---------------------------------------------------------------------------
# THE FIRST PRESS ONLY ASKS. It names the source and nothing else, writes
# nothing, and is answered with the second-press dialog (_second_press.html)
# carrying a token sealed for exactly what it asked about (app/auth/second_press.py).
# THE SECOND PRESS carries that token, and the token is the only thing that lets a
# request delete: it must still name this viewer, this act, this source, the same
# accounts and the same number of plays, read again now. Anything else is asked
# again or refused, and deletes nothing.

_WATCH_HISTORY = history_forgetting.CONSEQUENCE.name


def _plays(count: int) -> str:
    return f"{count:,} play{'' if count == 1 else 's'}"


def _second_step(request: Request, year: int, month: int, step: dict) -> Response:
    """The "are you sure?" a first press is answered with, and nothing else."""
    return templates.TemplateResponse(request, "_distrakt_history_step.html", {
        "request": request, "step": step, "month_query": f"?year={year}&month={month}"})


@guard.post("/api/distrakt/history/replace", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_history_replace(request: Request):
    """The answer to "your account at <service> changed — replace its history?".

    First press (`source` alone): the question again, as "are you sure?", into
    the row's own slot. Second press (`source` and the token, `confirm`): the
    old account's plays deleted in bounded turns, its first read of the new
    account started behind the answer, and the month drawn again."""
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    source = str(data.get("source") or "")
    asked = next((question for question in await history_forgetting.replacing(user_id)
                  if question.source == source), None)
    year, month = _viewed_month(request)
    settings = await viewer.settings_for_user(user_id)
    if asked is None:
        # Answered already, in another tab, or the link changed again.
        return await _month_answer(request, user_id, year, month, settings,
                                   message="There is nothing to replace any more.", ok=False)
    press = second_press.Press(user_id, "replace", source, asked.accounts,
                               {_WATCH_HISTORY: asked.count})
    token = str(data.get("confirm") or "")
    if not token or not second_press.holds(token, press):
        label = providers.history_sources()[source].label
        return _second_step(request, year, month, step={
            "id": f"replaceAsk-{source}", "kind": "replace", "source": source,
            "token": second_press.mint(press),
            "heading": f"Replace your {label} history?",
            "sentence": (("That question has expired or changed; here it is as it stands. "
                          if token else "")
                         + f"{_plays(asked.count)} read from your previous {label} account "
                         f"will be deleted here, and your {label} account's whole history "
                         "read in their place. This can't be undone."),
            "detail": (f"{label} keeps the old account's own copy. The new history takes a "
                       "minute or two to read, and the page carries on meanwhile."),
            "confirm": "Replace"})
    gone = await history_forgetting.replace(settings, user_id, source)
    label = providers.history_sources()[source].label
    return await _month_answer(
        request, user_id, year, month, settings,
        message=f"Deleted {_plays(gone)}; reading your {label} history now.")


@guard.post("/api/distrakt/history/forget", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_history_forget(request: Request):
    """"Forget <service>'s history" from the settings dialog, for a service the
    viewer has unlinked and is done with: every play it left here deleted, and no
    other source's touched — the app's own plays and every other service's stay.

    First press (`source` alone): "are you sure?", into the history section's
    slot. Second press (with the token, `confirm`): deleted in bounded turns, and
    the section and the month drawn again. Retire is the other answer to a
    service left behind, and it deletes nothing."""
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    source = str(data.get("source") or "")
    settings = await viewer.settings_for_user(user_id)
    linked = {str(row["provider"]) for row in await auth.list_identities(user_id)}
    held = dict(await history_forgetting.forgettable(user_id, linked))
    if source not in held:
        message = "There is nothing of that service's to forget."
        return await _settings_answer(request, user_id, settings, "history", message,
                                      history_message=message)
    sweep = (await history_passes.sweeps(user_id)).get(source)
    press = second_press.Press(user_id, "forget", source,
                               (sweep.account_id if sweep else "",), {_WATCH_HISTORY: held[source]})
    token = str(data.get("confirm") or "")
    if not token or not second_press.holds(token, press):
        year, month = _viewed_month(request)
        label = providers.history_sources()[source].label
        return _second_step(request, year, month, step={
            "id": f"forgetAsk-{source}", "kind": "forget", "source": source,
            "token": second_press.mint(press),
            "heading": f"Forget your {label} history?",
            "sentence": (("That question has expired or changed; here it is as it stands. "
                          if token else "")
                         + f"{_plays(held[source])} read from {label} will be deleted here. "
                         "This can't be undone."),
            "detail": (f"{label} keeps its own copy; getting it back means linking it again "
                       "and reading it all again. Nothing from any other service is touched."),
            "confirm": "Forget"})
    gone = await history_forgetting.forget(user_id, source)
    label = providers.history_sources()[source].label
    message = f"Deleted {_plays(gone)} of your {label} history."
    # A section answered with no refusal also asks the page for its month again
    # (`_settings_answer`): the rows that counted these plays count them no more.
    return await _settings_answer(request, user_id, settings, "history", "",
                                  history_message=message, history_ok=True)


async def _watchlists_answer(request: Request, user_id: int, settings, *,
                             panel_oob: bool) -> Response:
    """The list switches' pill and panel, drawn from what is stored now."""
    return templates.TemplateResponse(request, "_distrakt_watchlists_answer.html", {
        "request": request, "panel_oob": panel_oob,
        "switches": await watchlist_writes.switches(user_id, settings),
    })


@guard.post("/api/distrakt/watchlist", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_watchlist(request: Request):
    """Switch the tracker's writes to one service's list on or off, from its box
    in the header's list panel.

    ON WRITES EVERYTHING ALREADY ON THE TRACKER, and not here: the pass every
    tracker request ends with (`_owe_watchlist_pass`) runs once this answer has
    gone, finds every show owed, and writes them in one batch. The answer says
    so, and the panel asks for itself again until the writing is done. OFF stops
    future writes and changes nothing at the service.

    ONLY A SERVICE THE PANEL OFFERS, and on only through a live link: a switch
    left on after its link went can be turned off, never on.
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    settings = await viewer.settings_for_user(user_id)
    offered = {switch.source: switch
               for switch in await watchlist_writes.switches(user_id, settings)}
    chosen = offered.get(str(data.get("source") or ""))
    on = route_params.ticked(data.get("on"))
    if chosen is None or (on and not chosen.linked):
        return _month_refusal(request, "That service's list can't be written from here.")
    await watchlist_writes.switch(user_id, chosen.source, on)
    return await _watchlists_answer(request, user_id, settings, panel_oob=True)


@guard.get("/distrakt/fragments/watchlists", AuthLevel.DISTRAKT_APPROVED)
async def watchlists_fragment(request: Request):
    """The list panel again, asked for by itself while a write is under way —
    see templates/_distrakt_watchlists.html. Reading it starts a pass like any
    tracker request, which is harmless: a pass with nothing owed asks nobody."""
    user_id = await _distrakt_user_id(request)
    settings = await viewer.settings_for_user(user_id)
    return await _watchlists_answer(request, user_id, settings, panel_oob=False)


async def _network_tmdbs(user_id: int, month_key: str, network: str) -> list[int]:
    """The TMDB ids of titles on `network` that this viewer's month shows — the
    lookup a network's logo is found by (TMDB lists a show's networks, not a
    network's logo by name), as many as a look-up tries (logos.TITLES_TRIED). From
    what is stored, the month's records and the viewer's own list, the two things
    the page's rows are drawn from."""
    doc = await distrakt_store.load_month(user_id, month_key) or {}
    found: list[int] = []
    for rec in [*(doc.get("shows") or []), *await distrakt_store.user_records(user_id)]:
        if (rec.get("network") or "") == network:
            try:
                tmdb = int((rec.get("ids") or {}).get("tmdb") or 0)
            except (TypeError, ValueError):
                continue
            if tmdb > 0 and tmdb not in found:
                found.append(tmdb)
    return found[:logos.TITLES_TRIED]


_RECHECK_SAID = {
    logos.Recheck.FOUND: ("Made {network}'s logo again.", True),
    logos.Recheck.KEPT: ("No new logo for {network} could be made, so the old one is kept.", False),
    logos.Recheck.MISSING: ("TMDB has no usable logo for {network}.", False),
    logos.Recheck.UNANSWERED: ("TMDB could not be asked just now, so {network}'s logo is "
                               "unchanged.", False),
}


@guard.post("/api/distrakt/network-logo", AuthLevel.ADMIN)
async def api_distrakt_network_logo(request: Request):
    """Resolve a network's logo again, from the ↻ under a row's emoji code.

    ADMIN: a network's logo is the instance's, shared by every viewer and every
    calendar card, and resolving one spends the instance's TMDB key.

    THE ANSWER IS EVERY ROW'S BADGE AND CODE CELL FOR THAT NETWORK, OUT OF BAND,
    drawn from the table as it now stands (_emoji_context), plus a line saying what
    happened. A recheck that comes out with no logo while the network has one keeps
    it (logos.recheck), and says so.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    network = str(data.get("network") or "").strip()
    if not network or len(network) > prefs.MAX_NETWORK_LENGTH:
        return _month_refusal(request, "That isn't a network this page shows.")
    year, month = _viewed_month(request)
    tmdbs = await _network_tmdbs(user.user_id, distrakt_store.month_key(year, month), network)
    if not tmdbs:
        return _month_refusal(request, f"Nothing on this month names a TMDB id for {network}, "
                                       "so its logo can't be looked up.")
    sentence, ok = _RECHECK_SAID[await logos.recheck(await load_settings(), network, tmdbs)]
    emojis, default_emoji = await distrakt_store.get_emoji_prefs(user.user_id)
    return templates.TemplateResponse(request, "_distrakt_logo_answer.html", {
        "request": request, "network": network,
        "month_query": f"?year={year}&month={month}",
        "message": sentence.format(network=network), "message_ok": ok,
        **_emoji_context(emojis, default_emoji, await logos.known([network]), user.is_admin),
    })


@guard.get("/api/distrakt/network-logo/download", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_network_logo_download(request: Request):
    """A network's logo as the PNG a Discord emoji is made from, saved as a file —
    the ⬇ under a row's emoji code.

    THE ONE PLACE A LOGO IS COMPOSITED. A badge is the logo drawn through the
    image proxy; Discord wants a 128px PNG with the logo on a rounded plate, which
    the proxy cannot make, so it is made here when asked and kept nowhere
    (logos.download_tile). The network travels as a name, a REFERENCE the server
    resolves in its own table: no logo address from the request is ever fetched.
    """
    network = (request.query_params.get("network") or "").strip()
    if not network or len(network) > prefs.MAX_NETWORK_LENGTH:
        return Response(status_code=404)
    png = await logos.download_tile(network)
    if png is None:
        return Response(status_code=404)
    return Response(png, media_type="image/png", headers={
        "Content-Disposition": f'attachment; filename="{logos.slug(network)}.png"',
        "Cache-Control": "private, max-age=3600"})


@guard.post("/api/distrakt/remove", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_remove(request: Request):
    """The ✕ on a row: TAKE IT OFF THE MONTH IT IS ON, and off the viewer's list
    as well when that month is the one under way.

    WHICH IS THE WHOLE RULE, and it falls straight out of where things are stored.
    A month holds premiere records and settled verdicts (store.MONTH_KINDS); the
    viewer's list holds what they are part-way through and belongs to no month at
    all (store.USER_KINDS). A row on screen is therefore one of the month's or one
    of the list's, and the list's only ever appear on the month under way — so
    those two are the only places a ✕ can need to reach.

    IT USED TO REACH INTO EVERY MONTH AT ONCE, and that was the thinking that a
    removal should also withdraw the announcement that you had meant to watch it.
    The cost of that convenience was not local: MEASURED on a live account,
    September was full of wrongly-dated completions, and cleaning them off
    September took August — imported minutes earlier, correct, and never opened —
    from six records to one. Every ✕ on September deleted August's record of the
    same season. Tidying one month could destroy another's, which is the opposite
    of what a record is for. Going back to the premiere month to remove it there
    too is the cheaper price by a wide margin.

    A MONTH THAT IS OVER NEVER TOUCHES THE LIST. Its rows are verdicts, the list is
    a fact about the person rather than about any month, and nothing drawn on a
    past month came from it.
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    year, month = _viewed_month(request)
    try:
        key, season = _row_target(data)
    except RequestError as exc:
        return _month_refusal(request, str(exc))
    month_key = distrakt_store.month_key(year, month)
    # Said BEFORE anything is removed, for the reason watchlist_writes.expect
    # gives, and taken back below if nothing was. The pass undoes the app's own
    # write at a service only if this was the show's last season on the tracker.
    # A month that is over holds history rather than anything on the tracker, so
    # a ✕ there corrects a record and takes nothing off the tracker.
    standing = distrakt_store.month_standing(month_key, clock.today())
    departing = (None if standing is distrakt_store.MonthStanding.PAST
                 else _departing(request, user_id, key, watchlist_writes.Departure.REMOVE))
    # The named month's records, whatever kind they are, and no other month's.
    # Asked of the MONTH rather than of whether it was frozen, for the reason
    # api_distrakt_add gives: a past month the rollover never reached is over just
    # the same, and a removal is not the place to discover that.
    gone = await distrakt_store.remove_season_from_month(user_id, month_key, key, season)
    if standing is distrakt_store.MonthStanding.CURRENT:
        # AND THE VIEWER'S LIST, because the month under way is the one page that
        # draws it. Not folded into the line above with `or`: the list has to be
        # asked either way, or a row that lives ONLY there — a season being kept up
        # with that this month never announced — would answer 404 and stay put.
        dropped = await distrakt_store.remove_user_record(user_id, key, season)
        gone = gone or dropped
    if not gone:
        if departing is not None:
            watchlist_writes.withdraw(user_id, departing)
        return _month_refusal(request, "Show/season not found in that month")
    if standing is distrakt_store.MonthStanding.CURRENT:
        # Off the tracker, so the viewing it was in hand for is answered, and a
        # Refresh re-reading the month does not ask about it (lifecycle.departed).
        # A month that is over corrects a record and ends no viewing.
        await lifecycle.departed(user_id, key, season)
    # A show no longer premiering on the month is no longer featured on its share
    # picture: its star went with its row, and a highlight nobody can see would
    # keep a tile — and a place among the most a month may feature — for good.
    await share_highlights.keep_only(user_id, year, month,
                                     await _month_premiere_keys(user_id, year, month))

    settings = await viewer.settings_for_user(user_id)
    return await _month_answer(
        request, user_id, year, month, settings,
        message="Taken off this month" if month_key < _this_month() else "Removed")


def _search_hit_payload(hit: title_search.MergedSearchHit) -> dict:
    """One merged search hit as the add flow's results row is built from.

    THE ONE PLACE A `MergedSearchHit` BECOMES THE ROW: the fragment template
    (templates/_distrakt_search_results.html) draws both the row's text and the
    data attributes the pick reads back off it from this same dict, so there is
    no second statement of what a search hit is for the two to drift apart on.

    `key` TRAVELS AS THE SAME FLAT STRING every other route hands the client
    (see app/distrakt/store.py's `normalize_show`) — None when no source could
    name this title in a shared id space, which is the caller's cue that
    clicking it has to resolve one before an add is offered (see
    app/providers/base.py's SeasonsAnswer and this file's api_distrakt_seasons).
    `source_ids` names both which sources found it (the marks) and, per source,
    the id a season lookup calls back with — see MergedSearchHit's own
    docstring for why one field carries both.

    `title_key` IS HOW A ROW NAMES ITSELF when it came from the stored calendar
    rather than from a service just now — see `_named_pick` for the two ways a
    pick is named and why they differ.
    """
    return {
        "key": str(hit.key) if hit.key is not None else None,
        "title_key": hit.title_key,
        "season": hit.season,
        "source_ids": {str(source): source_id for source, source_id in hit.source_ids.items()},
        "ids": hit.ids,
        "title": hit.title,
        "year": hit.year,
        "network": hit.network,
        "runtime": hit.runtime,
        "overview": hit.overview,
        # Through the image proxy HERE, where a hit becomes something a browser
        # draws: the Content-Security-Policy admits no other image host, and
        # the hit carries the service's own address for the reason
        # SearchHit.poster gives.
        "poster": proxied_image(hit.poster) or "",
    }


def _unkeyable_reason(media: Media, ids: dict, title: str) -> str | None:
    """`UnkeyableRecord`'s own sentence for a title the tracker cannot file, or
    None when it can.

    ONE SOURCE OF TRUTH FOR THE REFUSAL, asked BEFORE an add is offered as well
    as at the add itself. `record_key` is what decides whether a title has an id
    the tracker can key on (app/providers/base.py's MATCH_SOURCES is why some do
    not), and its message is what every surface says about it — this file's
    season lookup, the film search's disabled row, and api_distrakt_add's 400.
    Editing that sentence changes all three, which is the point of asking the
    question here rather than writing a second version of the answer.
    """
    try:
        distrakt_store.record_key({"media": media, "ids": ids, "title": title})
    except distrakt_store.UnkeyableRecord as exc:
        return str(exc)
    return None


async def _named_pick(settings, media: Media, named, *,
                      cached_only: bool) -> title_search.Pick | None:
    """The search result `named` names, resolved from what a SERVICE said, or
    None when nothing this instance holds answers to that name.

    TWO WAYS TO NAME A RESULT, ONE PER HALF OF THE SEARCH, and neither carries a
    title. A row a service answered just now names its query and its place in
    that answer (`q`, `i`), and the answer is re-read from where the search
    stored it (title_search.resolve_pick) — it may have no shared identity to be
    named by until it is looked up. A row read from the title store names the
    identity it is stored under (`t`, a title key), and the title, the ids and
    the network are read back out of the rows the services wrote
    (metadata/typed_search.py's stored_title) — so a key this instance does not
    hold is a refusal, never a title built from what the page sent. Either way
    the per-title season lookup then runs exactly as it always has
    (title_search.pick_from_hit), and the season the result names is the title
    store's (metadata.picked).

    `named` IS WHAT THE REQUEST CARRIED — a GET's query parameters or a POST's
    JSON body — because the fragment that draws the season picker and the add
    that follows it name the same result the same way.
    """
    title_key = str(named.get("t") or "")
    if title_key:
        hit = await typed_search.stored_title(title_key, media)
        if hit is None:
            return None
        return await metadata.picked(
            await title_search.pick_from_hit(settings, hit, cached_only=cached_only))
    return await metadata.picked(await title_search.resolve_pick(
        settings, media, str(named.get("q") or ""), named.get("i"),
        title_search.SearchRef.named(named), cached_only=cached_only))


def _pick_reference(named) -> dict:
    """Exactly what named a search result — `t` for a row read from the stored
    calendar; `q` and `i` for one a service answered, with the search's own
    reference (`also`, `pages` — title_search.SearchRef) where it has one — and
    nothing else, for a request that has to name the same result again (the
    season buttons, the re-watch question's two answers).

    ONE SPELLING, because a second one went stale: the re-watch answers were
    re-posting `q` and `i` alone after the typed list began naming its rows by
    `t`, so answering the question about a title picked from that list named
    nothing and was refused as an expired search."""
    if named.get("t"):
        return {"t": str(named["t"])}
    return {"q": str(named.get("q") or ""), "i": named.get("i", ""),
            **title_search.SearchRef.named(named).fields()}


def _pick_gone(named) -> str:
    """What to say when `_named_pick` finds nothing — which of the two ways the
    result was named says what went away, and so what to do about it."""
    if named.get("t"):
        return "That title is no longer stored here — search for it again."
    return "That search has expired — search for it again."


def _search_rows(hits, media: Media) -> list[dict]:
    """The merged hits as the results fragment's row contexts.

    A FILM HIT WITH NO SHARED ID IS REFUSED HERE AND A SHOW HIT IS NOT, and the
    asymmetry is the flows' own rather than an inconsistency. Clicking a show
    hit already pays for a per-title lookup — the season list — and that lookup
    resolves the ids a search left out, so the show path can afford to find out
    on the click (see api_distrakt_seasons). A film has no season to pick and so
    no click that already spends a round trip, which would leave the refusal to
    the add attempt itself; saying it on the row instead costs one key
    resolution per hit and no request at all.
    """
    rows = []
    for hit in hits:
        row = _search_hit_payload(hit)
        row["unkeyable"] = (_unkeyable_reason(media, hit.ids, hit.title)
                            if media is Media.MOVIE and hit.key is None else None)
        rows.append(row)
    return rows


async def _search_fragment(request: Request, media: Media):
    """One submitted catalogue search as the results list the add modal swaps in.

    A VIEW, NOT AN API, following the ranker's own fragments: it answers with
    the rows and nothing else, so the browser has no second copy of what a
    search hit looks like to keep in step with `_search_hit_payload`.

    WHO IS ASKED IS EVERY BOX'S ANSWER (title_search.search): the catalogue
    searched by default, and each service this viewer added from the list's own
    "also search" controls, named in the request by reference (`also`, with
    `pages` for "more"). A default catalogue with no credential is said in the
    list rather than replaced, and a name this viewer may not add is refused
    there. Adding what it finds is a separate act with its own gate.

    ONE SOURCE FAILING IS NOT THE SEARCH FAILING — the merge returns who could
    not be asked alongside what the rest found, and the fragment says so quietly
    above results that are still real.
    """
    settings = await viewer.settings_for_user(await _distrakt_user_id(request))
    query = request.query_params.get("q", "")
    ref = title_search.SearchRef.named(request.query_params)
    year, month = _viewed_month(request)
    context = {"request": request, "media": str(media), "hits": [], "failed": [],
               "typed": False, "controls": None, "refused": "",
               # Each row carries its own request, so it needs to be able to spell
               # one: the query and the search's reference name the search to read
               # back, and the month is the one an add would land in.
               "query": query, "search_ref": ref.fields(),
               "month_query": f"?year={year}&month={month}"}
    try:
        outcome = await title_search.search(settings, media, query, ref)
    except providers.UnknownSearchService as exc:
        context["refused"] = str(exc)
    else:
        context["hits"] = _search_rows(outcome.result.hits, media)
        context["failed"] = sorted(str(source) for source in outcome.result.failed)
        context["controls"] = outcome.controls()
    return templates.TemplateResponse(request, "_distrakt_search_results.html", context)


# How many stored titles one keystroke lists. Past this a person is still
# typing, not choosing, and a longer list is a slower one to read.
STORED_RESULT_LIMIT = 20


async def _stored_fragment(request: Request, media: Media):
    """The titles this app already knows that match what is being TYPED, as the
    same results list a submitted search swaps in.

    TYPING READS STORAGE AND NOTHING ELSE; ENTER ASKS THE SERVICES. Every title
    the title store holds is in reach of an index read
    (metadata/typed_search.py's titles_matching), which is cheap enough to run as
    somebody types; asking a service spends somebody else's rate limit and is
    left to a deliberate act, the form's own submit (`_search_fragment`). So this
    builds no per-viewer settings at all — building them can refresh a token,
    which is a request — and it is not counted against anything.

    UNFILTERED, because adding a show is not asking where it is on somebody's
    calendar: a title a viewer's filters hide, or that only another viewer's
    month loaded, is still one they can add.

    A ROW NAMES ITSELF BY THE IDENTITY IT IS STORED UNDER, and the season picker
    and the add read the title back out of storage by it (`_named_pick`).
    """
    query = request.query_params.get("q", "")
    year, month = _viewed_month(request)
    hits = await typed_search.titles_matching(query, media, STORED_RESULT_LIMIT)
    return templates.TemplateResponse(request, "_distrakt_search_results.html", {
        "request": request, "media": str(media), "hits": _search_rows(hits, media),
        "failed": [], "typed": True, "controls": None, "refused": "", "search_ref": {},
        # Under the shortest query the calendar's own search accepts there is
        # nothing to say yet — not "no matches", which would be an answer to a
        # question nobody has finished asking.
        "too_short": typed_search.too_short(query),
        "query": query, "month_query": f"?year={year}&month={month}"})


@guard.get("/distrakt/fragments/search", AuthLevel.DISTRAKT_APPROVED)
async def distrakt_search_fragment(request: Request):
    """Show search for the add flow, merged across every catalogue this search
    asks (app/providers/title_search.py's `search`). See `_search_fragment`
    for what it renders and why it is a fragment rather than JSON."""
    return await _search_fragment(request, Media.SHOW)


@guard.get("/distrakt/fragments/search-stored", AuthLevel.DISTRAKT_APPROVED)
async def distrakt_stored_search_fragment(request: Request):
    """The show box's as-you-type list: stored titles only, no service asked.
    See `_stored_fragment`."""
    return await _stored_fragment(request, Media.SHOW)


@guard.get("/distrakt/fragments/search-movie-stored", AuthLevel.DISTRAKT_APPROVED)
async def distrakt_stored_movie_search_fragment(request: Request):
    """The film box's as-you-type list: stored films only, no service asked.
    Its own route beside the show one for the reason the two submitted searches
    are (distrakt_movie_search_fragment). See `_stored_fragment`."""
    return await _stored_fragment(request, Media.MOVIE)


@guard.get("/distrakt/fragments/search-movie", AuthLevel.DISTRAKT_APPROVED)
async def distrakt_movie_search_fragment(request: Request):
    """Film search for the add-a-film flow, merged across every catalogue this
    search asks (app/providers/title_search.py's `search`) — the same
    machinery the show search uses, media-parameterized to MOVIE.

    ITS OWN ROUTE RATHER THAN A MEDIA FLAG ON THE SHOW SEARCH, and the reason
    is not that the payloads differ — it is that a show and a film MEAN
    different things and change for different reasons, which is the test for
    what may not be collapsed into one unit. A SHOW IS ADDED TO BE TRACKED AS
    ITS EPISODES AIR: it goes onto the viewer's own list or becomes a month's
    premiere record, and the point of adding it is everything that happens
    afterwards — which is why it needs a season picker, a show search hit
    being incomplete without one. A FILM IS RECORDED AS ALREADY WATCHED: it
    goes straight into the month as completed, there is nothing to track and
    nothing will happen afterwards, so there is no season to pick and never
    will be. What is shared between the two routes is the port and the merge,
    both media-parameterized; what is not shared is what each route does with
    the answer.

    Asks whom the show search asks — see `_search_fragment` — and `_search_rows`
    says why a film hit with no shared id comes back refused on the row while a
    show hit does not.
    """
    return await _search_fragment(request, Media.MOVIE)


@guard.post("/api/distrakt/add-movie", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_add_movie(request: Request):
    """Record a film as watched on a day, by hand.

    Films are not a roster the way shows are — there is nothing to bucket, no
    progress to follow and no season to finish. One is simply a play that
    happened on a date, so this writes the same watch-history record the sweep
    writes and nothing else. The month it shows up in follows from the date,
    exactly as it does for a film Trakt reported itself.

    The date is required rather than defaulted to today: a film added while
    looking at March is a film watched in March, and quietly stamping it with
    today's date would file it under a month the user is not even looking at.
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    settings = await viewer.settings_for_user(user_id)
    year, month = _viewed_month(request)
    day = str(data.get("watched_on") or "").strip()
    try:
        watched_on = date.fromisoformat(day)
    except ValueError:
        return _month_refusal(request, "Pick the day you watched it.")
    if watched_on > clock.today():
        return _month_refusal(request, "That day hasn't happened yet.")
    # THE RESULT IS NAMED, NOT HANDED OVER — the ids, the title and the year are
    # read back out of the search that found it or the stored title it was
    # listed as (`_named_pick`), so a play is filed under the identity a service
    # issued and never one a page sent.
    pick = await _named_pick(settings, Media.MOVIE, data, cached_only=True)
    if pick is None:
        return _month_refusal(request, _pick_gone(data))
    if unkeyable := _unkeyable_reason(pick.media, pick.ids, pick.title):
        return _month_refusal(request, unkeyable)
    # EVERY SERVICE IS ASKED FOR ITS OWN ID, by the shared ids the pick names —
    # the title store's lookups, the ones a show's arrival makes (metadata.ensure).
    # A film the default catalogue found carries its tmdb id alone, and filed with
    # nothing else it names no Trakt or Simkl page and no service's play of it
    # says so until that service's history happens to report it. A service that
    # cannot be asked costs the add nothing.
    film = await metadata.ensure(Media.MOVIE, pick.ids, settings=settings)
    ids = {**(film.ids if film is not None else {}), **pick.ids}
    film_key = film.key if film is not None else str(resolve_key(Media.MOVIE, pick.ids) or "")

    if not film_key:
        # The film named no shared id, so there is no identity to file the play
        # under — see app/providers/base.py's MATCH_SOURCES.
        return _month_refusal(request, "That film has no id the tracker can file it under.")
    # A PLAY OF THE APP'S OWN HISTORY, never a service's — a film filed as
    # Trakt's would be counted by Trakt's rules and vanish the moment Trakt's
    # history was read again — made as every mark is (marks.mark), on the day
    # chosen (marks.day_instant says how a day becomes an instant). Added again
    # for the same day it is the same play, refused as already marked: the add
    # still answers, and a film taken off the month comes back below.
    await marks.mark(user_id, marks.Film(film_key, ids), marks.On(watched_on),
                     settings=settings, title=pick.title, year=pick.year)
    filed = distrakt_store.month_key(watched_on.year, watched_on.month)
    # A FILM TAKEN OFF THAT MONTH AND ADDED BACK BY HAND IS BACK: the viewer has
    # just said it was watched then, which is the opposite of the removal.
    await watch_history.unhide_film(user_id, film_key, filed)
    # The film this call just recorded, put on that month if it is closed. The
    # entry has the shape a snapshot holds because it comes from the same reader.
    # ONE FILM, NOT THE WHOLE LIST: re-snapshotting a closed month rebuilt every
    # film on it from today's history, so one correction could rewrite rows the
    # viewer had already settled.
    added = next((m for m in await watch_history.films_in_month(
                      user_id, filed, watch_history.viewer_tz(settings))
                  if str(m.get("key") or "") == film_key), None)
    if added is not None:
        await _amend_closed_month_films(user_id, filed, add=added)

    # A film has no season, and -1 is what the roster's own schema uses for
    # "this record is not about one" (see store._SEASON_WHERE).
    return await _month_answer(
        request, user_id, year, month, settings,
        point_at=(film_key, -1),
        message=f"Recorded {pick.title} — watched {day}")


async def _amend_closed_month_films(user_id: int, month_key: str, *,
                                    add: dict | None = None,
                                    drop: object = None) -> bool:
    """Put ONE film into a closed month's stored list, or take one out.

    A closed month renders its films from its own snapshot and never recomputes
    them, so an edit has to be written into that snapshot or it will not appear
    there. An OPEN month recomputes on every load and needs nothing from here.

    IT AMENDS RATHER THAN REBUILDS, and that is a correction. This used to
    re-derive the whole list from today's watch history on every film edit, which
    made one edit replace the month's entire record with whatever history said at
    that moment. MEASURED on a live account: a month holding three films, with
    history reporting two for the same window, lost TWO when one was forgotten.
    _closed_month_payload says a frozen month's snapshot "is the record of what
    that month WAS — recomputing it against today's watch history would rewrite
    history every time it was opened"; this path was the one place doing exactly
    that.

    Returns whether it changed the month's list — what a removal reports when no
    watch record was behind the film.
    """
    if not month_key:
        return False
    doc = await distrakt_store.load_month(user_id, month_key)
    if doc is None or not doc.get("closed"):
        return False
    changed = False
    if add is not None:
        changed = await distrakt_store.add_month_movie(user_id, month_key, add)
    if drop is not None:
        changed = await distrakt_store.remove_month_movie(user_id, month_key, drop) or changed
    return changed


@guard.post("/api/distrakt/remove-movie", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_remove_movie(request: Request):
    """Take a watched film off the month on screen — a past month as readily as
    the current one.

    A service's history is not always right about what was watched, and a film
    it reports wrongly has nowhere else to be corrected: unlike a show there is
    no roster row to take off. What comes off is the film's place on THIS MONTH,
    and no play of it, of any source: the plays are the record of what was
    watched, which the services are the place to correct, and a month's films are
    what the month shows.

    AN OPEN MONTH draws its films from the plays, so the film is hidden from it
    (watch_history.hide_film) for the plays made so far — a play made later in the
    month, a real re-watch, shows it again. A FROZEN MONTH'S FILM LIST IS ITS OWN
    RECORD and is edited as such (`_amend_closed_month_films`): a film can be on it
    with no play behind it at all — filed before the tracker kept film history,
    or no longer reported by any service (MEASURED: four February films on the
    owner's account, refused here with "No such film on record" while the watch
    was asked about and the month never was).
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    try:
        key = parse_item_key(data.get("key"))
    except ValueError as exc:
        return _month_refusal(request, str(exc))
    year, month = _viewed_month(request)
    settings = await viewer.settings_for_user(user_id)
    month_key = distrakt_store.month_key(year, month)

    doc = await distrakt_store.load_month(user_id, month_key)
    if doc is not None and doc.get("closed"):
        if not await _amend_closed_month_films(user_id, month_key, drop=key):
            return _month_refusal(request, "No such film on record.")
    else:
        shown = await watch_history.films_in_month(user_id, month_key,
                                                   watch_history.viewer_tz(settings))
        if not any(str(film.get("key")) == str(key) for film in shown):
            return _month_refusal(request, "No such film on record.")
        await watch_history.hide_film(user_id, str(key), month_key)

    return await _month_answer(request, user_id, year, month, settings,
                               message="Film removed")


# ---------------------------------------------------------------------------
# marking watched here: the controls a details panel and a tracker row draw
# ---------------------------------------------------------------------------
#
# EVERY MARK IS marks.mark, AND EVERY ROUTE HERE ONLY RESOLVES AND DELEGATES. A
# control names WHAT by reference — the title store's key, a season and an
# episode — and HOW (a "when"), and the route reads everything the play is filed
# by back from the store: the title the key names now (identity.known, followed
# through any re-key) and its ids, the season's episode list, the viewer's own
# plays. Nothing a page sends becomes an id on a play.
#
# A MARK IS OFFERED BY ONE PREDICATE (marks.offered), asked by every mark route
# as by every control; TAKING ONE'S OWN PLAYS BACK IS NOT ASKED IT — a viewer who
# linked a service after marking keeps the marks as a second source and may
# always tidy them away. Every removal holds the viewer's writer lock for the
# app's own plays (history_passes.writing), deletes, and then tells the tracker
# (lifecycle.plays_removed), whose answer the response says.
#
# THE ANSWER LANDS WHERE THE CONTROL IS: in a details panel, the block it sits in
# drawn again — a season's episode rows (_details_episodes.html) or a film's
# (_film_plays.html) — with what the press did inside it, and the month told to
# fetch itself (`_and_the_month`); on a tracker row, the month with the message
# and its Undo.

LOCAL = providers.LOCAL_HISTORY


class _MarkTarget(NamedTuple):
    """What a mark control names: the title (the store's key for it now), and
    an episode's season and number — neither, for a film; `upto` a catch-up."""
    key: ItemKey
    season: int | None = None
    number: int | None = None
    upto: bool = False

    @property
    def refs(self) -> dict:
        """The references a control carries, as the templates spell them."""
        if self.season is None:
            return {"key": str(self.key)}
        return {"key": str(self.key), "season": self.season, "number": self.number,
                **({"upto": 1} if self.upto else {})}


async def _mark_target(params: Mapping, *, episode: bool = True) -> tuple[_MarkTarget, dict]:
    """The target `params` names and the ids the title store knows it by — or a
    RequestError saying what is wrong. The key is followed to the title the
    store files it under now; a key the store has never met names nothing.
    `episode` False reads a season alone (no episode number)."""
    try:
        named = parse_item_key(params.get("key"))
    except ValueError as exc:
        raise RequestError(str(exc)) from None
    known = await title_identity.known(str(named))
    if known is None or known.triple is None:
        raise RequestError("That title isn't known here.")
    key = known.triple
    ids = {key.match_source: key.match_id, **known.ids}
    if key.media == Media.MOVIE:
        return _MarkTarget(key), ids
    season = route_params.season(params.get("season"))
    number = route_params.season(params.get("number")) if episode else None
    if season is None or (episode and not number):
        raise RequestError("Missing or invalid episode.")
    return _MarkTarget(key, season, number, episode and route_params.ticked(params.get("upto"))), ids


def _mark_on(params: Mapping) -> str:
    """Where the answer lands: a tracker row's month, or a details panel's block."""
    return "row" if str(params.get("on") or "") == "row" else "panel"


def _when_of(data: Mapping, tz) -> marks.When:
    """The "when" a press posted, as marks.mark takes it — or a RequestError.
    A moment of the viewer's own ("at", a datetime-local field's value) is read
    in THEIR zone; one still ahead is the mark's to refuse. A between names its
    plays by (source, play id) and nothing else."""
    kind = str(data.get("when") or "")
    simple = {"now": marks.NOW, "aired": marks.AIRED, "unknown": marks.UNKNOWN}
    if kind in simple:
        return simple[kind]
    if kind == "at":
        try:
            moment = datetime.fromisoformat(str(data.get("at") or "").strip())
        except ValueError:
            raise RequestError("Pick the day and time you watched it.") from None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=tz)
        return marks.At(int(moment.timestamp()))
    if kind == "between":
        after = marks.PlayRef(str(data.get("after_source") or ""), str(data.get("after_play") or ""))
        before = marks.PlayRef(str(data.get("before_source") or ""),
                               str(data.get("before_play") or ""))
        if not all(after):
            raise RequestError(marks.VIEWING_GONE)
        return marks.Between(after, before if all(before) else None)
    raise RequestError("Say when you watched it.")


async def _season_described(settings, target: _MarkTarget, ids: dict) -> dict | None:
    """The season as the describing service answers it — the store first, as a
    season tab reads it (metadata.panel's describe_season) — or None where
    nothing can describe it. What a redrawn block lists, and what a catch-up
    counts up through."""
    chosen = detail_source.choose(settings, ids)
    if chosen is None:
        return None
    try:
        _chosen, details = await metadata_panel.describe_season(
            settings, chosen, ids, Media.SHOW, target.season)
    except Exception:
        # Drawn around rather than raised, for the reason _details_view gives: a
        # status is never swapped, and the block still has its record to show.
        logger.warning("Detail lookup failed for %s", chosen.source, exc_info=True)
        return None
    return details


async def _caught_up(user_id: int, target: _MarkTarget, ids: dict,
                     details: dict | None) -> tuple[int, ...]:
    """The episodes a catch-up marks: those of the season, as its description
    lists them, up to and including the one pressed, that NO source holds a
    play of — the union a panel ticks as watched. With no episode list, every
    number up to it."""
    listed = sorted({int(ep["number"]) for ep in (details or {}).get("episodes") or ()
                     if str(ep.get("number", "")).isdigit()}) or list(range(1, target.number + 1))
    state = await watch_history.load_state(user_id, [watch_history.Wanted(
        str(target.key), dict(ids), frozenset({target.season}))])
    held = watch_history.held_episodes(state, target.key, target.season)
    return tuple(n for n in listed if n <= target.number and n not in held)


def _marked_sentence(target: _MarkTarget, numbers: Sequence[int], marked: marks.Marked) -> str:
    """What a mark did, as the answer says it: what it marked, and each reason
    it refused something."""
    refused = {found.item.number for found in marked.refused}
    done = [n for n in numbers if n not in refused]
    whys: dict[str, list] = {}
    for found in marked.refused:
        whys.setdefault(found.why, []).append(found.item.number)
    parts = []
    if marked.inserted_ids:
        parts.append(f"Marked {_episode_ranges(done)} watched." if target.season is not None
                     else "Marked watched.")
    for why, refused_numbers in whys.items():
        named = [n for n in refused_numbers if n is not None]
        parts.append(f"{_episode_ranges(named)}: {why}" if named and len(numbers) > 1 else why)
    return " ".join(parts) or "Nothing to mark."


def _unmarked_sentence(unmarked: lifecycle.Unmarked) -> str:
    """What taking plays back did to the tracker, as the answer says it."""
    parts = [f"{rec.get('title') or 'The season'} S{int(rec['season']):02d} is back on your list."
             for rec in unmarked.reopened]
    if unmarked.closed:
        parts.append("The question it raised was closed." if len(unmarked.closed) == 1
                     else "The questions they raised were closed.")
    return " ".join(parts)


async def _marks_block(request: Request, user_id: int, settings, target: _MarkTarget,
                       ids: dict, notice: dict | None, *,
                       details: dict | None = None, wipe_step: dict | None = None) -> Response:
    """A details panel's block for `target`, drawn again with `notice` inside it:
    a film's plays, or the season's episode rows."""
    if target.season is None:
        plays = await episode_progress.for_film(user_id, target.key, ids)
        return templates.TemplateResponse(request, "_film_plays.html",
                                          {"request": request, "plays": plays, "notice": notice})
    if details is None:
        details = await _season_described(settings, target, ids)
    details = details or {}
    progress = await episode_progress.for_season(user_id, target.key, target.season, ids,
                                                  plays=True)
    return templates.TemplateResponse(request, "_details_episodes.html", {
        "request": request, "d": details,
        "season": details_panel.answered_season(details, target.season),
        "progress": progress, "notice": notice, "wipe_step": wipe_step})


def _popup_refusal(request: Request, message: str) -> Response:
    """The "when?" popup, or a page of its viewings, declining: the sentence,
    drawn in the popover it was asked into."""
    return templates.TemplateResponse(request, "_mark_when_popup.html",
                                      {"request": request, "refusal": message})


NOT_OFFERED = ("Marking watched here is for an account whose viewing no linked "
               "service records — yours is read from the service.")

# A CATCH-UP marks what NO source holds (`_caught_up`), which cannot be told
# while a service's history is still being read for the first time
# (history_passes.FirstReads.holds): it would mark episodes that service holds.
STILL_READING = ("Your watch history is still being read for the first time — "
                 "catch up once it has finished.")


@guard.get("/distrakt/fragments/mark-when", AuthLevel.DISTRAKT_APPROVED)
async def distrakt_mark_when(request: Request):
    """The "when did you watch it?" popup for one mark control — its choices
    (_mark_when_popup.html), fetched into the control's own popover.

    REFERENCES ONLY: the target, and where its answer lands. ON ITS AIR DATE is
    drawn disabled where the store knows no date for anything it would mark —
    the walk every details panel's season line makes (metadata.panel's
    episode_air_times; a film's release, film_released)."""
    user_id = await _distrakt_user_id(request)
    params = request.query_params
    on = _mark_on(params)
    if not await marks.offered(user_id):
        return _popup_refusal(request, NOT_OFFERED)
    try:
        target, ids = await _mark_target(params)
    except RequestError as exc:
        return _popup_refusal(request, str(exc))
    settings = await viewer.settings_for_user(user_id)
    tz = watch_history.viewer_tz(settings)

    def aired(conn: db.Connection) -> bool:
        if target.season is None:
            return metadata_panel.film_released(conn, settings, ids, order=None) is not None
        (times,) = metadata_panel.episode_air_times(conn, settings, [
            metadata_panel.SeasonWanted(str(target.key), str(Media.SHOW), ids, target.season)],
            order=None)
        dated = set(times or {})
        return (any(n <= target.number for n in dated) if target.upto
                else target.number in dated)

    year, month = _viewed_month(request)
    month_query = f"?year={year}&month={month}" if on == "row" else ""
    episode = "" if target.number is None else f"E{target.number:02d}"
    return templates.TemplateResponse(request, "_mark_when_popup.html", {
        "request": request, "target": target.refs, "on": on, "month_query": month_query,
        "heading": ("Mark this film watched — when?" if target.season is None
                    else f"Mark every episode up to {episode} you haven't watched — when?"
                    if target.upto else f"Mark {episode} watched — when?"),
        "aired_label": ("On its release date" if target.season is None
                        else "On their air dates" if target.upto else "On its air date"),
        "aired_known": await db.run(aired),
        "now_local": datetime.now(tz).strftime("%Y-%m-%dT%H:%M"),
        "between_url": ("/distrakt/fragments/mark-between" + (month_query + "&" if month_query else "?")
                        + urlencode({**target.refs, "on": on}))})


# How many plays a page of "between viewings" lists.
BETWEEN_PAGE = 10


@guard.get("/distrakt/fragments/mark-between", AuthLevel.DISTRAKT_APPROVED)
async def distrakt_mark_between(request: Request):
    """One page of "between viewings": the viewer's dated plays, newest first,
    across every source that counts for them (watch_history.history_sources),
    named in the store's words (metadata.labels) — each gap between two of them
    a choice (_mark_between.html).

    THE CURSOR IS A REFERENCE: `after` is the last play drawn, as (its instant,
    its row's tie-break) — metadata.plays.recent's keyset, never an offset — and
    `above_source` / `above_play` the play above this page's first, whose gap
    the first row draws. A choice posts plays by (source, play id), which the
    mark reads back as this viewer's; the cursor names no play and writes
    nothing."""
    user_id = await _distrakt_user_id(request)
    params = request.query_params
    on = _mark_on(params)
    if not await marks.offered(user_id):
        return _popup_refusal(request, NOT_OFFERED)
    try:
        target, _ids = await _mark_target(params)
    except RequestError as exc:
        return _popup_refusal(request, str(exc))
    settings = await viewer.settings_for_user(user_id)
    tz = watch_history.viewer_tz(settings)
    cursor = None
    at_text, _, rowid_text = str(params.get("after") or "").partition(".")
    if at_text.isdigit() and rowid_text.isdigit():
        cursor = stored_plays.Cursor(int(at_text), int(rowid_text))
    sources = await watch_history.history_sources(settings, user_id)

    def read(conn: db.Connection):
        page = stored_plays.recent(conn, user_id, sources, after=cursor, limit=BETWEEN_PAGE)
        return page, title_labels.title_words(conn, {play.title_key for play in page.plays})

    page, words = await db.run(read)
    above = ({"before_source": str(params.get("above_source")),
              "before_play": str(params.get("above_play"))}
             if params.get("above_source") and params.get("above_play") else {})
    plays = []
    for play in page.plays:
        title = (words.get(play.title_key) or ("", None))[0] or "Untitled"
        # The episode apart from the title, so a long title is the part cut short
        # and the episode always shows (_mark_between.html).
        episode = ("" if play.season is None or play.number is None
                   else f"S{play.season:02d}E{play.number:02d}")
        day = watch_history.local_day(
            datetime.fromtimestamp(play.watched_at, timezone.utc).isoformat(), tz)
        plays.append({"source": play.source, "play_id": play.play_id, "title": title,
                      "episode": episode,
                      "day": watch_history.day_label(day),
                      "source_label": providers.history_source(play.source).label,
                      "above": above})
        above = {"before_source": play.source, "before_play": play.play_id}
    year, month = _viewed_month(request)
    month_query = f"?year={year}&month={month}" if on == "row" else ""
    next_url = ""
    if page.after is not None and page.plays:
        last = page.plays[-1]
        next_url = ("/distrakt/fragments/mark-between" + (month_query + "&" if month_query else "?")
                    + urlencode({**target.refs, "on": on,
                                 "after": f"{page.after.watched_at}.{page.after.rowid}",
                                 "above_source": last.source, "above_play": last.play_id}))
    return templates.TemplateResponse(request, "_mark_between.html", {
        "request": request, "plays": plays, "next_url": next_url, "first": cursor is None,
        "target": target.refs, "on": on, "month_query": month_query})


@guard.post("/api/distrakt/mark", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_mark(request: Request):
    """Mark what a control names watched, when the press says — the one mark
    function (marks.mark) — answered where the control is.

    A CATCH-UP marks the episodes of the season up to and including the one
    pressed that NO source holds (`_caught_up`), so E1–E5 held and "up to E8"
    marks E6–E8. The answer carries an Undo naming exactly what this press
    inserted (mark_undo).

    A REFUSAL IS SAID WHERE THE ANSWER LANDS, LIKE WHAT A PRESS DID: the month's
    toast for a row; for a panel, the block the control sits in drawn again with
    the sentence as its notice. The panel's press swaps that whole block, so an
    answer that was the sentence alone took the season's episode rows off the
    panel with it. Only a target that names nothing has no block to draw, and
    says so as the panel does."""
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    on = _mark_on(data)
    settings = await viewer.settings_for_user(user_id)
    try:
        target, ids = await _mark_target(data)
    except RequestError as exc:
        return (_month_refusal(request, str(exc)) if on == "row"
                else details_panel.gap(request, str(exc)))

    async def refused(message: str) -> Response:
        if on == "row":
            return _month_refusal(request, message)
        return await _marks_block(request, user_id, settings, target, ids,
                                  {"message": message, "ok": False})

    if not await marks.offered(user_id):
        return await refused(NOT_OFFERED)
    try:
        when = _when_of(data, watch_history.viewer_tz(settings))
    except RequestError as exc:
        return await refused(str(exc))
    if target.upto and (await history_passes.first_reads(settings, user_id)).holds:
        return await refused(STILL_READING)
    details = None
    if target.season is None:
        numbers: tuple = ()
        marked = await marks.mark(user_id, marks.Film(str(target.key), ids), when,
                                  settings=settings)
    else:
        if on == "panel" or target.upto:
            details = await _season_described(settings, target, ids)
        numbers = (await _caught_up(user_id, target, ids, details) if target.upto
                   else (target.number,))
        if not numbers:
            marked = marks.Marked((), ())
        else:
            marked = await marks.mark(user_id, marks.Episodes(str(target.key), target.season,
                                                              numbers, ids),
                                      when, settings=settings)
    message = (_marked_sentence(target, numbers, marked) if numbers or target.season is None
               else "Every episode up to it is already watched.")
    undo = mark_undo.mint(user_id, marked.inserted_ids) or ""
    if marked.inserted_ids and not undo:
        message += " Too many to undo in one press: remove the season's marks instead."
    if on == "row":
        year, month = _viewed_month(request)
        return await _month_answer(request, user_id, year, month, settings, message=message,
                                   ok=bool(marked.inserted_ids), undo=undo,
                                   point_at=(target.key, target.season))
    response = await _marks_block(request, user_id, settings, target, ids,
                                  {"message": message, "ok": bool(marked.inserted_ids),
                                   "undo": undo}, details=details)
    return _and_the_month(response) if marked.inserted_ids else response


@guard.post("/api/distrakt/undo", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_undo(request: Request):
    """Take back exactly what one mark's press inserted — the plays its signed
    token names (mark_undo), read as THIS viewer's. A forged, expired or another
    viewer's token removes nothing and says so."""
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    on = _mark_on(data)
    settings = await viewer.settings_for_user(user_id)
    ids_named = mark_undo.read(str(data.get("token") or ""), user_id)
    removed: list = []
    if ids_named is None:
        message = "That Undo has expired or isn't yours — nothing was removed."
    else:
        async with history_passes.writing(user_id, LOCAL):
            removed = await stored_plays.remove_held_ids(user_id, LOCAL, ids_named)
        unmarked = await lifecycle.plays_removed(
            user_id, {(key, season) for key, season in removed if season is not None},
            settings=settings)
        message = " ".join(part for part in (
            f"Took back {len(removed)} play{'' if len(removed) == 1 else 's'}."
            if removed else "Nothing left to take back.",
            _unmarked_sentence(unmarked)) if part)
        logger.info("tracker: user %s undid a mark — %d play(s) removed", user_id, len(removed))
    if on == "row":
        if not removed:
            return _month_refusal(request, message)
        year, month = _viewed_month(request)
        return await _month_answer(request, user_id, year, month, settings, message=message)
    try:
        target, title_ids = await _mark_target(data, episode=False)
    except RequestError as exc:
        return details_panel.gap(request, str(exc))
    response = await _marks_block(request, user_id, settings, target, title_ids,
                                  {"message": message, "ok": bool(removed)})
    return _and_the_month(response) if removed else response


@guard.post("/api/distrakt/remove-play", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_remove_play(request: Request):
    """Take back one of the app's own plays — the ✕ beside it in a details
    panel's list of plays, an episode's or a film's — answered with that block
    of the panel drawn again.

    THE APP'S OWN PLAYS ONLY (metadata.plays.remove_held refuses any other): a
    service's play is that service's record, read back on its next pass, so it is
    corrected there. THE PLAY IS NAMED BY ITS TITLE, ITS EPISODE AND ITS INSTANT
    — two episodes a catch-up stamped with one instant are two plays — or,
    undated, by the one id the app spells for an undated play of that thing
    (marks.play_id), worked out here rather than sent. The delete is this
    viewer's own rows alone.

    THE PANEL IS ANY SURFACE'S — the calendar's, the board's, the tracker's — so
    the answer draws only the block the button sits in, AND ASKS THE MONTH TO
    FETCH ITSELF AGAIN (`_and_the_month`) when a play went: an open month's films
    are its plays, and a season's count is its episodes'."""
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    settings = await viewer.settings_for_user(user_id)
    try:
        target, ids = await _mark_target(data)
    except RequestError:
        return details_panel.gap(request, "That play is no longer here.")
    at_text = str(data.get("at") or "").strip()
    at = watch_history.watched_at_epoch(at_text) if at_text else None
    if at_text and at is None:
        return details_panel.gap(request, "That play is no longer here.")
    item = marks.Item(target.season, target.number)
    async with history_passes.writing(user_id, LOCAL):
        removed = await stored_plays.remove_held(
            user_id, LOCAL, str(target.key), at, season=target.season, number=target.number,
            play_id=marks.play_id(str(target.key), item, None) if at is None else None)
    logger.info("tracker: user %s removed %d play(s) of %s at %s by hand", user_id, removed,
                target.key, at)
    unmarked = (await lifecycle.plays_removed(user_id, [(target.key, target.season)],
                                              settings=settings)
                if removed and target.season is not None else lifecycle.Unmarked([], []))
    message = " ".join(part for part in (
        "Play removed." if removed else "That play was already gone.",
        _unmarked_sentence(unmarked)) if part)
    response = await _marks_block(request, user_id, settings, target._replace(number=None),
                                  ids, {"message": message, "ok": bool(removed)})
    return _and_the_month(response) if removed else response


@guard.post("/api/distrakt/wipe-season", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_wipe_season(request: Request):
    """Remove every play of one season the viewer marked here — TWO PRESSES on
    this one route, like every removal of history (app/auth/second_press.py).

    THE FIRST PRESS (no `confirm`) WRITES NOTHING: it is answered, into the slot
    beside the button, with the question and the count, and a token sealed for
    exactly this viewer, this season and that count. ONLY A REQUEST CARRYING THAT
    TOKEN REMOVES, and only while the count is still what was shown — one that
    moved meanwhile is asked again with the number as it is now. A service's
    plays of the same season are never touched (metadata.plays refuses them)."""
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    settings = await viewer.settings_for_user(user_id)
    try:
        target, ids = await _mark_target(data, episode=False)
    except RequestError as exc:
        return details_panel.gap(request, str(exc))
    if target.season is None:
        return details_panel.gap(request, "A film has no season to clear.")
    token = str(data.get("confirm") or "")
    async with history_passes.writing(user_id, LOCAL):
        count = await stored_plays.count_held_season(user_id, LOCAL, str(target.key),
                                                     target.season)
        press = second_press.Press(user_id, "wipe-marks", LOCAL,
                                   (str(target.key), str(target.season)), {"plays": count})
        acting = bool(token) and count > 0 and second_press.holds(token, press)
        gone = (await stored_plays.remove_held_season(user_id, LOCAL, str(target.key),
                                                      target.season) if acting else 0)
    if not acting:
        if count == 0:
            said = "You have no marks of this season to remove."
            if token:
                return await _marks_block(request, user_id, settings, target, ids,
                                          {"message": said, "ok": True})
            return templates.TemplateResponse(request, "_mark_wipe_step.html",
                                              {"request": request, "said": said})
        words = await db.run(lambda conn: title_labels.title_words(conn, [str(target.key)]))
        title = (words.get(str(target.key)) or ("", None))[0] or "this show"
        step = {"id": f"wipeMarks-{target.season}",
                "heading": "Remove your marks of this season?",
                "sentence": (f"This removes the {count} viewing{'' if count == 1 else 's'} of "
                             f"{title} season {target.season} you marked here. Viewings a "
                             "service recorded are not touched."),
                "token": second_press.mint(press), "key": str(target.key),
                "season": target.season}
        if token:
            # A count that moved since the question was drawn: asked again, in the
            # block the confirming button answers into.
            return await _marks_block(request, user_id, settings, target, ids, None,
                                      wipe_step=step)
        return templates.TemplateResponse(request, "_mark_wipe_step.html",
                                          {"request": request, "step": step})
    logger.info("tracker: user %s removed %d marked play(s) of %s S%s", user_id, gone,
                target.key, target.season)
    unmarked = await lifecycle.plays_removed(user_id, [(target.key, target.season)],
                                             settings=settings)
    message = " ".join(part for part in (
        f"Removed {gone} marked viewing{'' if gone == 1 else 's'} of this season.",
        _unmarked_sentence(unmarked)) if part)
    return _and_the_month(await _marks_block(request, user_id, settings, target, ids,
                                             {"message": message, "ok": True}))


@guard.get("/distrakt/fragments/seasons", AuthLevel.DISTRAKT_APPROVED)
async def distrakt_seasons_fragment(request: Request):
    """The add flow's season picker for the result somebody clicked.

    THE ADDRESS NAMES THE RESULT, NOT THE TITLE. It carries either the query
    that found it and its place in that answer, or — for a row the typed list
    drew — the identity it is stored under, which is all the server needs to
    read the hit back (`_named_pick`). The season buttons name it the same way.

    ONE PARTIAL FOR EVERY STATE this can be in — a picker, a refusal, or a
    season that names itself and adds on sight — because each of them replaces
    the same slot, and a state drawn anywhere else is one the next answer cannot
    replace (templates/_add_all.html established the shape).
    """
    user_id = await _distrakt_user_id(request)
    settings = await viewer.settings_for_user(user_id)
    year, month = _viewed_month(request)
    params = request.query_params
    # THE REFERENCE IS PASSED ON, NOT REBUILT: what named the result here is
    # exactly what the season button will name it by, and nothing else rides.
    named = _pick_reference(params)
    # A SERVICE THAT COULD NOT BE ASKED IS ITS OWN STATE, drawn rather than
    # answered with a status: a non-200 is never swapped, so the slot would stay
    # empty with nothing to explain it — and "search for it again" would send
    # somebody to retype a query that was never the problem.
    unavailable = ""
    try:
        pick = await _named_pick(settings, Media.SHOW, named, cached_only=False)
    except SourceUnavailable as exc:
        pick, unavailable = None, str(exc)
    unkeyable = _unkeyable_reason(pick.media, pick.ids, pick.title) if pick else None
    return templates.TemplateResponse(request, "_distrakt_seasons.html", {
        "request": request,
        "pick": pick,
        # ASKED HERE, AFTER the per-title lookup has had its chance to resolve
        # an id, with the same sentence the add's own refusal uses.
        "unkeyable": unkeyable,
        # THE APP'S ONE SEASON PICKER'S CHOICES (providers/season_choices.py):
        # every season the service lists, those already on this tracker — the
        # viewer's list, or this month's records — greyed and said so.
        "options": (await _season_options(user_id, pick, year, month)
                    if pick and not unkeyable and pick.media is Media.SHOW else []),
        "unavailable": unavailable,
        "gone": _pick_gone(named),
        "named": named,
        "month_query": f"?year={year}&month={month}",
        # WHICH ROUTE A SEASON BUTTON POSTS TO, decided here rather than in the
        # browser. A month behind the clock is filled in by hand and records
        # something as FINISHED during it; the month under way and anything
        # ahead is an ordinary add the buckets work out. That is the same test
        # each of the two routes already enforces for itself
        # (api_distrakt_add_completed refuses anything but a past month), so
        # asking it here cannot disagree with them.
        "as_finished": distrakt_store.month_key(year, month) < _this_month(),
    })


async def _season_options(user_id: int, pick, year: int, month: int) -> list:
    """The add picker's choices for `pick`: the shared rule
    (season_choices.season_options), with a season already on this tracker — on
    the viewer's list, or recorded on the month being looked at — held. A pick
    that IS one season offers that season alone. The title is keyed with its
    known ids completed from the title store, so a pick naming a show only by a
    lower id finds the rows its add would file beside."""
    known, = await title_identity.completed([(Media.SHOW, pick.ids)])
    key = str(distrakt_store.record_key({"media": Media.SHOW, "ids": known,
                                         "title": pick.title}))
    month_key = distrakt_store.month_key(year, month)
    rows = [*await distrakt_store.user_records(user_id),
            *await distrakt_store.month_records(user_id, month_key)]
    held = {int(row["season"]) for row in rows
            if str(row.get("key")) == key and row.get("season") is not None}
    options = season_choices.seasons_only(season_choices.season_options(
        pick.seasons, held=held, current=None, finished=None,
        now=datetime.now(timezone.utc), held_as="on your tracker"))
    if pick.named_season is not None:
        return season_choices.only(options, pick.named_season)
    return options


async def _outstanding_play(user_id: int, key: ItemKey, season: int) -> dict | None:
    """The play that raised a still-open question about `(key, season)`, or None.

    THE ROW'S FACTS COME BACK OUT OF THE STORE, which is what lets the answer
    stop accepting them from the page. `lifecycle.reconcile_history` writes the
    play down — its title and every id it carried — before the question is ever
    rendered, precisely so a question survives a reload; reading it back here
    costs one indexed lookup and closes the last door through which a browser
    could name a different title than the one it was asked about.
    """
    return next((row for row in await distrakt_store.open_prompts(user_id)
                 if str(row["key"]) == str(key) and int(row["season"]) == int(season)),
                None)


@guard.post("/api/distrakt/add", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_add(request: Request):
    """Add a show+season by hand, the title re-read from the viewer's history first.

    WHICH RECORD IT BECOMES FOLLOWS FROM WHETHER IT HAS AIRED, and the season
    lookup that answers that is made here rather than guessed at. A season that
    has not started is something that BEGINS in the month being looked at, so it
    becomes that month's premiere record and the month's first notice announces
    it. One that is already airing is not an announcement about any month — it is
    something the viewer has in hand — so it goes onto their own list, where it
    would have arrived by itself the moment it premiered.

    A lookup that fails puts it on the list anyway: the next load re-derives every
    listed season's standing from its air dates, so the wrong guess in that one
    direction corrects itself, while a premiere record filed for a season that
    began two months ago would announce it for ever.
    """
    user_id = await _distrakt_user_id(request)
    settings = await viewer.settings_for_user(user_id)
    # NO CATALOGUE GATE. This used to refuse the whole add unless the instance
    # held a TRAKT client id, which was the same shape of mistake `trakt_configured`
    # was here for before it: a season lookup that only Trakt could answer, stated
    # as a precondition on adding anything at all. The lookup below now asks
    # whichever source the title's own ids name (live.season_detail), so a
    # Simkl-only instance adds a Simkl-only title; and a lookup that cannot be
    # made at all is already survivable — see this function's own last paragraph.
    data = await authz.json_body(request)
    today = clock.today()
    year, month = _viewed_month(request)
    seasons = _ticked_seasons(data)
    if seasons is None:
        return _month_refusal(request, "Missing or invalid season")
    if not seasons:
        return _month_refusal(request, "Tick at least one season to add.")
    # THE RESULT IS NAMED, NOT HANDED OVER. The body carries the query that found
    # it and that hit's own key; the title, the network and every id are read back
    # out of the same two cached answers the picker was drawn from. This route
    # used to take `ids` and `title` straight from the page, which was the last
    # reachable way for a browser to decide what identity somebody's watch record
    # is filed under — and a wrong Trakt id shadows a correct Simkl one for ever.
    # A result the typed list offered names its stored identity instead, and is
    # read back from the rows the services wrote (`_named_pick`).
    pick = await _named_pick(settings, Media.SHOW, data, cached_only=True)
    if pick is None:
        return _month_refusal(request, _pick_gone(data))
    if unkeyable := _unkeyable_reason(pick.media, pick.ids, pick.title):
        return _month_refusal(request, unkeyable)
    if pick.media is Media.MOVIE:
        # Simkl's anime search mixes films in with TV (see
        # app/providers/simkl/search.py's _FILM_SEARCH_TYPE), so a show-box
        # pick can resolve to a film — the season fragment already refuses to
        # offer this one a season for the same reason, but the check belongs
        # here too: this route writes a roster row on the strength of it, not
        # on whatever a form happened to show.
        return _month_refusal(
            request, f"{pick.title} is a film, not a show — add it from ➕ Add Film instead.")
    # THE MONTH IS CHECKED ONCE, BEFORE ANY SEASON IS WRITTEN. ADDING A SEASON
    # WITHDRAWS ANY REFUSAL ABOUT IT (below): a dismissal says "do not put this
    # season back on my list, stop asking", and adding it by hand is the viewer
    # doing exactly the thing that refusal refused.
    month_key = distrakt_store.month_key(year, month)
    standing = distrakt_store.month_standing(month_key, today)
    if await distrakt_store.is_backfill_blocked(user_id, month_key, today):
        # No backfill: refuse to create a never-tracked PAST month even via a
        # manual add, consistent with the read path's read-only rendering of such
        # months. api_distrakt_add_completed is the way to state one outright.
        return _month_refusal(
            request, "Can't add shows to a past month that was never tracked.")

    # SEVERAL SEASONS, ONE AT A TIME, IN THE ORDER TICKED, each exactly as a
    # one-season add would file it. The re-watch question is PER SEASON, and the
    # first season that needs it STOPS the pass: the seasons before it are filed,
    # and the question re-posts that season and every one after it, naming which
    # one it answers (`answering`) — so an answer applies to its own season and
    # never to the rest, which are asked about in turn if they need it.
    added: list[int] = []
    first_key = None
    for season in seasons:
        show = {
            "media": Media.SHOW,
            "ids": pick.ids,
            "season": season,
            "title": pick.title,
            "network": pick.network,
            # Added by hand, so removing it later says nothing about the
            # calendar — see api_distrakt_remove.
            "added_by": distrakt_store.ADDED_BY_MANUAL,
        }
        try:
            # Resolved before anything is written, so a title with no shared id
            # is refused here rather than at the insert, where the answer would
            # be a 500.
            key = distrakt_store.record_key(show)
        except distrakt_store.UnkeyableRecord as exc:
            return _month_refusal(request, str(exc))
        # WHAT THE SEASON IS FILED AS is arrival.describe's — the same ids, title,
        # network and season facts any other way onto the tracker would file —
        # and its season lookup is asked of whichever service those ids name, so
        # a Simkl-only title gets a real episode total too.
        #
        # AHEAD OF EVERY WRITE, because the question below needs the season's
        # episode total and has to be answered before anything is stored; after
        # the refusals above, so a refused add spends no lookup.
        arrived, = await arrival.describe(settings, [show],
                                          order=await live.totals_order(user_id))
        show, detail = arrived.record, arrived.detail
        # FILED WHERE THE TITLE STORE SAYS THE TITLE IS, which can be a higher
        # key than the pick's own ids name — every write below addresses that.
        key = distrakt_store.record_key(show)
        first_key = first_key or key

        # A MONTH THAT IS OVER IS NOT ASKED ABOUT AT ALL: naming a past month
        # answers the re-watch question (see `_rewatch_question`'s callers) — the
        # season was finished during it.
        if standing is distrakt_store.MonthStanding.PAST:
            refusal = await _record_past(user_id, month_key, show, detail, settings)
            if refusal:
                return _month_refusal(request, refusal)
            added.append(season)
            continue

        # ALREADY FINISHED, ACCORDING TO THE VIEWER'S OWN HISTORY — asked FIRST,
        # and nothing at all is written for this season until it is answered:
        # adding is not inert (the recompute after an add settles a season the
        # history dates as finished onto the month it names), so the question
        # has to come before the write or its answer has no row to land on.
        # A body naming ONE `season` is answering about that season — the shape
        # every one-season add and its question's answers have always posted.
        answering = str(data.get("answering") or data.get("season") or "") == str(season)
        said = data if answering else {}
        ask, already_finished = await _rewatch_question(
            user_id, settings, show, key, season, detail.get("total"),
            said, title=show["title"])
        if ask:
            # One season left is posted as `season`, as a one-season add always
            # was; with more after it, each as its own field and `answering`
            # naming which one this answer is about.
            still = seasons[seasons.index(season):]
            named_seasons = ({"season": season} if len(still) == 1 else
                             {"answering": str(season),
                              **{f"{season_choices.FIELD_PREFIX}{s}": "1" for s in still}})
            return _rewatch_answer(
                request, ask, f"/api/distrakt/add?year={year}&month={month}",
                {**_pick_reference(data), **named_seasons})

        await distrakt_store.clear_prompt_dismissal(user_id, key, season)
        if already_finished:
            await _file_finished(user_id, month_key, show, detail)
        elif discord_fmt.season_known(detail) and not detail.get("started_airing"):
            # A PREMIERE, BY THE SEASON'S OWN ANSWER — which is read here and not
            # filed: the record keeps the episode total and no copy of the
            # season's dates (store.SEASON_FACTS).
            # ONLY ON AN ANSWER THAT SAYS SO. A premiere record is the month's for
            # good — a wrong one stays in its first notice — while a listed row
            # corrects itself: a season NOT KNOWN goes onto the list, and the next
            # load that knows it has not started files it as the announcement
            # (lifecycle.advance).
            await distrakt_store.add_month_record(user_id, month_key, {
                **show,
                "kind": distrakt_store.premiere_kind(show["season"]),
                "total": detail.get("total"),
            })
        else:
            await lifecycle.follow(user_id, {**show, **detail, "season": show["season"]})
        await arrival.write_missing_premieres(settings, show)
        # THE DECISION, AS A FLOOR, WRITTEN BEFORE THE MONTH IS RECOMPUTED. A
        # `history_from` in the body says "this pass starts here": the plays
        # before it belong to the previous run and are not counted, which is what
        # makes a re-watch show as a current season at zero. An empty one is the
        # other answer — count everything — and needs no write, because no floor
        # IS counting everything.
        #
        # IT MUST LAND BEFORE THE RECOMPUTE, not after: the recompute is the pass
        # that would otherwise settle this season straight onto the month its
        # history dates it to. AND IT TOUCHES NO MONTH RECORD: a season already
        # settled on an earlier month keeps that record — `lifecycle.follow`
        # writes the roster row and nothing else — so the old viewing stays where
        # it settled and the re-watch exists beside it, which is what a re-watch
        # is.
        floor = _valid_day(said.get("history_from"))
        if floor:
            await distrakt_store.set_history_from(user_id, key, season, floor)
        added.append(season)

    if standing is distrakt_store.MonthStanding.PAST:
        # A hand-filled past month ends up closed like every other past month —
        # see `_record_past`.
        await distrakt_store.set_month_closed(user_id, month_key)
    return await _month_answer(
        request, user_id, year, month, settings, point_at=(first_key, added[0]),
        message=_added_message(pick.title, added,
                               finished=standing is distrakt_store.MonthStanding.PAST))


def _valid_day(raw) -> str:
    """A viewer-supplied "YYYY-MM-DD", or "" for anything else.

    REFUSED RATHER THAN CORRECTED. This value decides which of somebody's plays
    count, and a date this cannot read is a date nobody meant — treating an
    unreadable one as "no floor" counts everything, which is the answer that
    changes nothing and is safe to be wrong about.
    """
    text = str(raw or "").strip()[:10]
    if not text:
        return ""
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return ""


class _Finished(NamedTuple):
    """A season the history calls finished: the day it became whole, and every
    run the viewer has made through it (watch_history.passes)."""
    on: str
    passes: list[watch_history.Pass]


async def _completed_before_add(user_id: int, key, season: int, total, tz, *,
                                chosen: str | None = None) -> _Finished | None:
    """What the history says about a season being added, where "finished" means
    every episode of it and not merely some — or None.

    THE TOTAL IS REQUIRED AND THAT IS THE POINT OF THE ARGUMENT.
    `season_completed_map` answers "when did this season become whole", which
    is a different question and says so in its own docstring: it dates a season
    somebody is two episodes into just as readily as a finished one. Asking it
    alone made the re-watch question appear on any season with any history at
    all, which would interrogate a viewer about a run they are in the middle of.
    The count has to be met before the date means anything.

    NO TOTAL MEANS NO QUESTION. A lookup that failed leaves nothing to compare
    against, and guessing would ask about seasons at random; the add proceeds as
    an ordinary one, which is the answer that changes nothing.

    THE MOST ANY ONE SERVICE HAS SEEN, not the sum. Two services reporting the
    same thirteen episodes have both seen thirteen, and adding them would call
    every co-tracked season finished twice over.

    ASKED OF THE HISTORY AND NOT OF THE ROSTER, because a roster row for this
    season either does not exist yet or says nothing about the past.

    WHICH FLOOR. `chosen` is the viewer's answer — the day their run begins, ""
    for none — and replaces any floor the row has, because choosing is setting
    it. With no answer yet, the row's own floor is honoured, so a season somebody
    has ALREADY declared a fresh run on is not asked about again: the plays
    before that floor are not part of this pass and cannot complete it.

    THE PASSES ARE LISTED FROM THE WHOLE HISTORY, BEFORE ANY FLOOR, even where
    the row has one. The answer sets the floor rather than narrowing it, so a
    pass the old floor hides is still one the viewer may mean — a fresh run
    declared by mistake has to be undoable by the same question — and listing
    only the passes after it would make the floor a one-way door.
    """
    try:
        needed = int(total or 0)
    except (TypeError, ValueError):
        needed = 0
    if needed <= 0:
        return None
    row = await distrakt_store.find_user_record(user_id, key, season)
    state = await watch_history.load_state(user_id, [watch_history.Wanted(
        str(key), (row or {}).get("ids") or {}, frozenset({int(season)}))])
    if chosen is None:
        floors = watch_history.history_floors([row]) if row else {}
    else:
        floors = {(str(key), int(season)): chosen} if chosen else {}
    floored = watch_history.apply_history_floor(state, floors, tz)
    counts = watch_history.watched_map(floored).get((str(key), season)) or {}
    if max(counts.values(), default=0) < needed:
        return None
    finished = watch_history.season_completed_map(floored, tz).get((str(key), season), "")
    if not finished:
        return None
    return _Finished(finished, watch_history.passes(state, key, season, tz))


@guard.post("/api/distrakt/add-completed", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_add_completed(request: Request):
    """Record a show+season as FINISHED in a past month, whatever watch history says.

    The manual counterpart to the history backfill, for what a sweep cannot know:
    a season watched somewhere that never reached Trakt, a play logged against
    the wrong date, a show the history call simply did not return. It states
    outright that it is not consulting history — the caller is the authority
    here, which is why this is its own route rather than a flag on the ordinary
    add, whose whole job is to let the buckets work the answer out.

    Deliberately allowed to create a month that `can_initialize` would refuse.
    That guard exists to stop month-nav from silently inventing history; this is a
    person saying "January had this in it", which is the case it was never meant
    to cover. Past months only: the current month is the tracker's own to bucket.

    The episode total comes from a season lookup, not from the caller — a frozen
    month's counts are never recomputed, so a wrong one is wrong forever and
    would reach the ranker import as a wrong episode count.
    """
    user_id = await _distrakt_user_id(request)
    settings = await viewer.settings_for_user(user_id)
    # NO CATALOGUE GATE, for the reason api_distrakt_add gives: which source can
    # answer for a title follows from the title's own ids, so an instance-wide
    # precondition naming ONE service is the wrong question to ask here. This
    # route still refuses when the lookup comes back with no episodes, which is
    # the condition it actually cares about.
    data = await authz.json_body(request)
    year, month = _viewed_month(request)
    month_key = distrakt_store.month_key(year, month)
    if month_key >= _this_month():
        return _month_refusal(request, "Only a past month can be filled in by hand.")
    seasons = _ticked_seasons(data)
    if seasons is None:
        return _month_refusal(request, "Missing or invalid season")
    if not seasons:
        return _month_refusal(request, "Tick at least one season to add.")
    # The result is NAMED here too, for the reason api_distrakt_add gives.
    pick = await _named_pick(settings, Media.SHOW, data, cached_only=True)
    if pick is None:
        return _month_refusal(request, _pick_gone(data))
    if unkeyable := _unkeyable_reason(pick.media, pick.ids, pick.title):
        return _month_refusal(request, unkeyable)
    if pick.media is Media.MOVIE:
        # See api_distrakt_add's identical guard for why: Simkl's anime search
        # mixes films in with TV, so a show-box pick can resolve to a film.
        return _month_refusal(
            request, f"{pick.title} is a film, not a show — add it from ➕ Add Film instead.")
    first_key = None
    for season in seasons:
        try:
            # WHAT THE SEASON IS FILED AS is arrival.describe's, as for every way
            # onto the tracker. STRICT: the episode total has to be REAL here — a
            # frozen month's counts are never recomputed — so unlike the ordinary
            # add a lookup that fails refuses rather than degrading. Asked of
            # whichever source the ids name, so a Simkl-only title can be filled
            # in by hand too.
            arrived, = await arrival.describe(settings, [
                {"media": Media.SHOW, "ids": pick.ids, "title": pick.title,
                 "season": season, "network": pick.network,
                 "added_by": distrakt_store.ADDED_BY_MANUAL}], strict=True,
                order=await live.totals_order(user_id))
        except SourceUnavailable as exc:
            return _month_refusal(request, f"Season {season} could not be read: {exc}")
        # Through the one place that knows what a season on a month that is over
        # becomes — the ordinary add reaches it too once the viewer has navigated
        # back — which also refuses a lookup that names no episodes rather than
        # filing it at zero. `added_by` is stated here because this is a person
        # filling a month in, a different provenance from anything a sweep wrote.
        refusal = await _record_past(user_id, month_key, arrived.record, arrived.detail,
                                     settings)
        if refusal:
            return _month_refusal(request, refusal)
        first_key = first_key or distrakt_store.record_key(arrived.record)
    await distrakt_store.set_month_closed(user_id, month_key)
    return await _month_answer(
        request, user_id, year, month, settings, point_at=(first_key, seasons[0]),
        message=_added_message(pick.title, seasons, finished=True))


# The backfill dialog's field prefix for one offered record — see api_distrakt_backfill.
_BACKFILL_PICK = "pick:"


async def _backfill_refusal(user_id: int, settings, month_key: str) -> str:
    """Why `month_key` cannot be backfilled for this viewer, or "".

    A MONTH THAT IS OVER, because everything a backfill writes is a season
    finished inside the month, onto a month marked closed — and neither can be
    said of a month still running. AND A HISTORY THAT COUNTS FOR THE ACCOUNT,
    asked of `history_sources` — the linked services a history is read from (less
    a changed account nothing may be read from until the viewer answers whether
    its history replaces the old one), and the app's own history wherever it
    counts, which for an account with no service linked is always: what such a
    viewer marked watched is the history a backfill files from. The dialog and
    the press refuse alike."""
    if distrakt_store.month_standing(month_key) is not distrakt_store.MonthStanding.PAST:
        return "Backfill fills in a month that is over."
    if not await watch_history.history_sources(settings, user_id):
        return "No watch history here counts for this tracker yet."
    return ""


@guard.get("/distrakt/fragments/backfill", AuthLevel.DISTRAKT_APPROVED)
async def backfill_fragment(request: Request):
    """What the Backfill dialog offers for the month on screen: each season the
    stored history finished in it, each season watched right through again in it
    and each film watched in it, with what writing it would do — and how many the
    month already records exactly (app/distrakt/backfill.py decides all of it).

    IT CALLS NO SERVICE FOR A HISTORY: the plays are stored and kept current by
    the passes. Describing a season (its total) is the one lookup, the same one
    every way onto the tracker makes, the title store's answer first.
    """
    user_id = await _distrakt_user_id(request)
    year, month = _viewed_month(request)
    month_key = distrakt_store.month_key(year, month)
    settings = await viewer.settings_for_user(user_id)
    # `ticked=all` / `ticked=none` are the dialog's Tick all / Untick all, the
    # same list drawn again; with neither, each box starts as its offer says.
    context = {"request": request, "month_query": f"?year={year}&month={month}",
               "survey": None, "ticked": request.query_params.get("ticked") or "",
               "note": await _backfill_refusal(user_id, settings, month_key)}
    if not context["note"]:
        context["survey"] = await backfill.survey(user_id, settings, month_key)
    return templates.TemplateResponse(request, "_distrakt_backfill_list.html", context)


@guard.post("/api/distrakt/backfill", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_backfill(request: Request):
    """Write onto the past month on screen what the Backfill dialog's ticked
    boxes name, answered with the month.

    WHICH RECORDS, BY REFERENCE: one `pick:<address>` field per ticked row
    (backfill.Offer.ref). The month is surveyed again here and only what those
    name is written, so nothing arrives here as data — and a ticked address the
    fresh survey no longer offers is skipped and said."""
    user_id = await _distrakt_user_id(request)
    settings = await viewer.settings_for_user(user_id)
    data = await authz.json_body(request)
    chosen = [name[len(_BACKFILL_PICK):] for name, value in data.items()
              if name.startswith(_BACKFILL_PICK) and value]
    year, month = _viewed_month(request)
    month_key = distrakt_store.month_key(year, month)
    refusal = await _backfill_refusal(user_id, settings, month_key)
    if refusal:
        return _month_refusal(request, refusal)
    if not chosen:
        return _month_refusal(request, "Tick at least one record to backfill.")
    applied = await backfill.apply(user_id, settings, month_key, chosen)
    said = _backfilled_message(applied)
    if not applied.seasons and not applied.films:
        return _month_refusal(request, said)
    return await _month_answer(request, user_id, year, month, settings, message=said)


# ---------------------------------------------------------------------------
# a finished season the tracker could not file: the row's two buttons
# ---------------------------------------------------------------------------
#
# lifecycle.finish_of leaves a finished season on the list where the month its
# history names is one the tracker never held, or no play dates its finish, and
# NOTHING FILES OR REMOVES IT BY ITSELF — the row says why and offers these. Each
# press asks the same decision again (lifecycle.standing_finish), so it acts only
# on a season still waiting there, and answers with the month, which files what
# can now be filed.

NOT_WAITING = "That season isn't waiting on your list any more."


@guard.post("/api/distrakt/take-off", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_take_off(request: Request):
    """"Take it off my list": a finished season the tracker could not file
    leaves the viewer's list with NO month record (lifecycle.take_off_list says
    why it is no departure at the services). Its plays are untouched, so they
    still say it was watched, and a backfill of its month can still file it."""
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    try:
        key, season = _row_target(data)
    except RequestError as exc:
        return _month_refusal(request, str(exc))
    settings = await viewer.settings_for_user(user_id)
    found = await lifecycle.standing_finish(user_id, key, season, settings=settings)
    if found is None or found.files or not await lifecycle.take_off_list(user_id, key, season):
        return _month_refusal(request, NOT_WAITING)
    logger.info("tracker: user %s took finished %s S%s off the list unfiled (%s)", user_id,
                key, season, found.month or "undated")
    year, month = _viewed_month(request)
    return await _month_answer(request, user_id, year, month, settings,
                               message="Taken off your list. Its plays still say you watched it.")


@guard.post("/api/distrakt/fill-month", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_fill_month(request: Request):
    """"Fill in that month": the past month a finished season's history names,
    backfilled from the stored history as its own Backfill dialog would with its
    ticks untouched — and that season whatever its tick (backfill.fill). The
    month is then one the tracker holds, so the answer — the month under way,
    built again — files the season there like any other finish.

    Only for a season still waiting, on a month that is over, for a viewer the
    dialog would serve (`_backfill_refusal`, the dialog's own refusals)."""
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    try:
        key, season = _row_target(data)
    except RequestError as exc:
        return _month_refusal(request, str(exc))
    settings = await viewer.settings_for_user(user_id)
    found = await lifecycle.standing_finish(user_id, key, season, settings=settings)
    if found is None or found.files or not found.month:
        return _month_refusal(request, NOT_WAITING)
    refusal = await _backfill_refusal(user_id, settings, found.month)
    if refusal:
        return _month_refusal(request, refusal)
    # The season as the backfill's survey names it: under the key the title
    # store files its plays by now, which a re-key may have moved past the key
    # the list row was written with.
    known = await title_identity.known(str(key))
    filed_as = str(known.triple) if known is not None and known.triple is not None else str(key)
    applied = await backfill.fill(user_id, settings, found.month,
                                  also=[backfill.season_ref(filed_as, season)])
    filled_year, filled_month = distrakt_store.parse_month_key(found.month)
    said = (f"{date(filled_year, filled_month, 1):%B} {filled_year}: "
            f"{_backfilled_message(applied)}")
    if not applied.seasons and not applied.films:
        return _month_refusal(request, said)
    year, month = _viewed_month(request)
    return await _month_answer(request, user_id, year, month, settings, message=said)


def _backfilled_message(applied: backfill.Applied) -> str:
    """What a press wrote, and what it ticked that it could not: an address the
    fresh survey no longer holds is a no-op, and saying so is the difference
    between that and a write that silently lost something."""
    def plural(count: int, word: str) -> str:
        return f"{count} {word}{'' if count == 1 else 's'}"

    wrote = [plural(count, word) for count, word in
             ((applied.seasons, "finished season"), (applied.films, "film")) if count]
    parts = [f"Backfilled {' and '.join(wrote)}." if wrote else "Nothing written."]
    if applied.gone:
        parts.append(f"{plural(applied.gone, 'record')} you ticked "
                     f"{'is' if applied.gone == 1 else 'are'} no longer in your history; "
                     "nothing written for them.")
    if applied.already:
        parts.append(f"{plural(applied.already, 'record')} you ticked "
                     f"{'was' if applied.already == 1 else 'were'} already on this month.")
    return " ".join(parts)


@guard.post("/api/distrakt/abandon", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_abandon(request: Request):
    """Give up on a show+season, or take that back.

    GIVING UP MOVES THE SEASON OFF THE VIEWER'S LIST AND ONTO A MONTH, and the
    month is the one the CLOCK is standing in — not the one being looked at.
    Giving up is an act, and it happens today: somebody browsing March who decides
    they are done with something decided that in September, and recording it
    against March would put a verdict into a month that had already settled.

    TAKING IT BACK MIGRATES THE RECORD THE OTHER WAY, and the month row does not
    survive it. A month records what it settled; this one no longer settled
    anything, so leaving the row behind would have the month go on announcing a
    verdict just withdrawn.

    `abandoned_form` is frozen at the moment of giving up — the inline form the
    notice renders, minus the premiere/finale dates — so that line stays stable
    afterwards however the season's counts move. It falls back to None when there
    is nothing to freeze from, and the renderer then rebuilds a form from the
    stored record.
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    today = clock.today()
    year, month = _viewed_month(request)
    try:
        key, season = _row_target(data)
    except RequestError as exc:
        return _month_refusal(request, str(exc))
    abandoned = bool(data.get("abandoned"))
    viewed_month = distrakt_store.month_key(year, month)
    # An abandon is dated by the clock; see the docstring. The viewed month is
    # still what the response re-renders, and it is what an un-abandon addresses,
    # because that one has to find the record it is undoing.
    acted_month = distrakt_store.month_key(today.year, today.month)

    settings = await viewer.settings_for_user(user_id)
    if abandoned:
        placed = await lifecycle.find_season(user_id, key, season, month=viewed_month)
        if placed is None:
            return _month_refusal(request, "Show/season not found in that month")
        # Said BEFORE the season moves, so a pass that runs meanwhile keeps the
        # show's record at the service until this is answered; the pass then
        # drops the show there only if this was its last season on the tracker.
        # Taking it back needs nothing here: that is an arrival like any other.
        _departing(request, user_id, key, watchlist_writes.Departure.ABANDON)
        show = await _live_form_source(settings, user_id, placed.record, season,
                                       await live.totals_order(user_id))
        rec = await lifecycle.give_up(
            user_id, show, month=acted_month,
            abandoned_form=discord_fmt.freeze_form(show))
    else:
        # Undone on whichever of the two months holds the record: the one it was
        # given up on in, which is normally today's, but a verdict reached in a
        # month now behind us is still the one being withdrawn.
        rec = await lifecycle.take_back(user_id, key, season, month=acted_month,
                                        settings=settings)
        if rec is None and viewed_month != acted_month:
            rec = await lifecycle.take_back(user_id, key, season, month=viewed_month,
                                            settings=settings)
        if rec is None:
            return _month_refusal(request, "Show/season not found in that month")

    return await _month_answer(request, user_id, year, month, settings,
                               message="Marked abandoned" if abandoned else "Un-abandoned")


@guard.post("/api/distrakt/acknowledge-return", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_acknowledge_return(request: Request):
    """Clear the marker on a season that had been finished and grew.

    THE VIEWER DISMISSES IT AND NOTHING ELSE DOES — not time, not the next load.
    The marker exists to say something they would otherwise have to notice on
    their own (a title they remember finishing, sitting back on the list), so
    anything that cleared it without being read would defeat the point of it. That
    is why the flag is stored and why clearing it is a request of its own.

    IT ANSWERS WITH NOTHING BUT THE ACKNOWLEDGEMENT, unlike the row's other
    controls. The ✕ and Abandon change what the month HOLDS, so they hand the
    recomputed month back and the page redraws from it; this changes one flag on
    one row and recomputing a month over it would cost a season lookup per listed
    title to redraw markup the browser can amend in place.
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    try:
        key, season = _row_target(data)
    except RequestError as exc:
        return _month_refusal(request, str(exc))
    if not await distrakt_store.set_came_back(user_id, key, season, False):
        return _month_refusal(request, "That season isn't on your list.")
    # AN EMPTY ANSWER IS THE WHOLE ANSWER: the button asked to be swapped out of
    # existence (hx-target="this", outerHTML), so having nothing to swap in is
    # exactly right. A refusal draws a line instead, which goes out of band and
    # therefore leaves the mark standing to be pressed again.
    return Response(status_code=200)


@guard.post("/api/distrakt/unknown-add", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_unknown_add(request: Request):
    """Say yes to an episode nothing knew about: look the season up NOW, and put
    it on the viewer's list under whichever kind its air dates call for.

    THIS IS WHERE THE COST IS PAID, and it is the only place it may be. The row
    that offered this was rendered from what the history event already said, with
    nothing fetched, precisely so that a viewing life's worth of unmatched
    episodes costs nothing to be asked about. One lookup happens here, for one
    season, because somebody pressed a button.

    THE IDS COME FROM THE ROW THE PAGE WAS SHOWING, narrowed at the boundary the
    same way the ordinary add narrows them. The plays that produced the row did
    not outlive the request that reported them, so there is nothing left on this
    side to read them back off; and a caller naming a different show here could
    equally have named it through the ordinary add, so nothing is reachable this
    way that was not already.
    """
    user_id = await _distrakt_user_id(request)
    settings = await viewer.settings_for_user(user_id)
    # A CATALOGUE LOOKUP, NOT A READ OF ANYBODY'S OWN DATA. What this needs is the
    # instance's client id, exactly as /search and /seasons ask for the same
    # lookup. `viewer.settings_for_user` swaps in the VIEWER's token, so asking
    # `trakt_configured` here asked whether this account had linked Trakt — and
    # refused the whole action to somebody signed in with Simkl alone.
    if not settings.trakt_catalogue_configured:
        return _month_refusal(request, "Not configured")
    data = await authz.json_body(request)
    try:
        key, season = _row_target(data)
    except RequestError as exc:
        return _month_refusal(request, str(exc))
    # THE IDS AND THE TITLE COME OUT OF THE STORE, NOT OUT OF THE REQUEST. The
    # play that raised this question was written down with them
    # (store.open_prompts), so the row the page drew and the record this writes
    # are the same fact read twice from one place — and no id a browser could
    # edit reaches a write, which is the rule the add flow now keeps everywhere.
    asked = await _outstanding_play(user_id, key, season)
    if asked is None:
        return _month_refusal(request, "That question is no longer outstanding.")
    record = {
        "media": key.media, "match_source": key.match_source, "match_id": key.match_id,
        "season": season,
        "ids": dict(asked.get("ids") or {}),
        "title": str(asked.get("title") or ""),
        "network": "",
        # Nothing announced this and no month built it in: the viewer's own
        # viewing is what put it here, which is what this records.
        "added_by": distrakt_store.ADDED_BY_HISTORY,
    }
    # WHAT THE SEASON IS FILED AS is arrival.describe's, paid HERE, on the click:
    # a history prompt is built from a play, which is deliberately thin (see
    # watch_history.EpisodePlay: a lookup per unmatched episode is the cost the
    # ask-the-viewer path exists to avoid) — no network, one service's ids.
    arrived, = await arrival.describe(settings, [record],
                                      order=await live.totals_order(user_id))
    record, detail = arrived.record, arrived.detail
    # Where the title store filed it, which a re-key the arrival caused may have
    # moved — together with the question itself (app/metadata/holders.py).
    key = distrakt_store.record_key(record)
    year, month = _viewed_month(request)

    # THE SAME QUESTION THE ORDINARY ADD ASKS, AND FOR A BETTER REASON HERE. This
    # row exists BECAUSE a play arrived that nothing could place — which for a
    # season already watched right through is precisely what starting it again
    # looks like. Answering yes used to add it at its full episode count with no
    # question, so a re-watch arrived already finished.
    #
    # NOTHING IS WRITTEN WHILE IT IS ASKED, including the prompt's own closure:
    # a question the viewer abandons has to still be there afterwards, or saying
    # nothing would quietly discard the play that raised it.
    ask, already_finished = await _rewatch_question(
        user_id, settings, {**record, **detail, "season": season}, key, season,
        (detail or {}).get("total"), data, title=record["title"])
    if ask:
        year, month = _viewed_month(request)
        return _rewatch_answer(
            request, ask, f"/api/distrakt/unknown-add?year={year}&month={month}",
            {"key": str(key), "season": season})

    if already_finished:
        await _file_finished(
            user_id, distrakt_store.month_key(year, month), record, detail)
    else:
        await lifecycle.follow(user_id, {**record, **detail, "season": season})
        # THE DECISION, AS A FLOOR. A `history_from` says this pass starts here,
        # so the plays before it are the previous run's and are not counted —
        # which is what makes a re-watch show as a current season at zero.
        floor = _valid_day(data.get("history_from"))
        if floor:
            await distrakt_store.set_history_from(user_id, key, season, floor)
    await arrival.write_missing_premieres(settings, {**record, "season": season})
    # ANSWERED, so it stops being asked. Closing it here rather than leaving
    # standing_questions to notice the season is now listed keeps the answer and
    # its effect in one place; that check is the safety net, not the mechanism.
    await distrakt_store.close_prompt(user_id, key, season)
    return await _month_answer(request, user_id, year, month, settings,
                               point_at=(key, season), message="Added")


@guard.post("/api/distrakt/unknown-resume", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_unknown_resume(request: Request):
    """Take back a season the viewer gave up on and has gone back to.

    NOT THE SAME ACT AS ADDING SOMETHING NEW, which is why it is not the same
    route. THE MOVE ITSELF ASKS NOTHING: the record already exists, with the
    counts and dates it was given up on, so it simply moves off the month that
    recorded the verdict and back onto the viewer's list. The month does not keep
    the row — a month records what it settled, and it no longer settled this.

    The RESPONSE is a recomputed month, and that will look the season up like any
    other row it draws, because a season nothing has asked about recently is not
    in the cache. That call belongs to rendering the month, not to taking the
    title back, and it is the same one any load of that month would make.

    THE CALENDAR MARK GOES WITH IT, and that is not a nicety. Giving up turns the
    title away on the main calendar, and that mark is still standing; left there,
    the next load's turn-away reconciliation would read it and give the season up
    all over again. The row would come back given-up with nothing to say why —
    the same failure the un-abandon control was fixed for.
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    try:
        key, season = _row_target(data)
    except RequestError as exc:
        return _month_refusal(request, str(exc))
    year, month = _viewed_month(request)
    month_key = distrakt_store.month_key(year, month)
    # find_shown_season, for the same reason the page's own question now uses it:
    # find_season deliberately stops one month short of the month being read, so a
    # season given up on THIS month is invisible to it. That made the offer and its
    # answer disagree — the row was drawn, and pressing ✓ refused it with "that
    # season isn't recorded as given up on" about a verdict plainly on screen.
    # The kind check below is what keeps the wider search safe: this route acts
    # only on an ABANDONED record, so the completed verdicts the extra step also
    # reaches are refused exactly as they were before.
    placed = await lifecycle.find_shown_season(user_id, key, season, month=month_key)
    if placed is None or placed.month is None or \
            placed.record["kind"] != distrakt_store.RecordKind.ABANDONED:
        return _month_refusal(request, "That season isn't recorded as given up on.")
    settings = await viewer.settings_for_user(user_id)
    await lifecycle.take_back(user_id, key, season, month=placed.month, settings=settings)
    await distrakt_store.close_prompt(user_id, key, season)
    return await _month_answer(request, user_id, year, month, settings,
                               point_at=(key, season), message="Added back")


@guard.post("/api/distrakt/verdict-readd", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_verdict_readd(request: Request):
    """Work a season out again from what the services say now, withdrawing the
    completed verdict this month had reached.

    THE SAME MOVE A SEASON THAT GREW MAKES, and deliberately the same code:
    lifecycle.reopen withdraws the month's verdict, puts the season back on the
    viewer's list and marks it as having come back, all in one transaction so
    there is never a moment when nothing remembers it was ever finished. A second
    withdrawal path written beside that one would be a second answer to "what
    happens to a completed record that turned out not to be true", and the two
    would drift where nobody could see them side by side.

    IT IS THE ONLY WAY A SETTLED RECORD EVER RE-DERIVES ITSELF, which is the point
    of the button existing at all. The page can see that the services no longer
    back a verdict; it may not act on that, because the verdict is a record of
    what somebody watched and only they can say it was wrong.

    THE MONTH UNDER WAY AND NO OTHER. A verdict an earlier month reached is
    history — it says what that month decided, and today's watch state is no
    evidence about it — so this refuses one rather than reaching back. That refusal
    is not merely tidy: find_shown_season composes a search that walks back over
    every month that ever settled anything, so without it a key naming a season
    finished three years ago would take that year's record apart.

    THE SERVICES ARE ASKED ABOUT THIS TITLE BEFORE ANYTHING IS DECIDED, and that
    is the difference between the button working and appearing to undo itself.
    Withdrawing the verdict puts the season back on the viewer's list, where the
    very next thing that happens is the month re-deriving it from the CACHED watch
    state — so a cache still holding the pre-removal counts settles it straight
    back to completed and the row never visibly moves. Observed exactly that way,
    and confirmed by the counts coming out right when a full refresh was pressed
    first.

    A CACHED NUMBER IS NOT GOOD ENOUGH HERE WHATEVER ELSE IS FIXED. This is the
    viewer disputing what the app has just said about one season, so it is the
    control where being wrong is most visible — and a cache can go stale for
    reasons nobody has thought of yet. The reconsideration is therefore decided
    from a fresh read on principle, rather than as a workaround for any one way of
    going stale.

    ONE TITLE, THE CHEAPEST READ EACH SERVICE HAS OF IT. watch_history.refresh_title
    re-reads this title alone from each source the viewer's history holds; a
    service with no id for it is not asked, and a service that cannot be read
    leaves its plays exactly as they were rather than sinking the re-add. A pass
    over the whole history is deliberately not reached for — the viewer asked
    about one season, and asking about everything is what the Refresh button is.
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    try:
        key, season = _row_target(data)
    except RequestError as exc:
        return _month_refusal(request, str(exc))
    month_key = _this_month()
    # THE MONTH'S COMPLETED RECORD ITSELF, not wherever the season is shown. A
    # season that premiered and was finished in one month holds BOTH records
    # there, and find_shown_season answers with the premiere — so this refused
    # the very verdict it was asked about. MEASURED on the owner's account:
    # Halloween Baking Championship S12, premiered and completed in September,
    # answered "isn't recorded as finished this month".
    record = await distrakt_store.find_month_record(
        user_id, month_key, distrakt_store.RecordKind.COMPLETED, key, season)
    if record is None:
        return _month_refusal(request, "That season isn't recorded as finished this month.")
    placed = lifecycle.Placement(record, month_key)
    settings = await viewer.settings_for_user(user_id)
    await watch_history.refresh_title(settings, user_id, placed.record)
    await lifecycle.reopen(user_id, placed, look_up=_season_lookup(
        settings, await live.totals_order(user_id)))
    # The month the VIEWER is looking at is what comes back, which need not be the
    # month the verdict sat on — the same split every other row control makes.
    year, month = _viewed_month(request)
    return await _month_answer(request, user_id, year, month, settings,
                               point_at=(key, season), message="Worked out again")


@guard.post("/api/distrakt/unknown-dismiss", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_unknown_dismiss(request: Request):
    """Say no to an episode nothing knew about, and mean it next time too.

    RECORDED PER SEASON RATHER THAN PER EPISODE. The next episode of the same
    season is the same question, and a refusal that only covered the one play
    would ask again on the very next sitting.

    ONE REFUSAL FOR ALL THREE QUESTIONS the page can ask. "Nothing here knows
    about this", "you gave this up and have gone back to it" and "your services
    have stopped backing the month's verdict that you finished this" are asked for
    different reasons, but the answer no means the same thing to all three — do not
    put this season on my list, stop asking — so it is written down once and read
    once. A separate store per question would let one of them go on asking about a
    season somebody has already refused, in the same words, from a second table.

    THE REFUSAL HAS TO BE STORED OR IT IS NOT A REFUSAL. The row is derived from
    the watch history every time the history is read, so with nothing written down
    it would come straight back on the next load and the ✗ would look broken —
    the same reason taking a calendar row off the tracker has to say so to the
    calendar.

    IT ANSWERS WITH THE ACKNOWLEDGEMENT ALONE. Nothing else on the page changed:
    no record was written, no bucket gained or lost a row, and recomputing a month
    to drop one line would cost a season lookup per listed title.
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    try:
        key, season = _row_target(data)
    except RequestError as exc:
        return _month_refusal(request, str(exc))
    # WHICH QUESTION WAS REFUSED IS READ FROM THE STORE, NOT FROM THE REQUEST, and
    # the discriminator is exact rather than a heuristic: a history question is
    # raised by a play and always has an outstanding row (lifecycle.
    # reconcile_history writes one before the question is ever rendered), while an
    # unbacked verdict is derived from the records on every load and never has
    # one. Asking the store therefore answers it outright — and it keeps a client
    # from being able to choose how long its own refusal lasts, which is the part
    # that should not be up for negotiation.
    asked = await _outstanding_play(user_id, key, season)
    if asked is not None:
        # NOT FOR WHAT HAS BEEN WATCHED SO FAR, and nothing more: the refusal
        # records the plays it answered, so watching more asks again.
        await distrakt_store.dismiss_prompt(
            user_id, key, season, distrakt_store.DISMISSAL_HISTORY,
            covered=await lifecycle.plays_answered(user_id, key, season, asked))
    else:
        await distrakt_store.dismiss_prompt(user_id, key, season,
                                            distrakt_store.DISMISSAL_VERDICT)
    # TWO WRITES BECAUSE THEY SAY DIFFERENT THINGS. The dismissal is the refusal
    # itself — permanent for a verdict, a watermark for a history question.
    # Closing the open prompt retires THIS outstanding question. A decline needs
    # both: without the first the same play asks again, and without the second the
    # row lingers until something else notices it was answered.
    await distrakt_store.close_prompt(user_id, key, season)
    # The ROW asked to be swapped out (outerHTML on the question it sits in), so
    # an empty answer removes it; a refusal is a line out of band and leaves the
    # question standing rather than losing it to a write that never happened.
    return Response(status_code=200)


@guard.post("/api/distrakt/unknown-snooze", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_unknown_snooze(request: Request):
    """Put a question raised by a play off until the month turns.

    THE SAME REFUSAL AS ✗ WITH A DIFFERENT END. ✗ covers the plays it was made
    about and asks again about the next one; this covers every play in the
    viewer's month it was made in — see store.DISMISSAL_MONTH — which is what
    somebody means by "not this month" about an episode they keep watching again.

    ONLY A QUESTION A PLAY RAISED, read from the store as unknown-dismiss reads it.
    An unbacked verdict is a standing condition rather than a viewing, so a month
    has nothing to lapse against and it is refused rather than written as some
    other kind.
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    try:
        key, season = _row_target(data)
    except RequestError as exc:
        return _month_refusal(request, str(exc))
    if await _outstanding_play(user_id, key, season) is None:
        return _month_refusal(request, "That question is no longer outstanding.")
    await distrakt_store.dismiss_prompt(user_id, key, season,
                                        distrakt_store.DISMISSAL_MONTH)
    await distrakt_store.close_prompt(user_id, key, season)
    return Response(status_code=200)


async def _rewatch_target(user_id: int, key: ItemKey, season: int
                          ) -> tuple[dict, lifecycle.Placement] | str:
    """`(the play that raised a re-watch offer, the finished season it is about)`,
    or the sentence refusing it.

    BOTH HALVES ARE READ BACK, NEITHER IS TAKEN FROM THE REQUEST: the play from
    the open question (so its day is the one the offer named) and the verdict
    from wherever it stands — which has to be an earlier month's COMPLETED record,
    the only thing a re-watch offer is ever raised about.
    """
    asked = await _outstanding_play(user_id, key, season)
    if asked is None:
        return "That question is no longer outstanding."
    month_key = _this_month()
    placed = await lifecycle.find_shown_season(user_id, key, season, month=month_key)
    if (placed is None or placed.month is None or placed.month >= month_key
            or placed.record["kind"] != distrakt_store.RecordKind.COMPLETED):
        return "That season isn't recorded as finished in an earlier month."
    return asked, placed


@guard.post("/api/distrakt/rewatch-start", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_rewatch_start(request: Request):
    """Say yes to a re-watch: the season goes on the viewer's list counting from
    the day of the play that raised the offer.

    THE EARLIER MONTH KEEPS ITS RECORD. That viewing happened and was finished;
    this is a second one beside it — the same shape a re-watch added by search
    takes (api_distrakt_add, with a floor), and the same two writes: the roster
    row, then the floor, both before the month is recomputed so the recompute
    counts only this run.

    THE FLOOR IS THE PLAY'S OWN DAY, in the viewer's zone, and not a day the page
    sends. The offer named it, and the question's stored play is where it lives.
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    try:
        key, season = _row_target(data)
    except RequestError as exc:
        return _month_refusal(request, str(exc))
    target = await _rewatch_target(user_id, key, season)
    if isinstance(target, str):
        return _month_refusal(request, target)
    asked, placed = target
    settings = await viewer.settings_for_user(user_id)
    floor = watch_history.local_day(asked["watched_at"], watch_history.viewer_tz(settings))
    if not floor:
        return _month_refusal(request, "That play doesn't say when it was watched.")
    await distrakt_store.clear_prompt_dismissal(user_id, key, season)
    # The record straight from storage keeps no season facts; laid on the
    # store's, the re-watch is listed under the kind the season's airing says.
    (known,) = await lifecycle.with_stored_facts(user_id, [placed.record], settings=settings)
    await lifecycle.follow(user_id, {**known, "season": season, "watched": 0,
                                     "abandoned_form": None})
    await distrakt_store.set_history_from(user_id, key, season, floor)
    await distrakt_store.close_prompt(user_id, key, season)
    year, month = _viewed_month(request)
    return await _month_answer(request, user_id, year, month, settings,
                               point_at=(key, season), message="Re-watch started")


@guard.post("/api/distrakt/rewatch-complete", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_rewatch_complete(request: Request):
    """Say yes to a finale watched again: the season is recorded completed in the
    month that play fell in, beside the earlier month's record.

    ONLY FOR A PLAY OF THE FINALE, checked against the verdict rather than taken
    from which button was pressed — the offer is only drawn for one, and this
    refuses anything else rather than filing a season as finished on the strength
    of one of its middle episodes.
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    try:
        key, season = _row_target(data)
    except RequestError as exc:
        return _month_refusal(request, str(exc))
    target = await _rewatch_target(user_id, key, season)
    if isinstance(target, str):
        return _month_refusal(request, target)
    asked, placed = target
    total = int(placed.record.get("total") or 0)
    if not total or int(asked["number"]) != total:
        return _month_refusal(request, "That play wasn't the season's finale.")
    settings = await viewer.settings_for_user(user_id)
    day = watch_history.local_day(asked["watched_at"], watch_history.viewer_tz(settings))
    if not day:
        return _month_refusal(request, "That play doesn't say when it was watched.")
    await _file_finished(user_id, day[:7], {**placed.record, "season": season}, placed.record)
    await distrakt_store.close_prompt(user_id, key, season)
    year, month = _viewed_month(request)
    return await _month_answer(request, user_id, year, month, settings,
                               point_at=(key, season), message="Recorded as completed")


async def _live_form_source(settings, user_id: int, record: dict, season: int,
                            order=None) -> dict:
    """`record` merged with what the provider says about it right now, for the
    abandoned form that is about to be frozen.

    Degrades to the stored record rather than failing. Giving up is a user ACTION
    and must still succeed — it is not a read to fail on — so an unreachable
    provider costs the line its live counts and nothing else.

    TWO HALVES, TWO DIFFERENT QUESTIONS, AND ONLY ONE OF THEM IS PUBLIC. How long
    the season is, is catalogue data and is asked of whoever the record's own ids
    name (`live.season_detail`) — a form frozen on an instance that reads its
    catalogue from somewhere other than Trakt used to carry the stored record and
    nothing fresh at all. How much of it THIS VIEWER has watched is their own
    data, and it is still read from Trakt alone, behind the private
    `trakt_configured` gate that is genuinely entitled to guard it: a per-source
    answer to that needs the watch-history state this path does not hold, which
    is a different piece of work from swapping a season lookup. Where it cannot
    be read the record keeps its OWN `watched`, which is the number the row the
    viewer just pressed was drawing.
    """
    rec = {**record, "season": season}
    try:
        detail = await live.season_detail(settings, rec, order=order)
    except SourceUnavailable:
        return dict(record)
    form = {**record, **detail, "season": season}
    source_id = (record.get("ids") or {}).get("trakt")
    if not (settings and getattr(settings, "trakt_configured", False)) or source_id is None:
        return form
    # A Trakt linked to another account than the history was read from is asked
    # nothing until the viewer answers the Replace question (history_passes.withheld).
    if "trakt" in await history_passes.withheld(user_id):
        return form
    try:
        watched = await trakt_sync.fetch_watched_map(settings, [source_id])
    except TraktError:
        return form
    # fetch_watched_map answers in Trakt's own (id, season) terms, so this one
    # count is re-filed under the shared identity the record is keyed by.
    return {**form, "watched": watched.get((int(source_id), season), 0)}


@guard.get("/api/distrakt/export", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_export(request: Request):
    """Download the REQUESTING user's complete distrakt dataset as one JSON
    document — every month, show row, watch state, per-season progress, and movie
    watch. Contains no tokens and no other user's data, and doubles as the input
    POST /api/distrakt/restore takes back."""
    user_id = await _distrakt_user_id(request)
    doc = await distrakt_store.export_user_data(user_id)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return JSONResponse(doc, headers={
        "Content-Disposition": f'attachment; filename="distrakt-export-{stamp}.json"',
    })


# The phrase a restore has to be confirmed with. A phrase that has to be READ
# and copied cannot be cleared by muscle memory the way a confirm dialog can, and
# a restore REPLACES this account's tracked data rather than merging into it.
RESTORE_ACK = "REPLACE MY DATA"


def _restore_answer(request: Request, message: str, ok: bool = False) -> Response:
    """The restore panel's one line, redrawn.

    A REFUSAL IS 200 WITH A SENTENCE, like every other drawn refusal here: a
    status code is never swapped (static/js/boost.js's `noSwap`), so a 400 would
    be a button that silently did nothing.
    """
    return templates.TemplateResponse(request, "_distrakt_restore.html", {
        "request": request, "message": message, "ok": ok,
    })


@guard.post("/api/distrakt/restore", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_restore(request: Request):
    """Replace the requesting user's distrakt data with an exported document.

    REPLACE, not merge, in one transaction: a merge would need conflict rules for
    every field and has no clear use case. The restoring user comes from the
    session — any user_id in the file is ignored, so a document can never write
    into someone else's tracker. This is deliberately NOT the same thing as
    POST /api/distrakt/import, which pulls premieres in from the calendar."""
    user_id = await _distrakt_user_id(request)
    body = await authz.json_body(request)
    # THE DOCUMENT ARRIVES AS ONE FIELD OF THE FORM, which is what lets the whole
    # restore be a form. The browser reads the chosen file — the one thing only it
    # can do, because app/authz.py's shape guard admits application/json alone and
    # a cross-origin multipart upload is exactly what that rule exists to refuse —
    # and puts the text in a hidden input. The typed phrase, the submit and the
    # answer are all markup.
    try:
        data = json.loads(str(body.get("payload") or ""))
    except ValueError:
        return _restore_answer(request, "That file isn't readable JSON.")
    if not isinstance(data, dict):
        return _restore_answer(request, "That file is not a tracker export.")
    # THE PHRASE IS CHECKED HERE TOO, not only by the form's own `pattern`. A
    # browser validation is a courtesy to the person typing; this is the one thing
    # standing between a mis-aimed request and somebody's whole tracker, and it
    # used to be checked nowhere but in the page.
    if str(body.get("ack") or "").strip() != RESTORE_ACK:
        return _restore_answer(request, f"Type {RESTORE_ACK} to confirm.")
    try:
        await distrakt_store.restore_user_data(user_id, data)
    except distrakt_store.RestoreError as exc:
        return _restore_answer(request, str(exc))
    except db.DatabaseError as exc:
        logger.warning("distrakt restore failed for user %s", user_id, exc_info=True)
        return _restore_answer(request, f"Could not restore this file: {exc}")
    months = await distrakt_store.list_months(user_id)
    return _and_the_month(_restore_answer(
        request, f"Restored {len(months)} month(s).", ok=True))


async def _share_link_payload(user_id: int) -> dict:
    """What the announcement post's link controls need: the resolved URL plus
    which of the three forms are actually publishable right now, so the selector
    can offer only the ones that would produce a working link."""
    settings = await load_settings()
    row = await share_links.get_or_create(user_id)
    user = await auth.get_user(user_id)
    username = user["username"] if user else None
    urls = share_links.share_urls(row, username, settings.public_base_url)
    return {
        "ok": True,
        "base_url_missing": not bool(settings.public_base_url),
        "url": share_links.post_link_with_view(row, username, settings.public_base_url),
        # None means "whatever the share panel prefers" rather than a fixed form,
        # which is a different state from having picked that same form outright.
        "kind": row["post_link_kind"],
        "preferred_kind": row["preferred_kind"],
        "endpoint": row["post_link_endpoint"],
        "available": {kind: bool(url) for kind, url in urls.items()},
    }


@guard.post("/api/distrakt/share-link", AuthLevel.DISTRAKT_APPROVED)
async def api_distrakt_set_share_link(request: Request):
    """Choose which share-link form the announcement post embeds and which
    calendar view it opens on.

    Both fields are optional and each is only written when present, so the two
    controls save independently. An empty string clears the choice: the link form
    goes back to following the share panel's preferred kind, and the view goes
    back to whatever the owner's share defaults already resolve to.
    """
    user_id = await _distrakt_user_id(request)
    data = await authz.json_body(request)
    kind = data["kind"] or None if "kind" in data else ...
    endpoint = data["endpoint"] or None if "endpoint" in data else ...
    if kind is ... and endpoint is ...:
        return _month_refusal(request, "Nothing to update")
    try:
        await share_links.set_post_link(user_id, kind=kind, endpoint=endpoint)
    except ValueError as exc:
        return _month_refusal(request, str(exc))
    # THE MONTH IS THE ANSWER, because the link is rendered INTO the announcement
    # post: which form it takes and which view it opens on are visible only in
    # the copy block, and the copy blocks ride with the month. It used to be two
    # requests — save, then reload the month — with the selectors rebuilt in
    # between from a payload that was "two shapes of the same answer".
    year, month = _viewed_month(request)
    return await _month_answer(request, user_id, year, month,
                               await viewer.settings_for_user(user_id))
