"""The calendar: the month picker, the shell, one day's cards, and the small
JSON endpoints the page drives itself from.

The shell (`calendar_page`) is assembled out of five separable answers rather
than one long context build, because they are asked at different scopes and one
of them is asked twice. `assemble_month` produces the month's cards and every
number stated ABOUT the month; `_count_visible` tells a day that has not been
fetched yet how much space to hold for the cards that are coming;
`_view_preferences` and `_day_chips` are two different views of the same
assembly for two different consumers — the template and the jump-to strip.

Everything deciding WHAT a viewer may see is read from their session, never from
the query string: the per-user filters and the not-watching marks are theirs, so
no request can ask for somebody else's view or for an unfiltered one.
"""
from __future__ import annotations

# The STDLIB calendar, not the package around this module. Absolute imports mean
# the bare name resolves to the stdlib either way — this package is app.calendar,
# not calendar — but standing in app/calendar/ it reads as though it might not.
import asyncio
import calendar as _calendar
import dataclasses
import logging
import re
import secrets
import time
from collections import OrderedDict
from functools import partial
from typing import NamedTuple
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anyio.to_thread
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from markupsafe import Markup

from . import day_pages
from . import (cache as calendar_cache, enrich as calendar_enrich,
               entries as calendar_entries, filter as calendar_filter, query as calendar_query,
               resolve as calendar_resolve, search as calendar_search,
               share_links, state as calendar_state, vocab)
from .. import (auth, authz, chrome, clock, db, details_panel, metadata,
                route_params, templating)
from ..metadata import identity as title_identity
from ..metadata import panel as metadata_panel, pictures as metadata_pictures
from ..metadata import refresh as metadata_refresh
from ..metadata import rows as title_rows
from ..auth import AuthLevel, viewer
from ..config import load_settings
from ..endpoints import DEFAULT_ENDPOINT, ENDPOINTS, endpoint_choices, get_endpoint
from ..integrations import routes as integrations_routes
from ..media import logos, posters
from ..perftrace import span
from ..providers import (UnknownSearchService, detail_source, season_choices,
                        title_search)
from ..providers.base import Media, Source, SourceUnavailable, parse_item_key, proxied_image
from ..providers.trakt import TraktError
from ..sources import prefs as source_prefs
from ..timezones import build_options as build_timezone_options
from ..templating import details_query_names, templates

logger = logging.getLogger(__name__)

router = APIRouter()
guard = authz.Guard(router)

# How many of a month's day blocks the calendar page renders inline, AT MOST. The
# rest are fetched as they scroll into view, so a busy month's first response is a
# few dozen cards instead of a thousand — the document the browser has to parse
# before it can show anything is what made the page slow, not the cards further
# down it that nobody has scrolled to yet.
INITIAL_DAY_BLOCKS = 5
# AND THE REAL BOUND, BECAUSE A DAY IS NOT A UNIT OF WORK. Five days is a few
# dozen cards on Series Premieres and 464 on All Episodes, where a calendar full
# of daily serials puts ninety titles on a single Tuesday — measured at 717ms of
# template rendering for one month, which is pure Python and therefore holds the
# event loop for its whole duration (a worker thread does not help: the GIL means
# the render still runs on the one core the loop needs). Every day block that same
# page then asks for queues behind it.
#
# So the budget is CARDS, which is what the paragraph above was always really
# about, and the day count is left as a ceiling for the calendars where cards are
# scarce. THE FIRST DAY IS ALWAYS DRAWN however big it is: a page that opened on
# nothing but placeholders would have nothing to show while the first fetch ran.
INITIAL_DAY_CARDS = 120

# WHAT THE PAGE SAYS WHEN NOBODY CAN SUPPLY A CALENDAR, and it deliberately
# names no service. The gate in front of it (`calendar_source_configured` ->
# providers.for_calendar_sources) asks the registry whether ANY source can be
# read, and each source answers for its own transport: one wants the instance's
# client id, another is a public feed that wants nothing. A sentence naming Trakt
# and its Access Token was wrong twice over on an instance reading months from
# somewhere else — it named a service that was not the reason, and a credential
# the calendar never sends. Reaching this state now means every source is either
# missing its own credential or switched off, and both are settings.
NOT_CONFIGURED = (
    "No calendar source is available right now. Open ⚙️ Settings to add a "
    "service's credentials, or to switch a source back on."
)


def _picker_context(request: Request, settings, year: int, endpoint, user=None):
    today = clock.today()
    return {
        "request": request,
        "year": year,
        "endpoint": endpoint,
        # The picker carries the same navigation the calendar does — it is a
        # landing page people arrive on directly, and having no way from here to
        # the account or admin screens made those reachable only by typing a URL.
        "endpoints": endpoint_choices(),
        **chrome.page_context(user),
        "months": [{"num": m, "name": _calendar.month_name[m]} for m in range(1, 13)],
        "current_month": today.month if year == today.year else None,
        "today_month": today.month,
        "today_year": today.year,
    }


def _resolve_viewer_tz(user, settings) -> ZoneInfo:
    """The viewer's saved timezone, falling back to the app-wide default and then
    UTC if either name turns out to be unusable (e.g. a stale settings.json value
    predating a tzdata rename)."""
    return clock.first_zone(user.timezone, settings.timezone)


def _count_visible(grouped: list[dict], not_watching: set[str]) -> None:
    """Tell each day how many of its cards this viewer would see with not-watching
    titles hidden.

    IT IS THE ONE PRESENTATION FACT A DAY THAT HAS NOT BEEN FETCHED YET CANNOT
    WORK OUT. A day block that HAS its cards is asked about them by the
    stylesheet — how many columns it needs, and whether hide mode empties it
    entirely are both `:has()` and `:nth-child(k of …)` over the cards themselves,
    so they stay right through a mark made without a reload. A PLACEHOLDER has no
    cards to be asked about and still has to reserve the right width and height,
    or the scrollbar and the jump-to strip land somewhere other than where the day
    really is. So the shell, which assembled the whole month anyway, writes the
    number onto the placeholder and the stylesheet does the rest of the arithmetic
    from it (_day_skeleton.html's `data-held` and `data-visible`).

    The column CAPS are not here and never come back: they are a fact about how
    each card style looks, they live beside the styles in style.css, and they used
    to be spelled a third time in calendar/layout.js."""
    for group in grouped:
        group["visible"] = sum(1 for item in group["items"]
                               if item.mark_key not in not_watching)


def _filters_active(prefs: dict) -> bool:
    """Whether anything is set, PAUSED OR NOT.

    Deliberately blind to the pause, because the toolbar button has three states
    and this is the one that separates the outer two from the middle. "Nothing
    set" and "set but switched off" must not look alike: the first is a calendar
    that shows everything because nobody narrowed it, the second is a calendar
    that shows everything because somebody chose to see it that way, and reading
    the second as the first is how a viewer forgets their filters exist. The
    template asks this AND `filters_paused` and draws one of three looks.
    """
    return vocab.any_set(prefs, (*vocab.TV_FIELDS, *vocab.MOVIE_FIELDS))


def _filters_summary(prefs: dict) -> str:
    """"genre, country" — which dimensions are narrowing this calendar, for the
    header button's tooltip. Names the dimensions rather than the values, which
    can run to dozens of networks and would not fit. Show and movie
    certifications share one "certification" label — the endpoint decides which
    of the two specs is actually in play, but the tooltip is naming a dimension,
    not a value, so it does not need to distinguish them."""
    named = [
        label for label, value in (
            # ONE LABEL FOR BOTH MEDIA'S COPY OF A DIMENSION, the same way the
            # two certification specs already shared one: a tooltip naming
            # dimensions has nothing to say about which tab an answer was typed
            # on, and "genre, genre" would be the alternative.
            ("genre", prefs["tv_genres"] or prefs["movie_genres"]),
            ("country", prefs["tv_countries"] or prefs["movie_countries"]),
            ("certification", prefs["show_certifications"] or prefs["movie_certifications"]),
            ("network", prefs["network_filter"]),
            # One label for the two release specs, the same way the two
            # certification specs share one: the tooltip names a DIMENSION, and
            # "where and how a film is released" is one dimension asked in two
            # halves.
            ("film release", prefs["movie_release_countries"] or prefs["movie_release_types"]),
            ("language", prefs["tv_languages"] or prefs["movie_languages"]),
            ("keyword", prefs["tv_keywords"] or prefs["movie_keywords"]),
            ("show type", prefs["tv_show_types"]),
            ("one service only", prefs["tv_single_service"] or prefs["movie_single_service"]),
            ("no network", prefs["tv_sparse_no_network"]),
            ("missing data", prefs["tv_missing"] or prefs["movie_missing"]),
        ) if value
    ]
    return ", ".join(named)


def _requested_endpoint(request: Request, prefs: dict, settings):
    """The calendar this request is about. Always resolved through get_endpoint,
    which falls back to the default for anything not in the calendar set, so a
    made-up key can never reach a cache row or a Trakt URL."""
    return get_endpoint(
        request.query_params.get("endpoint") or prefs["endpoint"] or settings.endpoint or DEFAULT_ENDPOINT
    )


async def _viewer_source_selection(request: Request, user, media=None, *,
                                   source: str | None = None) -> source_prefs.SourcePrefs:
    """This viewer's saved source preferences for `media`, with `calendar_source`
    swapped for a `?source=` override when the query names one of the app's own
    selections — or `source`, where the override arrived some other way (a big
    day's signed control, `day_pages.Rest.source`).

    `media` NARROWS FIRST AND THE OVERRIDE STILL WINS, which is the order the two
    want: the medium picks which of the account's two saved answers is in play,
    and `?source=` is a transient "show me this one instead" that was never about
    either. Passing None means the caller is not asking about one calendar — the
    search does that, because it spans both media and narrows per endpoint
    itself.

    THE OVERRIDE IS NEVER PERSISTED. It exists so a coverage-gap message (see
    _coverage_gap below) can offer "show Trakt instead" as a link for THIS
    view only, without silently rewriting the account's saved preference — the
    same reason a share link's own view parameters never write back to the
    owner's row. An unrecognized value is ignored rather than refused, since
    this is a read of the calendar and not a form that owes the visitor an
    error for a stray query string.
    """
    saved = await source_prefs.load(user.user_id)
    if media is not None:
        saved = saved.for_media(media)
    requested = source if source is not None else request.query_params.get("source")
    if requested and source_prefs.is_selection(requested):
        return dataclasses.replace(saved, calendar_source=requested)
    return saved


def _answering_services_for_media(media, settings) -> list[tuple[str, str]]:
    """(name, label) for every service that could fill ANY calendar of `media`.

    THE FILTERS PANEL ASKS PER MEDIUM WHERE THE TOOLBAR ASKS PER CALENDAR, and
    the union is what makes the two agree. A service that publishes All Episodes
    but not Season Finales still belongs on the TV tab: the answer stored there
    governs four endpoints, and a service missing from the tab could never be
    switched on for the one it does answer. The per-endpoint question is still
    asked where it is genuinely per-endpoint -- `_answering_services` and the
    toolbar control it feeds.

    The fewer-than-two rule comes back with it, unchanged and for the same
    reason: one service answering a whole medium is not a choice.
    """
    seen: dict[str, str] = {}
    for endpoint in ENDPOINTS.values():
        if endpoint.media is not media:
            continue
        for name, label in calendar_resolve.answering_services(endpoint, settings):
            seen.setdefault(name, label)
    return list(seen.items()) if len(seen) > 1 else []


def _source_toggles(media, settings, saved: source_prefs.SourcePrefs,
                    showing: set[str] | None = None) -> list[dict]:
    """One tab's service switches, each independently on or off.

    INDEPENDENT BOXES RATHER THAN A "BOTH / TRAKT / SIMKL" PICKER, and the
    difference only shows itself later: a picker enumerates the services that
    exist today, so registering a third makes it a menu somebody has to be
    re-offered, while a box per service simply grows one more. It is also what
    keeps `auto` expressible -- every box ticked is "whatever there is, now and
    later" rather than a named set of the two that happened to exist.

    `showing` IS WHAT THE PANEL IS CURRENTLY HOLDING, when the panel is being
    drawn again mid-edit. It is read as a plain set rather than through
    SourcePrefs because one state the panel can be in cannot be stored at all:
    every box unticked. Only the SAVE refuses that, so a redraw has to be able to
    show it -- otherwise pressing Clear would silently tick a service back on.
    """
    for_media = saved.for_media(media)
    # THE FIELD NAME COMES WITH THE SWITCH, spelled by app/calendar/vocab.py like
    # every other name this panel posts under, so the template never composes one.
    return [{"source": name, "label": label,
             "on": (name in showing if showing is not None
                    else for_media.admits_calendar(name)),
             "name": vocab.source_field_name(media, name)}
            for name, label in _answering_services_for_media(media, settings)]


def _filter_panel(prefs: dict, saved: source_prefs.SourcePrefs, settings, endpoint,
                  showing_sources: dict | None = None) -> dict:
    """Everything the filters panel draws, resolved server-side.

    THE CHIPS ARE MARKUP THE SERVER BUILDS, not a vocabulary string a script
    inflates after the fact. Every chip is a real named input the browser holds
    the state of, so the panel needs no hydration request when it opens, no
    client copy of the vocabulary, and no knowledge anywhere in JavaScript of
    what a filter spec looks like -- app/calendar/vocab.py's docstring is where
    that argument is made in full.

    THE TAB THAT OPENS IS THE MEDIUM IN FRONT OF THE VIEWER, which is a Jinja
    conditional on this value rather than a boot script, because it is decided
    once when the panel is drawn and never changes while it is open.

    `prefs` IS NOT ALWAYS THE STORED ROW. Adding a typed chip and pressing Clear
    both draw the panel again from what it is CURRENTLY holding, which is the
    stored row with the unsaved edits laid over it (`_prefs_showing`) -- so there
    is one renderer for a panel rather than one for its first draw and another
    for every redraw.

    WHAT IS NOT HERE IS THE PROSE. Labels, hints and the per-field notes are the
    template's, so a wording change is a template change; this answers only what
    the server knows -- which chips exist, how each is currently set, how many
    answers a tab is carrying, and which services could fill it.
    """
    return {
        "media": str(endpoint.media),
        "paused": bool(prefs["filters_paused"]),
        "chips": {field: vocab.chips_for(field, prefs.get(field))
                  for field in vocab.FIELDS},
        # "THIS DIMENSION WAS ON THE PANEL", one hidden field per dimension.
        # Without it a dimension that draws no chip -- networks, for an account
        # that has never named one -- would be missing from the payload, and the
        # save could not tell it from a dimension the panel never showed. See
        # app/calendar/vocab.py's `presence_name`.
        "presence": {field: vocab.presence_name(field) for field in vocab.FIELDS},
        # PER TAB, so the tab a viewer is NOT on can say what it is holding.
        # Counted in tokens rather than dimensions: "3" means three things are
        # being filtered, where a dimension count would say "1" for somebody who
        # had excluded nine genres.
        "counts": {
            "show": vocab.count_set(prefs, vocab.TV_FIELDS),
            "movie": vocab.count_set(prefs, vocab.MOVIE_FIELDS),
        },
        # ONE SWITCH PER TOGGLE DIMENSION, its name spelled by vocab like every
        # other name this panel posts under.
        "toggles": {field: {"name": vocab.toggle_name(field), "on": bool(prefs.get(field))}
                    for field in vocab.TOGGLE_FIELDS},
        # WHAT THE OPERATOR'S FLOOR ALREADY HIDES, for the rules a viewer can
        # only tighten: a switch or a missing-data rule the floor has on is drawn
        # on and fixed, saying so, rather than as a box that looks as though
        # unticking it would bring something back. The panel's other dimensions
        # are spec chips, which the floor narrows before them unseen.
        "floor": {
            **{field: bool(getattr(settings, field)) for field in vocab.TOGGLE_FIELDS},
            **{field: calendar_filter.parse_spec(getattr(settings, field))[0]
               for field in vocab.TICK_FIELDS},
        },
        # WHO "ONLY A CATALOGUE LISTS IT" MEANS, by the registry's own labels —
        # the services whose listings arrive undescribed — so the rule's words
        # name a service without this module naming one.
        "sparse_labels": calendar_resolve.sparse_labels(),
        "sources": {
            "show": _source_toggles(Media.SHOW, settings, saved,
                                    (showing_sources or {}).get(Media.SHOW)),
            "movie": _source_toggles(Media.MOVIE, settings, saved,
                                     (showing_sources or {}).get(Media.MOVIE)),
        },
    }


def _source_choices(endpoint, requested, settings) -> list[dict]:
    """The toolbar's source control: what it offers, which option is on, and
    whether it is drawn at all. An empty list means the toolbar draws nothing.

    A VIEW CONTROL AND NOT A PREFERENCE, which is the whole of why it is built
    here out of the query string rather than out of the stored row. `?source=`
    has always been a transient override (see `_viewer_source_selection`); this
    is the way to reach it without typing one. Choosing something re-reads THIS
    page and writes nothing — the account's answer is stated once, in the 🎚️
    Filters panel beside the rest of its per-viewer narrowing, and a control on
    the toolbar that quietly rewrote it would change every other view the account
    has as a side effect of a look. The two are deliberately not merged: this one
    is "show me that for a moment", the panel is "this is what my calendar is".

    THE FIRST OPTION IS THE STORED ANSWER, unnamed, because it is whatever the
    account said and this control is not the place that says it. It is also the
    way back: without it, overriding once would leave no way to stop overriding
    short of editing the address.

    IT OFFERS EXACTLY THE SERVICES THAT COULD ACTUALLY FILL THIS CALENDAR, and
    which those are is `_answering_services`' question rather than this
    function's — including the rule that fewer than two of them is no control at
    all.

    THE COST OF NOT DRAWING IT, taken deliberately: a `?source=` in the address
    on a single-service calendar has no control to clear it with. That override
    only arrives by following a link, switching calendars drops it (the picker
    beside this one carries no source), and the alternative was to keep drawing
    a control whose whole purpose on that page would be to undo something the
    reader did not do.
    """
    chosen = requested if requested and source_prefs.is_selection(requested) else ""
    services = calendar_resolve.answering_services(endpoint, settings)
    if not services:
        return []
    choices = [
        {"value": "", "label": "My sources"},
        {"value": source_prefs.AUTO, "label": "Every service"},
    ]
    choices += [{"value": value, "label": f"{label} only"} for value, label in services]
    # An override this calendar does not offer — a named pair, or a service that
    # answers a different endpoint — is still in force, so it is shown rather
    # than silently reading as the stored answer it is currently overriding.
    offered = {source_prefs.AUTO, *(value for value, _ in services)}
    if chosen and chosen not in offered:
        choices.append({"value": chosen, "label": chosen.replace(
            source_prefs.SEPARATOR, " and ").title()})
    for choice in choices:
        choice["selected"] = choice["value"] == chosen
    return choices


def _coverage_gap(prefs: source_prefs.SourcePrefs,
                  year: int, month: int, settings, *, endpoint=None,
                  ) -> tuple[str | None, str | None]:
    """(message, switch_url) when this viewer has named ONE calendar source and
    that source's declared reach does not cover {year, month} at all — the
    explicit "Simkl doesn't reach this month" state. (None, None) otherwise,
    including for 'auto' and 'both', which are never a single source's
    promise to keep.

    ROUTE-LEVEL BY DESIGN. The fill itself (app/providers/__init__.py's
    calendar_sources, app/calendar/cache.py's _covers) already skips a source
    outside its window with no route learning a date range belonging to a
    particular service — so a month simply renders short when several sources
    are admitted, which is correct and needs no message. Naming ONE source and
    getting nothing back is different: an empty calendar reads as "nothing airs
    then" when the honest answer is "this source does not reach that far", and
    only the route knows which of those happened.

    """
    from .. import providers  # deferred: see the DECLARED_EDGES note for CALENDAR -> SOURCES

    named_sources = source_prefs.named_sources(prefs.calendar_source)
    if named_sources is None or len(named_sources) != 1:
        return None, None
    admitted = providers.calendar_sources(prefs=prefs, settings=settings)
    if not admitted or any(calendar_cache.month_covered(p, year, month) for p in admitted):
        return None, None
    named = admitted[0].label
    message = f"{named}'s calendar doesn't reach {_calendar.month_name[month]} {year}."
    # WHERE THE SWITCH MAY SEND THE VIEWER: a service that fills calendars on this
    # instance at all, whose calendar this instance can read, publishes this one,
    # and reaches this month — the four things the switch promises by being
    # offered. This used to walk the whole registry, so a service registered for
    # some other job (one that describes titles and publishes no calendar) would
    # have been offered first, and the link would have landed on an empty month
    # with nothing saying why; a service with no credential filled in lands on
    # the same empty month.
    alternatives = [p for p in providers.calendar_sources(settings=settings)
                    if str(p.source) not in named_sources
                    and p.calendar_port.calendar_configured(settings)
                    and (endpoint is None
                         or providers.lists_calendar(p, endpoint.key, settings))
                    and calendar_cache.month_covered(p, year, month)]
    switch_url = None
    if alternatives:
        switch_url = f"?year={year}&month={month}&source={alternatives[0].source}"
    return message, switch_url


