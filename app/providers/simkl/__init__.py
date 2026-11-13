"""Simkl as a source: the registration, and the package's public error contract.

The client itself is reached through its own module — `transport` for the three
pooled clients, the pacer and the sender. As in the Trakt package beside it,
this file deliberately does NOT re-export those: a second name for a transport
function is a second thing to keep in step, and a caller that imports the module
it actually needs says which half of Simkl it depends on.

The three error types ARE re-exported, because they are not one module's detail.
`except SimklError` is the app-wide degradation contract for this source, and
every caller that writes it is saying "Simkl could not answer".
"""
from __future__ import annotations

from datetime import date, datetime, timezone

from ...config import Settings
from ...endpoints import Endpoint
from .. import register
from ..base import (EPISODE_KEEPING, EPISODE_LISTING, SEASON_KEEPING, TITLE_KEEPING,
                    Capabilities, DrawnFrom, HistoryDeclaration, Media, Reach, Record, SearchCatalogue, SearchPage,
                    SeasonsAnswer, Source, StoreColumns, TitleFacts, Video)
from . import by_id, calendar, detail, history, search, sync, titles, watchlist
from .transport import SimklBlockedError, SimklError, SimklRateLimitError

__all__ = ["SimklError", "SimklRateLimitError", "SimklBlockedError"]


class _SimklSyncPort:
    """The private, per-person reads, as the registry hands them out.

    A THIN OBJECT OVER sync.py's FUNCTIONS, exactly as the Trakt package's port
    is. It exists so the registry has something to hold and the tracker has
    something to call without importing a provider module by name; it holds no
    state and makes no decisions, and every method here delegates through the
    MODULE object so a test double installed on app.providers.simkl.sync is
    actually the thing that gets called.
    """

    # NOT A LOG: Simkl's library keeps ONE date per episode, so it can say an
    # episode was watched and never how often. Its placeholder for "I don't
    # remember when" is any timestamp before sync.UNREMEMBERED_BEFORE (Simkl's own
    # documented reading), read from there as an instant.
    history = HistoryDeclaration(
        keeps_play_log=False, has_remote_pass=True, readable_back=True,
        unknown_before=int(datetime.fromisoformat(sync.UNREMEMBERED_BEFORE)
                           .replace(tzinfo=timezone.utc).timestamp()))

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

    async def fetch_progress_details(self, settings: Settings, show_ids):
        return await sync.fetch_progress_details(settings, show_ids)

    async def fetch_library(self, settings: Settings, *, start_at: str | None = None,
                            activities: dict | None = None, since: dict | None = None):
        """Simkl can hand over a whole library at once, so this port is a
        LibraryPort as well as a SyncPort — see app/providers/base.py for why
        those are two protocols. It is what lets a title be baselined from Simkl
        with no Simkl id in hand, which is the only state a roster built entirely
        from another service is ever in.
        """
        return await sync.fetch_library(settings, start_at=start_at,
                                        activities=activities, since=since)

    async def fetch_library_ids(self, settings: Settings):
        """Every id this library currently holds, for the removal diff.

        SEPARATE FROM fetch_library ABOVE BECAUSE IT ANSWERS A DIFFERENT QUESTION.
        That one answers "what changed", and past a first sync it is bounded by
        `date_from` and cannot speak about what is absent. This one answers "what
        remains", is never bounded, and is the only read entitled to be diffed.

        ITS PRESENCE ON THE PORT IS WHAT MAKES THE CHECK RUN AT ALL. The tracker
        asks whether a port can list its ids cheaply and skips the check for one
        that cannot, so a method defined on the module but never exposed here is
        a removal check that silently never happens.
        """
        return await sync.fetch_library_ids(settings)

    async def fetch_watched_progress(self, settings: Settings,
                                     since_days: int | None = None) -> list[dict]:
        return await sync.fetch_watched_progress(settings, since_days=since_days)

    def watched_progress_from(self, events: list[dict]) -> list[dict]:
        return sync.watched_progress_from(events)

    def movie_plays_from(self, events: list[dict]) -> list[dict]:
        return sync.movie_plays_from(events)


