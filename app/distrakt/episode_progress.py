"""What one viewer's record of a season looks like on an episode row.

THE TICKS ARE THE TRACKER'S AND THE ROW IS EVERYBODY'S. templates/_details.html
draws one details panel for the calendar, the share page and the tracker alike,
and it grows a tick per service only where it is handed a `SeasonProgress`. This
module is what builds one, and it lives here because everything it knows — which
services this account syncs, which of them recorded an episode, and where a
correction would have to be made — is the tracker's own.

NO SERVICE NAMES ARE SPELLED HERE. A tick carries its source and the template
asks templates/_source_logo.html what that service is called, which is the one
place in the app that answers it. This was JavaScript with its own SERVICE_NAMES
table beside that macro's, which is two spellings of one fact.

I/O AT ONE EDGE AND PURE TRANSFORMATION BEHIND IT. `for_season` and `for_film`
are the reads — the viewer's stored plays of one title (watch_history.load_state)
plus the account's own list of services — and everything below them takes rows
and answers view records. They read here rather than in each route because three
surfaces draw them: the tracker's own panel, the calendar's, and the public share
page's, for any title the viewer has watched. The identity a calendar card
resolves to is the title store's key the plays are filed under, so each surface
is one call rather than a second assembly of the same parts.

WHAT A PANEL DRAWS OF A PLAY IS DECIDED HERE TOO: how many times an episode or a
film was watched, and every day it was (`Plays`), only where the caller asked
for them — the share page does not. AND WHAT THE VIEWER MAY DO ABOUT IT: whether
they are offered a mark (`markable`, marks.offered's answer — never on the share
page, which builds no plays), which of their plays they may take back (the app's
own, `Viewing.removable`) and, for a tracker row, the next episode a mark would
fill (`next_episode`).
"""
from __future__ import annotations

from typing import Mapping, NamedTuple, Sequence
from zoneinfo import ZoneInfo

from . import marks, watch_history
from .. import providers
from ..auth import viewer
from ..providers.base import ItemKey


class Tick(NamedTuple):
    """One service's answer about one episode, and where to go about it.

    `url` is empty where this title carries no id for that service. A tick is
    what you press to go and correct the count it disagrees with, so a tick with
    nowhere useful to go is drawn as plain text rather than as a link somewhere
    unhelpful — every tick opening Trakt whatever service had recorded the
    episode is the fault this shape replaced.

    `asked` IS FALSE FOR A SERVICE THIS TITLE CANNOT BE LOOKED UP AT — no id for
    it, and nothing recorded by it. Its tick is still drawn, so a season list
    keeps one column per service down every row, but drawn as NOT ASKED rather
    than as a hollow "not recorded": the two used to look identical, and the
    second is a claim about the service that had never been put to it.

    `label` IS THE HISTORY SOURCE'S OWN NAME (providers.history_source) and
    `service` whether it is a SERVICE — read from somewhere, with a page to open
    and a picture to draw (`has_remote_pass`). The app's own history is neither:
    it is no registered service, so a template asking the services' table for its
    name or its mark would fail the whole pane.
    """
    source: str
    seen: bool
    url: str
    asked: bool = True
    label: str = ""
    service: bool = True


class SourceCount(NamedTuple):
    """How many episodes of the season one history source recorded, and what
    that source is called (providers.history_source)."""
    source: str
    count: int
    label: str = ""


class Viewing(NamedTuple):
    """One play of one episode or film, as the panel's list of plays draws it:
    the viewer's own day, spelled ("" where the source never said when), whose
    play it is and what that source is called, and whether that source's date is
    a LIBRARY DATE — the one date a source that keeps no log (Simkl) holds per
    thing watched, which says when it was marked and not how many times it was
    seen.

    `label` IS THE HISTORY SOURCE'S OWN NAME (providers.history_source), never
    a service's logo table: a play can be the app's own (`LOCAL_HISTORY`, a film
    added by hand), which is no service and has no logo, and asking the services'
    table for it failed the whole panel."""
    day: str
    source: str
    library: bool
    label: str
    # The play's own instant, as stored ("" with no day), and whether the viewer
    # may remove it here: only the app's own plays (`Plays.key` names what they
    # are of) — a service's play would be read back from the service on its next
    # pass, so a ✕ beside one could only lie. An undated one too: the app names
    # its one undated play of a thing by an id the server works out again
    # (marks.play_id), so the ✕ needs no id from the page.
    when: str = ""
    removable: bool = False