@dataclasses.dataclass
class MonthAssembly:
    """A month's cards plus every number the shell states ABOUT that month.

    One record rather than the nine loose locals this used to be, because the
    stats tiles, the "since last run" line, the is-new marks and the day chips
    are all claims about the SAME assembly and must agree. On a failure they must
    all describe an empty month, and the defaults here are what guarantees that —
    nine separately-initialized names is a shape where one of them can be left
    describing the month before last.

    `error` and a non-empty `grouped` can both be set: a month that assembled and
    then failed while working out what changed since the last visit still has real
    cards to show, and saying so beats throwing them away.
    """
    grouped: list[dict] = dataclasses.field(default_factory=list)
    total: int = 0
    watching: int = 0
    not_watching_count: int = 0
    # The month rendered, but at least one window's data couldn't be loaded, so it
    # may be missing days. A warning, distinct from `error`.
    partial: bool = False
    new_ids: set[str] = dataclasses.field(default_factory=set)
    # This viewer's marks as MARK KEYS, expanded once by the assembler.
    not_watching_keys: set[str] = dataclasses.field(default_factory=set)
    delta: dict = dataclasses.field(default_factory=lambda: {"text": "", "kind": "none"})
    history: list[dict] = dataclasses.field(default_factory=list)
    error: str | None = None
    # A Simkl-only month outside the declared coverage window's explicit
    # empty state: set together, and only together, by _coverage_gap.
    # `error` still carries the message a viewer reads — this
    # pair is what the template uses to also offer the switch-source link,
    # which a plain "not configured" error has none of.
    coverage_gap: bool = False
    switch_url: str | None = None
    # How many of THIS month's cards are still waiting for a source's catalogue
    # to be read — see app/calendar/enrich.py. They are on the page rather than
    # filtered out, because the per-viewer genre/country filter exempts a record
    # nobody has looked up yet rather than judging it on values it cannot answer
    # for. So a viewer whose filters are narrow can be looking at titles their
    # own filters would remove, and the honest thing is to say so and let the
    # count fall to zero on its own as the background drain catches up.
    unenriched: int = 0
    # How many titles this viewer's release filter removed from this month. A
    # release-country rule removes films rather than moving them — a film out
    # only in Brazil does not match a US filter at all — so it can empty a month
    # outright, and an empty month with nothing on the page to explain it reads
    # as a broken calendar rather than as a filter doing its job.
    filtered: int = 0


async def assemble_month(user, settings, prefs: dict, endpoint, tz: ZoneInfo,
                         year: int, month: int, not_watching: set[str],
                         source_selection: source_prefs.SourcePrefs,
                         ) -> MonthAssembly:
    """Fetch, filter and group a WHOLE month, and resolve what changed since this
    viewer last looked at it.

    The whole month is assembled even though the shell only paints the first few
    days of it, because the numbers the shell states — the tiles, the per-day chip
    counts, which shows are new — are claims about the whole month and would be
    wrong if they described only the days that happen to be rendered.
    """
    assembly = MonthAssembly()
    if not settings.calendar_source_configured:
        assembly.error = NOT_CONFIGURED
        return assembly

    message, switch_url = _coverage_gap(source_selection, year, month, settings,
                                        endpoint=endpoint)
    if message is not None:
        assembly.coverage_gap = True
        assembly.switch_url = switch_url
        assembly.error = message
        return assembly

    days = _calendar.monthrange(year, month)[1]
    try:
        # The whole month is fetched, filtered, and grouped before any HTML is
        # sent, so this span is the server-side "time to first byte" for the
        # calendar — dominated by the per-window Trakt fetch on a cold cache
        # (now concurrent across the windows, not one await at a time).
        with span("calendar.read_month", endpoint=endpoint.key, ym=f"{year}-{month:02d}") as sp:
            # KEYS AND DAYS ONLY: every number the shell states is about the
            # whole month and needs only each card's identity and day; the cards
            # it draws inline are drawn once it knows which (`_month_context`).
            assembly.grouped, meta = await calendar_cache.assemble_range(
                endpoint, settings, tz=tz,
                start_date=date(year, month, 1), end_date=date(year, month, days),
                **vocab.active_specs(prefs, endpoint.media, honour_pause=True),
                not_watching_ids=not_watching,
                prefs=source_selection, drawn=False,
            )
            sp.set(items=meta["total"])
        assembly.total = meta["total"]
        assembly.watching = meta["watching"]
        assembly.not_watching_count = meta["not_watching"]
        # THE EXPANDED MARKS, as mark keys — see cache.assemble_range, which is
        # the one place a stored mark's spelling is translated. Everything the
        # shell hands the template asks the plain membership question against
        # this, so the page and the counts above cannot disagree about which
        # cards are marked.
        assembly.not_watching_keys = meta["not_watching_keys"]
        # A window Trakt couldn't supply is skipped rather than failing the
        # whole month; flag it so the page can say the month is incomplete
        # instead of silently showing a short one.
        assembly.partial = meta["partial"]
        assembly.unenriched = meta["unenriched"]
        assembly.filtered = meta["filtered"]
        # The is-new diff and its baseline commit belong to whoever produced
        # the cards, over the SERVER's full id list. Skipped on the error
        # paths: committing an empty month as the baseline would make the whole
        # month look new the next time it loads properly.
        with span("calendar.view_state", ids=len(meta["show_ids"])):
            view_state = await calendar_state.resolve_view(
                user.user_id, endpoint.key, year, month,
                show_ids=meta["show_ids"], total=assembly.total, now=datetime.now(tz),
            )
        assembly.new_ids = view_state["new_ids"]
        assembly.delta = view_state["delta"]
        assembly.history = view_state["history"]
    except TraktError as exc:
        assembly.error = str(exc)
    return assembly


def _view_preferences(prefs: dict, settings) -> dict:
    """Per-user view preferences (card style, day packing, hide-not-watching) —
    distinct from `settings`, which stays the app-wide defaults new accounts are
    seeded from and the admin Settings screen's own values."""
    return {
        "card_style": prefs["card_style"] or settings.card_style,
        "day_packing": prefs["day_packing"] or settings.day_packing,
        "hide_not_watching": prefs["hide_not_watching"],
        # Whether this viewer's month has been narrowed, and by what. The header
        # button reads both: a filter's only other evidence is the shows that
        # aren't there, which is indistinguishable from Trakt not listing them.
        "filters_active": _filters_active(prefs),
        "filters_summary": _filters_summary(prefs),
        # THE THIRD STATE. "Nothing set" and "set but switched off" both draw a
        # calendar with everything on it, and if they looked alike a viewer would
        # forget their filters existed — so the button asks this as well as
        # `filters_active` and draws one of three looks. It used to come from the
        # filters panel's own context, which the page no longer carries: the
        # panel is a fragment now and the toolbar has to know this without it.
        "filters_paused": bool(prefs["filters_paused"]),
    }


def _day_chip(day: date, items: list, not_watching: set[str],
              hide_not_watching: bool, anchor=None) -> dict:
    """One day's chip for the jump-to strip.

    `count` is what the day holds; `shown` is what THIS viewer will see of it, and
    a day showing nothing has no section to scroll to, so its chip renders inert.
    With hide-not-watching on, a day whose every item is marked renders nothing at
    all, so its chip must not offer to scroll somewhere blank.

    THE CARD A SEARCH JUMP NAMED (`anchor`) IS SHOWN WHATEVER ITS MARK, because
    the stylesheet exempts it from hiding so the jump has somewhere to land — and
    its day with it. Only the page's own draw knows the anchor; a chip redrawn by
    a later mark or toggle is asked without one, and by then the reader has moved
    on from the jump.

    ONE RULE, TWO DRAWERS. The shell draws every chip from it, and a day that
    arrives late draws its own chip again from it (_day_fragment.html), having read
    the marks after the shell did — which is how a mark saved since reaches the
    chip. calendar/layout.js keeps chips in step with toggles made without a
    reload.
    """
    count = len(items)
    shown = (sum(1 for item in items if item.mark_key not in not_watching or item is anchor)
             if hide_not_watching else count)
    return {"day": day.day, "date": day.isoformat(), "count": count, "shown": shown}


def _day_chips(assembly: MonthAssembly, year: int, month: int, days: int,
               not_watching: set[str], hide_not_watching: bool,
               anchor=None) -> list[dict]:
    """One chip per day of the month for the jump-to strip — see `_day_chip`."""
    items_on = {group["date"]: group["items"] for group in assembly.grouped}
    return [_day_chip(on, items_on.get(on.isoformat(), []), not_watching,
                      hide_not_watching, anchor)
            for on in (date(year, month, day) for day in range(1, days + 1))]


@guard.get("/", AuthLevel.CALENDAR_APPROVED)
async def home(request: Request):
    """The month/year picker landing page, and its ONLY address.

    It answered at /pick as well for a while, rendering this same template from
    this same context — two URLs for one page, which meant a link, a bookmark or
    a browser history entry could disagree about where the picker is. Everything
    that pointed at /pick now points here.

    A `month` in the query is an old calendar link — a bookmark, a shared URL, or
    a Discord post from when this one route served both the picker and the
    calendar. Forward it rather than asking someone to choose the month they
    already named."""
    settings = await load_settings()
    # Already resolved and cached by the dependency that let this request in.
    user = await auth.current_user(request)
    prefs = await auth.get_user_prefs(user.user_id)
    year = route_params.valid_year(request.query_params.get("year"), clock.today().year)
    endpoint = _requested_endpoint(request, prefs, settings)
    if route_params.month_given(request.query_params.get("month")):
        month = route_params.valid_month(request.query_params.get("month"), clock.today().month)
        return RedirectResponse(
            f"/calendar?month={month}&year={year}&endpoint={endpoint.key}", status_code=302)
    return templates.TemplateResponse(
        request, "pick.html", _picker_context(request, settings, year, endpoint, user))


def _calendar_query(request: Request) -> str:
    """The calendar's own query string, ready to append to another address.

    THREE PLACES CARRY IT AND THEY ARE ONE FACT: the toolbar button that asks for
    the filters panel, the panel's save, and the Add-all control beside them. The
    save ANSWERS WITH THE MONTH REDRAWN, so without it a filter saved while
    looking at October came back holding whichever month today falls in — the
    route would have had nothing to read the month off but the clock.
    """
    return f"?{request.url.query}" if request.url.query else ""


def _jump_anchor(grouped: list[dict], highlight: str, day: str) -> tuple[int, object] | None:
    """(index of its day, the card) a jump is aimed at, or None when the month
    draws no card for `highlight`.

    ONE CARD, AND THE ONE THE ROW NAMED. `highlight` is a TITLE's identity, and a
    title airs on as many days of a month as it airs on — so the search row sends
    its own DAY beside it, both references the server drew itself, and that
    day's airing is the anchor. Without the day every row for a weekly show was
    one destination: four August results all landed on the 6th.
    A LINK THAT NAMES NO DAY, or a day the month no longer draws the title on (an
    old bookmark, a jump whose fill landed elsewhere), falls back to the FIRST
    airing, which is where every jump used to land.
    The card itself is returned rather than a position, because the template asks
    whether the card it is drawing IS this one (`sameas`) — the only test that
    can tell two airings of one show on one day apart without the route and the
    template agreeing on a second way to name them.
    """
    if not highlight:
        return None
    first = None
    for index, group in enumerate(grouped):
        found = next((item for item in group["items"] if item.mark_key == highlight), None)
        if found is None:
            continue
        if group["date"] == day:
            return index, found
        first = first or (index, found)
    return first


async def _month_context(request: Request, user, settings, prefs: dict) -> dict:
    """Everything the calendar BODY is drawn from: the month's cards, every number
    stated about them, and the marks and buttons each card carries.

    ONE ASSEMBLY, TWO DRAWERS. The page renders it inside the shell, and a filters
    save renders it again on its own and swaps it in — so a calendar a save
    answers with cannot come from a different reading of the month than the page
    would have shown. That is also what lets the filters panel stop reloading:
    what a filter changes IS this region, plus the two marks the toolbar carries,
    and nothing else on the page.
    """
    today = clock.today()
    year = route_params.valid_year(request.query_params.get("year"), today.year)
    endpoint = _requested_endpoint(request, prefs, settings)
    month = route_params.valid_month(request.query_params.get("month"), today.month)
    tz = _resolve_viewer_tz(user, settings)
    days = _calendar.monthrange(year, month)[1]

    # Which calendar source(s) this VIEWER reads from — the calendar half of the
    # same source-preference seam the tracker already reads
    # (app/sources/prefs.py). What they have LINKED is deliberately not part of
    # it: a calendar needs no viewer credential, so linkage narrows the tracker
    # and nothing here (app/sources/prefs.py's `admits_calendar`).
    with span("calendar.viewer"):
        source_selection = await _viewer_source_selection(request, user, endpoint.media)
        # This viewer's marks, read ONCE and handed to the assembly so the cards
        # come out of the template already carrying the class. The client used to
        # add it after the page had painted, which is what made hidden items
        # visibly pop out.
        not_watching = await calendar_state.not_watching_ids(user.user_id)
    month_view = await assemble_month(
        user, settings, prefs, endpoint, tz, year, month, not_watching,
        source_selection)
    view = _view_preferences(prefs, settings)
    # A MONTH DRAWN IS ITS TITLES VIEWED, for the descriptions somebody has
    # already asked for: a card draws each service's own listing, which the
    # calendar's fill keeps current, so a title nobody has opened is not
    # described for being on a calendar — but one that has been, and whose
    # description has passed its clock, is re-read behind the page
    # (app/metadata/refresh.py).
    with span("calendar.viewed"):
        # A title for every card of the month, spelled on a worker thread.
        metadata_refresh.viewed(
            settings,
            await anyio.to_thread.run_sync(lambda: [
                metadata_refresh.Wanted(str(item.media), item.ids, item.season)
                for group in month_view.grouped for item in group["items"]]),
            budget=metadata_refresh.MONTH_BUDGET, missing=False)

    # Measured at 4.7ms against 31,358 stored airings, which is why it rides the
    # page render rather than a poll: a number a reader can refresh to is worth
    # more than one that ticks, and it costs the page less than asking for it
    # would. The weeks a service is still working out are held in process and
    # cost nothing to count.
    with span("calendar.backlog"):
        backlog_titles, backlog_seasons = await calendar_enrich.backlog()
        backlog_weeks = calendar_cache.pending_windows()

    _count_visible(month_view.grouped, month_view.not_watching_keys)

    # Only the first few days go out with the shell; every day after them is a
    # placeholder that fetches its own cards when it is scrolled to. So first
    # paint costs a handful of cards instead of a month of them, and a day nobody
    # ever scrolls to is never assembled, rendered, or shipped at all.
    #
    # THE MONTH IS ONE ORDERED LIST AND EVERY DAY STAYS IN IT, which is the whole
    # reason this is a flag rather than two lists. <main> IS the month, in date
    # order, and a day lifted out of the sequence to be rendered early lands
    # between the 5th and the 6th however far through the month it belongs — which
    # is exactly what a jump into the 28th used to do.
    #
    # The first few are chosen by DAY BLOCK rather than by date, because a month
    # can open with a run of empty days and "the first five dates" would then ship
    # nothing.
    inline = set()
    budget = INITIAL_DAY_CARDS
    for index, group in enumerate(month_view.grouped[:INITIAL_DAY_BLOCKS]):
        # The first day goes in whatever it costs; every day after it has to fit
        # what is left, so one enormous Tuesday cannot drag four more in with it.
        if index and budget <= 0:
            break
        inline.add(index)
        budget -= len(group["items"])
    # THE DAY A JUMP IS AIMED AT SHIPS WITH THE SHELL TOO, wherever in the month it
    # falls. A search result links to one card, and a browser can only scroll to
    # an element that EXISTS when the page is parsed — a card still inside an
    # unfetched placeholder is not one. That is what made landing on a result
    # need script: something had to wait for the day to arrive, and then keep
    # correcting as the days above it grew. Shipping one extra day costs a
    # handful of cards and lets an anchor behave like an anchor.
    #
    # AND IT IS ONE CARD — see _jump_anchor for which one.
    anchor = None
    aimed = _jump_anchor(month_view.grouped, request.query_params.get("highlight") or "",
                        request.query_params.get("day") or "")
    if aimed is not None:
        index, anchor = aimed
        inline.add(index)
    # THE SHELL'S IS-NEW ANSWER IS FILED ONCE AND ITS PLACEHOLDERS CARRY THE
    # TOKEN. The diff above has already committed this load as the baseline, so a
    # day fetched afterwards could never work it out again; pointed at the answer,
    # the day route draws the marks itself. Written once per load rather than once
    # per day because it IS one answer about the month.
    new_token = _remember_new_marks(user.user_id, endpoint.key, year, month,
                                    month_view.new_ids)
    with span("calendar.file_month"):
        page_token = (_file_cards(user.user_id, endpoint.key, year, month,
                                  await anyio.to_thread.run_sync(
                                      lambda: _filed_cards(month_view.grouped)))
                      if month_view.error is None else "")
    # THE CHIPS COUNT THE WHOLE MONTH, so they are worked out before the inline
    # days are swapped for what they draw — which, for a big day, is its first
    # page alone.
    with span("calendar.day_chips"):
        day_chips = _day_chips(month_view, year, month, days, month_view.not_watching_keys,
                               view["hide_not_watching"], anchor)
    # THE INLINE DAYS ARE DRAWN NOW, AND ONLY THEY: the month's cards were read
    # for their identity and day alone, and a day after them is drawn when it is
    # scrolled to (`calendar_day`). The jump's card is the drawn one, which is
    # what the template's identity test asks about. A BIG DAY DRAWS ITS FIRST
    # PAGE and the control that asks for the rest (app/calendar/day_pages.py,
    # which says which cards the first page is) — the jump's card among them,
    # wherever it ranks.
    specs = vocab.active_specs(prefs, endpoint.media, honour_pause=True)
    pages = {}
    for index in inline:
        views = month_view.grouped[index]["items"]
        pages[index] = await _first_page(
            endpoint, settings, views, tz=tz, selection=source_selection, specs=specs,
            anchor_at=next((at for at, view in enumerate(views) if view is anchor), None))
    drawn = await calendar_cache.present(
        endpoint, settings, [month_view.grouped[index]["items"][at] for index in sorted(inline)
                             for at in pages[index]],
        tz=tz, prefs=source_selection, **specs)
    season_lines = await _season_lines(settings, drawn)
    drawn_as = iter(drawn)
    for index in sorted(inline):
        group = month_view.grouped[index]
        views, group["items"] = group["items"], [next(drawn_as) for _ in pages[index]]
        if anchor is not None and any(view is anchor for view in views):
            anchor = group["items"][pages[index].index(
                next(at for at, view in enumerate(views) if view is anchor))]
        if len(pages[index]) < len(views):
            group["more"] = {
                "count": len(views) - len(pages[index]),
                "url": _rest_url(user.user_id, endpoint.key, date.fromisoformat(group["date"]),
                                 views, pages[index], source=request.query_params.get("source"),
                                 new=new_token, page=page_token)}
    for index, group in enumerate(month_view.grouped):
        group["inline"] = index in inline
        if not group["inline"]:
            group["url"] = _day_url(
                endpoint.key, date.fromisoformat(group["date"]),
                source=request.query_params.get("source"), new=new_token, page=page_token)

    logo_networks = await _logo_networks(
        settings, [item for group in month_view.grouped if group["inline"]
                   for item in group["items"]])
    card_pictures = await _card_pictures(user, settings)
    return {
        "request": request,
        "settings": settings,
        "view": view,
        "endpoint": endpoint,
        "tz": tz,
        "year": year,
        "month": month,
        "calendar_query": _calendar_query(request),
        # WHICH CARD A JUMP IS AIMED AT, so that card can carry the anchor rather
        # than a script hunting for it after the fact. The template tests identity
        # against it rather than comparing keys over again — see above.
        "anchor": anchor,
        # EVERY DAY OF THE MONTH THAT HOLDS ANYTHING, IN ORDER, each saying
        # whether it is drawn with its cards or as a placeholder that will fetch
        # them (`inline`). One list rather than two, because <main> is the month
        # and the two are interleaved the moment a jump pulls a later day forward.
        "days": month_view.grouped,
        "total": month_view.total,
        # The stats tiles, the is-new marks, the "since last run" line and the
        # history log are all computed above and rendered with the page, so they
        # are right at first paint and stay right when only part of a month is on
        # screen. The card partial reads these two sets by membership.
        # THE EXPANDED SET, so the template's membership tests agree with the
        # counts beside them — see cache.assemble_range.
        "not_watching": month_view.not_watching_keys,
        # WHETHER THIS PAGE MAY OFFER TO FILTER FROM A CARD'S OWN BADGES. True
        # wherever a signed-in viewer has filters of their own to add to, and
        # False on the public share page, which renders the same card for
        # somebody who has none — a chip that looks pressable and does nothing is
        # worse than one that never offered.
        "can_filter": True,
        # WHAT EACH BADGE IS ALREADY SET TO, parsed once for the whole render
        # rather than per card. Drawn from storage so a reload and the answer to
        # a press agree — the badge used to be drawn blank whatever was stored,
        # so it claimed a filter until the next load and then stopped claiming it
        # while the filter went on applying.
        "badge_modes": vocab.BadgeModes(prefs),
        "new_ids": month_view.new_ids,
        # Which month a mark pressed on this page recounts (`_file_month`).
        "page_token": page_token,
        # AND WHAT THE PAGE ASKS, ONCE A MINUTE, ABOUT THAT MONTH: whether the
        # store still draws it (`calendar_changed`, _month_changed.html).
        "changed_url": (_changed_url(endpoint.key, year, month, page_token,
                                     source=request.query_params.get("source"))
                        if page_token else ""),
        "month_url": _month_url(endpoint.key, year, month,
                                source=request.query_params.get("source")),
        "stats": {"total": month_view.total, "watching": month_view.watching,
                  "not_watching": month_view.not_watching_count},
        "delta": month_view.delta,
        "history": month_view.history,
        # EVERY CONSUMER GETS THE EXPANDED SET, not the raw stored one. Mixing
        # the two is how a mark hides a card but not its day's chip: the card
        # asks about `mark_key` and the chip would be counting raw ids.
        "day_chips": day_chips,
        "error": month_view.error,
        "partial": month_view.partial,
        "unenriched": month_view.unenriched,
        # THE TWO DRAIN BACKLOGS, INSTANCE-WIDE, and a different fact from
        # `unenriched` above: that one counts titles ON THIS MONTH whose filters
        # have not been applied yet, which is an apology for what this page is
        # showing. These count what the background drains still owe everywhere,
        # which is the only way to tell a drain working through a queue from one
        # looping on work it has already done. Rendered only while non-zero, so
        # the lines disappearing IS the signal that the drains have settled.
        "backlog_titles": backlog_titles,
        "backlog_seasons": backlog_seasons,
        "backlog_weeks": backlog_weeks,
        # How many films this viewer's own release filter took off this month,
        # so a page it emptied can name the filter that emptied it instead of
        # showing a month that looks like it has nothing in it.
        "filtered": month_view.filtered,
        # A Simkl-only month outside its declared coverage window renders
        # this explicit state rather than a blank calendar. `switch_url` is
        # the query string to append to THIS page's own URL to preview the
        # other source without saving anything.
        "coverage_gap": month_view.coverage_gap,
        "switch_url": month_view.switch_url,
        "generated": datetime.now().strftime("%H:%M"),
        # THE ADD-TO-LIBRARY BUTTONS' STATE, drawn onto every card — see
        # `_library`.
        "library": _library(user, settings),
        # WHICH NETWORKS HAVE A LOGO, asked once here rather than once per
        # card by the browser — see `_logo_networks`.
        "logo_networks": logo_networks,
        # WHAT EACH CARD'S PICTURE IS DRAWN AS — see `_card_pictures`.
        "card_pictures": card_pictures,
        # THE LINE UNDER EACH DRAWN CARD, from the title store — `_season_lines`.
        "season_lines": season_lines,
        # WHERE A CARD'S COMPARE CONTROL ASKS FOR IT DRAWN WHOLE — see `_card_url`.
        "card_expand": partial(_card_url, endpoint.key, year, month,
                               source=request.query_params.get("source"), new=new_token,
                               page=page_token),
        # How many cards the shell is actually turning into HTML, for the render
        # span the caller opens around it.
        "inline_cards": sum(len(group["items"]) for group in month_view.grouped
                            if group["inline"]),
    }