class _SimklCalendarPort:
    """A thin object over calendar.py's fetch_window, exactly as
    _SimklSyncPort is a thin object over sync.py's functions — see that
    class's docstring for why this stays a delegator rather than reimplementing
    anything: it holds no state, and every method calls through the MODULE
    object so a test double installed on app.providers.simkl.calendar is what
    actually answers.
    """

    def calendar_configured(self, settings: Settings) -> bool:
        """TRUE UNCONDITIONALLY, AND IT IS NOT A STUB. Simkl's calendar is a set
        of pre-baked JSON files on a separate CDN host (data.simkl.in) that takes
        no token and no client id — calendar.py's own opening paragraph says so,
        and nothing in that module reads `settings.simkl_client_id` or
        `settings.simkl_access_token`; it rides `transport.cdn_client` and never
        `api_params`. So there is no credential whose absence could make this
        calendar unreadable, and answering anything else here would withhold a
        month over a credential the fetch does not send.

        THIS IS WHY THE PREDICATE IS ON THE PORT rather than on the provider:
        `is_configured` and `catalogue_is_configured` are both true statements
        about the AUTHENTICATED halves of Simkl (the viewer's library, the
        per-title catalogue), and neither describes this one.
        """
        return True

    async def fetch_window(self, endpoint: Endpoint, settings: Settings,
                           start: date, days: int,
                           revalidate: bool = True) -> list[Record]:
        return await calendar.fetch_window(endpoint, settings, start, days,
                                           revalidate=revalidate)


class _SimklDetailPort:
    """Simkl's answer to "describe this one title" (app/providers/base.py's
    DetailPort).

    A thin delegator over detail.py, exactly as the two ports above are over
    their own modules, and through the MODULE object for the same reason.
    """

    def catalogue_configured(self, settings: Settings) -> bool:
        # The client id alone, and NOT `is_configured` below. Simkl's per-title
        # endpoints send the client id as a query parameter and no bearer, so a
        # token this instance has never issued cannot be what decides whether a
        # Simkl-only card can open — see Settings.simkl_catalogue_configured.
        return settings.simkl_catalogue_configured

    async def fetch_details(self, settings: Settings, media, source_id,
                            season: int | None, *, cache_only: bool = False,
                            fresh: bool = False) -> dict:
        return await detail.fetch_details(settings, media, source_id, season,
                                          cache_only=cache_only, fresh=fresh)

    async def fetch_videos(self, settings: Settings, media, source_id, *,
                           cache_only: bool = False) -> list[Video]:
        return await detail.fetch_videos(settings, media, source_id,
                                         cache_only=cache_only)

    async def records_for(self, settings: Settings, source_id, media: Media,
                          moments) -> list[Record]:
        """app/providers/base.py's DetailPort.records_for.

        SPARSE ON PURPOSE, AND THE CALLER FINISHES IT. Simkl's calendar files
        carry a title, an id, a date and a poster and nothing else — no genres,
        no country, no certification — so `calendar.to_show_record` returns a
        record with `enriched=False` and the ordinary enrichment pass fills the
        rest. Building a fuller record here would make a searched row differ from
        a filled one, which is the exact drift this port exists to stop.

        THE ENVELOPE IS A CDN ENTRY because that is what that builder reads. The
        per-title lookup's `ids` map is already this package's own normalised
        shape, and its poster is the same raw path a calendar file states, so
        both go in untouched.
        """
        fields = await titles.fetch_title(settings, source_id, media) or {}
        ids = dict(fields.get("ids") or {})
        if not ids:
            return []
        out = []
        for season, when in moments:
            entry = {"ids": ids, "date": when,
                     "title": fields.get("title") or "",
                     "poster": fields.get("poster") or ""}
            if media is Media.MOVIE:
                # A FILM'S ENTRY STATES ITS DAY AS `release_date`, which is the
                # only key to_movie_record reads (its docstring says why a release
                # is a day and never an instant). Handed `date` alone, every film
                # this built came back as no record at all, so a film only Simkl
                # knew could not be jumped to from a search.
                entry["release_date"] = str(when)[:10]
            elif season is not None:
                entry["episode"] = {"season": int(season), "episode": 1}
            record = (calendar.to_movie_record(entry) if media is Media.MOVIE
                      else calendar.to_show_record(entry))
            if record is not None:
                out.append(record)
        return out

    async def fetch_season_summary(self, settings: Settings, source_id,
                                   season: int, media: Media, *,
                                   fresh: bool = False) -> dict:
        # `fresh` IS ACCEPTED AND IGNORED: an episode list is catalogue data on a
        # day-long TTL, and re-fetching it on a button press would spend the
        # instance's Simkl budget to learn nothing — see fetch_season_detail.
        return await detail.fetch_season_detail(settings, source_id, int(season), media)

    async def fetch_seasons(self, settings: Settings, source_id, media: Media, *,
                            cached_only: bool = False, fresh: bool = False) -> SeasonsAnswer:
        return await detail.fetch_seasons(settings, source_id, media,
                                          cached_only=cached_only, fresh=fresh)

    async def fetch_title_facts(self, settings: Settings, source_id,
                                media: Media) -> TitleFacts:
        return await detail.fetch_title_facts(settings, source_id, media)