class Plays:
    """Every play of one episode or film, and how many times it was watched —
    the half of a viewer's record the PUBLIC share page never draws.

    A SEPARATE OBJECT HANDED IN, NOT A FLAG READ LATER. A `SeasonProgress` built
    without one (the share page's: ticks only) holds no days and no counts at all,
    so nothing a template does can draw them on a page that must not publish them
    — the template draws a count and a list only where `viewings` has something.

    THE COUNT IS `watch_history.times_watched`'s (one source's plays within an
    hour one viewing, two sources' viewings on one day one, a library date never
    adding) and the
    LIST IS EVERY PLAY, newest first and undated last, each labelled with its
    source — so a play the count leaves out (a second service's, a library
    date) is still on screen."""

    def __init__(self, by_source: Mapping[str, Sequence[str]], tz: ZoneInfo,
                 key: str = "", *, season: int | None = None, number: int | None = None,
                 markable: bool = False):
        self._by_source = {str(source): list(whens) for source, whens in by_source.items()}
        self._tz = tz
        self._logs = watch_history.play_logs()
        # WHAT THESE ARE PLAYS OF — the title's key, and an episode's season and
        # number (neither, for a film) — which is what a removal and a mark name.
        # Built without a key (a caller that offers no removal), nothing is
        # removable.
        self.key = str(key or "")
        self.season = season
        self.number = number
        # Whether the viewer is offered a mark here (marks.offered): a film's block
        # draws its mark control by it, watched or not.
        self.markable = markable

    @property
    def times(self) -> int:
        return watch_history.times_watched(self._by_source, self._tz)

    @property
    def viewings(self) -> tuple[Viewing, ...]:
        plays = sorted(((when, source) for source, whens in self._by_source.items()
                        for when in whens),
                       key=lambda play: (play[0] != "", play[0]), reverse=True)
        return tuple(Viewing(watch_history.day_label(watch_history.local_day(when, self._tz)),
                             source, source not in self._logs,
                             providers.history_source(source).label, str(when or ""),
                             bool(self.key) and source == providers.LOCAL_HISTORY)
                     for when, source in plays)


