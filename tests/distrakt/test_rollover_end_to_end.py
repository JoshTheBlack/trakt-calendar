"""A month rollover driven through the HTTP API, with the clock moved under it.

WHAT MAKES THESE DIFFERENT FROM tests/distrakt/test_rollover.py. Those call
`ensure_month(..., today=...)` and hand the date in as an argument, which proves
the rollover logic and nothing about whether a REQUEST ever arrives at it. Every
route resolves its own `today`, and until app/clock.py existed there was no way
to make one of them believe the date had changed — so the transition itself, a
real client asking for a month before and after a boundary, had never been
exercised at any level. That is what this file does: the only thing injected is
the environment variable, and everything after it is the app's ordinary path.

DATES ARE ABSOLUTE HERE AND THAT IS DELIBERATE. Elsewhere in this suite a
hardcoded year-month rots — one did, passing all July and failing on 1 August.
Under a clock override it cannot: the app is not reading the real date at all, so
these months mean the same thing whenever they are run. The rule is "never let
the real calendar decide the outcome", and pinning the fake one is one of the two
ways to obey it.

No network. The calendar read, the watch-history sync and the per-season detail
call are all patched, exactly as the unit-level rollover tests patch them.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
from datetime import date, datetime, timedelta, timezone
from html import unescape
from unittest import mock

from app import clock, distrakt as distrakt_store
from app.distrakt import routes as distrakt_routes
from app.calendar import state as calendar_state
from app.config import Settings
from app.distrakt import lifecycle, watch_history
from app.providers.base import Item, ItemKey, Media, Source, TitleFacts

from ..support import ORIGIN, AppTestCase, import_everything_offered, tracker_month

# The two months the rollover happens across, and the day either side of the
# boundary between them. Named once so a test reads as a story about a boundary
# rather than a set of string literals.
CLOSING = "2026-07"
OPENING = "2026-08"
BEFORE_THE_FIRST = date(2026, 7, 20)
ON_THE_FIRST = date(2026, 8, 1)

# The month numbers those keys stand for, so a fixture's "M/D" premiere date is
# DERIVED from the month it is supposed to premiere in rather than typed out
# beside it and left to drift. A fixture below was named for the month it
# announced while carrying the previous month's date, and only rendered at all
# because of how it happened to be sorted.
CLOSING_MONTH = distrakt_store.parse_month_key(CLOSING)[1]
OPENING_MONTH = distrakt_store.parse_month_key(OPENING)[1]


def fake_today(value: date):
    """Run the block with the app believing `value` is today."""
    return mock.patch.dict(os.environ, {clock.FAKE_TODAY_ENV: value.isoformat()})


def _item(trakt_id: int, season: int, title: str, air_date: str) -> Item:
    """One calendar premiere as the shared cache hands it over.

    A real Item rather than a lookalike dict, so a field renamed out from under
    this double fails here instead of passing and then failing in production.
    """
    return Item(
        source=Source.TRAKT, media=Media.SHOW, id=f"slug-{trakt_id}",
        ids={"trakt": trakt_id, "tmdb": trakt_id, "slug": f"slug-{trakt_id}"},
        detail_url=f"https://trakt.tv/shows/slug-{trakt_id}",
        air_date=air_date, air_ts=0.0, air_display=air_date,
        air_time="20:00", day_of_week="Saturday",
        title=title, season=season, network="Net",
    )


# Season shapes for every id these tests use. `started`/`finished` are what the
# transitions turn on, so each id is chosen to reach one state and stay there.
_SEASONS = {
    # Announced by the closing month and still going: the viewer's own work in
    # hand, which is what carries into the month after it.
    701: {"total": 8, "started": True, "finished": False, "watched": 3},
    # Finished in the closing month and fully watched — that month's verdict.
    702: {"total": 6, "started": True, "finished": True, "watched": 6},
    # Given up on by hand in the closing month — that month's verdict too.
    703: {"total": 6, "started": True, "finished": False, "watched": 1},
    # The opening month's own premiere, and it premieres IN the opening month.
    801: {"total": 10, "started": True, "finished": False, "watched": 0,
          "premiere": f"{OPENING_MONTH}/5"},
    # Finished in the closing month on six episodes, and the provider has since
    # learned of two more — the season the viewer is no longer finished with.
    704: {"total": 8, "started": True, "finished": False, "watched": 7},
    # Imported into a month that has NOT BEGUN: its premiere is still weeks off,
    # so nothing has aired and nobody has watched anything.
    911: {"total": 10, "started": False, "finished": False, "watched": 0,
          "premiere": f"{OPENING_MONTH}/8"},
    # Watched, but no record anywhere knows about it. Nothing looks this up while
    # it is merely being ASKED about — that is the whole point of the question —
    # so it is here only for the answer that says yes.
    999: {"total": 12, "started": True, "finished": False, "watched": 1},
    # Multi-season shows, for the rule that ending ONE season's run leaves the
    # rest in hand. Keyed by show rather than by (show, season) like everything
    # else here, so every season of these answers the same way — which is what
    # these tests want: the seasons differ only in whether they were acted on.
    950: {"total": 8, "started": True, "finished": False, "watched": 2},
    951: {"total": 6, "started": True, "finished": False, "watched": 1},
    # Part-way through, then taken off or given up on, for what a re-read of the
    # history asks about it afterwards.
    881: {"total": 8, "started": True, "finished": False, "watched": 4},
}


async def _fake_season_detail(settings, trakt_id, season, fresh=False, client=None):
    spec = _SEASONS[int(trakt_id)]
    return {
        "season": int(season), "total": spec["total"], "cadence": "Mon",
        # "M/D" with no year, as the real season lookup gives it. Most ids here
        # premiered in the closing month and take that as the default; an id whose
        # premiere MONTH is what a test is about names its own.
        "premiere": spec.get("premiere", f"{CLOSING_MONTH}/6"),
        "finale": f"{CLOSING_MONTH}/28" if spec["finished"] else None,
        "started_airing": spec["started"], "finished_airing": spec["finished"],
        "air_dates": [],
    }


def _watch_state(roster, plays=()) -> dict:
    """Watch-history cache stand-in: report `watched` episodes for each id it has
    cause to hold counts for, keyed the way the real one keys them, and hand back
    whatever plays the history pull reported.

    THE PLAYS' IDS ARE IN IT AS WELL AS THE ROSTER'S. The real cache holds counts
    for everything it has ever baselined, and a season that has just been watched
    more of was baselined back when it was on the list — the roster only decides
    which titles a sync goes and baselines for the FIRST time. Keying this off the
    roster alone would have a season that reopens mid-load render as 0 watched.

    NO PLAYS IS THE ORDINARY CASE and the default: the activity beacon had not
    moved, no history was fetched, and there is nothing for a load to reconcile.
    """
    wanted = {int((rec.get("ids") or {}).get("tmdb") or 0) for rec in roster}
    wanted |= {int(play.key.match_id) for play in plays}
    shows: dict = {}
    for trakt_id, spec in _SEASONS.items():
        if trakt_id in wanted:
            shows[f"show:tmdb:{trakt_id}"] = {
                "ids": {"trakt": trakt_id, "tmdb": trakt_id, "slug": f"slug-{trakt_id}"},
                "seasons": {"1": list(range(spec["watched"]))},
            }
    return {"shows": shows, "movies": {}, "last_synced": "2026-01-01", "beacons": None,
            watch_history._PLAYS: list(plays)}


async def _fake_sync_and_baseline(settings, user_id, roster, force=False, today=None):
    return _watch_state(roster)


async def _no_progress(settings, since_days=60):
    return []


class RolloverOverHttpTestCase(AppTestCase):
    """A signed-in tracker user with Trakt configured, and no live calls."""

    def make_settings(self):
        # trakt_configured is a property over these two fields, and a month is not
        # built at all without it (rollover.ensure_month). public_base_url has to
        # match the client's origin or the cross-site rules refuse the writes.
        return Settings(public_base_url=ORIGIN,
                        trakt_client_id="cid", trakt_access_token="tok")

    def setUp(self):
        super().setUp()
        self.user_id = self.make_user(
            "tracker", calendar_approved=True, distrakt_approved=True)
        self.link_identity(self.user_id, "trakt", provider_user_id=901, access_token="tok")
        self.sign_in_as(self.user_id)

    @contextlib.contextmanager
    def offline(self, premieres: dict[str, list[Item]] | None = None, plays=()):
        """Every outbound read the tracker makes, replaced. `premieres` maps
        "YYYY-MM" to what the calendar holds for that month, so a test says which
        month has what rather than writing a dispatcher each time, and `plays` is
        what that load's watch-history pull reported.

        Any request that builds a month has to run inside this — conftest's guard
        turns an unpatched one into a connection refusal rather than a silent
        network call, which is how the two omissions in this file were caught.

        The season lookup is left on `self.season_calls` so a test can say how
        many were made: what a reopening costs is part of the rule, not an
        implementation detail.
        """
        held = premieres or {}
        self.season_calls = []
        self.facts_calls = []
        self.baseline_calls = []

        async def read_month(endpoint, settings, year=None, month=None, **kw):
            key = distrakt_store.month_key(int(year), int(month))
            return list(held.get(key, [])), None

        async def season_detail(settings, trakt_id, season, fresh=False, client=None):
            self.season_calls.append((int(trakt_id), int(season)))
            return await _fake_season_detail(settings, trakt_id, season, fresh, client)

        async def sync_and_baseline(settings, user_id, roster, force=False, today=None,
                                    since_month=None):
            return _watch_state(roster, plays)

        async def baseline_show(settings, user_id, record):
            """The per-title history read that the re-watch question is asked OF.

            RECORDED RATHER THAN MERELY STUBBED, for the reason `title_facts`
            gives just below: it is an outbound call per CLICK, and a change that
            starts making one per ROW should have to say so here. It arrived when
            the re-watch question moved inside `_rewatch_question` — asking
            whether a season is already finished is asking about stored watch
            state, and a title being added for the first time has none until
            something fetches it.

            IT FILLS NOTHING IN, which is right for this file: `sync_and_baseline`
            above already answers with the whole state these tests describe
            through `plays`, and the seasons here are single new episodes rather
            than finished runs, so there is no re-watch question to raise.
            """
            self.baseline_calls.append(str((record.get("ids") or {}).get("tmdb") or ""))

        async def title_facts(settings, rec, *, service=None):
            """The show-level lookup every add makes to describe what it files —
            the prompt row carries no network of its own. Recorded rather than
            merely stubbed: it is a per-click outbound call, so a test that starts
            making one per ROW should have to say so."""
            self.facts_calls.append(str((rec.get("ids") or {}).get("tmdb") or ""))
            return TitleFacts("", "Fake Network")

        with contextlib.ExitStack() as stack:
            for target, fake in (
                ("app.calendar.cache.read_month", read_month),
                ("app.providers.trakt.sync.fetch_watched_progress", _no_progress),
                ("app.providers.trakt.detail.fetch_season_detail", season_detail),
                ("app.distrakt.watch_history.sync_and_baseline", sync_and_baseline),
                ("app.distrakt.watch_history.baseline_show", baseline_show),
                ("app.distrakt.live.title_facts", title_facts),
            ):
                stack.enter_context(mock.patch(target, side_effect=fake))
            yield

    def get_month(self, key: str, premieres: dict[str, list[Item]] | None = None,
                  plays=()) -> dict:
        """The month payload for a "YYYY-MM", with the reads patched.

        THE ROUTE THAT HANDED THIS BACK AS JSON IS GONE — the page reads a
        RENDERED month and every mutation answers with the same markup — so a
        test about what a month CONTAINS asks the function that works it out.
        See tests/support.tracker_month for the split.
        """
        year, month = distrakt_store.parse_month_key(key)
        with self.offline(premieres, plays):
            return tracker_month(self.user_id, year, month)

    def import_month(self, key: str, premieres: dict[str, list[Item]] | None = None) -> dict:
        """POST /api/distrakt/import — the control that BUILDS a month that has
        not begun. Opening one no longer builds it, so this is the only way in.

        The route answers with the month DRAWN; what these tests are about is
        what it then holds, so the payload is read back separately.
        """
        year, month = distrakt_store.parse_month_key(key)
        with self.offline(premieres):
            resp = import_everything_offered(self.client, year, month)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("toast err", resp.text, resp.text[:300])
        return self.get_month(key, premieres)

    def post(self, path: str, body: dict, month: str | None = None) -> dict:
        """POST one of the row controls, with every read it makes patched, and
        read the month back afterwards.

        THE MONTH RIDES IN THE ADDRESS. Which month a control acts on is a
        REFERENCE the server resolves rather than data the browser hands over,
        so it is a query parameter on every one of these — the shape
        templates/_add_all.html gives the calendar's own month action.

        Patched on the modules that DEFINE these functions, which is also where
        the route reaches them: it calls across the package through the module
        object rather than through names bound at import, so patching the owner is
        enough — and a double installed there cannot be bypassed by a second
        reference nobody can see.
        """
        month = month or body.pop("_month", None)
        if month is None:
            year, month_no = body.pop("year", None), body.pop("month", None)
            month = (distrakt_store.month_key(year, month_no)
                     if year is not None else _month_key(clock.today()))
        year, month_no = distrakt_store.parse_month_key(month)
        with self.offline(), \
                mock.patch("app.providers.trakt.sync.fetch_watched_map", return_value={}):
            resp = self.client.post(f"{path}?year={year}&month={month_no}", json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("toast err", resp.text, resp.text[:300])
        # WHAT THE POST ITSELF SPENT, kept before the month is read back: reading
        # it enters `offline` again, and that is where the recorders are set up.
        spent = (list(self.season_calls), list(self.facts_calls),
                 list(self.baseline_calls))
        month_payload = self.get_month(month)
        self.season_calls, self.facts_calls, self.baseline_calls = spent
        return month_payload

    def kinds_on(self, month_key: str) -> dict[int, set[str]]:
        """{numeric id: the kinds of record the month holds for it}, read from the
        store rather than from a rendered payload — what got WRITTEN is the thing
        a rollover is about.

        A SET per id, because a month can legitimately hold two records for the
        same season: the premiere it announced, and the verdict it reached. That is
        two statements about the month rather than a duplicate.
        """
        doc = asyncio.run(distrakt_store.load_month(self.user_id, month_key))
        out: dict[int, set[str]] = {}
        for record in (doc or {}).get("shows", []):
            out.setdefault(int(record["match_id"]), set()).add(record["kind"])
        return out

    def stored_ids(self, key: str) -> set[int]:
        """The numeric ids a month actually holds a record of."""
        return set(self.kinds_on(key))

    def listed_ids(self) -> set[int]:
        """The numeric ids on the viewer's own list, which belongs to no month."""
        records = asyncio.run(distrakt_store.user_records(self.user_id))
        return {int(r["match_id"]) for r in records}

    def shown_ids(self, payload: dict) -> set[int]:
        return {int((s.get("ids") or {}).get("tmdb")) for s in payload["shows"]}

    def seed_the_closing_month(self) -> None:
        """The closing month as a lived-in open month: one title it announced and
        that is still going, one season finished in it, one given up on in it.

        The still-going season is ALSO on the viewer's list, which is where being
        part-way through something lives — the month keeps only the announcement.
        """
        asyncio.run(self._seed())

    async def _seed(self) -> None:
        for trakt_id, title, kind, watched, total in (
            (701, "Still Going", distrakt_store.RecordKind.SERIES_PREMIERE, 0, 8),
            (702, "All Done", distrakt_store.RecordKind.COMPLETED, 6, 6),
            (703, "Gave Up", distrakt_store.RecordKind.ABANDONED, 1, 6),
        ):
            await distrakt_store.add_month_record(self.user_id, CLOSING, {
                "ids": {"trakt": trakt_id, "tmdb": trakt_id, "slug": f"slug-{trakt_id}"},
                "season": 1, "title": title, "network": "Net", "kind": kind,
                "watched": watched, "total": total,
                "abandoned_form": ("`Gave Up S01 (1/6)`"
                                   if kind is distrakt_store.RecordKind.ABANDONED else None),
            })
        await distrakt_store.add_user_record(self.user_id, {
            "ids": {"trakt": 701, "tmdb": 701, "slug": "slug-701"},
            "season": 1, "title": "Still Going", "network": "Net",
            "kind": distrakt_store.RecordKind.KEEPUP, "watched": 3, "total": 8,
        })
        # Giving up and turning the show away on the main calendar are one act —
        # whichever of the two views it is done in, both are written. A fixture
        # that recorded the verdict without the mark would be describing a state
        # the app cannot reach, and the month's next load would read the missing
        # mark as the viewer having taken the verdict back.
        await calendar_state.set_not_watching(self.user_id, "slug-703", True)

    def open_the_new_month(self) -> dict:
        """Cross the boundary the way a person does: look at the closing month
        while it is still under way, then look at the new one on its 1st and press
        Import — a month no longer fills itself from its calendar by being opened."""
        premieres = {OPENING: [_item(801, 1, "August New", "2026-08-05")]}
        with fake_today(BEFORE_THE_FIRST):
            self.get_month(CLOSING)
        with fake_today(ON_THE_FIRST):
            self.get_month(OPENING, premieres)
            return self.import_month(OPENING, premieres)


