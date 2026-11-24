"""What a season's record BECOMES as its life proceeds.

ONE JOB — the transitions. store.py owns the tables and answers "what is written
where"; this module answers "what happens next", and it is the only place that
knows the order the two tables are written in when a season moves between them.
A route calls a verb here rather than assembling a transition out of store
primitives, because a transition assembled at a call site is a transition that
exists in as many versions as there are call sites.

THE LIFE OF A SEASON, and the verb that carries each step:

  1. BEFORE IT AIRS       one premiere record on the month it premieres in.
                          Written where the premiere is learned of — the
                          calendar import, and the month's own build — because
                          store.premiere_kind() decides series-vs-season ONCE, at
                          the moment the record is made.
  2. FIRST EPISODE AIRS   follow(): copied onto the viewer's list. The premiere
                          record STAYS; the month's first notice is what it is
                          for, and that notice is about what began that month
                          whatever the title has since become.
  3. IT FINISHES AIRING   follow() again: keepup becomes catchup. The two are
                          states of one row, so this is an update and not a
                          second record.
  4. THE VIEWER FINISHES  finish(): off the list, onto the month the WATCH
                          HISTORY says it was finished in — where the tracker
                          holds that month (finish_of). Where it does not, or no
                          play dates the finish, the season stays listed and its
                          row says why; take_off_list() is the viewer taking it
                          off with no record.
  5. THE VIEWER GIVES UP  give_up(): off the list, onto the month the CLOCK says
                          it is. Un-abandoning is take_back(), and the month row
                          does not survive it.
  6. IT TURNS OUT NOT TO
     HAVE BEEN FINISHED   reopen(): a season is completed on the episode count
                          known at the time, and providers learn of more later.
                          The month's verdict is withdrawn, the season goes back
                          onto the viewer's list carrying the came-back marker,
                          and reconcile_history() is what notices — from the
                          plays the watch-history pull has already reported, so
                          there is no detection step and no sweep of its own.
                          The sign is an episode PAST the finale the verdict
                          recorded; an episode inside it is step 7.
  7. THE VIEWER WATCHES
     IT AGAIN             asked, never done: an episode of a season an earlier
                          month finished is an offer to start a re-watch, and its
                          finale an offer to record it completed again. See
                          Rewatch for why neither happens by itself.
  8. THE VIEWER TAKES
     BACK A MARK          plays_removed(): a completion this month filed on
                          the app's own plays, no longer whole without them,
                          goes back onto the list — done, not asked, because
                          the viewer's own act is what changed it.

A COMPLETED VERDICT CAN BE QUESTIONED FROM THE OTHER DIRECTION TOO, and that one
is asked rather than acted on. A season is completed on what the services said at
the time, and a verdict never recomputes itself — that is what settling means. But
a service can later stop saying it: somebody sets a season back to unwatched, and
the record goes on asserting a number nobody reports any more. unbacked_verdicts()
notices, reopen() is what the viewer's yes runs, and nothing happens without one.

WHY 4 AND 5 TAKE THEIR MONTH FROM DIFFERENT PLACES, and it is not an
inconsistency. Finishing a season is something the history can date: the finale
was watched on a day, and that day names the month, however long ago it
was and whichever month is on screen. Giving up is not in the history at all — it
is an act performed today, so today is when it happened. Dating an abandon from
the month being viewed would let somebody browsing March record a decision they
made in September as March's.

THIS MODULE REACHES FOR NO PROVIDER ITSELF, and the one transition that needs a
provider is handed the means to ask. Keepup becoming catchup in particular is
derived from data already in hand: the season lookup made for every listed season
on every load reports the episode count and the last air date, and a date in the
past means the season has finished airing. That is also what heals a record whose
kind was guessed for it — the first load re-derives every one of them from the
dates. A reopening is the exception, because "how long is this season NOW" is the
one question the records cannot answer and is the whole reason it is reopening; it
takes a SeasonLookup to ask with, so the call still belongs to the caller and a
test can count how many were made.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Container, Iterable, Mapping, Sequence
from datetime import date, datetime, timezone
from typing import NamedTuple

from . import counts, discord_fmt, history_passes, live, store, watch_history
from .store import RecordKind
from .. import clock, db
from ..providers.base import ItemKey, parse_item_key
from ..sources import prefs as source_prefs

# How a reopening asks what a season looks like now: given the stored record and
# the season number, whatever the provider currently says about it — the same
# fields a season lookup reports — or an empty mapping when it could not say.
# A parameter rather than a call wired in here, so this module goes on reaching
# for nothing and the number of lookups a reopening costs is countable from
# outside it.
SeasonLookup = Callable[[dict, int], Awaitable[Mapping]]

# How a settled verdict is asked what its services say about that season NOW:
# given the stored record and the season number, the per-source counts the watch
# state currently holds. A parameter for the same reason SeasonLookup is one —
# this module reaches for nothing itself — and it is deliberately NOT awaitable,
# because everything it can answer from is already in hand by the time a month is
# rendered. A version of it that could fetch would turn drawing a page into a
# provider call per settled row.
LiveCounts = Callable[[dict, int], Mapping[str, int]]


class MonthShape(NamedTuple):
    """The four collections a month's readers draw from, kept apart.

    THEY ARE SEPARATE BECAUSE THEY ANSWER DIFFERENT QUESTIONS. The premieres say
    what BEGAN in the month; the settled records say what the month DECIDED; the
    listed records say what the VIEWER has in hand right now and belong to no
    month at all. They were once one filtered list shared between three readers,
    and the readers came to disagree about which of the three questions they were
    answering.

    The two premiere kinds stay apart for the same reason one level down: they are
    two distinct sections of the month's first notice, and re-splitting one list by
    season number at each render is how the two come to disagree.
    """
    series_premieres: list[dict]
    season_premieres: list[dict]
    settled: list[dict]
    listed: list[dict]

    def premieres(self) -> list[dict]:
        """Both premiere kinds in one list, for a reader that genuinely wants
        every announcement the month made and will not re-split them."""
        return [*self.series_premieres, *self.season_premieres]


class Placement(NamedTuple):
    """Where the tracker currently holds a season. `month` is None when the
    record is the viewer's own, because a viewer record belongs to no month."""
    record: dict
    month: str | None


class HistoryQuestions(NamedTuple):
    """What a history pull turned up that only the viewer can settle.

    TWO QUESTIONS, NOT ONE LIST, because they are asked for opposite reasons and
    answering yes to them does opposite things. `unknown` is a season nothing
    anywhere has heard of — saying yes means going and finding out about it.
    `given_up` is a season the viewer deliberately turned away and has been
    watching again — saying yes means withdrawing that verdict, which is a record
    that already exists moving back, and undoing the calendar turn-away that came
    with it.

    Neither is acted on here. Both are things the tracker can see but must not
    decide: quietly re-adding something somebody chose to drop is exactly as wrong
    as quietly ignoring that they have gone back to it.
    """
    unknown: list[watch_history.EpisodePlay]
    given_up: list[watch_history.EpisodePlay]
    # THE THIRD QUESTION A PLAY CAN RAISE: a season an earlier month recorded
    # finished, watched again since. See Rewatch.
    rewatched: list["Rewatch"]


class Rewatch(NamedTuple):
    """A season an earlier month recorded as finished, with an episode of it
    watched again since — and which of two offers that play makes.

    TWO OFFERS, DECIDED BY WHICH EPISODE IT WAS. An episode short of the finale is
    somebody going back to something: the offer is to start a re-watch, which puts
    the season on their list counting from that play and leaves the earlier
    month's record alone. The FINALE is a viewing that finished the season again,
    so the offer is to record it completed in the month it was watched. Neither
    is done unasked, because a single episode watched for old times' sake is the
    commonest re-watch there is, and filing a completed season on its strength
    puts one where it does not belong.

    `play` is the one the question is about: the finale if the batch held it,
    otherwise the first episode watched again. `month` is the month whose record
    says the season was finished, which is what the sentence names.
    """
    play: watch_history.EpisodePlay
    month: str
    finale: bool


