"""The rankings page and its board API.

HTTP only: parse a request, validate its shape, delegate to core.py, and
turn the answer — or the refusal — into a response. No SQL and no business rules
live here; a rule that appears in this module is a rule the data layer cannot
enforce for the callers that bypass a route.

Every route is RANKER_APPROVED. The grant is the whole gate: unlike the tracker
there is no provider identity to also insist on, because a ranker user builds
their lists by searching with the instance's own credential.

MUTATING REQUESTS CARRY A JSON BODY, INCLUDING DELETE. The app-wide request-shape
middleware refuses any POST/PUT/PATCH/DELETE that is not exactly
`application/json`, which is a deliberate anti-CSRF control — so a client
deleting a board sends `{}` rather than nothing at all.
"""
from __future__ import annotations

import functools
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlencode

import anyio
import anyio.to_thread
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import (HTMLResponse, JSONResponse, RedirectResponse,
                               Response)
from markupsafe import Markup

from . import (core as ranker, exports as ranker_export, grid_builder,
               imports as ranker_import, item_keys, seasons as ranker_seasons,
               sources as ranker_sources)
from .sources import Media
from .. import auth, authz, chrome, details_panel, route_params
from ..auth import AuthLevel
from ..config import load_settings
from ..media import artwork, posters, user_images
from ..perftrace import span
from ..metadata import identity as title_identity
from ..metadata import panel as metadata_panel
from ..metadata import pictures as metadata_pictures
from ..metadata import refresh as metadata_refresh
from ..providers import UnknownSearchService, detail_source, season_choices, title_search
from ..sources import prefs as source_prefs
# THE DETAIL PORTS' failure type, which is not `ranker_sources.SourceUnavailable`:
# that one is this feature's own translation for the search and ratings seams,
# while a details panel asks the shared detail ports directly (see
# app/providers/detail_source.py) and they raise the app-wide one.
from ..providers.base import Source, SourceUnavailable, proxied_image
from ..templating import templates

logger = logging.getLogger(__name__)

router = APIRouter()
guard = authz.Guard(router)

# `private`: this response requires a session, so a shared cache in front of
# the app has no business holding a copy.
_POSTER_CACHE_HEADERS = {"Cache-Control": "private, max-age=86400"}
# "No picture" is the one answer that CHANGES: adding a result files the picture
# its row was drawn with, a calendar sighting files one later, and a lookup that
# failed (rather than finding nothing) is retried by the next asker. Cached for a
# day like a redirect, it outlived all three — a title removed and added again
# drew its empty frame from the browser's copy although the add had just filed
# Simkl's poster. Asking again costs a registry read, never a lookup a recorded
# miss has already settled.
_POSTER_MISS_HEADERS = {"Cache-Control": "private, no-cache"}

# A restore is the one request that legitimately carries whole boards rather than
# a list of keys, so the largest it may be is DERIVED FROM THE CAPS it has to
# hold: every board an account may have, each at the item ceiling. A title as the
# backup writes it MEASURED 350 bytes with no service ids and is ~500 with a full
# set of ids and slugs, and the document travels as a string inside a JSON body,
# which escapes every quote in it — 768 a title covers that with room to spare.
# The caps in the data layer are what actually bound what may be written; this
# only stops something absurd being read into memory first.
RESTORE_BYTES_PER_TITLE = 768
MAX_RESTORE_BYTES = (ranker.MAX_BOARDS_PER_USER * ranker.MAX_ITEMS_PER_BOARD
                     * RESTORE_BYTES_PER_TITLE)

# Search is the one route here that reaches a provider on every call, so it is
# the one that can be turned into an amplifier. The window is short and the
# allowance generous because the caller is a signed-in, approved account typing
# into a debounced box — this bounds a script, not a person.
#
# Stored in `login_attempts` via `auth.rate_limited`/`auth.record_attempt`, the
# same house pattern `share_routes._share_rate_limited` uses for its per-IP
# volume throttle, rather than an in-process counter: a dict's budget would
# silently multiply if the instance ever ran more than one worker.
SEARCH_MAX_PER_WINDOW = 30
SEARCH_WINDOW_SECONDS = 60
MIN_SEARCH_LENGTH = 2
MAX_SEARCH_RESULTS = 20

# How much of the unranked pool comes down in the first response. Everything past
# it arrives a page at a time behind an intersect sentinel, because a board may
# hold thousands of titles and each card is a poster request. Sixty is more than a
# screenful at any window size, so the first page is never what a viewer waits on.
POOL_PAGE_SIZE = 60

# Above this many tiered titles a board draws its tiers closed and each one
# fetches its rows the first time it is opened. At or below it the board simply
# shows itself — every title on screen and pickable without opening anything.
# WHAT PRICES IT IS THE REDRAW, NOT THE FIRST LOAD: every action on the board that
# is not a drag answers with the whole board, so whatever draws open here is drawn
# again on every rename, removal, move and restore. MEASURED (Firefox 155 and
# Chromium 153, headless, a mid-range laptop): a thousand rows open redraw in
# ~630ms and ~590-760ms, a third inside a one-second budget — after the row was
# cut from ~4 KB to ~2 KB (_ranker_row.html sends no indentation and asks for its
# move menu when opened). Past this, Chromium stalls for seconds at a time drawing
# 1,400+ rows, which is what the closed shape is still for at MAX_ITEMS_PER_BOARD.
EAGER_ROW_LIMIT = 1000

# What an export may ask for. Columns below three make a canvas taller than any
# format will encode at the item ceiling, and above six the tiles are too small
# to be worth the pixels.
EXPORT_COLUMNS = (3, 4, 5, 6)
# Full size, or half for somewhere with an attachment limit. Arbitrary scales are
# not offered because every one of them is a different set of rounded constants
# to have looked at.
EXPORT_SCALES = (0.5, 1.0)
MAX_EXPORT_TEXT = 80

# The preview is rendered by exactly the same code as the export, at a size that
# fits beside the options that produced it. Deriving the scale from the column
# count keeps the preview the same shape as the thing it is previewing.
PREVIEW_WIDTH = 600
PREVIEW_FORMAT = "webp"

# TWO CONCURRENT RENDERS, INSTANCE-WIDE — the real memory control. A full-size
# grid at the caps is a canvas of tens of megapixels and a few hundred megabytes
# through encode; a third request waiting a moment is much better than a third
# request the machine cannot hold. Preview renders take a slot too: they are
# smaller, but they are the ones that arrive in bursts as options change.
_render_slots = anyio.Semaphore(2)

# Long enough that holding down the export button cannot queue a stream of
# full-size renders behind the semaphore, short enough that trying a different
# format is not a wait. The semaphore bounds how much memory is in use at once;
# this bounds how much work one account can line up.
EXPORT_COOLDOWN_SECONDS = 20


async def _search_over_budget(user_id: int) -> bool:
    """Whether this account has already spent its search allowance, recording
    this request either way. Volume-only — there is no failed search to count
    separately."""
    key = str(user_id)
    limited = await auth.rate_limited(
        "ranker_search", key, max_attempts=SEARCH_MAX_PER_WINDOW, window_seconds=SEARCH_WINDOW_SECONDS,
    )
    await auth.record_attempt("ranker_search", key, True)
    return limited


def _refusal(exc: ranker.RankerError) -> JSONResponse:
    """The one place a data-layer refusal becomes a status code.

    A board that isn't the caller's answers 404 exactly as a board that does not
    exist does — the two are indistinguishable on purpose, because a caller able
    to tell them apart could enumerate other people's boards.
    """
    if isinstance(exc, ranker.BoardNotFound):
        return authz.error("No such board.", 404)
    if isinstance(exc, ranker.VersionConflict):
        return authz.error(str(exc), 409, reason="version_conflict")
    return authz.error(str(exc), 400)


# ---------------------------------------------------------------------------
# the page and its fragments
# ---------------------------------------------------------------------------
# The board renders SERVER-SIDE and is usable that way. Everything below adds to
# a page that already works: the pool pages itself in behind a sentinel and a
# closed tier fetches its rows, both through the same htmx idioms the calendar
# uses, and neither is load-bearing for seeing what is on a board.

def _tiers_by_priority(categories: list[dict]) -> list[dict]:
    """A board's tiers in the order they are read in: highest priority first.

    Priority is what a tier MEANS relative to the others, and it is already what
    the ranking itself is built from — exports.py orders by exactly this key.
    Drawing the tiers in the order they happened to be CREATED in left the board
    disagreeing with its own export, and left no way to move a tier at all,
    since nothing reorders them by hand.

    Sorted on the way to the page rather than written back, so changing a tier's
    priority in its settings moves it on the next render and no stored order can
    drift out of step with the priorities it is supposed to reflect. The sort is
    stable, so tiers sharing a priority keep the order they already had instead
    of reshuffling under the viewer.
    """
    return sorted(categories, key=lambda c: -int(c["rank_priority"] or 0))


def _board_state(board: dict) -> dict:
    """What the client needs to build a save from, including the parts of the
    board it has not drawn.

    A closed tier renders no rows, so the DOM alone cannot say what is in one —
    and a save that omitted a tier would be refused, while one that named a tier
    with an empty list and the wrong label would overwrite the label. The keys
    and the tier settings are the whole answer and cost almost nothing to send:
    a board at its item cap is that many short strings — some forty kilobytes.
    """
    return {
        "uid": board["uid"],
        "name": board["name"],
        "year": board["year"],
        "media_scope": board["media_scope"],
        "version": board["version"],
        "categories": [
            {
                "uid": category["uid"], "label": category["label"],
                "rank_priority": category["rank_priority"],
                "is_isolated": category["is_isolated"], "colour": category["colour"],
                "items": [item["key"] for item in category["items"]],
            }
            for category in board["categories"]
        ],
        "pool": [item["key"] for item in board["pool"]],
    }


def _board_groups(boards: list[dict]) -> list[dict]:
    """The switcher's year groupings.

    Grouped HERE rather than with a template filter because a board's year is
    optional, and sorting a mixed list of integers and Nones raises. The data
    layer already returns them in the order the switcher wants — years newest
    first, undated last — so this only has to break the run into groups.
    """
    groups: list[dict] = []
    for entry in boards:
        if not groups or groups[-1]["year"] != entry["year"]:
            groups.append({"year": entry["year"], "boards": []})
        groups[-1]["boards"].append(entry)
    return groups


def _pool_url(board_uid: str, after: str) -> str:
    """Where the pool's next page is asked for: the titles after `after`, which is
    the key of the last title the server put on the page before it — a reference,
    not a position (ranker.fetch_pool_after says why a position went wrong)."""
    return f"/rankings/fragments/pool?{urlencode({'board': board_uid, 'after': after})}"


def _rows_url(board_uid: str, category_uid: str) -> str:
    return (f"/rankings/fragments/tier?board={quote(board_uid)}"
            f"&tier={quote(category_uid)}")


def _strips_url(board_uid: str) -> str:
    return f"/rankings/fragments/tier-strips?board={quote(board_uid)}"


def _move_choices(board: dict) -> list[dict]:
    """Where a title on this board can be sent, in the order the board draws its
    tiers, with the pool first.

    TWO THINGS OFFER IT, AND THIS IS WHY THEY AGREE: the bulk Move's list, drawn
    with the page, and a row's own ⇄ menu, asked for when it is opened
    (move_menu_fragment). A destination added to one and not the other would be a
    title that can go somewhere by one route and not the other.

    THE POOL IS THE EMPTY UID, which is what move_items already means by it: "or
    back to the pool when `category_uid` is empty". So a move out of a tier and a
    move between tiers are one request shape rather than two.
    """
    return [{"uid": "", "label": "Pool (unranked)"}] + [
        {"uid": c["uid"], "label": c.get("label") or "Untitled"}
        for c in board["categories"]
    ]


def _pool_context(board_uid: str, items: list[dict], remaining: int) -> dict:
    """One page of the pool, plus the sentinel that asks for the titles after it.
    The last page carries no sentinel, which is what ends the chain."""
    return {
        "items": items,
        # Every row names its board, because its details button asks for a title
        # by board and key and a key is only unique within one board.
        "board_uid": board_uid,
        "next_url": _pool_url(board_uid, items[-1]["key"]) if items and remaining > 0 else None,
        # The sentinel reserves the height its page will take, so arriving cards
        # slot into space already made for them instead of shoving the page down.
        "next_rows": min(remaining, POOL_PAGE_SIZE),
    }


# NOTHING PRE-WARMS A POSTER, and that is a deletion rather than a move. The page
# used to post back the keys of the rows it had just drawn and ask for their
# tiles, which is a second statement of what is on screen — and it raced the
# browser's own requests for the same pictures rather than getting ahead of them.
# GET /api/rankings/poster answers each row with its picture's address through
# the image proxy, spending the title's one lookup there if nothing is recorded,
# and every row's <img> carries `loading="lazy"` so only what is on screen is
# asked for. So the requests the page makes anyway are the warm — and nothing
# lands on disk: tiles are an export's (`_warm_tiles`).


async def _removals_context(user_id: int, board_uid: str) -> dict:
    """The removal history as _ranker_removed.html draws it. One builder for the
    page and the fragment that redraws it, so the two cannot disagree about what
    a board could put back — or about the caps the page states beside it."""
    try:
        removals = await ranker.fetch_removals(user_id, board_uid)
    except ranker.RankerError:
        # A board that went away in another tab has nothing to put back, and the
        # history is not where that should be discovered.
        removals = []
    return {
        "removals": removals,
        # Each Restore button posts to its board, so the list has to know which.
        "board_uid": board_uid,
        "removal_cap": ranker.REMOVAL_HISTORY_PER_BOARD,
        "tier_removal_cap": ranker.TIER_REMOVAL_HISTORY_PER_BOARD,
        "removal_days": ranker.REMOVAL_HISTORY_DAYS,
    }


async def _sources(user_id: int) -> dict[str, object]:
    """Which ways of adding titles this account actually has, ANSWERING BY
    OMISSION: a source that is missing from this map is one the UI renders
    nothing for at all, rather than a disabled button that advertises a feature
    the account cannot reach.
    """
    sources: dict[str, object] = {"search": True}
    # WHICH SERVICES' RATINGS, not whether: the seed control draws one press per
    # linked service that keeps ratings, each naming its service.
    if rated := await ranker_sources.ratings_services(user_id):
        sources["ratings"] = rated
    if await ranker_import.tracker_available(user_id):
        # WHETHER, NOT WHICH YEARS. The import dialog's year list is a fragment of
        # its own now (`import_years_fragment`), asked for when a medium is chosen
        # — so every page load stopped paying for two years-per-medium queries to
        # fill a <select> most visits never open.
        sources["import"] = True
    return sources