def _play(trakt_id: int, season: int = 1, number: int = 7,
          title: str = "") -> watch_history.EpisodePlay:
    """One episode play as a history pull hands it over."""
    return watch_history.EpisodePlay(
        ItemKey(Media.SHOW, "tmdb", str(trakt_id)), season, number,
        title or f"Show {trakt_id}", {"trakt": trakt_id, "tmdb": trakt_id})


class ASeasonThatTurnedOutNotToBeFinishedTests(RolloverOverHttpTestCase):
    """A month said the viewer had finished a season; the provider then learned of
    more episodes and they watched one. Driven through the request, because the
    reconciliation runs off the same history pull the load already makes and there
    is no other way to see it happen.
    """

    def seed_a_finished_season(self) -> None:
        """The closing month's verdict on six episodes, and no viewer record —
        finishing a season takes it off the list, which is the state a reopening
        has to start from."""
        asyncio.run(distrakt_store.add_month_record(self.user_id, CLOSING, {
            "ids": {"trakt": 704, "tmdb": 704, "slug": "slug-704"},
            "season": 1, "title": "Came Back", "network": "Net",
            "kind": distrakt_store.RecordKind.COMPLETED, "watched": 6, "total": 6,
        }))

    def test_the_month_stops_claiming_it_and_the_season_is_back_in_hand(self):
        self.seed_a_finished_season()
        with fake_today(ON_THE_FIRST):
            payload = self.get_month(OPENING, plays=[_play(704)])
        self.assertNotIn(704, self.stored_ids(CLOSING),
                         "the month went on recording a verdict it no longer settled")
        self.assertIn(704, self.listed_ids())
        self.assertIn(704, self.shown_ids(payload),
                      "the row was missing from the very load that brought it back")

    def test_the_row_says_it_came_back(self):
        """The completed record was the only other thing that remembered the
        season had been finished, and it is gone — the flag is what the page draws
        the marker from."""
        self.seed_a_finished_season()
        with fake_today(ON_THE_FIRST):
            payload = self.get_month(OPENING, plays=[_play(704)])
        row = next(s for s in payload["shows"]
                   if int((s.get("ids") or {}).get("tmdb")) == 704)
        self.assertTrue(row["returned"])

    def test_a_whole_seasons_worth_of_episodes_costs_one_lookup_for_it(self):
        self.seed_a_finished_season()
        with fake_today(ON_THE_FIRST):
            self.get_month(OPENING, plays=[_play(704, 1, n) for n in range(1, 9)])
        self.assertEqual([call for call in self.season_calls if call[0] == 704],
                         [(704, 1)] * 2,
                         "the reopening's lookup, and the live pass over the row "
                         "it produced — not one per episode watched")

    def test_the_next_load_neither_rewrites_it_nor_asks_again(self):
        """The steady state has to stay a read. Nothing further is watched, so the
        pull reports no plays and the row is left exactly as it was."""
        self.seed_a_finished_season()
        with fake_today(ON_THE_FIRST):
            self.get_month(OPENING, plays=[_play(704)])
        before = asyncio.run(distrakt_store.user_records(self.user_id))
        with fake_today(ON_THE_FIRST):
            payload = self.get_month(OPENING)
        self.assertEqual(asyncio.run(distrakt_store.user_records(self.user_id)), before)
        self.assertTrue(next(s for s in payload["shows"]
                             if int((s.get("ids") or {}).get("tmdb")) == 704)["returned"],
                        "the marker was cleared by a load rather than by the viewer")

    def test_the_viewer_dismissing_the_marker_is_what_clears_it(self):
        self.seed_a_finished_season()
        with fake_today(ON_THE_FIRST):
            self.get_month(OPENING, plays=[_play(704)])
        resp = self.client.post("/api/distrakt/acknowledge-return",
                                json={"key": "show:tmdb:704", "season": 1})
        self.assertEqual(resp.status_code, 200, resp.text)
        with fake_today(ON_THE_FIRST):
            payload = self.get_month(OPENING)
        self.assertFalse(next(s for s in payload["shows"]
                              if int((s.get("ids") or {}).get("tmdb")) == 704)["returned"])

    def test_an_episode_nothing_knows_about_is_handed_on_untouched(self):
        """No record anywhere matches it, so nothing is looked up for it — that is
        the whole reason it is reported rather than acted on.

        The ids ride along because saying yes to the row means looking the season
        up, and the plays do not outlive the request that reported them."""
        with fake_today(ON_THE_FIRST):
            payload = self.get_month(OPENING, plays=[_play(999, 3, 4, "Never Heard Of It")])
        self.assertEqual(payload["unknown_episodes"],
                         [{"key": "show:tmdb:999", "season": 3, "number": 4,
                           "title": "Never Heard Of It",
                           "ids": {"trakt": 999, "tmdb": 999}}])
        self.assertEqual([call for call in self.season_calls if call[0] == 999], [])