class _SimklSearchPort:
    """Simkl's answer to "search this catalogue" (app/providers/base.py's
    SearchPort). A thin delegator over search.py, through the MODULE object,
    exactly as the ports above are over their own modules. Two catalogues — TV
    and films, and anime — for the reason search.py's own docstring measures.
    """

    catalogues = (SearchCatalogue(search.CATALOGUE, "Simkl"),
                  SearchCatalogue(search.ANIME_CATALOGUE, "Simkl Anime"))

    async def search_titles(self, settings: Settings, media: Media, query: str, *,
                            page: int = 1, catalogue: str | None = None,
                            cached_only: bool = False) -> SearchPage:
        return await search.search_titles(settings, media, query, page=page,
                                          catalogue=catalogue or search.CATALOGUE,
                                          cached_only=cached_only)

    async def find_by_shared_id(self, settings: Settings, media: Media, ids: dict) -> dict:
        return await by_id.find_by_shared_id(settings, media, ids)


class _SimklWatchlistPort:
    """Simkl's answer to "write this person's list" (app/providers/base.py's
    WatchlistPort). A thin delegator over watchlist.py, through the MODULE
    object, exactly as the ports above are over their own modules — what a
    write to Simkl means, and what was measured before any of it was written,
    is that module's to say."""

    def list_url(self, account_id: str, account_name: str | None) -> str:
        return watchlist.list_url(account_id)

    async def holdings(self, settings: Settings, titles):
        return await watchlist.holdings(settings, titles)

    async def put(self, settings: Settings, titles):
        return await watchlist.put(settings, titles)

    async def drop(self, settings: Settings, rows):
        # SIMKL'S DROP TAKES NOTHING AWAY: it moves a title to its own Dropped
        # status, which keeps the viewer's history, so who listed it first
        # changes nothing here.
        return await watchlist.drop(settings, [row.title for row in rows])

    async def undo(self, settings: Settings, rows):
        return await watchlist.undo(settings, rows)