@guard.get("/rankings", AuthLevel.RANKER_APPROVED)
async def rankings_page(request: Request):
    """The ranker's own page. Standalone: it needs no other feature's approval
    to be useful. Its search's as-you-type list reads the titles calendar months
    on this instance have stored, and where there are none Enter still asks the
    services for everything.

    `board` selects which one is open, so the switcher is a set of real links
    that work without any script at all — and with htmx they boost into a body
    swap that leaves the stylesheet, the scripts and the drag machinery resident.
    """
    user = await auth.current_user(request)
    return await _rankings_response(request, user, request.query_params.get("board"))


async def _rankings_response(request: Request, user, wanted: str | None, *,
                             notice: str = "", notice_ok: bool = True,
                             removals_open: bool = False, undo: dict | None = None,
                             open_tier: str = "", open_for: str = "",
                             search: dict | None = None, pool_first: str = ""):
    """The rankings page for the board `wanted`, or for the account's first.

    ONE BUILDER FOR EVERY ANSWER THAT IS THE WHOLE PAGE, and that is now every
    action on this page which is not a drag: making a board, renaming, cloning,
    adding a tier, applying the template, writing a tier's settings, taking a
    title off, moving a selection, importing, seeding, and putting a removed title
    back. A second builder would be a second idea of what the page carries, and
    the version a save echoes is exactly the kind of thing two of them would
    disagree about.

    `notice` is a sentence about what the request that drew this page did, and
    `notice_ok` whether it is good news or a refusal, which only decides its
    colour; `removals_open` draws the removal history already open.
    `undo` is what the toast should offer to put back, in the shape a removal
    history entry has (`kind` plus the title's `key` or the tier's `uid`) — it
    draws an Undo beside the sentence, and that Undo is the SAME button the
    removal history carries (_ranker_undo.html), posting to the same route, so
    a title or a tier comes back one way however it is asked for.
    `open_tier` is a tier this request put a title INTO, drawn open with its rows
    whatever the board's size says: a move answers with the page, so a closed
    destination would take the title out of the pool and show it landing nowhere.
    It costs no extra read — the rows are already in `board`.
    `open_for` is the key of the ROW this request acted on, and draws open
    whichever tier that row is in — or, for a row this request took off, the tier
    it was taken out of (`_tier_of`). Changing a row's season, taking it off and
    putting it back all answer with the page, and on a board big enough to draw
    its tiers closed the tier the reader was working in would otherwise come back
    shut around the row they had just changed.
    `search` is a search to draw the page WITH — the query, what it was over, and
    its results. Adding a title answers with the page like everything else here,
    and a page that came back with the search box empty would make adding a second
    title from one search mean searching for it again. Its results are read from
    the cache the search box's own request filled, so redrawing them asks nobody
    and spends nothing.
    `pool_first` is a title to draw at the HEAD of the pool. The pool is paged —
    sixty at a time — and a title just added lands after everything already there,
    so on any board with a full page of unranked titles it would arrive on a page
    nobody is looking at: the count would tick up and nothing else would happen.
    Hoisting it costs nothing that means anything, because the pool stores no
    order at all (every pooled title shares one rank), and it is done before both
    the markup and the copy the client saves from are built so the two cannot
    disagree about it.
    """
    boards = await ranker.fetch_boards(user.user_id)
    wanted = wanted or (boards[0]["uid"] if boards else None)
    board = None
    if wanted:
        # A board may hold thousands of titles, and this reads all of them plus
        # every category, so it is the one part of opening this page that grows
        # with how much somebody has ranked.
        try:
            with span("ranker.fetch_board"):
                board = await ranker.fetch_board(user.user_id, wanted)
        except ranker.RankerError:
            # A uid that is not this account's lands on the board list rather than
            # a 404 page: somebody following a stale link still gets a working
            # switcher, which is what they need in order to go somewhere real.
            board = None
    if board:
        # Once, here, so the markup and the copy the client saves from (below)
        # are built from the same ordering and cannot disagree about it.
        board["categories"] = _tiers_by_priority(board["categories"])
        # By KEY, over the item dicts the pool actually holds — `_board_state`
        # is what turns those into bare keys, further down.
        if pool_first:
            board["pool"] = ([item for item in board["pool"] if item["key"] == pool_first]
                             + [item for item in board["pool"] if item["key"] != pool_first])

    tiered = sum(len(c["items"]) for c in board["categories"]) if board else 0
    context = {
        "request": request,
        # is_admin, calendar_available, ranker_available, version, build
        # for the shared header.
        **chrome.page_context(user),
        # The name the export dialog prefills with: the chosen display name if
        # there is one, else the username. Only a DEFAULT — the dialog's field
        # stays editable, so a one-off export can still say something else.
        "username": user.label,
        "boards": boards,
        "board_groups": _board_groups(boards),
        "board": board,
        "rows_url": _rows_url,
        "board_state": _board_state(board) if board else None,
        "sources": await _sources(user.user_id),
        "rows_open": tiered <= EAGER_ROW_LIMIT,
        "open_tier": open_tier,
        # An empty search draws an empty box and no results, which is the page as
        # it arrives by every other route.
        "search": search or _search_context(),
        "notice": notice,
        "notice_ok": notice_ok,
        "undo": undo,
        "removals_open": removals_open,
        "restore_ack": RESTORE_ACK,
    }
    if board:
        first = board["pool"][:POOL_PAGE_SIZE]
        context.update(_pool_context(board["uid"], first, len(board["pool"]) - len(first)))
        # The rows this answer draws: the pool's first page, and every tier's
        # rows when the board is small enough to draw them open.
        tiered_rows = ([item for category in board["categories"] for item in category["items"]]
                       if tiered <= EAGER_ROW_LIMIT else [])
        await _rows_viewed([*first, *tiered_rows])
        context.update(await _removals_context(user.user_id, board["uid"]))
        if open_for and not open_tier:
            context["open_tier"] = _tier_of(board, context["removals"], open_for)
        context.update(await _export_context(user.user_id, board))
        context["strips_url"] = _strips_url(board["uid"])
        # The bulk Move's destinations, in the order the tiers are drawn.
        context["tiers"] = _move_choices(board)
    return templates.TemplateResponse(request, "ranker.html", context)


async def _rows_viewed(items) -> None:
    """ROWS DRAWN ARE TITLES VIEWED: each row's title, and the season a season
    row is, past its clock — or that no service has described yet — is re-read
    behind the page (app/metadata/refresh.py). The rows draw what the store holds
    now. The row's own filing id rides with its ids, so a title filed by one
    service's id is asked of that service too."""
    metadata_refresh.viewed(
        await load_settings(),
        [metadata_refresh.Wanted(item["media"],
                                 {**(item.get("ids") or {}),
                                  item["match_source"]: item["match_id"]},
                                 item.get("season"))
         for item in items],
        budget=metadata_refresh.ROWS_BUDGET)


def _tier_of(board: dict, removals: list[dict], key: str) -> str:
    """The uid of the tier the row `key` names is in, or was taken out of — ""
    for the pool, a tier deleted since, or a key nothing mentions.

    FROM WHAT THE PAGE HAS ALREADY READ, in that order: the board's own tiers
    first, because a row on the board is where it is now; then the removal
    history, newest first, because a row this request took off is on the board
    no longer and the history is the one record of which tier it left.
    `tier_label` None is a tier deleted since, which is not there to open.
    """
    for category in board["categories"]:
        if any(item["key"] == key for item in category["items"]):
            return category["uid"]
    for entry in removals:
        if entry.get("kind") == "title" and entry.get("key") == key:
            if entry["tier_label"] is None:
                return ""
            return entry["category_uid"] or ""
    return ""


@guard.get("/rankings/fragments/pool", AuthLevel.RANKER_APPROVED)
async def pool_page_fragment(request: Request):
    """The next page of a board's unranked pool: the titles after the one the
    page before it ended on.

    A VIEW, NOT AN API: it answers with the same cards the shell renders inline,
    and nothing else, so a page that arrives late is indistinguishable from one
    that came with the document. It reads only the page it draws, not the board.
    """
    user = await auth.current_user(request)
    board_uid = request.query_params.get("board") or ""
    after = request.query_params.get("after") or ""
    try:
        items, remaining = await ranker.fetch_pool_after(
            user.user_id, board_uid, after, POOL_PAGE_SIZE)
    except ranker.RankerError as exc:
        return _fragment_failure(request, str(exc), _pool_url(board_uid, after),
                                 "ranker-pool-sentinel")
    context = _pool_context(board_uid, items, remaining)
    await _rows_viewed(items)
    return templates.TemplateResponse(
        request, "_ranker_pool_page.html", {"request": request, **context},
    )


@guard.get("/rankings/fragments/tier", AuthLevel.RANKER_APPROVED)
async def category_rows_fragment(request: Request):
    """One tier's rows, fetched the first time it is opened."""
    user = await auth.current_user(request)
    board_uid = request.query_params.get("board") or ""
    category_uid = request.query_params.get("tier") or ""
    retry = _rows_url(board_uid, category_uid)
    try:
        board = await ranker.fetch_board(user.user_id, board_uid)
    except ranker.RankerError as exc:
        return _fragment_failure(request, str(exc), retry, "ranker-rows")
    found = [c for c in board["categories"] if c["uid"] == category_uid]
    if not found:
        return _fragment_failure(request, "No such tier.", retry, "ranker-rows")
    await _rows_viewed(found[0]["items"])
    return templates.TemplateResponse(
        request, "_ranker_category_rows.html",
        {"request": request, "items": found[0]["items"], "board_uid": board["uid"]},
    )


@guard.get("/rankings/fragments/tier-strips", AuthLevel.RANKER_APPROVED)
async def tier_strips_fragment(request: Request):
    """Every tier header's artwork, redrawn.

    THE STRIP IS A VIEW OF WHAT A TIER HOLDS, so the server is the only thing that
    can draw it — and a drag, a nudge or the move menu changes what a tier holds
    without the server hearing about it until the save lands. Every other action
    on this page answers with the board and redraws them for free; this is what
    those three ask for once their save has been accepted.

    THE WHOLE BOARD'S IN ONE ANSWER, out of band. A drag moves a title out of one
    tier and into another, so two of them change at once, and reading the board is
    one query either way.
    """
    user = await auth.current_user(request)
    try:
        board = await ranker.fetch_board(user.user_id, request.query_params.get("board") or "")
    except ranker.RankerError:
        # A board that went away in another tab has no headers to redraw, and this
        # is not where that should be discovered.
        return HTMLResponse("")
    return templates.TemplateResponse(
        request, "_ranker_tier_strips.html",
        {"request": request, "categories": _tiers_by_priority(board["categories"]),
         "board_uid": board["uid"]},
    )


@guard.get("/rankings/fragments/row", AuthLevel.RANKER_APPROVED)
async def row_fragment(request: Request):
    """One title's row, exactly as the shell draws it inline.

    EVERY TITLE THAT ARRIVES AFTER FIRST PAINT IS DRAWN FROM THIS: a search
    result clicked or dragged in, and a removed title put back. All of them reach
    the page only once the title is on the board, so the server renders every
    row there is and the page carries no second builder of one — what lands is
    _ranker_row.html, byte for byte.

    A TITLE THE BOARD DOES NOT HOLD DRAWS AS NOTHING, at 200 like every fragment
    here. The one way to ask about one is a row still on its way when another tab
    took the title off, and nothing is the honest row for that: the placeholder
    that asked goes away, and the version check on the next save is what says
    the board moved.
    """
    user = await auth.current_user(request)
    board_uid = request.query_params.get("board") or ""
    try:
        item = await ranker.fetch_item(user.user_id, board_uid, request.query_params.get("key"))
    except ranker.RankerError:
        return HTMLResponse("")
    return templates.TemplateResponse(
        request, "_ranker_row.html",
        {"request": request, "item": item, "board_uid": board_uid},
    )


@guard.get("/rankings/fragments/move-menu", AuthLevel.RANKER_APPROVED)
async def move_menu_fragment(request: Request):
    """Where one title can be moved to: the pool and every tier, in the order the
    board draws them — the same `_move_choices` the bulk Move's list is drawn from.

    ASKED FOR THE FIRST TIME A ROW'S ⇄ IS PRESSED, rather than drawn with every row:
    a board redraws every row on every action that is not a drag, and a menu is
    opened for one title at a time (_ranker_move_menu.html has the measurement).

    A TITLE THE BOARD DOES NOT HOLD DRAWS AS NOTHING, at 200 like every fragment
    here — another tab took it off, and an empty menu is the honest answer.
    """
    user = await auth.current_user(request)
    board_uid = request.query_params.get("board") or ""
    key = request.query_params.get("key") or ""
    try:
        item = await ranker.fetch_item(user.user_id, board_uid, key)
        board = await ranker.fetch_board(user.user_id, board_uid)
    except ranker.RankerError:
        return HTMLResponse("")
    board["categories"] = _tiers_by_priority(board["categories"])
    return templates.TemplateResponse(request, "_ranker_move_menu.html", {
        "request": request, "board_uid": board_uid, "key": item["key"],
        "tiers": _move_choices(board),
    })


@guard.get("/rankings/fragments/seasons", AuthLevel.RANKER_APPROVED)
async def seasons_fragment(request: Request):
    """What one show row can be set to: the whole show, or any of its seasons.

    ASKED FOR WHEN THE ROW'S SEASON BUTTON IS FIRST PRESSED (_ranker_row.html),
    never with the row: listing a show's seasons is a lookup at a service and a
    board draws up to a thousand rows. The first press pays for it; the answer is
    cached upstream like every other per-title read.

    WHICH SERVICE LISTS THE SEASONS IS THE ONE THAT DESCRIBES THE TITLE
    (detail_source.choose, as the details panel asks), with the instance's
    catalogue credential for the reason the panel gives: a season list is public
    and the same for everybody.

    WHAT IS OFFERED, GREYED AND SUGGESTED is app/ranker/seasons.py's; this only
    gathers its inputs. A lookup that fails or has nobody to ask still draws the
    whole show and whatever the board and the viewer already know of, and says
    why the rest is missing — the control is never an empty box.

    A TITLE THE BOARD DOES NOT HOLD, OR A FILM, DRAWS AS NOTHING, at 200 like
    every fragment here.
    """
    user = await auth.current_user(request)
    board_uid = request.query_params.get("board") or ""
    try:
        item = await ranker.fetch_item(user.user_id, board_uid, request.query_params.get("key"))
        held = await ranker.held_seasons(user.user_id, board_uid, item["key"])
    except ranker.RankerError:
        return HTMLResponse("")
    if item["media"] != Media.SHOW:
        return HTMLResponse("")
    parsed = ranker.parse_key(item["key"])
    listed, note = [], ""
    settings = await load_settings()
    chosen = detail_source.choose(settings, item["ids"])
    if chosen is None:
        note = "No service here can list this show's seasons."
    else:
        try:
            # FROM THE TITLE STORE, kept there when it has to be asked: the same
            # list a row made into one of these seasons draws its count and name
            # from (app/metadata/labels.py).
            listed = await metadata_panel.season_list(settings, chosen, Media.SHOW,
                                                      ids=item["ids"])
            await _remember_season_art(item["tmdb"], chosen.source, listed)
        except SourceUnavailable:
            logger.warning("Season list failed for %s", chosen.source, exc_info=True)
            note = "Couldn't list this show's seasons just now."
        if not listed and not note:
            note = "No seasons are listed for this show yet."
    options = season_choices.season_options(
        listed, held=held, current=item["season"],
        finished=await ranker_import.latest_finished_season(user.user_id, parsed.title),
        now=datetime.now(timezone.utc))
    return templates.TemplateResponse(request, "_ranker_season_menu.html", {
        "request": request, "board_uid": board_uid, "key": item["key"],
        "options": options, "note": note,
    })


