"""The details panel, rendered. One template, one context, three surfaces.

templates/_details.html draws what a title IS — chips, overview, trailer, cast,
the season's episodes — and the calendar, the tracker and the public share page
all open it. Each of them used to build that markup in JavaScript, from the same
payload, and the three copies had drifted twice over: a certification chip on two
of them, an IMDb rating on one. The template is the fix for that; this module is
what stops the CONTEXT drifting in the same way, by naming its keys once instead
of once per route.

IN THE KERNEL BECAUSE IT BELONGS TO NO FEATURE. Three features render this panel
and none of them owns it, so filing it inside one would make the other two look
like they depended on that feature. It reaches nothing above itself: `progress`
is passed straight through to the template and is never inspected here, which is
what lets the tracker hand over its own record of a season without the kernel
knowing the tracker exists.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import NamedTuple, Sequence
from urllib.parse import urlencode

from fastapi import Request

from .templating import templates


class SeasonTab(NamedTuple):
    """One season the panel offers, and where its episode rows come from."""
    number: int
    url: str
    current: bool


def season_tabs(request: Request, seasons: Iterable[int], current: int | None, *,
                carry: Sequence[str] = (),
                pinned: dict[str, str] | None = None) -> tuple[SeasonTab, ...]:
    """A tab per season of `seasons`, in order, each addressed at this surface's
    own season fragment.

    A TAB COSTS NOTHING UNTIL IT IS PRESSED: the season list comes with the
    panel's own answer (metadata/panel.py's describe_panel, from the store where
    it holds one), and a season's rows are fetched only if somebody opens that
    tab.

    THE ADDRESS IS THIS REQUEST'S OWN with `/season` on the end and the season
    swapped, so a tab asks for exactly what the panel asked for about a different
    season. One implementation of that rather than one per route: whatever a
    surface needs on its details request it needs on its season request too, and
    the public share page proves it — the bound on what may be looked up cannot
    be evaluated without knowing which month is on screen, so the view has to
    ride along.

    `carry` NAMES WHAT RIDES, AND IT IS NAMED RATHER THAN COPIED. Copying the
    query string wholesale would put a parameter a caller invented into the
    markup of a page served from the owner's origin — inert inside an attribute,
    but the same class of thing as rendering back a poster address a stranger
    spelled, which every surface here already refuses to do. A surface names the
    parameters its own fragment reads; anything else is dropped.

    `pinned` is for what a surface's FIRST request did not have to carry because
    the panel could work it out, and a tab's cannot. The tracker is the case:
    its panel is opened by naming a roster row, which is a title AND a season, so
    a tab asking about a different season would otherwise be asking about a row
    that may not exist — an earlier season of a show somebody started tracking
    part-way through is exactly the season these tabs are for. It pins the season
    the row was opened from, so authorization stays "this title is on your
    roster" while the question moves.

    Root-relative, like every other address this app writes, so it resolves
    against whatever origin served the page.
    """
    fixed = dict(pinned or {})
    base = request.url.path.rstrip("/") + "/season"
    carried = [(name, value) for name in carry if name not in fixed
               and (value := request.query_params.get(name))]
    carried += [(name, str(value)) for name, value in fixed.items()]
    return tuple(
        SeasonTab(number,
                  f"{base}?{urlencode(carried + [('season', str(number))])}",
                  number == current)
        for number in sorted(set(seasons)))


def panel(request: Request, details: dict, *, media: str, season: int | None,
          title: str = "", poster: str = "", progress: object | None = None,
          links=(), picker: bool = True,
          carry: Sequence[str] = (), pinned: dict[str, str] | None = None,
          note: str = "", actions: str = "", overview: str = "",
          follow_up: str = ""):
    """The panel's contents for one title.

    `title` and `poster` are the CARD's, not the answer's, and the surfaces that
    have a card pass them: which service answered decides what is in the payload —
    Simkl's catalogue record is stored without a title, and its artwork is not
    what this viewer's own field order picked — so the panel is drawn with what
    the reader is already looking at.

    A SURFACE WITH NO CARD PASSES NO POSTER and still gets one: the template
    falls back to the describing service's own, which rode in on the lookup that
    was made anyway. Only a surface showing a card has a better answer than that
    — the picture already on screen, picked by this viewer's own field order.

    `links` is where this title lives at each service that knows it
    (`detail_source.outbound_links`). Passed rather than derived: the panel is
    handed one source's ANSWER, and which services know the title is a fact about
    the CARD — a Trakt-described title's payload carries no Simkl id, so a panel
    working it out for itself could only ever offer one of the two buttons.

    `progress` is this viewer's own record of the season or None, and it is the
    tracker's `episode_progress.SeasonProgress` — for a film, its plays
    (`episode_progress.Plays`), drawn as "watched N times". Passed rather than built: the
    TEMPLATE renders ticks if it is handed them and the ROUTE decides whether to
    look, so a surface opting in is one declared read rather than a template that
    knows whose record it is drawing.

    THE STRIP IS `details["seasons"]` — every season the title's services list
    (metadata/panel.py's describe_panel) — and the season being viewed. An answer with no list draws the season being viewed alone, and one
    tab is not drawn: a strip naming the only season there is offers nothing to
    move between. `carry` and `pinned` are what a tab's address is made of — see
    `season_tabs`.

    `picker=False` turns the strip off however many seasons there are, and the
    public share page is why it exists: a shared calendar publishes ONE MONTH, so
    most of the seasons a title has are not seasons that link shows. Offering
    tabs there would be offering controls that mostly refuse — the bound is per
    view and a season the month has no airing of may not be looked up — so the
    honest thing is not to offer them. It is a parameter rather than something
    that surface decides in the template because the template must not know which
    surface it is on.

    `note` IS WHY THE PANEL IS SHORT, where the surface drew it from less than a
    service's answer. An item no registered source can describe still opens — on
    what the surface itself knows about it — and says so where its episodes would
    have been, rather than opening blank or not opening at all. The rankings
    board is the surface that needs it: a board row stores enough to be worth
    showing and may carry no id any service issues.

    `actions` is markup for the shell's header slot, delivered out-of-band with
    this answer: the calendar's add-to-library buttons, for an administrator. The
    panel does not know what they are — the surface that has some renders them and
    hands them over — so a surface with none passes nothing, and the slot stays as
    opening the panel left it, empty.

    `overview` is the CARD's description where it has one worth sending — a card
    whose services described it differently sends the one on screen, flipped or
    not — and the template prefers it to the answer's, by the poster's rule.

    `follow_up` is markup for a request the panel fires once it is on screen,
    where the surface has one to make: the calendar asks the service a card's
    calendar is missing about it, and that answer redraws the card behind the
    panel. The panel does not know what it is, as with `actions`.
    """
    shown = answered_season(details, season)
    return templates.TemplateResponse(request, "_details.html", {
        "request": request, "d": details, "media": media, "season": shown,
        "title": title, "poster": poster, "progress": progress, "links": links,
        "note": note, "actions": actions, "overview": overview, "follow_up": follow_up,
        # The season the panel opens on has its own videos at the head of the
        # video menu (metadata/panel.py's describe_panel), so its pane does not
        # draw them again; a tab's pane (`season_pane`) does.
        "season_videos_in_menu": True,
        # `shown` rather than the asked-for season, so the tab that reads as
        # current is the one whose rows are actually below it.
        #
        # THE SEASONS THE TITLE'S SERVICES LIST (`seasons`, widened by
        # metadata/panel.py's describe_panel), AND THE ONE BEING VIEWED — never a
        # count. A season's number is not how many came before it: Simkl files a
        # daily or talk show's seasons by year (1,934 titles on the development
        # copy's calendars), and counting up to a card's season 2026 drew 2,026
        # tabs.
        "tabs": season_tabs(request, {*listed_numbers(details), shown}, shown,
                            carry=carry, pinned=pinned)
                if picker and media != "movie" and shown else (),
    })


def season_pane(request: Request, details: dict, *, media: str, season: int | None,
                progress: object | None = None):
    """One season, on its own — what a season tab fetches.

    THE SAME MARKUP THE PANEL DREW FOR THE SEASON IT OPENED ON
    (templates/_details_season.html, included by _details.html), because a tab
    swapping in something assembled differently from the block beside it is the
    drift this whole panel exists to have stopped.

    IT IS A SEASON RATHER THAN A LIST OF EPISODES, and the name says so: the
    description and the cast vary by season and travel with the rows. What does
    not vary — the picture, the chips, the outbound buttons, the trailer — stays
    above the picker and is not re-sent.
    """
    return templates.TemplateResponse(request, "_details_season.html", {
        "request": request, "d": details, "media": media,
        "season": answered_season(details, season), "progress": progress,
    })


def listed_numbers(details: dict) -> set[int]:
    """The season numbers an answer's season list (`seasons`) names."""
    return {int(entry["season"]) for entry in details.get("seasons") or ()
            if isinstance(entry, dict) and entry.get("season") is not None}


def answered_season(details: dict, season: int | None) -> int | None:
    """The season the source actually came back with, falling back to the one the
    click asked about.

    DECIDED HERE RATHER THAN IN THE TEMPLATE so it is one reading of one rule.
    They are the same for a card whose listing stated a season; where it did not,
    a source whose episode list holds exactly one season answers with that one
    (Simkl's calendar files omit the season on anime), and the heading has to say
    which season the rows below it are. A source that does not state the key at
    all is the same case as one that states it empty.

    ALWAYS AN int OR None, because the number is not only a heading: the season
    strip holds it beside the seasons the services list, and a "3" beside a 3 is
    two tabs. A source that spelled it as text
    is read as a number, and one that spelled it as something else at all falls
    back to what was asked rather than taking the panel down.
    """
    answered = details.get("season")
    if answered is None:
        answered = season
    try:
        return int(answered) if answered not in (None, "") else None
    except (TypeError, ValueError):
        return season


def gap(request: Request, message: str):
    """A panel with nothing in it, and the sentence saying why.

    AT 200, like every other fragment in this app. A failure is something the
    server draws, not something the browser infers from a status: a non-200 is
    not swapped (static/js/boost.js's `noSwap`), so answering one here would
    leave the panel sitting on its loading line for ever.

    Each surface owns its own wording, because they refuse for different reasons
    a reader can act on differently — and the share page's deliberately does not,
    for a reason of its own (see share_routes._describe_shared_title).
    """
    return templates.TemplateResponse(request, "_details_gap.html",
                                      {"request": request, "message": message})
