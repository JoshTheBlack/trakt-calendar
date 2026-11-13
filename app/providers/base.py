"""The shape every calendar source must speak, and nothing about any one source.

This module is the seam. It declares WHAT a source produces (`Record`), WHAT a
template renders (`Item`), WHAT a source is able to answer (`Capabilities`), and
the ports the rest of the app calls a source through (`Provider` and friends). It
imports nothing from the rest of the app at runtime, so a provider implementation
can depend on it without anything depending back.

WHY A DATACLASS AND NOT A TypedDict OR A DICT. There is no type checker in this
project's CI, so a TypedDict would document the contract without enforcing it —
and the entire value of this seam is that a second source emits the SAME record
as the first. A dataclass raises at construction, inside that provider's own
tests, the moment a field is forgotten or invented. The templates already use
dot access, which reads identically either way.
"""
from __future__ import annotations

import hashlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import MISSING as MISSING_DEFAULT
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, runtime_checkable
from urllib.parse import parse_qs, quote, urlsplit
from zoneinfo import ZoneInfo

if TYPE_CHECKING:  # import-only-for-annotations: endpoints.py imports Media from here
    from ..config import Settings


# The image proxy every source's artwork is addressed through. Simkl's own image
# conventions name this proxy and `q=90` (https://api.simkl.org/conventions/
# images.md), which they document as matching their origin quality.
_IMAGE_PROXY = "https://wsrv.nl/"
# 440 IS TWICE THE WIDEST CARD (style.css's `--card-w: 220px`), so a retina
# screen gets its two device pixels per CSS pixel and nothing gets more than
# that. THE WIDTH IS NOT OPTIONAL, measured 2026-08-28 against real stored
# posters: unbounded, the proxy re-encodes Trakt's 600x900 original to WebP at
# q=90 and hands back 32.5 KB where the origin served 24.3 KB -- routing images
# through a proxy to be a better citizen would have made every card HEAVIER. At
# w=440 it is 24.6 KB, parity with the direct fetch at the size actually drawn.
#
# `we` IS "WITHOUT ENLARGEMENT" AND IS THE OTHER HALF OF THAT. wsrv.nl upscales
# by default: Simkl's origin is 340x500, and asking for 440 without this returned
# a 440x647 image of 77.7 KB against the origin's 43.3 KB -- half again the bytes
# for a picture that is genuinely blurrier. With it, a source smaller than the
# card is passed through at its own size.
_IMAGE_PARAMS = "q=90&w=440&we"


# WHAT THE SERVER ASKS FOR WHEN IT IS FETCHING A POSTER TO KEEP, rather than
# handing an address to a browser. Three differences from the card params above,
# each forced by what the bytes are for:
#   - AN EXACT SIZE. The picture is composited into a fixed grid by
#     app/calendar/share_card.py, whose tiles are 2:3; a variable-sized source
#     would have to be resized on this side, which is the work being moved.
#   - `fit=contain` WITH A BLACK CANVAS, which is a pad rather than a crop or a
#     stretch. A wrong-aspect poster from a fallback source must come out
#     letterboxed, never visibly distorted and never with its title cropped off.
#   - NO `we`. "Without enlargement" is right for a browser, which can scale a
#     small image down to the card; here the caller needs the exact canvas, so a
#     smaller origin is padded up to it.
# `output=jpg` because the compositor reads these back with Pillow and a
# predictable format is one less thing for it to negotiate.
POSTER_PARAMS = "w=500&h=750&fit=contain&cbg=000000&output=jpg&q=88"

# WHAT A TITLE'S LOGO IS ASKED FOR, for a details panel's header. `output=png`
# because a logo is lettering on transparency and the card's params let the proxy
# pick a format — and because TMDB serves some logos as SVG, which the proxy
# rasterises (MEASURED: an SVG asked with no output came back image/png, and
# 8 KB at this size). Bounded on both sides, twice the header's drawn size, and
# never enlarged: a logo is often several times wider than it is tall.
LOGO_PARAMS = "w=600&h=160&fit=inside&we&output=png"


def proxied_image(url: str | None, params: str | None = None, *,
                  fallbacks: Sequence[str] = (), report: str = "") -> str | None:
    """A poster URL addressed through the shared image proxy.

    `params` overrides what is asked of the proxy, for a caller whose picture is
    not a card in a browser — see POSTER_PARAMS. The proxy HOST is not
    overridable, which is the part this function exists to keep in one place.

    `fallbacks` ARE TRIED IN ORDER WHEN THE PICTURE WILL NOT LOAD, by the proxy
    and with no script: each rides as its `default=`, itself proxied with the
    rest behind it. MEASURED against wsrv.nl, 2026-10-26: an origin answering 404
    with a proxied `default` answers 302 to that address, which a browser follows
    and the Content-Security-Policy admits because it is this same host — a RAW
    default is redirected to the origin's own host, which img-src refuses. Costs
    nothing while the first picture loads (artwork.ranked says what goes here).

    ONE IMPLEMENTATION FOR EVERY SOURCE, which is the point of it living here
    rather than in either provider package. The rule is about how this app treats
    other people's image hosts, not about any one of them: Trakt asks that its
    images "be cached in your app or server and not loaded directly from our
    CDN", and Simkl publishes this exact proxy as their own recommended form. A
    per-provider copy would be the same policy written twice, free to drift, with
    neither copy able to say it was the rule.

    `report` IS THIS APP'S OWN ADDRESS FOR "THIS PICTURE WILL NOT LOAD", and it
    replaces the fallbacks: carried RAW as the `default`, so the proxy sends the
    browser to it — the same host the page is on, which img-src admits — and
    the server decides what comes next (app/metadata/pictures.py). Only an
    address on this app's own origin belongs here: a raw default anywhere else
    is the hotlink the proxy exists to prevent.

    RETURNS THE INPUT UNCHANGED WHEN THERE IS NOTHING TO PROXY -- an empty or
    absent URL stays empty, so a title with no artwork does not acquire a proxy
    address that resolves to nothing. An already-proxied URL is left alone too,
    so a stored record read back and re-normalized cannot be wrapped twice.
    """
    if not url:
        return url
    text = str(url)
    if text.startswith(_IMAGE_PROXY):
        return text
    address = f"{_IMAGE_PROXY}?url={quote(text, safe='')}&{params or _IMAGE_PARAMS}"
    if report:
        return address + f"&default={quote(str(report), safe='')}"
    rest = [str(fallback) for fallback in fallbacks if fallback and str(fallback) != text]
    if rest:
        behind = proxied_image(rest[0], params, fallbacks=rest[1:])
        address += f"&default={quote(behind, safe='')}"
    return address


def proxied_origin(address: str | None) -> str:
    """The origin address a `proxied_image` result was made from, or "" for
    anything else — what a page that re-addresses a picture it was handed reads
    back, rather than carrying a second copy of the origin beside the proxied
    one (app/metadata/pictures.py's CardPictures)."""
    text = str(address or "")
    if not text.startswith(_IMAGE_PROXY):
        return ""
    found = parse_qs(urlsplit(text).query).get("url")
    return found[0] if found else ""


class SourceNotModified(Exception):
    """A source has confirmed that nothing it would return has changed.

    NOT A FAILURE, AND THE DISTINCTION IS THE WHOLE REASON IT IS ITS OWN TYPE.
    `SourceUnavailable` means "could not answer" and leaves a span partial;
    this means "answered, and the answer is the one you already stored". A
    caller keeps its rows, advances its schedule, and reports the source as
    having replied.

    It exists because a conditional GET's 304 carries no body. Under a design
    that stored the body beside the validator the distinction never surfaced --
    a 304 was served from the stored copy and looked like an ordinary answer.
    Storing only the validator is what makes "unchanged" something the caller
    has to be told rather than something the transport can hide.
    """


class SourceUnavailable(Exception):
    """A source could not answer. THE app-wide degradation contract, stated once
    and named by nobody in particular.

    Each source's own error type derives from this — `TraktError`,
    `SimklError` — so a caller that genuinely wants to handle one service's
    failure specifically still can, while a caller that reads TWO sources and has
    to carry on with whichever answered has something to catch that does not name
    either of them. Without it, the tracker would need one `except` clause per
    registered source, which is exactly the shape a registry exists to prevent.

    `status` is the HTTP status where there was one, and None where the failure
    never got that far.
    """

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class SourcePending(SourceUnavailable):
    """A source WILL answer for this window, but its answer is still being worked
    out behind the request — and `ready` says when it can be read.

    WHAT IT IS FOR. Some answers cannot be read off one listing: TMDB publishes
    no season-premieres calendar, so its answer is DERIVED from every show airing
    that week, a few hundred lookups measured at tens of seconds per week cold.
    A fill a reader is waiting on must not wait for that, so the source starts
    the work, raises this at once, and the caller stores what everybody else
    said. `ready` is an awaitable that finishes when the answer can be read (a
    fetch of the same window then returns it) and raises when the work failed.

    A SourceUnavailable, so a caller that does not know the difference treats the
    source as one that could not answer, which is the safe reading. The calendar
    cache knows it (app/calendar/cache.py): it records the source as asked and
    not yet answered, does not call that a failure, and fills the window again
    for that source alone once `ready` finishes.
    """

    def __init__(self, message: str, ready):
        super().__init__(message)
        self.ready = ready


class Media(StrEnum):
    """The two kinds of title this app deals in.

    A StrEnum rather than bare strings so the closed set is stated once, while
    each member still IS the string the database columns, the JSON payloads and
    the provider response keys hold — no conversion layer, and no way to store
    `Media.SHOW` by accident.
    """
    SHOW = "show"
    MOVIE = "movie"


def parse_media(value: Any, default: Media | None = None) -> Media:
    """A client-supplied media type, or a raised refusal. `default` applies only
    when the value is absent entirely, never when it is present and wrong."""
    if value in (None, "") and default is not None:
        return default
    try:
        return Media(value)
    except ValueError:
        raise ValueError(f"Unknown media type {value!r}.") from None


class Source(StrEnum):
    """Which service produced a record.

    An enum rather than a bare string because this value is written into
    `Item.source` by every provider and read back to decide who to ask for a
    detail lookup — a typo in either half would produce a record that silently
    belongs to nobody. With several members that is no longer hypothetical: the
    same title can arrive from more than one, and which one a given field came
    from is a fact the reader has to be able to state.

    THE DECLARATION ORDER IS THE APP'S ONE ORDER, and every registry walk reads
    it: who describes a title (the details panel AND the tracker's season
    totals, app/providers/detail_source.py), whose value a card shows for a
    viewer who has stated no preference (app/calendar/resolve.py), whose artwork
    is tried first (app/media/posters.py), and which service a list of them names
    first. A viewer's own metadata order still wins for that viewer; this is the
    order for everybody who has not stated one.

    TMDB IS FIRST because it is the widest catalogue of the three and the one
    whose ids every other service already states: a title Trakt or Simkl lists
    almost always carries a tmdb id, so leading with TMDB gives every title one
    describer and one numbering, and leaves Trakt and Simkl to answer what TMDB
    does not know or holds no episodes of (detail_source.for_season). It keeps no
    watch history, so it is never a tracker source.
    """
    TMDB = "tmdb"
    TRAKT = "trakt"
    SIMKL = "simkl"


# The id namespaces an Item may carry, and the only keys `Item.ids` uses. These
# name an ID SPACE, not a provider: `tmdb` means "this title's id at TMDB",
# which two different sources can both supply and agree on. That is the property
# that lets the same title arriving from two services be recognized as one.
#
# A SLUG IS NAMESPACED PER SERVICE, unlike every shared id beside it, and for the
# same reason `trakt` and `simkl` are: it is a name you CALL one service with,
# and the two services do not agree on it. Trakt writes `the-traitors-2023` where
# Simkl writes `the-traitors`. A single `slug` key made the two collide in any
# merged id map — whichever service wrote last won — and BOTH links built from it
# were then wrong half the time, Trakt's as readily as Simkl's.
#
# THE BARE `slug` IS STILL A KEY HERE, BUT ONLY IN ONE SERVICE'S OWN PAYLOAD,
# where it is unambiguous: a Trakt record's slug is Trakt's, and the Trakt
# calendar addresses its records by it. Nothing stores it — the tracker's rows
# keep the namespaced pair only — and an id map merged from two services must
# not carry it (see app/metadata/ids.py's `canonical`).
ID_KEYS = ("trakt", "slug", "trakt_slug", "simkl", "simkl_slug",
           "tvdb", "tmdb", "imdb", "mal")