# THE REMOVAL HISTORY HAS NO FRAGMENT OF ITS OWN ANY MORE. It used to redraw
# itself on an event the page fired after a removal; a removal answers with the
# whole page now, and so does a restore, so the list arrives with everything else
# and there is nothing left to keep in step.


# ---------------------------------------------------------------------------
# a title's details panel
# ---------------------------------------------------------------------------

# THE SEASON A WHOLE-SHOW ROW'S PANEL OPENS ON. A season row opens on its own
# season — that is what the row is. A whole-show row has no season of its own to
# open on, and asking with none at all is not an option: a Trakt lookup naming no
# season answers no episode list and no season count, which leaves the panel
# nothing to build a picker from. The first season is the one every show with
# seasons has, and it is where the title begins; the picker reaches the rest.
_OPENING_SEASON = 1


@guard.get("/rankings/fragments/details", AuthLevel.RANKER_APPROVED)
async def item_details_fragment(request: Request):
    """The details panel for one title on a board."""
    return await _item_details(request, season_only=False)


@guard.get("/rankings/fragments/details/season", AuthLevel.RANKER_APPROVED)
async def item_details_season_fragment(request: Request):
    """One season of a board title's panel — what a season tab fetches. The same
    question as the panel, asked about another season, and a route of its own
    for the reason the calendar's twin gives: the tab's address is this panel's
    address with `/season` on the end (details_panel.season_tabs)."""
    return await _item_details(request, season_only=True)


async def _item_details(request: Request, *, season_only: bool) -> Response:
    """The details panel for one board title, or one season of it.

    THE SAME PANEL EVERY OTHER SURFACE OPENS — templates/_details.html, drawn by
    app/details_panel.py — so a title reads the same here as on the calendar.

    A TITLE IS NAMED BY ITS BOARD AND ITS KEY, AND EVERYTHING ELSE COMES FROM THE
    ROW. The ids that decide who is asked, the medium, the name and the picture
    are read off the stored tier_items row the caller's own board holds, which is
    the tracker's rule for its roster and for the same reason: a request cannot
    point the lookup at a title the board does not have. A season tab carries
    those two names and the season (`carry`), and nothing else a caller spelled is
    rendered back.

    THE STRIP IS THE WIDEST OF THREE COUNTS, each a floor: the row's own (for a
    title imported from finished viewing that is the seasons WATCHED, not the
    seasons there are), the season opened, and the describing service's.

    WHAT THIS VIEWER WATCHED is drawn as on every signed-in panel — a film's
    plays, a season's ticks — and asked of the board's one adapter
    (imports.viewer_plays), which answers None for an account without the
    tracker: this module still does not know it exists
    (tests/ranker/test_standalone.py holds that).

    The instance's catalogue credential, for the reason a board search uses it:
    everything this draws is public, shared and cached for every viewer.
    """
    user = await auth.current_user(request)
    params = request.query_params
    try:
        item = await ranker.fetch_item(user.user_id, params.get("board") or "", params.get("key"))
    except ranker.RankerError:
        return details_panel.gap(request, "That title is no longer on this board.")
    media = item["media"]
    # A tab names the season it asks about; the panel itself opens on the row's
    # own season, and a whole-show row on the first.
    season = None
    if media != Media.MOVIE:
        season = route_params.season(params.get("season"))
        if season is None:
            season = item["season"] if item["season"] is not None else _OPENING_SEASON
    settings = await load_settings()
    chosen = detail_source.choose(settings, item["ids"])
    if chosen is None:
        return await _described_by_the_board(request, user.user_id, item, season_only,
                                             reachable=False)
    try:
        # A season the chosen service has no episodes of is answered by the next
        # service that does (detail_source.for_season). A whole panel also pools
        # every service's videos; a season tab draws none, so it asks for none.
        describe = (metadata_panel.describe_season if season_only
                    else metadata_panel.describe_panel)
        chosen, details = await describe(settings, chosen, item["ids"], media, season)
    except SourceUnavailable:
        # Drawn rather than answered with a status, like every fragment here, and
        # in the sentence every other surface's panel uses for a failed lookup:
        # a service's own rate-limit message is not something a reader can act on.
        logger.warning("Detail lookup failed for %s", chosen.source, exc_info=True)
        return details_panel.gap(request, "⚠️ Could not load details for this item.")
    if details is None:
        return await _described_by_the_board(request, user.user_id, item, season_only,
                                             reachable=True)
    # A PANEL OPENED IS A TITLE VIEWED (app/metadata/refresh.py).
    metadata_refresh.viewed(
        settings, [metadata_refresh.Wanted(media, {**item["ids"], **(details.get("ids") or {})},
                                           season)],
        budget=metadata_refresh.PANEL_BUDGET)
    progress = await ranker_import.viewer_plays(
        user.user_id, item_keys.parse_board_key(item["key"]).title, season,
        {**item["ids"], **(details.get("ids") or {})})
    if season_only:
        return details_panel.season_pane(request, details, media=media, season=season,
                                         progress=progress)
    return details_panel.panel(
        request, details, media=media, season=season, progress=progress,
        title=item["label"], poster=await _panel_picture(user.user_id, item),
        # The row's ids first and the answer's beside them: which services know a
        # title is a fact about the row, and a Trakt-described answer carries no
        # Simkl id to build that button from. Beneath both, every id the title
        # store knows for it (identity.every_id).
        links=detail_source.outbound_links(await title_identity.every_id(
            media, {**item["ids"], **(details.get("ids") or {})}), media),
        carry=("board", "key"),
        actions=_collection_action(params.get("board") or "", item, chosen, details))


def _collection_action(board_uid: str, item: dict, chosen, details: dict) -> str:
    """The panel's "add the whole collection" button, for a film TMDB described
    as one of a collection (ranker_sources.film_collection says why only TMDB's
    word counts); "" otherwise."""
    collection = details.get("collection") or {}
    if item["media"] != Media.MOVIE or chosen.source != Source.TMDB or not collection:
        return ""
    return Markup(templates.get_template("_ranker_collection.html").render(
        board_uid=board_uid, key=item["key"], collection=collection))


@guard.post("/rankings/boards/{board_uid}/items/collection", AuthLevel.RANKER_APPROVED)
async def add_film_collection(board_uid: str, request: Request):
    """Add every film of the collection a board's film row belongs to, and answer
    with the page and a sentence saying what arrived.

    THE REQUEST NAMES A ROW, NEVER A TITLE: the row's key on this board. Which
    collection that film is in comes from TMDB's description of it, and which
    films the collection holds from TMDB's own list (ranker_sources), so the
    films the board receives are what TMDB said. They arrive through the board's
    one add path and its arrival rule (ranker.add_titles), registered with the
    title store in bounded turns before that transaction, so a long series does
    not hold the write lock for every film at once. A film the board holds
    already — the one the panel was opened on, at least — adds nothing.

    ALWAYS 200 WITH THE OUTCOME SAID ON THE PAGE, as a search add answers: this
    answer replaces the page."""
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    notice, ok = "", True
    try:
        notice = await _add_collection(user.user_id, board_uid, data.get("key"))
    except ranker.RankerError as exc:
        notice, ok = str(exc), False
    return await _rankings_response(request, user, board_uid, notice=notice, notice_ok=ok)


async def _add_collection(user_id: int, board_uid: str, key: Any) -> str:
    """What adding the collection of the film `key` names did, in a sentence.
    Raises RankerError with the sentence to show when it cannot."""
    item = await ranker.fetch_item(user_id, board_uid, key)
    settings = await load_settings()
    try:
        collection = await ranker_sources.film_collection(settings, item)
        if not collection:
            raise ranker.ValidationError("TMDB doesn't list this film as part of a collection.")
        films = await ranker_sources.collection_items(settings, collection)
    except SourceUnavailable:
        raise ranker.ValidationError(
            "Couldn't reach TMDB for the collection just now — try again in a moment.") from None
    name = collection.get("name") or "the collection"
    if not films:
        raise ranker.ValidationError(f"TMDB lists no films in {name}.")
    added, _converted = await ranker.add_titles(user_id, board_uid, films, added_from="manual",
                                                in_turns=True)
    if not added:
        return f"Every film of {name} is already on this board."
    return f"Added {added} film{'s' if added != 1 else ''} of {name} to the pool."


async def _described_by_the_board(request: Request, user_id: int, item: dict,
                                  season_only: bool, *, reachable: bool) -> Response:
    """The panel drawn from what the board's own row knows, for a title nobody
    here can describe.

    NOT A BLANK AND NOT A REFUSAL. The row stores the title's name, network,
    runtime and usually a picture, which is the start of what the panel shows, so
    it opens on those — every other key the template reads is simply absent — and
    says, where the episodes would have been, why there are none. A panel that
    opened empty would read as a lookup that failed rather than as a title with
    nobody to ask.

    `reachable` tells the two cases apart, because a reader can act on them
    differently: a title added with no id any service issues can never be looked
    up, while one whose services are not set up on this instance could be.
    """
    if season_only:
        # Tabs are drawn only on a panel a service described, so this is a tab
        # whose title lost its answer between one press and the next.
        return details_panel.gap(request, "Nothing here can describe this item.")
    media = item["media"]
    lead = "Nothing more to show" if media == Media.MOVIE else "No seasons or episodes to show"
    reason = ("the services that know this title are not set up here, and nothing "
              "about it has been looked up before" if reachable else
              "it was added to this board without an id from any service this app "
              "can ask, so there is nobody to ask about it")
    facts = {"title": item["title"] or "", "network": item["network"] or "",
             "runtime": item["runtime"]}
    return details_panel.panel(
        request, facts, media=media, season=None,
        title=item["label"], poster=await _panel_picture(user_id, item),
        links=detail_source.outbound_links(await title_identity.every_id(media, item["ids"]),
                                           media),
        note=f"{lead}: {reason}.")


async def _panel_picture(user_id: int, item: dict) -> str:
    """The picture the row itself is drawn with, through the image proxy, when
    one is recorded — the season's own on a season row.

    ONLY AN ADDRESS ALREADY RECORDED, never a lookup and never the row's own
    redirect. A row's <img> hides itself when its picture turns out not to
    exist; the panel's does not, so an address that might 404 would draw a
    broken picture where the empty string — which the panel reads as "use the
    describing service's own poster" — draws a real one.
    """
    title, choices, order = await _row_choices(user_id, item, look_up=False)
    return metadata_pictures.drawn(await load_settings(), title, choices, order)


def _fragment_failure(request: Request, message: str, retry_url: str, target: str):
    """A fragment that could not be built renders AS A GAP with a Retry button
    that re-requests exactly itself, following the calendar's day fragments. One
    unreachable piece of a board must not take the board down with it."""
    return templates.TemplateResponse(request, "_ranker_failed.html", {
        "request": request, "error": message, "retry_url": retry_url, "target": target,
    })


# ---------------------------------------------------------------------------
# boards
# ---------------------------------------------------------------------------

@guard.get("/api/rankings/boards", AuthLevel.RANKER_APPROVED)
async def list_boards(request: Request):
    user = await auth.current_user(request)
    return JSONResponse({"ok": True, "boards": await ranker.fetch_boards(user.user_id)})


# ---------------------------------------------------------------------------
# what a board's own controls do
# ---------------------------------------------------------------------------
# EVERY ACTION ON THIS PAGE THAT IS NOT A DRAG POSTS ITSELF AND IS ANSWERED WITH
# THE PAGE. They used to edit the page's copy of the board and then save the whole
# layout, which meant the browser held the rules — what a tier may be called,
# which uid a new one gets, what "apply the template" means — and the server saw
# only the arrangement that came out of them.
#
# THE ANSWER IS THE WHOLE PAGE (`_rankings_response`) rather than a patch of it,
# for the reason the restore already gave: the layout the next save reads and the
# version it echoes both come back from the server, so nothing on this side has to
# adjust two copies of the board and keep them agreeing. What it costs is a drag
# made in the last moment — and that is what the flush in static/js/ranker/save.js
# is for, which writes a pending arrangement before any of these is sent.
#
# WHICH BOARD IS ON SCREEN RIDES ON THE ADDRESS (`?board=`), never in the body: it
# is a reference the server resolves, so a refusal can redraw the page the reader
# was looking at instead of guessing at one.

def _elsewhere(path: str) -> Response:
    """Take the page somewhere else, the way following a link would.

    `HX-Location` is a client-side GET of `path` swapped into the body with the
    address pushed — the same arrival a boosted link produces — so a board that
    has just been made, cloned or deleted lands on ITS OWN URL. Answering with the
    page instead would draw the right board under the wrong address, and a reload
    would then go back to the board that is gone.

    204 rather than an empty 200: htmx acts on this header before it decides
    anything about swapping, and a status the no-swap list already covers is the
    safer thing to be holding if it ever stops doing so.
    """
    return Response(status_code=204, headers={"HX-Location": path})


def _viewed_board(request: Request) -> str | None:
    """The board the page making this request is showing."""
    return request.query_params.get("board")


@guard.post("/rankings/boards/new", AuthLevel.RANKER_APPROVED)
async def new_board(request: Request):
    """Make a board and open it. The uid is the server's (ranker.new_uid)."""
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    try:
        board = await ranker.create_board(
            user.user_id, uid=ranker.new_uid("board"), name=str(data.get("name") or ""))
    except ranker.RankerError as exc:
        return await _rankings_response(request, user, _viewed_board(request),
                                        notice=str(exc), notice_ok=False)
    return _elsewhere(f"/rankings?board={quote(board['uid'])}")


@guard.post("/rankings/boards/{board_uid}/rename", AuthLevel.RANKER_APPROVED)
async def rename_board(board_uid: str, request: Request):
    """Rename the open board. The address does not change, so this answers with
    the page rather than going anywhere."""
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    notice, ok = "Renamed.", True
    try:
        await ranker.update_board(user.user_id, board_uid, name=str(data.get("name") or ""))
    except ranker.RankerError as exc:
        notice, ok = str(exc), False
    return await _rankings_response(request, user, board_uid, notice=notice, notice_ok=ok)