class SeasonProgress:
    """One viewer's record of one season, as the episode rows need it.

    A TICK IS PER SERVICE AND THE WATCHED MARK IS THE UNION. Watching happens
    once, so an episode either service saw is an episode this person watched —
    anything narrower under-reports what they actually did. But the two records
    really do differ (one service scrobbles, the other was linked last week), so
    each service keeps its own tick and every row names the services that were
    ASKED. A tick with no attribution turns that disagreement into what looks like
    a bug in the count; the per-service TOTALS above the list are the narrower
    claim and stay behind a real disagreement.

    EACH SERVICE'S OWN SLUG, AND NOTHING ELSE. Trakt and Simkl both call a
    title's readable name `slug` and disagree on what it is — `the-traitors-2023`
    against `the-traitors` — so the shared field holds whichever service wrote
    last, with nothing recording which. Reading it as a fallback for either
    produced live 404s: a Simkl-only title carrying Simkl's name for it was
    handed to the Trakt link builder, which dutifully built a Trakt URL for a
    title Trakt has never heard of.
    """

    def __init__(self, services: Sequence[str], by_source: Mapping[str, Sequence[int]],
                 source_ids: Mapping[str, str], slugs: Mapping[str, str], season: int,
                 plays: Mapping[str, Mapping[int, Sequence[str]]] | None = None,
                 tz: ZoneInfo | None = None, *, key: str = "", markable: bool = False):
        # THE TITLE'S KEY, what a mark and a removal name (the title store's, which
        # the plays are filed under), and whether the viewer is offered a mark —
        # marks.offered, only where plays were asked for: the share page builds
        # ticks alone and offers nothing.
        self.key = str(key or "")
        self.markable = bool(markable) and plays is not None
        # EVERY PLAY, {source: {episode: [watched_at, ...]}} — or None, and then
        # no episode has a count or a list of days (`plays`). See `Plays`.
        self._plays = None if plays is None else {
            str(source): {_as_number(n): list(whens) for n, whens in episodes.items()}
            for source, episodes in plays.items()}
        self._tz = tz
        # EVERY SERVICE THIS ACCOUNT SYNCS, not only the ones with something to
        # say about this season: a hollow tick is the whole answer to "which of
        # them is missing it", and a service dropped for having recorded nothing
        # would leave the reader unable to tell "Simkl has not seen this" from
        # "this account has no Simkl". See `_services_for` for the fallbacks
        # behind it.
        self._services = _services_for(services, by_source, source_ids)
        # EACH SOURCE'S NAME, AND WHICH ARE SERVICES — read once, from the one
        # table of history sources, which raises for a name nothing declares.
        found = {name: providers.history_source(name) for name in self._services}
        self._labels = {name: source.label for name, source in found.items()}
        self._remote = {name for name, source in found.items() if source.declared.has_remote_pass}
        self._by_source = {name: {_as_number(n) for n in numbers}
                           for name, numbers in by_source.items()}
        self._ids = {name: str(source_ids.get(name) or "") for name in self._services}
        self._slugs = {name: str(slugs.get(name) or "") for name in self._services}
        self.season = season
        self._watched = {n for numbers in self._by_source.values() for n in numbers}
        # A SERVICE THAT ANSWERED FOR FEWER EPISODES THAN THE UNION HOLDS is one
        # the reader has to be told about; agreement needs no caption, and
        # captioning it everywhere would put a service's name on every row of a
        # one-service account's list.
        self._disagree = len(self._services) > 1 and any(
            len(self._by_source.get(name, ())) != len(self._watched)
            for name in self._services)

    @property
    def single(self) -> bool:
        """Whether a tick may be drawn without saying whose it is. With one
        service there is nothing to disambiguate, and a mark on every row of a
        checklist would ask to be recognized for no reason."""
        return len(self._services) < 2

    @property
    def count(self) -> int:
        return len(self._watched)

    @property
    def counts(self) -> tuple[SourceCount, ...]:
        """Per-service totals for the note above the list, and EMPTY where the
        services agree."""
        if not self._disagree:
            return ()
        return tuple(SourceCount(name, len(self._by_source.get(name, ())), self._labels[name])
                     for name in self._services)

    def watched(self, number) -> bool:
        return _as_number(number) in self._watched

    @property
    def checked_by(self) -> tuple[str, ...]:
        """Every service that could actually be ASKED about this title, in
        declared order — and empty unless there are at least two of them.

        NAMED ON EVERY ROW RATHER THAN ONLY WHERE THEY DISAGREE, because the two
        facts a reader needs are different: the ticks say who RECORDED an episode,
        and this says who was LOOKED AT. Naming only the recorders made "Simkl has
        this and Trakt has not published it yet" and "only Simkl was ever
        consulted" render identically, which is exactly the question somebody
        opens this list to settle.

        SYNCING A SERVICE IS NOT THE SAME AS BEING ABLE TO ASK IT ABOUT THIS
        TITLE, and reading it as such is what made this claim false. A record
        carries an id per service and frequently carries only one — a season added
        from one service keeps that service's id and no other, for ever, on an
        account that syncs both. The other service was never asked about it and
        has no way to be, so naming it here said something that had not happened.
        THIS IS THE SAME SET WHOSE TICKS ARE LINKS: a tick with nowhere to go is a
        service this title cannot be looked up at, which is the same fact.
        `live.named_sources` is the roster row's own spelling of it — the note
        that reads "(Trakt)" beside the counts — and the two now agree.

        EMPTY BELOW TWO, because there is then nothing to disambiguate — the same
        rule that stops a single tick wearing a mark.
        """
        askable = tuple(name for name in self._services if self._ids[name])
        return askable if len(askable) > 1 else ()

    def plays(self, number) -> Plays | None:
        """Every play of one episode, and how many times it was watched — None
        where this record was built without plays (the share page's) or the
        episode has none."""
        if self._plays is None:
            return None
        n = _as_number(number)
        found = {source: episodes[n] for source, episodes in self._plays.items()
                 if episodes.get(n)}
        return (Plays(found, self._tz, self.key, season=self.season, number=n)
                if found else None)

    @property
    def removable(self) -> bool:
        """Whether the app's own history holds a play of this season the viewer
        could take back — what the season's "remove all my marks" is drawn by. A
        viewer who linked a service after marking keeps it: removing one's own
        plays is always allowed."""
        return self._plays is not None and bool(self.key) and any(
            (self._plays.get(providers.LOCAL_HISTORY) or {}).values())

    def catches_up(self, number, listed: Sequence) -> bool:
        """Whether marking every episode up to and including `number` would mark
        more than that one — an earlier episode of `listed` (the season's episode
        numbers, as the panel draws them) that nothing holds. Where it would not,
        the catch-up control would only repeat the episode's own mark, and is not
        drawn."""
        n = _as_number(number)
        return any(-1 < _as_number(other) < n and _as_number(other) not in self._watched
                   for other in listed)

    def ticks(self, number) -> tuple[Tick, ...]:
        n = _as_number(number)
        return tuple(Tick(name, n in self._by_source.get(name, ()), self._url_for(name, n),
                          self._asked(name), self._labels[name], name in self._remote)
                     for name in self._services)

    def _asked(self, name: str) -> bool:
        """Whether this source could be asked about this title: it has an id for
        it — the same test `checked_by` makes — or it recorded something of the
        season anyway, which it could only have done by being asked. A library
        read matches titles on the shared identity rather than on an id, so the
        second half is not hypothetical. A history held HERE (the app's own,
        filed under the title's own key) knows every title."""
        return (name not in self._remote or bool(self._ids[name])
                or bool(self._by_source.get(name)))

    def _url_for(self, name: str, number: int) -> str:
        """Where this service's tick goes: the service's own answer
        (`Provider.episode_url`), from its own id and slug alone — and nowhere
        for a history held here, which has no page anywhere to open.

        ASKED OF THE REGISTRY, NEVER BY NAME. This used to know two services'
        addresses and send every other service's tick nowhere; a name the
        registry does not know now raises rather than quietly drawing a tick
        that cannot be followed — every name here came from the tracker's own
        sources, so an unknown one is a bug to see, not a case to tolerate."""
        if name not in self._remote:
            return ""
        ids = {name: self._ids[name], f"{name}_slug": self._slugs[name]}
        return providers.get(name).episode_url(ids, self.season, number)