def _viewing(month_key: str) -> dict:
    """The {year, month} a row control names as the month on screen, derived from
    the key rather than typed beside it so the two cannot drift apart."""
    year, month = distrakt_store.parse_month_key(month_key)
    return {"year": year, "month": month}


class AnsweringTheUntrackedEpisodeTests(RolloverOverHttpTestCase):
    """The thin row asks a question, and the two answers cost very different
    things: the expensive half happens only if the viewer says yes."""

    ROW = {"key": "show:tmdb:999", "season": 3, "ids": {"trakt": 999, "tmdb": 999},
           "title": "Never Heard Of It"}

    def ask(self) -> dict:
        with fake_today(ON_THE_FIRST):
            return self.get_month(OPENING, plays=[_play(999, 3, 4, "Never Heard Of It")])

    def test_saying_yes_puts_the_season_on_the_list_and_asks_once(self):
        self.ask()
        before = len([c for c in self.season_calls if c[0] == 999])
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/unknown-add", {**self.ROW, **_viewing(OPENING)})
        self.assertIn(999, self.listed_ids())
        self.assertGreater(len([c for c in self.season_calls if c[0] == 999]), before,
                           "saying yes never looked the season up")

    def test_saying_yes_stops_it_being_asked_about_again(self):
        """It is on the list now, so the search finds it and there is nothing left
        to ask — no refusal is needed to silence it."""
        self.ask()
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/unknown-add", {**self.ROW, **_viewing(OPENING)})
        self.assertEqual(self.ask()["unknown_episodes"], [])

    def test_saying_no_is_remembered_across_loads(self):
        """The row is derived from viewing every time viewing is read, so a
        refusal that was not written down would come straight back."""
        self.ask()
        resp = self.client.post("/api/distrakt/unknown-dismiss",
                                json={"key": "show:tmdb:999", "season": 3})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.ask()["unknown_episodes"], [])

    def test_saying_no_writes_no_record_anywhere(self):
        """Declining is not a verdict. Nothing is added to the month, and nothing
        reaches the viewer's list."""
        self.ask()
        self.client.post("/api/distrakt/unknown-dismiss",
                         json={"key": "show:tmdb:999", "season": 3})
        self.assertNotIn(999, self.listed_ids())
        self.assertNotIn(999, self.stored_ids(OPENING))

    def test_declining_one_season_leaves_the_next_one_asking(self):
        with fake_today(ON_THE_FIRST):
            self.get_month(OPENING, plays=[_play(999, 3, 4)])
        self.client.post("/api/distrakt/unknown-dismiss",
                         json={"key": "show:tmdb:999", "season": 3})
        with fake_today(ON_THE_FIRST):
            payload = self.get_month(OPENING, plays=[_play(999, 4, 1)])
        self.assertEqual([u["season"] for u in payload["unknown_episodes"]], [4])


class GoingBackToSomethingYouGaveUpOnTests(RolloverOverHttpTestCase):
    """Watching a thing again after giving up on it is offered back, not taken
    back — and saying yes has to undo the calendar turn-away too, or the next load
    would give it up all over again."""

    GIVEN_UP = {"key": "show:tmdb:703", "season": 1}

    def setUp(self):
        super().setUp()
        self.seed_the_closing_month()  # 703 is the season given up on, with its mark

    def ask(self) -> dict:
        with fake_today(ON_THE_FIRST):
            return self.get_month(OPENING, plays=[_play(703, 1, 2, "Gave Up")])

    def test_it_is_asked_about_rather_than_relisted(self):
        payload = self.ask()
        self.assertEqual([u["key"] for u in payload["given_up_episodes"]],
                         ["show:tmdb:703"])
        self.assertEqual(payload["unknown_episodes"], [],
                         "a season the tracker holds a verdict on is not unknown")
        self.assertNotIn(703, self.listed_ids(), "it was put back without being asked")
        self.assertIn(703, self.stored_ids(CLOSING), "the verdict was withdrawn silently")

    def test_asking_costs_no_lookup(self):
        """The row says only what the history event said. Looking the season up
        merely to offer it back would be paid on every load that saw the play."""
        self.ask()
        self.assertEqual([c for c in self.season_calls if c[0] == 703], [])

    def test_saying_yes_relists_it_and_takes_the_verdict_off_the_month(self):
        self.ask()
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/unknown-resume",
                      {**self.GIVEN_UP, **_viewing(OPENING)})
        self.assertIn(703, self.listed_ids())
        self.assertNotIn(703, self.stored_ids(CLOSING),
                         "the month went on recording a verdict that was withdrawn")

    def test_saying_yes_holds_across_the_next_load(self):
        """The whole reason the mark is cleared: without it the row comes back
        given-up with nothing to say why."""
        self.ask()
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/unknown-resume",
                      {**self.GIVEN_UP, **_viewing(OPENING)})
        with fake_today(ON_THE_FIRST):
            self.get_month(OPENING)
        self.assertIn(703, self.listed_ids())

    def test_saying_no_leaves_the_verdict_and_stops_the_asking(self):
        self.ask()
        resp = self.client.post("/api/distrakt/unknown-dismiss", json=self.GIVEN_UP)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.ask()["given_up_episodes"], [])
        self.assertIn(703, self.stored_ids(CLOSING))
        self.assertNotIn(703, self.listed_ids())


class WatchingAFinishedSeasonAgainTests(RolloverOverHttpTestCase):
    """A season the closing month recorded finished, watched again in the new
    one. A middle episode offers a re-watch and the finale offers to record the
    season completed again — and neither moves anything until it is answered."""

    ROW = {"key": "show:tmdb:705", "season": 1}

    def setUp(self):
        super().setUp()
        asyncio.run(distrakt_store.add_month_record(self.user_id, CLOSING, {
            "ids": {"trakt": 705, "tmdb": 705, "slug": "slug-705"},
            "season": 1, "title": "Seen It", "network": "Net",
            "kind": distrakt_store.RecordKind.COMPLETED, "watched": 6, "total": 6,
            "started_airing": True, "finished_airing": True,
        }))

    def ask(self, number: int) -> dict:
        play = _play(705, 1, number, "Seen It")._replace(
            watched_at="2026-08-01T12:00:00.000Z")
        with fake_today(ON_THE_FIRST):
            return self.get_month(OPENING, plays=[play])

    def test_a_middle_episode_is_offered_as_a_rewatch_and_moves_nothing(self):
        payload = self.ask(3)
        self.assertEqual([(o["key"], o["title"]) for o in payload["rewatch_offers"]],
                         [("show:tmdb:705", "Seen It")])
        self.assertIn("finished in July 2026", payload["rewatch_offers"][0]["note"])
        self.assertEqual(payload["finale_offers"], [])
        self.assertNotIn(705, self.listed_ids(), "it went back on the list unasked")
        self.assertIn(705, self.stored_ids(CLOSING), "the verdict was withdrawn")
        self.assertEqual([c for c in self.season_calls if c[0] == 705], [],
                         "offering a re-watch must cost no lookup")

    def test_yes_starts_a_rewatch_counting_from_that_play(self):
        self.ask(3)
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/rewatch-start", {**self.ROW, **_viewing(OPENING)})
        listed = asyncio.run(distrakt_store.find_user_record(
            self.user_id, ItemKey(Media.SHOW, "tmdb", "705"), 1))
        self.assertIsNotNone(listed, "saying yes never put the season on the list")
        self.assertEqual(listed["history_from"], "2026-08-01")
        self.assertIn(705, self.stored_ids(CLOSING),
                      "the earlier viewing's record went with it")

    def test_the_finale_is_offered_as_a_completion_and_yes_records_one(self):
        payload = self.ask(6)
        self.assertEqual([o["key"] for o in payload["finale_offers"]], ["show:tmdb:705"])
        self.assertIn("Record it as completed in August 2026 too?",
                      payload["finale_offers"][0]["note"])
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/rewatch-complete", {**self.ROW, **_viewing(OPENING)})
        self.assertEqual(self.kinds_on(OPENING).get(705),
                         {distrakt_store.RecordKind.COMPLETED})
        self.assertIn(705, self.stored_ids(CLOSING))
        self.assertNotIn(705, self.listed_ids())

    def test_a_middle_episode_cannot_be_recorded_as_a_completion(self):
        self.ask(3)
        with fake_today(ON_THE_FIRST), self.offline():
            resp = self.client.post("/api/distrakt/rewatch-complete?year=2026&month=8",
                                    json=self.ROW)
        self.assertIn("toast err", resp.text)
        self.assertNotIn(705, self.stored_ids(OPENING))

    def test_no_is_for_now_and_the_next_episode_asks_again(self):
        """✗ answers what has been watched so far. Every play here carries the
        same stamp, which is what a service did on a real account, so only the
        episodes the refusal answered can tell the next play apart."""
        self.ask(3)
        resp = self.client.post("/api/distrakt/unknown-dismiss", json=self.ROW)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.ask(3)["rewatch_offers"], [],
                         "the play that was answered asked again")
        self.assertEqual([o["key"] for o in self.ask(4)["rewatch_offers"]],
                         ["show:tmdb:705"], "watching another episode did not ask again")

    def test_not_this_month_puts_it_off_and_no_lets_the_next_play_ask(self):
        self.ask(3)
        resp = self.client.post("/api/distrakt/unknown-snooze", json=self.ROW)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.ask(4)["rewatch_offers"], [],
                         "a play in the month it was put off for asked anyway")
        declined = asyncio.run(distrakt_store.dismissed_prompts(self.user_id))
        self.assertEqual(declined[("show:tmdb:705", 1)][0], distrakt_store.DISMISSAL_MONTH)