@guard.post("/rankings/boards/{board_uid}/clone", AuthLevel.RANKER_APPROVED)
async def clone_board(board_uid: str, request: Request):
    """Copy this board, its tiers and everything in them, and open the copy."""
    user = await auth.current_user(request)
    await authz.json_body(request)
    try:
        board = await ranker.clone_board(user.user_id, board_uid, uid=ranker.new_uid("board"))
    except ranker.RankerError as exc:
        return await _rankings_response(request, user, board_uid,
                                        notice=str(exc), notice_ok=False)
    return _elsewhere(f"/rankings?board={quote(board['uid'])}")


@guard.post("/rankings/boards/{board_uid}/delete", AuthLevel.RANKER_APPROVED)
async def delete_board(board_uid: str, request: Request):
    """Delete a board and everything on it. Lands on the switcher, which is where
    a page whose board no longer exists belongs."""
    user = await auth.current_user(request)
    await authz.json_body(request)
    try:
        await ranker.delete_board(user.user_id, board_uid)
    except ranker.RankerError as exc:
        return await _rankings_response(request, user, board_uid,
                                        notice=str(exc), notice_ok=False)
    return _elsewhere("/rankings")


@guard.post("/rankings/boards/{board_uid}/tiers/new", AuthLevel.RANKER_APPROVED)
async def new_tier(board_uid: str, request: Request):
    """Add one tier. Its uid is the server's, and its label is validated where
    every other tier label is (ranker.add_categories)."""
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    notice, ok = "Tier added.", True
    try:
        await ranker.add_categories(
            user.user_id, board_uid,
            [{"uid": ranker.new_uid("tier"), "label": data.get("label")}])
    except ranker.RankerError as exc:
        notice, ok = str(exc), False
    return await _rankings_response(request, user, board_uid, notice=notice, notice_ok=ok)


@guard.post("/rankings/boards/{board_uid}/tiers/template", AuthLevel.RANKER_APPROVED)
async def apply_tier_template(board_uid: str, request: Request):
    """Add whichever of the S/A/B/C/D/F set this board has not got.

    THE SET IS ranker.TIER_TEMPLATE AND THE UIDS ARE ITS OWN. A board seeded from
    ratings already holds tiers with those exact uids, so creating them under
    fresh ones would give it two S tiers — which is why this is the one create
    that does not go through `new_uid`.
    """
    user = await auth.current_user(request)
    await authz.json_body(request)
    try:
        created = await ranker.add_categories(user.user_id, board_uid,
                                              list(ranker.TIER_TEMPLATE))
        notice = (f"Added {created} tier(s)." if created else
                  "Those tiers are already on this board.")
        ok = True
    except ranker.RankerError as exc:
        notice, ok = str(exc), False
    return await _rankings_response(request, user, board_uid, notice=notice, notice_ok=ok)


@guard.get("/rankings/fragments/tier-settings", AuthLevel.RANKER_APPROVED)
async def tier_settings_fragment(request: Request):
    """One tier's settings dialog, DRAWN FROM THE TIER rather than filled in from
    the page's copy of it.

    THE WHOLE OVERLAY IS THE ANSWER, and it arrives already open, swapped over the
    placeholder that asked. That is what stops a dialog opening on the tier before
    this one while this one's values are still on the way: there is no standing
    dialog to leave stale, because the dialog IS the response.
    """
    user = await auth.current_user(request)
    board_uid = request.query_params.get("board") or ""
    tier_uid = request.query_params.get("tier") or ""
    category = None
    try:
        board = await ranker.fetch_board(user.user_id, board_uid)
        category = next((c for c in board["categories"] if c["uid"] == tier_uid), None)
    except ranker.RankerError:
        board = None
    return templates.TemplateResponse(request, "_ranker_tier_settings.html", {
        "request": request, "board_uid": board_uid, "category": category,
        "max_label": ranker.MAX_CATEGORY_LABEL,
        "max_priority": ranker.MAX_RANK_PRIORITY,
    })


@guard.post("/rankings/boards/{board_uid}/tiers/{tier_uid}/settings",
            AuthLevel.RANKER_APPROVED)
async def save_tier_settings(board_uid: str, tier_uid: str, request: Request):
    """Write one tier's label, priority, colour and isolation."""
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    notice, ok = "Tier saved.", True
    try:
        await ranker.update_category(
            user.user_id, board_uid, tier_uid,
            label=data.get("label"), rank_priority=data.get("rank_priority"),
            colour=data.get("colour"), is_isolated=route_params.ticked(data.get("is_isolated")))
    except ranker.RankerError as exc:
        notice, ok = str(exc), False
    return await _rankings_response(request, user, board_uid, notice=notice, notice_ok=ok)


@guard.post("/rankings/boards/{board_uid}/tiers/{tier_uid}/delete",
            AuthLevel.RANKER_APPROVED)
async def delete_tier(board_uid: str, tier_uid: str, request: Request):
    """Delete one tier, and offer to put it back.

    Its titles RETURN TO THE POOL rather than going with it, so a mis-click costs
    the arrangement of one tier and not the titles in it — and what that
    arrangement was is kept in the board's removal history (ranker.delete_category),
    so the Undo in the toast is the history's own Restore button, which outlives
    the toast, the page and the tab.
    """
    user = await auth.current_user(request)
    await authz.json_body(request)
    undo = None
    try:
        returned = await ranker.delete_category(user.user_id, board_uid, tier_uid)
        notice, ok = f"Tier deleted — its {_titles(returned)} went back to the pool.", True
        undo = {"kind": "tier", "uid": tier_uid}
    except ranker.RankerError as exc:
        notice, ok = str(exc), False
    return await _rankings_response(request, user, board_uid, notice=notice,
                                    notice_ok=ok, undo=undo)


def _titles(count: int) -> str:
    return f"{count} title" if count == 1 else f"{count} titles"


def _tier_restore_notice(result: ranker.TierRestore) -> str:
    """What putting a tier back did, IN FULL — "Put back S with 8 of its 10
    titles; 2 had been placed in other tiers since." A partial restore that read
    as a whole one would be a silent loss, which is the one failure the tier
    history exists to prevent, so every title the tier held is accounted for in
    the sentence."""
    name = result.label or "Untitled"
    held = result.held
    if result.already:
        said = f"{name} was already on the board"
        if held:
            said += f"; {result.returned} of its {_titles(held)} are in it now"
    elif not held:
        said = f"Put back {name}"
    elif result.returned == held:
        said = f"Put back {name} with {'its' if held == 1 else 'all'} {_titles(held)}"
    else:
        said = f"Put back {name} with {result.returned} of its {_titles(held)}"
    missing = []
    if result.placed:
        where = "another tier" if result.placed == 1 else "other tiers"
        missing.append(f"{result.placed} had been placed in {where} since")
    if result.removed:
        missing.append(f"{result.removed} had been taken off the board since")
    return "; ".join([said, *missing]) + "."


@guard.post("/rankings/boards/{board_uid}/items/remove", AuthLevel.RANKER_APPROVED)
async def remove_board_item(board_uid: str, request: Request):
    """Take one title off the board, and offer to put it back.

    THE OFFER IS THE SAME BUTTON THE REMOVAL HISTORY DRAWS. The toast's Undo posts
    to the restore route with the same key, so there is one way a title comes back
    however it is asked for — and the history behind it outlives the toast, the
    page and the tab, which the nine-second offer never did.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    key = str(data.get("key") or "")
    undo = None
    try:
        removed = await ranker.remove_items(user.user_id, board_uid, [key])
        notice, ok = ("Removed from the board.", True) if removed else (
            "That title was not on this board.", False)
        undo = {"kind": "title", "key": key} if removed else None
    except ranker.RankerError as exc:
        notice, ok = str(exc), False
    return await _rankings_response(request, user, board_uid, notice=notice,
                                    notice_ok=ok, undo=undo, open_for=key)


# The prefix a bulk move names each chosen title with. ONE FIELD PER KEY, the
# shape the calendar's filter chips already use, because json-enc turns a
# repeated name into a list only when there is more than one of it — so a
# selection of one would arrive as a string where a selection of two arrives as a
# list, and every reader would have to know that.
PICK_PREFIX = "pick:"


def _picked(data: dict) -> list[str]:
    """The item keys a form named with `pick:<key>`, in the order they arrived."""
    return [name[len(PICK_PREFIX):] for name in data if name.startswith(PICK_PREFIX)]


@guard.post("/rankings/boards/{board_uid}/items/move", AuthLevel.RANKER_APPROVED)
async def move_board_items(board_uid: str, request: Request):
    """Move the checked titles — picked in the pool, in any tier, or in both —
    into a tier, or back to the pool when the tier is empty.

    A BULK MOVE IS A LAYOUT CHANGE LIKE A DRAG, so it bumps the board's version
    and answers with the page: the arrangement the next drag saves from is the
    server's own, and the selection is gone because the page it was made on is.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    notice, ok = "", True
    try:
        moved = await ranker.move_items(user.user_id, board_uid, _picked(data),
                                        data.get("tier"))
        notice = f"Moved {moved} title(s)."
        # WHERE THEY WENT, DRAWN OPEN. Moving into the pool names no tier and
        # needs none: the pool is always on screen.
        landed = str(data.get("tier") or "")
    except ranker.RankerError as exc:
        notice, ok = str(exc), False
        landed = ""
    return await _rankings_response(request, user, board_uid, notice=notice,
                                    notice_ok=ok, open_tier=landed)


async def _stored_season_list(settings, ids: Mapping[str, Any], tmdb: Any = None) -> list[dict]:
    """The season list of the show `ids` names, AS THIS INSTANCE ALREADY HOLDS IT
    — in the title store, or in the describing service's response cache, and then
    kept in the store — never a request. [] when nobody can describe the show or
    nothing is held.

    WHAT A ROW BECOMING A SEASON DRAWS ITS COUNT AND NAME FROM, through the title
    store (app/metadata/labels.py). Every way a row gets a season follows a moment
    that fetched this list anyway — the season control's opening, a search
    result's checklist — or is a bulk arrival (an import, a ratings seed) where a
    lookup per show would be a request per row. A list nobody fetched leaves the
    count and the name to the title's next description.
    """
    chosen = detail_source.choose(settings, ids)
    if chosen is None:
        return []
    try:
        listed = await metadata_panel.season_list(settings, chosen, Media.SHOW, ids=ids,
                                                  cached_only=True)
    except SourceUnavailable:
        return []
    await _remember_season_art(tmdb or ids.get("tmdb"), chosen.source, listed)
    return listed


async def _remember_season_art(tmdb: Any, source: Source, listed: list[dict]) -> None:
    """File each season's own artwork from a season list just read — which the
    list carries anyway (SeasonsAnswer's `poster`) — in the season registry, so a
    season row draws its season's picture and not its show's. Keyed by tmdb like
    every poster here; a show with none has nowhere to file it."""
    try:
        tmdb = int(tmdb)
    except (TypeError, ValueError):
        return
    await artwork.record_season_poster_urls(
        (Media.SHOW, tmdb, entry.get("season"), str(source), entry.get("poster") or "")
        for entry in listed)


async def _with_season_facts(settings, items: list[dict]) -> list[dict]:
    """`items`, with the season list of every show one of them is a season of
    kept in the title store (`_stored_season_list`) — which is where a season
    row's episode total and name are drawn from. One read per show, however many
    of its seasons arrive; never a request."""
    shows: set[str] = set()
    for item in items:
        if item.get("season") in (None, ""):
            continue
        show = json.dumps(item.get("ids") or {}, sort_keys=True)
        if show not in shows:
            shows.add(show)
            await _stored_season_list(settings, item.get("ids") or {})
    return items


@guard.post("/rankings/boards/{board_uid}/items/season", AuthLevel.RANKER_APPROVED)
async def set_board_item_season(board_uid: str, request: Request):
    """Make one show row the whole show or one of its seasons — the choice its
    season list posts (_ranker_season_menu.html) — and answer with the page.

    THE ROW KEEPS ITS PLACE (ranker.set_item_season), so this is a change to what
    a row is and not a layout change; it still bumps the board's version, and the
    page that comes back carries the row under its new key.

    ALWAYS 200 WITH THE OUTCOME SAID ON THE PAGE, for the restore's reason: this
    answer replaces the page, and a status would leave the viewer on a page that
    did nothing and said nothing.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    notice, ok = "", True
    # The row keeps its tier, so that tier comes back open under whichever key the
    # row now has — the old one when the change was refused.
    row_key = str(data.get("key") or "")
    try:
        # The list the control was drawn from, read back from the store, so the
        # row's counts and name follow its new season with no second request.
        item = await ranker.fetch_item(user.user_id, board_uid, data.get("key"))
        if item["media"] == Media.SHOW:
            await _stored_season_list(await load_settings(), item["ids"], item["tmdb"])
        row_key = await ranker.set_item_season(user.user_id, board_uid, data.get("key"),
                                               data.get("season"))
        season = ranker.parse_key(row_key).season
        notice = ("This row is the whole show now." if season is None else
                  f"This row is {season_choices.season_word(season)} now.")
    except ranker.RankerError as exc:
        notice, ok = str(exc), False
    return await _rankings_response(request, user, board_uid, notice=notice, notice_ok=ok,
                                    open_for=row_key)


@guard.get("/api/rankings/boards/{board_uid}", AuthLevel.RANKER_APPROVED)
async def get_board(board_uid: str, request: Request):
    """One board: its tiers with their titles in order, its unranked pool, and
    the version a save has to echo back."""
    user = await auth.current_user(request)
    try:
        board = await ranker.fetch_board(user.user_id, board_uid)
    except ranker.RankerError as exc:
        return _refusal(exc)
    return JSONResponse({"ok": True, "board": board})


@guard.post("/api/rankings/boards/{board_uid}/save", AuthLevel.RANKER_APPROVED)
async def save_board_layout(board_uid: str, request: Request):
    """Store an arrangement. 409 when another tab saved first, which the UI
    answers by reloading rather than by guessing whose version wins."""
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    try:
        result = await ranker.save_layout(user.user_id, board_uid, data)
    except ranker.RankerError as exc:
        return _refusal(exc)
    return JSONResponse({"ok": True, **result})


# ---------------------------------------------------------------------------
# backup and restore
# ---------------------------------------------------------------------------
# Its own pair rather than a section of another feature's backup: an account may
# use the rankings and nothing else, and would then have no other document to
# live inside. The restoring user always comes from the session.

@guard.get("/api/rankings/backup", AuthLevel.RANKER_APPROVED)
async def download_backup(request: Request):
    """Download the requesting user's boards, tiers and titles as one JSON
    document — the input POST /api/rankings/restore takes back.

    Everything in it is keyed by uid, so it restores into a database whose
    autoincrement ids came out completely different. It carries no credentials,
    nobody else's data, and no images."""
    user = await auth.current_user(request)
    doc = await ranker.export_user_data(user.user_id)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return JSONResponse(doc, headers={
        "Content-Disposition": f'attachment; filename="rankings-backup-{stamp}.json"',
    })