class _SimklProvider:
    """Simkl as the registry sees it: an id, a label, what it can answer, and
    whether it is configured. Everything this package actually DOES is called
    directly by the code that needs Simkl specifically, exactly as Trakt's
    provider object is not a facade over its package."""

    source = Source.SIMKL
    label = "Simkl"
    capabilities = Capabilities(
        # 'shows/finales' is not PUBLISHED — nothing in Simkl's calendar or
        # catalog flags a season or series finale — so it is DRAWN (below).
        # The four here are what the CDN archive answers; see
        # app/providers/simkl/calendar.py for the derivation each one uses.
        endpoints=frozenset({"shows/new", "shows/premieres", "shows", "movies"}),
        # SIMKL'S FINALES: its All Episodes listings whose episode TMDB's
        # season list marks a finale or a mid-season finale (base.DrawnFrom
        # says how). MEASURED on a copy of dev, October and November 2026:
        # where TMDB had typed an episode Trakt's finales calendar lists and
        # Simkl's All Episodes lists too, TMDB called it a finale 82 times of
        # 82; and it marked 61 finales on Simkl's list that Trakt's calendar
        # does not carry.
        drawn_from=(DrawnFrom("shows/finales", "shows", Source.TMDB),),
        # Measured against Simkl's calendar archive, and re-verified live
        # against the same CDN files: it reaches roughly 37-42 months back
        # (growing month by month as the archive extends) and 3-4 months
        # forward, and the numbers here are rounded inward from the more
        # conservative of the two measurements so the declared window is one
        # the source can actually serve. An honest bound beats an empty
        # month, which reads as "nothing airs then" rather than "this source
        # does not go there".
        days_before=1080,
        days_after=90,
        # TRUE, AND IT MOVED IN THE SAME CHANGE AS THE PORT BELOW. A source
        # declaring private data while carrying no port is lying in the one way
        # the registry cannot catch — the tracker would find a usable source and
        # then have nothing to call — so the flag and the port are one fact
        # stated twice and must never be changed apart. The conformance test is
        # what fails if only one of them moves.
        private_user_data=True,
        # No storage ceiling is applied to Simkl's answers: its rows go by this
        # app's own retention, and never while a feature row holds the title
        # (app/metadata/rows.py's sweep_unlisted).
        retain_seconds=None,
        # EVERY DAY OF EACH MONTH A WINDOW READS. Simkl publishes its calendar as
        # one archive file per month and kind (calendar.py's `fetch_window` reads
        # every month a window touches, whole), so its answer is authoritative
        # for each of those months — one read fills the month's weeks.
        reach=Reach.MONTHS,
        # SPARSE, AND COMPLETED ELSEWHERE. Simkl's calendar files carry a title,
        # an id, a date and a picture, so every listing is stored unenriched —
        # and completed by app/calendar/enrich.py's drain against simkl_titles,
        # through the cached-by-id /tv/{id} family, not by describing the title
        # through the DetailPort: that port's per-title reads need a viewer's
        # token, which a background pass for the whole instance does not have.
        describes_sparse_listings=False,
        # WHAT SIMKL STATES, read off titles.py and detail.py: a title's
        # description with its anime format (`anime_type`, its own — not TMDB's
        # show type) and release schedule, its season count and videos, and
        # IMDb's score beside its own in the ratings map. NO CAST, NO HOMEPAGE,
        # NO KEYWORDS OR SHOW TYPE: detail.py records why, against Simkl's own
        # documentation. A season is only what its episode list says (count,
        # premiere, dates) — no name, words, poster or cast anywhere in Simkl's
        # API — plus, where one of Simkl's entries IS that season (Simkl files
        # some later seasons as titles of their own), that entry's `id` and
        # whether it `named` exactly that season. An episode's title, words and
        # date, and nothing else. A listing's `entry`: one title can be listed
        # under several of Simkl's own ids.
        store_columns=StoreColumns(
            titles=TITLE_KEEPING | {
                "title", "year", "network", "country", "language", "certification",
                "status", "overview", "poster", "runtime", "genres_json", "ratings_json",
                "first_aired", "season_count", "videos_json", "release_types_json",
                "anime_type"},
            seasons=SEASON_KEEPING | {
                "episode_count", "premiere", "air_dates_json", "id", "named"},
            episodes=EPISODE_LISTING | EPISODE_KEEPING | {
                "entry", "title", "overview", "first_aired"},
        ),
    )
    sync_port = _SimklSyncPort()
    # THE CALENDAR PORT, DECLARED IN THE SAME CHANGE AS THE ENDPOINT SET ABOVE
    # — the conformance test (tests/providers/test_protocol_conformance.py)
    # fails if only one of the two moves, exactly as it does for sync_port.
    calendar_port = _SimklCalendarPort()
    # THE PORT THAT MAKES A SIMKL-ONLY CARD OPENABLE. Without it the modal has
    # nowhere to send a title no other service listed, which is the state a
    # Simkl-only card was in: it refused with "No Trakt id available for this
    # item" on 690 of the shows in one live month.
    detail_port = _SimklDetailPort()
    # THE PORT THAT MAKES A SIMKL-ONLY MANUAL ADD POSSIBLE AT ALL — without it
    # an instance with no Trakt client id has a search box that answers
    # "Not configured" on every keystroke, which is the sharp consequence a
    # missing search port has (see this port's own module for the fan-out it
    # hides).
    search_port = _SimklSearchPort()
    # WHERE THE TRACKER'S SHOWS GO: this person's Plan to Watch list. Offered
    # only with the viewer's own token (providers.for_watchlist), and the write
    # scope it needs was asked for at link time (app/auth/simkl_routes.py).
    watchlist_port = _SimklWatchlistPort()

    def is_configured(self, settings: Settings) -> bool:
        return settings.simkl_configured

    def title_url(self, media: Media, ids) -> str:
        return calendar.title_url(media, ids)

    def episode_url(self, ids, season: int, number: int) -> str:
        return calendar.episode_url(ids, season, number)

    def listing_id(self, ids) -> str:
        return calendar.listing_id(ids)

    def status_means(self, status: str) -> frozenset[str]:
        return titles.status_means(status)

    def episode_mark(self, episode_type: str) -> str:
        # Simkl states no episode's place in its season (detail.py answers every
        # `episode_type` empty), so it marks nothing.
        return ""

    def catalogue_is_configured(self, settings: Settings) -> bool:
        # NOT THE SAME QUESTION `_SimklDetailPort.catalogue_configured` ASKS,
        # not any more. Under Simkl's v2 API, search and /redirect require a
        # user token — 401 user_token_required otherwise — where the per-title
        # lookups that DetailPort answers with stay anonymous. THIS is what
        # for_search and for_shared_id_lookup ask (app/providers/__init__.py),
        # and it is handed the VIEWER's settings wherever a viewer is in scope.
        # A caller with no viewer hands it the instance-wide Settings, whose
        # `simkl_access_token` is always empty (config.load_settings leaves any
        # stored operator token out), so Simkl drops out there. So `simkl_configured`
        # (client id AND a token) is the right question here: a viewer with no
        # linked Simkl account gets nothing from this source, and is not offered
        # "also search Simkl" at all (providers.for_search).
        return settings.simkl_configured


register(_SimklProvider())