class MonthFreezesWhenItsDatePassesTests(RolloverOverHttpTestCase):
    """The month under way stays editable; once the calendar has passed it, it
    closes — whether or not any later month has been built or looked at.

    This is the transition the author could not watch happen: it needs two
    requests separated by a date change, which is precisely what could not be
    arranged before.
    """

    def test_the_closing_month_is_open_while_it_is_still_under_way(self):
        self.seed_the_closing_month()
        with fake_today(BEFORE_THE_FIRST):
            payload = self.get_month(CLOSING)
        self.assertFalse(payload.get("closed"), "the month froze while it was still on")

    def test_it_freezes_when_the_next_month_is_first_opened(self):
        self.seed_the_closing_month()
        self.open_the_new_month()
        with fake_today(ON_THE_FIRST):
            closed = self.get_month(CLOSING)
        self.assertTrue(closed["closed"], "it did not freeze once the next month opened")

    def test_it_freezes_on_its_own_without_the_next_month_ever_being_opened(self):
        # The reason the rule is the clock's and not the next month's: a tracker
        # nobody touches for three weeks used to keep the closing month open and
        # editable the whole time, because the thing that closed it was a side
        # effect of opening a month the user had no reason to open.
        self.seed_the_closing_month()
        with fake_today(BEFORE_THE_FIRST):
            self.assertFalse(self.get_month(CLOSING)["closed"])
        with fake_today(date(2026, 8, 21)):
            closed = self.get_month(CLOSING)
        self.assertTrue(closed["closed"], "it stayed open because nobody opened the next month")
        self.assertEqual(self.stored_ids(OPENING), set(),
                         "freezing one month built the month after it")

    def test_a_month_two_months_back_freezes_the_first_time_it_is_looked_at(self):
        # The snapshot is lazy, not scheduled: this app runs no background job, so
        # a month that settled while nobody was looking materialises whenever
        # somebody first is — however long that takes.
        self.seed_the_closing_month()
        with fake_today(date(2026, 9, 30)):
            closed = self.get_month(CLOSING)
        self.assertTrue(closed["closed"])

    def test_a_frozen_month_stays_frozen_on_a_later_day(self):
        # A freeze is a one-way door; re-reading it later must not reopen it, or
        # a closed month would start moving again every time somebody looked.
        self.seed_the_closing_month()
        self.open_the_new_month()
        with fake_today(date(2026, 9, 15)):
            closed = self.get_month(CLOSING)
        self.assertTrue(closed["closed"])


class AMonthHoldsOnlyItsOwnPremieresTests(RolloverOverHttpTestCase):
    """A month holds what STARTS in it, whether or not it has begun.

    What the viewer is in the middle of is a fact about the viewer and lives on
    their own list, so there is nothing for a new month to take from the one
    before it. Taking it anyway made a season that began in one month get
    announced as new in the next, gave a month built ahead a list frozen at build
    time, and read a calendar turn-away made during that wait as giving up on a
    show that had never started.
    """

    def test_opening_a_month_that_has_not_begun_does_not_build_it(self):
        self.seed_the_closing_month()
        with fake_today(BEFORE_THE_FIRST):
            payload = self.get_month(OPENING)
        self.assertEqual(payload.get("shows", []), [])
        self.assertEqual(self.stored_ids(OPENING), set(),
                         "merely looking at next month wrote records into it")

    def test_importing_it_early_takes_premieres_and_nothing_else(self):
        self.seed_the_closing_month()
        with fake_today(BEFORE_THE_FIRST):
            self.get_month(CLOSING)
            self.import_month(OPENING, {OPENING: [_item(801, 1, "August New", "2026-08-05")]})
        self.assertEqual(
            self.stored_ids(OPENING), {801},
            "a month that has not begun took titles from the month before it")

    def test_the_same_month_takes_nothing_extra_once_it_has_begun(self):
        # The month opening changes nothing about what it HOLDS. It used to be the
        # moment the previous month's rows were copied across, which is how a
        # preview built early could never gain what opening was supposed to bring.
        self.seed_the_closing_month()
        self.open_the_new_month()
        self.assertEqual(self.stored_ids(OPENING), {801},
                         "the month under way copied the closing month's records in")

    def test_an_announcement_is_split_by_which_premiere_it_is(self):
        """A first season is a series premiere and a later one is a season
        premiere, and which it is is decided once, when the record is made —
        never re-derived from the season number at render time."""
        with fake_today(BEFORE_THE_FIRST):
            self.import_month(OPENING, {OPENING: [
                _item(801, 1, "August New", "2026-08-05"),
                _item(911, 4, "August Returner", "2026-08-08"),
            ]})
        self.assertEqual(self.kinds_on(OPENING), {
            801: {distrakt_store.RecordKind.SERIES_PREMIERE},
            911: {distrakt_store.RecordKind.SEASON_PREMIERE},
        })

    def test_the_still_going_title_is_on_the_new_months_page(self):
        # And this is why nothing needs copying: the show the viewer is part-way
        # through is on the new month's page as THEIR list, read off the list it
        # lives on. Its finished and given-up neighbours are not.
        self.seed_the_closing_month()
        payload = self.open_the_new_month()
        shown = self.shown_ids(payload)
        self.assertIn(701, shown, "the viewer's own list lost the title it was holding")
        self.assertNotIn(702, shown)  # finished: the closing month's verdict
        self.assertNotIn(703, shown)  # given up on: the closing month's verdict
        self.assertEqual(self.stored_ids(OPENING), {801}, "showing it wrote it in")

    def test_a_premiere_that_has_started_airing_joins_the_viewers_list(self):
        """The month keeps its announcement and the season becomes something the
        viewer is keeping up with — two records, saying two different things."""
        self.seed_the_closing_month()
        self.open_the_new_month()
        self.assertEqual(self.kinds_on(OPENING),
                         {801: {distrakt_store.RecordKind.SERIES_PREMIERE}})
        self.assertIn(801, self.listed_ids())


class ImportingIsSomethingSomebodyPicksTests(RolloverOverHttpTestCase):
    """A month is not filled from its calendar by being opened. Import offers its
    premieres title by title and files what is ticked.

    MEASURED, the reason: opening the tracker for an account with no filters built
    a month of 527 premieres and spent over a thousand Trakt reads describing
    them, ran into Trakt's rate limit, and never saved the month — so every reload
    started the same storm again."""

    PREMIERES = {OPENING: [_item(801, 1, "August New", "2026-08-05"),
                           _item(911, 4, "August Returner", "2026-08-08")]}

    def offer(self) -> str:
        with fake_today(ON_THE_FIRST), self.offline(self.PREMIERES):
            resp = self.client.get("/distrakt/fragments/import?year=2026&month=8")
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.text

    def test_opening_the_month_takes_nothing_and_lights_import(self):
        with fake_today(ON_THE_FIRST):
            payload = self.get_month(OPENING, self.PREMIERES)
        self.assertEqual(self.stored_ids(OPENING), set(), "opening the month imported")
        self.assertTrue(payload["import_due"])

    def test_the_offer_lists_every_premiere_ticked_and_looks_nothing_up(self):
        text = self.offer()
        self.assertIn("<strong>2</strong> premieres", text)
        self.assertEqual(text.count('type="checkbox"'), 2)
        self.assertEqual(text.count(" checked "), 2)
        self.assertIn("August New", text)
        self.assertIn("August Returner", text)
        self.assertEqual((self.season_calls, self.facts_calls), ([], []),
                         "drawing the offer described titles")

    def test_untick_all_draws_every_box_clear_and_tick_all_ticks_them(self):
        with fake_today(ON_THE_FIRST), self.offline(self.PREMIERES):
            clear = self.client.get("/distrakt/fragments/import?year=2026&month=8&ticked=none").text
            ticked = self.client.get("/distrakt/fragments/import?year=2026&month=8&ticked=all").text
        self.assertEqual((clear.count('type="checkbox"'), clear.count(" checked ")), (2, 0))
        self.assertEqual((ticked.count('type="checkbox"'), ticked.count(" checked ")), (2, 2))
        self.assertIn("ticked=none", ticked, "the dialog does not offer Untick all")

    def test_only_what_is_ticked_is_filed(self):
        refs = re.findall(r'name="(pick:[^"]+)"', self.offer())
        wanted = [unescape(ref) for ref in refs if "801" in ref]
        with fake_today(ON_THE_FIRST), self.offline(self.PREMIERES):
            resp = self.client.post("/api/distrakt/import?year=2026&month=8",
                                    json={ref: "1" for ref in wanted})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.stored_ids(OPENING), {801})
        self.assertIn("Imported 1 premiere from the calendar", resp.text)

    def test_a_reference_to_something_not_on_offer_files_nothing(self):
        """The ticks are references to the offer the server reads now, never
        data: a name the calendar did not offer cannot put a title on a month."""
        with fake_today(ON_THE_FIRST), self.offline(self.PREMIERES):
            self.client.post("/api/distrakt/import?year=2026&month=8",
                             json={"pick:show:tmdb:4242|1": "1"})
        self.assertEqual(self.stored_ids(OPENING), set())

    def test_nothing_ticked_is_refused(self):
        with fake_today(ON_THE_FIRST), self.offline(self.PREMIERES):
            resp = self.client.post("/api/distrakt/import?year=2026&month=8", json={})
        self.assertIn("Tick at least one title", resp.text)
        self.assertEqual(self.stored_ids(OPENING), set())

    def test_import_stops_asking_once_something_is_imported(self):
        with fake_today(ON_THE_FIRST):
            self.get_month(OPENING, self.PREMIERES)
            payload = self.import_month(OPENING, self.PREMIERES)
        self.assertFalse(payload["import_due"])
        self.assertEqual(self.stored_ids(OPENING), {801, 911})

    def test_a_title_nothing_has_described_yet_is_named_and_not_offered(self):
        """MEASURED: a documentary Simkl had just listed was offered to a viewer
        who keeps only US titles, because its country had not arrived yet. The
        dialog now names it and offers only what the filters could rule on."""
        from app.auth import prefs as auth_prefs

        asyncio.run(auth_prefs.update_user_prefs(self.user_id, tv_countries="us"))
        undescribed = _item(955, 1, "Girls of Warsaw", "2026-08-17")
        undescribed.enriched = False
        with fake_today(ON_THE_FIRST), self.offline(
                {OPENING: [*self.PREMIERES[OPENING], undescribed]}):
            text = self.client.get("/distrakt/fragments/import?year=2026&month=8").text
        self.assertIn("<strong>2</strong> premieres", text)
        self.assertEqual(text.count('type="checkbox"'), 2)
        self.assertNotIn("tmdb:955", text)
        self.assertIn("still being looked up", text)
        self.assertIn("Girls of Warsaw", text)

    def test_the_month_ahead_lights_import_before_it_is_built(self):
        """Its premieres are listed and worth choosing before the 1st. Opening it
        builds nothing, so the answer comes from the unbuilt month's own path."""
        with fake_today(BEFORE_THE_FIRST):
            payload = self.get_month(OPENING, self.PREMIERES)
        self.assertTrue(payload["import_due"])
        self.assertEqual(self.stored_ids(OPENING), set(), "looking at it imported")

    def test_two_months_ahead_does_not_light_import(self):
        with fake_today(BEFORE_THE_FIRST):
            payload = self.get_month("2026-09", {"2026-09": self.PREMIERES[OPENING]})
        self.assertFalse(payload["import_due"])

    def test_the_month_ahead_goes_quiet_once_something_is_imported(self):
        with fake_today(BEFORE_THE_FIRST):
            payload = self.import_month(OPENING, self.PREMIERES)
        self.assertFalse(payload["import_due"])

    def test_a_premiere_already_airing_that_no_list_holds_is_still_drawn(self):
        """MEASURED: Gnomes was filed on the month ahead from Simkl's calendar
        (S01E01 on 7 October) while Trakt, which described it, says it aired on
        7 September. A premiere that has begun airing was left out on the
        grounds that the list shows it, and a month ahead has no list, so it was
        drawn nowhere and could not be removed."""
        with fake_today(BEFORE_THE_FIRST), self.offline(self.PREMIERES):
            self.import_month(OPENING, self.PREMIERES)
            asyncio.run(distrakt_store.add_month_record(self.user_id, OPENING, {
                "ids": {"trakt": 955, "tmdb": 955, "slug": "slug-955"},
                "season": 1, "title": "Aired Already", "network": "Net",
                "kind": distrakt_store.RecordKind.SERIES_PREMIERE,
                "started_airing": True, "premiere": "7/7",
            }))
            html = self.client.get("/distrakt/fragments/month?year=2026&month=8").text
        # A ROW, not only the copy block, which named it all along.
        self.assertRegex(html, r'data-details-heading="Aired Already · S01"')

    def test_the_button_is_drawn_lit_by_the_months_own_answer(self):
        with fake_today(ON_THE_FIRST), self.offline(self.PREMIERES):
            html = self.client.get("/distrakt/fragments/month?year=2026&month=8").text
        self.assertRegex(html, r'id="distraktImport" class="pill-btn import-due"')
        self.assertIn('hx-swap-oob="outerHTML">⤓ Import', html)