class UnbackedVerdict(NamedTuple):
    """A settled COMPLETED record whose services no longer stand behind it, and
    everything the viewer needs to be shown to decide what to do about it.

    `sources` NAMES ONLY THE SERVICES THAT WITHDREW, not every service that
    answered, because that is the sentence the viewer is owed: this one said you
    had finished it and now says you have not. `now` is the whole current reading
    beside it, so the two numbers can be shown side by side rather than the viewer
    being told something changed and left to work out what.

    `decider` NAMES THE SERVICE THAT DECIDES THIS ACCOUNT'S COUNTS when the
    verdict is unbacked because the QUESTION MOVED rather than because anything
    was retracted — the viewer made a different service their primary and it does
    not report the season finished. Empty for the ordinary retraction, and the
    two are told apart by it: `sources` names services that changed their minds,
    `decider` names one that never made the claim and is now the one being asked.
    A verdict can be both, and a retraction is the more specific thing to say.

    THE RECORD ITSELF TRAVELS UNTOUCHED. Nothing here is a decision — a verdict is
    only ever withdrawn by reopen(), and only ever because somebody said so.
    """
    record: dict
    month: str
    sources: list[str]
    now: dict[str, int]
    decider: str = ""


def listed_kind(show: Mapping) -> RecordKind:
    """Whether a season on the viewer's list is one they are KEEPING UP with or
    one they have to CATCH UP on, from the air dates already in hand.

    A season that has finished airing is a pile to get through; one still going is
    something to keep pace with. A binge release is over the day it lands, so it
    is a catch-up from the start however recent it is — the whole season exists
    and none of it is going to arrive week by week.

    NOTHING THAT HAS NOT STARTED AIRING IS A CATCH-UP, whatever its cadence says.
    A binge season announced for a date still ahead reads as one here — it drops
    all at once, so the cadence is 'b' from the moment the date is known — and it
    would then be offered as a pile to get through weeks before a single episode
    of it exists. There is nothing to catch up ON yet, so it is the waiting state
    or nothing at all; a season that has not begun properly belongs to its month's
    announcement rather than to this list at all (see advance).

    A SEASON NOTHING KNOWS RIGHT NOW (discord_fmt.season_known) keeps the kind it
    has: its flags are None, and reading them would move a catch-up to keep-up
    because a service was down. One that has no list kind yet waits as keep-up,
    the state that claims nothing about it.
    """
    if not discord_fmt.season_known(show):
        kind = show.get("kind")
        return RecordKind(kind) if kind in store.USER_KINDS else RecordKind.KEEPUP
    if not show.get("started_airing"):
        return RecordKind.KEEPUP
    if show.get("cadence") == "b":
        return RecordKind.CATCHUP
    return RecordKind.CATCHUP if show.get("finished_airing") else RecordKind.KEEPUP


def is_finished(show: Mapping) -> bool:
    """Whether the viewer has seen every episode the season is known to have.

    `total` of 0 means the lookup could not say how long the season is, which is
    not the same as a season with nothing in it — treating it as finished would
    complete every title the provider was briefly unable to answer about.
    """
    total = int(show.get("total") or 0)
    return total > 0 and int(show.get("watched") or 0) >= total


async def follow(user_id: int, show: dict) -> dict:
    """Take up a season: put it on the viewer's list, or move the one already
    there between keepup and catchup. Returns the stored record.

    ONE VERB FOR BOTH because they are one statement — "this season is the
    viewer's to get through, and here is where it stands". A season is on the
    list at most once, so arriving and moving kind are an insert and an update of
    the same row rather than two different things to remember to do.
    """
    return await store.add_user_record(
        user_id, {**show, "kind": listed_kind(show)})


def by_source_of(show: Mapping) -> dict:
    """What each service said about a season, ready to be frozen onto a month.

    Read off a LIVE show, where the numbers came from, rather than re-derived at
    the moment a verdict is written — the two would be a second opinion about the
    same season, taken at a different instant. Empty for a row that never went
    through the live pass, which reads back as "no breakdown was written down".
    """
    return {name: dict(show.get(name) or {})
            for name in ("watched_by_source", "total_by_source")
            if show.get(name)}


async def finish(user_id: int, key: ItemKey, season: int, *, month: str,
                 by_source: dict | None = None) -> dict | None:
    """The viewer finished the season, so it leaves their list and becomes
    `month`'s completed record. None if it was not on the list.

    THE MONTH IS THE CALLER'S TO NAME AND IT COMES FROM THE WATCH HISTORY —
    watch_history.season_completed_map dates the day the season became whole,
    and that date names the month. Not the clock: a season finished in July is July's record
    however many months later the tracker is next opened, and reading the clock
    here is how a browse of an old month would have re-dated somebody's viewing.
    """
    return await store.migrate_to_month(user_id, key, season, month=month,
                                        kind=RecordKind.COMPLETED,
                                        by_source=by_source)


async def give_up(user_id: int, show: dict, *, month: str,
                  abandoned_form: str) -> dict:
    """The viewer gave up on the season, so it leaves their list and
    becomes `month`'s abandoned record. Returns the record written.

    `month` IS THE CLOCK'S CURRENT MONTH, whichever month is on screen — see this
    module's header for why this one and not the viewed month.

    `abandoned_form` IS REQUIRED: the line the month draws the abandon with
    (discord_fmt.freeze_form), frozen now because it reads the season's airing
    facts, which the record does not keep — written later, there would be
    nothing left to draw it from.

    A season that is not on the viewer's list is still given up on, and the record
    is written outright rather than migrated: a premiere nobody ever started
    airing has no listed row to move, and refusing there would make the control
    silently do nothing on exactly the rows it is most often pressed on.
    """
    key, season = store.record_key(show), int(show["season"])
    moved = await store.migrate_to_month(user_id, key, season, month=month,
                                         kind=RecordKind.ABANDONED,
                                         abandoned_form=abandoned_form,
                                         by_source=by_source_of(show))
    if moved is None:
        moved = await store.add_month_record(user_id, month, {
            **show, "kind": RecordKind.ABANDONED, "abandoned_form": abandoned_form})
    await departed(user_id, key, season)
    return moved


async def departed(user_id: int, key: ItemKey, season: int) -> None:
    """The viewer took a season off the tracker — gave it up, or pressed its ✕
    on the month under way — so the viewing the tracker knew of is ANSWERED.

    A FORCED REFRESH RE-READS THE MONTH'S HISTORY FROM ITS FIRST DAY, and hands
    back the very plays that had put the season in hand. With the season gone
    they match nothing (or match the verdict just written), so they came back as
    a question — "you watched this, add it?", "you gave this up and went back to
    it" — about the viewing the viewer had just ended. That is the history
    question answered no before it was asked, so it is recorded as exactly that:
    a history refusal covering the latest play of each episode the tracker knew
    of (plays_answered; with none dated, the moment itself), and watching more
    afterwards asks as it would after any refusal. Putting the season back on
    the list withdraws it (store.clear_prompt_dismissal).

    A REFUSAL THAT ALREADY SAYS MORE IS KEPT: a verdict refusal covers every
    play for ever, and one for this month every play until it turns, so writing
    a watermark over either would start asking about plays they had settled.
    """
    held = (await store.dismissed_prompts(user_id)).get((str(key), int(season)))
    if held is not None and held.kind in (store.DISMISSAL_VERDICT, store.DISMISSAL_MONTH):
        return
    covered = await plays_answered(user_id, key, season, None)
    await store.dismiss_prompt(user_id, key, season, store.DISMISSAL_HISTORY,
                               covered=covered or None)


async def with_stored_facts(user_id: int, records: list[Mapping], *,
                            settings) -> list[dict]:
    """`records` with what the title store says about each one's season laid on
    — its facts, stamped known — or NOT KNOWN where the store holds nothing
    (live.month_facts with nothing answered: the walk a month draws its rows by,
    in the viewer's totals order, asking nobody).

    FOR A RECORD A PATH HANDS `listed_kind` OR `follow` STRAIGHT FROM STORAGE —
    a completion withdrawn, an abandon taken back, a re-watch started. A stored
    record keeps no season facts (store.SEASON_FACTS), so handed over raw it is
    NOT KNOWN and keeps whatever kind it had; laid on what the store knows, a
    season that finished airing goes back as a catch-up the moment it is
    listed, rather than one load later."""
    facts = await live.month_facts(settings, records, order=await live.totals_order(user_id))
    return [{**record, **facts.get(live.live_key(record), live.NOT_KNOWN)}
            for record in records]