# The phrase a restore has to be confirmed with. A phrase that has to be READ and
# typed cannot be dismissed by reflex the way a confirmation button can, and a
# restore REPLACES every board this account has rather than merging into them.
RESTORE_ACK = "REPLACE MY BOARDS"


def _restore_refusal(request: Request, message: str) -> Response:
    """Why a restore did not happen, said in the panel it was asked from.

    OUT OF BAND, AND THE ONLY THING IN THE ANSWER. The form aims at the body,
    because a restore that WORKS has replaced every board and the page has to come
    back from the server — but a refusal has changed nothing, so it must not
    replace the page the reader is standing on. `swapEmpty:false` on the form is
    what makes an answer whose whole content is out-of-band leave the body alone;
    the same pairing the tracker's own refusals use.
    """
    return templates.TemplateResponse(request, "_ranker_restore.html", {
        "request": request, "message": message,
    })


@guard.post("/api/rankings/restore", AuthLevel.RANKER_APPROVED)
async def restore_backup(request: Request):
    """Replace the requesting user's boards with an exported document's.

    REPLACE, not merge, in one transaction — see ranker.restore_user_data for
    why merging an arrangement is not a coherent thing to ask for.

    THE DOCUMENT ARRIVES AS ONE FIELD OF THE FORM, which is what lets the whole
    restore be a form. The browser reads the chosen file — the one thing only it
    can do, because app/authz.py's shape guard admits application/json alone and a
    cross-origin multipart upload is exactly what that rule exists to refuse — and
    puts the text in a hidden input. The typed phrase, the submit and the answer
    are all markup.
    """
    user = await auth.current_user(request)
    body = await authz.json_body(request, MAX_RESTORE_BYTES)
    try:
        data = json.loads(str(body.get("payload") or ""))
    except ValueError:
        return _restore_refusal(request, "That file isn't readable as a backup.")
    if not isinstance(data, dict):
        return _restore_refusal(request, "That file is not a rankings backup.")
    # CHECKED HERE TOO, not only by the form's own `pattern`. A browser validation
    # is a courtesy to the person typing; this is the one thing standing between a
    # mis-aimed request and every board this account has, and it used to be
    # checked nowhere but in the page.
    if str(body.get("ack") or "").strip() != RESTORE_ACK:
        return _restore_refusal(request, f"Type {RESTORE_ACK} to confirm.")
    try:
        boards = await ranker.restore_user_data(user.user_id, data)
    except ranker.RankerError as exc:
        return _restore_refusal(request, str(exc))
    # EVERY BOARD ON THIS PAGE HAS JUST BEEN REPLACED, so the page comes back from
    # the server rather than being patched: the switcher, the board and the
    # version a save echoes are all somebody else's now.
    return await _rankings_response(request, user, None,
                                    notice=f"Restored {boards} board(s).")


# ---------------------------------------------------------------------------
# posters
# ---------------------------------------------------------------------------

async def _poster_order(user_id: int) -> tuple[str, ...]:
    """Whose artwork this viewer's board draws: their own metadata preference,
    the question the calendar and a share card ask (posters.order_for)."""
    return posters.order_for((await source_prefs.load(user_id)).source_order(list(Source)))


@guard.get("/api/rankings/poster", AuthLevel.RANKER_APPROVED)
async def rankings_poster(request: Request):
    """One board row's picture: a REDIRECT to its address through the image
    proxy, or 404 — and nothing written to disk.

    THE ROW NAMES ITSELF BY BOARD AND KEY, so what is looked up is a title the
    caller's own board holds, and its season is the row's. The picture is the
    season's own artwork where one is recorded, else its show's, in the viewer's
    order (posters.find_address). A season nothing has filed artwork for yet
    reads the season list this instance already holds, cache only, and files
    what it carries first.

    ASKED BY THE ROW'S OWN <img>, which is what keeps a lookup off the board's
    render: a board draws up to two thousand rows, `loading="lazy"` asks only for
    the ones on screen, and a title nobody has a picture recorded for costs its
    one lookup here, once, recorded for every later load — as a miss, too. The
    redirect is cached like the tile it replaces, and a 404 turns the row's
    picture into its empty frame (static/js/ranker/rows.js).

    TILES ON DISK ARE THE EXPORT'S ALONE (`_warm_tiles`): nothing a page shows
    needs bytes of its own here, and the image proxy the browser is sent to is
    the host that resizes it.
    """
    user = await auth.current_user(request)
    try:
        item = await ranker.fetch_item(user.user_id, request.query_params.get("board") or "",
                                       request.query_params.get("key"))
    except ranker.RankerError:
        return Response(status_code=404)
    title, choices, order = await _row_choices(user.user_id, item, look_up=True)
    if not choices:
        return Response(status_code=404, headers=_POSTER_MISS_HEADERS)
    # THE LOCATION CARRIES THE REPORT ADDRESS (app/metadata/pictures.py): a
    # picture that will not load sends the browser on to the next recorded one
    # and heals the title, with no script.
    return RedirectResponse(metadata_pictures.drawn(await load_settings(), title, choices, order),
                            status_code=302, headers=_POSTER_CACHE_HEADERS)


async def _row_choices(user_id: int, item: Mapping[str, Any], *, look_up: bool
                       ) -> tuple[metadata_pictures.Title, list[artwork.Choice], tuple[str, ...]]:
    """A board row's picture: the title it is, every recorded address in the
    viewer's order (artwork.ranked's, each with who stated it), and that order.
    `look_up` False answers from what is recorded alone — the details panel,
    which has the describing service's own picture to fall back on and so never
    needs to spend a lookup."""
    order = await _poster_order(user_id)
    if not item.get("tmdb"):
        # A TITLE WITH NO TMDB ID draws what the registry filed under the title
        # store's key for it (artwork's title_posters) — the key the row is filed
        # under. It has no lookup: that asks by tmdb id, and its pictures arrive
        # as the store learns them.
        key = f"{item['media']}:{item['match_source']}:{item['match_id']}"
        known = await artwork.known((), [(item["media"], key)])
        return (metadata_pictures.Title(item["media"], None, key, None),
                known.choices(item["media"], None, None, order, title_key=key), order)
    media, tmdb, season = item["media"], int(item["tmdb"]), item.get("season")
    title = metadata_pictures.Title(media, tmdb, "", season)
    known = await artwork.known([(media, tmdb, season)])
    if season is not None and not known.seasons.get((media, tmdb, season)):
        # Nothing filed for the season yet: the list its row was made from may be
        # stored, and carries the season's own artwork.
        await _stored_season_list(await load_settings(), item.get("ids") or {}, tmdb)
        known = await artwork.known([(media, tmdb, season)])
    choices = known.choices(media, tmdb, season, order)
    if choices or not look_up:
        return title, choices, order
    # The title's one lookup records what it finds, so the registry answers again.
    if await posters.find_address(await load_settings(), media, tmdb, order, season):
        known = await artwork.known([(media, tmdb, season)])
    return title, known.choices(media, tmdb, season, order), order


# ---------------------------------------------------------------------------
# where titles come from
# ---------------------------------------------------------------------------
# Every route below goes through sources.py (and, for the optional import,
# imports.py). None of them names a provider, which is what
# makes adding a second one a change to those modules alone.

def _media(value, default: Media | None = None) -> Media:
    try:
        return ranker_sources.parse_media(value, default)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def _search_context(*, query: str = "", media: Media | str = "", rows=(), typed: bool = False,
                    too_short: bool = False, failed=(), controls=None,
                    message: str = "") -> dict[str, Any]:
    """What _ranker_search_results.html draws, in one shape for the fragment and
    for the page an add answers with — one builder, so the two cannot disagree
    about what a search result carries. `controls` is what title_search's
    `widen` draws under a services' answer (SearchOutcome.controls)."""
    return {"query": query, "media": str(media), "rows": list(rows), "typed": typed,
            "too_short": too_short, "controls": controls,
            "failed": sorted(str(source) for source in failed), "message": message}


def _searched(outcome: title_search.SearchOutcome, *, query: str, media: Media,
              held) -> dict[str, Any]:
    """A services' answer as the search context — the fragment's and an add's
    redraw, from one place."""
    return _search_context(
        query=query, media=media, failed=outcome.result.failed,
        controls=outcome.controls(),
        rows=_result_rows(outcome.result.hits, query=query, media=media, held=held,
                          ref=outcome.ref))


def _result_rows(hits, *, query: str, media: Media, held,
                 ref: title_search.SearchRef | None = None) -> list[dict[str, Any]]:
    """Search hits as the result rows the board draws — THE ONE PLACE A HIT
    BECOMES ONE, so the text a row shows and the reference it posts back are read
    off the same dict.

    `ref` IS HOW A ROW NAMES ITSELF, and the whole of what it sends: a stored
    title by the identity it is stored under (`t`, with the query only so the
    page an add answers with can list the same titles again), a service's hit by
    the query, the search's own reference (`also`, `pages` — `ref`) and its
    place in that answer (`i`). `media` is the medium the SEARCH was for, which
    is what reading that search back needs — not the hit's own, which for a
    service that mixes films into a show search can differ.

    `key` is the whole title's board key, None for a hit no id yet keys (a
    service's season-title before its season lookup): such a row cannot be drawn
    as held and cannot be dragged, because there is no row to name until the add
    has looked it up. Its season checklist still works — opening it is that
    lookup."""
    rows = []
    for index, hit in enumerate(hits):
        key = ranker_sources.hit_key(hit)
        named = ({"t": hit.title_key, "q": query} if hit.title_key
                 else {"q": query, **(ref.fields() if ref else {}), "i": index})
        rows.append({
            "ref": {**named, "media": str(media)},
            "key": key,
            "held": key is not None and key in held,
            "media": str(hit.media),
            "title": hit.title,
            "year": hit.year,
            "network": hit.network,
            "runtime": hit.runtime,
            "season": hit.season,
            "sources": [str(source) for source in hit.source_ids],
            # Through the image proxy HERE, where a hit becomes something a
            # browser draws: the Content-Security-Policy admits no other image
            # host, and the hit carries the service's own address.
            "poster": proxied_image(hit.poster) or "",
        })
    return rows


def _search_results(request: Request, board_uid: str, context: dict[str, Any]):
    return templates.TemplateResponse(request, "_ranker_search_results.html", {
        "request": request, "board_uid": board_uid, **context})


def _search_media(params: Mapping[str, Any]) -> Media:
    """The medium a search, a checklist or an add names, shows when it names
    none; ValueError for one that is not a medium."""
    return ranker_sources.parse_media(params.get("media"), Media.SHOW)


@guard.get("/rankings/fragments/search-stored", AuthLevel.RANKER_APPROVED)
async def stored_search_fragment(request: Request):
    """The titles this app already stores that match what is being TYPED into
    the board's box — the list drawn as somebody types.

    NO SERVICE IS ASKED AND NOTHING IS COUNTED. It is an index read over the
    titles some calendar month on this instance has loaded
    (ranker_sources.typed_search), UNFILTERED, because adding a title is not
    asking where it is on anybody's calendar. It builds no per-viewer settings
    either: building them can refresh a token, which is a request.

    EVERY ANSWER IS DRAWN, at 200: a non-200 is not swapped, so a status would
    leave the previous results standing under a query they no longer answer.
    """
    user = await auth.current_user(request)
    query = str(request.query_params.get("q") or "").strip()
    board_uid = request.query_params.get("board") or ""
    try:
        media = _search_media(request.query_params)
    except ValueError as exc:
        return _search_results(request, board_uid, _search_context(message=str(exc)))
    if ranker_sources.too_short(query):
        return _search_results(request, board_uid, _search_context(
            query=query, media=media, typed=True, too_short=True))
    hits = await ranker_sources.typed_search(query, media, MAX_SEARCH_RESULTS)
    held = await ranker.board_keys(user.user_id, board_uid)
    return _search_results(request, board_uid, _search_context(
        query=query, media=media, typed=True,
        rows=_result_rows(hits, query=query, media=media, held=held)))


@guard.get("/rankings/fragments/search", AuthLevel.RANKER_APPROVED)
async def search_fragment(request: Request):
    """Enter's search: the titles the viewer's services find, drawn as the list
    under the pool's search box.

    WHO IS ASKED is every box's answer (title_search.search, with the viewer's
    settings — ranker_sources.search_settings): the catalogue searched by
    default, for every account, and a service the viewer has linked when they
    add it from the list's "also search" control — named by reference in the
    request (`also`, and `pages` for "more"). Each hit is marked with the
    services that found it. The whole list is drawn: "more" lengthens it a page
    at a time, and a row is named by its place in it.

    THIS IS WHAT THE SEARCH BUDGET COUNTS (`_search_over_budget`), and only this:
    it is the one read here that spends a service's rate limit. The list drawn
    while typing reads storage and is never counted.

    WHICH RESULTS THE BOARD ALREADY HOLDS IS DRAWN HERE, from `board_keys` —
    membership alone, not the whole board.

    EVERY REFUSAL IS DRAWN, at 200, for the typed list's reason.
    """
    user = await auth.current_user(request)
    query = str(request.query_params.get("q") or "").strip()
    board_uid = request.query_params.get("board") or ""
    try:
        media = _search_media(request.query_params)
    except ValueError as exc:
        return _search_results(request, board_uid, _search_context(message=str(exc)))
    if len(query) < MIN_SEARCH_LENGTH:
        return _search_results(request, board_uid, _search_context())
    if await _search_over_budget(user.user_id):
        return _search_results(request, board_uid, _search_context(
            message="Too many searches just now — give it a moment."))
    settings = await ranker_sources.search_settings(user.user_id)
    try:
        outcome = await ranker_sources.catalogue_search(
            settings, media, query, title_search.SearchRef.named(request.query_params))
    except UnknownSearchService as exc:
        return _search_results(request, board_uid, _search_context(message=str(exc)))
    held = await ranker.board_keys(user.user_id, board_uid)
    return _search_results(request, board_uid,
                           _searched(outcome, query=query, media=media, held=held))


