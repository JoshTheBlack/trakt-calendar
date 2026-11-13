"""Trakt as a calendar source: the registration, and the package's public
error contract.

The rest of the client is reached through its own module — `transport` for the
pooled client and the sender, `calendar` for the window fetch and the
normalizer, `detail` for public per-title lookups, `sync` for the reads that
belong to whoever's token asked, `watchlist` for the writes to that person's
own list. This file deliberately does NOT re-export
those: a second name for `detail.fetch_details` is a second thing to keep in
step, and a caller that imports the module it actually needs says which half of
Trakt it depends on.

The two error types ARE re-exported, because they are not one module's detail —
`except TraktError` is the app-wide degradation contract, and every caller that
writes it is saying "Trakt could not answer", not "the transport layer raised".
"""
from __future__ import annotations

from ...config import Settings
from ...endpoints import ENDPOINTS
from datetime import date

from .. import register
from ..base import (EPISODE_KEEPING, EPISODE_LISTING, SEASON_KEEPING, TITLE_KEEPING,
                    Capabilities, HistoryDeclaration, Media, Reach, Record, SearchCatalogue,
                    SearchHit, SearchPage, SeasonsAnswer, Source, StoreColumns, TitleFacts, Video,
                    status_spoken)
from . import calendar, detail, history, sync, watchlist
from .transport import TraktError, TraktRateLimitError

__all__ = ["TraktError", "TraktRateLimitError"]


class _TraktCalendarPort:
    """Trakt's answer to "what airs in these days" (app/providers/base.py's
    CalendarPort).

    Thin, and through the module object for the same reason _TraktSyncPort is:
    patching app.providers.trakt.calendar.fetch_window has to reach what this
    calls, and a name bound at class-definition time would be a second reference
    no test double can get at.
    """

    def calendar_configured(self, settings: Settings) -> bool:
        # The client id alone, and NOT `_TraktProvider.is_configured`. The window
        # fetch below asks /calendars/all/, which authenticates with the
        # `trakt-api-key` header carrying the INSTANCE's client id and sends no
        # bearer at all (see calendar.fetch_window and transport.api_headers) —
        # only the per-person reads under /sync/ need a token. Requiring one here
        # took the calendar away from an instance that had never issued one.
        return settings.trakt_catalogue_configured

    async def fetch_window(self, endpoint, settings: Settings,
                           start: date, days: int,
                           revalidate: bool = True) -> list[Record]:
        # `revalidate` IS ACCEPTED AND IGNORED, which is the honest shape for
        # this source rather than an oversight. Trakt's calendar endpoints carry
        # no ETag and no Last-Modified (verified against the live API), so this
        # source has no validator to suppress and can never answer "unchanged".
        return await calendar.fetch_window(endpoint, settings, start, days)


from .. import season as season_rules  # noqa: E402