@guard.get("/calendar", AuthLevel.CALENDAR_APPROVED)
async def calendar_page(request: Request):
    """The calendar SHELL: the header, the stats bar, the jump-to strip, the
    modals — and the first few days of cards inline. Every day after those is
    announced as a placeholder that fetches itself from /calendar/day when the
    viewer reaches it, so the browser has a usable page long before a whole month
    of cards exists, and a day nobody scrolls to is never built at all."""
    settings = await load_settings()
    user = await auth.current_user(request)
    prefs = await auth.get_user_prefs(user.user_id)
    month = await _month_context(request, user, settings, prefs)
    endpoint, tz = month["endpoint"], month["tz"]
    context = {
        **month,
        "endpoints": endpoint_choices(),
        # The toolbar's source control. Built from the query string, applying to
        # this view alone, and storing nothing — see _source_choices. Empty when
        # fewer than two services could fill this calendar, and the template
        # draws nothing at all rather than an inert control.
        "source_choices": _source_choices(
            endpoint, request.query_params.get("source"), settings),
        "viewer_timezone_groups": build_timezone_options(tz.key),
        "month_label": _calendar.month_name[month["month"]],
        "nav": route_params.adjacent_months(month["year"], month["month"]),
        # is_admin, calendar_available, ranker_available, version, build
        # for the shared header.
        **chrome.page_context(user),
        # The same two conditions the tracker's own access level enforces, asked
        # here so the easter egg knows whether it has anywhere to send this
        # person. Resolved from the session rather than probed over HTTP: an
        # endpoint answering "may I?" is itself a disclosure that there is
        # something to be allowed into. Note this gates the REVEAL, not the menu
        # item — see _nav.html.
        "distrakt_available": bool(user and user.distrakt_approved and user.has_tracker_identity),
    }
    # Jinja renders eagerly when the response is built, so this span is the cost of
    # turning the shell's cards into HTML — bounded by the inline day count rather
    # than growing with the whole month, and drawn off the event loop
    # (templating.drawn).
    with span("calendar.render", cards=month["inline_cards"]):
        return await templating.drawn(request, "index.html", context)


_YMD = re.compile(r"\d{4}-\d{2}-\d{2}")


def _month_date(value, year: int, month: int) -> date | None:
    """A YYYY-MM-DD query parameter, accepted ONLY if it is exactly that shape and
    falls inside {year, month}. Anything else is None, and the caller refuses the
    request: this value reaches date arithmetic and a cache read, so it is checked
    against the month being viewed rather than merely parsed."""
    # Matched before parsing rather than left to fromisoformat, which also accepts
    # ISO week dates ("2026-W28-1") — a second spelling of the same day is one more
    # shape of input reaching a cache key for no benefit.
    if not isinstance(value, str) or not _YMD.fullmatch(value):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    if (parsed.year, parsed.month) != (year, month):
        return None
    return parsed


async def _logo_networks(settings, items) -> dict[str, logos.Logo]:
    """The badge each of these cards' networks has, {name: Logo} — a network absent
    from the answer is drawn as the 📡 with its name.

    ONE QUESTION ANSWERED PER RESPONSE INSTEAD OF ONE REQUEST PER CARD. A network
    badge is its logo where there is one and the fallback where there is not, and
    the calendar used to settle that by pointing every badge at a logo route and
    handling the 404 in an `onerror`. Measured on a real All Episodes September: 99
    requests per load, every one of them a 404, all competing with the day blocks
    and season lines for the browser's six connections — to learn something one
    table read answers.

    THE NETWORKS NOT YET RESOLVED ARE RESOLVED BEHIND THIS RESPONSE
    (`logos.for_page`), so a new network's logo appears on the next load rather
    than delaying this one.
    """
    roster = {(item.network, item.ids.get("tmdb")) for item in items if item.network}
    with span("calendar.logos", networks=len(roster)):
        return await logos.for_page(settings, roster)


async def _card_pictures(user, settings) -> metadata_pictures.CardPictures:
    """What this viewer's cards draw for a picture: the card's own, with this
    app's report address behind it, so one that will not load is replaced at once
    and its title healed (app/metadata/pictures.py) — in the viewer's own order,
    the one every surface draws pictures in (posters.order_for). Every route that
    draws a viewer's own cards hands this to the card template; the share page
    does not, and keeps the static fallback chain."""
    with span("calendar.card_pictures"):
        order = posters.order_for(
            (await source_prefs.load(user.user_id)).source_order(list(Source)))
    return metadata_pictures.CardPictures(settings, order)


async def _season_lines(settings, items) -> dict[str, dict]:
    """The line under each of these cards — how many episodes its season has,
    what aired last, what airs next — {airing key: line}, decided from the title
    store as the cards are drawn (app/metadata/panel.py's `season_lines`, by
    detail_source's season rule).

    DRAWN WITH THE CARD, NOT ASKED FOR BY IT. Each card used to fetch its own
    line as it scrolled into view: a request per card, a scrolled month's worth
    of them, and each a service's season lookup — MEASURED at 4-13 s apiece
    beside a month read on a copy of dev — so the line popped in late or not at
    all. A season the store has no description of from the service that would
    answer draws no line yet, and is queued behind the page (refresh.viewed,
    naming that one service), so the next drawing has it."""
    wanted, keys = [], []
    for item in items:
        title_key = str(getattr(item, "card", "") or "").rpartition("|")[0]
        if title_key and item.season is not None and str(item.media) == str(Media.SHOW):
            wanted.append(metadata_panel.SeasonWanted(title_key, str(item.media),
                                                      dict(item.ids or {}), int(item.season)))
            keys.append(item.airing_key)
    if not wanted:
        return {}
    today = clock.today()
    with span("calendar.season_lines", seasons=len(wanted)):
        lines = await db.run(lambda conn: metadata_panel.season_lines(conn, settings, wanted,
                                                                      today=today))
        metadata_refresh.viewed(
            settings, [metadata_refresh.Wanted(asked.media, asked.ids, asked.season,
                                               source=str(found.owed.source))
                       for asked, found in zip(wanted, lines) if found.owed is not None],
            budget=metadata_refresh.MONTH_BUDGET)
    return {key: found.line for key, found in zip(keys, lines) if found.line}


def _library(user, settings) -> integrations_routes.LibraryView | None:
    """The add-to-library buttons' state for this viewer, or None, and None means
    no buttons at all rather than buttons that would be refused.

    ADMIN ONLY because Sonarr/Radarr/Seerr writes land in the operator's own shared
    libraries and Seerr's requests all carry one app-wide API key. ONE FUNCTION for
    that rule, because the shell, a day that arrives late and the details panel
    all draw these buttons, and three copies of "who gets them" would be three
    places for somebody else to start seeing them."""
    return integrations_routes.LibraryView(settings) if user and user.is_admin else None


# THE MONTH A PAGE DREW, FILED FOR ITS MARKS. A mark redraws the title's cards
# and restates the counts and chips a mark moves, which are about the WHOLE
# month: worked out by reading the month again, a mark took 1.5 s where its
# title's own rows take a few milliseconds. So the page files what it drew —
# every card's day, its title, and every spelling a mark can name it by
# (state.item_spellings) — under a token its mark buttons carry, and a mark
# recounts from that. A REFERENCE, like the is-new token: resolved as the account
# making the request, so a token from somebody else's page reads nothing, and a
# token that names nothing (a restart, an old tab) reads the month as before.
#
# IN MEMORY AND BOUNDED, because what it saves is a read and losing it costs one:
# the last `_PAGES_MAX` pages, none older than `_PAGE_SECONDS` — pruned whenever
# the store is touched, not only when a page files — AND NEVER MORE THAN
# `_FILED_CARDS_MAX` CARDS IN ALL, because a page's size is the month's: one page
# of an unfiltered All Episodes month files ~18,000 cards, and 256 such pages
# held 3.4 GB in a process that runs for weeks (MEASURED on a copy of dev). The
# oldest pages go first; a page bigger than the whole bound is not filed, and its
# marks read the month as a page with no token does.
#
# AND EACH PAGE FILES LITTLE PER CARD: a month's cards are mostly a few hundred
# titles' episodes, which spell their marks the same way, so equal spellings —
# and equal days, mark keys and title keys — are one object for the whole page
# (`_file_month`, which has the measurements).
_PAGES_MAX = 256
_PAGE_SECONDS = 2 * 60 * 60
_FILED_CARDS_MAX = 200_000


class _FiledCard(NamedTuple):
    air_date: str
    mark_key: str
    title_key: str
    spellings: frozenset


class _FiledMonth(NamedTuple):
    endpoint: str
    year: int
    month: int
    cards: tuple
    at: float
    # When the store's rows were last known to draw exactly these cards — the
    # filing, or a month-changed check that read the month again and found it
    # the same (`calendar_changed`).
    checked: float
    # THE TITLES THIS PAGE HAS ASKED TO COMPARE (title-store keys), added by
    # `calendar_card`: every card of such a title is drawn compared wherever this
    # page draws it next — a late day, a big day's rest, a mark's redraw — or a
    # day scrolled to after the press would bring the title's cards back bare.
    # One set per page, never more than its titles; it goes with the page.
    compared: set

    def drawn(self) -> list[tuple[str, str]]:
        """(day, mark key) of every card, in the order the page drew them."""
        return [(card.air_date, card.mark_key) for card in self.cards]


_pages: OrderedDict = OrderedDict()


def _prune_pages(moment: float, *, room: int = 0) -> None:
    """Let go of every filed page past `_PAGE_SECONDS`, then of the oldest until
    `room` more cards fit under `_FILED_CARDS_MAX` and one more page under
    `_PAGES_MAX`. Pages are filed in time order, so the oldest is always first."""
    while _pages and moment - next(iter(_pages.values())).at > _PAGE_SECONDS:
        _pages.popitem(last=False)
    if not room:
        return
    held = sum(len(filed.cards) for filed in _pages.values())
    while _pages and (len(_pages) >= _PAGES_MAX or held + room > _FILED_CARDS_MAX):
        _key, gone = _pages.popitem(last=False)
        held -= len(gone.cards)


def _file_month(user_id: int, endpoint_key: str, year: int, month: int,
                grouped: list[dict]) -> str:
    """File the month a page drew (`grouped`, its keys-only cards) and return
    the token naming it — or no token, for a page larger than the whole store."""
    return _file_cards(user_id, endpoint_key, year, month, _filed_cards(grouped))


def _filed_cards(grouped: list[dict]) -> tuple:
    """What `_file_month` files of a page's cards — pure, so a page spells it on
    a worker thread (a mark's every spelling, for every card: 0.33 s for an
    unfiltered month on the event loop beside a restart's refills, MEASURED).

    EQUAL VALUES ARE ONE OBJECT FOR THE PAGE (`shared`): every card of a title
    spells its marks alike, so the page holds each distinct spelling set, day and
    key once and a card refers to them. MEASURED on a copy of dev, user 1's
    October All Episodes: 0.8 -> 0.2 MB a page with their filters (1,334 cards),
    13.4 -> 3.8 MB with them paused (18,490 cards, 3,383 spelling sets for 3,339
    titles) — so the whole store tops out near 40 MB at `_FILED_CARDS_MAX`."""
    shared: dict = {}
    return tuple(_FiledCard(shared.setdefault(group["date"], group["date"]),
                            shared.setdefault(item.mark_key, item.mark_key),
                            shared.setdefault(item.title_key, item.title_key),
                            shared.setdefault(spelled := calendar_state.item_spellings(item),
                                              spelled))
                 for group in grouped for item in group["items"])


def _file_cards(user_id: int, endpoint_key: str, year: int, month: int, cards: tuple) -> str:
    """File `cards` (`_filed_cards`) as a page's month, here on the event loop,
    which is the one place `_pages` is touched."""
    moment = time.monotonic()
    if len(cards) > _FILED_CARDS_MAX:
        return ""
    _prune_pages(moment, room=max(len(cards), 1))
    token = secrets.token_urlsafe(9)
    _pages[(user_id, token)] = _FiledMonth(endpoint_key, year, month, cards, moment, moment,
                                           set())
    return token


def _filed_month(user_id: int, token: str, endpoint_key: str, year: int,
                 month: int) -> _FiledMonth | None:
    """The month `token` filed for this account, when it is this month."""
    _prune_pages(time.monotonic())
    filed = _pages.get((user_id, token)) if token else None
    if filed is None or (filed.endpoint, filed.year, filed.month) != (endpoint_key, year, month):
        return None
    return filed


# HOW LONG THE SHELL'S IS-NEW ANSWER OUTLIVES THE LOAD THAT MADE IT. It is read
# by the days of ONE page as the reader scrolls through them, so its life is a
# page's life and not a session's: half an hour is far past the longest anybody
# spends scrolling a month, and short enough that an abandoned tab's answer is
# gone rather than sitting in the store indefinitely.
_NEW_MARKS_TTL_SECONDS = 30 * 60
# IN PROCESS AND BOUNDED, like the filed month below: the answer is read back
# only by this process's own late days, so writing it to the database bought
# nothing a page uses — and cost one: it waited its turn in the writer queue
# before the shell could draw, 3.2 s behind a restart's refills (MEASURED, a
# filter save on a harness copy). The last `_NEW_LOADS_MAX` loads' answers, none
# older than `_NEW_MARKS_TTL_SECONDS`, never more than `_NEW_KEYS_MAX` keys in
# all — a month's answer is at most its titles, a few thousand with filters off.
_NEW_LOADS_MAX = 256
_NEW_KEYS_MAX = 200_000
# (account, calendar, year, month, token) -> (filed at, the new mark keys). THE
# ACCOUNT IS IN THE KEY, not only the token, so a token guessed or copied from
# somebody else's page reads nothing — it names which titles were new to ONE
# account, and the day route looks it up as the account making the request.
# The month and calendar are in it for the ordinary reason: one reader can have
# two tabs open on two months.
_new_answers: OrderedDict = OrderedDict()


def _prune_new_answers(moment: float, *, room: int = 0) -> None:
    """Let go of every answer past `_NEW_MARKS_TTL_SECONDS`, then of the oldest
    until `room` more keys fit under `_NEW_KEYS_MAX` and one more answer under
    `_NEW_LOADS_MAX`. Answers are filed in time order, so the oldest is first."""
    while _new_answers and moment - next(iter(_new_answers.values()))[0] > _NEW_MARKS_TTL_SECONDS:
        _new_answers.popitem(last=False)
    if not room:
        return
    held = sum(len(keys) for _at, keys in _new_answers.values())
    while _new_answers and (len(_new_answers) >= _NEW_LOADS_MAX or held + room > _NEW_KEYS_MAX):
        _key, (_at, gone) = _new_answers.popitem(last=False)
        held -= len(gone)


def _remember_new_marks(user_id: int, endpoint_key: str, year: int,
                        month: int, new_ids: set[str]) -> str:
    """File this load's is-new answer and return the token naming it.

    THE ANSWER IS THE SERVER'S, SO THE SERVER KEEPS IT. A day fetched after the
    page has painted cannot work out what was new: the shell's diff has already
    committed this load as the next baseline, so re-reading it would see its own
    commit and conclude nothing is new. The answer used to ride on each
    placeholder's own request, one `new=` parameter per key — a payload in a GET,
    bounded and shape-checked because it was written back into the page by a retry
    button. A token is a REFERENCE: the day route resolves it against this
    account's own cache entry, and the only thing an edited address can do with it
    is name an entry that is not there.

    NO ANSWER IS NOT WORTH A KEY. A month with nothing new on it — much the
    commonest case, since every load commits the baseline the next one is diffed
    against — files nothing and hands back no token, and so does an answer
    bigger than the whole store.
    """
    if not new_ids or len(new_ids) > _NEW_KEYS_MAX:
        return ""
    moment = time.monotonic()
    _prune_new_answers(moment, room=len(new_ids))
    token = secrets.token_urlsafe(9)
    _new_answers[(user_id, endpoint_key, year, month, token)] = (moment, frozenset(new_ids))
    return token


def _new_marks(user_id: int, endpoint_key: str, year: int, month: int,
               token: str) -> frozenset[str]:
    """The is-new keys a day may mark, read back from what the shell filed.

    A TOKEN THAT NAMES NOTHING MEANS NO MARKS, and that is honest rather than
    wrong: it is what a late day did before the answer was carried at all. The
    entry expires with the page it belongs to, and a reader who leaves a month
    open for an afternoon gets a day with no ✨ on it rather than a day claiming
    something is new that stopped being new hours ago.
    """
    if not token:
        return frozenset()
    _prune_new_answers(time.monotonic())
    filed = _new_answers.get((user_id, endpoint_key, year, month, token))
    return filed[1] if filed is not None else frozenset()