class AnyMonthAheadCanBeAskedForTests(RolloverOverHttpTestCase):
    """No bound on how far ahead the ask may point, and no order the months have
    to be built in. What the ask gathers is only what is already known about that
    month's calendar, so distance costs nothing."""

    FAR_AHEAD = "2026-11"

    def test_a_month_months_ahead_is_built_by_asking_for_it(self):
        with fake_today(BEFORE_THE_FIRST):
            self.import_month(self.FAR_AHEAD,
                              {self.FAR_AHEAD: [_item(801, 1, "November New", "2026-11-05")]})
        self.assertEqual(self.stored_ids(self.FAR_AHEAD), {801})

    def test_the_months_it_skipped_are_not_stranded_behind_it(self):
        # The reason the bound could not simply be widened: the store grew forward
        # only, so a month built out ahead put every month between here and it
        # permanently out of reach — the month under way included.
        with fake_today(BEFORE_THE_FIRST):
            self.import_month(self.FAR_AHEAD,
                              {self.FAR_AHEAD: [_item(801, 1, "November New", "2026-11-05")]})
            self.import_month(OPENING, {OPENING: [_item(801, 1, "August New", "2026-08-05")]})
        self.assertEqual(self.stored_ids(OPENING), {801})

    def test_a_month_the_calendar_has_passed_is_still_refused(self):
        # The one refusal left: working out a month nobody was tracking from its
        # premieres would be inventing it, and there is a sweep of what was
        # actually watched for that.
        with fake_today(ON_THE_FIRST):
            self.import_month(OPENING, {OPENING: [_item(801, 1, "August New", "2026-08-05")]})
            with self.offline():
                resp = self.client.post("/api/distrakt/import?year=2026&month=7", json={})
        # Drawn rather than answered with a status, like every refusal on this
        # page: a non-200 is never swapped, so a status code would be a control
        # that silently did nothing.
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("never tracked", resp.text)
        self.assertEqual(self.stored_ids(CLOSING), set())


class AVerdictStaysInTheMonthItWasReachedInTests(RolloverOverHttpTestCase):
    """A verdict belongs to the month it was reached in and does not travel."""

    def test_a_finished_season_does_not_arrive_in_the_new_month(self):
        self.seed_the_closing_month()
        self.open_the_new_month()
        self.assertNotIn(702, self.stored_ids(OPENING))

    def test_a_season_given_up_on_does_not_arrive_either(self):
        self.seed_the_closing_month()
        self.open_the_new_month()
        self.assertNotIn(703, self.stored_ids(OPENING))

    def test_both_are_still_on_the_closing_month_afterwards(self):
        # "Does not travel" has to mean stayed put, not disappeared — a rollover
        # that dropped the record from both months would pass the two tests above.
        self.seed_the_closing_month()
        self.open_the_new_month()
        self.assertEqual(self.stored_ids(CLOSING), {701, 702, 703})

    def test_the_frozen_month_keeps_each_record_saying_what_it_is(self):
        # Read off the stored doc rather than the rendered payload: a month that
        # renders correctly today from live data while having stored nothing would
        # look identical from the outside and go wrong the moment Trakt is
        # unreachable.
        self.seed_the_closing_month()
        self.open_the_new_month()
        doc = asyncio.run(distrakt_store.load_month(self.user_id, CLOSING))
        self.assertTrue(doc["closed"])
        self.assertEqual(self.kinds_on(CLOSING), {
            701: {distrakt_store.RecordKind.SERIES_PREMIERE},
            702: {distrakt_store.RecordKind.COMPLETED},
            703: {distrakt_store.RecordKind.ABANDONED},
        })

    def test_a_frozen_month_still_announces_every_premiere_it_had(self):
        """The first notice is about what BEGAN in the month, whatever each of
        those titles has since become — so freezing does not empty it."""
        self.seed_the_closing_month()
        self.open_the_new_month()
        with fake_today(ON_THE_FIRST):
            closed = self.get_month(CLOSING)
        self.assertIn("Still Going", closed["post1"])

    def test_the_still_going_title_reads_as_work_in_hand(self):
        # The closing month's verdict on 703 travels nowhere, and neither does its
        # absence of one on 701: the title the viewer is part-way through reads as
        # work in hand on the new month's page, not as something walked away from.
        self.seed_the_closing_month()
        payload = self.open_the_new_month()
        row = next(s for s in payload["shows"]
                   if int((s.get("ids") or {}).get("tmdb")) == 701)
        self.assertFalse(row["abandoned"])
        self.assertIn(row["bucket"], ("cleanup", "keepup"))


class ActingOnARowFromTheViewersOwnListTests(RolloverOverHttpTestCase):
    """The page shows what the viewer has in hand alongside what the month
    announced, so the two controls on such a row have to reach the right table."""

    def _abandon(self, abandoned: bool) -> None:
        self.post("/api/distrakt/abandon", {
            "year": 2026, "month": 8, "key": "show:tmdb:701", "season": 1,
            "abandoned": abandoned})

    def test_giving_up_on_it_is_recorded_against_the_month_it_happened_in(self):
        # Giving up is an ACT and it happens today. The month it is recorded on is
        # the clock's — not the month the season was announced in, which has
        # already settled.
        self.seed_the_closing_month()
        self.open_the_new_month()
        with fake_today(ON_THE_FIRST):
            self._abandon(True)
        self.assertEqual(self.kinds_on(OPENING).get(701),
                         {distrakt_store.RecordKind.ABANDONED})
        self.assertNotIn(701, self.listed_ids(), "it stayed on the list after being dropped")

    def test_the_month_that_announced_it_is_left_as_it_was(self):
        self.seed_the_closing_month()
        self.open_the_new_month()
        with fake_today(ON_THE_FIRST):
            self._abandon(True)
        self.assertEqual(self.kinds_on(CLOSING).get(701),
                         {distrakt_store.RecordKind.SERIES_PREMIERE})

    def test_taking_it_back_puts_it_on_the_list_and_removes_the_month_row(self):
        # A month records what it settled, and this one no longer settled it.
        self.seed_the_closing_month()
        self.open_the_new_month()
        with fake_today(ON_THE_FIRST):
            self._abandon(True)
            self._abandon(False)
        self.assertNotIn(701, self.kinds_on(OPENING))
        self.assertIn(701, self.listed_ids())

    def test_it_is_still_taken_back_after_the_month_is_read_again(self):
        # THE ROUND TRIP. Un-abandoning and then opening the month is what a
        # person does, and it is where anything left behind would undo the click
        # they just made.
        self.seed_the_closing_month()
        self.open_the_new_month()
        with fake_today(ON_THE_FIRST):
            self._abandon(True)
            self._abandon(False)
            payload = self.get_month(OPENING)
        row = next(s for s in payload["shows"]
                   if int((s.get("ids") or {}).get("tmdb")) == 701)
        self.assertFalse(row["abandoned"], "it was given up on again by being looked at")
        self.assertIn(row["bucket"], ("cleanup", "keepup"))

    def test_removing_it_on_the_month_under_way_takes_the_row_and_the_list(self):
        """Both of the places a row on THIS month can come from, so it does not
        return on the next load with the ✕ looking broken — and neither one is on
        another month."""
        self.seed_the_closing_month()
        self.open_the_new_month()
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/remove", {
                "year": 2026, "month": OPENING_MONTH, "key": "show:tmdb:701", "season": 1})
            payload = self.get_month(OPENING)
        self.assertNotIn(701, self.listed_ids())
        self.assertNotIn(701, self.shown_ids(payload))
        # WHAT JULY ANNOUNCED IS STILL WHAT JULY ANNOUNCED. The removal used to
        # reach every month at once, so tidying the month on screen silently
        # withdrew an earlier month's record of the same season — which is how an
        # account cleaning up September destroyed the August it had just rebuilt.
        self.assertIn(701, self.stored_ids(CLOSING),
                      "removing from this month withdrew an earlier month's record")

    def test_removing_it_on_a_past_month_leaves_the_viewers_own_list_alone(self):
        """The other direction. A past month's rows are its verdicts and its
        announcements; what somebody is part-way through is a fact about them and
        about no month, so it is still theirs and still on the month under way."""
        self.seed_the_closing_month()
        self.open_the_new_month()
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/remove", {
                "year": 2026, "month": CLOSING_MONTH, "key": "show:tmdb:701", "season": 1})
            payload = self.get_month(OPENING)
        self.assertNotIn(701, self.stored_ids(CLOSING))
        self.assertIn(701, self.listed_ids())
        self.assertIn(701, self.shown_ids(payload))