class _TraktDetailPort:
    """Trakt's answer to "describe this one title" (app/providers/base.py's
    DetailPort).

    Thin, and through the module object, for the same reason the two ports either
    side of it are: patching app.providers.trakt.detail.fetch_details has to reach
    what this calls.
    """

    def catalogue_configured(self, settings: Settings) -> bool:
        # The client id alone. Trakt's public endpoints authenticate with the
        # `trakt-api-key` header, and only the per-person reads under /sync/ take
        # a bearer — see Settings.trakt_catalogue_configured for why asking the
        # narrower question here turned every Simkl-only viewer's roster row into
        # an error.
        return settings.trakt_catalogue_configured

    async def fetch_details(self, settings: Settings, media, source_id,
                            season: int | None, *, cache_only: bool = False,
                            fresh: bool = False) -> dict:
        return await detail.fetch_details(settings, str(media), source_id, season,
                                          cache_only=cache_only, fresh=fresh)

    async def fetch_videos(self, settings: Settings, media, source_id, *,
                           cache_only: bool = False) -> list[Video]:
        return await detail.fetch_videos(settings, str(media), source_id,
                                         cache_only=cache_only)

    async def records_for(self, settings: Settings, source_id, media: Media,
                          moments) -> list[Record]:
        """app/providers/base.py's DetailPort.records_for.

        ONE FETCH, N RECORDS, AND THE SYNTHETIC ENTRY IS THE WHOLE TRICK. A Trakt
        calendar entry is `{first_aired, show|movie, episode}`, and the object
        under that middle key is EXACTLY what `shows/{id}?extended=full` returns
        — so wrapping the per-title payload in a one-entry envelope lets
        `calendar.to_record` read it without knowing where it came from. Same
        builder, same fields, same normalisation as a filled row.

        A SEASON PREMIERE IS EPISODE ONE, and saying so matters beyond the label:
        airings are keyed on (season, episode), so a row written with no episode
        coordinate would not be replaced by the feed's own row for the same
        airing — it would sit beside it as a duplicate.
        """
        raw = await detail.fetch_title_payload(settings, str(media), source_id)
        if not raw:
            return []
        out = []
        for season, when in moments:
            entry = {str(media): raw, "first_aired": when}
            if season is not None and media is not Media.MOVIE:
                entry["episode"] = {"season": int(season), "number": 1, "title": ""}
            record = calendar.to_record(entry, media)
            if record is not None:
                out.append(record)
        return out

    async def fetch_season_summary(self, settings: Settings, source_id,
                                   season: int, media: Media, *,
                                   fresh: bool = False) -> dict:
        # Movies have no seasons, and answering an empty one is what lets the
        # caller treat every media the same rather than branching first.
        if media is Media.MOVIE or str(media) == "movie":
            return season_rules.empty_season(int(season))
        return await detail.fetch_season_detail(settings, source_id, int(season), fresh=fresh)

    async def fetch_title_facts(self, settings: Settings, source_id,
                                media: Media) -> TitleFacts:
        return await detail.fetch_title_facts(settings, source_id, str(media))

    async def fetch_seasons(self, settings: Settings, source_id, media: Media, *,
                            cached_only: bool = False, fresh: bool = False) -> SeasonsAnswer:
        """app/providers/base.py's DetailPort.fetch_seasons, over the existing
        `fetch_show_seasons` — see that function's own comment for the rule its
        answer already upholds (filtering on `episode_count` rather than
        `aired_episodes`, so an unaired season is not hidden from the picker).

        `named_season` IS ALWAYS None: Trakt's catalogue has no concept of a
        search hit that IS a season of a larger show, only shows and their
        seasons as a picker would offer them. `ids` AND `network` ARE ALWAYS
        EMPTY for the same reason `SeasonsAnswer`'s own docstring gives — a
        Trakt search hit already carries every shared id AND the network that
        `search_titles` found, so there is nothing this per-title call could
        add. Fetching either again to fill a field that is never the empty one
        would spend a request to restate what the caller already has.
        """
        seasons = await detail.fetch_show_seasons(settings, source_id,
                                                  cached_only=cached_only, fresh=fresh)
        return SeasonsAnswer(seasons=seasons, named_season=None, ids={}, network="")


class _TraktSearchPort:
    """Trakt's answer to "search this catalogue" (app/providers/base.py's
    SearchPort).

    DELEGATES STRAIGHT TO `detail.search_titles`, AND DOES NOT FILTER WHAT IT
    ANSWERS WITH. The add-show flow used to reach Trakt's search through a
    helper that dropped any hit carrying no Trakt id; that filter was a
    byproduct of Trakt's own catalogue never omitting one, not a rule about
    what a search result IS, and `search_titles`'s docstring says as much for
    the layer above it — it stopped flattening results to a Trakt id because a
    result flattened that way could not be stored at all. THIS PORT ANSWERS FOR
    MORE THAN TRAKT'S CALLERS NOW: its hits are merged with another service's,
    where a title known by tmdb alone is an ordinary result, so re-adding that
    filter here would revive the same assumption one layer down and quietly
    lose rows the merge exists to find.
    """

    catalogues = (SearchCatalogue("trakt", "Trakt"),)

    async def search_titles(self, settings: Settings, media: Media, query: str, *,
                            page: int = 1, catalogue: str | None = None,
                            cached_only: bool = False) -> SearchPage:
        if catalogue not in (None, "trakt"):
            raise ValueError(f"Trakt has no catalogue {catalogue!r}.")
        raw, more = await detail.search_titles(settings, str(media), query, page=page,
                                               cache_only=cached_only)
        return SearchPage([
            SearchHit(
                source=Source.TRAKT,
                # A Trakt search hit has always carried a Trakt id in
                # measurement (search_titles's own docstring), so this is
                # taken as given rather than guarded — guarding it would be
                # re-adding, in a quieter place, the exact filter this port
                # exists to drop.
                source_id=str(entry["ids"].get("trakt") or ""),
                media=media,
                ids=entry["ids"],
                title=entry["title"],
                year=entry["year"],
                # Trakt's search never names a season — see SearchHit's own
                # docstring for why the field exists anyway.
                season=None,
                network=entry["network"],
                runtime=entry["runtime"],
                overview=entry["overview"],
                poster=entry["poster"],
            )
            for entry in raw
        ], more)

    async def find_by_shared_id(self, settings: Settings, media: Media, ids: dict) -> dict:
        return await detail.find_by_shared_id(settings, str(media), ids)