async def take_back(user_id: int, key: ItemKey, season: int, *,
                    month: str, settings) -> dict | None:
    """Un-abandon: `month`'s abandoned record migrates back onto the viewer's
    list, under whichever kind the air dates say. None if that month has no such
    record.

    THE MONTH ROW DOES NOT SURVIVE. A month records what it settled, and this one
    no longer settled it — leaving the row behind would have the month go on
    announcing a verdict the viewer has just withdrawn.
    """
    record = await store.find_month_record(
        user_id, month, RecordKind.ABANDONED, key, season)
    if record is None:
        return None
    (known,) = await with_stored_facts(user_id, [record], settings=settings)
    return await store.migrate_to_user(user_id, key, season, month=month,
                                       from_kind=RecordKind.ABANDONED,
                                       kind=listed_kind(known))


async def reopen(user_id: int, placement: Placement, *,
                 look_up: SeasonLookup) -> dict | None:
    """A season the viewer had finished turned out to have more of it: the
    month's completed verdict is withdrawn and the season goes back onto their
    list, marked as having come back. Returns the listed record, or None if the
    month record had gone in the meantime.

    THE MARKER IS SET AS THE RECORD IS RE-ADDED AND BEFORE THE OLD MONTH ROW
    GOES, which is why it is store.migrate_to_user's `came_back` argument rather
    than a call made after it. That completed record is the only thing that
    remembers the season was ever finished, and it is about to stop existing —
    "completed in July" has turned out not to be true, so July no longer settled
    it. Between a delete and a separate flag write there would be a moment when
    nothing remembered, and a failure in that moment would lose it in silence.
    The flag is the only thing that survives the move, and it is what the page
    draws the marker from.

    ONE LOOKUP, HERE, FOR THE SEASON — never one per episode. The caller reduces
    a history pull to the seasons it touched before any of this runs, so a show
    whose whole nine-episode return was watched in one sitting costs one call,
    and a season nothing was watched of costs none.

    A LOOKUP THAT SAYS NOTHING leaves the counts as the verdict had them, and the
    season may go straight back to being completed on the very next transition.
    That is the honest answer when nothing further is known to exist, and it is
    cheaper than holding a season open on the strength of a failed read.
    """
    record = placement.record
    key, season = store.record_key(record), int(record["season"])
    detail = dict(await look_up(record, season) or {})
    fresh = {**record, **detail, "season": season}
    moved = await store.migrate_to_user(
        user_id, key, season, month=str(placement.month),
        from_kind=RecordKind.COMPLETED, kind=listed_kind(fresh), came_back=True)
    if moved is None or not detail:
        return moved
    # What the lookup now says, written onto the row that is back on the list.
    # This is an update rather than an insert, and `came_back` is not one of the
    # columns an update may touch (see store._UPDATABLE_USER_COLUMNS), so the
    # marker just set survives the second write.
    return await follow(user_id, fresh)


class Unmarked(NamedTuple):
    """What taking back some of the app's own plays did to the tracker: the
    completions withdrawn back onto the viewer's list (`reopened`, the listed
    records), and the open questions closed because the episode they asked about
    holds no play any more (`closed`, (key, season) each)."""
    reopened: list[dict]
    closed: list[tuple[str, int]]


async def plays_removed(user_id: int, seasons: Iterable[tuple[ItemKey | str, int]], *,
                        settings) -> Unmarked:
    """The viewer took back some of the app's own plays of `seasons` — an Undo,
    a play's ✕, a season's marks wiped — and the tracker follows: what the plays
    made true and no longer is, is withdrawn. Every removal of the app's own plays
    calls this AFTER deleting, for the seasons it touched; it reads the plays as
    they now stand.

    A COMPLETION THE CURRENT MONTH FILED, NO LONGER WHOLE, GOES BACK ONTO THE
    LIST. A mark is news, so a load after the marks that made a season whole files
    it finished; taking them back without this left the row "completed" on plays
    that no longer exist, which reads as the Undo not undoing. WHOLE BY THE
    COUNTING SOURCES, as the row's own count is reached — each source the account
    counts (watch_history.history_sources, less what it retired), in its order,
    the first with a number deciding (counts.primary_count) against the total the
    verdict recorded, the viewer's floor applied — so a season another counted
    service still holds whole stays finished. The move is the store's own
    (store.migrate_to_user, which `reopen` makes too): the month's verdict row
    goes and the season is listed again, under the kind the store's facts for
    the season say (`with_stored_facts`). WITHOUT `came_back`: that
    marker says a season turned out to have MORE episodes, and nothing came back
    here — the viewer's own record changed.

    ONLY THE CURRENT MONTH, AND ONLY WHILE IT IS OPEN. A closed month's
    membership is frozen — what it recorded is not a live claim, and a play taken
    back today must not rewrite what an earlier month settled. An earlier month's
    completion stays exactly as it is, as the re-watch rules leave it.

    AN OPEN QUESTION ABOUT A PLAY THAT HAS GONE IS CLOSED. A stored question
    (store.open_prompts) names one episode of a season and is re-judged on every
    load against the records, never against the plays (standing_questions), so
    one raised by a mark would go on asking "you watched this — add it?" about a
    viewing the viewer had just taken back. While the episode it names is still
    played anywhere the question still stands; once it holds no play of any
    source, it is closed.

    NEITHER WHILE A SERVICE'S HISTORY IS STILL BEING READ FOR THE FIRST TIME
    (history_passes.FirstReads.holds): that service's plays are in no state yet,
    so "no longer whole" and "no play of any source" could be its silence. The
    plays are gone all the same; the month under way is decided again once the
    read has finished.

    Returns what it did, so the answer to the removal can say so."""
    wanted = {(str(key), int(season)) for key, season in seasons}
    if not wanted or (await history_passes.first_reads(settings, user_id)).holds:
        return Unmarked([], [])
    today = clock.today()
    month = store.month_key(today.year, today.month)
    doc = await store.load_month(user_id, month)
    completed = []
    if doc is not None and not doc.get("closed"):
        for key, season in sorted(wanted):
            found = await store.find_month_record(user_id, month, RecordKind.COMPLETED,
                                                  parse_item_key(key), season)
            if found is not None:
                completed.append(found)
    prompts = [row for row in await store.open_prompts(user_id)
               if (str(row["key"]), int(row["season"])) in wanted]
    if not completed and not prompts:
        return Unmarked([], [])

    tz = watch_history.viewer_tz(settings)
    state = await watch_history.load_state(user_id, watch_history.wanted(
        [*completed, *({"key": str(row["key"]), "ids": row["ids"], "season": row["season"]}
                       for row in prompts)]))
    floored = watch_history.apply_history_floor(state, watch_history.history_floors(completed),
                                                tz)
    retired = (await source_prefs.load(user_id)).retired_trackers()
    order = [name for name in await watch_history.history_sources(settings, user_id)
             if name not in retired]
    watched = watch_history.watched_map(floored)

    reopened = []
    for record in completed:
        key, season = str(record["key"]), int(record["season"])
        total = int(record.get("total") or 0)
        per_source = {name: count for name, count
                      in (watched.get((key, season)) or {}).items() if name in order}
        if not total or counts.primary_count(per_source, order) >= total:
            continue
        # Listed under the kind the season's facts say — the store's, through the
        # month's own walk — so a season that finished airing goes back as a
        # catch-up now, not after the next load.
        (known,) = await with_stored_facts(user_id, [record], settings=settings)
        moved = await store.migrate_to_user(
            user_id, parse_item_key(key), season, month=month,
            from_kind=RecordKind.COMPLETED, kind=listed_kind(known))
        if moved is not None:
            reopened.append(moved)

    closed = []
    for row in prompts:
        key, season = str(row["key"]), int(row["season"])
        played = watch_history.season_plays(state, key, season)
        if any(episodes.get(int(row["number"])) for episodes in played.values()):
            continue
        await store.close_prompt(user_id, parse_item_key(key), season)
        closed.append((key, season))
    return Unmarked(reopened, closed)