def _page_token(request: Request) -> str:
    """The page token a request carries (`_file_month`), when it is one."""
    token = request.query_params.get("page") or ""
    return token if _TOKEN.fullmatch(token) else ""


_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,32}")


def _month_url(endpoint_key: str, year: int, month: int, *, source: str | None = None) -> str:
    """The month's own page — what the month-changed sentence reloads."""
    url = f"/calendar?year={year}&month={month}&endpoint={quote(endpoint_key)}"
    return url + (f"&source={quote(source)}" if source else "")


def _changed_url(endpoint_key: str, year: int, month: int, page: str, *,
                 source: str | None = None) -> str:
    """The month-changed check for the month `page` filed (`calendar_changed`),
    asking with the same source selection the page was drawn with."""
    url = (f"/calendar/changed?endpoint={quote(endpoint_key)}&year={year}&month={month}"
           f"&page={quote(page, safe='')}")
    return url + (f"&source={quote(source)}" if source else "")


def _day_url(endpoint_key: str, day: date, *, source: str | None = None,
             new: str = "", page: str = "") -> str:
    """The content request for one day. Built in one place because the shell's
    placeholder and the retry button on a day that failed must ask for exactly the
    same thing.

    `source` carries the shell's own `?source=` override forward, when it has
    one, so a day fetched after the fact reads from the same source selection
    the shell resolved the month with — the shell never puts one in a
    placeholder's URL for a viewer who never overrode anything, so the common
    case is unchanged.

    `new` is the token naming where this load's is-new answer is filed — see
    `_remember_new_marks`. One short opaque word, the same one on every
    placeholder in the page, and absent for a month with nothing new on it.
    `page` names the month the page drew, for the marks the day's cards carry
    (`_file_month`)."""
    url = (f"/calendar/day?endpoint={quote(endpoint_key)}"
          f"&year={day.year}&month={day.month}&date={day.isoformat()}")
    if source:
        url += f"&source={quote(source)}"
    if new:
        url += f"&new={quote(new, safe='')}"
    if page:
        url += f"&page={quote(page, safe='')}"
    return url


async def _first_page(endpoint, settings, views, *, tz, selection, specs,
                      anchor_at: int | None = None) -> tuple[int, ...]:
    """The places in a day (`views`, keys-only, in the day's order) of the
    cards its first page draws — every one for a day up to a page, and past it
    the day ranked (day_pages.first_page) once each card's completeness has been
    read: asked here alone, for the days that are paged, never by the month's
    read."""
    if len(views) <= day_pages.DAY_PAGE_CARDS:
        return day_pages.first_page(views, anchor_at)
    with span("calendar.first_page", cards=len(views)):
        views = await calendar_cache.ranked(endpoint, settings, views, tz=tz, prefs=selection,
                                            **specs)
        return day_pages.first_page(views, anchor_at)


def _rest_url(user_id: int, endpoint_key: str, day: date, views, drawn: tuple[int, ...], *,
              source: str | None = None, new: str = "", page: str = "") -> str:
    """The address a big day's "show the rest" control asks (`calendar_day_rest`):
    one signed token (app/calendar/day_pages.py) naming this account, the
    calendar and day, which of its cards were drawn (their places in `views`,
    the day's every card in its order), the digest of the day those places
    were counted in, and the same references a late day carries."""
    return "/calendar/day/rest?t=" + day_pages.token(day_pages.Rest(
        user_id, endpoint_key, day, tuple(drawn), day_pages.cards_digest(views),
        source or "", new or "", page or "", db.now()))


def _card_url(endpoint_key: str, year: int, month: int, item, *, source: str | None = None,
              new: str = "", page: str = "") -> str:
    """The address a card's one compare control fetches the card drawn whole
    from (`calendar_card`). REFERENCES ONLY: which calendar and month, the card's
    own row in the title store (`Record.card`, its title's key and episode row)
    and its airing's digest, plus the same three references a late day carries —
    the source override, the is-new token and the page token — so the card comes
    back exactly as the page drew it, with every service's values beside."""
    url = (f"/calendar/fragments/card?endpoint={quote(endpoint_key)}&year={year}&month={month}"
           f"&card={quote(str(item.card or ''), safe='')}&airing={item.airing_key}")
    if source:
        url += f"&source={quote(source)}"
    if new:
        url += f"&new={quote(new, safe='')}"
    if page:
        url += f"&page={quote(page, safe='')}"
    return url


@guard.get("/calendar/search", AuthLevel.CALENDAR_APPROVED)
async def search_the_calendar(request: Request):
    """Where a title is on this viewer's calendar, and where it should be if it
    is not on it yet.

    TWO ANSWERS, TWO PROMISES, AND THE ROUTE KEEPS THEM APART — see
    app/calendar/search.py, which is where the whole argument lives. The stored
    half is confirmed by the real read path so a jump lands on a card that is
    actually there; the catalogue half lists TITLES, as every box does, and a
    title's season picker (`calendar_search_seasons`) is where its months are.

    `live=1` IS THE ONLY THING THAT SPENDS A REQUEST, and the client sends it on
    Enter or the button rather than on every keystroke. Typing therefore costs an
    index read and nothing else, which is what makes it safe to run as somebody
    types.

    A FRAGMENT, NOT A PAGE. It renders the same results partial the shell embeds,
    so the typing path and a full submit produce identical markup.

    SETTINGS IS THIS VIEWER'S OWN, not the instance-wide one — which services
    the catalogue half may add is whom the viewer has linked
    (providers.for_search), and an instance-wide Settings carries nobody's
    token. auth/viewer.py builds it.

    WHICH CATALOGUE SEARCH, BY REFERENCE: `also` and `pages`
    (title_search.SearchRef), sent by the box's own widening controls. A name
    the viewer may not add is refused in the results, never searched as
    something else.
    """
    user = await auth.current_user(request)
    settings = await viewer.settings_for_user(user.user_id)
    query = (request.query_params.get("q") or "").strip()
    live = request.query_params.get("live") in ("1", "true", "yes")
    everywhere = request.query_params.get("all") in ("1", "true", "yes")
    endpoint = get_endpoint(request.query_params.get("endpoint"))
    prefs = await auth.get_user_prefs(user.user_id)
    tz = _resolve_viewer_tz(user, settings)
    source_selection = await _viewer_source_selection(request, user)
    marks = await calendar_state.not_watching_ids(user.user_id)

    # THE CALENDAR THE VIEWER IS STANDING ON, unless they ask for all of them.
    # A search is nearly always about the page in front of somebody — "when is
    # this on" asked of the premieres calendar means the premieres calendar —
    # and the five endpoints are five different questions, so answering all of
    # them by default buries the one that was asked. It is also five times the
    # work: `shows` alone held 12,880 airings in one real month.
    scope = list(ENDPOINTS.values()) if everywhere else [endpoint]

    found = await calendar_search.stored(
        query, settings=settings, prefs=prefs, tz=tz,
        source_selection=source_selection, marks=marks, endpoints=scope)
    catalogue = calendar_search.Results()
    ref = title_search.SearchRef.named(request.query_params)
    refused = ""
    if live and query:
        try:
            # THE CALENDAR'S OWN MEDIUM, both only across every calendar — so
            # the box answers one page of titles like every other box.
            catalogue = await calendar_search.catalogue(
                query, settings=settings, ref=ref,
                media=((Media.SHOW, Media.MOVIE) if everywhere else (Media(endpoint.media),)))
        except SourceUnavailable as exc:
            # The stored half already has an answer worth drawing; a catalogue
            # that could not be reached is a missing addition to it, not a failed
            # search.
            logger.warning("Catalogue search failed: %s", exc)
        except UnknownSearchService as exc:
            refused = str(exc)

    return templates.TemplateResponse(request, "_search_results.html", {
        "request": request, "query": query, "live": live,
        "airings": found.airings, "found": catalogue.found,
        "controls": catalogue.controls, "refused": refused, "search_ref": ref.fields(),
        "truncated": found.truncated, "failed": sorted(str(s) for s in catalogue.failed),
        "everywhere": everywhere, "endpoint": endpoint,
        "not_watching": set(), "new_ids": set(), "can_filter": False,
        "settings": settings, "is_admin": bool(user and user.is_admin),
    })


@guard.get("/calendar/day", AuthLevel.CALENDAR_APPROVED)
async def calendar_day(request: Request):
    """ONE day's block — the content half of the calendar, rendered through the
    same day-block and card partials the shell uses, so a day that arrives this
    way is byte-identical to one the shell rendered inline.

    Only that day is assembled: the covering window(s) are read and only their
    entries are normalized, so a month the viewer never scrolls through is never
    built. A viewer-local day can straddle two UTC windows, which assemble_range
    already accounts for.

    Everything that decides WHAT this viewer may see comes from their session: the
    per-user filters and their not-watching marks are read here, never taken from
    the query, so this cannot be asked for someone else's view or for an
    unfiltered day. The query only says WHICH day of WHICH calendar, and both are
    validated before they reach a cache key.

    is-new is NOT COMPUTED HERE, BUT IT IS DRAWN HERE. The diff and its baseline
    commit are a whole-month decision the shell already made and wrote; re-reading
    the baseline from a fragment would see the shell's own commit and conclude
    nothing is new. So the shell files its answer and puts the TOKEN naming it on
    the day's own request (`_day_url`'s `new`); this reads the answer back as the
    account making the request and marks the cards from it. A token naming nothing
    — expired, or invented — marks nothing, which is what a late day did before
    the answer was carried at all."""
    settings = await load_settings()
    user = await auth.current_user(request)
    prefs = await auth.get_user_prefs(user.user_id)
    today = clock.today()
    year = route_params.valid_year(request.query_params.get("year"), today.year)
    month = route_params.valid_month(request.query_params.get("month"), today.month)
    endpoint = _requested_endpoint(request, prefs, settings)
    day = _month_date(request.query_params.get("date"), year, month)
    if day is None:
        return JSONResponse({"ok": False, "error": "Invalid date"}, status_code=400)
    if not settings.calendar_source_configured:
        return JSONResponse({"ok": False, "error": "Not configured"}, status_code=400)
    try:
        context, group, meta = await _draw_day(
            request, user, settings, prefs, endpoint, year, month, day,
            source=request.query_params.get("source"), new=request.query_params.get("new") or "",
            page=_page_token(request))
    except _DayFailed as failed:
        # The shell is already on screen with the month's real numbers, so one day
        # failing is a gap in the month, not a broken page. It replaces itself with
        # a block that says so and offers to try again, rather than sitting there
        # as a placeholder that looks like it is still loading.
        return templates.TemplateResponse(
            request, "_day_fragment.html", {**failed.context, "group": None,
                                            "error": failed.message})
    return await templating.drawn(
        request, "_day_fragment.html",
        # A day with nothing on it groups to nothing; the fragment then renders
        # empty and the placeholder it replaces simply disappears, which is what an
        # empty day should look like.
        {**context, "group": group, "error": None, "partial": meta["partial"]},
    )


class _DayFailed(Exception):
    """A day that could not be read, with what its error block is drawn from."""

    def __init__(self, context: dict, message: str):
        super().__init__(message)
        self.context, self.message = context, message


async def _draw_day(request: Request, user, settings, prefs, endpoint, year: int, month: int,
                    day: date, *, source: str | None, new: str, page: str,
                    rest: day_pages.Rest | None = None
                    ) -> tuple[dict, dict | None, dict]:
    """ONE DAY READ AND DRAWN for a viewer — what a late day draws (`rest`
    None: its first page, app/calendar/day_pages.py) and what a big day's "show
    the rest" control draws (every card but the places `rest.drawn` names,
    which its page drew). (context, the day's group or None for a day holding
    nothing, the read's numbers); raises _DayFailed.

    THE DAY IS READ WHOLE AND DRAWN IN PART: its chip, and whether it is still
    the day the shell counted (`month_changed`), are about every card on it,
    which a page of it cannot answer; only the cards drawn are worked out in
    full (calendar_cache.present). A press is also checked against the day its
    places were counted in (`rest.counted`), which outlives the filed month.

    Everything that decides WHAT this viewer may see comes from their session:
    the per-user filters and their not-watching marks are read here, never taken
    from the request, so this cannot be asked for someone else's view or for an
    unfiltered day."""
    # Same source selection the shell resolved for this month — see _day_url:
    # the placeholder it built for this day already carries the same `source`
    # override, so this read asks the same source(s) the shell's own numbers
    # for the month were computed from.
    source_selection = await _viewer_source_selection(request, user, endpoint.media,
                                                      source=source or "")
    specs = vocab.active_specs(prefs, endpoint.media, honour_pause=True)
    tz = _resolve_viewer_tz(user, settings)
    not_watching = await calendar_state.not_watching_ids(user.user_id)
    context = {
        "request": request, "not_watching": not_watching,
        # WHICH MONTH THIS DAY IS ON, for the watch toggle on each of its cards:
        # a mark's answer is every card for that title on the month, so the
        # button has to say which month it is asking about (_card.html).
        "month": month, "year": year, "endpoint": endpoint,
        # Same as the shell's — a day that arrives late offers the same badges,
        # carrying the same stored answers (vocab.BadgeModes).
        "can_filter": True,
        "badge_modes": vocab.BadgeModes(prefs),
        # THE SHELL'S IS-NEW ANSWER, for the cards on this day. The diff and its
        # baseline commit are a whole-month decision the shell already made and
        # wrote; this reads the answer it filed back as the account making the
        # request (`_new_marks`), and a token naming nothing marks nothing.
        "new_ids": _new_marks(user.user_id, endpoint.key, year, month, new),
        # And the month it filed, which a mark on one of these cards recounts.
        "page_token": page,
        "settings": settings, "is_admin": bool(user and user.is_admin),
        # And the same add-to-library buttons, in the state they are in.
        "library": _library(user, settings),
        "card_pictures": await _card_pictures(user, settings),
        "card_expand": partial(_card_url, endpoint.key, year, month,
                               source=source, new=new, page=page),
        "date": day.isoformat(), "label": calendar_cache.day_label(day),
        # The retry asks for exactly what the placeholder did, token included —
        # which is the whole of what a retry now has to carry forward.
        "retry_url": _day_url(endpoint.key, day, source=source, new=new),
        "partial": False,
        # Replaced below once this day's items are known; the error path renders
        # no cards, so an empty set is the right answer for it.
        "logo_networks": {},
    }
    try:
        with span("calendar.day", endpoint=endpoint.key, day=day.isoformat()) as sp:
            grouped, meta = await calendar_cache.assemble_range(
                endpoint, settings, tz=tz, start_date=day, end_date=day, **specs,
                not_watching_ids=not_watching, prefs=source_selection, drawn=False)
            sp.set(items=meta["total"])
    except TraktError as exc:
        raise _DayFailed(context, str(exc)) from exc
    views = grouped[0]["items"] if grouped else []
    # The expanded marks for THIS day's items, from the same assembler the
    # shell used — a day fetched late must decide "is this marked" by exactly
    # the rule the shell's own blocks were drawn with.
    context["not_watching"] = meta["not_watching_keys"]
    # NOTHING LAYS THIS DAY OUT: it arrives with its cards, and how wide it is
    # and whether hide mode empties it are the stylesheet's questions about
    # those cards (style.css's `--cols`), asked the moment it lands and asked
    # again every time a mark changes the answer.
    # Its chip in the jump-to strip is still the server's, drawn by the rule
    # the shell's came from, so a day that arrives collapsed stops being a
    # destination there.
    if views:
        context["chip"] = _day_chip(day, views, meta["not_watching_keys"],
                                    prefs["hide_not_watching"])
    # WHAT THE SHELL COUNTED FOR THIS DAY, against what the day holds now. A
    # refill can land between the two (_month_changed.html has the case), and
    # the day draws what the store holds — the only thing it can draw — so
    # where they differ it is the page's numbers that went stale, and the day
    # says so for the whole page.
    filed = _filed_month(user.user_id, page, endpoint.key, year, month)
    if filed is not None:
        counted = sorted(key for on, key in filed.drawn() if on == day.isoformat())
        context["month_changed"] = counted != sorted(view.mark_key for view in views)
        context["month_url"] = _month_url(endpoint.key, year, month, source=source)
        # The titles this page has compared draw compared here too.
        context["compared"] = frozenset(filed.compared)
    if rest is None:
        places = await _first_page(endpoint, settings, views, tz=tz,
                                   selection=source_selection, specs=specs)
    else:
        # THE PLACES ARE PLACES IN THE DAY THE PAGE COUNTED. Where the day now
        # holds other cards, or the same in another order, they name other cards
        # than the page drew: what follows draws its best reading of them, and
        # the page says the month changed — whether or not its filed month is
        # still here to say so (day_pages.py says why the token carries it).
        if day_pages.cards_digest(views) != rest.counted:
            context["month_changed"] = True
            context["month_url"] = _month_url(endpoint.key, year, month, source=source)
        before = set(rest.drawn)
        places = tuple(at for at in range(len(views)) if at not in before)
    items = await calendar_cache.present(endpoint, settings, [views[at] for at in places],
                                         tz=tz, prefs=source_selection, **specs)
    context["logo_networks"] = await _logo_networks(settings, items)
    context["season_lines"] = await _season_lines(settings, items)
    if not grouped:
        return context, None, meta
    group = {**grouped[0], "items": items}
    if rest is None and len(places) < len(views):
        group["more"] = {"count": len(views) - len(places),
                         "url": _rest_url(user.user_id, endpoint.key, day, views, places,
                                          source=source, new=new, page=page)}
    return context, group, meta


@guard.get("/calendar/day/rest", AuthLevel.CALENDAR_APPROVED)
async def calendar_day_rest(request: Request):
    """THE REST OF A BIG DAY — every card its page did not draw, in the day's
    order — for the control the day drew in their place (app/calendar/day_pages.py
    says why a day is drawn in pages, and which cards a page draws first). The
    answer replaces the control: the cards land in the
    day's own grid, its chip is redrawn out of band, and where the day no longer
    holds what the shell counted, the page says so (`_draw_day`).

    EVERYTHING IT ACTS ON IS IN ONE SIGNED TOKEN, read as the account making the
    request: a token another account's page drew, an edited one, or one past its
    life answers with a sentence and a link to reload, in the control's place."""
    user = await auth.current_user(request)
    rest = day_pages.read(request.query_params.get("t") or "", user_id=user.user_id,
                          now=db.now())
    endpoint = ENDPOINTS.get(rest.endpoint) if rest is not None else None
    if (rest is None or endpoint is None
            or not all(_TOKEN.fullmatch(token) for token in (rest.new, rest.page) if token)):
        return templates.TemplateResponse(request, "_day_rest.html",
                                          {"request": request, "refused": True})
    settings = await load_settings()
    prefs = await auth.get_user_prefs(user.user_id)
    day = rest.day
    try:
        context, group, _meta = await _draw_day(
            request, user, settings, prefs, endpoint, day.year, day.month, day,
            source=rest.source or None, new=rest.new, page=rest.page, rest=rest)
    except _DayFailed as failed:
        return templates.TemplateResponse(request, "_day_rest.html", {
            **failed.context, "refused": False, "error": failed.message, "group": None})
    return await templating.drawn(request, "_day_rest.html", {
        **context, "refused": False, "error": None, "group": group})


# What a compare control's `card` and `airing` may be: a title-store key and an
# episode row, joined by the last "|", and an airing's sixteen hex digits
# (Item.airing_key). Bounded: they reach a database read and nothing else.
_CARD_REF = re.compile(r"[^\s|]{3,200}\|[^\s|]{1,120}")
_AIRING = re.compile(r"[0-9a-f]{16}")