class AMonthThatHasNotBegunHasNoWorkInHandTests(RolloverOverHttpTestCase):
    """A season imported into a month still ahead has not aired, nobody is behind
    on it, and the month has nothing in hand to report — all it can honestly
    announce is what premieres in it.

    Both halves used to arrive through one shared list, so 26 titles premiering
    the following month were written onto the month under way and given up on in
    the time it takes to open the page. The row was hidden afterwards by the
    filter that decides what a month may show, which is why nothing looked wrong —
    the write had already happened.
    """

    def test_an_unaired_premiere_is_never_treated_as_something_being_watched(self):
        with fake_today(BEFORE_THE_FIRST):
            self.import_month(OPENING, {OPENING: [_item(911, 1, "Not Aired Yet", "2026-08-08")]})
            payload = self.get_month(OPENING)
        self.assertEqual(self.kinds_on(OPENING),
                         {911: {distrakt_store.RecordKind.SERIES_PREMIERE}})
        self.assertEqual(self.listed_ids(), set(),
                         "a season that has not aired reached the viewer's list")
        self.assertIn(911, self.shown_ids(payload), "the month lost its own announcement")

    def test_what_the_viewer_has_in_hand_is_not_that_months_to_show(self):
        self.seed_the_closing_month()
        with fake_today(BEFORE_THE_FIRST):
            self.import_month(OPENING, {OPENING: [_item(911, 1, "Not Aired Yet", "2026-08-08")]})
            payload = self.get_month(OPENING)
        self.assertNotIn(701, self.shown_ids(payload))
        # Kept off that month's view, not taken away.
        self.assertIn(701, self.listed_ids())


# THE CALENDAR/TRACKER MIRROR WAS REMOVED, AND ITS TESTS WITH IT.
# A class here used to assert that giving up on the tracker marked the show
# not-watching on the calendar, that a mark read back became a verdict, and that
# both reversed. None of that happens now: ending a season's run is the tracker's
# own business, and a turn-away mark reaches the tracker at exactly one moment —
# a month being BUILT skips a title the viewer has turned away
# (calendar_import.add_premieres). That surviving direction is tested in
# tests/distrakt/test_rollover.py's ATurnAwayKeepsATitleOutOfAMonthTests.


class TheRealClockStillGovernsWithoutTheVariableTests(RolloverOverHttpTestCase):
    """None of the above is reachable on an ordinary instance.

    The whole file sets an environment variable; this asserts that with it unset
    the app answers about the real month, so a green run here is not evidence
    that the seam leaks into a normal deployment.
    """

    def _month_asked_for(self) -> str:
        """The month the fragment route resolved, recorded as it hands it on.

        Read at the handover rather than out of the markup: what these two are
        about is the route's FALLBACK when the address names no month, and the
        drawn month has no field naming itself any more.
        """
        seen = []
        real = distrakt_routes._month_answer

        async def record(request, user_id, year, month, settings, **kw):
            seen.append(distrakt_store.month_key(year, month))
            return await real(request, user_id, year, month, settings, **kw)

        with mock.patch.object(distrakt_routes, "_month_answer", record):
            resp = self.client.get("/distrakt/fragments/month")
        self.assertEqual(resp.status_code, 200, resp.text)
        return seen[0]

    def test_the_month_api_answers_about_the_real_month_by_default(self):
        # No `fake_today` around this one, and no year/month in the query either:
        # the route falls back to its own idea of today, which must be the real
        # one. DERIVED, not written down — a literal here would agree with the
        # real calendar for one month and then start failing, which is the rot
        # this file's header is about and which the months above escape only
        # because an override is in force for them.
        real = date.today()
        with self.offline():
            asked = self._month_asked_for()
        self.assertEqual(asked, distrakt_store.month_key(real.year, real.month))

    def test_a_faked_date_reaches_the_route_over_http(self):
        # The other direction, and the reason the rest of the file means
        # anything: with the variable set the route answers about the faked month.
        # Ten years out so it can never coincide with the real one.
        far = date(date.today().year + 10, 3, 1)
        with fake_today(far), self.offline():
            asked = self._month_asked_for()
        self.assertEqual(asked, distrakt_store.month_key(far.year, far.month))


class QuestionsSurviveTheRequestThatRaisedThemTests(RolloverOverHttpTestCase):
    """A question nobody has answered yet has to outlive the pull that found it.

    THE BUG THIS IS WRITTEN AGAINST: the prompts were derived from what one
    incremental sync folded in, and that sync happens once — the activity beacon
    moves and the next pull reports nothing. So any payload built afterwards
    found no plays and therefore no questions, and every one of the three answer
    routes ends by building one. Ticking a single prompt silently threw away
    every other prompt beside it, with only the ticked one recorded. A plain
    reload did the same thing with nothing ticked at all.
    """

    ONE = {"key": "show:tmdb:801", "season": 1, "ids": {"trakt": 801, "tmdb": 801},
           "title": "First Unknown"}
    TWO = {"key": "show:tmdb:802", "season": 2, "ids": {"trakt": 802, "tmdb": 802},
           "title": "Second Unknown"}

    def ask_about_both(self) -> dict:
        with fake_today(ON_THE_FIRST):
            return self.get_month(OPENING, plays=[
                _play(801, 1, 1, "First Unknown"),
                _play(802, 2, 5, "Second Unknown"),
            ])

    def reload(self) -> dict:
        """The same month again, with the history reporting NOTHING new — which
        is what every load after the first one actually looks like."""
        with fake_today(ON_THE_FIRST):
            return self.get_month(OPENING)

    def test_both_questions_are_raised_by_one_pull(self):
        seasons = sorted(u["season"] for u in self.ask_about_both()["unknown_episodes"])
        self.assertEqual(seasons, [1, 2])

    def test_a_reload_that_reports_no_plays_still_asks_both(self):
        self.ask_about_both()
        seasons = sorted(u["season"] for u in self.reload()["unknown_episodes"])
        self.assertEqual(seasons, [1, 2], "an ordinary reload lost the questions")

    def test_answering_one_leaves_the_other_asking(self):
        self.ask_about_both()
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/unknown-add", {**self.ONE, **_viewing(OPENING)})
        seasons = [u["season"] for u in self.reload()["unknown_episodes"]]
        self.assertEqual(seasons, [2], "answering one question dismissed the other")

    def test_answering_one_records_only_that_one(self):
        """The half that always worked, asserted beside the half that did not, so
        a fix that keeps both questions by failing to act on either would fail."""
        self.ask_about_both()
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/unknown-add", {**self.ONE, **_viewing(OPENING)})
        listed = self.listed_ids()
        self.assertIn(801, listed)
        self.assertNotIn(802, listed)

    def test_declining_one_leaves_the_other_asking(self):
        self.ask_about_both()
        self.client.post("/api/distrakt/unknown-dismiss",
                         json={"key": self.ONE["key"], "season": 1})
        seasons = [u["season"] for u in self.reload()["unknown_episodes"]]
        self.assertEqual(seasons, [2])

    def test_answering_both_leaves_nothing_outstanding(self):
        self.ask_about_both()
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/unknown-add", {**self.ONE, **_viewing(OPENING)})
        self.client.post("/api/distrakt/unknown-dismiss",
                         json={"key": self.TWO["key"], "season": 2})
        self.assertEqual(self.reload()["unknown_episodes"], [])