def collect_ids(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The subset of `raw` that ID_KEYS names, with empty values dropped.

    ABSENT KEYS ARE OMITTED RATHER THAN SET TO None, so `"tmdb" in item.ids`
    answers "is this title known to TMDB" without every reader also having to
    check for a None it was handed as a placeholder.
    """
    return {key: raw[key] for key in ID_KEYS if raw.get(key) not in (None, "")}


# ---------------------------------------------------------------------------
# Cross-source title identity
# ---------------------------------------------------------------------------
# The identity waterfall, first shared non-empty id wins. tmdb leads because it
# is the id both Trakt and Simkl expose AND the one that indexes TMDB artwork;
# tvdb is strong for TV, imdb is near-universal but weakest to match on, and mal
# is often the only id two services share for anime.
#
# THIS IS A SUBSET OF ID_KEYS, DELIBERATELY. `trakt`, `slug` and `simkl` are the
# ids you need to CALL a service, and they are the ones a second service does not
# have — so a row keyed on one of them would be two rows for one title the moment
# the same title arrived from somewhere else. What is left is the ids that name a
# title in a space nobody here owns, which is what makes them safe to key on.
MATCH_SOURCES = ("tmdb", "tvdb", "imdb", "mal")


def resolve_identity(ids: Mapping[str, Any]) -> tuple[str, str] | None:
    """THE identity waterfall: (match_source, match_id) for the first of
    MATCH_SOURCES this title is actually known in, or None when it is known in
    none of them and so cannot be told apart from another title of the same name.

    The id is stringified because imdb ids are not numbers and a column holding
    both has to hold text.
    """
    for source in MATCH_SOURCES:
        value = ids.get(source)
        if value not in (None, "", 0):
            return source, str(value)
    return None


@dataclass(frozen=True)
class ItemKey:
    """One title's identity, said without naming who told us about it.

    The same triple two of this app's features key their rows on, and the reason
    they can agree about what "the same title" means: whichever shared id space
    the waterfall landed in, plus the id in it. `str()` gives the flat
    "{media}:{match_source}:{match_id}" form used where one key has to travel as
    a single string — a dict key, an HTML id, a client-supplied item reference.
    """
    media: str
    match_source: str
    match_id: str

    def __str__(self) -> str:
        return f"{self.media}:{self.match_source}:{self.match_id}"


def item_key(media: str, match_source: str, match_id: str) -> str:
    """The flat string form of an ItemKey."""
    return str(ItemKey(media, match_source, match_id))


def parse_item_key(value: Any) -> ItemKey:
    """Parse a flat item key, raising rather than returning a sentinel a caller
    could forget to check.

    Split at most twice, because an imdb or mal id is opaque to us and may one day
    contain the separator; media and match_source never can, since both come from
    closed sets checked here.

    RAISES ValueError, not any one feature's refusal type: the two features that
    parse these keys answer a bad one differently (a board 400s with its own error
    class, the tracker with its own), and the parsing is the same either way.
    """
    if not isinstance(value, str):
        raise ValueError("Item keys must be strings.")
    parts = value.split(":", 2)
    if len(parts) != 3:
        raise ValueError(f"Malformed item key: {value!r}.")
    media, match_source, match_id = parts
    if media not in frozenset(Media):
        raise ValueError(f"Unknown media type {media!r}.")
    if match_source not in MATCH_SOURCES:
        raise ValueError(f"Unknown match source {match_source!r}.")
    if not match_id:
        raise ValueError("An item key needs a match id.")
    return ItemKey(media, match_source, match_id)


def resolve_key(media: Media | str, ids: Mapping[str, Any]) -> ItemKey | None:
    """The ItemKey for a title known by `ids`, or None when the waterfall found
    nothing to key on. Pairs the waterfall with the media type, because a TMDB id
    is namespaced per media kind — movie 550 and TV 550 are different titles."""
    identity = resolve_identity(ids)
    if identity is None:
        return None
    match_source, match_id = identity
    return ItemKey(str(media), match_source, match_id)


# The fields on `Record` that resolution writes and storage never does. See
# `Record.field_sources` for what they hold and `Record.to_dict` for why they are
# the one thing excluded from a stored record by name.
PROVENANCE_FIELDS = ("field_sources", "alternatives", "links", "listed_airings")


class ServiceLink(NamedTuple):
    """One service's page for a title a card draws, and whether that service
    LISTS the airing the card is drawn from — or only knows the title."""
    source: str
    url: str
    listed: bool


@dataclass
class Record:
    """One airing as a SOURCE describes it, said in a way that is true for
    everybody who might look at it.

    THIS IS WHAT THE CALENDAR CACHE STORES, and the reason it can be stored at
    all is that nothing on it depends on who is reading. `air_ts` is POSIX
    seconds — an absolute instant — and the four viewer-local spellings of that
    instant live on `Item` below, derived at read time by `render`. A record
    carrying "21:00" would be one viewer's 21:00 and would be wrong in the shared
    cache the moment a second timezone read it.

    `genres` ARE THE SOURCE'S RAW SLUGS, lowercase and hyphenated ("game-show"),
    NOT the title-cased display form. The per-viewer genre filter matches on the
    slug (app/calendar/filter.py says so), so a record holding "Game Show" would
    silently break every multi-word genre filter while leaving single-word ones
    working — which is about the hardest failure of this kind to notice. The
    title-casing happens in `render`, on the far side of the filter.

    NOT FROZEN: the calendar read path annotates the rendered items in place (day
    layout, per-viewer marks) and a frozen record would force a copy at each step
    for no safety anyone is currently relying on.

    Provenance is deliberately three fields rather than one provider's ids
    hoisted to the top level:
      `source`     which service produced THIS record,
      `ids`        every id space it named this title in (see collect_ids),
      `detail_url` the canonical page for it on that service.
    A top-level `trakt_id` would have to be either renamed or duplicated by the
    second source; `ids["trakt"]` does not.
    """
    # Provenance and identity.
    source: Source
    media: Media
    # The stable per-title key the app's own state is filed under: not-watching
    # marks, the is-new diff, the per-day counts. Provider-scoped by nature, so
    # it is whatever that provider can promise is stable for a title.
    id: str
    ids: dict[str, Any]
    detail_url: str
    title: str
    # The instant this airs, in POSIX seconds. The sort key, and the only time
    # fact a source has to supply.
    air_ts: float

    # WHETHER THAT INSTANT IS REALLY AN INSTANT. A movie's release is a calendar
    # FACT, not a moment: a film released on the 6th is released on the 6th
    # wherever you are. Trakt's `released` and every Simkl movie entry are plain
    # dates, and turning one into a UTC-midnight timestamp and then rendering it
    # in a viewer's timezone moves a UTC-8 viewer's release to the day before.
    # When this is set, `render` reads the date straight back out of `air_ts` in
    # UTC and does no conversion at all, so every viewer sees the date the source
    # published.
    date_only: bool = False

    # Everything below is genuinely optional: a source that does not carry it,
    # or a title that has none, leaves it at the default rather than inventing a
    # value the card would then render as fact.
    year: int | str = ""
    network: str = ""
    country: str = ""
    language: str = ""
    runtime: int | None = None
    status: str = ""
    rating: float | None = None
    # A THIRD PARTY'S SCORE, WHICH IS NOT A THIRD SPELLING OF `rating`. Trakt's
    # number and Simkl's are two audiences answering the same question, and the
    # card draws them side by side under each service's mark rather than
    # averaging them. IMDb's arrives THROUGH a source rather than from one this
    # app reads calendars from, so it competes with neither and is resolved as
    # its own field. Only Simkl reports it today; a record from a source that
    # does not carry it leaves this None, which is an absence like any other.
    imdb_rating: float | None = None
    genres: list[str] = field(default_factory=list)
    certification: str = ""
    overview: str = ""
    poster: str | None = None
    # Episode coordinates. Present on the show endpoints, absent on movies.
    episode_label: str | None = None   # "S02E05"
    episode_title: str = ""
    season: int | None = None
    episode_number: int | None = None
    # WHICH FINALE THE EPISODE IS (an EPISODE_MARKS key), on a calendar whose
    # cards say so (endpoints.Endpoint.marked) — "" everywhere else, and on
    # every record a service hands over: it is read from the title store.
    episode_mark: str = ""

    # SIMKL'S OWN "IS THIS ACTUALLY A FILM" ANSWER, carried on the record so
    # app/calendar/filter.py's read-time prune can act on it — see
    # prune_disguised_films there for the rule and app/providers/simkl/
    # titles.py's `_extract` for where the value comes from. Empty for every
    # record no enrichment has looked up yet (including every non-Simkl
    # source, which never sets this at all) and for the small serial formats
    # ("ona", "ova", "tv", "special") that must NOT be pruned; only "movie"
    # means "this is a film masquerading on a series endpoint".
    anime_type: str = ""

    # WHERE AND HOW THIS FILM IS BEING RELEASED, as {country: [release type]} —
    # TMDB's numbering (1 premiere, 2 limited theatrical, 3 theatrical,
    # 4 digital, 5 physical, 6 TV), which is what the service publishes. Read by
    # app/calendar/filter.py's release rule and by nothing else; see
    # app/providers/simkl/titles.py's `_release_types_by_country` for where the
    # value comes from and why the dates that sit beside these types in the
    # payload are deliberately not kept.
    #
    # NOT `country` PLURAL, AND NOT A REPLACEMENT FOR IT. `country` is where a
    # title was MADE and is one value; this is a list, it is about distribution,
    # and the two disagree constantly — a film made in France released only in
    # Brazil answers FR to one and BR to the other, and both are true.
    #
    # ONLY ENRICHMENT EVER SETS IT, so it never reaches a stored window: a
    # calendar file carries no release schedule, and `to_dict` omits an empty
    # default factory. That is the same reason `enriched` exists — the filter
    # must be able to tell "no release blocks" from "nobody has looked yet".
    release_types_by_country: dict[str, list[int]] = field(default_factory=dict)

    # TWO FACTS ONLY A CATALOGUE STATES — TMDB's keyword names (lower-case) and,
    # for a show, its type as a slug ("scripted", "talk-show") — read by
    # app/calendar/filter.py's keyword and show-type rules.
    #
    # NONE MEANS "THIS RECORD DOES NOT SAY", and it is not the same answer as an
    # empty value. Roughly six TMDB titles in ten have no keywords at all, so an
    # empty list from a description is a real answer an include filter judges,
    # while a service that never states keywords, or a listing nobody has
    # described yet, has no answer and is shown unjudged. `enriched` cannot carry
    # the difference: a Trakt record is enriched and says nothing about either.
    keywords: list[str] | None = None
    show_type: str | None = None

    # WHETHER genres/network/country/certification/runtime/status/overview ARE
    # REAL ANSWERS OR JUST THIS RECORD'S DEFAULTS. True for every source that
    # carries these fields on its calendar payload already (Trakt does, so it
    # never sets this). Simkl's calendar CDN files carry none of them — see
    # app/providers/simkl/calendar.py — so a Simkl record starts False and is
    # filled in by app/calendar/enrich.py's background drain; the per-viewer
    # genre/country/certification/network filter (app/calendar/filter.py) reads
    # this to tell "empty because there is nothing to say" apart from "empty
    # because we have not looked yet", and exempts the second rather than
    # judging it on values it cannot answer for.
    enriched: bool = True

    # WHO SUPPLIED WHAT, once several sources have described this airing.
    # {field: [source, ...]} for every field any of them filled in, the winner
    # first, and {field: {source: value}} for the ones where they filled it in
    # DIFFERENTLY — a value per thing they said, a difference of spelling being
    # none (app/calendar/resolve.py's `_distinct`), and a rating always.
    # Both are set by app/calendar/resolve.py and by nothing else, and both are
    # empty on a record only one source described — which is what keeps them free
    # for the overwhelming majority of instances, where they always will be.
    #
    # NOT STORED, AND THEY MUST NOT BECOME STORED. A record is what ONE source
    # said; these two are what several sources said WHEN COMPARED, which is an
    # answer that only exists after resolution has run, at read, over a window
    # filled without knowing who would read it. Writing them into a window would
    # be storing the comparison, and the whole reason resolution runs at read is
    # that a preference change must invalidate nothing. `to_dict` drops them for
    # the same reason it drops empty genres.
    field_sources: dict[str, list[str]] = field(default_factory=dict)
    alternatives: dict[str, dict[str, Any]] = field(default_factory=dict)

    # EVERY ID THE TITLE STORE KNOWS FOR THIS TITLE — each service's own as well
    # as the shared ones, whoever stated them (app/metadata/identity.py's row) —
    # set by the calendar's read beside the ids this service stated. NOT MERGED
    # INTO `ids`, and that is the point of a second field: `ids` is what this
    # SERVICE said and what a card is keyed and grouped by, and a service's own id
    # is that service's to state (identity.complete). This is only ever read to
    # ADDRESS a service — a card's button for a service that knows the title
    # though it does not list this airing (`links`).
    known_ids: dict[str, Any] = field(default_factory=dict)

    # [ServiceLink] — WHERE THIS TITLE LIVES AT EVERY SERVICE THAT KNOWS IT, in
    # declared order, each saying whether that service LISTED this airing or only
    # knows the title (its id is in `known_ids`).
    #
    # WHY IT IS NOT `detail_url` PLURAL AND WHY IT IS NOT A PREFERENCE. Exactly
    # one service is the card's — see app/calendar/resolve.py's SOURCE_FIELD, and
    # `detail_url` is one of the three fields that travel with it, because a page
    # on one service is not an answer another service gave. This is the other
    # thing a card knows: that every service that knows the title has a page for
    # it. It is a set of destinations, not a value anybody won, so no preference
    # orders it and resolution states no opinion about it — it is collected, in
    # declared source order, and offered.
    #
    # NOT STORED, for the same reason the two maps above are not: it exists only
    # after a card's records have been put together, which happens at read.
    links: list[ServiceLink] = field(default_factory=list)

    # {source: {"air_ts", "date_only"}} — WHEN EACH SERVICE THAT DESCRIBED THIS
    # AIRING SAYS IT AIRS. The card is drawn on ONE service's day — the viewer's
    # first, app/calendar/resolve.py's `resolve_airing` — and this is what lets
    # it say that the others gave a different one (`render`'s `air_choices`).
    # Not stored, for the reason the maps above are not.
    listed_airings: dict[str, dict[str, Any]] = field(default_factory=dict)

    # WHICH STORED EPISODE THIS LISTING IS FILED ON — "{title key}|{unit}", the
    # title store's episode row (app/metadata/episodes.py) — set by the
    # calendar's read and by nothing else. Listings sharing it are one episode,
    # and so one card (app/calendar/cache.py's `group_records`); a record with
    # none (one a service has just described, never stored) is a card of its
    # own. Not stored, and never compared across reads.
    card: str = ""

    def shown_source(self, field_name: str) -> str:
        """Which service's stored value this record is carrying for `field_name`.

        A REFERENCE TO A ROW, AND THAT IS WHAT IT IS FOR. A surface showing this
        record can name the service beside a field instead of sending the field's
        TEXT anywhere — a title, a poster address, a description that measured
        1,790 characters at its longest on one real database. The row is already
        stored under this title's key, so the server can read back exactly what
        the reader is looking at from one word.

        THREE CASES, ONE READING. Where the services disagreed, `alternatives`
        holds a value per thing they said and the one equal to what this record
        carries is the winner — the same comparison a card makes to decide which
        service's mark to draw beside the field. Where they agreed — the same
        value, or the same said two ways ("Tokyo MX", "TOKYO MX";
        app/calendar/resolve.py's `_distinct`) — or only one of them spoke,
        `field_sources` names who spoke with the winner first, whose spelling is
        the one this record carries. Where neither map is populated — a group
        only one source described, which is every group on a single-source
        instance — that source is the answer.
        """
        stated = self.alternatives.get(field_name)
        if stated:
            current = getattr(self, field_name, None)
            for name, value in stated.items():
                if value == current:
                    return name
        return next(iter(self.field_sources.get(field_name) or ()), str(self.source))

    def to_dict(self) -> dict[str, Any]:
        """The JSON-safe form the cache stores.

        A FIELD SITTING AT ITS DEFAULT IS OMITTED, which is what makes
        `from_dict`'s defaults load-bearing rather than decorative: the common
        record has no certification, no language and no episode title, so the
        round trip is exercised on every single window rather than only when a
        new field is added. The enums are already strings (StrEnum), so they
        serialize as themselves.

        A FIELD WITH A DEFAULT FACTORY IS OMITTED WHEN IT IS EMPTY, which is the
        same rule said for the fields whose default cannot be compared against.
        An empty list is what `from_dict` builds when the key is absent, so
        writing one out says nothing and costs bytes in every stored window.

        THE PROVENANCE MAPS ARE OMITTED EVEN WHEN THEY ARE FULL, which is the one
        exclusion by name here and is not an optimization. They say what several
        sources said WHEN COMPARED — an answer that only exists after resolution
        has run, at read, for one account. A window is filled without knowing who
        will read it, so a comparison written into one would be one account's
        answer in a row served to everybody, and the next preference change would
        have to invalidate it. That is the exact coupling resolution runs at read
        to avoid.
        """
        out: dict[str, Any] = {}
        for f in fields(self):
            if f.name in PROVENANCE_FIELDS:
                continue
            value = getattr(self, f.name)
            if f.default is not MISSING_DEFAULT and value == f.default:
                continue
            if f.default_factory is not MISSING_DEFAULT and not value:
                continue
            out[f.name] = value
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Record":
        """A stored record, with EXPLICIT DEFAULTS FOR EVERY OPTIONAL FIELD.

        Caching normalized data means a normalizer change does not take effect
        until the window's TTL expires, and across a deploy there will be rows in
        the old shape sitting beside new ones. The version envelope
        (app/calendar/cache.py) handles a change big enough to invalidate; a
        field merely ADDED to this class has to be tolerated as missing, which is
        what this does. A row written before a field existed reads as a record
        that simply does not carry it.

        Raises for a row missing one of the fields that has no default — that row
        is not a record at all, and the caller treats the whole window as a miss.
        """
        kwargs: dict[str, Any] = {}
        for f in fields(cls):
            if f.name in data:
                kwargs[f.name] = data[f.name]
            elif f.default is MISSING_DEFAULT and f.default_factory is MISSING_DEFAULT:
                raise ValueError(f"A stored record is missing {f.name!r}.")
        kwargs["source"] = Source(kwargs["source"])
        kwargs["media"] = Media(kwargs["media"])
        kwargs["air_ts"] = float(kwargs["air_ts"])
        return cls(**kwargs)


@dataclass
class Item(Record):
    """A Record as ONE VIEWER sees it: the same facts, plus the four spellings of
    its air time in that viewer's timezone.

    A SUBCLASS RATHER THAN A SEPARATE TYPE, so every template, filter and share
    page that reads `item.title` or `item.genres` today reads it unchanged, and
    anything that only needs the source's facts can take a Record and be handed
    an Item. The four fields below are the whole difference, and `render` is the
    only thing that should ever set them.
    """
    air_date: str = ""      # YYYY-MM-DD, local
    air_display: str = ""   # "03 Jul 2026"
    air_time: str = ""      # "21:00"
    day_of_week: str = ""   # "Friday"
    # THE GENRES AS THEY ARE MATCHED, beside `genres` as they are SHOWN. The
    # display form is lossy in the one direction that matters: "Game Show" cannot
    # be turned back into "game-show" by any rule this app should rely on, and a
    # filter spec is written in slugs. Anything that offers to FILTER on a genre
    # a card is drawing needs the slug the card was drawn from, so it is carried
    # rather than reconstructed — see app/calendar/filter.py's own warning that
    # matching the display form breaks every multi-word genre while leaving
    # single-word ones working.
    genre_slugs: list[str] = field(default_factory=list)
    # [(service, "Fri 20 Nov 20:00")] — EVERY SERVICE'S DAY AND TIME, in this
    # viewer's zone, when the services that described this airing disagree about
    # either; empty when they agree, or only one spoke. The card draws them side
    # by side under each service's mark, the way it draws two ratings: which day
    # the card sits on is one service's answer, and the others are not lost.
    air_choices: list[tuple[str, str]] = field(default_factory=list)

    @property
    def airing_key(self) -> str:
        """THIS card, as something one out-of-band swap can address.

        `mark_key` is the TITLE's identity and is deliberately shared by every
        airing of it — that is what makes one mark apply to a show's whole month.
        So it cannot name a single card: a weekly show draws four or five of them
        and a daily one thirty, and marking the show has to redraw each, each
        with its own episode and its own time.

        A DIGEST RATHER THAN THE PARTS JOINED UP, and the reason is where this
        value ends up. It is written into an `hx-swap-oob` SELECTOR
        (`.card[data-airing='…']`), which htmx reads as a style and a selector
        split on the first space and which a quote would end early — and
        `mark_key` carries whatever a service spelled a slug with. Sixteen hex
        characters cannot contain either, whatever the title is called, so
        nothing has to escape anything. It is not a secret and not stable across
        releases; it only has to be the same on both sides of one request, which
        is why it is computed here and read from here by the card and by the
        route that redraws it.

        THE EPISODE IS IN IT AS WELL AS THE TIME because the all-episodes
        calendar can draw one show twice on one day, which _card.html's own
        anchor note records. Two cards sharing a key would swap as one.
        """
        parts = f"{self.mark_key}|{self.air_date}|{self.air_time}|{self.season}|{self.episode_number}"
        return hashlib.blake2s(parts.encode("utf-8"), digest_size=8).hexdigest()

    @property
    def mark_key(self) -> str:
        """This card's identity, said without naming who described it.

        WHY IT IS NOT `id`. `Record.id` is the SOURCE's own id, and a card is a
        merged group — so which id it carries depends on whose description won,
        which depends on the viewer's own preference. Anything keyed on that
        moves when the preference moves. Observed: a viewer with `the-game`
        marked not-watching saw the show reappear on reordering their sources,
        because the card's id became Trakt's `the-game-2025` and the mark was
        filed under Simkl's spelling. One title, two ids, and a per-viewer
        setting deciding which one a per-viewer mark had to match.

        THE SAME WATERFALL THE GROUPING USES (`resolve_key`), so a card's
        identity and the grouping's idea of "the same title" cannot disagree —
        they are one answer. A title the waterfall cannot key falls back to its
        source and id, which is safe precisely because such a title never merges
        with anything: there is only one description of it to prefer.
        """
        identity = resolve_key(self.media, self.ids)
        return str(identity) if identity is not None else f"{self.source}:{self.id}"

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def epoch_seconds(moment: datetime) -> float:
    """A moment as POSIX seconds, for ANY date, and treating a naive one as UTC.

    THE INVERSE OF `epoch_moment` AND IT EXISTS FOR THE SAME REASON. Python's
    `datetime.timestamp()` is pure arithmetic on an AWARE datetime and a call
    into the platform's C library on a NAIVE one — where Windows refuses
    anything before 1970 with OSError [Errno 22]. A feed that states a date with
    no zone therefore worked for everything modern and took the request down for
    a title from the sixties, which is exactly how this surfaced: a search for
    "picard" reached Star Trek's 1966 seasons.

    A NAIVE MOMENT IS READ AS UTC, which is what every caller here means by one:
    these are calendar files whose instants are already UTC-stated, and the one
    source that expresses times in a fixed offset deliberately keeps only the
    day (see the Simkl package's own episode reader).
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (moment - _EPOCH).total_seconds()


def epoch_moment(air_ts) -> datetime:
    """A record's air time as a UTC instant, for ANY value it can hold.

    NOT `datetime.fromtimestamp`, AND THAT IS THE WHOLE POINT. On Windows that
    function hands the value to the platform C library, which REFUSES anything
    before 1970 with OSError [Errno 22] — so a title that first aired in 1969
    crashed the request rather than rendering. It reached production through the
    calendar search: a catalogue lookup answers for whatever a service knows,
    and services know about television older than the epoch.

    ARITHMETIC ON A FIXED EPOCH IS PURE PYTHON and has no such range. It agrees
    with `fromtimestamp` exactly wherever `fromtimestamp` works, so this is a
    widening rather than a change: every caller converting a record's air time
    should use it, because "which years can this app display" must not depend on
    which operating system it is running on.
    """
    return _EPOCH + timedelta(seconds=float(air_ts))



# HOW A DAY IS WRITTEN FOR A READER: a card's date and every episode row in a
# details panel, whichever service dated it — one spelling, so two lists read
# alike.
AIR_DISPLAY = "%d %b %Y"


def genre_label(slug: str) -> str:
    """A genre's slug in its display form ("game-show" -> "Game Show"). Every
    service stores slugs, because filters match on them; this is the one reading
    of them a person sees — a card, a details panel's chips."""
    return str(slug).replace("-", " ").title()


def status_label(status: str) -> str:
    """A title's status as a details panel draws it ("returning series" ->
    "Returning Series"), from the lower-case word a service's row stores."""
    return str(status or "").replace("_", " ").title()


# THE ONE STATUS VOCABULARY — Trakt's words, lower-cased, which is what TMDB's
# reader maps its own onto (app/providers/tmdb/normalize.py's STATUS_WORDS) and
# what a stored row and the details panel already speak. A service with words of
# its own says what each may mean in these (`Provider.status_means`), so two
# services' statuses can be compared without either being read as the other.
STATUS_WORDS = frozenset({
    "returning series", "in production", "planned", "pilot", "ended", "canceled",
    "released", "post production", "rumored",
})


def status_spoken(status: str) -> frozenset[str]:
    """`Provider.status_means` for a service that speaks STATUS_WORDS: its word,
    folded, and nothing else — a word outside the vocabulary means only itself."""
    word = " ".join(str(status or "").split()).casefold()
    return frozenset({word}) if word else frozenset()


# AN EPISODE'S PLACE IN ITS SEASON THAT A DETAILS PANEL MARKS, and how each
# reads. Services word it differently — TMDB's `episode_type` says "finale" and
# "mid_season", Trakt's "season_finale", "series_finale" and "mid_season_finale"
# — so each says which of these its own word is (`Provider.episode_mark`), and a
# word a service has not mapped marks nothing rather than being read as another
# service's.
EPISODE_MARKS: dict[str, str] = {"finale": "Finale", "mid_season_finale": "Mid-season finale"}


# WHAT KIND OF SHOW A TITLE IS — this app's slugs and how each reads. A catalogue
# that states a type maps its own words onto these (app/providers/tmdb/
# normalize.py's TMDB_SHOW_TYPES), and the show-type filter offers them as chips
# (app/calendar/vocab.py). One table, so a chip and a stored type cannot spell a
# type two ways.
SHOW_TYPES: dict[str, str] = {
    "scripted": "Scripted", "miniseries": "Miniseries", "reality": "Reality",
    "documentary": "Documentary", "talk-show": "Talk Show", "news": "News",
    "video": "Video",
}


def render(record: Record, tz: ZoneInfo) -> Item:
    """The Item one viewer sees for `record`.

    THE ONE PLACE A STORED RECORD BECOMES A RENDERED ONE. Two things happen here
    and nowhere else, because both are per-viewer or per-display and neither may
    be baked into the shared cache:

      - the four air-time fields are derived from `air_ts`, in `tz` — unless
        `date_only` is set, in which case the date is read back in UTC and no
        conversion happens at all (see Record.date_only for why a release date is
        not an instant);
      - the genre slugs become their display form ("game-show" -> "Game Show").
        This is after every filter has run, which is the entire reason it is here
        rather than in a normalizer.
      - the poster is addressed through the image proxy.

    WHY THE PROXY IS A RENDER STEP AND NOT A NORMALIZER ONE, which is a
    distinction worth stating because getting it wrong is invisible. What the
    services ask is that their CDN not be hotlinked BY A BROWSER; Trakt's wording
    is that images be "cached in your app or server", and a server-side download
    is that, not a breach of it. `Record.poster` is read by both — the card
    hotlinks it, and app/media/artwork.py files it in the poster registry that
    app/media/posters.py later DOWNLOADS from. Proxying at the normalizer sends
    this app's own download through somebody else's cache for no reason and
    stores a proxy address where the origin belongs, so the registry can no
    longer say where a picture came from. Proxying here reaches the browser and
    nothing else.
    """
    moment = local_moment(record.air_ts, record.date_only, tz)
    values = {f.name: getattr(record, f.name) for f in fields(Record)}
    slugs = [str(g) for g in record.genres]
    values["genres"] = [genre_label(g) for g in slugs]
    # BOTH SIDES OR NEITHER. `alternatives["poster"]` holds each service's own
    # address, and the card decides which service is on screen by asking which of
    # those the rendered poster EQUALS (see _card.html's `won_by`) — so proxying
    # one and not the other makes every card claim it does not know whose picture
    # it is showing. The source-swap control has the same problem one step later:
    # it swaps in a value straight out of this map, which would hotlink the very
    # CDN the proxy exists to keep this app off.
    values["poster"] = proxied_image(record.poster)
    if record.alternatives.get("poster"):
        values["alternatives"] = {
            **record.alternatives,
            "poster": {name: proxied_image(url)
                       for name, url in record.alternatives["poster"].items()},
        }
    return Item(
        **values,
        genre_slugs=slugs,
        air_date=moment.strftime("%Y-%m-%d"),
        air_display=moment.strftime(AIR_DISPLAY),
        # NO TIME FOR A DATE. A date-only record is pinned at UTC midnight so it
        # lands on its day for everyone, and that midnight is bookkeeping, not an
        # hour anybody named: printed, every film card and every day-only premiere
        # claimed to air at 00:00.
        air_time="" if record.date_only else moment.strftime("%H:%M"),
        day_of_week=moment.strftime("%A"),
        air_choices=_air_choices(record.listed_airings, tz),
    )


def local_moment(air_ts, date_only: bool, tz: ZoneInfo) -> datetime:
    """An instant in the viewer's zone — or, for a date, the date itself, read
    back in UTC where it was pinned and never converted (see Record.date_only).
    THE ONE ANSWER TO WHICH LOCAL DAY A CARD IS: `render` draws it, and
    app/calendar/query.py places a card on it before anything is drawn."""
    moment = epoch_moment(air_ts)
    return moment if date_only else moment.astimezone(tz)


def _air_choices(listed: Mapping[str, Mapping[str, Any]], tz: ZoneInfo) -> list[tuple[str, str]]:
    """Every service's day and time for one airing, in this viewer's zone, when
    they DISAGREE — a different day, or two different times; a service that
    gives only the date agrees with any time on it. Empty otherwise.

    HERE AND NOT AT RESOLUTION, because a disagreement is about the LOCAL day:
    01:00 UTC and 23:00 UTC the day before are one evening in New York and two
    days in Tokyo."""
    shown = []
    for name, airing in listed.items():
        date_only = bool(airing.get("date_only"))
        moment = local_moment(airing.get("air_ts") or 0, date_only, tz)
        shown.append((name, moment.strftime("%a %d %b"),
                      "" if date_only else moment.strftime("%H:%M")))
    days = {day for _name, day, _time in shown}
    times = {time for _name, _day, time in shown if time}
    if len(days) < 2 and len(times) < 2:
        return []
    return [(name, f"{day} {time}".rstrip()) for name, day, time in shown]


@dataclass(frozen=True)
class StoreColumns:
    """The columns a service's GROUP holds in each of the title store's three
    tables — one row per title, per season and per episode, every service's
    facts side by side, each column spelled `{source}_{name}` (app/db.py's
    MIGRATION_49 built them).

    A SERVICE HAS ONLY THE COLUMNS IT CAN STATE, and says which here, so the
    store never names a column for a service that never fills it and never reads
    one service's empty column as that service's answer. Each package's own
    declaration is the one place that fact is written: Simkl's catalogue states
    no cast and no homepage, Trakt's no anime format, only TMDB's keywords — and
    a service that starts stating a field is one ALTER TABLE and this.

    What every group holds whoever supplies it (which row it is, and its clocks)
    is spelled once below (`TITLE_KEEPING`, `SEASON_KEEPING`, `EPISODE_LISTING`,
    `EPISODE_KEEPING`); everything else a package lists word by word.
    tests/providers/test_protocol_conformance.py holds every registered service
    to a set for every table, and tests/kernel/test_title_store_migration.py
    holds the tables to exactly what is declared.
    """
    titles: frozenset[str] = frozenset()
    seasons: frozenset[str] = frozenset()
    episodes: frozenset[str] = frozenset()


# WHAT EVERY SERVICE'S GROUP OF A TITLE ROW HOLDS that is not something the
# service said: its own id for the title (NULL where the service has no group —
# the group's presence, with `fetched_at`), the ids it stated, the address of
# its page, the title folded for search, whether a description has answered
# for it, and its clocks — `fetched_at` the age of its OLDEST word, which a
# service's storage ceiling is read from.
TITLE_KEEPING = frozenset({"id", "ids_json", "detail_url", "title_fold", "enriched",
                           "fetched_at", "stale_after", "failed_at", "fail_count"})
# A season's: its clocks (`fetched_at` NULL where the service has no group).
SEASON_KEEPING = frozenset({"fetched_at", "stale_after", "failed_at", "fail_count"})
# AN EPISODE'S LISTING, for a service that publishes a calendar: the instant it
# lists the episode at, a bitmask of the calendars that instant is on (each
# Endpoint's `bit`) and of those it reached through a search rather than the
# feed, which half of the episode's coordinate the listing did NOT state (a
# listing naming an episode number and no season joins a numbered episode
# another service lists that day, and has to be able to leave it again), the
# label it spelled, when it was last stored, and every further instant the same
# service lists the episode at, each with masks of its own.
EPISODE_LISTING = frozenset({"air_ts", "date_only", "calendars", "searched", "unstated",
                             "label", "listed_at", "repeats_json"})
# An episode description's clocks (`fetched_at` 0 for a listing's stub nothing
# has described, NULL where the service has no description).
EPISODE_KEEPING = frozenset({"fetched_at", "stale_after"})


class Reach(StrEnum):
    """HOW FAR ONE ANSWER FOR A CALENDAR WINDOW SPEAKS — what a fill stores from
    it and what it takes off by it (app/calendar/cache.py's `answer_span`,
    app/calendar/entries.py's `store_span`). A declaration per source, because
    it is a fact about how that service publishes its calendar."""
    # EXACTLY THE WINDOW ASKED, and nothing past it. Trakt's calendar answers
    # entries weeks beyond the `days` it was given — a 7-day request has come
    # back carrying entries two months past its end — and those are no answer
    # about the later weeks: they are not every entry of them.
    WINDOW = "window"
    # EVERY DAY OF THE CALENDAR MONTHS THE WINDOW TOUCHES: a calendar published
    # as one file per month (Simkl's archive) answers a window by reading each
    # month's file whole, and is authoritative for every day of each it read.
    MONTHS = "months"



@dataclass(frozen=True)
class DrawnFrom:
    """A calendar a source LISTS WITHOUT PUBLISHING IT: its listings on another
    of its own calendars, kept where a second service's word about the episode
    says it belongs.

    Simkl publishes no finales — nothing in its calendar or catalogue flags one
    — but every episode it lists is on its All Episodes, and TMDB's season
    lists say which episode ends a season (`episode_type`). So Simkl's Season
    Finales are its All Episodes listings whose episode TMDB marks a finale or a
    mid-season finale (`Provider.episode_mark` into EPISODE_MARKS), read from
    the title store at READ (app/calendar/query.py's `read_rows`): nothing is
    fetched or stored for the calendar itself, and a mark learned later puts the
    card on the next read. The source fetches nothing for `endpoint`
    (`answers` stays False — no fill asks it, no coverage row is written for
    it); a read of `endpoint` makes the source's `listings_of` windows current
    instead (app/calendar/cache.py's `_span_views`).

    A DECLARATION, NEVER A FALLBACK: which service's word keeps a listing is
    named here, it keeps the listing whoever else lists the episode, and the
    source answers for its own listings alone.
    """
    endpoint: str        # the calendar listed this way
    listings_of: str     # the source's own calendar its listings come from
    marked_by: Source    # whose word about the episode keeps a listing


@dataclass(frozen=True)
class Capabilities:
    """What a source can be asked for, so a route can check instead of guessing.

    The alternative is every route growing a chain of if-source tests, which is
    exactly the shape this package exists to avoid: asking "can this source
    answer for this month?" stays one call however many sources are registered.
    """
    # The endpoints.ENDPOINTS keys this source answers. A source that has no
    # equivalent of, say, season finales simply omits that key.
    endpoints: frozenset[str]
    # The window around today this source's calendar reaches, in days, or None
    # for "no known bound". A calendar feed that only publishes a rolling window
    # cannot answer for last year, and the honest answer is better than an empty
    # month that reads as "nothing airs then".
    days_before: int | None
    days_after: int | None
    # Whether this source can reach the signed-in person's own data — watch
    # history, progress, ratings. False means it can populate a calendar but can
    # never back the tracker.
    private_user_data: bool
    # HOW LONG ANYTHING THIS SOURCE ANSWERED MAY BE KEPT after it was last
    # obtained, in seconds — a term of the service's own, which the title store's
    # sweep enforces on every row it holds (app/metadata/rows.py's
    # sweep_past_ceilings) — or None where the service sets none and this app's
    # own retention decides. REQUIRED, with no default: a service that forgot to
    # say would be kept for ever by omission, which is the one way to be wrong
    # about another party's terms that nothing would ever notice.
    retain_seconds: int | None
    # HOW FAR AN ANSWER FOR ONE CALENDAR WINDOW SPEAKS (`Reach`). REQUIRED, with
    # no default: claiming too little reach costs a request, claiming too much
    # takes listings off days the answer never spoke for, and which one a source
    # forgot would be decided by nobody.
    reach: Reach
    # Whether every search box asks this source WITHOUT anybody choosing it. A
    # source that is not is asked only when a viewer who has linked it adds it
    # ("also search …" — providers.for_search), with that viewer's own token. A
    # DECLARATION PER SOURCE rather than a name in the registry, so which
    # catalogue a box searches first is a fact each package states about itself
    # and never one service standing in for another.
    searched_by_default: bool = False
    # Whether a calendar listing this source stores SPARSE — `enriched=False`,
    # its network, status and certification unknown — is completed by DESCRIBING
    # the title through this source's own DetailPort: the title store's refresh
    # queue asks it for every such row (app/metadata/refresh.py's
    # `queue_listed`). A DECLARATION PER SOURCE, because how a sparse listing is
    # completed differs by service and is that service's fact: a listing that
    # arrives complete needs nothing, and one whose per-title read needs a
    # viewer's token is completed some other way (Simkl's, by
    # app/calendar/enrich.py's drain, which says why).
    describes_sparse_listings: bool = False
    # Whether what this source's own row in the title store says about a title
    # JOINS EVERY CALENDAR CARD OF THAT TITLE IT DOES NOT LIST — as a TITLE-ONLY
    # record, a further opinion on the card's facts (its certification, language,
    # network, genres, keywords) that is never a listing: it gives no card a day,
    # an episode or its attribution, and never puts a card on anybody's calendar
    # (app/calendar/cache.py's `with_title_only` holds what one may and may not
    # do). A DECLARATION PER SOURCE, so which catalogue describes every card is a
    # fact a package states about itself and never one service standing in for
    # another: a catalogue whose descriptions are its point declares it; a
    # service whose rows are what its own calendar listed has nothing to add to
    # a card it did not list.
    describes_every_card: bool = False
    # WHICH COLUMNS THIS SOURCE'S GROUP HAS in the title store's tables
    # (`StoreColumns`). Empty by default so a test double needs none; every
    # REGISTERED source declares a set for every table, which the conformance
    # test holds it to.
    store_columns: StoreColumns = StoreColumns()
    # CALENDARS THIS SOURCE LISTS WITHOUT PUBLISHING THEM (`DrawnFrom`), each
    # from another of its own calendars by another service's word. Never among
    # `endpoints`: nothing fetches them.
    drawn_from: tuple[DrawnFrom, ...] = ()

    def answers(self, endpoint_key: str) -> bool:
        """Whether this source PUBLISHES the calendar: a fill asks it."""
        return endpoint_key in self.endpoints

    def drawn(self, endpoint_key: str) -> DrawnFrom | None:
        """How this source lists a calendar it does not publish, or None."""
        return next((d for d in self.drawn_from if d.endpoint == endpoint_key), None)

    def authoritative(self, start: date, days: int) -> tuple[date, date]:
        """[first, after) — every day an answer for [start, start + days) is
        authoritative for (`reach`). An unknown reach is an error, never read as
        either of the others."""
        end = start + timedelta(days=days)
        if self.reach is Reach.WINDOW:
            return start, end
        if self.reach is Reach.MONTHS:
            last = end - timedelta(days=1)
            return (date(start.year, start.month, 1),
                    date(last.year + last.month // 12, last.month % 12 + 1, 1))
        raise ValueError(f"no rule for an answer whose reach is {self.reach!r}")

    def covers(self, day: date, *, today: date | None = None) -> bool:
        """Whether `day` falls inside this source's reachable window."""
        anchor = today or date.today()
        if self.days_before is not None and day < anchor - timedelta(days=self.days_before):
            return False
        if self.days_after is not None and day > anchor + timedelta(days=self.days_after):
            return False
        return True


class HistoryDeclaration(NamedTuple):
    """What a HISTORY SOURCE is — a service whose port reads one person's
    viewing, or the app's own record of plays made here — declared by the source
    and read by whatever stores or counts its plays, so no reader names a source
    to decide any of it (app/metadata/plays.py, providers.history_sources).

    `keeps_play_log`: every viewing is a play of its own (Trakt's history, a
    mark made here). A source that keeps ONE date per episode — Simkl's library,
    which cannot say how often — is a stand-in, never counted as "how many
    times".
    `has_remote_pass`: a pass reads the source's plays from a service. A source
    without one (plays made here) has no gate, no clock and no sweep row.
    `readable_back`: what the source holds can be read again from it, so a
    backup need not carry its plays; a source this app alone holds is backed up.
    `unknown_before`: epoch seconds UTC — a date the source reports before this
    is its way of saying "watched, day unknown" (Trakt dates such a play in
    1970, Simkl before 2000), stored as no date at all. None: every date it
    gives is one."""
    keeps_play_log: bool
    has_remote_pass: bool
    readable_back: bool
    unknown_before: int | None = None


class HistoryPlay(NamedTuple):
    """One play as a history source reports it — what a port's pass hands the
    store (app/metadata/plays.py, which calls it `Play`).

    `play_id` is the source's own spelling of the play: a log's own id for it, or
    `entry_play_id`'s spelling where the source keeps one date per episode and
    gives the play no id of its own. `own_id` is the source's own id for the
    title (rows.own_id's spelling) — None for a source with no ids of its own,
    whose play is found by its title alone. `season` / `number` are the episode
    as the source numbers it for that entry; `stated`, where the source itself
    says which episode of the TITLE it is (Simkl's per-episode tvdb coordinate for
    an entry that is one season of its title), is that. `title_key` is a key the
    caller already holds for the title — a play made here names the title it was
    made on. `watched_at` is epoch seconds UTC as the source gave it; the store
    decides whether it is a date (metadata.plays.known_date)."""
    play_id: str
    media: str
    watched_at: int | None
    ids: Mapping[str, Any] | None = None
    own_id: str | None = None
    season: int | None = None
    number: int | None = None
    stated: tuple[int, int] | None = None
    title_key: str | None = None


def entry_play_id(own_id: Any, season: int | None, number: int | None) -> str:
    """The play id of a source that keeps ONE date per episode and gives a play
    no id of its own: its entry and the episode as the ENTRY numbers it —
    '<own id>:S2E5', or '<own id>:film'. One row per episode, which is all such a
    source can say.

    THE STORE READS THE COORDINATE BACK FROM THIS SPELLING — app/metadata/
    plays.py's `_own_season` parses it in SQL to re-file a play whose season of
    its title it learns later — so it is spelled here, by the one function every
    port calls, and a change to it is a change to that parse."""
    if season is None and number is None:
        return f"{own_id}:film"
    return f"{own_id}:S{int(season)}E{int(number)}"


class PassMode(StrEnum):
    """Which pass over a source's history is being made — decided by the app from
    what it holds (app/distrakt/history_passes.py), never by the port.

    FIRST: the source's history read whole for the first time, RESUMABLE — what
    it writes stays written if it is cut short, and the next pass carries on.
    NEWS: the gated pass that keeps a stored history current — what changed
    since the last one, and only that.
    WHOLE: the viewer's "read my whole history again": read whole into memory,
    then stored as exactly what the source holds — not resumable, so cut short it
    has changed nothing."""
    FIRST = "first"
    NEWS = "news"
    WHOLE = "whole"


class HistorySink(Protocol):
    """WHERE A PASS WRITES, for one viewer and one source — what a port's pass is
    handed instead of a database, so the pass is the port's (only it knows its
    payloads, its pagination and its quota) and the store stays the app's.

    WHAT A WRITE IS TO THE TRACKER IS THE PASS MODE'S, NOT THE PORT'S: the sink
    was made for one pass, and a play it writes is news or history by that pass's
    mode alone. A port never says.

    A REPLACE IS BY THE SOURCE'S OWN ID FOR THE TITLE, keyed (media, own id): a
    title's re-read is a question the source answers about its own entry."""

    async def upsert(self, plays: Sequence[HistoryPlay]) -> None:
        """These plays, by play id — the rest of what is stored left alone."""
        ...

    async def replace_titles(self, titles: Mapping[tuple[str, str], Sequence[HistoryPlay]]) -> None:
        """Each title's plays made exactly these; an empty list removes them."""
        ...

    async def retire_absent(self, held: Collection[tuple[str, str]]) -> None:
        """Every stored title NOT in `held` — a complete read's whole answer to
        "what does this person's history hold" — has its plays removed. A read
        that names NONE of the stored titles is not believed and removes
        nothing."""
        ...

    async def newest(self) -> int | None:
        """When the newest dated play stored for this source was watched."""
        ...

    async def listed(self, held: Collection[str], *, whole: bool) -> None:
        """What the source's LIBRARY lists, by its own ids for the titles — a
        library holds titles nobody has played yet (a plan to watch), so this is
        not what the plays say. `whole`: the listing is the whole library, so a
        title absent from it is one the library no longer holds. A source with no
        library never calls this."""
        ...

    async def checkpoint(self, kept: Mapping[str, Any]) -> None:
        """Keep what the port keeps between passes (`kept`) NOW, part-way through
        a pass — a resumable read's resume point, written after the plays it
        speaks for."""
        ...


@runtime_checkable  # see the note on SyncPort below
class HistoryPassPort(Protocol):
    """A source whose history the app keeps a copy of, made current by a PASS
    the port runs: which calls, in what order, paced how, and what it keeps
    between passes are all the port's — the app hands it a sink, its own `kept`
    from last time, and the mode.

    WHAT IT KEEPS IS ITS OWN (`kept`, stored as watch_sweeps.port_json): a resume
    point, a gate's last answer, a previous count sweep — whatever its service
    needs to ask only for what changed. The app stores it and never reads it.

    A FAILURE RAISES (SourceUnavailable), AND WHAT WAS WRITTEN BEFORE IT STAYS:
    every write a pass makes is true on its own, so a pass cut short is a pass
    the next one finishes — and a pass that raises leaves `kept` as it was last
    checkpointed, so the next one asks again for what this one could not confirm.
    """

    async def pass_history(self, settings: Settings, sink: HistorySink,
                           kept: Mapping[str, Any] | None, *, mode: PassMode) -> dict:
        """Run one pass of `mode` through `sink`; return what to keep for the
        next. A NEWS pass is GATED: a source that says nothing has changed costs
        its one cheap call."""
        ...

    async def reread_title(self, settings: Settings, sink: HistorySink,
                           kept: Mapping[str, Any] | None, *, media: str,
                           own_id: str) -> dict:
        """Make ONE title's stored plays what the source holds now — the title
        the source calls `own_id` — through `sink`, whatever the gate says; return
        what to keep. What a viewer's "work this out again" and a title arriving
        on the tracker ask: the cheapest read that restates that title, which is
        the source's to know (a title's own history where it has one; otherwise
        its ordinary pass, ungated)."""
        ...


# runtime_checkable so the suite can isinstance-check a registered source against
# these declarations. It buys a MEMBER-PRESENCE check and nothing more — see
# tests/providers/test_protocol_conformance.py, which states that limit — but
# member presence is the direction that fails in production: adding a verb here
# and forgetting one source is an AttributeError on whichever source the user
# happens to have configured. Nothing in the app calls isinstance on these; the
# structural typing is still what production relies on.
@runtime_checkable
class SyncPort(Protocol):
    """The private, per-person reads a source must answer before it can back the
    tracker: what somebody has watched, when they watched it, and a cheap way to
    tell whether any of that has changed since last time.

    `history` DECLARES WHAT KIND OF HISTORY SOURCE IT IS (HistoryDeclaration) —
    a port answers for its own service, and every port must say it.

    ITS OWN PROTOCOL, not part of `Provider`, because the consumer and the
    failure story are different: the calendar degrades to "this month could not
    be read", while a tracker that cannot read your history has nothing to count
    at all. A source that only publishes a calendar implements none of this and
    says so by declaring `private_user_data=False`.

    THE SHOW ID THESE TAKE IS THE SOURCE'S OWN — the value a roster row carries
    as `trakt_id`, and what a second source would carry as `simkl_id`. It is
    deliberately NOT the shared match id the row is keyed on: you need the
    source's id to place the call and the shared id to file the answer, and
    conflating them is what makes a tracker single-source.

    The event and candidate shapes below are still the source's own payloads
    rather than a normalized record. Normalizing them is worth doing when there
    is a second set to normalize against; inventing the neutral shape from one
    example would be guessing.
    """

    history: HistoryDeclaration

    async def fetch_last_activities(self, settings: Settings) -> dict:
        """A small, fixed-size "last changed at" blob, independent of library
        size, that a sync can gate on so an unchanged history costs one call.

        THE SHAPE IS DECLARED HERE, and it is the one thing in this protocol that
        is not simply passed through:

            {"episodes": {"watched_at": <stamp|None>, "removed_at": <stamp|None>},
             "movies":   {"watched_at": <stamp|None>, "removed_at": <stamp|None>}}

        The gate compares the whole blob for equality and watches `removed_at`
        separately, because a removal is not a play and never appears in the
        history — so when one moves, cached progress has to be re-baselined
        rather than folded forward. Extra keys are ignored; a source that files
        its lists differently maps them onto these four AT ITS OWN BOUNDARY. It
        has to live here rather than in the one module that reads it, because
        every source has to uphold it and a rule written inside one reader is a
        claim the other implementers never see.
        """
        ...

    async def fetch_history(self, settings: Settings, start_at: str | None = None) -> list[dict]:
        """This person's watch EVENTS, optionally only those since `start_at`
        (YYYY-MM-DD). Re-seeing an event already applied must be harmless."""
        ...

    async def fetch_progress_details(self, settings: Settings,
                                     show_ids) -> dict[int, dict[int, dict[int, str]]]:
        """{show_id: {season: {episode: watched_at}}} for several shows at once.

        A batch call rather than one-per-show because pooling the connections is
        the source's business, not its caller's — the tracker baselines a whole
        roster at a time and should not have to hold a client to do it.

        AN ID THAT WAS ANSWERED ABOUT IS PRESENT; AN ID THAT COULD NOT BE READ IS
        ABSENT. That is the one thing this shape has to say beyond the counts, and
        it has to be said here because every implementation has to uphold it. An
        empty map against an id is a real answer — this person has seen none of
        that show — and the caller acts on it by retiring the seasons it had
        stored. A show whose own request failed has said nothing at all, and
        flattening the two into one empty map deletes watch history over a
        transient failure, one show at a time, with nothing on the page to say so.
        Absence therefore means "I have nothing to tell you about this one" and
        the caller leaves what it already knew alone.

        A REFUSED CREDENTIAL IS NOT ONE SHOW FAILING and must raise rather than
        emptying the answer, for the reason SourceUnavailable exists: it is true of
        every request that token will make, so tolerating it per show composes a
        whole roster of refusals into a library nobody has watched.
        """
        ...

    async def fetch_watched_progress(self, settings: Settings,
                                     since_days: int | None = None) -> list[dict]:
        """Recently-active seasons, as candidates for "you seem to be watching
        this". A recency signal, not a completion record."""
        ...

    def watched_progress_from(self, events: list[dict]) -> list[dict]:
        """The same seasons, aggregated out of events the caller already has, as
        [{ids, season, watched, title, network}]. Pure. Here so a caller that
        needs both the seasons and the films from one window can sweep the history
        once, and so reading a source's event shape stays the source's job."""
        ...

    def movie_plays_from(self, events: list[dict]) -> list[dict]:
        """The film plays in those same events, as
        [{ids, title, year, watched_at}]. Pure, for the same reason."""
        ...


class UnlistedSeasons(StrEnum):
    """WHAT A SOURCE'S SILENCE ABOUT A SEASON OF A TITLE IT HOLDS MEANS.

    Three answers, because a library payload can be making any of three different
    statements with the same absent season, and they are not degrees of one
    another:

      SILENT   the payload says nothing about seasons it did not list. Reading
               anything into the gap would be inventing an answer.
      ZERO     the payload lists only the seasons with watches in them, so a
               season it did not list is one the viewer has seen NONE of. A
               season both services have seen none of is an agreement at zero,
               and recording nothing for it renders that agreement as a claim
               only one service made.
      WATCHED  the payload says the whole title is finished and itemizes nothing,
               so every season of it has been seen in full. Reading THAT as a
               zero is the same mistake with the sign flipped, and it is the
               worse of the two: it claims a service reported none of a title
               that service reports as complete.

    A SOURCE DECIDES THIS PER ENTRY AND NOTHING ELSE MAY. Which of the three is
    true is a fact about one payload — often about one list within it, since a
    service can itemize the titles in progress and count the finished ones — so
    it is stated where the payload is read and travels on the entry. SILENT is
    the default because a source that has not thought about the question must
    come out too cautious rather than confidently wrong.
    """
    SILENT = "silent"
    ZERO = "zero"
    WATCHED = "watched"


class LibraryEntry(NamedTuple):
    """What one source holds about ONE title in somebody's library.

    `ids` is every id space that source named the title in, and it is what makes
    a library read worth more than a progress read: the caller learns the
    source's own id for a title it had no id for, as a BY-PRODUCT of the match
    rather than as its precondition.

    `seasons` is {season: {episode: watched_at}} — the same shape a per-show
    progress record returns, so a caller folds either in through one path. An
    empty map is a real answer: the source holds the title and has seen none of
    it.

    `unlisted_seasons` SAYS WHAT THE SEASONS NOT IN THAT MAP MEAN — see
    UnlistedSeasons above, which is where the three answers and the reason for
    each are written.

    IT IS A PROPERTY OF THE PAYLOAD, WHICH IS WHY IT RIDES ON THE ENTRY AND NOT ON
    THE READ. The claim is only ever about a title this source HOLDS; a title
    absent from the read has no entry, so there is nothing to consult and no way
    for a caller to extend the claim to one.

    A SOURCE THAT CLAIMS `WATCHED` STATES A FACT AND NOT A COUNT, deliberately. A
    service that reports a title as finished without itemizing it has no episode
    numbers and no per-episode dates to hand over, and a provider that
    manufactured them would be inventing a viewing history to fit a shape. How
    many episodes that is, is the CALLER's question — it is the side holding the
    season's total, because it is the side that renders "watched out of total".
    """
    ids: dict[str, Any]
    seasons: dict[int, dict[int, str]]
    unlisted_seasons: UnlistedSeasons = UnlistedSeasons.SILENT


class LibraryRead(NamedTuple):
    """One pass over a person's library at one source.

    `entries` is keyed by the FLAT ItemKey — `str(resolve_key(...))` — because
    that is the identity the app files its own rows under, and keying on it here
    is the whole reason a caller never needs a per-source id in order to ask.
    Shows only: a film is a play on a day rather than a count out of a total, and
    it arrives through `events` like any other play.

    `events` are the plays inside that same read, in the shape
    `SyncPort.fetch_history` returns, so one pull answers both questions instead
    of two pulls answering one each.

    `complete` says whether this read covered the WHOLE library. A partial read
    is what makes skipping unchanged lists safe: a title missing from a complete
    read is a title the source does not hold, while a title missing from a
    partial one says nothing at all and its caller must leave what it already
    knew alone.
    """
    entries: dict[str, LibraryEntry]
    events: list[dict]
    complete: bool


@runtime_checkable  # see the note on SyncPort above
class LibraryPort(Protocol):
    """A source that can hand over a person's WHOLE library in one read, keyed by
    the shared title identity.

    SEPARATE FROM SyncPort, AND OPTIONAL, because it is a different question
    rather than a bigger version of the same one. `SyncPort.fetch_progress_details`
    asks "what has this person seen of the titles I can already name to you",
    which needs the source's own id for every title before it can be placed. This
    asks "what does this person's library say", and answers about titles the
    caller could not have named — which is the only way a roster built entirely
    from one service ever learns what a second service holds. A source with no
    endpoint that returns a whole library simply does not implement this and its
    caller keeps asking per title.

    THE IDENTITY RULE IS NOT RESTATED HERE OR IN ANY IMPLEMENTATION. `resolve_key`
    above is the one waterfall; an implementation runs its own payload's ids
    through it and nothing more. What an implementation DOES own is the payload
    shape — which field carries which id, and how its lists are spelled.
    """

    async def fetch_library(self, settings: Settings, *, start_at: str | None = None,
                            activities: dict | None = None,
                            since: dict | None = None) -> LibraryRead:
        """This person's library, and the plays inside it since `start_at`.

        `activities` is what this source's own `fetch_last_activities` returned
        for THIS pass, and `since` is what it returned at the end of the last
        successful one, or None. BOTH ARE OPAQUE TO THE CALLER — it hands back
        what the source gave it and reads nothing out of them. A source that
        publishes per-list change stamps uses the pair to read only the lists
        that moved and to skip one that has never been used at all, and says so
        by returning `complete=False`. A source that cannot tell ignores both,
        reads everything, and returns `complete=True`; that is why the default
        for both is None and why neither is required.
        """
        ...


class PlayCounts(NamedTuple):
    """How many plays a source has recorded against each title it holds for one
    person, keyed by THAT SOURCE'S OWN ID as a string.

    A COUNTER, NOT A WATCH RECORD, and the difference is the whole point. It says
    nothing about which episodes were seen — it cannot, and a source offering this
    typically has no cheap read that could. What it is for is telling a caller
    WHICH titles to ask about properly, so a re-baseline costs one call per title
    that actually moved rather than one per title ever tracked.

    IT HAS TO MOVE IN BOTH DIRECTIONS OR IT IS USELESS HERE. Measured against a
    live account by removing a season's plays and then re-marking them: the count
    fell and rose with the watched set, while the "last updated" stamp beside it
    moved only on the addition. A change detector keyed on a stamp like that
    silently misses every removal, which is the exact defect this exists to catch,
    reintroduced one layer down.

    The id is a STRING because it is a dict key that gets stored as JSON, where a
    number could not be one, and because the caller compares it against ids that
    arrive from storage in either form.

    `complete` says whether the sweep covered the whole listing. A partial sweep
    may say what it FOUND and may never be read for what is missing: a title
    absent from a page that was never fetched is indistinguishable from a title
    with no plays left, and only the second is a removal.
    """
    counts: dict[str, int]
    complete: bool


@runtime_checkable  # see the note on SyncPort above
class PlayCountPort(Protocol):
    """A source that can say, cheaply and for the whole library at once, which
    titles a person's watch record has MOVED for.

    A THIRD OPTIONAL PROTOCOL, beside SyncPort and LibraryPort, because it is a
    third question rather than a smaller version of either. LibraryPort answers
    "what does this person's library say", per episode, and a source that can do
    that needs nothing here — re-reading a list it holds re-states what it holds,
    so a removal inside one corrects itself. This answers only "what changed", and
    it exists for the source whose whole-library read carries no episodes at all:
    without it, the only way to find out what moved is to ask about every title,
    which is one call each and grows with everything ever tracked.

    A source that can answer neither is asked per title exactly as before.
    """

    async def fetch_play_counts(self, settings: Settings) -> PlayCounts:
        """Every title this person has plays against, and how many.

        Must be cheap relative to asking per title — that is the only reason to
        implement it. A sweep that could read nothing at all raises rather than
        answering with an empty map, for the reason every read here does: an empty
        map means "every title you had plays for has lost them", which is a
        removal of the entire library.
        """
        ...


@runtime_checkable  # see the note on SyncPort above
class CalendarPort(Protocol):
    """A source that can say what airs in a stretch of days.

    A FOURTH PROTOCOL, beside SyncPort, LibraryPort and PlayCountPort, and
    deliberately not folded into any of them: this is the only one that answers a
    question about the WORLD rather than about one person, which is why it needs
    no token, why its answers are cached globally, and why a source that has
    nothing else to offer can still be registered for it.

    THE UNIT IS A WINDOW, NOT A MONTH. A start date and a day count is what the
    calendar cache stores and therefore what it asks for; a month is the thing a
    viewer looks at and is assembled from several windows, each shared between
    every viewer of every month that overlaps it.
    """

    def calendar_configured(self, settings: Settings) -> bool:
        """Whether this instance can read THIS SOURCE's calendar at all.

        THE SAME SHAPE `DetailPort.catalogue_configured` DRAWS, and on the PORT
        for a reason that is sharper here than anywhere else in this file: what a
        calendar costs to read differs per source more than any other question
        asked of a provider. Trakt's calendar authenticates with the instance's
        client id; another source's is a set of public files on a CDN that takes
        no credential of any kind. A predicate on the PROVIDER — `is_configured`
        or `catalogue_is_configured` — answers for the source as a whole and
        would therefore gate a calendar on a credential that calendar never
        sends, which is how an instance with a working public calendar came to be
        told it had no calendar source at all.

        NOT `is_configured`, WHICH IS THE PRIVATE QUESTION. A calendar read never
        uses a viewer's token — `calendar_sources` says so at length and then
        `for_calendar_sources` used to put that filter straight back — so the
        answer here is about the INSTANCE and never about who is looking.

        Must answer without a network call: it gates the call.
        """
        ...

    async def fetch_window(self, endpoint, settings: Settings,
                           start: date, days: int,
                           revalidate: bool = True) -> list["Record"]:
        """What this source says airs in [start, start + days), as Records.

        `revalidate=False` FORBIDS ANSWERING "unchanged". A source that caches a
        conditional-GET validator may normally raise SourceNotModified instead of
        re-deriving records — but that is only sound when the CALLER STILL HOLDS
        the rows it derived last time. A validator is per FILE while rows are per
        (endpoint, span), and several endpoints can read one file: the first to
        fill it records the validator, and every sibling then gets a 304 for a
        span it has nothing stored for. The caller knows which of those it is;
        this is how it says so. A source with no validators ignores it.

        NORMALIZING IS THE SOURCE'S JOB AND IS DECLARED HERE SO IT CAN ONLY BE
        DONE ONCE. The alternative — handing back a payload for somebody else to
        interpret — means the interpreting side learns every source's field
        layout, which is exactly what stops a third source being an addition
        rather than an edit.

        `endpoint` is one of app/endpoints.py's source-neutral calendar keys; a
        source that cannot answer it says so through `Capabilities.endpoints` and
        is never asked. Raises SourceUnavailable when the source could not be
        read at all — the caller degrades one source, or one window, rather than
        failing a month.

        A SOURCE MAY RETURN MORE THAN IT WAS ASKED FOR and the caller trims:
        Trakt treats `days` as a floor rather than a ceiling (measured — a 7-day
        window came back carrying entries two months past its end), so the bound
        is a request, not a promise.
        """
        ...


class SeasonsAnswer(NamedTuple):
    """The season picker's whole answer for one title, from one per-title lookup.

    THREE FACTS, ONE VERB, BECAUSE ONE LOOKUP ANSWERS ALL THREE ON THE SOURCE
    THAT NEEDS THEM. A season-title source (Simkl, for anime) states its own
    season and every shared id it knows on the SAME per-title record its season
    list already has to be read from — so a search hit that source left bare of
    a shared id is resolved at the one moment resolving it is free, and a hit
    that already names its season skips a picker with nothing left to ask. A
    caller that wanted this as two verbs would pay for the same lookup twice.

    `seasons` is [{season, episode_count, first_aired, name, poster}] — a show's
    seasons this source has populated with episodes, for a picker to offer.
    Empty for a source or a media kind that has none to offer (a movie, or a
    lookup that found nothing). `first_aired` is the season's premiere as the
    source states it — a full ISO instant from Trakt, a bare YYYY-MM-DD from
    Simkl (its earliest dated episode) — and "" when the source has not dated
    it; a date in the future is a season announced but not yet aired. `name` is
    the season's own title where it has one ("" where the source only restates
    the number, or states none), and `poster` its own artwork as an ORIGIN
    address, "" where the source publishes none — the caller proxies it.

    `named_season` is the season THIS hit's own per-title record already names,
    or None — either because the source never says a hit is one season of a
    larger show (Trakt, always), or because a season-title's own mapping is
    missing or names more than one season of the show it belongs to. AN
    AMBIGUOUS MAPPING IS NOT GUESSED AT: it comes back as None, exactly like no
    mapping at all, and a caller falls back to `seasons` and lets somebody
    choose — see the Simkl implementation for what "missing or ambiguous"
    means against its actual payload.

    `ids` IS collect_ids()-FILTERED, AND IT IS ONLY WHAT THIS LOOKUP SURFACED —
    not a caller's own id map merged in, because this function does not have
    one to merge with. Empty for a source whose search hit already carries
    every shared id it will ever have (Trakt, measured), which makes unioning
    it into whatever a caller already knew a no-op rather than a special case.

    `network` IS THE SAME BARGAIN AS `ids`, FOR THE SAME REASON: what this ONE
    lookup surfaced, "" where the source did not say or where its search hit
    already carried it (Trakt, measured). It is on this answer rather than
    fetched separately because a source whose search hit has no network
    (Simkl, measured) does carry one on the per-title record the season list
    is read from anyway — and a caller with only that source has no other
    source to fill the gap from, which is how a show added by hand reached a
    roster with no network at all.
    """
    seasons: list[dict]
    named_season: int | None
    ids: dict[str, Any]
    network: str


# HOW MANY OF A TITLE'S CAST THE DETAILS PANEL DRAWS, whichever service names
# them — one number, because one panel draws every service's answer.
# TWENTY, BECAUSE THE GRID IS FIVE WIDE. The cap is this app's own — a season's
# cast runs to 118 on some titles and the panel is not a filmography — and it was
# 16, which left the last row three short of full at the default width. Four rows
# of five fills the grid; anything under a full row reads as the list having been
# cut off mid-thought rather than deliberately bounded.
CAST_SHOWN = 20


class TitleFacts(NamedTuple):
    """A title's name and network as one service states them (see
    DetailPort.fetch_title_facts). "" where the service does not say.

    `network_from` names ANOTHER service where the network was that one's — a
    caller that asked the next service for a network the first left blank
    (app/distrakt/live.py's title_facts) — and is "" where the network is the
    same service's as the title, which is every port's own answer. The title
    store files each word under the service that said it."""
    title: str
    network: str
    network_from: str = ""


class VideoKind(StrEnum):
    """What a video is, in ONE vocabulary whoever listed it.

    Trakt states a type on every video and these are its values, measured across
    the titles on a live calendar. Simkl states only a free-text name, so its
    entries are read into this set by the Simkl package and land on VIDEO when the
    name says neither "trailer" nor "teaser" — an honest "a video" rather than a
    guess at which of the finer kinds it is.
    """
    TRAILER = "trailer"
    TEASER = "teaser"
    CLIP = "clip"
    FEATURETTE = "featurette"
    BEHIND_THE_SCENES = "behind the scenes"
    OPENING_CREDITS = "opening credits"
    VIDEO = "video"

    @classmethod
    def read(cls, value: Any) -> "VideoKind":
        """`value` as a member, or VIDEO for anything this set does not name —
        a type a service adds tomorrow is still a video today."""
        try:
            return cls(str(value or "").strip().lower())
        except ValueError:
            return cls.VIDEO


class Video(NamedTuple):
    """One video a service lists for a TITLE (never a season: neither service
    lists any per season — Trakt's season video lists were empty for every show
    probed — so the panel treats a title's videos the way it always treated its
    trailer).

    `site` is where it is hosted ("youtube", "vimeo"), lowercased. `video_id` is
    the YouTube id app/youtube.py read out of what the service sent, and "" for
    anything hosted elsewhere; a YouTube entry naming no readable video is not a
    Video at all, because an offered video that goes nowhere is worse than none.
    `url` is the video's own page — what a link out opens.

    `official` and `published` are None where the service does not say (Simkl
    says neither). `sources` names every service that listed this video, which
    is one until app/providers/videos.py pools several services' lists.
    """
    site: str
    video_id: str
    url: str
    title: str
    kind: VideoKind
    official: bool | None
    published: str | None
    sources: tuple[str, ...]

    @property
    def embeddable(self) -> bool:
        """Whether the panel can PLAY this in its own frame. YouTube only, and
        that is the Content-Security-Policy's decision rather than this type's:
        frame-src admits YouTube's no-cookie host and nothing else (app/csp.py),
        so anything hosted elsewhere is a link out."""
        return self.site == "youtube" and bool(self.video_id)

    @property
    def key(self) -> tuple[str, str]:
        """What makes two services' entries the SAME video: the host and the
        video on it. Titles are no use — one service lists a video twice under
        two names, and the two services name one video differently."""
        return self.site, self.video_id or self.url


@runtime_checkable  # see the note on SyncPort above
class DetailPort(Protocol):
    """A source that can describe ONE TITLE as fully as it knows how — what the
    detail modal draws.

    A FIFTH PROTOCOL, and it exists now for the reason `Provider`'s own docstring
    below gives for keeping itself narrow: a detail lookup is a different
    consumer with a different degradation story from a calendar window, so it
    becomes its own protocol the moment a second source needs one. That moment
    has arrived — a title only one service listed has to be describable by that
    service or its card opens on nothing.

    LIKE CalendarPort, THIS ASKS ABOUT THE WORLD RATHER THAN ABOUT ONE PERSON.
    Every answer is identical for every viewer, which is why it caches globally
    and why a viewer who has linked nothing still gets one.

    THE ANSWER'S KEY SET IS THE SAME WHOEVER GIVES IT, and that is the whole
    reason this is a protocol rather than two functions the route branches
    between. One client-side renderer draws the modal, so a key present on only
    one source's answer would read as a template bug rather than as a lookup that
    source cannot make. A source with nothing to say for a key says it with an
    empty value — which is exactly what `cache_only` already produces on a source
    that CAN answer, so the renderer has always had to tolerate it.
    """

    def catalogue_configured(self, settings: Settings) -> bool:
        """Whether this instance can make this source's PUBLIC per-title reads.

        DELIBERATELY NOT `Provider.is_configured`, and the pair is the same split
        `Settings.trakt_catalogue_configured` draws beside `trakt_configured`:
        that one asks whether somebody's PRIVATE data can be read, which needs a
        token, and asking it in front of a public catalogue lookup makes an
        instance-wide, globally cached fact hinge on one account's credential.
        Two sources make the gap bigger rather than smaller — Simkl's catalogue
        takes a client id and no token at all, so an instance that has never
        issued a Simkl token can still describe every title Simkl listed.

        Must answer without a network call: it gates the call.
        """
        ...

    async def fetch_details(self, settings: Settings, media, source_id,
                            season: int | None, *, cache_only: bool = False,
                            fresh: bool = False) -> dict:
        """One title, in THIS SOURCE's own id space, as the modal's field set.

        `source_id` is the id this source knows the title by — the value under
        this source's own name in a group's `ids` map — and never another
        service's, because a source cannot look a title up by an id it does not
        issue.

        `cache_only=True` serves whatever is already cached and makes no outbound
        call, which is what the public share pages use so a visitor's click can
        never spend the owner's rate limit. Fields with nothing cached behind them
        come back empty and the modal renders around them. `fresh=True` is the
        opposite: what the response cache holds is not answer enough, and the
        service is asked again (revalidated where it states a validator) — what
        the title store's refresh asks with (app/metadata/refresh.py).

        THE ANSWER IS WHAT THE SERVICE SAID, NOT HOW A PAGE DRAWS IT, because the
        title store keeps it (app/metadata/descriptions.py) and every surface
        draws the stored copy: `poster` and each cast member's `headshot` are
        ORIGIN addresses, and each episode is {number, title, rating, overview,
        first_aired} with `first_aired` as the service spells it — an instant, or
        a bare day for a service that dates without timing. Proxying the pictures
        and writing the dates for a reader happen once, for every service,
        at app/providers/detail_source.py's `presented`.

        `videos` is THIS SERVICE's own list, as `Video`s, [] when it has none.
        What the panel plays is every service's lists pooled (see
        `fetch_videos` below and app/providers/detail_source.py), which is why
        the answer carries a list rather than one chosen trailer.

        `keywords` and `show_type` are the two facts only some services state
        (see Record.keywords): a list of keyword names and a show-type slug from
        a service that states them — empty when the title has none — and None
        from one that does not, so the store can tell "described, none" from
        "never said" (app/metadata/descriptions.py's `facts_known`).

        Four more only TMDB states today, each empty from a service that does
        not: `logo` (the title's name as artwork, an ORIGIN address, ""),
        `collection` (the film series a film belongs to, {"id", "name"}, {}),
        `next_episode` (the episode the service says airs next, {season, number,
        title, first_aired, episode_type} — a snapshot of when it answered — or
        None) and `season_videos` (the season's OWN videos beside the title's
        `videos`, [] without a season).
        """
        ...

    async def fetch_videos(self, settings: Settings, media, source_id, *,
                           cache_only: bool = False) -> list[Video]:
        """Every video THIS SERVICE lists for one title, in its own id space —
        the same list its `fetch_details` answer carries under `videos`.

        ITS OWN VERB so the panel can ask the service that is NOT describing a
        title for its list without paying for a whole description it would
        throw away. `cache_only=True` makes no outbound call, as everywhere in
        this protocol. A service with nothing to say answers [].
        """
        ...

    async def records_for(self, settings: Settings, source_id, media: Media,
                          moments) -> list[Record]:
        """Calendar Records for one title at the given air times, built by THIS
        SOURCE'S OWN calendar record builder.

        `moments` is `[(season, when)]`, where `when` is an ISO instant for a
        dated airing or a bare `YYYY-MM-DD` for one the source states as a
        calendar day; `season` is None for a film or for a title being placed by
        its own first-air date.

        WHY A PORT AND NOT A HELPER IN THE CALLER. The calendar search has to
        produce records for titles no calendar FEED listed, and it built them by
        hand from the detail projection — a second record builder. What followed
        was a slow drip of one-field bugs, every one the same shape: the payload
        carried it, the projection dropped it, and a row built here disagreed
        with a row built by the fill. first_aired, country, poster, ids,
        language, anime_type, release_types_by_country, and the genre SLUGS that
        every genre filter matches on, which had been silently storing display
        text. Asking the source to build its own record makes the whole class
        impossible rather than fixed one field at a time.

        A SOURCE WHOSE CALENDAR ROWS ARE SPARSE ANSWERS SPARSELY, honestly. Simkl's
        calendar files carry no genres, country or certification at all, so a
        record built from one comes back `enriched=False` exactly as a filled one
        does, and the caller runs it through the same enrichment the fill relies
        on. Returning a richer record here than the fill produces would be the
        same drift in the other direction.
        """
        ...

    async def fetch_season_summary(self, settings: Settings, source_id,
                                   season: int, media: Media, *,
                                   fresh: bool = False) -> dict:
        """ONE season reduced to the shape `app/providers/season.py` defines —
        total, cadence, premiere, finale, the started/finished flags and
        `air_dates` — in THIS SOURCE's own id space.

        `fresh=True` is the tracker's Refresh button: skip a cached answer and
        ask again. A source whose cached season is revalidated anyway, or whose
        episode list is on a clock a button press should not override, may
        ignore it and says so in its own implementation.

        THE TRACKER ASKS THROUGH THIS AND NEVER BY NAME. It used to pick between
        two packages' functions with an if on the service's name, which sent
        every answerer that was not the one it named to the other — so a third
        service would have been handed somebody else's id.

        A PORT BECAUSE THE ANSWER WAS ONLY REACHABLE FROM ONE SOURCE. Both
        packages have had this function with these exact keys for as long as the
        tracker has had tiles, and every caller reached the Trakt one by name.
        The calendar's own season line therefore appeared on a card only when the
        title happened to carry a Trakt id: a Simkl-only card could never show
        it, not because Simkl cannot answer but because nothing asked. Naming it
        here is what makes "which source answers for this title" the same
        question for a season summary as it already is for a description.

        `source_id` is the id this source knows the title by, never another
        service's, for the reason `fetch_details` gives above.

        Raises this source's own `SourceUnavailable` subclass on a genuine
        failure, and answers an EMPTY season (`season.empty_season`) for one that
        does not exist. Those are different answers and callers act on the
        difference — see the Trakt implementation for what conflating them cost.
        """
        ...

    async def fetch_title_facts(self, settings: Settings, source_id,
                                media: Media) -> "TitleFacts":
        """What THIS SOURCE calls the title `source_id` names, and who it says
        carried it — the two words a tracker row is filed with.

        A PORT BECAUSE EVERY WAY ONTO THE TRACKER HAS TO FILE THE SAME WORDS. A
        row used to carry whatever its path was handed — a calendar record's, a
        search hit's, a history event's (which names no network at all) — so one
        title arrived differently by different doors. The service that describes
        the row answers instead, through this.

        Empty strings where the source does not say. Raises this source's own
        SourceUnavailable subclass when it could not be asked.
        """
        ...

    async def fetch_seasons(self, settings: Settings, source_id, media: Media, *,
                            cached_only: bool = False, fresh: bool = False) -> SeasonsAnswer:
        """The season picker's answer for one title, in THIS SOURCE's own id
        space — see `SeasonsAnswer` for why the season list, a self-named
        season and newly-surfaced ids all come back from one call. `fresh` asks
        past the response cache, as `fetch_details` does.

        `source_id` is this source's own id for the title, the same value
        `fetch_details` takes it as and for the same reason: a source cannot
        look a title up by an id it does not issue.

        `cached_only=True` NEVER MAKES A CALL: it answers from what an identical
        request already stored, and answers nothing at all when that has gone.
        It is how a route acts on a result the page NAMES rather than hands over
        — the add flow re-reads the very search and the very season lookup the
        picker made moments before, so what gets stored is the service's own
        answer and never a field the browser sent back. Re-asking instead would
        turn an add into a search that nobody's budget ever sees.

        Raises this source's own `SourceUnavailable` subclass on a genuine
        failure — the same distinction every other port in this file draws
        between "asked and found nothing" and "could not be asked at all".
        """
        ...


class SearchHit(NamedTuple):
    """One title a catalogue search answered with — not a Record, because a
    search result is not an airing: it has no date, and the tracker's add
    flow is the only reader, so this carries what THAT flow needs and nothing
    a service happened to send.

    A NamedTuple rather than a dict for the same reason every other port's
    payload is declared (see this module's own docstring): two packages
    implement SearchPort and `tests/providers/test_protocol_conformance.py`
    can only hold them to one shape if the shape is stated somewhere.

    `source` AND `source_id` TRAVEL TOGETHER because a pick has to call back
    to the service that answered — the season list and the per-title
    resolution both come from a per-title lookup keyed on THAT source's own
    id, and a hit carries no id space every source shares to be found by
    instead. Carried rather than re-derived from which of `ids` happens to be
    present, which would be a guess dressed as a derivation.

    `season` IS None FOR EVERY HIT AT SEARCH TIME ON EVERY SOURCE MEASURED SO
    FAR — Trakt's search never returns a season, and Simkl's search hit
    carries no season either, even though Simkl's PER-TITLE record does (a
    season-title's season number lives one lookup deeper). It is on this
    shape anyway because a hit that IS a season, once a caller resolves one,
    needs somewhere honest to put that fact, and `None` still means exactly
    what it means everywhere else in this file: "this is the whole show."

    `network`, `runtime` AND `overview` ARE EMPTY WHEN A SOURCE DOES NOT SAY,
    not omitted — Simkl's search hit carries none of the three, measured live,
    while Trakt's carries all three. A caller merging several sources' answers
    for the same title can fill a gap from whichever source did say, the same
    rule `Record.enriched` exists for on the calendar side.

    `ids` IS collect_ids()-FILTERED, AND CARRIES THE WHOLE MAP. An id dropped
    here is one a later match against another service's search hit could not
    use — the same reasoning trakt/detail.py's `ids_map` states for its own
    per-title lookups, and it matters more here: a caller merging two sources'
    hits for one title dedupes and unions on exactly these ids.

    `poster` IS THE SERVICE'S OWN ADDRESS, NOT THE PROXY'S, and "" when the
    answer carried none — the same rule `Record.poster` follows, so whatever
    draws a hit proxies it through `proxied_image` at that one moment. Both
    services put a picture in the search answer itself, measured live
    2026-09-27: Simkl's every entry carries a poster path (15 of 15 across its
    tv, anime and film searches), and Trakt's carries `images` once the search
    asks for them — the same `extended=full,images` its calendar already asks.
    So a row can show one without a request per row.
    """
    source: Source
    source_id: str
    media: Media
    ids: dict
    title: str
    year: int | None
    season: int | None
    network: str
    runtime: int | None
    overview: str
    poster: str = ""


class SearchCatalogue(NamedTuple):
    """One catalogue a search port can be asked, as a box offers it: `key` is the
    name a request carries (a reference, unique app-wide — a service's own name,
    or a service's name and its sub-catalogue), `label` what a button says.

    A PORT MAY HOLD MORE THAN ONE because a service may keep separate catalogues
    that one query does not reach together — measured 2026-10-23, Simkl's
    /search/tv answers "frieren" and "kaiju no 8" with nothing, and its
    /search/anime with 3 and 5 — and a box searches each as its own source of
    results, with its own pages.
    """
    key: str
    label: str


# HOW MANY RESULTS ONE PAGE OF ANY CATALOGUE IS — one number, so every service a
# box asks answers alike and "more from <service>" means the same next step for
# each. TMDB's own page size, which it cannot be asked to change; the others are
# asked for it (Trakt's and Simkl's `limit`).
SEARCH_PAGE_SIZE = 20


class SearchPage(NamedTuple):
    """One page of one source's answer to a search: its hits, and whether the
    source holds a further page.

    `more` IS THE SOURCE'S OWN WORD, because only it knows how it pages — TMDB
    states its page count in the answer, while a source that answers a search
    whole says so by never having more. A box offers "more" from this and from
    nothing it could infer, such as a page happening to be full.
    """
    hits: list[SearchHit]
    more: bool = False


@runtime_checkable  # see the note on SyncPort above
class SearchPort(Protocol):
    """A source that can answer a free-text catalogue search — what the
    tracker's manual add flow asks before anything is picked.

    A SIXTH PROTOCOL, AND A NEW KIND OF QUESTION FROM DetailPort BESIDE IT.
    DetailPort describes ONE title a caller can already name; this is asked
    with nothing but a string and answers with however many titles might
    match it. Folding search into DetailPort would mean a source that can
    describe a title by id but cannot be searched — or the reverse — could
    not be registered honestly for the half it actually has.

    LIKE DetailPort AND CalendarPort, THIS ASKS ABOUT THE WORLD RATHER THAN
    ABOUT ONE PERSON, which is why `Provider.catalogue_is_configured` — not
    `is_configured` — is the credential that gates it. WHO IS ASKED is the
    registry's (providers.for_search): a source `searched_by_default`, and any
    other only for a viewer who has linked it and asked for it.
    """

    # Every catalogue this port can be searched by, the first being the one a
    # caller naming none gets. See SearchCatalogue.
    catalogues: tuple[SearchCatalogue, ...]

    async def search_titles(self, settings: Settings, media: Media, query: str, *,
                            page: int = 1, catalogue: str | None = None,
                            cached_only: bool = False) -> SearchPage:
        """Page `page` — SEARCH_PAGE_SIZE results — of the titles `catalogue`
        (one of this port's `catalogues`, by key; None for the first) matches
        `query` on, for `media`. An empty query answers an empty page without a
        call — there is nothing to ask a service for.

        `page` IS A NUMBER, NEVER A LIST OF RESULTS, so "more" travels as a
        reference, and `more` is the service's own word for a later page.

        `cached_only=True` NEVER MAKES A CALL: it answers from what an identical
        request already stored, and answers nothing at all when that has gone.
        It is how a route acts on a result the page NAMES rather than hands over
        — the add flow re-reads the very search and the very season lookup the
        picker made moments before, so what gets stored is the service's own
        answer and never a field the browser sent back. Re-asking instead would
        turn an add into a search that nobody's budget ever sees.

        RAISES THE SOURCE'S OWN SourceUnavailable SUBCLASS RATHER THAN
        RETURNING [] on a failure that is not "no matches" — a caller reading
        several sources needs to tell "this source found nothing" apart from
        "this source could not be asked", the same distinction every other
        port in this file draws, and collapsing them here would report a
        search that could not be made as a search that succeeded with an
        empty answer.
        """
        ...

    async def find_by_shared_id(self, settings: Settings, media: Media,
                                ids: dict) -> dict:
        """THIS SOURCE's ids for the title `ids` names — its own id, its own
        name for the title, and whatever shared ids it states — found by a
        SHARED id (MATCH_SOURCES), or {} when this source does not list it.

        WHY IT IS A PORT: a title reaches the tracker carrying whichever ids the
        path it came by happened to hold, and the same title arriving by two
        paths must be filed identically. So every arrival asks each source it
        is missing: "which of your titles is this tmdb/tvdb/imdb/mal id?"

        AN EXACT LOOKUP ON AN ID, NEVER A TITLE SEARCH, and the answer is taken
        only when the source's own record states the very id that was asked
        about. A wrong service id is worse than a missing one: it is never
        overwritten, and where the details layer prefers one service it shadows
        a correct id from the other for good.

        {} ("not listed") is an answer and may be re-asked on the source's own
        cadence; a failure to ask raises this source's SourceUnavailable
        subclass, so a caller never files "could not ask" as "not listed".
        """
        ...


# ---------------------------------------------------------------------------
# Writing to a person's own list at a service
# ---------------------------------------------------------------------------

# What a service holds for a title it holds nothing for, in every service's
# vocabulary. One spelling, because "none" is the one status every service
# shares and the one every undo rule turns on.
NOT_HELD = "none"


class WatchlistTitle(NamedTuple):
    """One SHOW, as the tracker names it to a service's list.

    A SHOW, NEVER A SEASON: a service's watchlist lists a title once, so the key
    is the show's identity and every season of it is the same write.

    `ids` is every id the tracker holds for the title, collect_ids()-filtered,
    so an implementation sends whichever of them its service resolves best —
    its own id where there is one, since a shared id can name more than one of
    its titles (Simkl files each anime season as its own title, and several
    share one TMDB id).
    """
    key: ItemKey
    ids: dict


class WatchlistHolding(NamedTuple):
    """What a service holds for one title, read from the service.

    `status` is THAT SERVICE'S OWN vocabulary — a service whose lists are
    statuses answers one of them, a plain watchlist answers "listed" — and
    NOT_HELD where it holds nothing. `watched` is whether anything of the title
    is watched there, which is what decides whether taking it away could take
    viewing history with it. `service_id` is the service's own id for the title
    where the read found it, None where it did not.
    """
    status: str
    watched: bool
    service_id: str | None


class WatchlistOutcome(StrEnum):
    """What became of one title in one write. The same set for every operation,
    so a caller maps it onto its own record of the write rather than learning a
    vocabulary per verb.

      WRITTEN    the write was made AND a read of the list afterwards shows it.
      ALREADY    the list already said what the write would have; nothing sent.
      KEPT       deliberately not touched: undoing it would have taken something
                 the viewer did themselves with it (see WatchlistPort.undo).
      NOT_FOUND  the service's answer named the title as unmatched.
      REFUSED    the service refused the title for a reason retrying at once
                 will not fix (a list at its size limit); the viewer making
                 room will, so the caller decides when to ask again.
      FAILED     anything else — including a write the service accepted whose
                 effect the read-back does not show. A status code proves
                 nothing on a service that answers success to paths that do
                 nothing, so an unconfirmed write is a failure, and may be
                 tried again.
    """
    WRITTEN = "written"
    ALREADY = "already"
    KEPT = "kept"
    NOT_FOUND = "not_found"
    REFUSED = "refused"
    FAILED = "failed"


class WatchlistResult(NamedTuple):
    """One title's answer from a write: what became of it, what the service held
    before (read at the moment of the write, which is what an undo later puts
    back), what it holds after, and the service's own id for it where known."""
    outcome: WatchlistOutcome
    status_before: str
    status_after: str
    service_id: str | None


class WatchlistUndo(NamedTuple):
    """One earlier write to take back: the title, and what the service held
    before the tracker wrote it — the only record of what to put back."""
    title: WatchlistTitle
    status_before: str


class WatchlistDrop(NamedTuple):
    """One show to take off a list because the viewer gave up on it, with what
    the tracker's own record says the service held BEFORE the tracker wrote it:
    `status_before` from a confirmed write (NOT_HELD when the tracker put it
    there), or None when the tracker has no confirmed write of it at this service
    — in which case whatever the list holds is the viewer's own doing.

    CARRIED TO EVERY PORT, ACTED ON BY THOSE WHOSE RULE NEEDS IT. Whether "the
    viewer put it there first" stops a drop is each service's answer (see
    WatchlistPort.drop), and only the tracker's record knows it — a list reads the
    same whoever added a title."""
    title: WatchlistTitle
    status_before: str | None


@runtime_checkable  # see the note on SyncPort above
class WatchlistPort(Protocol):
    """Writing the tracker's shows to a person's OWN list at a service, and
    taking those writes back.

    THE ONLY PORT IN THIS FILE THAT WRITES, and every rule below follows from a
    write reaching somebody's own list. A careless one moves a title the viewer
    put somewhere on purpose, and a service may answer success to a request that
    did nothing. So every implementation holds to three things:

      - EVERY OUTCOME IS READ FROM THE ANSWER'S BODY, never from its status.
      - EVERY WRITE IS CONFIRMED BY READING THE LIST BACK, once per batch, and a
        title the read-back does not show as written is FAILED, not WRITTEN.
      - WHAT THE SERVICE HELD BEFORE IS READ AT THE MOMENT OF THE WRITE and
        returned, because it is the only record an undo can restore.

    BATCHED: each verb takes every title at once and costs one write and two
    reads (before, after) however many titles there are, because these services
    rate-limit writes per second and hold a write lock per user.

    RESULTS ARE KEYED BY str(title.key). A title the verb had nothing to do for
    is still answered (ALREADY or KEPT), so a caller can rely on every title it
    passed coming back. An empty batch answers {} and makes no call.

    RAISES this source's SourceUnavailable subclass when the service could not
    be asked at all — before a write, or with a write whose answer never came —
    so a caller never records "could not ask" as a per-title outcome.
    """

    def list_url(self, account_id: str, account_name: str | None) -> str | None:
        """The address of the list this port writes to, on the service's own
        site, for the linked account `account_id` names (the identity row's
        provider_user_id) — `account_name` is the row's display name, for a site
        that addresses a person's pages by their name. None when the address
        cannot be made from what is held. Makes no call: it gates nothing, it is
        a link."""
        ...

    async def holdings(self, settings: Settings,
                       titles: Sequence[WatchlistTitle]) -> dict[str, WatchlistHolding]:
        """What the service holds for each title. Every title comes back, as
        NOT_HELD where the service holds nothing. A read only — the one a later
        full reconcile would compare the tracker against."""
        ...

    async def put(self, settings: Settings,
                  titles: Sequence[WatchlistTitle]) -> dict[str, WatchlistResult]:
        """Put each title on the list this port writes to, WHATEVER the service
        held it as. A title already there is ALREADY and is not sent."""
        ...

    async def drop(self, settings: Settings,
                   rows: Sequence[WatchlistDrop]) -> dict[str, WatchlistResult]:
        """Take each title off that list because the viewer gave up on it. What
        "off" means is the service's: a status service moves it to its own
        given-up status, which keeps the viewer's history; a plain watchlist
        removes it. A title the service holds nothing for is ALREADY — dropping
        must never ADD a title to somebody's library.

        WHETHER A TITLE THE VIEWER LISTED THEMSELVES COMES OFF is also the
        service's, from each row's `status_before`: a port that keeps such a
        title answers it KEPT (TMDB's, whose list is the one a viewer keeps by
        hand). Results are keyed by str(row.title.key)."""
        ...

    async def undo(self, settings: Settings,
                   rows: Sequence[WatchlistUndo]) -> dict[str, WatchlistResult]:
        """Take back the tracker's own earlier writes, putting each title back
        the way `status_before` says the service held it.

        NOTHING THE VIEWER DID THEMSELVES IS TOUCHED. A title held before the
        tracker wrote it goes back to that, not away — or to the nearest status
        that invents nothing, where putting it back exactly would write viewing
        the viewer never did (Simkl's `completed` does; see its implementation). A title the service held
        nothing for is removed only if nothing of it is watched NOW — read at the
        moment of the undo, never trusted from earlier — because removing it
        would take that viewing with it; otherwise it is KEPT.
        """
        ...


@runtime_checkable  # see the note on SyncPort above
class Provider(Protocol):
    """What the registry needs in order to offer a source at all: who it is,
    what it can answer, and whether it is usable right now.

    KEPT NARROW ON PURPOSE. Detail lookups and search are each a different
    consumer with a different degradation story, and folding them in here would
    mean a source that only publishes a calendar could not be registered at all.
    They become their own protocols when a second source actually needs them —
    which is what `sync_port` below already is, and what `detail_port` became
    once a title only one service listed had to be describable by that service.

    THE CALENDAR VERB IS A PORT RATHER THAN A METHOD, and the shape it has is
    the shape the app actually uses. There used to be a
    `fetch_calendar(endpoint, settings, year, month)` here that nothing reached a
    user through, because the live path is a WINDOW fetch — a start date and a
    day count — driven by the calendar cache: a month is not the unit a source is
    asked about and is not the unit the cache stores. `calendar_port` below is
    that verb, declared once, in the shape it is really called in.
    """
    source: Source
    label: str
    capabilities: Capabilities
    # The private reads, or None for a source that has none. Declared here rather
    # than left to a getattr at the call site because it is how the tracker finds
    # a source WITHOUT naming one, and a source claiming
    # `capabilities.private_user_data` while carrying no port would be lying in a
    # way nothing else can catch.
    sync_port: SyncPort | None
    # What airs, or None for a source that publishes no calendar. Declared beside
    # `sync_port` for the same reason: the calendar cache asks the registry which
    # sources can answer and never names one, and a source declaring
    # `capabilities.endpoints` while carrying no port would be claiming a calendar
    # it cannot produce.
    calendar_port: CalendarPort | None
    # How this source describes ONE title, or None for a source that cannot.
    # Declared here for the same reason as the two ports above: the detail modal
    # asks the registry which source can describe the title in front of it and
    # never names a service, so a card from a source nobody added a port for
    # opens on an honest refusal rather than on an AttributeError.
    detail_port: DetailPort | None
    # How this source answers a catalogue search, or None for a source that
    # cannot be searched. Declared for the same reason as the three ports
    # above: `for_search` and `for_shared_id_lookup` ask the registry which
    # sources can answer and never name one, so a source claiming search while carrying
    # no port would be lying in the one way the registry cannot catch.
    search_port: SearchPort | None
    # How this source's own list is written, or None for a source the tracker
    # does not write to. Declared here for the same reason as the ports above:
    # the tracker asks the registry which services it may write to and never
    # names one.
    watchlist_port: WatchlistPort | None

    def is_configured(self, settings: Settings) -> bool:
        """Whether this source has the credentials it needs to be asked
        anything. The registry uses it to pick a usable calendar source, so it
        must answer without making a network call."""
        ...

    def title_url(self, media: Media, ids: Mapping[str, Any]) -> str:
        """This service's own page for the title `ids` names, or "" when the map
        carries no id of this service's. Answered without a call.

        ON THE PROVIDER, BECAUSE WHERE A SERVICE'S TITLES LIVE IS THAT SERVICE'S
        FACT and every surface drawing an outbound button asks it of whichever
        services a title names. It used to be a table of two packages' builders
        in the one function that drew the buttons, so a service registered
        later would silently have had no button at all — and TMDB, Simkl and
        Trakt all ask in their terms that their data link back to the item.
        """
        ...

    def episode_url(self, ids: Mapping[str, Any], season: int, number: int) -> str:
        """This service's page for one episode of a show — as deep as it can go
        from an id map: the episode where it has an address for one, the show
        otherwise — or "" without an id of its own. Answered without a call.

        What an episode tick in the tracker's panel opens, so a viewer can go and
        correct a count where the count lives. On the provider for the reason
        `title_url` is: the panel used to know two services' addresses by name,
        and any other service's tick linked nowhere.
        """
        ...

    def listing_id(self, ids: Mapping[str, Any]) -> str:
        """The id this service files its listing of a title under — a calendar
        `Record.id` of its — from the title's id map, or "" without an id of
        its own. Answered without a call.

        ON THE PROVIDER, BECAUSE WHICH SPELLING A SERVICE'S LISTING CARRIES IS
        THAT SERVICE'S FACT: Trakt's calendar files a title under its slug where
        it names one, Simkl's and TMDB's under the number. The title store keeps
        one group per service per title and gives each listing back from it
        (app/calendar/entries.py), so the id a listing was filed under is asked
        of the service that filed it, by the same rule its calendar used.
        """
        ...

    def status_means(self, status: str) -> frozenset[str]:
        """The words of the one status vocabulary (STATUS_WORDS) that this
        service's stored `status` may mean — one for a service that speaks it
        (`status_spoken`), several for a word too coarse to tell them apart, and
        none for no status at all. Answered without a call.

        ON THE PROVIDER, BECAUSE A SERVICE'S WORDS ARE THAT SERVICE'S FACT. A
        card offers each service's status side by side only where they really
        disagree (app/calendar/resolve.py's `_distinct`), and "airing" from one
        service beside "returning series" from another is one answer said twice:
        measured on one October's All Episodes, 1,478 of the 1,603 cards whose
        services disagreed about a status disagreed about nothing else.
        """
        ...

    def episode_mark(self, episode_type: str) -> str:
        """Which of EPISODE_MARKS this service's word for an episode's place in
        its season (an episode's `episode_type`) is — "" for every word that is
        none of them, and for a service that states no such word. Answered
        without a call; what a details panel's finale badge reads
        (app/metadata/panel.py's `presented`). On the provider for the reason
        `status_means` is."""
        ...

    def catalogue_is_configured(self, settings: Settings) -> bool:
        """Whether this instance can make this source's PUBLIC catalogue
        reads — the predicate `for_search` and `for_shared_id_lookup` gate on,
        and deliberately not `is_configured` above (which `for_search` asks as
        well, to decide whom a viewer may ADD to a search).

        THE SAME SPLIT `DetailPort.catalogue_configured` DRAWS, ASKED AT THE
        PROVIDER LEVEL rather than the detail port's, because the registry
        picks which sources to ask before any of them
        has been asked to describe a title — it needs the answer off the
        Provider itself, the same object `is_configured` already lives on,
        not off a port that may be None for a source with no detail
        implementation. Two predicates stating the same instance-wide fact in
        two places would be one more pair to keep in step for no reason
        `DetailPort.catalogue_configured` does not already serve its own
        caller.
        """
        ...