@guard.get("/calendar/fragments/card", AuthLevel.CALENDAR_APPROVED)
async def calendar_card(request: Request):
    """A TITLE'S CARDS DRAWN WHOLE — every service's value beside the winner, the
    flips and the pairs of chips — for the compare control a card whose services
    disagree carries (_card.html says why a card is drawn without them). The
    answer replaces the card that asked, and every other card of its title on
    the month that has something to compare is sent out of band
    (_compared_cards.html) — comparing a show compares it everywhere the page
    holds it, as a mark marks it everywhere. And the page FILES the title as
    compared (`_FiledMonth.compared`), so a day it draws later draws the title's
    cards compared too.

    THE CARDS ARE READ AS A MARK READS ITS TITLE: its title's own rows, every
    listing of them whole (calendar/query.py's `titles`), placed and judged for
    this viewer — their filters, their source selection, their order. A card the
    address names that this read does not draw any more (a refill moved it, a
    description filtered it) answers 204 and the page is left as it is; the
    month-changed sentence is what says the page went stale.

    WHAT THE CARDS ARE WEARING IS THE PAGE'S: whether one is marked, from this
    viewer's marks now; whether it is new, from the shell's filed answer (the
    `new` token, `_new_marks`); its mark button recounts the page's filed month
    (`page`)."""
    settings = await load_settings()
    user = await auth.current_user(request)
    prefs = await auth.get_user_prefs(user.user_id)
    today = clock.today()
    year = route_params.valid_year(request.query_params.get("year"), today.year)
    month = route_params.valid_month(request.query_params.get("month"), today.month)
    endpoint = _requested_endpoint(request, prefs, settings)
    card = request.query_params.get("card") or ""
    airing = request.query_params.get("airing") or ""
    if not _CARD_REF.fullmatch(card) or not _AIRING.fullmatch(airing):
        return JSONResponse({"ok": False, "error": "Invalid card"}, status_code=400)
    title_key, _bar, _unit = card.rpartition("|")
    tz = _resolve_viewer_tz(user, settings)
    selection = await _viewer_source_selection(request, user, endpoint.media)
    viewer = calendar_query.Viewer(
        endpoint, settings, selection, tz,
        vocab.complete_specs(vocab.active_specs(prefs, endpoint.media, honour_pause=True)))
    first = date(year, month, 1)
    last = date(year, month, _calendar.monthrange(year, month)[1])
    placed = await calendar_query.titles(viewer, {title_key})
    views = sorted((view for view in placed.views
                    if first <= date.fromisoformat(view.air_date) <= last),
                   key=lambda view: (view.air_date, view.air_ts))
    items = await calendar_query.present(viewer, views)
    found = next((item for item in items if item.airing_key == airing), None)
    if found is None:
        return Response(status_code=204)
    # THE TITLE'S OTHER CARDS, where drawing them whole changes anything: one
    # with nothing to compare draws the same either way.
    others = [item for item in items if item is not found
              and (item.alternatives or item.air_choices)]
    page = _page_token(request)
    filed = _filed_month(user.user_id, page, endpoint.key, year, month)
    if filed is not None:
        filed.compared.add(title_key)
    not_watching = await calendar_state.not_watching_ids(user.user_id)
    drawn = [found, *others]
    return await templating.drawn(request, "_compared_cards.html", {
        "request": request, "item": found, "others": others, "expanded": True,
        "not_watching": {item.mark_key for item in drawn
                         if calendar_state.marked(not_watching, item)},
        "new_ids": _new_marks(user.user_id, endpoint.key, year, month,
                              request.query_params.get("new") or ""),
        "can_filter": True, "badge_modes": vocab.BadgeModes(prefs),
        "card_pictures": await _card_pictures(user, settings),
        "settings": settings, "is_admin": bool(user and user.is_admin),
        "library": _library(user, settings),
        "logo_networks": await _logo_networks(settings, drawn),
        "season_lines": await _season_lines(settings, drawn),
        "month": month, "year": year, "endpoint": endpoint,
        "page_token": page,
    })


@guard.get("/calendar/changed", AuthLevel.CALENDAR_APPROVED)
async def calendar_changed(request: Request):
    """Whether the month a page drew is still the month the store holds — what
    the page asks once a minute (_month_changed.html says why it asks).

    CHEAP UNTIL SOMETHING CHANGED: a store notes the windows whose rows it
    rewrote (entries.changed_since), and a month none of whose windows has been
    rewritten since the page last knew it answers 204 with nothing read. Only
    then is the month read again — keys and days only, asking nobody, the read
    the shell made — and compared card for card with what the page filed, so a
    refill that changed rows this viewer does not see (another viewer's genre,
    a description's words) raises nothing.

    The page's filed month is the account's own (`_filed_month`): a token from
    somebody else's page, or one that has expired, names nothing, and the answer
    is the quiet element, which stops the asking."""
    user = await auth.current_user(request)
    settings = await load_settings()
    prefs = await auth.get_user_prefs(user.user_id)
    today = clock.today()
    year = route_params.valid_year(request.query_params.get("year"), today.year)
    month = route_params.valid_month(request.query_params.get("month"), today.month)
    endpoint = _requested_endpoint(request, prefs, settings)
    token = _page_token(request)
    filed = _filed_month(user.user_id, token, endpoint.key, year, month)
    if filed is None:
        return templates.TemplateResponse(request, "_month_changed.html", {"request": request})
    first = date(year, month, 1)
    after = date(year, month, _calendar.monthrange(year, month)[1]) + timedelta(days=1)
    # A day either side: a viewer's local month reaches into the UTC day beyond
    # each of its ends.
    if not calendar_entries.changed_since(endpoint.key, first - timedelta(days=1),
                                          after + timedelta(days=1), filed.checked):
        return Response(status_code=204)
    checked = time.monotonic()
    try:
        grouped, _meta = await calendar_cache.assemble_range(
            endpoint, settings, tz=_resolve_viewer_tz(user, settings),
            start_date=first, end_date=after - timedelta(days=1),
            **vocab.active_specs(prefs, endpoint.media, honour_pause=True),
            not_watching_ids=await calendar_state.not_watching_ids(user.user_id),
            prefs=await _viewer_source_selection(request, user, endpoint.media),
            drawn=False, allow_fetch=False)
    except TraktError:
        # Nothing could be read to compare with; ask again next time.
        return Response(status_code=204)
    if [(group["date"], view.mark_key) for group in grouped
            for view in group["items"]] == filed.drawn():
        _pages[(user.user_id, token)] = filed._replace(checked=checked)
        return Response(status_code=204)
    return templates.TemplateResponse(request, "_month_changed.html", {
        "request": request, "month_changed": True,
        "month_url": _month_url(endpoint.key, year, month,
                                source=request.query_params.get("source"))})


async def _searched_title(params, settings):
    """The catalogue result a picker or a jump names — by the query, the
    medium, the search's own reference and its place in that answer — re-read
    from the stored search, or None. The medium is one the box searched.

    `params` is whichever carries the reference: the picker's query string, or
    the jump's posted body, which names the result the same way."""
    try:
        media = Media(params.get("media") or "show")
    except ValueError:
        return None, Media.SHOW
    hit = await title_search.resolve_hit(settings, media, str(params.get("q") or ""),
                                         params.get("i"), title_search.SearchRef.named(params))
    return hit, media


@guard.get("/calendar/fragments/search-seasons", AuthLevel.CALENDAR_APPROVED)
async def calendar_search_seasons(request: Request):
    """A catalogue result's season picker — the app's one season checklist
    (_season_checklist.html), asked for when the result's row is pressed, never
    with the search. Its choices are calendar/search.py's `picker`: the seasons
    the leading service dates, those the viewer's filters hide refused with the
    reason, those the calendar already draws linking to their card, and pressing
    any other season is the jump (one press per season — _search_seasons.html).

    EVERY OUTCOME IS DRAWN, at 200, as a sentence where the list would be: a
    non-200 is never swapped, and the slot would stay as it was."""
    user = await auth.current_user(request)
    settings = await viewer.settings_for_user(user.user_id)
    return await _season_picker(request, user, settings, request.query_params)


async def _season_picker(request: Request, user, settings, params, *,
                         note: str = "") -> Response:
    """One result's season picker, drawn from `params` — the result's reference
    and the calendar, as the row's GET names them and the jump's body carries
    them — with `note` under it."""
    hit, media = await _searched_title(params, settings)
    context = {"request": request, "options": [], "note": note, "title": "",
               "media": str(media),
               "endpoint": route_params.last_value(params.get("endpoint")) or "",
               "ref": {name: route_params.last_value(params.get(name)) for name in
                       ("q", "media", "i", "also", "pages") if params.get(name)}}
    if hit is None:
        context["note"] = "That search has expired — search for it again."
    else:
        try:
            chosen = await calendar_search.picker(
                settings, hit, media, prefs=await auth.get_user_prefs(user.user_id),
                tz=_resolve_viewer_tz(user, settings),
                source_selection=await _viewer_source_selection(request, user))
        except SourceUnavailable as exc:
            logger.info("calendar picker: %s could not be described (%s)", hit.title, exc)
            chosen = calendar_search.Picker([], [])
            context["note"] = "Couldn't look this title up just now — try again in a moment."
        context["options"] = chosen.options
        context["title"] = hit.title
        if not chosen.options and not context["note"]:
            context["note"] = ("No service here can date this film." if media is Media.MOVIE
                               else "No season of this show has a date yet.")
    return templates.TemplateResponse(request, "_search_seasons.html", context)


@guard.post("/calendar/jump", AuthLevel.CALENDAR_APPROVED)
async def jump_to_a_searched_title(request: Request):
    """Follow a catalogue result's picker: write the airings its ticked seasons
    name (a film: its release), then send the reader to the first one's month.

    A POST, BECAUSE IT WRITES. It was a GET, which put a write to the calendar
    every viewer shares behind an address — one a prefetch, a crawler or a
    reload could follow — and outside the request-shape guard that every other
    write in this app stands behind. The checklist posts itself with json-enc,
    so the body is the form's own fields and nothing else.

    ANSWERED WITH `HX-Redirect`, a navigation of the whole window, so the
    address bar ends up on the calendar itself, Back returns to wherever the
    reader was rather than replaying a write, and a reload of the month is an
    ordinary month load. NOT `HX-Location`: the vendored htmx follows that with
    a fetch and never reads the `#jump-target` fragment off the path it was
    given, so the page arrived at the top of the month instead of on the card.
    A whole-window navigation keeps the fragment, and the browser scrolls to the
    card the route shipped inline (`_month_context`'s anchor) on its own. 204
    rather than an empty 200, as everywhere this app answers with a navigation:
    htmx acts on the header before it decides anything about swapping.

    IT WRITES WHAT WAS TICKED AND NOTHING ELSE. The search offers everything that
    matched — sixteen rows for a franchise — and writing all of them would turn
    one act of curiosity into sixteen decisions about a calendar everybody on
    this instance shares. The picker is the act that names them.

    THE BODY NAMES A RESULT BY REFERENCE, AND NOTHING ABOUT THE TITLE IS
    BELIEVED. The result is re-read from the stored search; its title, dates,
    network, poster and ids come back from the services, and each airing is
    written by a service that lists the calendar (calendar/search.py's `jump`) —
    so this request cannot be hand-made into a calendar row of somebody's
    choosing.

    A WRITE THAT COULD NOT HAPPEN STILL NAVIGATES. The month is worth opening
    either way; a result the store no longer holds opens the calendar the reader
    was on.

    A CARD THE READER'S FILTERS HIDE DOES NOT. Who lists a season's card is known
    only once it is written and its week filled, and a card one service lists
    is hidden from a reader who hides those (calendar/search.py's `jump`) — so
    the answer is the picker again, in place, at 200, the season now refused
    with the reason and a sentence saying why nothing opened.
    """
    user = await auth.current_user(request)
    settings = await viewer.settings_for_user(user.user_id)
    data = await authz.json_body(request)
    endpoint = get_endpoint(route_params.last_value(data.get("endpoint")))
    fallback = f"/calendar?endpoint={quote(endpoint.key, safe='')}"
    hit, media = await _searched_title(data, settings)
    if hit is None:
        return Response(status_code=204, headers={"HX-Redirect": fallback})
    # Each ticked choice, as a number — or None for the one choice that is not a
    # season (a film's release, a show's premiere when no season list answered).
    seasons: list = []
    for value in season_choices.ticked(data):
        try:
            seasons.append(int(value) if value else None)
        except ValueError:
            continue
    try:
        # LANDED WHERE THIS VIEWER'S CALENDAR DRAWS IT, so the jump reads the
        # card under their own filters and sources (calendar/search.py's `jump`).
        landing = await calendar_search.jump(
            settings, hit, media, seasons, tz=_resolve_viewer_tz(user, settings),
            now=db.now(), prefs=await auth.get_user_prefs(user.user_id),
            source_selection=await _viewer_source_selection(request, user))
    except SourceUnavailable as exc:
        logger.info("calendar jump: %s could not be described (%s)", hit.title, exc)
        landing = calendar_search.Landing("")
    if landing.hidden:
        what = "that film" if media is Media.MOVIE else "that season"
        return await _season_picker(
            request, user, settings, data,
            note=f"Your filters hide {what} on this calendar, so there is no card to go to.")
    return Response(status_code=204, headers={"HX-Redirect": landing.url or fallback})


def _library_answer(request: Request, *, marks=(), message: str = "",
                    ok: bool = True) -> Response:
    """What an add answers with: every button on the page for that title, redrawn,
    and a line saying what happened.

    ONE RESPONSE REACHES EVERY COPY OF A BUTTON, and that is what takes the whole
    of the page's add script away. A title can air on a dozen days of a month and
    its panel carries a button of its own, so an add has always had to mark
    buttons the response was not aimed at. htmx's out-of-band swap is addressed by
    SELECTOR rather than by id — `outerHTML:.arr-btn[data-library-id='555']` — so
    one redrawn button in the answer replaces every button on the page for that
    title in that library, wherever they were drawn and whenever they arrived.
    Measured on this app's own vendored htmx before any of this was written.

    THE SELECTOR MUST CONTAIN NO SPACE. htmx splits an out-of-band value at the
    first colon into a swap style and a selector, and only when the value has no
    space in it — one with a space is read as a swap style with modifiers
    instead, and the swap silently becomes an ordinary one. So the attribute
    selector is written tight.

    THE TOAST RIDES THE SAME ANSWER, appended to the shell's `#toastHost` the way
    the rankings board's own flash does, so nothing has to compose a sentence in
    the browser from a JSON refusal.
    """
    return templates.TemplateResponse(request, "_library_answer.html", {
        "request": request, "marks": marks, "message": message, "ok": ok})


def _marks_for(library, target: str, titles) -> list[dict]:
    """One redraw per title added, for `_library_answer` — the buttons for that
    service alone, since an add to Sonarr says nothing about Seerr."""
    out = []
    for key, media, ids in titles:
        buttons = [b for b in library.buttons(media, ids) if b.kind == target]
        if buttons:
            out.append({"key": key, "buttons": buttons})
    return out


@guard.post("/calendar/library/add", AuthLevel.ADMIN)
async def add_to_library(request: Request):
    """Add ONE title to Sonarr, Radarr or Seerr — what a card's own button posts.

    IT NAMES THE CARD AND NOT THE TITLE'S IDS. The body is `{key, target}`: the
    shared identity the card already carries and which service to add to. The ids
    are read back off the rows this instance drew that card from
    (`metadata.group_identity`), so a page-supplied id can never reach a write into
    the operator's own library — the rule the rankings board already follows for
    the same reason, and the one that makes an edited attribute worth nothing.

    IT ANSWERS MARKUP, not JSON: the buttons redrawn and a toast, both out of band
    — see `_library_answer`."""
    data = await authz.json_body(request)
    settings = await load_settings()
    target = str(data.get("target") or "")
    if target not in integrations_routes.LIBRARY_ID_KEYS:
        return _library_answer(request, message="Unknown service.", ok=False)
    if not integrations_routes.configured(target, settings):
        return _library_answer(
            request, ok=False,
            message=f"{integrations_routes.LIBRARY_NAMES[target]} isn't configured.")
    held = await metadata.group_identity(str(data.get("key") or ""))
    if held is None:
        return _library_answer(request, message="This calendar no longer holds that title.",
                               ok=False)
    media, ids, title = held
    key = str(data.get("key"))
    result = await integrations_routes.add_title(settings, target, media, ids, title)
    # THE BUTTONS ARE DRAWN AFTER THE ADD, so a successful one comes back marked
    # in-library without anything here restating what "added" looks like: the add
    # remembers the id and LibraryView reads the same memory.
    return _library_answer(
        request, ok=bool(result.get("ok")),
        message=result.get("message") or result.get("error") or "Could not add",
        marks=_marks_for(integrations_routes.LibraryView(settings), target,
                         [(key, media, ids)]))


def _add_all_answer(request: Request, endpoint, *, confirm: str = "",
                    message: str = "", ok: bool = True, marks=()) -> Response:
    """Every answer Add all gives, drawn through one partial.

    IT ALWAYS REDRAWS THE CONTROL, because the answer REPLACES the element that
    was pressed: either with the confirmation, or with the button back where it
    was. One renderer for both means there is no state in which the page is left
    holding neither, which is what a refusal answered as a bare sentence would
    have done."""
    return templates.TemplateResponse(request, "_add_all.html", {
        "request": request, "endpoint": endpoint, "confirm": confirm,
        "message": message, "ok": ok, "marks": marks,
        # The page's own query string, so the month this acts on is the month
        # being looked at — the button, the confirmation and the commit all name
        # it the same way.
        "query": f"?{request.url.query}" if request.url.query else "",
    })


@guard.get("/calendar/fragments/add-all", AuthLevel.ADMIN)
async def add_all_fragment(request: Request):
    """The Add all button, drawn again — what Cancel asks for.

    A READ THAT CHANGES NOTHING, so it is a GET like every other fragment here.
    Cancelling could not be markup alone: the confirmation replaced the button, so
    putting the button back means drawing it, and the one place it is drawn is
    this partial."""
    settings = await load_settings()
    prefs = await auth.get_user_prefs((await auth.current_user(request)).user_id)
    return _add_all_answer(request, _requested_endpoint(request, prefs, settings))


@guard.post("/calendar/library/add-month", AuthLevel.ADMIN)
async def add_month_to_library(request: Request):
    """The calendar's Add all: every title this month shows and this viewer is
    watching, added to Sonarr (a TV calendar) or Radarr (a film one).

    THE MONTH, NOT THE PAGE. Days fetch themselves as they are scrolled to, so the
    cards on screen are an accident of how far somebody has scrolled; the button
    says "this month" and this is what makes that true. The month is read by the
    page's own rules from the page's own query string — its year, month, calendar
    and `?source=` — through the same assembly, so this viewer's filters apply and
    not-watching titles are left out, exactly as they are on screen.

    ONE ADD PER TITLE: a show airing on a dozen days is one Sonarr series. A title
    already held, or carrying no id that service matches on, is skipped rather
    than sent to be refused.

    IT IS ASKED TWICE, AND BOTH ANSWERS ARE MARKUP. The first press counts and
    adds nothing, and is answered with a confirmation the server DREW — the
    sentence and the button that commits, in place of the Add all button. The
    second press carries `{"commit": true}`, does the adds, and is answered with
    the control back plus one redrawn button per title added and a line saying
    what happened (`_library_answer`). Neither step needs the page to compose a
    sentence or to know what an added button looks like.

    NEITHER STEP COMMITS THE IS-NEW BASELINE: that is the page load's decision
    alone (`assemble_month`), and a button press is not a visit."""
    data = await authz.json_body(request)
    settings = await load_settings()
    user = await auth.current_user(request)
    prefs = await auth.get_user_prefs(user.user_id)
    today = clock.today()
    year = route_params.valid_year(request.query_params.get("year"), today.year)
    month = route_params.valid_month(request.query_params.get("month"), today.month)
    endpoint = _requested_endpoint(request, prefs, settings)
    target = "radarr" if endpoint.media == Media.MOVIE else "sonarr"
    service = integrations_routes.LIBRARY_NAMES[target]
    # A REFUSAL PUTS THE CONTROL BACK, because the answer replaces the button that
    # was pressed: left as a bare sentence the button would be gone and there
    # would be nothing to press again once the service came back.
    def refuse(message: str) -> Response:
        return _add_all_answer(request, endpoint, message=message, ok=False)

    if not integrations_routes.configured(target, settings):
        return refuse(f"{service} isn't configured.")
    if not integrations_routes.INTEGRATION_HEALTH[target].get("reachable"):
        return refuse(f"{service} can't be reached right now.")

    not_watching = await calendar_state.not_watching_ids(user.user_id)
    try:
        grouped, meta = await calendar_cache.assemble_range(
            endpoint, settings, tz=_resolve_viewer_tz(user, settings),
            start_date=date(year, month, 1),
            end_date=date(year, month, _calendar.monthrange(year, month)[1]),
            **vocab.active_specs(prefs, endpoint.media, honour_pause=True),
            not_watching_ids=not_watching,
            prefs=await _viewer_source_selection(request, user, endpoint.media),
        )
    except TraktError as exc:
        return refuse(str(exc))

    library = integrations_routes.LibraryView(settings)
    # KEYED ON THE LIBRARY ID rather than on the card's key, because ONE ADD PER
    # TITLE means one add per thing the service will store: a show airing on a
    # dozen days is one Sonarr series.
    wanted: dict[str, tuple] = {}
    held = 0
    for item in (item for group in grouped for item in group["items"]):
        if item.mark_key in meta["not_watching_keys"]:
            continue
        for button in library.buttons(item.media, item.ids):
            if button.kind != target or not button.library_id:
                continue
            if button.in_library:
                held += 1
            else:
                wanted.setdefault(button.library_id,
                                  (item.mark_key, item.media, item.ids, item.title))
    already = f" {held} already there." if held else ""

    if not data.get("commit"):
        if not wanted:
            return refuse(f"Nothing to add — every watching title this month is already "
                          f"in {service} or has no id {service} can use.")
        return _add_all_answer(
            request, endpoint,
            confirm=f"Add {len(wanted)} watching title{'' if len(wanted) == 1 else 's'} "
                    f"from this month to {service}?{already}")

    # Three at a time, as the page's own button-by-button add always was: these
    # are writes into a service this app does not control and cannot hurry.
    gate = asyncio.Semaphore(3)

    async def add(library_id: str, key, media, ids, title) -> tuple[tuple, dict]:
        async with gate:
            return ((key, media, ids),
                    await integrations_routes.add_title(settings, target, media, ids, title))

    results = await asyncio.gather(*(add(library_id, *rest)
                                     for library_id, rest in wanted.items()))
    added = [title for title, result in results if result.get("ok")]
    failed = len(results) - len(added)
    return _add_all_answer(
        request, endpoint, ok=not failed or bool(added),
        message=(f"Added {len(added)} to {service}."
                 + (f" {failed} could not be added." if failed else "") + already),
        # THE MARKS ARE READ AFTER THE ADDS, from a LibraryView built now: every
        # successful add remembered its id, so the buttons come back marked
        # without this restating what "added" looks like.
        marks=_marks_for(integrations_routes.LibraryView(settings), target, added))