class GivingUpAndGoingBackInTheSAMEMonthTests(RolloverOverHttpTestCase):
    """Giving up on a season and watching it again WITHIN THE SAME MONTH.

    The offer-it-back path was only ever exercised with the verdict sitting on an
    EARLIER month (see GoingBackToSomethingYouGaveUpOnTests, which seeds the
    closing month). Reported from a real tracker: abandon a season now, watch an
    episode of it now, and nothing is offered — a reload does not help either.

    reconcile_history skips anything this month has already settled, before it
    ever asks whether the verdict was a completion or an abandonment. That guard
    is written for the COMPLETED case and its own docstring says so — "an episode
    re-watched after finishing a season would come back as something the tracker
    had never heard of" — but it is applied to both, and for an abandonment the
    reasoning is the opposite one: the module states plainly that watching
    something again after giving up on it is a real signal the viewer alone can
    settle.
    """

    ABANDONED = {"key": "show:tmdb:770", "season": 1}

    def setUp(self):
        super().setUp()
        asyncio.run(distrakt_store.add_month_record(self.user_id, OPENING, {
            "ids": {"trakt": 770, "tmdb": 770, "slug": "slug-770"},
            "season": 1, "title": "Audacity", "network": "Net",
            "kind": distrakt_store.RecordKind.ABANDONED,
            "watched": 3, "total": 8,
            "abandoned_form": "`Audacity S01 (3/8)`",
        }))
        # Giving up also turns the title away on the main calendar — the two are
        # one act, and a verdict recorded without the mark describes a state the
        # app cannot reach. The month's next load reads a missing mark as the
        # viewer having taken the verdict back, so leaving it out would delete
        # the very record this fixture exists to set up. Same reasoning, and the
        # same call, as seed_the_closing_month.
        asyncio.run(calendar_state.set_not_watching(self.user_id, "slug-770", True))

    def ask(self) -> dict:
        with fake_today(ON_THE_FIRST):
            return self.get_month(OPENING, plays=[_play(770, 1, 4, "Audacity")])

    def test_it_is_offered_back(self):
        payload = self.ask()
        self.assertEqual([u["key"] for u in payload["given_up_episodes"]],
                         ["show:tmdb:770"],
                         "a season given up on THIS month is never offered back")

    def test_it_is_not_mistaken_for_something_unknown(self):
        """The tracker holds a verdict on it, so it is not a season nothing has
        heard of — that would offer the wrong control and file a second record."""
        self.assertEqual(self.ask()["unknown_episodes"], [])

    def test_the_verdict_stands_until_the_viewer_withdraws_it(self):
        self.ask()
        self.assertIn(770, self.stored_ids(OPENING))
        self.assertNotIn(770, self.listed_ids())

    def test_the_offer_survives_a_reload(self):
        self.ask()
        with fake_today(ON_THE_FIRST):
            payload = self.get_month(OPENING)
        self.assertEqual([u["key"] for u in payload["given_up_episodes"]],
                         ["show:tmdb:770"])

    def test_saying_yes_relists_it_rather_than_refusing(self):
        """Reported from the browser the moment the offer started appearing: the
        row was drawn and pressing the tick answered "That season isn't recorded
        as given up on" — the route was asking find_season, which cannot see a
        verdict this month reached, so the offer and its answer disagreed about a
        record plainly on screen."""
        self.ask()
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/unknown-resume",
                      {**self.ABANDONED, **_viewing(OPENING)})
        self.assertIn(770, self.listed_ids(), "the tick did not put the season back")
        self.assertNotIn(770, self.stored_ids(OPENING),
                         "the month went on recording a verdict that was withdrawn")

    def test_saying_yes_stops_it_being_offered_again(self):
        self.ask()
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/unknown-resume",
                      {**self.ABANDONED, **_viewing(OPENING)})
        with fake_today(ON_THE_FIRST):
            payload = self.get_month(OPENING)
        self.assertEqual(payload["given_up_episodes"], [])

    def test_a_season_COMPLETED_this_month_is_still_left_alone(self):
        """The other half of the same guard, and it must not move: re-watching an
        episode of something finished this month is not a question."""
        asyncio.run(distrakt_store.add_month_record(self.user_id, OPENING, {
            "ids": {"trakt": 771, "tmdb": 771, "slug": "slug-771"},
            "season": 1, "title": "All Done Now", "network": "Net",
            "kind": distrakt_store.RecordKind.COMPLETED, "watched": 8, "total": 8,
        }))
        with fake_today(ON_THE_FIRST):
            payload = self.get_month(OPENING, plays=[_play(771, 1, 8, "All Done Now")])
        self.assertEqual(payload["unknown_episodes"], [])
        self.assertEqual([u["key"] for u in payload["given_up_episodes"]], [])


class ARefusalIsAWatermarkNotAVetoTests(RolloverOverHttpTestCase):
    """Saying no to a history question settles THAT viewing, not the season.

    The old refusal was permanent, and its own note said why: the prompt was
    re-derived from the whole watch history on every load, so anything short of
    permanent did nothing. Plays arrive incrementally now and the outstanding
    question is stored, so the refusal only has to outlast the evidence that
    raised it — and a viewer who keeps watching a show after declining is saying
    something the tracker should hear.
    """

    ROW = {"key": "show:tmdb:880", "season": 1, "ids": {"trakt": 880, "tmdb": 880},
           "title": "Kept Watching"}

    # ANCHORED TO THE REAL CLOCK, NOT TO THE FAKE ONE THE MONTH IS READ UNDER.
    # A refusal is stamped with db.now(), which fake_today does not touch — it
    # moves the calendar date the tracker reasons about, not the wall clock a row
    # is written with. Fixed August dates therefore sat WHOLLY BEFORE every
    # refusal, so even the "watched afterwards" play read as older and the two
    # cases that must ask again could not.
    EARLIER = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    LATER = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()

    def watched(self, number: int, when: str) -> dict:
        with fake_today(ON_THE_FIRST):
            return self.get_month(OPENING, plays=[
                _play(880, 1, number, "Kept Watching")._replace(watched_at=when)])

    def decline(self) -> None:
        self.client.post("/api/distrakt/unknown-dismiss",
                         json={"key": self.ROW["key"], "season": 1})

    def test_the_same_viewing_reported_again_stays_quiet(self):
        """A forced refresh re-reads the month from its first day, so the play
        that was just declined comes back. It is the same evidence, already
        answered, and must not ask again."""
        self.watched(4, self.EARLIER)
        self.decline()
        self.assertEqual(self.watched(4, self.EARLIER)["unknown_episodes"], [])

    def test_another_episode_watched_afterwards_asks_again(self):
        """The case the whole change is for: still watching it, despite the no."""
        self.watched(4, self.EARLIER)
        self.decline()
        payload = self.watched(5, self.LATER)
        self.assertEqual([u["key"] for u in payload["unknown_episodes"]],
                         [self.ROW["key"]])

    def test_the_same_episode_watched_again_later_asks_again(self):
        """Indistinguishable from the first case by episode number alone, which
        is why the refusal is dated rather than remembering which episode it
        was about."""
        self.watched(4, self.EARLIER)
        self.decline()
        payload = self.watched(4, self.LATER)
        self.assertEqual([u["key"] for u in payload["unknown_episodes"]],
                         [self.ROW["key"]])

    def test_declining_twice_moves_the_mark_rather_than_keeping_the_first(self):
        """Otherwise the play behind the SECOND refusal still reads as newer than
        the FIRST mark, and the question comes back a third time.

        THE WRITE CLOCK IS CONTROLLED HERE and nowhere else in this class, because
        this is the only case that needs two refusals with a viewing BETWEEN them.
        Left to the real clock both refusals land in the same millisecond, no play
        can fall between them, and the case cannot be posed at all — the sequence
        would be untestable rather than passing. The gaps are an hour so nothing
        turns on the skew margin the comparison allows.
        """
        base = int(datetime.now(timezone.utc).timestamp())
        hour = 3600
        first_watch = datetime.fromtimestamp(base, timezone.utc).isoformat()
        second_watch = datetime.fromtimestamp(base + 2 * hour, timezone.utc).isoformat()

        self.watched(4, first_watch)
        with mock.patch("app.db.now", return_value=base + hour):
            self.decline()
        # An hour after that refusal: genuinely new, so it asks.
        payload = self.watched(5, second_watch)
        self.assertEqual([u["key"] for u in payload["unknown_episodes"]],
                         [self.ROW["key"]])
        with mock.patch("app.db.now", return_value=base + 3 * hour):
            self.decline()
        # The same play again. It predates the second refusal, so it is answered.
        self.assertEqual(self.watched(5, second_watch)["unknown_episodes"], [])

    def test_a_play_that_cannot_date_itself_stays_declined(self):
        """With no timestamp there is no way to show the play is new, and the
        refusal is the only thing actually known."""
        self.watched(4, self.EARLIER)
        self.decline()
        self.assertEqual(self.watched(6, "")["unknown_episodes"], [])


class ASeasonTakenOffIsNotAskedAboutAgainTests(RolloverOverHttpTestCase):
    """The ✕ on the month under way takes a season off the tracker, and the
    viewing the tracker knew of goes with it as answered.

    A forced refresh re-reads the month from its first day, so the plays that
    had put the season in hand come back — and with the season gone they match
    nothing, so they used to come back as "you watched this, add it?" about a
    show the viewer had just taken off. Watching more of it afterwards is new
    evidence and asks, exactly as after declining that question.
    """

    KEY = "show:tmdb:881"
    EARLIER = ARefusalIsAWatermarkNotAVetoTests.EARLIER
    LATER = ARefusalIsAWatermarkNotAVetoTests.LATER

    def setUp(self):
        super().setUp()
        asyncio.run(distrakt_store.add_user_record(self.user_id, {
            "ids": {"trakt": 881, "tmdb": 881}, "season": 1, "title": "Kept Watching",
            "network": "Net", "kind": distrakt_store.RecordKind.KEEPUP,
            "watched": 4, "total": 8}))

    def watched(self, number: int, when: str) -> dict:
        with fake_today(ON_THE_FIRST):
            return self.get_month(OPENING, plays=[
                _play(881, 1, number, "Kept Watching")._replace(watched_at=when)])

    def remove(self) -> None:
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/remove", {"key": self.KEY, "season": 1,
                                               **_viewing(OPENING)})

    def test_the_viewing_it_was_in_hand_for_stays_quiet(self):
        self.assertEqual(self.watched(4, self.EARLIER)["unknown_episodes"], [])
        self.remove()
        self.assertNotIn(881, self.listed_ids())
        self.assertEqual(self.watched(4, self.EARLIER)["unknown_episodes"], [])

    def test_watching_more_of_it_afterwards_asks(self):
        self.watched(4, self.EARLIER)
        self.remove()
        payload = self.watched(5, self.LATER)
        self.assertEqual([u["key"] for u in payload["unknown_episodes"]], [self.KEY])

    def give_up(self) -> None:
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/abandon", {"key": self.KEY, "season": 1,
                                                "abandoned": True, **_viewing(OPENING)})

    def test_giving_up_on_it_answers_the_viewing_it_was_given_up_on(self):
        """The same re-read after Abandon: the plays before it are the viewing
        the viewer gave up on, not going back to it."""
        self.watched(4, self.EARLIER)
        self.give_up()
        payload = self.watched(4, self.EARLIER)
        self.assertEqual(payload["given_up_episodes"], [])
        self.assertEqual(payload["unknown_episodes"], [])

    def test_going_back_to_it_after_giving_up_asks(self):
        self.watched(4, self.EARLIER)
        self.give_up()
        payload = self.watched(5, self.LATER)
        self.assertEqual([u["key"] for u in payload["given_up_episodes"]], [self.KEY])

    def test_a_refusal_that_says_more_is_kept(self):
        """A verdict refusal covers every play for ever and one for this month
        every play until it turns; a removal's watermark over either would ask
        about plays they had settled."""
        key = ItemKey(Media.SHOW, "tmdb", "881")
        for kind in (distrakt_store.DISMISSAL_VERDICT, distrakt_store.DISMISSAL_MONTH):
            with self.subTest(kind=kind):
                asyncio.run(distrakt_store.dismiss_prompt(self.user_id, key, 1, kind))
                asyncio.run(lifecycle.departed(self.user_id, key, 1))
                held = asyncio.run(distrakt_store.dismissed_prompts(self.user_id))
                self.assertEqual(held[(str(key), 1)].kind, kind)

    def test_adding_it_back_forgets_the_removal(self):
        """Putting a season on the list withdraws every refusal about it
        (store.clear_prompt_dismissal), the removal's included."""
        self.watched(4, self.EARLIER)
        self.remove()
        asyncio.run(distrakt_store.clear_prompt_dismissal(
            self.user_id, ItemKey(Media.SHOW, "tmdb", "881"), 1))
        payload = self.watched(4, self.EARLIER)
        self.assertEqual([u["key"] for u in payload["unknown_episodes"]], [self.KEY])