class _TraktSyncPort:
    """Trakt's answers to the four private, per-person questions the tracker asks
    (app/providers/base.py's SyncPort).

    Thin by design: each method is one call into `sync`, THROUGH the module object
    rather than through a name imported at class-definition time, so patching
    app.providers.trakt.sync.<fn> still reaches what this calls. A name bound here
    at import would quietly become a second, unpatchable reference.
    """

    # A LOG: every viewing is a history entry of its own, with an id of its own,
    # and every one can be read back. A play Trakt was told about with no day is
    # dated 1970 (measured: 7 of one viewer's 26,353), so anything before 1971 is
    # "watched, day unknown" — no real play predates the service by forty years.
    history = HistoryDeclaration(keeps_play_log=True, has_remote_pass=True,
                                 readable_back=True, unknown_before=31_536_000)

    async def pass_history(self, settings: Settings, sink, kept, *, mode):
        """app/providers/base.py's HistoryPassPort — history.py's to run."""
        return await history.pass_history(settings, sink, kept, mode=mode)

    async def reread_title(self, settings: Settings, sink, kept, *, media: str, own_id: str):
        """app/providers/base.py's HistoryPassPort — history.py's to run."""
        return await history.reread_title(settings, sink, kept, media=media, own_id=own_id)

    async def fetch_last_activities(self, settings: Settings) -> dict:
        return await sync.fetch_last_activities(settings)

    async def fetch_history(self, settings: Settings, start_at: str | None = None) -> list[dict]:
        return await sync.fetch_history(settings, start_at=start_at)

    async def fetch_progress_details(self, settings: Settings, show_ids) -> dict:
        return await sync.fetch_progress_details(settings, show_ids)

    async def fetch_play_counts(self, settings: Settings):
        """app/providers/base.py's PlayCountPort, which this port also satisfies.

        Trakt does NOT implement LibraryPort and should not be made to: that
        protocol carries per-episode watch data and the endpoint behind this one
        has none. They are different questions — the other source's port answers
        "here is the whole library", this answers "here is what changed" — and the
        second is the only one Trakt can answer.
        """
        return await sync.fetch_play_counts(settings)

    async def fetch_watched_progress(self, settings: Settings,
                                     since_days: int | None = None) -> list[dict]:
        return await sync.fetch_watched_progress(settings, since_days=since_days)

    def watched_progress_from(self, events: list[dict]) -> list[dict]:
        return sync.watched_progress_from(events)

    def movie_plays_from(self, events: list[dict]) -> list[dict]:
        return sync.movie_plays_from(events)


class _TraktWatchlistPort:
    """Trakt's answer to "write this person's list" (app/providers/base.py's
    WatchlistPort). A thin delegator over watchlist.py, through the MODULE
    object, as the ports above are over theirs — what a write to Trakt means,
    and what was measured before any of it was written, is that module's to
    say."""

    def list_url(self, account_id: str, account_name: str | None) -> str:
        return watchlist.list_url(account_id)

    async def holdings(self, settings: Settings, titles):
        return await watchlist.holdings(settings, titles)

    async def put(self, settings: Settings, titles):
        return await watchlist.put(settings, titles)

    async def drop(self, settings: Settings, rows):
        # A SHOW GIVEN UP ON COMES OFF TRAKT'S WATCHLIST WHOEVER LISTED IT —
        # Trakt's drop as it has always been — so what was held before the
        # tracker's write changes nothing here.
        return await watchlist.drop(settings, [row.title for row in rows])

    async def undo(self, settings: Settings, rows):
        return await watchlist.undo(settings, rows)