class Finish(NamedTuple):
    """Where a season the viewer has finished is recorded: `month` ('YYYY-MM'),
    the month of the day it became whole, or "" where no play of it is dated —
    and `files`, whether the tracker may record it there (a month it holds).

    A FINISH THAT DOES NOT FILE IS A ROW LEFT ON THE LIST, and the row says why
    (`unfiled_sentence`) and offers what the viewer may do about it: take it off
    the list with no month record (`take_off_list`), or — for a month that is
    over — fill that month in (backfill.fill)."""
    month: str
    files: bool


def finish_of(row: Mapping, completed_on: Mapping[tuple[str, int], str],
              tracked: Container[str]) -> Finish | None:
    """THE ONE DECISION about a listed season the viewer has finished: None
    while it is not finished (`is_finished`); otherwise the month its history
    names (`completed_on`, watch_history.season_completed_map) and whether that
    is a month the tracker holds (`tracked`, the account's months).

    A FUNCTION OF THE ROW, THE HISTORY AND THE TRACKED MONTHS, and nothing else,
    so the month under way (`advance`, which also draws what it left), the held
    rows' drain (unsettled.py) and the two buttons a stuck row offers all reach
    the same answer about the same season. finish_if_done says why each refusal
    is the rule."""
    if not is_finished(row):
        return None
    month = str(completed_on.get(live.live_key(row)) or "")[:7]
    return Finish(month, bool(month) and month in tracked)


def unfiled_sentence(found: Finish) -> str:
    """Why a finished season is still on the list, as its row says it."""
    if not found.month:
        return "Finished — no date says when"
    year, month = store.parse_month_key(found.month)
    return f"Finished in {date(year, month, 1):%B} {year} — a month you don't track"


async def finish_if_done(user_id: int, row: dict,
                         completed_on: Mapping[tuple[str, int], str],
                         tracked: Container[str]) -> Finish | None:
    """Settle `row` onto the month its history names, where it is finished and
    that is a month the tracker holds (`finish_of`). Returns the decision: None
    for a season not finished, a Finish that `files` for one settled and gone
    from the viewer's list, and one that does not for a finished season left on
    it — which its row then explains.

    ITS OWN VERB BECAUSE TWO PASSES REACH IT. advance() runs it for the month under
    way, which is the ordinary case; the held-row drain (unsettled.py) runs it for
    a rebuilt list whose seasons have never been through advance at all, because
    the months they were held on had already ended. Written twice, the two would
    drift on the one question that matters here — whether an undated finish may be
    recorded — and that is a question about somebody's records being wrong rather
    than merely late.

    A SEASON WITH NO DATED LAST EPISODE IS LEFT ON THE LIST. "Finished, month
    unknown" would have to guess a month, and a wrong completed record is worse
    than a season that lingers. The date the history gives names the month, and
    that month is usually not the one being looked at.

    AND A SEASON WHOSE DATE NAMES A MONTH THE TRACKER NEVER TRACKED IS LEFT THERE
    TOO, which is the same rule widened by one word: a settle onto such a month
    CREATES it, because the writes underneath do (store.migrate_to_month opens
    with an INSERT ... ON CONFLICT DO NOTHING). So a season last watched in 2022
    conjured a 2022 month out of an ordinary read of today's — an open, unfrozen
    month holding one record that nobody asked for, weeks or years behind
    everything else the account tracks. Filling a past month in is what the
    watch-history backfill is for; it works months out from what was actually
    watched and writes them outright, which is a deliberate act rather than a side
    effect of looking at something else.

    WHAT THAT LEAVES BEHIND IS A ROW ON THE LIST that the history says is
    finished, and that is the honest state rather than a tidy one: the tracker can
    see the completion and has nowhere it may record it. NOTHING SETTLES IT
    AUTOMATICALLY. The row says why, in one sentence (`unfiled_sentence`), and
    offers the viewer the two things they may do: take it off the list with no
    month record (`take_off_list` — the plays still say it was watched), or, where
    the month it names is over, fill that month in from the history
    (backfill.fill), after which this files it there like any other finish.
    """
    found = finish_of(row, completed_on, tracked)
    if found is not None and found.files:
        await finish(user_id, store.record_key(row), int(row["season"]), month=found.month,
                     by_source=by_source_of(row))
    return found


class FinishReading(NamedTuple):
    """What `finish_of` decides listed seasons from, read from the stored
    history: each record with its count (`rows`), the day each season became
    whole (`completed_on`) and the months the tracker holds (`tracked`)."""
    rows: list[dict]
    completed_on: dict[tuple[str, int], str]
    tracked: set[str]


async def read_finishes(user_id: int, records: list[dict], *,
                        settings) -> FinishReading | None:
    """Listed `records` as a finish is decided about them away from the month's
    own build — the held-row drain (unsettled.py) and a stuck row's two buttons —
    or None while a history is still being read for the first time
    (history_passes.FirstReads.holds), when nothing is decided.

    ONE READING FOR BOTH, so the drain and a press cannot count differently: the
    records' own floors applied (watch_history.current_state), each count the
    first counting source's (counts.primary_count) in the account's order
    (watch_history.history_sources — the question the live pass asks, so a
    season settled here and one settled by `advance` are settled on the same
    service's number), each finish day season_completed_map's. ONE NUMBER: a
    verdict written onto a month cannot be two — app/distrakt/counts.py owns
    which one it is."""
    state = await watch_history.current_state(settings, user_id, records)
    if watch_history.first_reads(state).holds:
        return None
    watched = watch_history.watched_map(state)
    order = await watch_history.history_sources(settings, user_id)
    return FinishReading(
        [{**record, "watched": counts.primary_count(watched.get(live.live_key(record)), order)}
         for record in records],
        watch_history.season_completed_map(state, watch_history.viewer_tz(settings)),
        set(await store.list_months(user_id)))


async def standing_finish(user_id: int, key: ItemKey, season: int, *,
                          settings) -> Finish | None:
    """`finish_of`'s decision about one season on the viewer's list, from the
    stored history as it stands now — what a stuck row's buttons are checked
    against when pressed, so a press acts only on a season the decision still
    leaves there. None where the list does not hold it, it is not finished, or a
    history's first read holds."""
    record = await store.find_user_record(user_id, key, season)
    if record is None:
        return None
    reading = await read_finishes(user_id, [record], settings=settings)
    if reading is None:
        return None
    return finish_of(reading.rows[0], reading.completed_on, reading.tracked)


async def take_off_list(user_id: int, key: ItemKey, season: int) -> bool:
    """A finished season the tracker may not record leaves the viewer's list at
    their word, with NO month record — the plays still say it was watched, and
    the backfill can still file it on its month later. True if it was listed.

    THE LIST'S OWN REMOVAL (store.remove_user_record), the one a ✕ makes on the
    month under way, then `departed`, so a refresh re-reading the month does not
    ask "you watched this — add it?" about the viewing just put away.

    AND NO WATCHLIST DEPARTURE (watchlist_writes.expect). That hook is for the
    viewer's two ways of giving a show up — the ✕ takes back the app's own write
    at a service, an abandon drops it there — and a season finished is neither:
    it is a completion the tracker could not file, and a completion leaves the
    tracker as every other does, its list rows forgotten and nothing changed at
    the service."""
    gone = await store.remove_user_record(user_id, key, season)
    if gone:
        await departed(user_id, key, season)
    return gone


async def find_season(user_id: int, key: ItemKey, season: int, *,
                      month: str) -> Placement | None:
    """Where this season is held, searched cheapest-and-likeliest first.

    THE ORDER IS THE POINT, and it is the order a watch-history reconciliation has
    to ask in. An episode just seen is nearly always for something the viewer is
    already part-way through, so their own list is asked first — one read, and it
    answers most of the time. Failing that it is something that began this month
    but has not reached the list yet. Only when both come up empty is it worth
    walking back over what earlier months settled, newest first, which is why
    store.walk_settled is a generator: the walk stops at the first match instead
    of loading a viewing life to answer a question about last month.

    None means nothing anywhere knows about this season. That is a real answer and
    not a failure — it is the case where guessing would cost a provider call for
    every unmatched episode of a viewing life, so the caller asks the viewer
    instead.
    """
    listed = await store.find_user_record(user_id, key, season)
    if listed is not None:
        return Placement(listed, None)
    for kind in sorted(store.PREMIERE_KINDS):
        record = await store.find_month_record(user_id, month, kind, key, season)
        if record is not None:
            return Placement(record, month)
    wanted = (str(key), int(season))
    async for past_month, records in store.walk_settled(user_id, before=month):
        for record in records:
            if (record["key"], int(record["season"])) == wanted:
                return Placement(record, past_month)
    return None