def _services_for(services: Sequence[str], by_source: Mapping[str, Sequence[int]],
                  ids: Mapping[str, object] | None = None) -> tuple[str, ...]:
    """Whose ticks a row draws, with the fallbacks applied ONCE.

    EVERY SERVICE THIS ACCOUNT SYNCS, not only the ones with something to say
    about this season: a hollow tick is the whole answer to "which of them is
    missing it", and a service dropped for having recorded nothing would leave the
    reader unable to tell "Simkl has not seen this" from "this account has no
    Simkl". Behind that, for an account whose linked services cannot be listed at
    all, a season that recorded something still says who recorded it.

    AND AN ACCOUNT SYNCING NOTHING STILL GETS A TICK PER TRACKER SERVICE THIS
    TITLE CAN BE LOOKED UP AT, in declared order. A tick is a link before it is a
    claim — it opens that episode at that service, which is worth having whether
    or not the reader has an account there. It used to be one Trakt tick, a
    default service named in a module that should know none; asking the registry
    which services keep a watch history, and the title's ids which of those know
    it, is the same row without the name.

    IT IS A FUNCTION RATHER THAN A LINE IN THE CONSTRUCTOR because the ids a tick
    LINKS to are gathered against this same list, and gathering them against the
    raw one is a bug that shipped: the row drew a tick with no link on the one
    surface where the link is the entire point.
    """
    if services:
        # AND BEHIND THEM, ANY SOURCE THAT RECORDED SOMETHING OF THE SEASON
        # without counting for the account — a service unlinked whose plays are
        # still stored. Its episodes are in the row's watched mark (the union),
        # so a filled row with no tick saying whose it is would be a claim with
        # nobody behind it; its tick says who.
        return (*services, *(name for name in sorted(by_source) if name not in services))
    if by_source:
        return tuple(sorted(by_source))
    trackers = providers.tracker_sources()
    return tuple(str(source) for source in providers.registered()
                 if str(source) in trackers and str((ids or {}).get(str(source)) or ""))