class _TraktProvider:
    """Trakt as the registry sees it: an id, a label, what it can answer, and
    whether it is configured. Everything this package actually DOES is called
    directly by the code that needs Trakt specifically — `detail` from the detail
    modal, `sync` from the tracker's private reads. The Protocol stays narrow on
    purpose, and this class is not a facade over the package.

    THE CALENDAR IS REACHED THROUGH THE PORT rather than by importing
    `calendar.fetch_window`: the cache asks the registry which sources can fill a
    window and never names Trakt, which is what lets a second source fill the
    same window rows without the cache learning anything about it."""

    source = Source.TRAKT
    label = "Trakt"
    capabilities = Capabilities(
        endpoints=frozenset(ENDPOINTS),
        # Trakt's calendar endpoints accept any start date and any day count —
        # measured live back to 2010 and forward past the announced schedule —
        # so there is no window to declare.
        days_before=None,
        days_after=None,
        # The token belongs to a person: /users/me/history, the per-show progress
        # records and /sync/ratings are all reachable, which is what lets the
        # tracker and the ranker's ratings import be backed by this source.
        private_user_data=True,
        # No storage ceiling is applied to Trakt's answers: its rows go by this
        # app's own retention, and never while a feature row holds the title
        # (app/metadata/rows.py's sweep_unlisted).
        retain_seconds=None,
        # THE WINDOW ASKED AND NOTHING PAST IT. Trakt takes the `days` it is
        # given as a floor rather than a ceiling — a 7-day window has come back
        # with entries two months past its end (app/calendar/cache.py's
        # `in_window` has the measurement) — and what lies beyond the bound is
        # some of those weeks' entries, never all of them.
        reach=Reach.WINDOW,
        # Trakt's calendar answers with `extended=full`, so a listing arrives
        # complete — genres, network, status, certification — and is never
        # stored sparse; there is nothing to describe it for.
        describes_sparse_listings=False,
        # WHAT TRAKT STATES, read off calendar.py and detail.py: a title's
        # description with its cast and homepage, and a film's release schedule —
        # not in a description (detail.py), but through Trakt's own releases
        # read, which app/calendar/enrich.py keeps in `trakt_releases`. NO ANIME
        # FORMAT, NO KEYWORDS, NO SHOW TYPE:
        # detail.py records why none is reachable. A season's name, words,
        # poster and cast; an episode's words, type, runtime, rating and votes —
        # the only service that counts votes. A listing's `entry`: Trakt files a
        # title under its slug, and a title renamed on Trakt is listed under
        # its new one.
        store_columns=StoreColumns(
            titles=TITLE_KEEPING | {
                "title", "year", "network", "country", "language", "certification",
                "status", "overview", "poster", "runtime", "genres_json", "ratings_json",
                "first_aired", "season_count", "videos_json", "release_types_json",
                "cast_json", "homepage"},
            seasons=SEASON_KEEPING | {
                "episode_count", "premiere", "air_dates_json", "name", "overview",
                "poster", "cast_json"},
            episodes=EPISODE_LISTING | EPISODE_KEEPING | {
                "entry", "title", "overview", "first_aired", "episode_type", "runtime",
                "rating", "votes"},
        ),
    )
    # What makes that `private_user_data=True` checkable rather than a claim: the
    # tracker asks the registry for this and never for Trakt by name.
    sync_port = _TraktSyncPort()
    # And the same for `capabilities.endpoints`: declaring five calendars while
    # carrying no port would be claiming a calendar this source cannot produce.
    calendar_port = _TraktCalendarPort()
    # And the same again for the modal: it asks the registry which source can
    # describe the title in front of it, so a card carrying a Trakt id that the
    # service declared ahead of Trakt cannot describe gets Trakt's answer
    # without the route naming this package.
    detail_port = _TraktDetailPort()
    # And once more for the tracker's manual add flow: it asks the registry
    # which sources can be searched and never names Trakt, so a second
    # catalogue can be searched alongside it with no edit here.
    search_port = _TraktSearchPort()
    # WHERE THE TRACKER'S SHOWS GO: this person's watchlist. Offered only with
    # the viewer's own token (providers.for_watchlist asks `is_configured`
    # below, which is the token test), since a write to somebody's list is the
    # one thing here the instance's client id alone can never do.
    watchlist_port = _TraktWatchlistPort()

    def is_configured(self, settings: Settings) -> bool:
        return settings.trakt_configured

    def title_url(self, media: Media, ids) -> str:
        # Trakt's own builder falls back to its homepage for an id-less map,
        # which is right for a calendar record (it always has an id) and wrong
        # for a button, which must not exist at all without one.
        if not (ids.get("trakt") or ids.get("trakt_slug")):
            return ""
        return calendar.title_url(media, ids)

    def episode_url(self, ids, season: int, number: int) -> str:
        return calendar.episode_url(ids, season, number)

    def listing_id(self, ids) -> str:
        return calendar.listing_id(ids)

    def status_means(self, status: str) -> frozenset[str]:
        # Trakt's words ARE the vocabulary (base.STATUS_WORDS is spelled in them).
        return status_spoken(status)

    # Trakt's `episode_type` words, measured on the development copy's episodes:
    # standard, series_premiere, season_premiere, mid_season_premiere,
    # mid_season_finale, season_finale, series_finale. A series' last episode is
    # its season's finale too.
    _EPISODE_MARKS = {"season_finale": "finale", "series_finale": "finale",
                      "mid_season_finale": "mid_season_finale"}

    def episode_mark(self, episode_type: str) -> str:
        return self._EPISODE_MARKS.get(str(episode_type or ""), "")

    def catalogue_is_configured(self, settings: Settings) -> bool:
        # The client id alone, same question `_TraktDetailPort.catalogue_configured`
        # asks and for the same reason: a catalogue search authenticates with
        # `trakt-api-key` alone, never a bearer, so asking `is_configured`
        # above would gate a public read on one account's private token.
        return settings.trakt_catalogue_configured


register(_TraktProvider())