async def find_shown_season(user_id: int, key: ItemKey, season: int, *,
                            month: str) -> Placement | None:
    """Where a season the month's PAGE is drawing is held — including a verdict
    `month` has already reached.

    A SECOND QUESTION, NOT A WIDER FIND_SEASON, and the difference is which rows
    each answer is allowed to cover. find_season answers "where could a play that
    has just arrived still land", and its bound on the settled walk is written for
    that: a reconciliation has already set aside everything this month settled
    before it asks, so for that caller those records really are asked about by
    other means. The page has no such step. It draws what the month settled — a
    season finished or given up on this month is a row on screen, with a modal to
    open and ids to open it with — and asking find_season about one gets None,
    because the viewer's list no longer holds it (it left when it settled), the
    premiere step asks only about store.PREMIERE_KINDS, and the walk starts one
    month earlier. Three misses, and the row the page just drew reads as a season
    the tracker has never heard of.

    WIDENING find_season INSTEAD WOULD CHANGE WHAT A PLAY DOES, which is the thing
    that must not move: reconcile_history's own guard is what keeps a season this
    month has already settled from being reopened, and the abandon control would
    start finding a completed verdict and filing a second one beside it, putting
    one season on the page twice under two headings. So the search that exists is
    reused rather than rewritten — this asks it first, then asks the one place it
    deliberately steps over — and nothing that reconciles anything can reach the
    extra read.
    """
    placed = await find_season(user_id, key, season, month=month)
    if placed is not None:
        return placed
    for kind in sorted(store.SETTLED_KINDS):
        record = await store.find_month_record(user_id, month, kind, key, season)
        if record is not None:
            return Placement(record, month)
    return None



# How far a play's own timestamp may trail a refusal and still count as older
# than it. The two clocks are not the same clock: `watched_at` is the SERVICE's
# and the refusal's is OURS, so an episode marked watched moments before the ✗
# was pressed can come back reading a second or two after it. Without the margin
# that play would look like new evidence and re-ask immediately, which is the one
# outcome a refusal must never produce. A minute is far below the gap between a
# refusal and a genuine next viewing, and far above any plausible skew.
_DISMISSAL_GRACE_SECONDS = 60


def _still_declined(play: watch_history.EpisodePlay,
                    declined: dict[tuple[str, int], store.Refusal],
                    address: tuple[str, int], tz) -> bool:
    """Whether a refusal still covers this play.

    A VERDICT REFUSAL COVERS EVERYTHING, for ever — that question is a standing
    condition and saying no to it means stop asking (see store.dismiss_prompt).
    A HISTORY refusal is a watermark: it covers the viewing it was made about and
    every play reported at or before it, and nothing after. So watching another
    episode — or the same one again — asks again, while a forced refresh
    re-reading the month from its first day hands back evidence already answered
    and is correctly ignored. A refusal FOR THIS MONTH covers every play in the
    viewer's month it was made in, and asks again about a play in any later one.

    WHAT A HISTORY REFUSAL COVERS IS THE PLAYS IT ANSWERED, where it recorded
    them (store.Refusal.covered): the latest play of each episode the tracker
    knew of when it was made. A play of any other episode, or a later play of
    one of those, is watching more. The clock is only the mark for a refusal
    written before that was recorded, and it could not tell apart two plays a
    service stamped in the same minute, or a play logged with an earlier date.

    A PLAY THAT CANNOT DATE ITSELF STAYS COVERED. With no usable timestamp there
    is no way to show the play is new, and the viewer's refusal is the only thing
    actually known — honouring it beats guessing, because guessing wrong here
    means putting a question somebody has already answered back in front of them.
    """
    found = declined.get(address)
    if found is None:
        return False
    kind, dismissed_at, covered = found
    if kind not in (store.DISMISSAL_HISTORY, store.DISMISSAL_MONTH):
        return True
    when = watch_history.watched_at_epoch(play.watched_at)
    if when is None:
        return True
    if kind == store.DISMISSAL_MONTH:
        return (watch_history.local_day(play.watched_at, tz)[:7]
                <= watch_history.local_day(_utc_stamp(dismissed_at), tz)[:7])
    if covered is not None:
        answered = covered.get(int(play.number))
        return answered is not None and when <= answered
    return when <= dismissed_at + _DISMISSAL_GRACE_SECONDS


async def plays_answered(user_id: int, key, season: int,
                         asked: dict | None) -> dict[int, int]:
    """What a history refusal made now answers: the latest play of each episode
    of the season the tracker knows of, with the play that raised the question
    (`asked`, the open prompt's row) folded in. See _still_declined for how a
    later play is measured against it.

    THE QUESTION'S OWN PLAY IS ADDED rather than trusted to be in the watch
    state, because it is the one play the refusal is certainly about.
    """
    record = await store.find_user_record(user_id, parse_item_key(str(key)), int(season))
    state = await watch_history.load_state(user_id, [watch_history.Wanted(
        str(key), (record or {}).get("ids") or (asked or {}).get("ids") or {},
        frozenset({int(season)}))])
    covered = watch_history.latest_plays(state, key, season)
    if asked is not None and asked.get("number") is not None:
        when = watch_history.watched_at_epoch(asked.get("watched_at") or "")
        if when is not None:
            number = int(asked["number"])
            covered[number] = max(when, covered.get(number, when))
    return covered


def _utc_stamp(epoch: int) -> str:
    """An epoch second as the ISO timestamp local_day reads."""
    return datetime.fromtimestamp(int(epoch), timezone.utc).isoformat()


def _watched_after(play: watch_history.EpisodePlay, month: str, tz) -> bool:
    """Whether a play falls in a month LATER than `month`, in the viewer's zone.

    What makes a play of a finished season a RE-WATCH rather than part of the run
    that finished it: a sync can hand back plays from the month the verdict was
    reached in — the incremental cursor overlaps, and a forced refresh re-reads —
    and those are the viewing the record already describes. An undated play cannot
    show it is later, so it is not.
    """
    day = watch_history.local_day(play.watched_at, tz)
    return bool(day) and day[:7] > str(month)