@guard.get("/rankings/fragments/search-seasons", AuthLevel.RANKER_APPROVED)
async def search_seasons_fragment(request: Request):
    """One search result's season checklist — asked for the first time its row
    is pressed, never with the search.

    THE RESULT IS NAMED EXACTLY AS ITS ADD NAMES IT (`t`, or `q` and `i`) and
    read back from what a service said (ranker_sources.named_hit). Its seasons
    come from the shared picker lookup (ranker_sources.season_pick) — the same
    one the tracker's add opens — which also fills in the ids of a hit the search
    left keyless and names the season of a result that is one season.

    WHAT IS OFFERED, GREYED AND SUGGESTED is app/providers/season_choices.py's,
    fed with what this board already holds of the show (`held_seasons`) and the
    season the viewer last finished, as a row's own season control is. THE WHOLE
    SHOW LEADS THE LIST, because pressing a show's row opens this checklist
    rather than adding: it is the board's one choice the tracker and the
    calendar do not have, ticked beside seasons or alone, and greyed when the
    board holds it. It is never "this row" — a result is not a row yet.

    EVERY OUTCOME IS DRAWN, at 200, as a sentence where the list would be.
    """
    user = await auth.current_user(request)
    params = request.query_params
    board_uid = params.get("board") or ""
    ref = {name: params[name] for name in ("t", "q", "i", "media") if params.get(name)}

    def _answer(options=(), note: str = "", ticked: int | None = None):
        return templates.TemplateResponse(request, "_ranker_search_seasons.html", {
            "request": request, "board_uid": board_uid, "ref": ref,
            "options": list(options), "note": note, "ticked": ticked})

    try:
        media = _search_media(params)
    except ValueError as exc:
        return _answer(note=str(exc))
    settings = await ranker_sources.search_settings(user.user_id)
    hit = await ranker_sources.named_hit(settings, media, params)
    if hit is None:
        return _answer(note=ranker_sources.gone_sentence(params))
    if hit.media != Media.SHOW:
        return _answer(note="This is a film, so there are no seasons to pick — "
                            "click it to add it.")
    try:
        pick = await ranker_sources.season_pick(settings, hit)
    except SourceUnavailable:
        logger.warning("Season list failed for a board search result", exc_info=True)
        return _answer(note="Couldn't list this show's seasons just now.")
    if pick is None:
        return _answer(note="No service here can list this show's seasons.")
    whole = ranker_sources.hit_key(hit, pick.ids)
    if whole is None:
        return _answer(note="This title has no id a board can hold it by.")
    title = ranker.parse_key(whole).title
    try:
        held = await ranker.held_seasons(user.user_id, board_uid, str(title))
    except ranker.RankerError:
        held = set()
    whole_show, *seasons = season_choices.season_options(
        pick.seasons, held=held, current=None,
        finished=await ranker_import.latest_finished_season(user.user_id, title),
        now=datetime.now(timezone.utc))
    options = [replace(whole_show, current=False), *seasons]
    if pick.named_season is not None:
        # The result IS this season, so asking which would be a question it has
        # already answered.
        options = ([option for option in options if option.season == pick.named_season]
                   or [season_choices.SeasonOption(pick.named_season,
                                                   held=pick.named_season in held)])
        return _answer(options, ticked=pick.named_season)
    return _answer(options, note="" if seasons else "No seasons are listed for this show yet.")


@dataclass(frozen=True)
class _Added:
    """What adding a named result did: the arrivals, the key of the whole title
    (which a drag inserts its row under), and the first row the add made —
    what the page hoists to the head of the pool."""
    arrived: ranker.Arrivals
    key: str
    first: str


async def _add_named(user, board_uid: str, data: Mapping[str, Any]) -> _Added:
    """Add the result a request names — the whole title, or the seasons its
    checklist ticked — through the board's arrival rule. Raises RankerError with
    the sentence to show when it cannot.

    ONE ADD, THREE WAYS OF ASKING: a result clicked, a checklist submitted, and
    a result dragged into a tier. Each names the result by reference and the
    title is read back from what a service said (ranker_sources.named_hit and
    board_item) — never from the page, and never by asking a service again, so
    an add is not a search the budget does not see. N ticked seasons are N
    arrivals, refused whole if they would pass the board's cap.
    """
    try:
        media = _search_media(data)
    except ValueError as exc:
        raise ranker.ValidationError(str(exc)) from None
    settings = await ranker_sources.search_settings(user.user_id)
    hit = await ranker_sources.named_hit(settings, media, data)
    if hit is None:
        raise ranker.ValidationError(ranker_sources.gone_sentence(data))
    try:
        item = await ranker_sources.board_item(settings, hit)
    except SourceUnavailable:
        # A keyless result's lookup could not be made — the service, not the title.
        raise ranker.ValidationError(
            "Couldn't look this title up just now — try again in a moment.") from None
    if item is None:
        raise ranker.ValidationError("This title has no id a board can hold it by.")
    whole = item_keys.board_key(item["media"], item["match_source"], item["match_id"])
    items = [item]
    if data.get("want") == "seasons":
        # The data layer validates each (item_keys.valid_season), so a bad
        # one refuses the add.
        seasons = season_choices.ticked(data)
        if not seasons:
            raise ranker.ValidationError("Tick at least one season to add.")
        # The list its checklist was drawn from, kept in the title store under
        # the service that listed it: each season row draws its count and name
        # from there (app/metadata/labels.py).
        # The leader's: the service whose season lookup the checklist was drawn
        # from (title_search.MergedSearchHit's `source_ids`).
        lister, lister_id = next(iter(hit.source_ids.items()))
        await metadata_panel.keep_season_list(
            lister, item["media"], lister_id,
            await ranker_sources.stored_seasons(settings, hit), ids=item.get("ids"))
        items = [{**item, "season": season} for season in seasons]
    arrived = await ranker.add_titles(user.user_id, board_uid, items, added_from="manual")
    # THE PICTURE THE RESULT WAS DRAWN WITH IS FILED, under the service that
    # published it, as the calendar files every poster it sees. The row asks for
    # its picture by board and key afterwards (rankings_poster), and a title
    # nothing had filed got one lookup — which asks TMDB and Trakt by tmdb id, so
    # a title only Simkl lists came back a recorded miss and drew the empty frame
    # although its search row had just shown Simkl's poster. A sighting, not a
    # lookup: no request, and a later sighting from any service updates it.
    if item.get("tmdb") and hit.poster and hit.poster_source:
        await artwork.record_poster_urls(
            [(item["media"], item["tmdb"], hit.poster_source, hit.poster)])
    elif hit.poster and hit.poster_source:
        # A title with no tmdb id, under the title store's key the row is filed by.
        await artwork.record_title_poster_urls([(
            item["media"], f"{item['media']}:{item['match_source']}:{item['match_id']}",
            hit.poster_source, hit.poster)])
    # Every season was validated by the add itself, so reading the first back
    # cannot fail here.
    first = item_keys.board_key(item["media"], item["match_source"], item["match_id"],
                                item_keys.valid_season(items[0].get("season"), item["media"]))
    return _Added(arrived, whole, first)


def _added_notice(added: _Added, seasons: bool, whole: bool = False) -> str:
    """What an add says it did, in words that fit whether it made rows, took a
    whole-show row over, or found everything already there. `whole` is a
    checklist that ticked the whole show, which is a row but not a season."""
    count, converted = added.arrived
    if count:
        if not seasons or (whole and count == 1):
            what = "the title"
        elif whole:
            what = f"the whole show and {count - 1} season{'s' if count != 2 else ''}"
        else:
            what = f"{count} season{'s' if count != 1 else ''}"
        return f"Added {what} to the pool{_converted(converted)}."
    if converted:
        return (f"Made {converted} whole-show row{'s' if converted != 1 else ''} "
                "into the season, where it was.")
    return ("Those seasons are already on this board." if seasons
            else "That title is already on this board.")


@guard.post("/rankings/boards/{board_uid}/items/add", AuthLevel.RANKER_APPROVED)
async def add_searched_title(board_uid: str, request: Request):
    """Add what a result names — the whole title when its row is clicked, the
    ticked seasons when its checklist is submitted — and answer with the page:
    the search still on it, the result drawn as held, and the board carrying its
    new version.

    THE SEARCH IS REDRAWN FROM WHAT ITS OWN REQUEST STORED — the stored titles
    again for a typed result, the services' stored answer for one Enter found —
    so nothing is asked upstream and the search budget never sees it. Without it
    the box would come back empty and adding a second title from one search
    would mean searching again.

    ALWAYS 200 WITH THE OUTCOME SAID ON THE PAGE, a refusal included: this
    answer replaces the page, and a status would leave the viewer on a page that
    did nothing and said nothing.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    seasons = data.get("want") == "seasons"
    notice, ok, first = "", True, ""
    try:
        added = await _add_named(user, board_uid, data)
        notice, first = _added_notice(
            added, seasons, whole="" in season_choices.ticked(data)), added.first
    except ranker.RankerError as exc:
        notice, ok = str(exc), False
    return await _rankings_response(
        request, user, board_uid, notice=notice, notice_ok=ok, pool_first=first,
        search=await _redrawn_search(user, board_uid, data))


async def _redrawn_search(user, board_uid: str, data: Mapping[str, Any]) -> dict[str, Any]:
    """The search an add came from, drawn again from what it stored: the typed
    list for a result named by its stored identity, the services' stored answer
    for one named by its place. A search that can no longer be redrawn comes
    back empty rather than refusing an add that has already happened."""
    query = str(data.get("q") or "").strip()
    try:
        media = _search_media(data)
    except ValueError:
        return _search_context()
    held = await ranker.board_keys(user.user_id, board_uid)
    if data.get("t"):
        if ranker_sources.too_short(query):
            return _search_context(media=media)
        hits = await ranker_sources.typed_search(query, media, MAX_SEARCH_RESULTS)
        return _search_context(query=query, media=media, typed=True,
                               rows=_result_rows(hits, query=query, media=media, held=held))
    if not query:
        return _search_context(media=media)
    settings = await ranker_sources.search_settings(user.user_id)
    try:
        outcome = await ranker_sources.catalogue_search(settings, media, query,
                                            title_search.SearchRef.named(data),
                                            cached_only=True)
    except UnknownSearchService:
        return _search_context(media=media)
    return _searched(outcome, query=query, media=media, held=held)


@guard.post("/api/rankings/boards/{board_uid}/items", AuthLevel.RANKER_APPROVED)
async def add_board_items(board_uid: str, request: Request):
    """Add the whole title a result names for the DRAG, which needs the row's
    key back rather than a page: the row has to land where the pointer dropped
    it, a position among siblings no swap can name, so static/js/ranker/dnd.js
    puts it there itself. Idempotent: a title the board already holds — pooled
    or tiered — is left exactly as it is.

    THE PAGE NAMES A RESULT; IT DOES NOT HAND OVER A TITLE — the same reference
    a click sends, resolved the same way (`_add_named`). A page that sends a
    title or an id map alongside has them ignored.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    try:
        added = await _add_named(user, board_uid, {**data, "want": ""})
    except ranker.RankerError as exc:
        return _refusal(exc)
    # A whole-show row the result turned into its season changed the board as
    # much as a new row did, so the drag bumps its version for either.
    return JSONResponse({"ok": True, "added": added.arrived.added + added.arrived.converted,
                         "key": added.key})


@guard.post("/rankings/boards/{board_uid}/removals/restore", AuthLevel.RANKER_APPROVED)
async def restore_board_item(board_uid: str, request: Request):
    """Put a removed title back where it sat — see ranker.restore_removal for what
    that means in each case — and answer with the board redrawn.

    THE WHOLE PAGE, NOT JSON, AND THAT IS WHAT TAKES THE RESTORE OUT OF SCRIPT.
    The Restore button is markup (hx-post with hx-json-enc, _ranker_removed.html)
    and its answer is what switching to this board draws, so the page's copy of
    the layout and the version a save echoes are read back from the server rather
    than adjusted by a script. WHAT THAT COSTS, and it was accepted by the owner:
    a drag made in the last moment and not saved yet is lost, and so are the
    search results, a selection and the tiers opened by hand on a board large
    enough to draw them closed. Switching boards already costs exactly that.

    ALWAYS 200, WITH THE OUTCOME SAID ON THE PAGE (`notice`), including a refusal.
    This answer replaces the page, and a non-200 is not swapped, so a status code
    would leave the viewer on a page that did nothing and said nothing.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    notice_ok = True
    try:
        restored = await ranker.restore_removal(user.user_id, board_uid, data.get("key"))
        notice = ("Put back on the board." if restored else
                  "That title is already on this board, so there was nothing to put back.")
    except ranker.RankerError as exc:
        notice, notice_ok = str(exc), False
    return await _rankings_response(request, user, board_uid, notice=notice,
                                    notice_ok=notice_ok, removals_open=True,
                                    open_for=str(data.get("key") or ""))


@guard.post("/rankings/boards/{board_uid}/removals/tier/restore", AuthLevel.RANKER_APPROVED)
async def restore_board_tier(board_uid: str, request: Request):
    """Put a deleted tier back with the titles it can still have — see
    ranker.restore_tier_removal for what that means in each case — and answer
    with the board redrawn and a sentence saying exactly what came back.

    A ROUTE OF ITS OWN rather than a second shape of the title restore's body,
    because the two restore different records under different rules; one route
    reading which kind it had been handed would be one function with two reasons
    to change. Its answer is the title restore's for that route's reasons, with
    the tier DRAWN OPEN for the reason a bulk move draws its destination open:
    on a board large enough to draw its tiers closed, titles leaving the pool
    would otherwise be seen landing nowhere.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    notice_ok, landed = True, ""
    try:
        result = await ranker.restore_tier_removal(user.user_id, board_uid, data.get("tier"))
        notice, landed = _tier_restore_notice(result), str(data.get("tier"))
    except ranker.RankerError as exc:
        notice, notice_ok = str(exc), False
    return await _rankings_response(request, user, board_uid, notice=notice,
                                    notice_ok=notice_ok, removals_open=True,
                                    open_tier=landed)


@guard.get("/rankings/fragments/import-years", AuthLevel.RANKER_APPROVED)
async def import_years_fragment(request: Request):
    """The years this account actually has finished titles for, for one medium.

    A FRAGMENT RATHER THAN BOTH LISTS DRAWN AND ONE CHOSEN BY CSS, and that is not
    a preference: a `display: none` <select> still submits its value, so two lists
    in the page would put two `year` fields in the body and the reader's choice
    would be whichever the browser serialized last. One list is the only shape
    that serializes one answer.
    """
    user = await auth.current_user(request)
    media = _media(request.query_params.get("media"), Media.SHOW)
    years: list[int] = []
    if await ranker_import.tracker_available(user.user_id):
        years = await ranker_import.available_years(user.user_id, media)
    return templates.TemplateResponse(
        request, "_ranker_import_years.html", {"request": request, "years": years})