def next_episode(total, held) -> int | None:
    """The lowest episode of a season of `total` episodes that nothing holds
    (`held`, watch_history.held_episodes) — what a tracker row's "watched the next
    one" marks — or None: every episode held, or the season's length not known."""
    try:
        count = int(total or 0)
    except (TypeError, ValueError):
        return None
    taken = {_as_number(number) for number in held}
    return next((n for n in range(1, count + 1) if n not in taken), None)


def _as_number(value) -> int:
    """An episode number from whatever the payload spelled it as. -1 rather than
    an exception: an unparsable number simply matches nothing, which draws hollow
    ticks on a row rather than taking the whole panel down."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


async def for_season(user_id: int, key: ItemKey, season: int,
                     ids: Mapping[str, object], *, plays: bool) -> SeasonProgress:
    """One viewer's record of one season of one title, ready for the panel.

    THE IDENTITY IS THE SHARED ONE, which is what lets a second surface ask this
    at all. Plays are filed under the title store's key — the waterfall in
    app/providers/base.py, not any one service's id — so a calendar card, a
    roster row and a board item that name the same title name the same plays (and
    a service's own id in `ids` reaches its plays wherever the store files them,
    watch_history's own-id rule). No provider call, no token and no id
    translation is involved: it is a read of what this app has already stored for
    this person.

    `ids` IS WHERE THE TICKS' LINKS COME FROM and each surface passes its own —
    the roster row's for the tracker, the card's plus the answer's for the
    calendar. Both are the ids that surface would build an outbound button from,
    which is what keeps a service with a working tick and a working button the
    same service.

    ALWAYS A SeasonProgress, NEVER None: a season with nothing recorded still has
    something to say (every synced service drew a hollow tick), and whether that
    is worth drawing is the surface's decision rather than this function's. A
    caller that only wants ticks where there is viewing to show asks `count`.

    ANY TITLE THIS PERSON HAS WATCHED, tracked or not: the plays are every title
    their history names, read by the title's key and its services' own ids, so a
    panel on a show they finished years ago and never tracked ticks it too.

    `plays` HAS NO DEFAULT, because it decides what a page publishes. True hands
    the record every play of each episode — how many times it was watched and on
    which days, the signed-in viewer's own panel. False builds the ticks alone,
    holding no day and no count to draw: the public share page's, whose promise
    is the owner's ticks and nothing more (share_routes' `_owner_progress`). A
    caller has to say which it is.
    """
    # EVERY SERVICE'S EPISODES, EACH ITS OWN. A season read as one service's —
    # once chosen arbitrarily — read "6 watched" beside a row counting 8, with no
    # way to tell that two answers existed. watch_history owns how a source's
    # plays become a season's episodes, so the panel and the row agree.
    state = await watch_history.load_state(user_id, [watch_history.Wanted(
        str(key), dict(ids or {}), frozenset({int(season)}))])
    entry = (state.get("shows") or {}).get(str(key)) or {}
    slots = (entry.get("seasons") or {}).get(str(int(season))) or {}
    by_source: dict[str, list[int]] = {
        str(source): sorted(int(ep) for ep in episodes)
        for source, episodes in slots.items() if episodes}
    # EVERY SERVICE THIS ACCOUNT SYNCS, not only the ones with something to say
    # about this season. A tick per service is only readable if a service that
    # recorded NOTHING still gets one — that hollow mark is the whole answer to
    # "which of them is missing it", and a service that dropped out of the list
    # for having no episodes would leave the reader unable to tell "Simkl has
    # not seen this" from "this account has no Simkl".
    settings = await viewer.settings_for_user(user_id)
    # RESOLVED HERE, not inside SeasonProgress, because `_source_ids` below has to
    # gather ids for the SAME list the ticks are drawn for — see `_services_for`.
    services = _services_for(await watch_history.history_sources(settings, user_id),
                             by_source, ids)
    return SeasonProgress(
        services, by_source,
        # WHAT EACH SERVICE'S TICK LINKS TO. A tick is where you go to correct a
        # record, so it has to open the service that holds the wrong one — every
        # one of them pointing at Trakt was the reported fault. Only the ids this
        # title actually carries travel; a service with none gets no link and its
        # tick is drawn as plain text.
        source_ids=_source_ids(services, ids, entry.get("ids") or {}),
        # EACH SERVICE'S OWN SLUG, because they do not agree on one. A single
        # `slug` holds whichever service wrote last, which made the Trakt link
        # land nowhere whenever the value had come from Simkl — so it is not read
        # here at all. See store.ID_COLUMNS.
        slugs={name: str(ids.get(f"{name}_slug") or "") for name in services},
        season=season,
        plays=watch_history.season_plays(state, key, season) if plays else None,
        tz=watch_history.viewer_tz(settings) if plays else None,
        key=str(key),
        markable=plays and await marks.offered(user_id))


async def for_film(user_id: int, key: ItemKey, ids: Mapping[str, object]) -> Plays | None:
    """Every play of one film this viewer has watched, for the panel's "Watched N
    times", and whether they are offered a mark of it — or None where they have
    no play and no mark to make.

    The same reading a season's plays are (`for_season`): by the film's key and
    its services' own ids, any film watched, tracked or not, no call made. A film
    has no ticks — it is a play on a day, not a checklist — so there is no
    ticks-only form of it, and the public share page asks for none."""
    state = await watch_history.load_state(user_id, [watch_history.Wanted(
        str(key), dict(ids or {}))])
    found: dict[str, list[str]] = {}
    for when, source in watch_history.film_plays(state, key):
        found.setdefault(source, []).append(when)
    markable = await marks.offered(user_id)
    if not found and not markable:
        return None
    settings = await viewer.settings_for_user(user_id)
    return Plays(found, watch_history.viewer_tz(settings), key=str(key), markable=markable)


def _source_ids(services: Sequence[str], ids: Mapping[str, object],
                known: Mapping[str, object]) -> dict[str, str]:
    """The id each service knows this title by, for the links its ticks carry.

    THE CALLER'S IDS ARE NOT THE ONLY PLACE THEY LIVE, and taking them as such is
    what left half the ticks unlinked. A roster row is filed under the shared
    identity waterfall and keeps whichever service ids it happened to arrive with
    — a season added from Trakt carries a Trakt id and no Simkl one, for ever,
    even on an account that syncs both. But each service's PLAYS name the title by
    that service's own id (`known`, the watch state's ids for it). Measured on a
    real roster: 41 of 46 seasons had no Simkl id on the roster row while the
    service's own record of them carried one.

    So the caller's ids are asked first and the plays fill the gaps. A service
    still missing after both simply has no link, and its tick is drawn as text
    rather than pointing somewhere unhelpful.
    """
    found = {name: str(ids[name]) for name in services if str(ids.get(name) or "")}
    for name in services:
        if name not in found and str(known.get(name) or ""):
            found[name] = str(known[name])
    return found