async def reconcile_history(user_id: int,
                            plays: Sequence[watch_history.EpisodePlay], *,
                            month: str,
                            look_up: SeasonLookup, tz,
                            settle: watch_history.Fresh | None = None) -> HistoryQuestions:
    """Fold what the watch history has just reported back into the records, and
    hand back the plays only the viewer can settle.

    THE SIGNAL IS THE HISTORY PULL ITSELF, so there is no detection step and no
    sweep of its own. `plays` is what the incremental sync just folded in, and in
    the steady state — the activity beacon unmoved, no history fetched — it is
    empty, so this asks nothing and writes nothing. An ordinary load stays a read.

    REDUCED TO SEASONS BEFORE ANYTHING IS LOOKED UP. Nine episodes of one season
    watched in one sitting are one question and not nine, and the answer costs one
    lookup either way. The play kept for each season is the FIRST one seen,
    because the only thing an unmatched play carries onward is what it can say for
    itself — a title and an episode — and any one of them says it.

    A SEASON THIS MONTH HAS ALREADY SETTLED IS LEFT ENTIRELY ALONE, finished or
    given up on. The verdict is current: it was reached this month, from these
    very counts, so there is nothing to withdraw — and the season is plainly
    known, so there is nothing to ask the viewer about either. Without this an
    episode re-watched after finishing a season would come back as something the
    tracker had never heard of.

    ONLY A COMPLETED VERDICT REOPENS BY ITSELF, AND ONLY FOR AN EPISODE PAST ITS
    FINALE. Anywhere still holding the season — the viewer's own list, or this
    month's premieres — is already the right place for it and needs no move at
    all. An episode the recorded season already had, watched in a later month, is
    a RE-WATCH and is offered (see Rewatch): it used to reopen the season exactly
    as growth does, so one episode watched again for old times' sake put a season
    finished months ago back on the list as if it had never ended.

    `tz` IS THE VIEWER'S, and it has no default for the reason
    watch_history.season_completed_map gives: it decides which month a play falls
    in, which is what tells a re-watch from the run a verdict was reached on.

    AN ABANDONED VERDICT IS ASKED ABOUT RATHER THAN REOPENED OR IGNORED. Watching
    something again after giving up on it is a real signal, but it is not proof of
    a changed mind the way finishing an extra episode is proof a season grew: a
    completed record is a claim about the SHOW that the play disproves, while an
    abandoned record is a decision about the VIEWER that only they can withdraw.
    Reopening it silently would also fight the calendar — giving up turns the
    title away there, that mark still stands, and the next turn-away
    reconciliation would give it up again, so the row would flap every time the
    history moved. So it is offered back instead, and saying yes is what clears
    both the verdict and the mark together.

    NOTHING IS LOOKED UP FOR A PLAY THAT MATCHES NOTHING, which is the whole
    reason the answer is a list handed back rather than a decision reached here.
    A season lookup for every unmatched episode of a viewing life is exactly the
    cost that asking the viewer instead exists to avoid, and the play already
    carries everything the asking needs.

    A SEASON THE VIEWER HAS ALREADY DECLINED IS NOT RAISED AGAIN. The refusal is
    read only once something has matched nothing — after the search, not before —
    because declining to ADD a season says nothing about what should happen if the
    tracker later comes to hold it anyway. Filtering earlier would also mean a
    declined season that has since been recorded could never reopen.

    RAISING A QUESTION AGAIN CHANGES NOTHING, and it has to be so: a play is news
    until the questions it raised are written (`settle`, the fresh plays these
    are, marked acted on in the same transaction as the questions), so a load
    that failed between the two raises them again — and the first history read of
    a source marks as news a day the tracker's old record may already have acted
    on. A question still open keeps the play it was asked with (store.open_prompt:
    the first writer wins), a refusal covers every play it answered, and a season
    answered by being placed or settled is no longer asked about.
    """
    if not plays:
        if settle is not None:
            await db.transaction(lambda conn: watch_history.settle_fresh(conn, settle))
        return HistoryQuestions([], [], [])
    # Every play per season, in the order the history reported them. The whole
    # batch is kept rather than its first play because two answers read more of it
    # than that: whether any episode lies past the finale a verdict recorded, and
    # which plays a refusal does not already cover.
    seasons: dict[tuple[str, int], list[watch_history.EpisodePlay]] = {}
    for play in plays:
        seasons.setdefault((str(play.key), int(play.season)), []).append(play)

    # COMPLETED ONLY, NOT EVERY SETTLED KIND, and the difference is the whole of
    # the same-month case. The reason written above for leaving a settled season
    # alone is a reason about FINISHING one: re-watching an episode of something
    # completed is not news, and treating it as news is how it came back as a
    # season nothing had heard of. An ABANDONMENT is the opposite claim — this
    # module says so a few lines up, that watching something again after giving
    # up on it is a real signal only the viewer can settle — and skipping it here
    # because it happened to be settled THIS month meant a season given up on and
    # gone back to in the same month was never offered back at all, on this load
    # or any later one.
    finished_here = {(record["key"], int(record["season"])) for record
                     in await store.month_records(user_id, month,
                                                  {store.RecordKind.COMPLETED})}
    # Read at most once, and only if something is actually going to be asked
    # about: the usual pull matches everything it reports to a season already in
    # hand, and a query for a set nothing will be tested against is a query for
    # nothing.
    declined: dict[tuple[str, int], tuple[str, int]] | None = None
    opening: list[store.Prompt] = []
    for address, batch in seasons.items():
        if address in finished_here:
            continue
        first = batch[0]
        # find_shown_season, NOT find_season, and only because the guard above
        # narrowed. find_season deliberately stops one month short of the month
        # being read, so a season abandoned THIS month is invisible to it — which
        # was harmless while every such season was skipped outright, and becomes
        # a wrong answer the moment one is not: the play would match nothing,
        # come back as a season the tracker had never heard of, and adding it
        # would file a second record beside the verdict. The wider search is the
        # one written for "where is a season this month's page is drawing", which
        # is exactly what this is now asking.
        placed = await find_shown_season(user_id, first.key, first.season, month=month)
        if placed is not None and placed.month is None:
            continue  # already in hand; the counts refresh covers it
        finale = 0
        rewatching = placed is not None and placed.record["kind"] == RecordKind.COMPLETED
        if rewatching:
            finale = int(placed.record.get("total") or 0)
            # AN EPISODE PAST THE RECORDED FINALE IS PROOF THE SEASON GREW, and
            # that is the one case withdrawn without asking — the record claims a
            # season that turned out longer than it knew. Any episode inside it
            # is a re-watch, which only the viewer can call one.
            if finale and any(play.number > finale for play in batch):
                await reopen(user_id, placed, look_up=look_up)
                continue
            batch = [play for play in batch if _watched_after(play, placed.month, tz)]
        elif placed is not None and placed.record["kind"] != RecordKind.ABANDONED:
            continue  # this month's premiere; the ordinary transitions have it
        if declined is None:
            declined = await store.dismissed_prompts(user_id)
        # A VERDICT REFUSAL SAYS NOTHING ABOUT A RE-WATCH. It was "stop asking
        # whether this completion still stands", made about the month that
        # reached it; watching the season again later is a different question.
        refusals = declined
        if rewatching and declined.get(address, ("",))[0] == store.DISMISSAL_VERDICT:
            refusals = {}
        # WHAT NO REFUSAL COVERS YET, and a batch rather than its first play: a
        # sync spanning a refusal carries plays either side of it, and the first
        # being old must not silence the new ones behind it.
        fresh = [play for play in batch if not _still_declined(play, refusals, address, tz)]
        if not fresh:
            continue
        # THE FINALE WINS, because it changes which offer this is — see Rewatch.
        # Otherwise the first play, which is where a re-watch would begin.
        play = next((p for p in fresh if finale and p.number == finale), fresh[0])
        # WRITTEN DOWN RATHER THAN RETURNED. A play is news once, so a question
        # nobody had answered yet would vanish from the very next payload, and
        # all three answer routes end by building one — answering one question
        # would throw every other question away.
        opening.append(store.Prompt(play.key, play.season, play.number, play.title,
                                    play.ids, play.watched_at,
                                    supersede=bool(finale) and play.number == finale))

    def write(conn) -> None:
        store.open_prompts_in(conn, user_id, opening)
        if settle is not None:
            watch_history.settle_fresh(conn, settle)

    if opening or settle is not None:
        await db.transaction(write)
    return await standing_questions(user_id, month=month, tz=tz)