@guard.get("/calendar/fragments/details", AuthLevel.CALENDAR_APPROVED)
async def details_fragment(request: Request):
    """The details panel's contents for one card."""
    return await _details_view(request, episodes_only=False)


@guard.get("/calendar/fragments/details/season", AuthLevel.CALENDAR_APPROVED)
async def details_season_fragment(request: Request):
    """One season's episode rows for a card's panel — what a season tab fetches.

    THE SAME QUESTION AS THE PANEL, ASKED ABOUT A DIFFERENT SEASON, so it is the
    same body with a different amount of it drawn: resolve the ids, choose who
    answers, describe that season, read this viewer's own record of it. A route
    of its own rather than a mode flag on the one above keeps the address honest
    about what comes back — and the panel's tab strip is built by putting
    `/season` on the end of whatever address the panel itself was asked at
    (app/details_panel.py's `season_tabs`), so the two cannot drift apart in what
    a request has to carry.
    """
    return await _details_view(request, episodes_only=True)


async def _details_view(request: Request, *, episodes_only: bool) -> Response:
    """The details panel for one card, or one season of its episode rows.

    A VIEW, NOT AN API. It answers with the panel itself — templates/_details.html,
    the one this app has — so the calendar, the tracker and the public share page
    show the same fields without three renderers being kept in step. This used to
    answer JSON that a JavaScript builder turned into markup, and the two other
    builders beside it had drifted twice over.

    THE CALLER HANDS OVER IDS, NOT A SERVICE. The query carries one parameter per
    id namespace the card was drawn with — `trakt=`, `simkl=` — and
    detail_source.choose picks who to ask. That keeps "which service answers" on
    the side that can see whether a service's credentials are filled in, and it
    is why this is a branch on ONE route rather than a second route per source: a
    Simkl-only title asks the same question at the same level about the same
    thing, and a second route would be a second gate, a second refusal shape and
    a second place the client decides who to ask.

    THE NAME, THE PICTURE AND THE DESCRIPTION COME FROM THE CARD, not from the
    answer: those three are what this viewer's own field order picked, and
    the card's own radio group can flip any of them after it was rendered, so
    a panel drawn from the answer alone would open on words the reader was not
    just looking at.

    THE REQUEST NAMES A SERVICE FOR EACH, NOT THE VALUE. `?title=simkl` is read
    back out of the row this card was drawn from (`title_rows.stored_values`), which
    is one indexed lookup on the `key` the card already sends, and it means
    nothing a caller WROTE is rendered into a response served from the owner's
    origin — the rule share_routes._Described has always held the public panel to,
    now holding on the signed-in one as well. A parameter absent, naming a service
    with no row for this title, or naming nothing this app has registered leaves
    the field unanswered, and the panel draws the describing service's own, which
    is what it drew before any of this existed.

    Catalogue credentials only, for the same reason as the season line: everything this
    returns — overview, cast, the episode list — is public and shared, and
    "catalogue" is a question per SOURCE rather than Trakt's alone. THE WATCHED
    TICKS ARE NOT PART OF THAT and are fetched from nowhere: they are read out of
    the signed-in viewer's own stored plays (watch_plays), which costs no call, no
    token and no id translation.
    """
    user = await auth.current_user(request)
    params = request.query_params
    settings = await load_settings()
    media = params.get("media", "show")
    season = route_params.season(params.get("season"))
    asked = detail_source.ids_from_query(params)
    chosen = detail_source.choose(settings, asked)
    if chosen is None:
        return details_panel.gap(request, "Nothing here can describe this item.")
    try:
        # NO SOURCE REACHABLE MEANS DRAW WHAT IS ALREADY HELD, which `describe`
        # decides: reading the store back needs no credential and makes no
        # request, and refusing instead threw away a description this instance
        # had already fetched once. None is the genuinely empty case. A season
        # the chosen service has no episodes of is answered by the next service
        # that does (detail_source.for_season). A whole panel also pools every
        # service's videos; a season tab draws none, so it asks for none.
        describe = (metadata_panel.describe_season if episodes_only
                    else metadata_panel.describe_panel)
        chosen, details = await describe(settings, chosen, asked, media, season)
    except SourceUnavailable:
        # The shared degradation contract rather than one service's error type:
        # this route can be answered by either of two sources and catching only
        # Trakt's would let Simkl's escape as a 500. A failure is something the
        # server DRAWS — a non-200 is not swapped (see boost.js's noSwap), so a
        # status code here would leave the panel on its loading line for ever.
        # The service's own words are logged rather than shown: a rate-limit
        # message from an upstream is not something the reader can act on, and
        # this is the sentence the panel has always shown for a failed lookup.
        logger.warning("Detail lookup failed for %s", chosen.source, exc_info=True)
        return details_panel.gap(request, "⚠️ Could not load details for this item.")
    if details is None:
        return details_panel.gap(request, "Nothing here can describe this item.")
    # THE IDS AND THE NAMES THE CARD CARRIED, plus whatever the answer added.
    # A Trakt-described title's payload carries no Simkl id, so building links
    # from `details` alone would offer one button for a card that legitimately has
    # two. A name only decides how a link is SPELLED, so it is read separately
    # from the ids and never reaches the who-answers decision.
    #
    # ONE MAP FOR THE BUTTONS AND THE TICKS, which is the rule the tracker's own
    # panel states: a service with a working tick has a working button, and two
    # maps would let the same panel spell the same service's address two ways.
    # AND EVERY ID THE TITLE STORE KNOWS beneath it (identity.every_id), found by
    # the card's own title key: a service a lookup by shared id found the title
    # at has a page for it, though neither the card nor the describing service
    # named that id. A hand-edited key spells the caller's own buttons and
    # nobody else's, as it reads the caller's own ticks.
    ids = await title_identity.every_id(media, {
        **asked, **detail_source.names_from_query(params), **(details.get("ids") or {})},
        key=str(params.get("key") or ""))
    # A PANEL OPENED IS A TITLE VIEWED: every service's description of it, and
    # of the season on screen, that is past its clock is re-read behind the
    # reader (app/metadata/refresh.py).
    metadata_refresh.viewed(
        settings, [metadata_refresh.Wanted(media, ids, season)],
        budget=metadata_refresh.PANEL_BUDGET)
    progress = await _viewer_progress(request, media, params.get("key"), season, ids)
    if episodes_only:
        return details_panel.season_pane(request, details, media=media,
                                         season=season, progress=progress)
    # WHAT THE CARD IS SHOWING, read back from the row it was drawn from — one
    # lookup for all three, and the only thing the request itself supplied is a
    # service's name per field. See the docstring, and `title_rows.stored_values`.
    shown = await title_rows.stored_values(
        params.get("key", ""),
        {name: params.get(name, "") for name in title_rows.SHOWN_FIELDS})
    # `stored_values` reads the STORED column, which is the source's own raw
    # address (the calendar cache holds every source's records unfiltered and
    # unproxied — see app/calendar/cache.py; proxying is `render()`'s job, done
    # when a Record becomes a card's Item, and this route bypasses render() to
    # read the row directly). This is a second place that hands a picture to a
    # browser, so it proxies here too, through the same function render() uses.
    # And reported like the card's own, when it will not load
    # (app/metadata/pictures.py).
    poster = ((await _card_pictures(user, settings)).picture(
        media, ids, params.get("key", ""), params.get("poster", ""), shown.get("poster", ""))
        or proxied_image(shown.get("poster", "")) or "")
    return details_panel.panel(
        request, details, media=media, season=season,
        title=shown.get("title", ""), poster=poster,
        overview=shown.get("overview", ""),
        links=detail_source.outbound_links(ids, media),
        progress=progress,
        actions=await _library_actions(request, settings, media, params),
        # NO COUNT FROM THE CARD: its season is a tab of its own
        # (details_panel.panel), and the earlier ones are the describing
        # service's count. A season's number is not how many came before it —
        # Simkl numbers a daily show's seasons by year, and a card of season
        # 2026 counted to 2,026 tabs.
        # WHAT A TAB CARRIES, NAMED. The id parameters come from `details_url`'s
        # own walk over `Source`, so a third service registers once rather than
        # being added here too; `key` rides beside them because the ticks are
        # addressed by it. Nothing else does — a parameter this route does not
        # read has no business being rendered back into the page.
        carry=details_query_names() + ("key",),
        # THIS VIEWER'S OWN SETTINGS, NOT THE INSTANCE-WIDE ONE ABOVE. Everything
        # else in this route deliberately reads the public/shared `settings` —
        # see the route's own docstring — but deciding whether to ask Simkl
        # about a card its calendar is missing is the one question here that is
        # NOT public any more: Simkl's v2 search and /redirect require this
        # viewer's own token (providers.for_shared_id_lookup's docstring), so an
        # instance-wide object would silently never ask, for anybody.
        follow_up=await _completion_follow_up(
            await viewer.settings_for_user(user.user_id), params, season))


async def _completion_follow_up(settings, params, season: int | None) -> str:
    """The request the panel fires once it is open to ask the service this card's
    calendar is missing about it, as markup — or "" when there is nothing worth
    asking (calendar/search.py's other_service_to_ask decides, from what this
    instance holds rather than from the request).

    The card's calendar and month arrive as references on its own details address
    (_card.html); the month only says which cards the answer redraws."""
    endpoint_key = str(params.get("endpoint") or "")
    key = str(params.get("key") or "")
    if not await calendar_search.other_service_to_ask(
            settings, endpoint_key=endpoint_key, title_key=key, season=season):
        return ""
    today = clock.today()
    query = urlencode({
        "endpoint": endpoint_key,
        "year": route_params.valid_year(params.get("year"), today.year),
        "month": route_params.valid_month(params.get("month"), today.month)})
    return Markup(templates.get_template("_details_follow_up.html").render(
        query=query, key=key, season=season, airing=_airing_ref(params.get("airing")),
        day=_day_ref(params.get("day"))))


# What Item.airing_key looks like (a blake2s digest, 8 bytes as hex). It is only
# ever a reference the page was drawn with, and it goes into a selector, so
# nothing else is let through.
_AIRING_REF = re.compile(r"[0-9a-f]{16}")


def _airing_ref(value) -> str:
    text = str(value or "")
    return text if _AIRING_REF.fullmatch(text) else ""


def _day_ref(value) -> str:
    """A card's drawn day as the page drew it (YYYY-MM-DD), or "". It goes into
    a selector too (`#day-…`), so only a real date is let through."""
    try:
        return date.fromisoformat(str(value or "")).isoformat()
    except ValueError:
        return ""


async def _library_actions(request: Request, settings, media: str, params) -> str:
    """The panel header's add-to-library buttons for this card, as markup, or ""
    for anybody but an administrator (see `_library`) and for a title no
    configured service would take.

    FROM THE CARD'S OWN IDS, which its details address carries for an
    administrator (_card.html), rather than from the describing service's answer:
    the card's buttons behind the panel were drawn from those ids, and a button
    here marked from a different answer could disagree with them about the same
    title. The panel delivers what this returns out-of-band into its header.

    THE IDS DECIDE WHAT A BUTTON SAYS AND THE KEY IS WHAT IT POSTS. The ids
    answer "is this title in that library"; the add itself names the card and
    lets the route read the ids back, so what reaches the template is the key."""
    library = _library(await auth.current_user(request), settings)
    if library is None:
        return ""
    buttons = library.buttons(
        media, {"tvdb": params.get("tvdb", ""), "tmdb": params.get("tmdb", "")})
    if not buttons:
        return ""
    return Markup(templates.get_template("_library_actions.html").render(
        buttons=buttons, key=params.get("key", "")))


async def _viewer_progress(request: Request, media: str, key: str | None,
                           season: int | None, ids: dict):
    """This viewer's own watched episodes for the card's season — or, for a
    film, its plays (`episode_progress.for_film`) — or None.

    THE CALENDAR OPTS IN AND THE TEMPLATE DRAWS WHAT IT IS GIVEN, which is why
    this is a read in a route rather than anything the panel knows about. The
    tracker files a person's watched episodes under the SHARED identity waterfall
    (app/providers/base.py's MATCH_SOURCES), which is exactly what a calendar card
    resolves to and carries as its `key` — so this is a plain per-user database
    read: no provider call, no token, no id translation.

    A SEASON WITH NOTHING RECORDED STILL DRAWS ITS TICKS, hollow, and that is a
    correction to what this first shipped as. The reasoning then was that a
    calendar card is only something on television, so hollow ticks would claim a
    knowledge of the viewer's watching that the calendar does not have. What that
    missed is what a tick IS: it is the link to that episode at that service, and
    withholding it withheld the one control on the row that works whether or not
    anything has been recorded. An unticked box saying "not recorded, and here is
    where to go about it" is the honest reading, and it is the same one the
    tracker's own panel has always taken.

    AN ACCOUNT THAT SYNCS NOTHING GETS THEM TOO, which is the second half of the
    same correction. The worry was that a tick names a service the viewer does not
    use; the answer is that it does not claim they use it — it links to the
    episode's page at that service, which is a useful place to go whether or not
    anybody has an account there. Nothing about a tick is a statement about the
    reader.

    A HAND-EDITED `key` READS THE CALLER'S OWN ROWS AND NOBODY ELSE'S — the read
    is scoped to the session's user id, so the worst it can do is show somebody
    their own viewing of a different title, which the tracker shows them anyway.

    `ids` IS THE SAME MAP THE OUTBOUND BUTTONS ARE BUILT FROM, so a tick and a
    button for the same service on the same panel are spelled the same way — the
    rule the tracker's own panel already states. Where the card carries no id for
    a service, the progress rows fill it in: each one records the id the service
    that wrote it knows the title by.

    The import is function-local because the tracker reads the calendar back, and
    naming it at module level would close that loop at import time; see
    tests/kernel/test_layering.py, where the edge is declared DEFERRED for exactly
    that reason.
    """
    if not key:
        return None
    try:
        item_key = parse_item_key(key)
    except ValueError:
        return None
    # THE KEY'S MEDIUM MUST BE THE ONE THE PANEL DRAWS (`media`): the template
    # draws a film's plays or a season's ticks by `media`, and a hand-spelled
    # request pairing a film with a show's key is answered with neither.
    if str(item_key.media) != str(media) or (item_key.media != Media.MOVIE and season is None):
        return None
    user = await auth.current_user(request)
    if user is None:
        return None
    from ..distrakt import episode_progress
    # A FILM'S RECORD IS ITS PLAYS — "watched N times" and the days — and a
    # season's is its ticks with every play behind them: the viewer's own panel
    # draws both (the share page draws ticks alone).
    if item_key.media == Media.MOVIE:
        return await episode_progress.for_film(user.user_id, item_key, ids)
    return await episode_progress.for_season(user.user_id, item_key, season, ids, plays=True)


@guard.get("/api/state", AuthLevel.CALENDAR_APPROVED)
async def get_state(request: Request):
    user = await auth.current_user(request)
    today = clock.today()
    year = route_params.valid_year(request.query_params.get("year"), today.year)
    month = route_params.valid_month(request.query_params.get("month"), today.month)
    endpoint = get_endpoint(request.query_params.get("endpoint"))
    return JSONResponse(await calendar_state.load_state(user.user_id, endpoint.key, year, month))


# What a card's `data-id` (Item.mark_key) can hold: a media, an id namespace and
# an id, or a source and its own id. Nothing that could close a quoted selector.
_CARD_KEY = re.compile(r"[A-Za-z0-9._-]+(?::[A-Za-z0-9._-]+){1,2}")


async def _marked_answer(request: Request, user, endpoint, year: int, month: int,
                         item_id: str, *, drawn_as: str = "", drawn_on: str = "",
                         season: int | None = None) -> Response:
    """What a mark looks like on screen, drawn by the side that decided it.

    EVERY CARD FOR THIS TITLE ON THIS MONTH, plus the two counts a mark moves,
    all out of band (_marked_cards.html). The page used to work this out for
    itself: it wrote the class onto each card it was holding, moved the tiles by
    this show's own airing count taken from a per-show map shipped with the page,
    remembered the mark until its save landed so that a day arriving in the
    meantime could be corrected against it, and put everything back if the save
    failed. All of that was the browser keeping a second copy of what the server
    already knew, and the copy could only ever describe the days the page
    happened to be holding.

    IT IS THE SAME ASSEMBLY THE CARDS COME FROM, read AFTER the write, so the
    numbers in this answer and the cards in this answer cannot disagree.

    IT IS ALSO complete_card's ANSWER: a card's missing service answering is a
    write about the title, not a mark, and the cards it changes are the same ones.
    That answer passes `drawn_as` — the airing the page drew the card under, and
    its `season` — because the service that joined can bring the time, which is
    part of an airing's digest: MEASURED, Dexter: Original Sin's card was drawn as
    one airing and redrawn as another, so the answer addressed a card the page did
    not have and the page kept the Trakt-only card until a reload. The one card
    of that season is sent to replace the card as it was drawn — or, when the
    service that joined comes first in this viewer's order and dates the episode
    to another day (`drawn_on` is the day the page drew it on), to that day's
    grid, with the card on the old day taken off: one episode is one card, on
    the day the viewer's first service gives (calendar/cache.py's `placed`).

    A TITLE THAT IS NOT ON THIS MONTH ANSWERS WITH THE COUNTS ALONE. That is not
    an error: the mark is a statement about the show and it has been stored
    whatever month is on screen, and a page whose month does not draw the title
    has nothing to redraw.
    """
    settings = await load_settings()
    prefs = await auth.get_user_prefs(user.user_id)
    tz = _resolve_viewer_tz(user, settings)
    not_watching = await calendar_state.not_watching_ids(user.user_id)
    selection = await _viewer_source_selection(request, user, endpoint.media)
    specs = vocab.active_specs(prefs, endpoint.media, honour_pause=True)
    filed = _filed_month(user.user_id, _page_token(request), endpoint.key, year, month)
    if filed is not None:
        return await _marked_from_filed(
            request, user, settings, prefs, endpoint, year, month, item_id, filed,
            not_watching=not_watching, selection=selection, specs=specs, tz=tz,
            drawn_as=drawn_as, drawn_on=drawn_on, season=season)
    try:
        grouped, meta = await calendar_cache.assemble_range(
            endpoint, settings, tz=tz,
            start_date=date(year, month, 1),
            end_date=date(year, month, _calendar.monthrange(year, month)[1]),
            **specs, not_watching_ids=not_watching,
            prefs=selection, drawn=False,
            # `allow_fetch=False`, WHICH IS THE WHOLE DIFFERENCE BETWEEN THIS READ
            # AND THE PAGE'S. The page asked for this month and filled whatever it
            # had to; this is redrawing cards that are ALREADY ON SCREEN, so
            # whatever is stored is by definition what drew them. Letting a mark
            # fill a window would make pressing an eye spend a sequence of paced
            # upstream calls — for a month the reader is already looking at — the
            # first time a cached window aged out mid-session.
            allow_fetch=False,
        )
    except TraktError as exc:
        # The mark IS stored — that happened before this read. A month that
        # cannot be re-read leaves the page showing what it showed, which is one
        # card out of date until the next load rather than a lost mark.
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=200)

    # `not_watching_keys` rather than the raw stored ids, for the reason the page
    # render gives: a card asks about `mark_key`, which the assembler expands.
    marked = meta["not_watching_keys"]
    # THE CARDS THIS MARK COVERS, found by the mark rule itself rather than by
    # key equality. The key the page posted is the one it DREW; a Simkl title's
    # key can move under it when enrichment adds a tmdb id (state.key_spellings),
    # and matching on equality then found no card and redrew nothing — the button
    # did not flip until a reload.
    covers = {item_id}
    # ONLY THE TITLE'S CARDS ARE DRAWN — what the answer redraws.
    items = await calendar_cache.present(
        endpoint, settings, [view for group in grouped for view in group["items"]
                             if calendar_state.marked(covers, view)],
        tz=tz, prefs=selection, **specs)
    # A TITLE THIS READ NO LONGER DRAWS HAS ITS CARDS TAKEN OFF THE PAGE. The eye
    # was pressed on a card, so the title was on screen; if the month read now
    # draws none of it, something changed since the page was drawn — REPORTED:
    # a Simkl title's details landed a few minutes after the page did, named a
    # country this viewer filters out, and the mark redrew nothing while a reload
    # showed the title gone. The answer now says what the reload would. The key
    # goes into a selector, so only a key's own characters are let through.
    gone = item_id if not items and _CARD_KEY.fullmatch(item_id) else ""
    # AND THE CHIP FOR EVERY DAY THIS TITLE AIRS ON, because with hide mode on a
    # mark can empty a day outright and a chip offering to scroll somewhere blank
    # is the thing `_day_chip` exists to avoid. Only those days: a mark cannot
    # change a day the title does not air on, and the whole strip would be
    # thirty-one answers to a question about one or two of them. Drawn by the
    # same rule the shell's chips came from, which is why it is that function
    # being called rather than this one working the condition out again.
    days = {group["date"] for group in grouped
            if any(calendar_state.marked(covers, item) for item in group["items"])}
    chips = [_day_chip(date.fromisoformat(group["date"]), group["items"], marked,
                       prefs["hide_not_watching"])
             for group in grouped if group["date"] in days]
    return await _marked_cards(request, user, settings, prefs, endpoint, year, month,
                               items, chips, gone, marked,
                               {"watching": meta["watching"], "not_watching": meta["not_watching"]},
                               drawn_as=drawn_as, drawn_on=drawn_on, season=season)