@guard.post("/rankings/boards/{board_uid}/import", AuthLevel.RANKER_APPROVED)
async def import_finished_titles(board_uid: str, request: Request):
    """Add everything this account has finished watching to the board's pool.

    ABSENT RATHER THAN REFUSED when the account has no such source: the page draws
    neither the button nor the dialog, and this says the same thing in a sentence
    for the request that arrived anyway.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    media = _media(data.get("media"), Media.SHOW)
    year = data.get("year")
    if year in (None, ""):
        year = None
    else:
        try:
            year = int(year)
        except (TypeError, ValueError):
            return await _rankings_response(request, user, board_uid, notice_ok=False,
                                            notice="Year must be a whole number.")
    if not await ranker_import.tracker_available(user.user_id):
        return await _rankings_response(request, user, board_uid, notice_ok=False,
                                        notice="There is nothing to import from.")
    source = ranker_import.finished_titles_source()
    refs = await source.finished_titles(user.user_id, media=media, year=year)
    try:
        arrived = await ranker.add_titles(
            user.user_id, board_uid,
            await _with_season_facts(await load_settings(), ranker_sources.items_from_refs(refs)),
            added_from="tracker",
        )
        notice, ok = f"Found {len(refs)}, added {arrived.added}{_converted(arrived.converted)}.", True
    except ranker.RankerError as exc:
        notice, ok = str(exc), False
    return await _rankings_response(request, user, board_uid, notice=notice, notice_ok=ok)


@guard.get("/rankings/fragments/seed", AuthLevel.RANKER_APPROVED)
async def seed_control_fragment(request: Request):
    """The seed control back in its resting state — what Cancel asks for."""
    user = await auth.current_user(request)
    return await _seed_answer(request, user.user_id, request.query_params.get("board") or "")


@guard.post("/rankings/boards/{board_uid}/seed", AuthLevel.RANKER_APPROVED)
async def seed_from_ratings(board_uid: str, request: Request):
    """Arrange titles into tiers from the scores this account has already given
    them, using ITS OWN credential — ratings are private data, unlike a search.

    THE DRY RUN ANSWERS A CONFIRMATION WHOSE BUTTON COMMITS, replacing the control
    that asked (_ranker_seed.html, the shape templates/_add_all.html gave the
    calendar's own month action). So the counts a seed is about to produce are the
    server's sentence about its own dry run rather than one composed in the
    browser from a JSON answer, and pressing the confirmation is the same request
    with `commit` on.

    FROM THE ONE SERVICE THE PRESS NAMES (`service`), among those the viewer has
    linked that keep ratings — a name it may not seed from is refused, never read
    as another service's ratings (ranker_sources.ratings_source).
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    commit = route_params.ticked(data.get("commit"))
    service = str(data.get("service") or "")
    try:
        source = await ranker_sources.ratings_source(user.user_id, service)
    except ranker_sources.UnknownRatingsService as exc:
        if commit:
            return await _rankings_response(request, user, board_uid, notice_ok=False,
                                            notice=str(exc))
        return await _seed_answer(request, user.user_id, board_uid, message=str(exc), ok=False)
    try:
        rated = await source.fetch_ratings(user.user_id)
    except ranker_sources.SourceUnavailable as exc:
        return await _seed_answer(request, user.user_id, board_uid, message=str(exc), ok=False)
    entries = await _with_season_facts(await load_settings(), [
        item for rating in rated
        if (item := rating.title.as_item(user_rating=rating.rating)) is not None
    ])
    try:
        summary = await ranker.seed_ratings(user.user_id, board_uid, entries, commit=commit)
    except ranker.RankerError as exc:
        if commit:
            return await _rankings_response(request, user, board_uid,
                                            notice=str(exc), notice_ok=False)
        return await _seed_answer(request, user.user_id, board_uid, message=str(exc), ok=False)
    if commit:
        return await _rankings_response(
            request, user, board_uid,
            notice=f"Seeded {summary['titles_placed']} title(s) into "
                   f"{summary['tiers_created']} new tier(s).")
    return await _seed_answer(
        request, user.user_id, board_uid, service=service,
        confirm=f"This would add {summary['titles_added']} title(s)"
                f"{_converted(summary['titles_converted'], 'make')}, place "
                f"{summary['titles_placed']} and create {summary['tiers_created']} "
                f"tier(s). {summary['already_placed']} are already in a tier and "
                "will not be moved.")


def _converted(count: int, verb: str = "made") -> str:
    """The clause an add's sentence gains for whole-show rows that became the
    season arriving over them (ranker.add_titles), or nothing when there were
    none — a count nobody's board has any of is noise in every other answer.
    `verb` is "make" for a dry run's "this would…" sentence."""
    if not count:
        return ""
    return f", and {verb} {count} whole-show row{'s' if count != 1 else ''} into the season"


async def _seed_answer(request: Request, user_id: int, board_uid: str, *,
                       service: str = "", confirm: str = "", message: str = "",
                       ok: bool = True) -> Response:
    """The seed control in whichever of its states this answer leaves it in: the
    buttons (one per service the viewer can seed from), the confirmation one of
    them turns into — naming that `service`, so the press that commits seeds from
    the service the dry run read — or the buttons again with a line saying why
    nothing happened. One partial, because each answer REPLACES the element that
    was pressed."""
    return templates.TemplateResponse(request, "_ranker_seed.html", {
        "request": request, "board_uid": board_uid, "confirm": confirm,
        "message": message, "ok": ok, "service": service,
        "sources": {"ratings": await ranker_sources.ratings_services(user_id)},
    })


# ---------------------------------------------------------------------------
# taking a ranking away: the image, the preview and the Markdown
# ---------------------------------------------------------------------------
# All three consolidate through exports.py and only then diverge, so
# the picture and the text block a user posts beside it are always the same
# ranking. Nothing below decides an ordering of its own.

@dataclass(frozen=True)
class _ExportOptions:
    """A validated export request. Parsed once and shared by the three routes,
    so the preview cannot be rendered from different options than the download
    it is previewing."""
    top_x: int
    columns: int
    title: str
    username: str
    scope: str
    category_uid: str | None
    scale: float
    fmt: str
    show_titles: bool
    podium: bool
    header_image: Any


def _parse_export(data: Mapping[str, Any]) -> _ExportOptions:
    """Validate an export request, raising ExportError with a message meant for
    the person who asked. Nothing here reaches the database or the renderer.

    IT READS A FORM'S OWN FIELDS, which is what took the export options out of
    script: every value arrives as the string a control holds, the two checkboxes
    arrive only when they are ticked, and the two compound choices — which tier to
    export, which picture to put at the top — arrive as the one value their
    <select> can carry. Both used to be split into a pair of keys in the browser.
    """
    top_x = _whole_number(data.get("top_x"), "Top X", 1, ranker_export.MAX_TOP_X)
    columns = _whole_number(data.get("columns"), "Columns", min(EXPORT_COLUMNS),
                            max(EXPORT_COLUMNS))
    if columns not in EXPORT_COLUMNS:
        raise ranker_export.ExportError(
            "Columns must be one of: " + ", ".join(str(c) for c in EXPORT_COLUMNS) + "."
        )
    scale = data.get("scale", 1.0)
    try:
        scale = float(scale)
    except (TypeError, ValueError):
        raise ranker_export.ExportError("Size must be a number.") from None
    if scale not in EXPORT_SCALES:
        raise ranker_export.ExportError("Size must be either full or half.")

    fmt = str(data.get("fmt") or "webp").lower()
    if fmt not in grid_builder.FORMATS:
        raise ranker_export.ExportError("Format must be WebP, JPEG or PNG.")
    scope, category_uid = _export_scope(data.get("scope"))

    return _ExportOptions(
        top_x=top_x, columns=columns,
        title=_export_text(data.get("title"), "title"),
        username=_export_text(data.get("username"), "name"),
        scope=scope, category_uid=category_uid,
        scale=scale, fmt=fmt,
        show_titles=route_params.ticked(data.get("show_titles")),
        podium=route_params.ticked(data.get("podium")),
        header_image=_header_choice(data.get("header_image")),
    )


# What the two compound <select>s mean, spelled where the request is read rather
# than where it is built: `cat:<uid>` is one tier and anything else is the whole
# board; `img:<uid>` and `provider:<name>` are the two kinds of saved picture, and
# `avatar` is the account's own. The bare prefixes are the markup's too — the
# options are rendered from the same constants — so there is one spelling of each.
CATEGORY_SCOPE_PREFIX = "cat:"
SAVED_IMAGE_PREFIX = "img:"
PROVIDER_IMAGE_PREFIX = "provider:"


def _export_scope(value: Any) -> tuple[str, str | None]:
    chosen = str(value or "global")
    if chosen.startswith(CATEGORY_SCOPE_PREFIX):
        uid = chosen[len(CATEGORY_SCOPE_PREFIX):]
        if not uid:
            raise ranker_export.ExportError("Choose which tier to export.")
        return "category", uid
    if chosen != "global":
        raise ranker_export.ExportError(
            "Export scope must be either the whole board or one tier.")
    return "global", None


def _header_choice(value: Any) -> Any:
    """The header picture as `_header_bytes` names it: the bare string for the
    avatar, and one keyed object each for a saved image and a service's picture.
    Neither name is trusted here — both are checked against what this account
    actually owns before either becomes a path."""
    chosen = str(value or "")
    if chosen == "avatar":
        return "avatar"
    if chosen.startswith(SAVED_IMAGE_PREFIX):
        return {"image_uid": chosen[len(SAVED_IMAGE_PREFIX):]}
    if chosen.startswith(PROVIDER_IMAGE_PREFIX):
        return {"provider": chosen[len(PROVIDER_IMAGE_PREFIX):]}
    return None


def _whole_number(value: Any, what: str, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ranker_export.ExportError(f"{what} must be a whole number.") from None
    if not low <= number <= high:
        raise ranker_export.ExportError(f"{what} must be between {low} and {high}.")
    return number


def _export_text(value: Any, what: str) -> str:
    text = str(value or "").strip()
    if len(text) > MAX_EXPORT_TEXT:
        raise ranker_export.ExportError(
            f"The {what} can be at most {MAX_EXPORT_TEXT} characters."
        )
    return text


def _header_bytes(user_id: int, spec: Any) -> bytes | None:
    """SYNCHRONOUS, so a worker thread's: it reads a picture file. The icon for
    the banner: this account's avatar, or one of the images it has saved, or
    nothing.

    A SAVED IMAGE IS NAMED, NOT UPLOADED HERE. The uid has to be one this
    account actually owns — checked against its own list rather than trusted —
    which also means the bytes were validated and normalized when they were
    uploaded, and this route never has to decode anything a client just sent it.

    A PROVIDER PICTURE IS THE THIRD SHAPE, AND IT IS VALIDATED THE SAME WAY: the
    name is checked for membership of a FIXED set before it can become a path
    component, exactly as a uid is checked against this account's own list.
    Neither one is ever interpolated into a path on the strength of the request
    alone, which is the property worth stating rather than the mechanism.
    """
    if not spec:
        return None
    if spec == "avatar":
        path = user_images.avatar_path(user_id)
    elif isinstance(spec, dict) and (uid := spec.get("image_uid")):
        if str(uid) not in user_images.list_images(user_id):
            raise ranker_export.ExportError("That saved image is not available.")
        path = user_images.image_path(user_id, str(uid))
    elif isinstance(spec, dict) and (slot := spec.get("provider")):
        if str(slot) not in user_images.list_provider_avatars(user_id):
            raise ranker_export.ExportError("That service picture is not available.")
        path = user_images.provider_avatar_path(user_id, str(slot))
    else:
        raise ranker_export.ExportError(
            "Choose the avatar, a service picture, or one of your saved images.")
    try:
        return path.read_bytes()
    except OSError:
        # An avatar that was never uploaded is the ordinary case, not an error:
        # the header simply lays out without an icon.
        return None


def _layout(ranked: list[ranker_export.RankedTitle],
            options: _ExportOptions) -> grid_builder.Layout:
    """The geometry an export of `ranked` will render at, for the two routes that
    size or refuse it before any tile is resolved — the renderer's own question
    (`compute_layout`), with the season line in it exactly when `build_grid` will
    find one among the entries `_grid_entries` makes."""
    return grid_builder.compute_layout(
        len(ranked), columns=options.columns, scale=options.scale,
        show_titles=options.show_titles, podium=options.podium,
        subtitles=[bool(entry.subtitle) for entry in ranked])


def _grid_entries(ranked: list[ranker_export.RankedTitle],
                  order: tuple[str, ...]) -> list[grid_builder.GridEntry]:
    """The ranking as the renderer wants it, with each poster resolved from the
    tiles on disk — a season's own first, in the viewer's order, which is the
    picture its board row draws.

    NO NETWORK HERE, and none inside the renderer either. A title whose tile
    `_warm_tiles` could not fetch in time renders the placeholder tile.
    """
    return [
        grid_builder.GridEntry(
            rank=entry.rank,
            title=entry.title or "Untitled",
            subtitle=entry.subtitle,
            poster=(posters.cached_poster(entry.media, entry.tmdb, order, entry.season)
                    if entry.tmdb else
                    posters.cached_title_poster(entry.media, entry.title_key, order)),
            colour=entry.colour,
        )
        for entry in ranked
    ]


# How long an image may wait for its tiles. A preview is asked for as options
# change, so it gets the shorter wait and draws what has landed; the download
# is asked for once and is worth waiting longer for.
PREVIEW_TILE_BUDGET = 6.0
EXPORT_TILE_BUDGET = 30.0


async def _warm_tiles(ranked: list[ranker_export.RankedTitle], order: tuple[str, ...],
                      *, budget: float) -> bool:
    """Put on disk the poster tiles THIS image composites, and answer whether any
    is still missing that could yet arrive.

    THE ONLY PLACE A BOARD WRITES A POSTER TO DISK. A page draws its pictures
    through the image proxy (rankings_poster) and needs no bytes here; an
    exported image composites real ones, so it fetches exactly the tiles it
    draws — through the same proxy, at the canvas size (posters.ensure_poster) —
    when it is made. Tiles already there cost a stat each.

    Bounded by `budget` wall-clock seconds: whatever landed stays landed, and
    the rest draw as placeholders this once. True means one of those could still
    arrive, so the caller must not keep the render — the next export draws it
    whole, the share card's self-healing rule.
    """
    refs = [(entry.media, int(entry.tmdb), entry.season) for entry in ranked if entry.tmdb]
    # A title with no tmdb id, by the title store's key (artwork's title_posters).
    keys = [(entry.media, entry.title_key) for entry in ranked if not entry.tmdb]
    if not refs and not keys:
        return False
    settings = await load_settings()
    with span("ranker.export_tiles", refs=len(refs), keys=len(keys), budget=budget):
        with anyio.move_on_after(budget):
            await posters.ensure_posters(settings, refs, order)
            await posters.ensure_title_posters(settings, keys, order)
    # SETTLED is a tile on disk, or a title whose one lookup found no picture
    # (artwork.record_miss) — the placeholder is then the best it will ever look —
    # or a title with no tmdb id nothing has filed a picture for, which has no
    # lookup to make. Anything else missing timed out or failed, and may yet
    # arrive.
    known = await artwork.known(refs, keys)
    return (any(posters.cached_poster(media, tmdb, order, season) is None
                and (media, tmdb) not in known.missed
                for media, tmdb, season in refs)
            or any(posters.cached_title_poster(media, key, order) is None
                   and known.titles.get((media, key))
                   for media, key in keys))


async def _render(entries: list[grid_builder.GridEntry], options: _ExportOptions, *,
                  scale: float, fmt: str, header: bytes | None) -> bytes:
    """Run a render off the event loop, one of at most two at a time.

    Pillow is synchronous CPU work measured in seconds at full size. Calling it
    directly would stall every other request on this worker for the duration —
    not slow them, stop them.
    """
    work = functools.partial(
        grid_builder.build_grid, entries,
        columns=options.columns, title=options.title, username=options.username,
        header_image=header, scale=scale, fmt=fmt,
        show_titles=options.show_titles, podium=options.podium,
    )
    # THE WAIT AND THE WORK ARE TIMED APART, because there are two render slots
    # instance-wide: a third export does nothing at all until one frees, and a
    # single span covering both would report that queueing as Pillow being slow
    # and send the next person reading it to optimise the wrong thing.
    with span("ranker.export_wait", entries=len(entries)):
        await _render_slots.acquire()
    try:
        with span("ranker.export_render", entries=len(entries), scale=scale, fmt=fmt):
            return await anyio.to_thread.run_sync(work)
    finally:
        _render_slots.release()


async def _export_cooldown_remaining(user_id: int) -> int:
    """Seconds this account still has to wait before another render, or 0.

    ASKING DOES NOT RESTART THE WAIT. Recording the refusal would push the window
    forward on every rejected click, so somebody pressing the button while they
    wait would never be let through — the countdown has to count down. The
    attempt is recorded where the work actually begins, below.

    Stored in `login_attempts` like every other volume throttle here, so it is
    one budget however many workers the instance runs.
    """
    return await auth.cooldown_remaining(
        "ranker_export", str(user_id), window_seconds=EXPORT_COOLDOWN_SECONDS,
    )


async def _consolidated(user_id: int, board_uid: str, options: _ExportOptions):
    """The board and the ordered slice an export is of."""
    board = await ranker.fetch_board(user_id, board_uid)
    ranked = ranker_export.consolidate(
        board, scope=options.scope, category_uid=options.category_uid,
        top_x=options.top_x,
    )
    return board, ranked


async def _export_context(user_id: int, board: dict) -> dict:
    """Everything the export dialog's form is drawn from.

    THE CHOICES ARE THE SERVER'S, ALL OF THEM: the column counts and the scales it
    accepts, each format with the ceiling it is refused at, the tiers this board
    has, and the pictures this account owns — which used to be fetched from
    /api/me/images and turned into <option>s in the browser. Nothing on the page
    decides what may be asked for any more.
    """
    default = ("Movies" if board["media_scope"] == "movie" else
               "Shows" if board["media_scope"] == "show" else "Titles")
    year = board["year"] or datetime.now(timezone.utc).year
    return {
        "board_uid": board["uid"],
        "export_title": f"Top {default} of {year}",
        "export_columns": EXPORT_COLUMNS,
        "export_scales": EXPORT_SCALES,
        "export_formats": [
            {"value": fmt, "label": label,
             "limit": f"{grid_builder.MAX_DIMENSION[fmt]:,}"}
            for fmt, label in (("webp", "WebP — smallest"),
                               ("jpeg", "JPEG — widest support"),
                               ("png", "PNG — lossless, largest"))
        ],
        "export_images": await user_images.describe_images(user_id),
        "export_providers": user_images.list_provider_avatars(user_id),
        "export_image_cap": user_images.MAX_IMAGES_PER_USER,
        "export_name_cap": user_images.MAX_IMAGE_NAME,
        "max_top_x": ranker_export.MAX_TOP_X,
        "max_export_text": MAX_EXPORT_TEXT,
    }


@guard.post("/rankings/boards/{board_uid}/header-image", AuthLevel.RANKER_APPROVED)
async def add_header_image(board_uid: str, request: Request):
    """Save a picture for the top of an exported grid, and choose it.

    THE BYTES ARE VALIDATED AND NORMALIZED IN ONE PLACE — user_images.add_image,
    which the account page's own library calls too — so this route decides
    nothing about them. What it decides is what the reader sees next: the picker
    redrawn with the new picture already chosen, and an `export-changed` event so
    the readout and the preview beside it follow without a second press.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request, user_images.MAX_UPLOAD_BODY_BYTES,
                                 user_images.TOO_LARGE_MESSAGE)
    chosen, message = "", ""
    try:
        board = await ranker.fetch_board(user.user_id, board_uid)
    except ranker.RankerError as exc:
        return authz.error(str(exc), 404)
    try:
        uid = await user_images.add_image(
            user.user_id, str(data.get("image_b64") or ""), str(data.get("name") or ""))
        chosen = f"{SAVED_IMAGE_PREFIX}{uid}"
    except user_images.TooManyImages:
        message = (f"You can save up to {user_images.MAX_IMAGES_PER_USER} pictures. "
                   "Remove one on your account page first.")
    except user_images.ValidationError as exc:
        message = str(exc)
    return templates.TemplateResponse(
        request, "_ranker_header_pick.html",
        {"request": request, "chosen": chosen, "message": message,
         **await _export_context(user.user_id, board)},
        headers={"HX-Trigger": "export-changed"} if chosen else None,
    )


def _preview_url(query: str, revision: Any) -> str:
    """The preview's address: the options being composed, and the board's version.

    THE VERSION IS IN THE ADDRESS BECAUSE THE BROWSER KEEPS PICTURES BY ADDRESS.
    The image is sent `no-store`, and that did not stop a stale one: an <img>
    drawn again at an address the page has already loaded is taken from the
    document's own image cache without asking, so a board edited after one
    preview showed that first preview every time the dialog reopened — measured,
    and a reload was the only way out. The version moves with every change to the
    board (core._touch), so the address names this board as it now stands.
    """
    return f"/rankings/preview.webp?{query}&rev={revision}"


@guard.get("/rankings/fragments/export", AuthLevel.RANKER_APPROVED)
async def export_readout_fragment(request: Request):
    """How big this export comes out, what it would look like, and whether it can
    be downloaded at all.

    THE SIZE IS THE RENDERER'S OWN ARITHMETIC. It used to be computed a second
    time in the browser, from layout constants the page was sent for no other
    reason — so the number a reader saw and the geometry the pre-render check
    refused on were two implementations of one thing, and the constants had to be
    published to keep them agreeing. `compute_layout` is now asked directly, which
    is the same call the download makes before it allocates a pixel.

    A GET, BECAUSE IT CHANGES NOTHING and because the preview beside it has to be
    an <img>. What rides on the address is the options being composed — a title
    and a name somebody is typing, which no server could look them up — and every
    other field is a choice out of a set this route owns.
    """
    user = await auth.current_user(request)
    board_uid = request.query_params.get("board") or ""
    query = str(request.url.query)
    try:
        options = _parse_export(request.query_params)
        board, ranked = await _consolidated(user.user_id, board_uid, options)
    except ranker.RankerError as exc:
        return _export_readout(request, message=str(exc))
    except ranker_export.ExportError as exc:
        return _export_readout(request, message=str(exc))

    layout = _layout(ranked, options)
    # A board with nothing tiered never reaches here: `consolidate` refuses it,
    # and its sentence is the one drawn above.
    over = not layout.fits(options.fmt)
    if over:
        limit = grid_builder.MAX_DIMENSION[options.fmt]
        message = (f"{layout.width} × {layout.height}px — too tall for "
                   f"{options.fmt.upper()} (limit {limit:,}px). Try more columns, "
                   "half size, or PNG.")
    else:
        message = f"{layout.width} × {layout.height}px"
    emojis, default_emoji = await ranker_import.network_emojis(user.user_id)
    return _export_readout(
        request, message=message, over=over, count=len(ranked), query=query,
        revision=board.get("version"),
        header=_header_thumb(options.header_image),
        markdown=ranker_export.to_markdown(ranked, title=options.title, emojis=emojis,
                                           default_emoji=default_emoji),
    )


def _export_readout(request: Request, *, message: str, over: bool = True, count: int = 0,
                    query: str = "", revision: Any = None, header: str = "",
                    markdown: str = "") -> Response:
    """The dialog's live half: the size line, the preview, the Markdown the copy
    button takes, and — out of band, because they sit elsewhere in the dialog —
    the Download button in the state this size leaves it in and the thumbnail of
    the picture now chosen."""
    return templates.TemplateResponse(request, "_ranker_export_readout.html", {
        "request": request, "message": message, "over": over, "count": count,
        "preview_url": _preview_url(query, revision) if count and not over else "",
        "header_thumb": header, "markdown": markdown,
    })


def _header_thumb(spec: Any) -> str:
    """The address of the picture a header choice names, at thumbnail size. The
    avatar route resizes its master on demand, so this asks for 96px of it rather
    than the 512 it holds."""
    if spec == "avatar":
        return "/api/me/avatar?size=96"
    if isinstance(spec, dict) and (name := spec.get("provider")):
        return f"/api/me/avatar/source/{quote(str(name))}?size=96"
    if isinstance(spec, dict) and (uid := spec.get("image_uid")):
        return f"/api/me/images/{quote(str(uid))}"
    return ""


@guard.get("/rankings/preview.webp", AuthLevel.RANKER_APPROVED)
async def preview_grid(request: Request):
    """A small render of exactly what the export would produce.

    Same consolidation, same renderer, same options — only the scale differs, so
    what is previewed is what is downloaded. Exempt from the export cooldown: a
    preview is what stops somebody exporting repeatedly to find the settings they
    wanted.

    A GET WHERE THE DOWNLOAD IS A POST, and the difference is what each one spends.
    `export_grid` spends a per-account cooldown, so as a GET a link on another site
    could spend it for whoever followed it — SameSite=Lax cookies ride a top-level
    GET navigation. This spends a render slot and nothing that is recorded, and a
    cross-site <img> carries no cookie at all, so it cannot be spent from anywhere
    but a page of this app.
    """
    user = await auth.current_user(request)
    board_uid = request.query_params.get("board") or ""
    try:
        options = _parse_export(request.query_params)
        _, ranked = await _consolidated(user.user_id, board_uid, options)
        header = await anyio.to_thread.run_sync(_header_bytes, user.user_id,
                                                options.header_image)
    except ranker.RankerError:
        return Response(status_code=404)
    except ranker_export.ExportError:
        # The readout beside this one says what is wrong in words; a picture that
        # cannot be drawn has nowhere to say it.
        return Response(status_code=404)

    scale = PREVIEW_WIDTH / (options.columns * grid_builder.TILE_W)
    order = await _poster_order(user.user_id)
    await _warm_tiles(ranked, order, budget=PREVIEW_TILE_BUDGET)
    try:
        payload = await _render(_grid_entries(ranked, order), options, scale=scale,
                                fmt=PREVIEW_FORMAT, header=header)
    except grid_builder.GridError:
        # A preview is small enough that no allowed request reaches a format
        # ceiling, but the renderer is the authority on that rather than this
        # route's arithmetic about it.
        return Response(status_code=404)
    return Response(payload, media_type="image/webp",
                    headers={"Cache-Control": "no-store"})


@guard.post("/api/rankings/boards/{board_uid}/export", AuthLevel.RANKER_APPROVED)
async def export_grid(board_uid: str, request: Request):
    """The finished image.

    THE SIZE CHECK RUNS BEFORE ANY PIXEL IS ALLOCATED. WebP cannot encode above
    16383 pixels in either direction, so a hundred titles in three columns is a
    canvas its encoder throws on — after thirty seconds of rendering. The same
    geometry the renderer will use is computed first and checked against the
    chosen format's ceiling, and the refusal says what the canvas came to, what
    the limit is, and what would get under it.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    try:
        options = _parse_export(data)
        board, ranked = await _consolidated(user.user_id, board_uid, options)
        header = await anyio.to_thread.run_sync(_header_bytes, user.user_id,
                                                options.header_image)
    except ranker.RankerError as exc:
        return _refusal(exc)
    except ranker_export.ExportError as exc:
        return authz.error(str(exc))

    layout = _layout(ranked, options)
    if not layout.fits(options.fmt):
        return authz.error(
            str(grid_builder.CanvasTooLarge(
                layout.width, layout.height, options.fmt,
                grid_builder.MAX_DIMENSION[options.fmt],
            )),
            reason="canvas_too_large",
            width=layout.width, height=layout.height,
            limit=grid_builder.MAX_DIMENSION[options.fmt], format=options.fmt,
        )

    key = ranker_export.render_key(
        ranked, renderer_version=grid_builder.RENDERER_VERSION,
        columns=options.columns, scale=options.scale, fmt=options.fmt,
        show_titles=options.show_titles, podium=options.podium,
        title=options.title, username=options.username, header_image=header,
    )
    year = board["year"] or datetime.now(timezone.utc).year
    path = ranker_export.cache_path(user.user_id, int(year), board_uid, key, options.fmt)

    payload = await anyio.to_thread.run_sync(ranker_export.cached_render, path)
    if payload is None:
        # Checked only when something actually has to be rendered, so downloading
        # the same image again — which costs nothing — is never refused.
        wait = await _export_cooldown_remaining(user.user_id)
        if wait:
            return authz.error(
                f"Exports are limited to one every {EXPORT_COOLDOWN_SECONDS} seconds. "
                f"Try again in {wait} second{'' if wait == 1 else 's'}.",
                429, reason="export_cooldown", retry_after=wait,
            )
        # Recorded HERE, where the render is actually about to happen, so the
        # cooldown measures work done rather than requests made.
        await auth.record_attempt("ranker_export", str(user.user_id), True)
        order = await _poster_order(user.user_id)
        pending = await _warm_tiles(ranked, order, budget=EXPORT_TILE_BUDGET)
        payload = await _render(_grid_entries(ranked, order), options,
                                scale=options.scale, fmt=options.fmt, header=header)
        # A render still short of a tile that could yet arrive is not kept, so
        # the next export draws it whole rather than serving the gap for ever.
        if not pending:
            await anyio.to_thread.run_sync(ranker_export.store_render, path, payload)

    filename = ranker_export.download_name(
        (board["name"], options.title), options.fmt,
    )
    return Response(payload, media_type=f"image/{options.fmt}", headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "no-store",
    })


# THE MARKDOWN RIDES WITH THE READOUT rather than having a route of its own.
# A ranking is already an ordered list, so the text costs no renderer, no
# semaphore and no cooldown — it is computed beside the size every time an option
# changes and put in a field the copy button names (`data-copy`, static/js/ui.js).
# Writing the clipboard is the only part of copying a browser has to do, and it
# is the only part left.