async def standing_questions(user_id: int, *, month: str, tz) -> HistoryQuestions:
    """Every question this viewer still has outstanding, split the way the page
    asks them.

    THE ONE PLACE THAT DECIDES WHAT IS ASKED, and it answers from stored plays
    rather than from whatever a sync happened to report this time round. That is
    what makes the questions survive a reload and survive answering one of
    several — see store.open_prompt.

    IT RE-DECIDES RATHER THAN REPLAYING. A stored play is a fact ("this was
    watched and nothing knew about it"); whether it is still worth asking is a
    judgement, and the judgement is made here, now, against the records as they
    stand. A season that has since been placed on the list, settled by this
    month, or declined is no longer a question — and its row is CLOSED as it is
    dropped, so the table holds only what is genuinely outstanding rather than
    growing a tail of questions nobody will ever be asked.

    THE SPLIT IS THE SAME ONE reconcile_history makes for a fresh play, because
    it is the same question: nothing anywhere knows this season (`unknown`), the
    viewer gave up on it and has watched it again (`given_up`), or an earlier
    month finished it and they have watched it again (`rewatched`).
    """
    stored = await store.open_prompts(user_id)
    if not stored:
        return HistoryQuestions([], [], [])
    # THE SAME NARROWING reconcile_history makes, for the same reason: an
    # abandonment reached this month is still a live question, and only a
    # COMPLETION settles one. Reading every settled kind here would close a
    # given-up prompt in the same breath that raised it.
    finished_here = {(record["key"], int(record["season"])) for record
                     in await store.month_records(user_id, month,
                                                  {store.RecordKind.COMPLETED})}
    # NO REFUSAL CHECK HERE, DELIBERATELY. Declining CLOSES the stored row
    # (routes' unknown-dismiss), and a row only ever reopens through
    # reconcile_history, which applies the watermark before it writes one. So a
    # row that exists is by construction one no refusal covers, and re-testing it
    # here would be a second copy of that rule with nothing to add — while a
    # VERDICT refusal, which does still sit in that table, is about a different
    # question entirely and must not silence this one.
    unknown: list[watch_history.EpisodePlay] = []
    given_up: list[watch_history.EpisodePlay] = []
    rewatched: list[Rewatch] = []
    locate = None
    for row in stored:
        key, season = row["key"], row["season"]
        placed = await find_shown_season(user_id, key, season, month=month)
        if placed is None:
            # A QUESTION FILED UNDER A TITLE THE TRACKER HOLDS BY ANOTHER KEY.
            # A play is placed by its service's own id first (watch_history's
            # module docstring says why); one stored before that rule, or
            # under a key the service has since moved its pointer away from, is
            # moved onto the title the tracker holds it by and judged there — so
            # a season already on the page stops being asked about.
            if locate is None:
                locate = await watch_history.own_id_locator(user_id)
            tracked = locate(key.media, row["ids"])
            if tracked is not None and tracked != key:
                await store.close_prompt(user_id, key, season)
                await store.open_prompt(user_id, tracked, season, row["number"],
                                        row["title"], row["ids"],
                                        row.get("watched_at", ""))
                key = tracked
                placed = await find_shown_season(user_id, key, season, month=month)
        address = (str(key), int(season))
        play = watch_history.EpisodePlay(key, season, row["number"],
                                         row["title"], row["ids"],
                                         row.get("watched_at", ""))
        kind = placed.record["kind"] if placed is not None else None
        # A RE-WATCH IS STILL A QUESTION WHILE THE VERDICT IT IS ABOUT STANDS ON
        # AN EARLIER MONTH AND THE PLAY CAME AFTER IT. Recording the season
        # completed again puts a verdict on this month, which is `finished_here`
        # below, and starting the re-watch lists it — both spend the question by
        # the same rules as everything else.
        if (kind == RecordKind.COMPLETED and address not in finished_here
                and _watched_after(play, placed.month, tz)):
            finale = int(placed.record.get("total") or 0)
            rewatched.append(Rewatch(play, str(placed.month),
                                     bool(finale) and play.number == finale))
            continue
        # Answered, adopted or settled since it was asked: the question is spent.
        if (address in finished_here
                or (placed is not None and placed.month is None)
                or (placed is not None and kind != RecordKind.ABANDONED)):
            await store.close_prompt(user_id, key, season)
            continue
        (unknown if placed is None else given_up).append(play)
    return HistoryQuestions(unknown, given_up, rewatched)


async def catch_up_settled(user_id: int, month: str, settled: Sequence[dict],
                           live_counts: LiveCounts) -> int:
    """Let a settled record in an OPEN month learn a count that has gone UP.

    THE CASE, REPORTED FROM A REAL MONTH: a season was finished and settled while
    one service had seen seven of eight; that service then caught up, and the row
    went on reading `8/8 · 7/8` while the panel behind it showed eight ticks from
    both. The two were reading different things — the row its own frozen
    breakdown, the panel the watch state — and the row was simply behind.

    UPWARD ONLY, AND THAT IS THE WHOLE OF THE RULE. A count that has GROWN is a
    service catching up with something the viewer had already done, and there is
    nothing to ask them about it. A count that has SHRUNK is a service withdrawing
    a claim, which is `unbacked_verdicts`' business and must never be written
    silently over a record somebody deliberately settled — see its docstring,
    which requires the completed row to stand unchanged while the question is
    put. So this can only ever move a number toward what the services now
    report, never away from it.

    ONLY THE SERVICES THAT ANSWERED THIS PASS, for the same reason no_longer_finished
    ignores the rest: one that could not be read said nothing, and silence is
    neither a retraction nor a catch-up.

    ONLY WHILE THE MONTH IS OPEN. Its caller applies that; a frozen month answers
    "what did that month decide" and today's watch state cannot make it wrong.

    IT WRITES, rather than patching what the page happens to draw. The breakdown
    is read by the row, by the freeze that will eventually keep it, and by the
    withdrawal check above — a display-only correction would leave those three
    disagreeing, which is the shape of the defect being fixed. Returns how many
    records moved, which is zero on essentially every load.
    """
    moved = 0
    for record in settled:
        if record["kind"] != RecordKind.COMPLETED:
            continue
        recorded = dict(record.get("watched_by_source") or {})
        now = dict(live_counts(record, int(record["season"])) or {})
        caught_up = {
            name: count for name, count in now.items()
            if int(count or 0) > int(recorded.get(name) or 0)
        }
        if not caught_up:
            continue
        merged = {**recorded, **caught_up}
        await store.add_month_record(user_id, month, {
            **record,
            "watched_by_source": merged,
            # The one number follows the breakdown it is drawn from, by the same
            # rule as everywhere else — see counts.primary_count. Every entry it
            # reads has only risen, so this cannot lower what the month recorded.
            "watched": counts.primary_count(merged, live.source_order()),
        })
        moved += 1
    return moved


async def unbacked_verdicts(user_id: int, month: str, settled: Sequence[dict],
                            live_counts: LiveCounts,
                            order=()) -> list[UnbackedVerdict]:
    """The COMPLETED verdicts among `settled` that the services no longer back.

    THE RECORD IS NOT TOUCHED AND MUST NOT BE. A settled record does not recompute
    itself; that is the whole meaning of settling, and it is why a month that
    froze while two services disagreed can still render the disagreement years
    later. What this notices is that the record has come to assert something no
    service says any more — the case it was written for is a season completed at
    10/10 by both services and then set back to unwatched at both, after which the
    row goes on reading 10/10 while every service reports nothing. The answer is
    not to quietly re-derive it: somebody deliberately finished that season and the
    record of it is theirs. The answer is to SAY so and offer the two moves,
    reopen() and a refusal, which is the same pair the page already offers for a
    season the viewer gave up on and went back to.

    ONLY COMPLETED. An abandoned verdict is a decision about the VIEWER rather than
    a claim about the show, so no number can falsify it — reconcile_history says
    the same thing at more length, and a play arriving for one is already asked
    about there.

    THE MONTH IS THE CALLER'S AND IS ALWAYS THE ONE UNDER WAY. A frozen month is
    history and is governed by what it recorded: its numbers are the answer to
    "what did that month decide", not a live claim about what the services hold
    today, and offering to redo one would let this year's viewing rewrite an
    earlier year's record. The caller is what keeps that true — see
    routes._live_month_payload, which asks only for the month in progress.

    NOTHING IS FETCHED. `live_counts` reads the watch state the month's render has
    already loaded, so a month with no unbacked verdict costs one dictionary
    lookup per settled row and a month with one costs the same.

    `order` IS WHICH SERVICES THIS ACCOUNT TRUSTS, MOST FIRST — the same order the
    row's own number was picked with (watch_history.history_sources). It is what
    makes the second shape answerable at all: "does the decider back this" cannot
    be read off the numbers, because which service decides is the account's
    statement rather than a property of what came back. Empty means nothing
    decides and only a real retraction is asked about, which is what every account
    got before the order could be stated.

    A SEASON THE VIEWER HAS ALREADY REFUSED IS NOT RAISED AGAIN, through the very
    refusal the page's other two questions are refused through
    (store.dismiss_prompt). The three questions differ in what they say and agree
    exactly in what NO means: do not put this season back on my list, stop asking.
    Reading the refusal only once something is actually going to be asked keeps an
    ordinary load — every verdict still backed — from querying for a set nothing
    would be tested against.
    """
    questions: list[UnbackedVerdict] = []
    declined: dict[tuple[str, int], tuple[str, int]] | None = None
    for record in settled:
        if record["kind"] != RecordKind.COMPLETED:
            continue
        season = int(record["season"])
        now = dict(live_counts(record, season) or {})
        withdrawn = counts.no_longer_finished(
            record.get("watched_by_source") or {}, now, record.get("total"))
        # THE SECOND SHAPE, and it is only asked about when nothing was actually
        # retracted: a retraction is the more specific thing to tell somebody, so
        # a verdict that is both says so as a retraction. See
        # counts.unbacked_by_decider for what makes them different.
        decider = "" if withdrawn else counts.unbacked_by_decider(
            now, record.get("total"), order)
        if not withdrawn and not decider:
            continue
        if declined is None:
            declined = await store.dismissed_prompts(user_id)
        # A VERDICT REFUSAL AND NOT ANY REFUSAL. These once shared one row and one
        # meaning; they no longer do (see store.dismiss_prompt). A history refusal
        # settles a VIEWING, and letting it silence this question would suppress
        # something nobody had refused — the record asserting a completion no
        # service backs is a different claim from an episode the tracker could not
        # place, and declining one says nothing about the other.
        found = declined.get((record["key"], season))
        if found is not None and found[0] == store.DISMISSAL_VERDICT:
            continue
        questions.append(UnbackedVerdict(record, month, withdrawn, now, decider))
    return questions