async def _marked_from_filed(request: Request, user, settings, prefs, endpoint, year: int,
                             month: int, item_id: str, filed: _FiledMonth, *, not_watching,
                             selection, specs, tz, drawn_as: str, drawn_on: str,
                             season: int | None) -> Response:
    """`_marked_answer` for a page that filed the month it drew: the counts and
    chips recounted from what it filed, by the same mark rule, and the title's
    cards drawn from the title's own rows — A MARK REDRAWS BY ITS TITLE'S ROWS.
    The counts describe the month as the page drew it, which is the month the
    reader is looking at."""
    covers = {item_id}
    covered = [card for card in filed.cards if not card.spellings.isdisjoint(covers)]
    viewer = calendar_query.Viewer(endpoint, settings, selection, tz,
                                   vocab.complete_specs(specs))
    first = date(year, month, 1)
    last = date(year, month, _calendar.monthrange(year, month)[1])
    placed = await calendar_query.titles(viewer, {card.title_key for card in covered})
    views = sorted((view for view in placed.views
                    if first <= date.fromisoformat(view.air_date) <= last
                    and calendar_state.marked(covers, view)),
                   key=lambda view: (view.air_date, view.air_ts))
    items = await calendar_query.present(viewer, views)
    gone = item_id if not items and _CARD_KEY.fullmatch(item_id) else ""
    marked = {card.mark_key for card in filed.cards if not card.spellings.isdisjoint(not_watching)}
    days = sorted({card.air_date for card in covered})
    chips = [_day_chip(date.fromisoformat(day), [card for card in filed.cards
                                                 if card.air_date == day],
                       marked, prefs["hide_not_watching"]) for day in days]
    unwatched = sum(1 for card in filed.cards if card.mark_key in marked)
    return await _marked_cards(request, user, settings, prefs, endpoint, year, month,
                               items, chips, gone, marked,
                               {"watching": len(filed.cards) - unwatched,
                                "not_watching": unwatched},
                               drawn_as=drawn_as, drawn_on=drawn_on, season=season)


async def _marked_cards(request: Request, user, settings, prefs, endpoint, year: int,
                        month: int, items, chips, gone: str, marked, stats: dict, *,
                        drawn_as: str, drawn_on: str, season: int | None) -> Response:
    """The mark's answer drawn: the title's cards, the chips of its days and the
    two counts a mark moves, out of band (_marked_cards.html)."""
    logo_networks = await _logo_networks(settings, items)
    season_lines = await _season_lines(settings, items)
    filed = _filed_month(user.user_id, _page_token(request), endpoint.key, year, month)
    completed = [item for item in items if season is None or item.season == season]
    replaces: dict = {}
    moved = None
    if drawn_as and len(completed) == 1:
        if drawn_on and completed[0].air_date != drawn_on:
            moved = completed[0]
            items = [item for item in items if item is not moved]
        else:
            replaces = {completed[0].airing_key: drawn_as}
    return await templating.drawn(request, "_marked_cards.html", {
        "chips": chips, "gone": gone, "replaces": replaces,
        "moved": moved, "moved_from": drawn_as if moved is not None else "",
        "request": request, "items": items,
        "not_watching": marked, "new_ids": set(),
        "can_filter": True, "badge_modes": vocab.BadgeModes(prefs),
        "card_pictures": await _card_pictures(user, settings),
        # A redrawn card is drawn as the page draws it, its compare control
        # included; it carries no is-new mark (`new_ids` above), so neither does
        # what that control fetches.
        "card_expand": partial(_card_url, endpoint.key, year, month,
                               source=request.query_params.get("source"),
                               page=_page_token(request)),
        "settings": settings, "is_admin": bool(user and user.is_admin),
        "library": _library(user, settings),
        # WHICH NETWORKS HAVE A LOGO, asked once here rather than once per
        # card by the browser — see `_logo_networks`.
        "logo_networks": logo_networks,
        "season_lines": season_lines,
        # A title this page compared is redrawn compared.
        "compared": frozenset(filed.compared) if filed is not None else frozenset(),
        "month": month, "year": year, "endpoint": endpoint,
        # The redrawn cards' marks recount the same filed month.
        "page_token": _page_token(request),
        # THE ASSEMBLER'S OWN COUNTS, not a second tally of the same items: it
        # already translated this viewer's stored marks into mark keys, and
        # counting them again here would be a second answer to one question.
        "stats": stats,
    })


@guard.post("/api/calendar/complete-card", AuthLevel.CALENDAR_APPROVED)
async def complete_card(request: Request):
    """Ask the service a card's calendar is missing whether it lists the title,
    and if it does, answer with the title's cards redrawn — what the details
    panel's follow-up posts once the panel is open (_details_follow_up.html).

    THE REQUEST NAMES THE CARD, NOTHING ELSE. `key` and `season` in the body, the
    calendar and month in the address, and every other fact — whether only one
    service draws this season, which service is missing, the ids to ask by — is
    read back from what this instance holds (calendar/search.py). A write into
    the calendar every viewer shares is made only about a title it already holds.

    THE REDRAW IS THE EYE'S (_marked_answer): every card for this title on this
    month, out of band, from the same assembly the page came from. Nothing stored
    — the other service does not list it, could not be asked, or was asked this
    week — answers empty, and the page is left as it is.

    SETTINGS IS THIS VIEWER'S OWN. The service being asked may be Simkl, whose
    v2 search and /redirect require a user token (see
    providers.for_shared_id_lookup's docstring) — an instance-wide Settings
    object carries no such token at all (config.load_settings leaves any stored
    operator token out), which would make this ask silently never happen for
    anybody, linked or not — auth/viewer.py builds the viewer's own.
    """
    user = await auth.current_user(request)
    today = clock.today()
    year = route_params.valid_year(request.query_params.get("year"), today.year)
    month = route_params.valid_month(request.query_params.get("month"), today.month)
    endpoint = get_endpoint(request.query_params.get("endpoint"))
    payload = await authz.json_body(request)
    key = str(payload.get("key") or "")
    season = route_params.season(payload.get("season"))
    settings = await viewer.settings_for_user(user.user_id)
    source = await calendar_search.other_service_to_ask(
        settings, endpoint_key=endpoint.key, title_key=key, season=season)
    if not source:
        return Response(status_code=200)
    stored = await calendar_search.complete_from_other_service(
        settings, source=source, endpoint_key=endpoint.key, title_key=key,
        season=season, now=db.now())
    if not stored:
        return Response(status_code=200)
    return await _marked_answer(request, user, endpoint, year, month, key,
                                drawn_as=_airing_ref(payload.get("airing")),
                                drawn_on=_day_ref(payload.get("day")), season=season)


@guard.post("/api/state", AuthLevel.CALENDAR_APPROVED)
async def post_state(request: Request):
    """A DELTA endpoint, not a whole-document replace.

    Two independent payload shapes, dispatched on which keys are present:
    `{item_id, not_watching}` toggles a single SHOW for this user everywhere, and
    `{last_count, last_show_ids, history?}` records this load's change-detection
    baseline for the endpoint/year/month in the query string. Sending only the
    piece that actually changed — instead of the whole notWatching array — is
    what stops one open tab's save from clobbering a mark a second tab just made;
    each write is its own INSERT/DELETE or UPDATE, not a read-modify-write of a
    shared document.

    The endpoint/year/month params are read for the baseline only. A not-watching
    mark has no month in it: it is a statement about the show.
    """
    user = await auth.current_user(request)
    today = clock.today()
    year = route_params.valid_year(request.query_params.get("year"), today.year)
    month = route_params.valid_month(request.query_params.get("month"), today.month)
    endpoint = get_endpoint(request.query_params.get("endpoint"))
    payload = await authz.json_body(request)

    if "item_id" in payload:
        item_id = str(payload.get("item_id") or "")
        if not item_id:
            return JSONResponse({"ok": False, "error": "Missing item_id"}, status_code=400)
        await calendar_state.set_not_watching(
            user.user_id, item_id, route_params.ticked(payload.get("not_watching")),
        )
        return await _marked_answer(request, user, endpoint, year, month, item_id)

    if "last_count" in payload or "last_show_ids" in payload:
        last_count = payload.get("last_count")
        try:
            last_count = int(last_count) if last_count is not None else None
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "last_count must be a whole number"}, status_code=400)
        last_show_ids = payload.get("last_show_ids")
        if last_show_ids is not None and not isinstance(last_show_ids, list):
            return JSONResponse({"ok": False, "error": "last_show_ids must be a list"}, status_code=400)
        history = payload.get("history")
        if history is not None and not isinstance(history, list):
            return JSONResponse({"ok": False, "error": "history must be a list"}, status_code=400)
        await calendar_state.set_view_state(
            user.user_id, endpoint.key, year, month,
            last_count=last_count, last_show_ids=last_show_ids, history=history,
        )
        return JSONResponse({"ok": True})

    return JSONResponse(
        {"ok": False, "error": "Expected item_id/not_watching or last_count/last_show_ids"},
        status_code=400,
    )


_CARD_STYLES = ("vertical", "horizontal", "poster")
_DAY_PACKINGS = ("stacked", "packed")


def _filter_spec(value) -> str:
    """Normalize a `-anime, drama` genre/country spec to comma-separated tokens.

    Only tidying — app/calendar/filter.py lowercases and splits on ',' itself, so
    this exists to keep what the user typed from being echoed back with the empty
    tokens and ragged spacing a half-edited list leaves behind.
    """
    return ", ".join(t for t in (s.strip() for s in str(value or "").split(",")) if t)


def _release_type_spec(value) -> str:
    """Normalize a release-type spec to comma-separated numbers, keeping the
    same leading-'-' exclude convention every other spec here uses.

    The vocabulary is TMDB's release-type numbering, which is what the service
    publishes (see app/providers/simkl/titles.py's RELEASE_TYPE_LABELS). A token
    that is not a number is DROPPED rather than stored: the read path ignores
    one it cannot parse, so keeping it would store a preference that can never
    do anything and would show up on the filters screen as if it could.
    """
    kept: list[str] = []
    for raw in str(value or "").split(","):
        token = raw.strip()
        bare = token[1:].strip() if token.startswith("-") else token
        if not bare.isdigit():
            continue
        spelled = f"-{int(bare)}" if token.startswith("-") else str(int(bare))
        if spelled not in kept:
            kept.append(spelled)
    return ", ".join(kept)


def _network_list(value) -> list[str]:
    """Networks as a de-duplicated list, from either a JSON array or the comma
    string a text field produces.

    THE DUPLICATE CHECK IS EXACT, LIKE THE MATCHING. It folded case once, on the
    reasoning that somebody typing "HBO, hbo" meant one network — which is true
    of a typo and false of the vocabulary: `parse_network_spec` matches names
    exactly BECAUSE one week of this calendar carried both 'TVN' and 'tvN', a
    Polish broadcaster and a Korean one. Folding here made those two one entry
    and silently dropped whichever was named second, so a viewer could add both
    in the filters panel and find only one stored. Two spellings the read path
    treats as two networks have to survive as two.
    """
    raw = [str(v) for v in value] if isinstance(value, list) else str(value or "").split(",")
    seen: set[str] = set()
    names: list[str] = []
    for name in (item.strip() for item in raw):
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def _keyword_list(value) -> list[str]:
    """Keywords as a de-duplicated, lower-cased list, a later answer for a
    keyword replacing an earlier one.

    NEVER SPLIT ON A COMMA, the one way this differs from `_network_list`: a
    TMDB keyword's own name can hold one ("san francisco, california"). Lower-
    cased because TMDB spells every keyword so and the match folds
    (filter.parse_keyword_spec), so "Anime" and "anime" are one entry.
    """
    raw = [str(v) for v in value] if isinstance(value, list) else [str(value or "")]
    kept: dict[str, str] = {}
    for item in raw:
        spelled = " ".join(item.split()).lower()
        bare = spelled[1:].strip() if spelled.startswith("-") else spelled
        if bare:
            kept.pop(bare, None)
            kept[bare] = f"-{bare}" if spelled.startswith("-") else bare
    return list(kept.values())


def _missing_spec(value) -> str:
    """The ticked missing-data rules, in the order the panel lists them. A rule
    is ticked or not, so an exclude is not an answer it can hold and a token no
    rule names is dropped (filter.MISSING_RULES) — kept, either would be stored
    and drawn as though it did something."""
    ticked, _excludes = calendar_filter.parse_spec(str(value or ""))
    return ", ".join(rule for rule in calendar_filter.MISSING_RULES if rule in ticked)


def _normalized(field: str, value):
    """`value` in the shape `field`'s column stores, through the normalizer for
    its kind — ONE dispatch for the panel's save, its typed chips and a card's
    badge, so the three cannot store one answer in different shapes."""
    if field == vocab.NETWORK_FILTER:
        return _network_list(value)
    if field in (vocab.TV_KEYWORDS, vocab.MOVIE_KEYWORDS):
        return _keyword_list(value)
    if field == vocab.MOVIE_RELEASE_TYPES:
        return _release_type_spec(value)
    if field in vocab.TICK_FIELDS:
        return _missing_spec(value)
    return _filter_spec(value)