class AddingFromAPromptBringsTheNetworkTests(RolloverOverHttpTestCase):
    """A season added from a history prompt has to arrive with a network.

    REPORTED FROM A REAL TRACKER: Beastars S2, added from the prompt, drew no
    emoji; the same season added through search drew one. Nothing about the
    account's services caused it — the prompt row simply had no network to send.
    A play is deliberately thin (watch_history.EpisodePlay: a lookup per unmatched
    episode is the whole cost the ask-the-viewer path avoids), so it carries none,
    and the season lookup the add already makes answers about the SEASON and does
    not carry one either. Measured against both services: neither
    fetch_season_detail returns a network, and neither should.
    """

    ROW = {"key": "show:tmdb:999", "season": 1, "ids": {"trakt": 999, "tmdb": 999},
           "title": "No Network Yet"}

    def ask(self) -> dict:
        with fake_today(ON_THE_FIRST):
            return self.get_month(OPENING, plays=[_play(999, 1, 3, "No Network Yet")])

    def listed_networks(self) -> list[str]:
        records = asyncio.run(distrakt_store.user_records(self.user_id))
        return [r.get("network") or "" for r in records if int(r["match_id"]) == 999]

    def test_the_added_row_carries_a_network(self):
        self.ask()
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/unknown-add", {**self.ROW, **_viewing(OPENING)})
        self.assertEqual(self.listed_networks(), ["Fake Network"])

    def test_the_lookup_is_paid_once_on_the_click_not_per_row(self):
        """The row is drawn from what the history event said and costs nothing;
        the lookup happens because somebody pressed the button. A test that starts
        seeing one per rendered row has found a real regression."""
        self.ask()
        self.assertEqual(self.facts_calls, [],
                         "rendering the prompt looked a network up")
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/unknown-add", {**self.ROW, **_viewing(OPENING)})
        self.assertEqual(len(self.facts_calls), 1)

    def test_the_row_the_page_drew_is_re_read_rather_than_taken_from_the_request(self):
        """A CALLER CANNOT NAME A DIFFERENT TITLE. The play that raised the
        question was written down with its own title and ids before the row was
        ever drawn (store.open_prompts), so the answer reads them back from there
        — which closed the last door through which a browser could decide what
        identity somebody's watch record is filed under."""
        self.ask()
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/unknown-add",
                      {**self.ROW, "title": "Something Else Entirely",
                       "ids": {"tmdb": 1}, "network": "Stated By The Caller",
                       **_viewing(OPENING)})
        records = asyncio.run(distrakt_store.user_records(self.user_id))
        listed = [r for r in records if int(r["match_id"]) == 999]
        self.assertEqual([r["title"] for r in listed], ["No Network Yet"])
        self.assertEqual(self.listed_networks(), ["Fake Network"])


class RemovingOneSeasonLeavesTheOthersAloneTests(RolloverOverHttpTestCase):
    """The ✕ ends ONE season, and nothing else.

    THE REPORTED FAULT, WITH GOSSIP GIRL: pressing ✕ on season 3 of a four-season
    show moved all four into the abandoned bucket. The route was always
    season-scoped — the removal itself was correct — but it then told the calendar
    the SHOW was turned away, because a calendar card is a show and there is
    nowhere to put a season number. The next load read that mark back, found every
    remaining season of the show matching it, and gave up on each.

    THE SECOND FAULT WAS THE SAME MARK, READ LATER. Nothing cleared it, so a title
    removed and later re-added came back abandoned on its first load, drawing a
    frozen form over progress that was really there.

    Both are gone because the mark is: ending a season's run is the tracker's own
    business now, and the calendar is only read when a month is BUILT.
    """

    def seed_four_seasons(self) -> None:
        async def _seed():
            for season in (1, 2, 3, 4):
                await distrakt_store.add_user_record(self.user_id, {
                    "ids": {"trakt": 950, "tmdb": 950, "slug": "slug-950"},
                    "season": season, "title": "Four Seasons", "network": "Net",
                    "kind": distrakt_store.RecordKind.KEEPUP, "watched": 2, "total": 8,
                })
        asyncio.run(_seed())

    def rows(self) -> dict[int, str]:
        """{season: kind} for the show, off the viewer's list and the month."""
        out = {}
        for record in asyncio.run(distrakt_store.user_records(self.user_id)):
            if int(record["match_id"]) == 950:
                out[int(record["season"])] = record["kind"]
        doc = asyncio.run(distrakt_store.load_month(self.user_id, OPENING)) or {}
        for record in doc.get("shows", []):
            if int(record["match_id"]) == 950:
                out[int(record["season"])] = record["kind"]
        return out

    def remove(self, season: int) -> None:
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/remove",
                      {"key": "show:tmdb:950", "season": season, **_viewing(OPENING)})

    def test_only_the_season_asked_for_leaves(self):
        self.seed_four_seasons()
        self.remove(3)
        self.assertEqual(sorted(self.rows()), [1, 2, 4])

    def test_the_others_are_not_abandoned(self):
        """The fault as reported: the survivors moved into the abandoned bucket
        rather than staying in hand."""
        self.seed_four_seasons()
        self.remove(3)
        with fake_today(ON_THE_FIRST):
            self.get_month(OPENING)
        self.assertEqual(
            {season: kind for season, kind in self.rows().items()},
            {1: "keepup", 2: "keepup", 4: "keepup"})

    def test_removing_writes_no_calendar_mark(self):
        """The mechanism behind both faults. Hiding a show on the calendar is
        done on the calendar."""
        self.seed_four_seasons()
        self.remove(3)
        self.assertEqual(asyncio.run(calendar_state.not_watching_ids(self.user_id)), set())

    def test_a_removed_season_added_back_is_not_abandoned(self):
        """The second fault: the stale mark used to abandon the new row on its
        very first load.

        THE SLUG IS IN THE PAYLOAD ON PURPOSE. A mark is written under the
        calendar's own id — the slug when there is one — so a re-add that carried
        only the numeric ids would not have matched the mark and would have passed
        this test while the bug was fully present. Reproducing the fault needs the
        re-added row to be nameable the same way the removed one was.
        """
        self.seed_four_seasons()
        self.remove(3)
        # The question this answers is one a play raised, and the row's own facts
        # — its title and every id — were written down with it before it was ever
        # drawn. The answer reads them back from there rather than from the
        # request, so the outstanding play has to exist.
        asyncio.run(distrakt_store.open_prompt(
            self.user_id, ItemKey("show", "tmdb", "950"), 3, number=1,
            title="Four Seasons",
            ids={"trakt": 950, "tmdb": 950, "slug": "slug-950"},
            watched_at="2026-08-02T00:00:00Z"))
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/unknown-add",
                      {"key": "show:tmdb:950", "season": 3, **_viewing(OPENING)})
        with fake_today(ON_THE_FIRST):
            self.get_month(OPENING)
        self.assertNotEqual(self.rows().get(3), "abandoned",
                            "a freshly added season came back given up on")


class AbandonEndsOneSeasonToo(RolloverOverHttpTestCase):
    """Abandon shared the ✕'s fault, because it shared the same step.

    Only the ✕ was reported, but both controls wrote the same show-level mark, so
    giving up on one season of a multi-season show dragged the rest down on the
    next load in exactly the same way.
    """

    def setUp(self):
        super().setUp()
        async def _seed():
            for season in (1, 2):
                await distrakt_store.add_user_record(self.user_id, {
                    "ids": {"trakt": 951, "tmdb": 951, "slug": "slug-951"},
                    "season": season, "title": "Two Seasons", "network": "Net",
                    "kind": distrakt_store.RecordKind.KEEPUP, "watched": 1, "total": 6,
                })
        asyncio.run(_seed())

    def kinds(self) -> dict[int, str]:
        out = {}
        for record in asyncio.run(distrakt_store.user_records(self.user_id)):
            if int(record["match_id"]) == 951:
                out[int(record["season"])] = record["kind"]
        doc = asyncio.run(distrakt_store.load_month(self.user_id, OPENING)) or {}
        for record in doc.get("shows", []):
            if int(record["match_id"]) == 951:
                out[int(record["season"])] = record["kind"]
        return out

    def test_giving_up_on_one_season_leaves_the_other_in_hand(self):
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/abandon",
                      {"key": "show:tmdb:951", "season": 1, "abandoned": True,
                       **_viewing(OPENING)})
        with fake_today(ON_THE_FIRST):
            self.get_month(OPENING)
        kinds = self.kinds()
        self.assertEqual(kinds.get(1), "abandoned")
        self.assertEqual(kinds.get(2), "keepup",
                         "abandoning one season gave up on the other as well")

    def test_giving_up_writes_no_calendar_mark(self):
        with fake_today(ON_THE_FIRST):
            self.post("/api/distrakt/abandon",
                      {"key": "show:tmdb:951", "season": 1, "abandoned": True,
                       **_viewing(OPENING)})
        self.assertEqual(asyncio.run(calendar_state.not_watching_ids(self.user_id)), set())