def shape_of(records: list[dict], listed: list[dict] | None = None) -> MonthShape:
    """Sort a month's records into the collections its readers draw from.

    The split is by the record's own KIND rather than by anything re-derived from
    its counts or its season number, which is the whole reason the kind is stored:
    a record says what it is, once, and every reader gets the same answer.
    """
    return MonthShape(
        series_premieres=[r for r in records
                          if r["kind"] == RecordKind.SERIES_PREMIERE],
        season_premieres=[r for r in records
                          if r["kind"] == RecordKind.SEASON_PREMIERE],
        settled=[r for r in records if r["kind"] in store.SETTLED_KINDS],
        listed=list(listed or []),
    )


async def announce(user_id: int, month: str) -> MonthShape:
    """A month that is not the one under way: report what it holds — its
    premiere records and what it settled — and run nothing.

    NO VIEWER LIST. What somebody is keeping up with belongs to no month, and a
    month that is over settled its own verdicts while one that has not begun has
    nothing in hand yet — so neither has a list to show, and neither has any
    transition to run. NOR IS ANYTHING WRITTEN: what a premiere's season turned
    out to be — its episode total, its dates — is a fact about the show, which
    the title store holds and the page lays on as it draws (routes' overlay), so
    a premiere record has nothing to be corrected with.

    THE RECORDS AS STORED, as advance reports them, so the two standings draw
    their premieres from one shape.
    """
    return shape_of(await store.month_records(
        user_id, month, store.PREMIERE_KINDS | store.SETTLED_KINDS))


def premieres_in(show: Mapping, month: str) -> bool:
    """Whether this season's premiere date falls in `month`.

    The date the provider gives is "M/D" with no year in it, so the YEAR comes
    from the month being asked about. That is sound for the one question this
    answers — "did this begin in the month I am looking at" — and it is the only
    question asked of it; nothing here tries to date a premiere in the abstract.
    """
    premiere = str(show.get("premiere") or "")
    head, sep, _ = premiere.partition("/")
    if not sep:
        return False
    try:
        return int(head) == store.parse_month_key(month)[1]
    except ValueError:
        return False


async def _announce_instead(user_id: int, month: str, show: Mapping,
                            announced: set) -> bool:
    """Take a season that has NOT started airing off the viewer's list, filing it
    as `month`'s announcement if that is where it belongs. True when it was dealt
    with and must not be listed.

    THE LIST IS WHAT THE VIEWER IS IN THE MIDDLE OF, and a season with nothing
    aired is not something anybody is in the middle of. It reached the list either
    by being carried there before this shape existed — a split that could not tell
    a month's announcements from its work in hand, because the fields that say
    which were only ever written when a month FROZE — or by a route that listed it
    without checking. Either way its place is the announcement.

    THE PREMIERE DATE IS ALREADY IN HAND by the time this runs: the live pass has
    just asked about every one of these seasons, so filing it costs no further
    call. That is what lets a month work this out for itself instead of waiting to
    be re-imported.

    NOTHING HERE MAY MAKE A ROW VANISH. A season this month does not announce and
    whose premiere falls somewhere else is left exactly where it is, because the
    list is the only thing holding it and taking it off would remove it from the
    page altogether rather than move it.
    """
    key, season = store.record_key(show), int(show["season"])
    if live.live_key(show) not in announced:
        if not premieres_in(show, month):
            return False
        await store.add_month_record(user_id, month, {
            **show, "kind": store.premiere_kind(season)})
    await store.remove_user_record(user_id, key, season)
    return True


async def advance(user_id: int, month: str, *, premieres: list[dict],
                  listed: list[dict],
                  completed_on: Mapping[tuple[str, int], str]) -> MonthShape:
    """Run every transition the current facts imply, then report what `month`
    holds and what the viewer holds.

    ONE PASS, DRIVEN BY DATA ALREADY FETCHED. `premieres` and `listed` are the
    month's premiere records and the viewer's own records, each already merged
    with what the provider says about it right now (live.compute_live_shows), and
    `completed_on` is watch_history.season_completed_map. Nothing here fetches
    anything, so the transitions cost the same whether they fire or not.

    THE SETTLED RECORDS ARE RE-READ RATHER THAN ASSEMBLED. A season finished this
    pass lands on the month its history names, which may not be this one, and a
    season finished in an earlier month was already recorded there — so the only
    honest answer to "what did this month settle" is to ask the month, after the
    writes.
    """
    held = {live.live_key(record) for record in listed}
    # What this month has already settled, read BEFORE anything is written. A
    # season the viewer finished or gave up on here is done with, and its premiere
    # record is still sitting on the month announcing it — so without this the
    # premiere would be copied back onto their list on the very next load and the
    # verdict they just reached would be undone by looking at the page.
    decided = {live.live_key(record) for record
               in await store.month_records(user_id, month, store.SETTLED_KINDS)}
    working = list(listed)

    for show in premieres:
        # A premiere that has begun airing is now something the viewer is either
        # keeping up with or behind on, so it is copied onto their list. The
        # premiere record stays where it is: what the month announced does not
        # change because the show started. ONLY ON AN ANSWER THAT SAYS SO: a
        # premiere nothing knows the facts of right now (its flag None) waits.
        if (discord_fmt.season_known(show) and show.get("started_airing")
                and live.live_key(show) not in held
                and live.live_key(show) not in decided):
            # Joined to the working set rather than written here: the loop below
            # follows everything on it, so writing it now would be the same row
            # written twice on the load a season first airs.
            working.append(show)
            held.add(live.live_key(show))

    # What this month announces. A season that has not started airing belongs to
    # its announcement and nowhere else — the viewer's list is what they are in
    # the MIDDLE of, and nothing has aired to be in the middle of. Held on the
    # list as well, the same season renders twice: once under New or Returning
    # from the premiere record, and again under Keepup or Cleanup from this one.
    announced = {live.live_key(record) for record in premieres}
    # The months a finish may be filed on, read once: settling files only onto
    # one of these, so the loop below creates none.
    tracked = set(await store.list_months(user_id))

    still_listed: list[dict] = []
    for show in working:
        # NOT KNOWN IS NOT "NOT STARTED", AND IT DECIDES NOTHING. A season whose
        # service could not be read this load and that the title store holds no
        # shape of has its flags None: read as False, a season half watched would
        # be filed back as this month's announcement, moved from catch-up to
        # keep-up, or — on a total nobody could confirm — finished. It stays on
        # the list exactly as it is, drawn as not known, until a load knows.
        if not discord_fmt.season_known(show):
            still_listed.append(show)
            continue
        if not show.get("started_airing") and await _announce_instead(
                user_id, month, show, announced):
            continue
        stored = await follow(user_id, show)
        row = {**show, **stored}
        found = await finish_if_done(user_id, row, completed_on, tracked)
        if found is not None and found.files:
            continue
        # A FINISHED SEASON LEFT ON THE LIST CARRIES WHY (`unfiled`): the very
        # decision that left it there, so the row's sentence and its two buttons
        # are drawn from what this pass decided and not from a second reading.
        still_listed.append({**row, "unfiled": found} if found is not None else row)

    # BOTH re-read rather than assembled, and for the same reason: the loops above
    # write. A season finished this pass lands on the month its history names,
    # which may not be this one; a season that turned out not to have aired yet has
    # just become this month's announcement. Asking the month afterwards is the
    # only answer that includes what just happened without reconstructing it.
    return shape_of(
        await store.month_records(
            user_id, month, store.PREMIERE_KINDS | store.SETTLED_KINDS),
        still_listed)