@guard.post("/api/me/prefs", AuthLevel.CALENDAR_APPROVED)
async def post_me_prefs(request: Request):
    """Persist a partial update to the viewer's own calendar view preferences.

    Card style, day packing, and hide-not-watching used to write settings.json —
    an admin-only file — so anyone else's choice applied for one page load and
    was gone on the next. This writes user_prefs instead, so it sticks for every
    account. The genre/country/network filters are here for the same reason: they
    were only editable on the admin Settings screen, which wrote the app-wide
    seed and so changed nothing for the admin's own calendar and offered nobody
    else any way to filter at all.

    Also mirrors into share_links when the user has ever opened the Share panel:
    that table's owner-default columns are seeded from user_prefs at creation and
    otherwise have no editor of their own, so keeping them in sync here is what
    makes a public share page track the owner's own view without a second save
    action (see app/calendar/share_links.py's module docstring).
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    # WHICH MONTH IS ON SCREEN, for the answer rather than for the write: a view
    # preference has no month in it, but hiding not-watching can empty a DAY, and
    # the chip that day owns is a fact about the month being looked at.
    today = clock.today()
    year = route_params.valid_year(request.query_params.get("year"), today.year)
    month = route_params.valid_month(request.query_params.get("month"), today.month)
    endpoint = get_endpoint(request.query_params.get("endpoint"))

    updates: dict = {}
    if "card_style" in data and data["card_style"] in _CARD_STYLES:
        updates["card_style"] = data["card_style"]
    if "day_packing" in data and data["day_packing"] in _DAY_PACKINGS:
        updates["day_packing"] = data["day_packing"]
    # `ticked` RATHER THAN `bool`, and that distinction is the whole of it: this
    # arrives as a checkbox's own "0"/"1" now (templates/index.html posts the box
    # with a hidden companion, because an unticked box sends nothing and absent
    # means leave alone here), and `bool("0")` is True. route_params.ticked is the
    # one place that knows which spellings mean on.
    if "hide_not_watching" in data:
        updates["hide_not_watching"] = route_params.ticked(data["hide_not_watching"])
    # THE FILTERS ARE NOT HERE ANY MORE. They are one panel's worth of chips,
    # submitted whole, and they now have a route of their own that speaks that
    # shape — see post_me_filters. This one keeps the view preferences: what a
    # card looks like, how days pack, whether marked titles hide. Both are
    # "things the viewer chose", which is why they shared a route for a while,
    # but they are not the same verb: these arrive one field at a time as a
    # control is touched, and a filter save replaces every answer on a tab at
    # once.
    if not updates:
        return JSONResponse({"ok": False, "error": "Nothing to update"}, status_code=400)
    await auth.update_user_prefs(user.user_id, **updates)
    if await share_links.get(user.user_id) is not None:
        await share_links.update_owner_defaults(user.user_id, **updates)
    return await _view_answer(request, user, endpoint, year, month,
                              chips="hide_not_watching" in updates)


async def _view_answer(request: Request, user, endpoint, year: int, month: int,
                       *, chips: bool) -> Response:
    """What a changed view preference looks like on screen, drawn by the server.

    THE CLASSES ARE ON <body> AND <body> IS THE ONE ELEMENT A SWAP NEVER
    REPLACES, so the answer is `#pageMeta` out of band: it sits inside the body,
    it carries what the classes should be, and static/js/boost.js already wears
    whatever it says on arrival (templates/_calendar_meta.html). Nothing in the
    browser decides which class a card style means.

    THE DAY CHIPS COME TOO WHEN HIDING CHANGED, and only then. With hiding on, a
    day whose every title is marked draws nothing at all, and a chip that went on
    offering to scroll to it would be pointing at nothing — which is the state
    `_day_chip` already knows how to draw. Card style and day packing cannot
    empty a day, so they answer with the classes alone.

    IT IS A CACHE-ONLY READ (`allow_fetch=False`) for the reason the watch
    toggle's is: this is re-describing a month ALREADY ON SCREEN, so whatever is
    stored is by definition what drew it, and letting a preference toggle spend a
    sequence of paced upstream calls would be the wrong thing to do with a press.
    """
    settings = await load_settings()
    prefs = await auth.get_user_prefs(user.user_id)
    view = _view_preferences(prefs, settings)
    context = {
        "request": request,
        "view": view,
        # The same answer the page renders it from, so the reveal cannot
        # appear or vanish as a side effect of changing a card style.
        "distrakt_available": bool(
            user and user.distrakt_approved and user.has_tracker_identity),
        "chips": [],
    }
    if chips:
        try:
            grouped, meta = await calendar_cache.assemble_range(
                endpoint, settings, tz=_resolve_viewer_tz(user, settings),
                start_date=date(year, month, 1),
                end_date=date(year, month, _calendar.monthrange(year, month)[1]),
                **vocab.active_specs(prefs, endpoint.media, honour_pause=True),
                not_watching_ids=await calendar_state.not_watching_ids(user.user_id),
                prefs=await _viewer_source_selection(request, user, endpoint.media),
                allow_fetch=False, drawn=False,
            )
        except TraktError:
            # The preference IS saved; a month that cannot be re-read leaves the
            # chips describing the previous answer until the next load, which is
            # a stale grey rather than a lost setting.
            grouped, meta = [], {"not_watching_keys": set()}
        context["chips"] = _day_chips(
            MonthAssembly(grouped=grouped), year, month,
            _calendar.monthrange(year, month)[1],
            meta["not_watching_keys"], view["hide_not_watching"])
    return templates.TemplateResponse(request, "_view_answer.html", context)


def _source_selection_from_form(data: dict, settings,
                                saved: source_prefs.SourcePrefs
                                ) -> tuple[source_prefs.SourcePrefs, str | None]:
    """The source preference this panel payload states, and the refusal if it
    states one that cannot be honoured.

    NOTHING IS WRITTEN HERE. The save needs the answer BEFORE it writes anything
    -- unticking every service is the one thing the panel can ask for and not
    get, and refusing it first leaves the panel exactly as the viewer left it
    rather than half-saved -- and the Clear button needs the same answer only to
    draw the switches back. One function, two readers.

    AN ACCOUNT WITH NO ROW HAS NO OPINION, and saving one it did not ask for
    would undo that: `load` answers with the defaults rather than creating
    anything, so the caller writes only when the selection actually moved.
    """
    chosen_prefs = saved
    for media in (Media.SHOW, Media.MOVIE):
        chosen = vocab.sources_from_form(data, media)
        # AN INSTANCE WITH NOTHING TO CHOOSE BETWEEN DRAWS NO CONTROL, so a
        # payload naming services on such a calendar is not a viewer's doing and
        # is ignored rather than refused.
        available = {name for name, _ in _answering_services_for_media(media, settings)}
        if chosen is None or not available:
            continue
        if unknown := chosen - available:
            return saved, f"This app has no calendar source called {sorted(unknown)[0]!r}."
        if not chosen:
            return saved, "At least one service has to be showing."
        # EVERY SERVICE TICKED IS `auto`, NOT A NAMED SET, and the difference
        # outlives this request: `auto` means "whatever there is, now and later",
        # so an instance that registers a third service starts showing it, where
        # a named set is a choice made from the menu that existed at the time.
        selection = (source_prefs.AUTO if chosen == available
                     else source_prefs.SEPARATOR.join(sorted(chosen)))
        field = ("movie_calendar_source" if media is Media.MOVIE else "calendar_source")
        if getattr(chosen_prefs, field) != selection:
            chosen_prefs = dataclasses.replace(chosen_prefs, **{field: selection})
    return chosen_prefs, None


def _normalized_specs(data: dict) -> dict:
    """The chip answers in this payload, as the shapes the columns store.

    THROUGH THE SAME NORMALIZERS EVERY OTHER WRITER USES (`_normalized`), so a
    spec assembled from chips is stored in the shape a badge press and the old
    text fields both produced. `movie_release_types` and the missing-data rules
    have vocabularies narrow enough to validate, and an unknown token is dropped
    here rather than at read for the reason each normalizer states.
    """
    specs = {field: _normalized(field, value)
             for field, value in vocab.specs_from_form(data).items()}
    # THE SWITCHES TOO, each mentioned only when its tab was drawn.
    specs.update(vocab.toggles_from_form(data))
    return specs


def _prefs_showing(data: dict, prefs: dict, *, cleared: tuple[str, ...] = ()) -> dict:
    """This viewer's stored preferences with what the PANEL is currently holding
    laid over them.

    WHAT MAKES THE PANEL ONE RENDERER RATHER THAN TWO. `_filter_panel` draws from
    a preferences dict; opening the panel hands it the stored one, and adding a
    typed token or pressing Clear hands it this -- the stored one with the
    unsaved edits on top. So a chip the server appends and a chip the panel
    opened with are the same markup from the same code, and nothing has to
    describe a half-edited panel in a second language.

    NOTHING IS SAVED BY EITHER. `cleared` zeroes the dimensions of one medium,
    which is what Clear does and why it does not write: closing the panel after
    pressing it leaves the stored filters alone, the same bargain every other
    field in these modals makes.
    """
    showing = {**prefs, **_normalized_specs(data)}
    for field in cleared:
        showing[field] = vocab.empty(field)
    if "filters_on" in data:
        showing["filters_paused"] = not route_params.ticked(data["filters_on"])
    return showing


def _panel_context(request: Request, settings, prefs: dict,
                   saved: source_prefs.SourcePrefs, showing: dict | None = None) -> dict:
    """The context the filters panel template is rendered from.

    `showing` carries the service ticks the panel is holding, when it is being
    drawn again mid-edit; None means "draw the stored ones", which is what
    opening it does.
    """
    endpoint = _requested_endpoint(request, prefs, settings)
    return {"request": request, "settings": settings, "endpoint": endpoint,
            # Handed on to the save, which answers with the month redrawn — see
            # `_calendar_query`. The panel is asked for with the calendar's own
            # query string, so this is that string travelling one more hop.
            "calendar_query": _calendar_query(request),
            "filter_panel": _filter_panel(prefs, saved, settings, endpoint, showing)}


def _sources_showing(data: dict) -> dict:
    """The service ticks a mid-edit payload states, per medium — see
    `_source_toggles`. A medium the payload does not mention comes back None,
    which means "draw what is stored"."""
    return {media: vocab.sources_from_form(data, media)
            for media in (Media.SHOW, Media.MOVIE)}


@guard.get("/calendar/fragments/filters", AuthLevel.CALENDAR_APPROVED)
async def filters_panel_fragment(request: Request):
    """The filters panel, drawn open, with every chip already carrying its answer.

    A FRAGMENT RATHER THAN MARKUP THE PAGE CARRIES, which is a reversal worth
    stating: the panel used to ship with the calendar so that opening it cost
    nothing. What that bought was one request; what it cost was every way the
    panel could be left describing something other than what is stored -- a chip
    added by typing and abandoned, a cycle nobody saved, the counts on the tab
    beside the one just written. Asked for on every opening, the panel IS the
    server's answer about the stored state and there is no second copy to keep in
    step. It is discarded when it closes (`data-modal-discard` in static/js/ui.js),
    so Cancel is the element leaving the page rather than a form being reset.
    """
    user = await auth.current_user(request)
    prefs = await auth.get_user_prefs(user.user_id)
    settings = await load_settings()
    # THE SAVED PREFERENCE, not the `?source=` override the toolbar may be
    # showing: the panel offers to make permanent what this account actually
    # stated rather than what it happens to be looking at right now.
    saved = await source_prefs.load(user.user_id)
    return templates.TemplateResponse(request, "_filters_panel.html",
                                      _panel_context(request, settings, prefs, saved))


@guard.post("/calendar/filters/chip", AuthLevel.CALENDAR_APPROVED)
async def add_filter_chip(request: Request):
    """Draw a chip for a token the vocabulary does not name.

    THE SERVER SPELLS IT BECAUSE THE SERVER OWNS EVERY RULE IN IT. The field
    name, the positional ids three labels point `for` at, whether two spellings
    are one token (networks keep their case, everything else folds), that a colon
    would produce a name reading as a different field, and that a comma-separated
    paste is several tokens -- all of that was written a second time in
    JavaScript, and all of it is app/calendar/vocab.py's.

    IT STORES NOTHING. The chip joins the panel set to "only this", and Save is
    what writes it -- somebody who went to the trouble of typing a name is naming
    something they want, and it is one press from the other answer either way.

    THE WHOLE PANEL IS THE ANSWER and the browser takes the one field out of it
    (`hx-select`). That is what keeps each field's prose in the template beside
    the field it explains rather than in a table here: there is one renderer for
    a field, and it is the one the panel itself uses.
    """
    user = await auth.current_user(request)
    prefs = await auth.get_user_prefs(user.user_id)
    settings = await load_settings()
    saved = await source_prefs.load(user.user_id)
    data = await authz.json_body(request)
    field = str(route_params.last_value(data.get("field")) or "")
    if field not in vocab.FIELDS:
        return authz.error("Not a filter this panel offers")

    showing = _prefs_showing(data, prefs)
    spec = showing.get(field)
    typed = str(route_params.last_value(data.get("token")) or "")
    # A COMMA-SEPARATED PASTE IS SEVERAL TOKENS, except for keywords: a TMDB
    # keyword's own name can hold a comma ("san francisco, california"), so what
    # was typed into that box is one keyword.
    pasted = ([typed] if field in (vocab.TV_KEYWORDS, vocab.MOVIE_KEYWORDS)
              else typed.split(","))
    for raw in pasted:
        token = raw.strip()
        # A colon would produce a field name that reads as a different field, so
        # it is dropped rather than misfiled. Silently, because the panel comes
        # back drawn: a chip that did not appear is the answer, and the box still
        # holds nothing anybody has lost.
        if not vocab.addable(token):
            continue
        spec = calendar_filter.merge_token(spec, token, vocab.INCLUDE,
                                           is_list=field in vocab.LIST_FIELDS,
                                           cased=field in vocab.CASED_FIELDS)
    showing[field] = _normalized(field, spec)
    return templates.TemplateResponse(request, "_filters_panel.html",
                                      _panel_context(request, settings, showing, saved,
                                                     _sources_showing(data)))


@guard.post("/calendar/filters/clear", AuthLevel.CALENDAR_APPROVED)
async def clear_filters(request: Request):
    """Set one medium's chips back to grey, WITHOUT saving.

    ONE TAB ONLY, and the same bargain every other field in these modals makes:
    clear then close and the stored filters are untouched. Services are
    deliberately left alone -- an unticked service is a NARROWING, and clearing
    it would mean switching every service back on, which is the one state the
    save refuses and reads as the button working backwards.

    IT IS A REQUEST BECAUSE THE PANEL IS THE SERVER'S. Doing it in the browser
    meant knowing which inputs a chip is made of and which of the two tabs is
    showing, and both of those are this module's answers. The medium comes from
    the button pressed rather than from reading the tab, because the panel draws
    one button per medium and the stylesheet shows whichever matches the open tab
    -- so there is nothing to read.
    """
    user = await auth.current_user(request)
    prefs = await auth.get_user_prefs(user.user_id)
    settings = await load_settings()
    saved = await source_prefs.load(user.user_id)
    data = await authz.json_body(request)
    medium = str(route_params.last_value(data.get("medium")) or "")
    if medium not in ("show", "movie"):
        return authz.error("Not a medium this panel has a tab for")
    cleared = vocab.MOVIE_FIELDS if medium == "movie" else vocab.TV_FIELDS
    showing = _prefs_showing(data, prefs, cleared=cleared)
    return templates.TemplateResponse(request, "_filters_panel.html",
                                      _panel_context(request, settings, showing, saved,
                                                     _sources_showing(data)))


@guard.post("/calendar/filters", AuthLevel.CALENDAR_APPROVED)
async def post_filters(request: Request):
    """Save the filters panel -- its chips, its services and the master switch --
    and answer with the calendar redrawn.

    ONE ROUTE FOR A PANEL THAT WAS TWO REQUESTS. The narrowing and the service
    selection live in different tables and used to be posted separately, in a
    fixed order so they could not land half-applied. They still write to two
    tables, and the order still matters for exactly the same reason -- the
    services save is the one that can be REFUSED -- but a viewer pressed one
    button, so it is one request that either takes both or takes neither.

    THE CHIPS ARRIVE ONE FIELD PER TOKEN and app/calendar/vocab.py turns them
    back into specs, using app/calendar/filter.py's own merge to do it. Nothing
    in the browser knows what a spec looks like, and a spec written here is
    byte-identical to one a card badge writes.

    ONLY THE DIMENSIONS THE PAYLOAD MENTIONS ARE WRITTEN, which is what makes a
    per-tab save safe: the panel posts every chip of both tabs, including the
    ones set to nothing, so clearing works. A dimension it draws with no chips at
    all -- networks, for an account that has never named one -- says so with its
    own marker (vocab.presence_name), so "shown and empty" and "never shown" stay
    different statements rather than one silence.

    THE PAUSE IS A FIELD LIKE ANY OTHER on the same form, so switching filters
    off and editing them in the same visit is one save. It is stored rather than
    held for the session because "show me everything for a bit" is a state
    somebody wants to still be in tomorrow, and every read path asks it before
    applying anything (app/calendar/vocab.py's `active_specs`).

    IT ANSWERS WITH THE MONTH REDRAWN rather than telling the page to reload.
    Filtering is applied while a month is assembled, so the calendar behind the
    panel is genuinely stale the moment this returns -- but the old answer was
    `window.location.reload()`, which is this same rebuild plus a round trip for
    the shell, the stylesheet, the fonts and eight scripts. The two marks that
    depend on the filters and live OUTSIDE that region -- the toolbar's Filters
    button and the month's total beside it -- ride along out of band, and the
    panel closes by having its slot emptied the same way.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    settings = await load_settings()

    # SERVICES FIRST, BECAUSE THIS IS THE HALF THAT CAN REFUSE. Refusing before
    # anything is written leaves the panel exactly as the viewer left it rather
    # than half-saved -- and the refusal is retargeted at the panel's own notice
    # line, so a sentence never replaces the calendar behind it.
    saved_sources = await source_prefs.load(user.user_id)
    chosen_sources, refusal = _source_selection_from_form(data, settings, saved_sources)
    if refusal is None and chosen_sources != saved_sources:
        try:
            await source_prefs.save(chosen_sources)
        except ValueError as exc:
            refusal = str(exc)
    if refusal is not None:
        return templates.TemplateResponse(
            request, "_filters_notice.html", {"request": request, "error": refusal},
            headers={"HX-Retarget": "#filtersNotice", "HX-Reswap": "innerHTML"})

    updates: dict = _normalized_specs(data)
    # THE SWITCH IS SENT THE WAY IT READS AND STORED THE WAY IT DEFAULTS, and
    # this line is the whole of the difference. On the panel it says "Filters
    # are on", because a switch that lights up when the thing it names is
    # happening is the only polarity anybody reads correctly; in the column it
    # is `filters_paused`, because every account starts having paused nothing
    # and a boolean whose default is false needs no migration to mean that.
    # Inverted once, here, rather than drawing the control backwards to match a
    # column name.
    if "filters_on" in data:
        updates["filters_paused"] = not route_params.ticked(data["filters_on"])
    if updates:
        with span("filters.save", fields=len(updates)):
            await auth.update_user_prefs(user.user_id, **updates)
            # Mirrored into share_links exactly as the badge route does -- that
            # table's owner-default columns are seeded from user_prefs and have
            # no editor of their own. The PAUSE is deliberately not among them:
            # it is a private look at your own calendar, and a share link keeps
            # filtering whatever the owner is currently looking at.
            if await share_links.get(user.user_id) is not None:
                await share_links.update_owner_defaults(
                    user.user_id, **{k: v for k, v in updates.items() if k != "filters_paused"})

    prefs = await auth.get_user_prefs(user.user_id)
    month = await _month_context(request, user, settings, prefs)
    with span("calendar.render", cards=month["inline_cards"]):
        return await templating.drawn(request, "_filters_answer.html", month)


@guard.get("/calendar/fragments/badge", AuthLevel.CALENDAR_APPROVED)
async def filter_badge_offer(request: Request):
    """A card badge's three buttons, asked for the first time the badge is
    opened (_filter_badge.html says why they are not drawn with the card).

    THE SAME ANSWER FOR EVERYBODY ASKING ABOUT ONE TOKEN: the buttons say what
    a press would send and nothing about what is stored — that is the badge's
    own mark, drawn with the card and redrawn by every press — so this reads no
    preference. A dimension the calendar does not filter on, an empty token, or
    a medium this app does not have is refused, as the press would be."""
    dimension = request.query_params.get("d") or ""
    token = (request.query_params.get("t") or "").strip()
    try:
        media = str(Media(request.query_params.get("m") or ""))
    except ValueError:
        return JSONResponse({"ok": False, "error": "Invalid medium"}, status_code=400)
    if vocab.badge_field(dimension, media) is None or not token or len(token) > 200:
        return JSONResponse({"ok": False, "error": "Invalid badge"}, status_code=400)
    return templates.TemplateResponse(request, "_filter_offer.html", {
        "request": request, "dimension": dimension, "token": token, "media": media})


@guard.post("/calendar/filters/badge", AuthLevel.CALENDAR_APPROVED)
async def post_filter_badge(request: Request):
    """Add one token to one of this viewer's filter dimensions -- the offer a
    card's own badge makes.

    ITS OWN ROUTE RATHER THAN THE PANEL'S SAVE, because it is a different verb.
    That one REPLACES whichever dimensions it is handed, which is what a panel
    holding every value wants; this one changes a single token inside one field
    and must leave the rest of that field alone. Sending the whole spec from a
    badge would mean the browser reading the current one first and merging it,
    which is a race and, worse, a second statement of the spec format in another
    language.

    THE MERGE HAPPENS HERE FOR THAT REASON. app/calendar/filter.py owns what a
    spec IS -- the leading '-', which dimensions fold case, that networks are a
    list -- and `merge_token` is written beside the parsers that read it. The
    browser sends a dimension, a token and a verdict; it knows nothing about
    specs and cannot drift from them.

    IT ANSWERS WITH THE OFFER REDRAWN FROM STORAGE, for every card showing that
    token at once, plus the sentence. So a refusal comes back drawn as stored
    rather than as pressed -- the radio had already recorded the press by the
    time this ran, and a badge left claiming a filter nobody stored is exactly
    the failure this shape removes.

    IT DOES NOT RE-RENDER THE MONTH. Filtering is applied while a month is
    assembled, so a change lands on the next read -- the next month, or a
    refresh. Rebuilding a month on every badge press would spend a whole
    assembly on a one-token edit somebody is likely to follow with another, and
    the sentence says so rather than leaving anybody to wonder why the card they
    just filtered is still in front of them.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    dimension = str(route_params.last_value(data.get("dimension")) or "")
    media = str(route_params.last_value(data.get("media")) or "")
    token = str(route_params.last_value(data.get("token")) or "").strip()
    mode = str(route_params.last_value(data.get("mode")) or "")
    field = vocab.badge_field(dimension, media)
    prefs = await auth.get_user_prefs(user.user_id)

    def answer(message: str, ok: bool, status: int = 200):
        """The offer as STORED, whatever happened -- see the docstring."""
        return templates.TemplateResponse(
            request, "_filter_badge_answer.html",
            {"request": request, "dimension": dimension, "token": token, "media": media,
             "badge_modes": vocab.BadgeModes(prefs), "message": message, "ok": ok},
            status_code=status)

    if field is None:
        return answer("That isn't something this calendar filters on.", False, 400)
    if not token:
        return answer("There is nothing on that badge to filter on.", False, 400)
    if mode not in vocab.MODES:
        return answer("That isn't one of the three answers a badge offers.", False, 400)

    merged = calendar_filter.merge_token(prefs.get(field), token, mode,
                                         is_list=field in vocab.LIST_FIELDS,
                                         cased=field in vocab.CASED_FIELDS)
    # THROUGH THE SAME NORMALIZERS THE PANEL'S OWN SAVE USES, so a spec written by
    # a badge and one saved from the panel cannot come out in different shapes.
    merged = _normalized(field, merged)
    await auth.update_user_prefs(user.user_id, **{field: merged})
    # Mirrored into share_links exactly as post_me_prefs does -- that table's
    # owner-default columns are seeded from user_prefs and have no editor of
    # their own, and a badge press is as much an edit as the panel's save.
    if await share_links.get(user.user_id) is not None:
        await share_links.update_owner_defaults(user.user_id, **{field: merged})
    prefs = {**prefs, field: merged}
    said = {vocab.EXCLUDE: f"Filtering out {token}",
            vocab.INCLUDE: f"Showing only {token}"}
    return answer(f"{said.get(mode, f'{token} filter removed')} — applies on next load", True)


@guard.post("/api/me/timezone", AuthLevel.CALENDAR_APPROVED)
async def post_me_timezone(request: Request):
    """Persist the viewer's calendar timezone, and ask for the page again.

    No automatic browser detection — this is reached either by picking a
    zone from the header's dropdown, or by the "use my device timezone" button
    filling in Intl's resolved zone name before the same request fires.

    ANSWERED WITH `HX-Refresh` RATHER THAN NOTHING, because every day header and
    air time on the page was rendered server-side for the OLD zone: nothing the
    browser could do to the page it is holding would make it right. htmx turns
    that header into a reload, which is what the caller used to do for itself.
    """
    user = await auth.current_user(request)
    data = await authz.json_body(request)
    tz_name = str((data or {}).get("timezone") or "").strip()
    if not tz_name:
        return JSONResponse({"ok": False, "error": "Missing timezone"}, status_code=400)
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return JSONResponse({"ok": False, "error": "Unknown timezone"}, status_code=400)
    await auth.set_user_timezone(user.user_id, tz_name)
    # Mirrored into share_links the same way post_me_prefs does, once the user
    # has a share row at all — see that route's docstring.
    if await share_links.get(user.user_id) is not None:
        await share_links.update_owner_defaults(user.user_id, timezone=tz_name)
    return Response(status_code=204, headers={"HX-Refresh": "true"})
