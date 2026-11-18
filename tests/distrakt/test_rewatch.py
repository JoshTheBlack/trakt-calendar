"""Adding a season you already finished.

THE COMPLAINT: adding a previously-finished season filed it under the month it
was ORIGINALLY finished in, not the month being looked at, so it never appeared
on the list the viewer was standing on. `lifecycle.finish` was doing exactly
what its docstring says — the month comes from the watch history — so this was a
design gap rather than a function misbehaving.

WHY IT IS ASKED AND NOT INFERRED. Somebody starting a re-watch and a tracker
meeting an old completion for the first time produce the IDENTICAL signal: a
finished season being added. There is no definition of "recent" that separates
them without being a guess somebody would have to defend, and being wrong is
silent in both directions. So the viewer is asked, which is the same answer the
untracked-season prompts already give to an indistinguishable pair.

AND THE ANSWER IS A DATE, NOT A SECOND EPISODE MAP. `distrakt_show_progress` has
held {episode: watched_at} since it was written, so filtering that map by a start
day IS "progress through the current pass"; a stored second pass would be a copy
of something derivable.

No network.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import unittest
from html import unescape
from zoneinfo import ZoneInfo
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

from app import clock, db
from app.distrakt import routes as distrakt_routes
from app.auth import viewer as auth_viewer
from app.distrakt import store, watch_history
from app.providers import title_search
from app.providers.base import ItemKey, Media, TitleFacts

from tests.support import RewatchPrompt, STATIC_DIR, migrated_db
from tests.distrakt.test_gating import DistraktTestCase

UTC = ZoneInfo("UTC")
KEY = ItemKey("show", "tmdb", "1396")
OTHER = ItemKey("show", "tmdb", "9999")


def _state(*, watched: dict, key=KEY, season=1, source="trakt") -> dict:
    """A watch state holding one season's plays, in the shape the cache keeps:
    {source: {episode: watched_at}}."""
    return {"shows": {str(key): {"seasons": {str(season): {source: dict(watched)}}}}}


def _logged(logs: dict, key=KEY, season=1) -> dict:
    """A watch state built from EVERY play, {source: {episode: [watched_at, ...]}},
    as load_state builds one from stored plays: each episode's latest play in
    `seasons` and all of them, oldest first, in `plays`."""
    return {"shows": {str(key): _logged_entry(logs, season)}}


def _logged_entry(logs: dict, season=1) -> dict:
    return {"seasons": {str(season): {source: {str(n): max(whens) for n, whens in eps.items()}
                                      for source, eps in logs.items()}},
            "plays": {str(season): {source: {str(n): sorted(whens) for n, whens in eps.items()}
                                    for source, eps in logs.items()}}}


class _RosterAddCase(DistraktTestCase):
    """The doubles every test that puts a season on the roster needs.

    ONE PATCH STACK RATHER THAN EIGHT NEAR-COPIES, and the reason is not tidiness.
    Five of those copies stubbed `baseline_show` to a NO-OP while handing
    `load_state` a fully populated history — so they supplied for free the exact
    thing the routes were failing to fetch, and passed against two different
    routes that asked the re-watch question before fetching anything. Both faults
    were found in a browser instead. A double that is generous in one place is a
    hole in every test that reuses it, so there is now one and it is faithful.

    FAITHFUL MEANS THE STATE IS EMPTY UNTIL THE TITLE HAS BEEN RE-READ
    (`refresh_title`): the question is asked of the history as the services hold
    it now, which the add reads before asking. `self.baselines` counts the
    re-reads, so a test can assert the read happened at all.

    BOTH ROUTES' LOOKUPS ARE PATCHED TOGETHER. Both reach `live.season_detail`
    and `live.title_facts` through arrival.describe. Patching a name the route
    under test never calls
    costs nothing, and one stack means a test moving between the two doors does
    not need a different set of doubles to say the same thing.
    """

    IDS = {"trakt": 1396, "tmdb": 1396, "slug": "breaking-bad"}
    SEASON = {"total": 13, "cadence": "Sun", "premiere": "2020-01-20",
              "finale": "2020-02-15", "started_airing": True,
              "finished_airing": True}
    OLD_RUN = {str(n): "2020-02-%02d" % (n + 1) for n in range(1, 14)}
    USER = "adder"

    # THE MONTH THESE ADDS NAME IS SEPTEMBER 2026, and every one of them was
    # written while September was the month under way: a search add to the
    # month being lived through asks about a finished season, while an add to a
    # month that has ended does not. So the clock is pinned inside it. Against
    # the real date, the whole family failed the day October began.
    TODAY = "2026-09-15"

    def setUp(self):
        super().setUp()
        clock_pin = patch.dict(os.environ, {clock.FAKE_TODAY_ENV: self.TODAY})
        clock_pin.start()
        self.addCleanup(clock_pin.stop)
        self.user_id = self.tracker_user(self.USER)
        self.sign_in_as(self.user_id)
        self.baselines = 0

    @contextmanager
    def _services(self, *, history=None, source="trakt", sources=None, logs=None,
                  detail=None):
        """`sources` names SEVERAL services at once — {name: {episode: day}} —
        for the questions that are about two of them agreeing or disagreeing.
        `history` plus `source` is the one-service shorthand for everything else.
        Both hold one play per episode, as the tracker's old record did; `logs`
        — {name: {episode: [day, ...]}} — is a history read from stored plays,
        every play of each episode, which is what runs are split from."""
        seen: dict = {"shows": {}}
        if logs is not None:
            full = {"shows": {str(KEY): _logged_entry(logs)}}
        else:
            slots = ({name: dict(eps) for name, eps in sources.items()} if sources
                     else {source: dict(history or {})})
            full = {"shows": {str(KEY): {"seasons": {"1": slots}}}}

        async def _baseline(settings, user_id, record):
            self.baselines += 1
            seen["shows"] = dict(full["shows"])
            return []

        async def _load(_user_id, _titles, **kw):
            return {"shows": dict(seen["shows"])}

        async def _sync(settings, user_id, roster, *a, **kw):
            # THE SHARED SEAM, STOOD IN FOR FAITHFULLY: the real one applies the
            # roster's floors to the state it returns, and a double that skipped
            # that would exercise a pipeline this app does not have.
            return watch_history.apply_history_floor(
                {"shows": dict(seen["shows"])},
                watch_history.history_floors(roster), UTC)

        # ONE FLAG OVERRIDDEN AND THE REST OF THE OBJECT REAL. unknown-add
        # refuses outright without a catalogue, and that refusal is not what any
        # of these tests is about; a stand-in built from scratch would have to
        # grow an attribute every time anything the month payload touches does.
        real = auth_viewer.settings_for_user

        class _WithCatalogue:
            trakt_catalogue_configured = True

            def __init__(self, inner):
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

        async def _settings(user_id):
            return _WithCatalogue(await real(user_id))

        season = dict(self.SEASON) if detail is None else dict(detail)
        with patch("app.auth.viewer.settings_for_user", _settings), \
             patch("app.distrakt.live.season_detail",
                   AsyncMock(return_value=season)), \
             patch("app.distrakt.routes._season_lookup",
                   lambda settings: AsyncMock(return_value=season)), \
             patch("app.distrakt.live.title_facts",
                   AsyncMock(return_value=TitleFacts("", "AMC"))), \
             patch("app.distrakt.watch_history.refresh_title", _baseline), \
             patch("app.distrakt.watch_history.current_state", _sync), \
             patch("app.distrakt.watch_history.load_state", _load):
            yield

    def _row(self):
        return asyncio.run(store.find_user_record(self.user_id, KEY, 1))

    def _completed(self, month="2026-09"):
        return asyncio.run(store.find_month_record(
            self.user_id, month, store.RecordKind.COMPLETED, KEY, 1))

    def _picked(self):
        """The search door NAMES a result now — the query and its place in the
        answer — and the route reads the title, the network and the ids back out
        of that search. Stood in for here because what these are about is the
        QUESTION the add asks before it writes anything."""
        return patch.object(title_search, "resolve_pick", AsyncMock(
            return_value=title_search.Pick(
                title="Breaking Bad", network="AMC", year=None, ids=dict(self.IDS),
                seasons=[], named_season=None, media=Media.SHOW)))

    def _search_add(self, *, history=None, source="trakt", sources=None, logs=None,
                    detail=None, year=2026, month=9, **extra):
        """The search door: /api/distrakt/add.

        THE MONTH RIDES IN THE ADDRESS, not in the body — which month a control
        acts on is a reference the server resolves (see routes._viewed_month), so
        a test naming one has to put it where the route reads it."""
        with self._services(history=history, source=source, sources=sources,
                            logs=logs, detail=detail), self._picked():
            return self.client.post(
                f"/api/distrakt/add?year={year}&month={month}",
                json={"q": "breaking bad", "i": 0, "season": 1, **extra})

    def _prompt_add(self, *, history=None, source="trakt", sources=None, logs=None,
                    detail=None, **extra):
        """The history door: /api/distrakt/unknown-add.

        THE ROW'S OWN FACTS COME OUT OF THE STORE now rather than out of the
        request, so the outstanding play this answers has to exist — which is
        what `lifecycle.reconcile_history` writes before the question is ever
        drawn."""
        asyncio.run(store.open_prompt(self.user_id, KEY, 1, number=1,
                                      title="Breaking Bad", ids=dict(self.IDS),
                                      watched_at="2026-09-01T00:00:00Z"))
        with self._services(history=history, source=source, sources=sources,
                            logs=logs, detail=detail):
            return self.client.post(
                "/api/distrakt/unknown-add?year=2026&month=9",
                json={"key": str(KEY), "season": 1, **extra})


class TheFloorFiltersTheHistoryTests(unittest.TestCase):
    """`apply_history_floor` — one filter over the state, before any reader is
    built, so the three that read those episode maps cannot disagree about
    whether one season is finished."""

    OLD_RUN = {"1": "2020-02-01", "2": "2020-02-08", "3": "2020-02-15"}
    NEW_RUN = {"4": "2026-09-01"}

    def test_plays_before_the_floor_stop_counting(self):
        state = _state(watched={**self.OLD_RUN, **self.NEW_RUN})
        floored = watch_history.apply_history_floor(
            state, {(str(KEY), 1): "2026-08-01"}, UTC)
        self.assertEqual(watch_history.watched_map(floored)[(str(KEY), 1)],
                         {"trakt": 1})

    def test_without_a_floor_the_whole_history_counts(self):
        state = _state(watched={**self.OLD_RUN, **self.NEW_RUN})
        self.assertEqual(watch_history.watched_map(state)[(str(KEY), 1)],
                         {"trakt": 4})

    def test_the_completion_date_moves_with_the_floor(self):
        """THE WHOLE POINT. Unfiltered, this season reads as finished in
        February 2020 and settles onto that month — which is the reported bug.
        Filtered, the only play that counts is September's."""
        state = _state(watched={**self.OLD_RUN, **self.NEW_RUN})
        self.assertEqual(
            watch_history.season_completed_map(state, ZoneInfo("UTC"))[(str(KEY), 1)], "2026-09-01")
        floored = watch_history.apply_history_floor(
            state, {(str(KEY), 1): "2026-08-01"}, UTC)
        self.assertEqual(
            watch_history.season_completed_map(floored, ZoneInfo("UTC"))[(str(KEY), 1)], "2026-09-01")

    def test_a_season_whose_every_play_predates_the_floor_reads_as_unstarted(self):
        state = _state(watched=self.OLD_RUN)
        floored = watch_history.apply_history_floor(
            state, {(str(KEY), 1): "2026-08-01"}, UTC)
        self.assertEqual(watch_history.watched_map(floored)[(str(KEY), 1)],
                         {"trakt": 0})
        self.assertNotIn((str(KEY), 1), watch_history.season_completed_map(floored, ZoneInfo("UTC")))

    def test_an_undated_play_is_kept(self):
        """"Watched, day unknown" is ordinary in both services' history. A floor
        is a claim about WHEN, so it can only act on plays that say when —
        dropping the rest would shrink a count over a fact nobody stated."""
        state = _state(watched={"1": "", "2": "2020-02-08"})
        floored = watch_history.apply_history_floor(
            state, {(str(KEY), 1): "2026-08-01"}, UTC)
        self.assertEqual(watch_history.watched_map(floored)[(str(KEY), 1)],
                         {"trakt": 1})

    def test_a_floor_touches_only_the_season_it_names(self):
        state = {"shows": {
            str(KEY): {"seasons": {"1": {"trakt": {"1": "2020-02-01"}},
                                   "2": {"trakt": {"1": "2020-03-01"}}}},
            str(OTHER): {"seasons": {"1": {"trakt": {"1": "2020-02-01"}}}},
        }}
        floored = watch_history.apply_history_floor(
            state, {(str(KEY), 1): "2026-08-01"}, UTC)
        counts = watch_history.watched_map(floored)
        self.assertEqual(counts[(str(KEY), 1)], {"trakt": 0})
        self.assertEqual(counts[(str(KEY), 2)], {"trakt": 1})
        self.assertEqual(counts[(str(OTHER), 1)], {"trakt": 1})

    def test_no_floors_is_the_state_itself(self):
        """Every account that has never answered the question is on this path,
        so it must cost nothing and change nothing."""
        state = _state(watched=self.OLD_RUN)
        self.assertIs(watch_history.apply_history_floor(state, {}, UTC), state)

    def test_it_does_not_mutate_the_state_handed_in(self):
        """The cache object is shared with whatever saved it, and a filtered
        view must never be written back as though it were the whole history."""
        state = _state(watched=self.OLD_RUN)
        watch_history.apply_history_floor(state, {(str(KEY), 1): "2026-08-01"}, UTC)
        self.assertEqual(watch_history.watched_map(state)[(str(KEY), 1)],
                         {"trakt": 3})


class TheFloorsComeFromTheRosterTests(unittest.TestCase):
    def test_a_row_that_states_one_is_read_and_one_that_does_not_is_absent(self):
        """Absent rather than dated "": "this pass starts here" and "no pass has
        been declared" are different facts and one must not read as the other."""
        floors = watch_history.history_floors([
            {"key": str(KEY), "season": 1, "history_from": "2026-08-01"},
            {"key": str(OTHER), "season": 1, "history_from": ""},
            {"key": str(OTHER), "season": 2},
        ])
        self.assertEqual(floors, {(str(KEY), 1): "2026-08-01"})

    def test_a_row_naming_no_season_is_skipped_rather_than_raised_over(self):
        self.assertEqual(watch_history.history_floors(
            [{"key": str(KEY), "history_from": "2026-08-01"}]), {})


class TheWatermarkIsStoredTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        migrated_db("rewatch-store")
        now = db.now()
        result = await db.execute(
            "INSERT INTO users (username, created_at, updated_at) VALUES ('w', ?, ?)",
            (now, now))
        self.user_id = result.lastrowid
        await store.add_user_record(self.user_id, {
            "media": "show", "match_source": "tmdb", "match_id": "1396",
            "key": str(KEY), "season": 1, "title": "Breaking Bad",
            "ids": {"tmdb": 1396}, "network": "AMC",
            "kind": str(store.RecordKind.KEEPUP),
        })

    async def asyncTearDown(self):
        db.close_thread_connection()

    async def test_a_row_starts_with_no_floor(self):
        row = await store.find_user_record(self.user_id, KEY, 1)
        self.assertEqual(row["history_from"], "")

    async def test_setting_and_clearing_it_round_trips(self):
        self.assertTrue(
            await store.set_history_from(self.user_id, KEY, 1, "2026-08-02"))
        row = await store.find_user_record(self.user_id, KEY, 1)
        self.assertEqual(row["history_from"], "2026-08-02")

        self.assertTrue(await store.set_history_from(self.user_id, KEY, 1, ""))
        row = await store.find_user_record(self.user_id, KEY, 1)
        self.assertEqual(row["history_from"], "")

    async def test_a_season_not_on_the_list_answers_false(self):
        self.assertFalse(
            await store.set_history_from(self.user_id, OTHER, 1, "2026-08-02"))

    async def test_the_floor_reaches_the_reader_through_the_stored_row(self):
        """The two halves meeting: what `set_history_from` writes is what
        `history_floors` reads back off the roster."""
        await store.set_history_from(self.user_id, KEY, 1, "2026-08-02")
        rows = await store.user_records(self.user_id)
        self.assertEqual(watch_history.history_floors(rows),
                         {(str(KEY), 1): "2026-08-02"})


class TheAddAsksBeforeItWritesAnythingTests(_RosterAddCase):
    """The route half: adding a season the viewer's history says they already
    finished writes NOTHING and asks. The answer is what performs the add.

    THE ORDER IS THE FIX, AND THESE ARE THE FAILURES THAT PROVED IT. Asking
    after the add looked equivalent — the season is on the list either way, so
    ignoring the question would leave the old behaviour — and it was not, because
    an add is followed by a recompute and the recompute settles a finished season
    onto the month its history dates it to. A season watched in a month the
    tracker HAD tracked was moved off the list before the question could be
    answered, so answering it said "that season is not on your list". One watched
    in an untracked month stayed and showed its whole episode count as this run's
    progress. Writing nothing until the answer arrives makes both unreachable.
    """

    USER = "rewatcher"

    def _post(self, **kwargs):
        return self._search_add(**kwargs)

    # -- the ordinary add, which none of this may disturb --

    def test_a_season_with_no_history_is_added_without_a_question(self):
        """Which is almost every add, so the question must not appear on one."""
        resp = self._post()
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        self.assertFalse(RewatchPrompt(resp.text).asked)
        self.assertIsNotNone(self._row(), "an ordinary add did not land")

    def test_a_partly_watched_season_is_added_without_a_question(self):
        """Somebody two episodes into a season is not re-watching it. The
        question is about a FINISHED one, and those plays already count."""
        resp = self._post(history={"1": "2026-08-30", "2": "2026-08-31"})
        self.assertFalse(RewatchPrompt(resp.text).asked)
        self.assertIsNotNone(self._row())

    def test_twelve_of_thirteen_episodes_is_not_finished(self):
        """THE DEFECT THIS CLOSES. "Finished" was read off
        `season_completed_map`, which dates the LAST episode watched and says so
        in its own docstring — it answers "when", never "whether". A season with
        one play was therefore reported as finished, so the re-watch question
        appeared on a season somebody was in the middle of and offered to
        discard their progress. The episode total has to be met first.
        """
        nearly = {str(n): "2026-08-%02d" % n for n in range(1, 13)}
        resp = self._post(history=nearly)
        self.assertFalse(RewatchPrompt(resp.text).asked)
        self.assertIsNotNone(self._row(), "a season in progress was not added")

    def test_all_thirteen_is_finished(self):
        """The boundary from the other side, so the count is a threshold rather
        than a strict inequality nobody checked."""
        whole = {str(n): "2026-08-%02d" % n for n in range(1, 14)}
        self.assertTrue(RewatchPrompt(self._post(history=whole).text).asked)

    def test_two_services_reporting_the_same_run_is_still_one_run(self):
        """PER SERVICE AND NOT SUMMED. Trakt and Simkl both listing the same
        seven episodes have each seen seven, not fourteen; summing them would
        call every co-tracked season finished at half way and ask a viewer to
        throw away a run they are in the middle of."""
        half = {str(n): "2026-08-%02d" % n for n in range(1, 8)}
        resp = self._search_add(sources={"trakt": half, "simkl": half})
        self.assertFalse(RewatchPrompt(resp.text).asked)

    def test_a_season_lookup_that_failed_asks_nothing(self):
        """No total means nothing to compare a count against, and guessing would
        ask about seasons at random. The add proceeds as an ordinary one."""
        whole = {str(n): "2026-08-%02d" % n for n in range(1, 14)}
        resp = self._search_add(history=whole, detail={})
        self.assertFalse(RewatchPrompt(resp.text).asked)
        self.assertIsNotNone(self._row())

    # -- the question --

    def test_a_finished_season_is_asked_about_and_nothing_is_written(self):
        resp = self._post(history=self.OLD_RUN)
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        asked = RewatchPrompt(resp.text)
        self.assertTrue(asked.asked, "a finished season was filed without asking")
        # The day is spelled for a reader now: the server holds it and formats
        # it, where the browser used to be handed an ISO day to format itself.
        self.assertEqual(asked.finished_on, "14 February 2020")
        self.assertEqual(asked.season, 1)
        self.assertEqual(asked.title, "Breaking Bad")
        self.assertIsNone(self._row(),
                          "the season was added before the question was answered")

    def test_the_answers_are_each_run_and_a_fresh_start_from_today(self):
        """One radio per run the history holds — its value the day the run
        began, which is the floor choosing it sets — and today's for a fresh
        start. The days are the server's: there is no date to type."""
        asked = RewatchPrompt(self._post(history=self.OLD_RUN).text)
        self.assertEqual(asked.choices, [
            ("2020-02-02", "Pass 1: 2 – 14 February 2020, E01–E13 · every episode"),
            (self.TODAY, "Start fresh from today")])

    def test_nothing_is_chosen_for_the_viewer(self):
        """Which run they are in is the one thing only the viewer knows, and a
        pre-chosen radio is a guess about recency the rule refuses to make. The
        group is required, so the browser will not send it unanswered."""
        restarted = {**self.OLD_RUN, "1": "2026-09-01", "2": "2026-09-03"}
        asked = RewatchPrompt(self._post(history=restarted).text)
        self.assertEqual(asked.preselected, [])
        self.assertTrue(asked.all_required)

    def test_no_date_is_spelled_or_filled_in_the_browser(self):
        """The question used to be a date field with presets a script filled and
        a route the field asked what its button should say. Choosing a run is a
        radio, so none of that is left — and ui.js formats no date."""
        asked = RewatchPrompt(self._post(history=self.OLD_RUN).text)
        for gone in ('type="date"', "data-fill", "hx-get", "day-label"):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, asked.html)
        self.assertEqual(self.client.get("/distrakt/fragments/day-label").status_code, 404)
        ui = (STATIC_DIR / "js" / "ui.js").read_text(encoding="utf-8")
        self.assertNotIn("toLocaleDateString(", ui)
        self.assertNotIn("new Date(", ui)

    def test_an_answer_naming_no_run_is_asked_again(self):
        """"Count everything" is a choice about whose viewing gets recorded, and
        a body that left the field out did not make it."""
        resp = self._post(history=self.OLD_RUN, decided=True)
        self.assertTrue(RewatchPrompt(resp.text).asked)
        self.assertIsNone(self._row())
        self.assertIsNone(self._completed())

    def test_asking_writes_no_month_record_either(self):
        """Not merely no roster row: nothing at all. A question is not a change."""
        self._post(history=self.OLD_RUN)
        self.assertEqual(
            asyncio.run(store.month_records(self.user_id, "2026-09")), [])

    # -- answering it --

    def test_a_title_from_the_typed_list_is_named_the_same_way_by_both_answers(self):
        """A row the typed list offered names its stored identity (`t`), not a
        query and a place in its answer. The question's two answers re-post the
        pick, and they used to re-post `q` and `i` alone — so answering about a
        typed pick named nothing, was refused as an expired search, and the
        question stayed open over a season that never arrived."""
        stored = "show:tmdb:1396"
        pick = title_search.Pick(title="Breaking Bad", network="AMC", year=None,
                                 ids=dict(self.IDS), seasons=[], named_season=None,
                                 media=Media.SHOW)

        async def _named(settings, media, named, *, cached_only):
            return pick if named.get("t") == stored else None

        def post(body):
            with self._services(history=self.OLD_RUN), \
                    patch.object(distrakt_routes, "_named_pick", _named):
                return self.client.post("/api/distrakt/add?year=2026&month=9", json=body)

        asked = post({"t": stored, "season": 1})
        prompt = RewatchPrompt(asked.text)
        self.assertTrue(prompt.asked)
        answers = [json.loads(unescape(vals)) for vals in
                   re.findall(r"hx-vals='([^']*)'", asked.text)]
        self.assertEqual(len(answers), 1, asked.text[:500])
        body, = answers
        self.assertEqual((body.get("t"), "q" in body, body["season"]), (stored, False, 1))
        first_run, _label = prompt.choices[0]
        resp = post(prompt.answer(first_run))
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        self.assertNotIn("search has expired", resp.text)
        self.assertNotIn("no longer stored", resp.text)
        self.assertIsNotNone(self._completed(), "counting everything did not add it")

    def test_a_fresh_run_lands_at_zero_on_the_month_being_looked_at(self):
        """THE REPORTED SYMPTOM, INVERTED. This came out as 13/13 on the current
        month, or vanished onto February 2020. With the floor written as part of
        the add, the previous run's plays are not this pass's progress."""
        resp = self._post(history=self.OLD_RUN, decided=True,
                          history_from="2020-02-15")
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        row = self._row()
        self.assertIsNotNone(row, "the fresh run never made it onto the list")
        self.assertEqual(row["history_from"], "2020-02-15")
        floored = watch_history.apply_history_floor(
            _state(watched=self.OLD_RUN), watch_history.history_floors([row]), UTC)
        self.assertEqual(watch_history.watched_map(floored)[(str(KEY), 1)],
                         {"trakt": 0})

    def test_counting_what_was_already_watched_writes_no_floor(self):
        """The other answer, and the floor half of it needs no mechanism: no
        floor IS counting everything."""
        resp = self._post(history=self.OLD_RUN, decided=True, history_from="")
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        row = self._row()
        self.assertTrue(row is None or row["history_from"] == "")

    def test_counting_everything_files_the_season_as_completed_here(self):
        """AND THE OTHER HALF, WHICH THE AUTHOR DECIDED AFTER BROWSER-TESTING IT.
        "Count everything I have watched" about a season every episode of which
        has been seen means the season is FINISHED, so it belongs in Completed on
        the month being looked at.

        WHAT IT USED TO DO INSTEAD, and why that was not obviously wrong: the add
        wrote a roster row, and the recompute then asked `finish_if_done` to
        settle it — which refuses a month the tracker never tracked, because it
        is normally reached from an ordinary read and settling there would
        conjure a 2020 month out of merely looking at 2026. So the season stayed
        on the list at 13/13, in Cleanup, with no way to ever leave.
        """
        resp = self._post(history=self.OLD_RUN, decided=True, history_from="")
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        done = asyncio.run(store.find_month_record(
            self.user_id, "2026-09", store.RecordKind.COMPLETED, KEY, 1))
        self.assertIsNotNone(done, "a finished season was not filed as completed")
        self.assertEqual((done["watched"], done["total"]), (13, 13))

    def test_the_completed_record_lands_on_the_month_being_looked_at(self):
        """NOT THE MONTH THE HISTORY NAMES. The plays are February 2020's; the
        viewer is standing on September 2026 and said to add it there."""
        self._post(history=self.OLD_RUN, decided=True, history_from="")
        self.assertIsNone(
            asyncio.run(store.find_month_record(
                self.user_id, "2020-02", store.RecordKind.COMPLETED, KEY, 1)),
            "the add invented a month out of the watch history")

    def test_a_completed_season_is_not_also_on_the_list(self):
        """Both would show it twice, and leave the roster row for the live pass
        to settle all over again."""
        self._post(history=self.OLD_RUN, decided=True, history_from="")
        self.assertIsNone(self._row())

    def test_a_declared_fresh_run_is_not_filed_as_completed(self):
        """The floor is the other answer and it must still reach the list: a
        re-watch is a season at zero, not a finished one."""
        self._post(history=self.OLD_RUN, decided=True, history_from="2020-02-15")
        self.assertIsNotNone(self._row(), "the fresh run never made the list")
        self.assertIsNone(asyncio.run(store.find_month_record(
            self.user_id, "2026-09", store.RecordKind.COMPLETED, KEY, 1)))

    def test_a_part_watched_season_answering_the_same_way_is_not_completed(self):
        """The completed filing is guarded by the history and not by the body.
        Twelve of thirteen with `decided` set is an ordinary add, whatever the
        request claims."""
        partial = {str(n): "2020-02-%02d" % (n + 1) for n in range(1, 13)}
        self._post(history=partial, decided=True, history_from="")
        self.assertIsNone(asyncio.run(store.find_month_record(
            self.user_id, "2026-09", store.RecordKind.COMPLETED, KEY, 1)))
        self.assertIsNotNone(self._row(), "an unfinished season left the list")

    def test_a_viewer_chosen_day_is_honoured_over_the_offered_one(self):
        """WHY THE DAY IS EDITABLE. Somebody who watched two episodes last week
        and then added the season wants those counted: they are part of THIS
        pass, and only the viewer knows where it began."""
        recent = {**self.OLD_RUN, "1": "2026-08-25", "2": "2026-08-26"}
        resp = self._post(history=recent, decided=True, history_from="2026-08-20")
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        row = self._row()
        self.assertEqual(row["history_from"], "2026-08-20")
        floored = watch_history.apply_history_floor(
            _state(watched=recent), watch_history.history_floors([row]), UTC)
        self.assertEqual(watch_history.watched_map(floored)[(str(KEY), 1)],
                         {"trakt": 2}, "the two recent plays did not count")

    def test_an_unreadable_day_counts_everything_rather_than_guessing(self):
        """A date this cannot read is a date nobody meant. Falling back to "no
        floor" counts everything, which is the answer that changes nothing and
        is therefore the safe one to be wrong about."""
        resp = self._post(history=self.OLD_RUN, decided=True,
                          history_from="last February")
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        row = self._row()
        self.assertTrue(row is None or row["history_from"] == "")

    def test_a_second_add_does_not_ask_again_once_a_run_is_declared(self):
        """The floor is honoured when the question is asked, so a season
        somebody already declared a fresh run on is not interrogated about the
        run they are in the middle of."""
        self._post(history=self.OLD_RUN, decided=True, history_from="2020-02-15")
        again = self._post(history=self.OLD_RUN)
        self.assertFalse(RewatchPrompt(again.text).asked)

    def test_a_settled_month_record_is_left_where_it_is(self):
        """A re-watch is a SECOND thing, not a move. The old viewing keeps the
        month it settled on and the current run exists beside it — the add writes
        a roster row and touches no month record."""
        month = "2026-02"
        asyncio.run(store.add_month_record(self.user_id, month, {
            "media": "show", "match_source": "tmdb", "match_id": "1396",
            "key": str(KEY), "season": 1, "title": "Breaking Bad",
            "ids": {"tmdb": 1396}, "network": "AMC",
            "kind": str(store.RecordKind.COMPLETED),
        }))
        self._post(history=self.OLD_RUN, decided=True, history_from="2020-02-15")
        kept = asyncio.run(store.find_month_record(
            self.user_id, month, store.RecordKind.COMPLETED, KEY, 1))
        self.assertIsNotNone(kept, "adding a re-watch removed the settled record")


class TheHistoryIsFetchedBeforeTheQuestionTests(_RosterAddCase):
    """A title being added for the FIRST time has no stored watch history, and
    the question is asked of stored watch history.

    THE FAULT THIS HOLDS SHUT, found by the author browser-testing against a copy
    of their real database. Adding a season finished years ago went straight onto
    the list without asking. Removing it and adding it AGAIN asked properly — so
    the feature appeared to work whenever it was tested twice, which is how
    testing goes. The first add had baselined the title on its way past, and the
    second add was reading what the first one fetched.

    WHICH IS THE ONLY ADD THE FEATURE HAS. A season you finished years ago is by
    definition not on your list, so every add of one is a first add; the question
    could not see the single case it exists for.

    A DOUBLE THAT PATCHED THE TITLE'S RE-READ TO A NO-OP AND HANDED `load_state`
    A FULLY POPULATED STATE could not catch this: it supplied for free the exact
    thing the route had failed to read. The double here is the honest one: the
    state is EMPTY until `refresh_title` has been called.
    """

    USER = "first-adder"

    def _post(self, **extra):
        resp = self._search_add(history=self.OLD_RUN, **extra)
        return resp, self.baselines

    def test_a_first_add_of_a_finished_season_still_asks(self):
        resp, _calls = self._post()
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        self.assertTrue(RewatchPrompt(resp.text).asked,
                        "the first add of a finished season did not ask")

    def test_it_writes_nothing_while_it_asks(self):
        """The rule the reordering must not break: the history fetch is allowed
        to happen before the question, the ROSTER ROW is not."""
        self._post()
        self.assertIsNone(
            asyncio.run(store.find_user_record(self.user_id, KEY, 1)),
            "asking the question put the season on the list anyway")

    def test_the_history_is_fetched_once_and_not_twice(self):
        """It used to run after the add. Moving it must not leave both."""
        _resp, calls = self._post()
        self.assertEqual(calls, 1)

    def test_the_answer_still_performs_the_add(self):
        resp, _calls = self._post(decided=True, history_from="2026-09-01")
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        self.assertFalse(RewatchPrompt(resp.text).asked)
        row = asyncio.run(store.find_user_record(self.user_id, KEY, 1))
        self.assertIsNotNone(row, "the answered add did not land")
        self.assertEqual(row["history_from"], "2026-09-01")


class TheQuestionDoesNotDependOnWhichServiceSawItTests(_RosterAddCase):
    """A season finished according to SIMKL is asked about exactly as one
    finished according to Trakt.

    WHY THIS IS ASKED SEPARATELY. Only Trakt keeps a play LOG. Measured against
    the author's own account, Simkl returned 19,056 episode rows with not one
    repeated (title, season, episode), because /sync/all-items is a library
    snapshot carrying one date per episode. So the restart DETAIL — "you have
    watched three episodes since" — is something only Trakt's history can
    support.

    THAT MUST NOT LEAK INTO WHETHER THE QUESTION IS ASKED AT ALL, and it is the
    obvious way for this to go wrong. Deciding to re-watch a season BEFORE
    starting it is the common case and there is no repeated play in it: every
    episode has been seen, and that is the whole of the condition. A Simkl-only
    account gets the question in its plainer form, never a silent add.
    """

    USER = "simkl-only"
    RUN = _RosterAddCase.OLD_RUN

    def _post(self, *, source, history, **extra):
        return self._search_add(history=history, source=source, **extra)

    def test_a_season_simkl_says_is_finished_is_asked_about(self):
        asked = RewatchPrompt(self._post(source="simkl", history=self.RUN).text)
        self.assertTrue(asked.asked,
                        "a Simkl-only account was not asked about a finished season")
        self.assertEqual(asked.finished_on, "14 February 2020")

    def test_its_run_is_labelled_as_library_dates(self):
        """A library holds one date per episode, when it was marked, so the run
        it shows is said to be read from library dates — as the panel's list of
        plays labels such a date."""
        asked = RewatchPrompt(self._post(source="simkl", history=self.RUN).text)
        (first, label), fresh = asked.choices
        self.assertEqual(first, "2020-02-02")
        self.assertIn("Simkl library dates", label)
        self.assertEqual(fresh, (self.TODAY, "Start fresh from today"))

    def test_answering_it_completes_the_season_the_same_way(self):
        self._post(source="simkl", history=self.RUN, decided=True, history_from="")
        done = asyncio.run(store.find_month_record(
            self.user_id, "2026-09", store.RecordKind.COMPLETED, KEY, 1))
        self.assertIsNotNone(done, "the Simkl answer did not file the season")

    def test_a_season_watched_exactly_once_through_is_still_offered(self):
        """THE COMMON CASE, AND IT HAS NO REPEATED PLAY IN IT. Deciding to
        re-watch something happens BEFORE the second pass exists, so a rule
        wanting evidence of one would refuse the question precisely when it is
        most wanted."""
        for source in ("trakt", "simkl"):
            with self.subTest(source=source):
                self.assertTrue(
                    RewatchPrompt(self._post(source=source, history=self.RUN).text).asked)


class TheAnswerNamesTheRowItWroteTests(_RosterAddCase):
    """`highlight` on the response — which row the page should scroll to and mark.

    THE SERVER NAMES IT because the caller posts ids and a season number, and
    which row that becomes is decided by `resolve_key`'s rule about which of a
    title's ids wins. A page working it out from the payload would be a second
    copy of that rule written in another language.
    """

    USER = "pointer"
    # A season still airing, so an ordinary add lands on the list rather than
    # being asked about.
    SEASON = {"total": 13, "cadence": "Sun", "premiere": "2026-09-02",
              "finale": "2026-11-15", "started_airing": True,
              "finished_airing": False}

    def _add(self, **extra):
        return self._search_add(**extra)

    def _named(self, **extra):
        """Which row the answer pointed at, recorded as the route names it.

        THE MARK IS MARKUP NOW — the row the add wrote is drawn with
        `.row-marked` and htmx's own `show:` swap modifier scrolls to it — so
        what used to be a `highlight` object the browser matched a row against
        is a class on that row. Recorded at the naming rather than read out of
        the markup because the two are different questions: this asks what the
        route named, and whether the month happens to DRAW that row is the
        month's business (see `_point_at`, which says the name is advisory).
        """
        named = []
        real = distrakt_routes._point_at

        def record(payload, key, season):
            named.append({"key": str(key), "season": season})
            return real(payload, key, season)

        with patch.object(distrakt_routes, "_point_at", record):
            self._add(**extra)
        return named

    def test_an_add_names_the_season_it_wrote(self):
        self.assertEqual(self._named(), [{"key": str(KEY), "season": 1}])

    def test_the_marked_row_is_the_one_that_was_actually_written(self):
        """The point of it: a mark on the wrong row scrolls the reader somewhere
        else, and a mark on none scrolls nowhere. Asked of the payload the month
        is drawn from and then checked against the STORE, because the two answer
        different questions — what this month draws, and what was written."""
        named, = self._named()
        row = asyncio.run(store.find_user_record(
            self.user_id, ItemKey(*str(named["key"]).split(":")), named["season"]))
        self.assertIsNotNone(row, "the mark named a row nothing wrote")

    def test_a_question_names_nothing_because_it_wrote_nothing(self):
        """A `needs_decision` response has no row to point at, and pointing at
        one would scroll the reader away from the question being asked."""
        named = self._named(history=self.OLD_RUN,
                            detail={**self.SEASON, "finished_airing": True})
        self.assertEqual(named, [])


class SayingYesToAnUnplacedPlayAsksTooTests(_RosterAddCase):
    """`/api/distrakt/unknown-add` — the OTHER door onto the roster, and it now
    asks the same question the search door does.

    WHY IT MATTERS MORE HERE, NOT LESS. That row exists because a play arrived
    that nothing could place, and for a season already watched right through
    that is exactly what beginning it again looks like. Saying yes used to add it
    silently at its full episode count — so a re-watch reached the list already
    finished, which is the precise failure the question was written to prevent,
    arrived at by the door nobody had checked.

    ONE IMPLEMENTATION, ASKED TWICE. Both routes go through
    `_rewatch_question`; a second copy would drift on which answer counts as
    "count everything", and that is a question about whose viewing gets recorded.
    """

    USER = "unplaced"

    def _post(self, **kwargs):
        return self._prompt_add(**kwargs)

    def test_the_history_is_fetched_before_the_question_here_too(self):
        """THE FAULT THIS HOLDS SHUT, found by the author in a browser after the
        search route had already been fixed for it. This route never baselined at
        all, so the question was asked of an empty watch state, found nothing
        finished, and said yes silently — the season then came back 18/18 in
        Completed because the month recompute baselined it a moment later. A
        second attempt worked, which is the signature of this bug: the first
        attempt is what fetches the history the second one reads.

        THE FETCH NOW LIVES INSIDE `_rewatch_question`, so the order cannot be
        got wrong by a caller that forgets it."""
        self._post(history=self.OLD_RUN)
        self.assertEqual(self.baselines, 1,
                         "the question was asked without fetching the history")

    def test_a_finished_season_is_asked_about_rather_than_added(self):
        resp = self._post(history=self.OLD_RUN)
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        self.assertTrue(RewatchPrompt(resp.text).asked,
                        "saying yes to an unplaced play added a finished season silently")

    def test_it_writes_nothing_while_it_asks(self):
        self._post(history=self.OLD_RUN)
        self.assertIsNone(self._row(), "the question put the season on the list anyway")

    def test_an_ordinary_unplaced_play_is_still_added_without_a_question(self):
        """Which is what this row is for almost every time it appears."""
        resp = self._post(history={"1": "2026-09-01"})
        self.assertFalse(RewatchPrompt(resp.text).asked)
        self.assertIsNotNone(self._row(), "an ordinary yes did not add the season")

    def test_answering_with_a_floor_adds_it_at_zero(self):
        self._post(history=self.OLD_RUN, decided=True, history_from="2026-09-01")
        row = self._row()
        self.assertIsNotNone(row, "the answered add did not land")
        self.assertEqual(row["history_from"], "2026-09-01")

    def test_answering_count_everything_files_it_as_completed_here(self):
        self._post(history=self.OLD_RUN, decided=True, history_from="")
        done = asyncio.run(store.find_month_record(
            self.user_id, "2026-09", store.RecordKind.COMPLETED, KEY, 1))
        self.assertIsNotNone(done, "the finished season was not filed")
        self.assertEqual((done["watched"], done["total"]), (13, 13))
        self.assertIsNone(self._row(), "it was filed as completed AND left on the list")

    def test_the_answer_names_the_row_it_wrote(self):
        named = []
        real = distrakt_routes._point_at

        def record(payload, key, season):
            named.append({"key": str(key), "season": season})
            return real(payload, key, season)

        with patch.object(distrakt_routes, "_point_at", record):
            self._post(history={"1": "2026-09-01"})
        self.assertEqual(named, [{"key": str(KEY), "season": 1}])


class TheLogIsSplitIntoPassesTests(unittest.TestCase):
    """`watch_history.passes` — the runs a viewer has made through one season.

    A PASS ENDS WHERE A PLAY GOES BACK ONTO AN EPISODE THE PASS ALREADY HOLDS.
    That is a fact about the log, not a threshold on a gap: no definition of
    "recent" separates a hiatus from a restart for everybody, which is why the
    viewer is shown the runs and chooses.
    """

    def _passes(self, logs, tz=UTC):
        return watch_history.passes(_logged(logs), KEY, 1, tz)

    def _shape(self, runs):
        return [(run.first, run.last, run.episodes) for run in runs]

    def test_the_ghosts_case_is_two_runs_and_neither_is_guessed_away(self):
        """THE OWNER'S OWN COUNTEREXAMPLE to every recency rule: the season
        watched right through as it aired in 2020, then episodes one to three
        again a month later. In 2026 they want a fresh run. Both runs are
        listed as they are; the viewer, not a threshold, says which is theirs."""
        log = {str(n): ["2020-03-%02d" % n] for n in range(1, 11)}
        for n in (1, 2, 3):
            log[str(n)].append("2020-04-%02d" % n)
        self.assertEqual(self._shape(self._passes({"trakt": log})), [
            ("2020-03-01", "2020-03-10", tuple(range(1, 11))),
            ("2020-04-01", "2020-04-03", (1, 2, 3))])

    def test_out_of_order_viewing_is_one_pass(self):
        """E1, E3, E2 played nothing twice. The order test split it — 72 of the
        327 seasons it flagged on one viewer's log were exactly this."""
        log = {"1": ["2026-01-01"], "3": ["2026-01-02"], "2": ["2026-01-03"],
               "4": ["2026-01-04"]}
        self.assertEqual(self._shape(self._passes({"trakt": log})),
                         [("2026-01-01", "2026-01-04", (1, 2, 3, 4))])

    def test_three_passes(self):
        log = {str(n): ["2019-05-%02d" % n, "2022-06-%02d" % n] for n in range(1, 5)}
        log["1"].append("2025-07-01")
        log["2"].append("2025-07-02")
        self.assertEqual(self._shape(self._passes({"trakt": log})), [
            ("2019-05-01", "2019-05-04", (1, 2, 3, 4)),
            ("2022-06-01", "2022-06-04", (1, 2, 3, 4)),
            ("2025-07-01", "2025-07-02", (1, 2))])

    def test_a_single_replayed_episode_is_a_pass_of_its_own(self):
        """A finale watched again straight after is still a second viewing of
        something this run already played — the order test, which only saw a
        LOWER episode coming later, could never see it."""
        log = {str(n): ["2024-03-%02d" % n] for n in range(1, 9)}
        log["8"].append("2024-11-30")
        self.assertEqual(self._shape(self._passes({"trakt": log})), [
            ("2024-03-01", "2024-03-08", tuple(range(1, 9))),
            ("2024-11-30", "2024-11-30", (8,))])

    def test_a_replay_in_the_middle_of_a_run_folds_into_it(self):
        """THE OWNER'S RULE, 2026-11-18, on Anna Pigeon S1's shape: episodes
        replayed days later on the way through the season are one viewing, not
        three runs — neither piece the replays cut is whole."""
        log = {str(n): ["2026-08-%02d" % (2 * n)] for n in range(1, 10)}
        log["4"].append("2026-08-09")
        log["7"].append("2026-08-17")
        self.assertEqual(self._shape(self._passes({"trakt": log})),
                         [("2026-08-02", "2026-08-18", tuple(range(1, 10)))])

    def test_a_restart_that_finishes_stands_beside_the_run_it_abandoned(self):
        log = {str(n): ["2024-01-%02d" % n] for n in range(1, 4)}
        for n in range(1, 7):
            log.setdefault(str(n), []).append("2024-05-%02d" % n)
        self.assertEqual(self._shape(self._passes({"trakt": log})), [
            ("2024-01-01", "2024-01-03", (1, 2, 3)),
            ("2024-05-01", "2024-05-06", tuple(range(1, 7)))])

    def test_an_abandoned_rewatch_between_two_whole_runs_is_its_own(self):
        log = {str(n): ["2019-05-%02d" % n, "2023-06-%02d" % n] for n in range(1, 5)}
        log["1"].insert(1, "2021-01-01")
        log["2"].insert(1, "2021-01-02")
        self.assertEqual(self._shape(self._passes({"trakt": log})), [
            ("2019-05-01", "2019-05-04", (1, 2, 3, 4)),
            ("2021-01-01", "2021-01-02", (1, 2)),
            ("2023-06-01", "2023-06-04", (1, 2, 3, 4))])

    def test_one_viewing_logged_twice_is_one_pass(self):
        """MEASURED: of the places one viewer's log went back onto an episode its
        run held, half came within an hour of that episode's play before —
        mostly a scrobble and then a "watched" mark of the same evening."""
        log = {"1": ["2025-02-01T20:00:00.000Z", "2025-02-01T20:40:00.000Z"],
               "2": ["2025-02-02T20:00:00.000Z", "2025-02-02T21:00:00.000Z"]}
        self.assertEqual(self._shape(self._passes({"trakt": log})),
                         [("2025-02-01", "2025-02-02", (1, 2))])

    def test_a_repeat_past_the_hour_is_a_run_of_its_own(self):
        log = {"1": ["2025-02-01T20:00:00.000Z", "2025-02-01T21:00:01.000Z"]}
        self.assertEqual(len(self._passes({"trakt": log})), 2)

    def test_a_season_marked_at_one_instant_is_one_pass(self):
        """A service's bulk "watched on this day" add stamps a whole season with
        one time; taken in episode order, it is one run."""
        log = {str(n): ["2023-02-02T10:00:00.000Z"] for n in range(10, 0, -1)}
        self.assertEqual(len(self._passes({"trakt": log})), 1)

    def test_an_undated_play_is_in_no_pass(self):
        log = {"1": [""], "2": ["2026-02-02"], "3": ["2026-02-03"]}
        self.assertEqual(self._shape(self._passes({"trakt": log})),
                         [("2026-02-02", "2026-02-03", (2, 3))])

    def test_nothing_dated_is_no_pass_at_all(self):
        self.assertEqual(self._passes({"trakt": {"1": [""], "2": [""]}}), [])

    def test_every_day_is_the_viewers(self):
        """Every day shown or set is the viewer's: an evening in New York is
        the day it was there, not the next day in UTC."""
        log = {"1": ["2026-03-02T01:30:00.000Z"], "2": ["2026-03-03T01:30:00.000Z"]}
        run, = self._passes({"trakt": log}, ZoneInfo("America/New_York"))
        self.assertEqual((run.first, run.last), ("2026-03-01", "2026-03-02"))

    def test_each_source_is_split_on_its_own_and_the_latest_run_shows(self):
        """Interleaving two services' plays would invent an order neither
        reported. The source whose latest run began latest is the one shown."""
        trakt = {str(n): ["2021-01-%02d" % n] for n in range(1, 5)}
        trakt["1"].append("2026-02-01")
        local = {str(n): ["2021-01-%02d" % n] for n in range(1, 5)}
        with patch.object(watch_history, "play_logs", lambda: frozenset({"trakt", "local"})):
            runs = watch_history.passes(_logged({"local": local, "trakt": trakt}), KEY, 1, UTC)
        self.assertEqual({run.source for run in runs}, {"trakt"})
        self.assertEqual(len(runs), 2)

    def test_a_log_is_preferred_to_a_library(self):
        """A season any log-keeping source dated is split by the log alone."""
        trakt = {str(n): ["2021-01-%02d" % n] for n in range(1, 4)}
        simkl = {"3": ["2026-01-01"], "1": ["2026-01-02"], "2": ["2026-01-03"]}
        runs = watch_history.passes(_logged({"simkl": simkl, "trakt": trakt}), KEY, 1, UTC)
        self.assertEqual([(run.source, run.library) for run in runs], [("trakt", False)])

    def test_a_simkl_only_title_keeps_the_order_test(self):
        """THE LIMIT, HELD. A library keeps one date per episode, so a re-watch
        has overwritten the run it repeated: the last drop in episode order is
        where the current run began, and that is all it can say."""
        simkl = {**{str(n): ["2021-06-%02d" % n] for n in range(4, 9)},
                 "1": ["2026-01-01"], "2": ["2026-01-02"]}
        runs = watch_history.passes(_logged({"simkl": simkl}), KEY, 1, UTC)
        self.assertEqual(self._shape(runs), [("2021-06-04", "2021-06-08", (4, 5, 6, 7, 8)),
                                              ("2026-01-01", "2026-01-02", (1, 2))])
        self.assertTrue(all(run.library for run in runs))

    def test_the_old_record_is_read_by_the_order_test_too(self):
        """A source still read from the tracker's old record has one play per
        episode and no log, whatever source it is."""
        state = _state(watched={**{str(n): "2021-06-%02d" % n for n in range(4, 9)},
                                "1": "2026-01-01"})
        runs = watch_history.passes(state, KEY, 1, UTC)
        self.assertEqual([run.first for run in runs], ["2021-06-04", "2026-01-01"])
        self.assertFalse(any(run.library for run in runs))

    def test_out_of_order_viewing_still_splits_where_there_is_no_log(self):
        """The price of the order test, written down: with no log it cannot tell
        out-of-order viewing from a restart."""
        simkl = {"1": ["2026-01-01"], "3": ["2026-01-02"], "2": ["2026-01-03"]}
        self.assertEqual(len(watch_history.passes(_logged({"simkl": simkl}), KEY, 1, UTC)), 2)


class TheFinishDayIsWhenTheSeasonBecameWholeTests(unittest.TestCase):
    """`watch_history.became_whole` — the latest of the episodes' first plays —
    through `season_completed_map` (which month a season is recorded on) and
    `season_dates_by_source` (each service's day beside it)."""

    def _finished(self, logs, floors=None):
        state = watch_history.apply_history_floor(_logged(logs), floors or {}, UTC)
        return (watch_history.season_completed_map(state, UTC).get((str(KEY), 1)),
                watch_history.season_dates_by_source(state, UTC).get((str(KEY), 1)))

    def test_a_replayed_finale_does_not_move_the_finish_day(self):
        """266 of one viewer's 1,941 seasons had their finale played again after
        the season became whole, and were dated by the replay."""
        log = {str(n): ["2024-03-%02d" % n] for n in range(1, 9)}
        log["8"].append("2024-11-30")
        self.assertEqual(self._finished({"trakt": log}), ("2024-03-08", {"trakt": "2024-03-08"}))

    def test_an_episode_filled_in_after_the_finale_finishes_it(self):
        """A finale watched before an episode it skipped is not the end of the
        season; the episode filled in later is (Animal Control S04's shape)."""
        log = {"1": ["2026-04-01"], "2": ["2026-04-28"], "3": ["2026-04-23"]}
        self.assertEqual(self._finished({"trakt": log})[0], "2026-04-28")

    def test_a_chosen_pass_is_finished_inside_itself(self):
        """With the floor at the second run, the day it became whole is that
        run's, whatever the first one did."""
        log = {str(n): ["2020-01-%02d" % n, "2025-05-%02d" % n] for n in range(1, 5)}
        self.assertEqual(self._finished({"trakt": log}, {(str(KEY), 1): "2025-05-01"})[0],
                         "2025-05-04")
        self.assertEqual(self._finished({"trakt": log})[0], "2020-01-04")

    def test_a_log_decides_and_a_library_fills_only_what_it_never_dated(self):
        """A library's one date per episode is when it was marked — measured, a
        third of Simkl's dates are more than a day from every Trakt play — so a
        log's first plays decide, and a library's date stands in only for an
        episode no log dated. Each service's own day is its own record's."""
        trakt = {"1": ["2026-01-01"], "2": ["2026-01-09"]}
        simkl = {"1": ["2026-01-05"], "2": ["2026-01-02"], "3": ["2026-01-20"]}
        self.assertEqual(self._finished({"trakt": trakt, "simkl": simkl}),
                         ("2026-01-20", {"trakt": "2026-01-09", "simkl": "2026-01-20"}))
        del simkl["3"]
        self.assertEqual(self._finished({"trakt": trakt, "simkl": simkl}),
                         ("2026-01-09", {"trakt": "2026-01-09", "simkl": "2026-01-02"}))

    def test_with_no_log_the_finale_decides(self):
        """THE LIMIT, HELD. One date per episode is its latest, so "the latest
        first play" read from it would be the latest play of any episode — the
        rule that moved a February finish to July. The finale's day is what such
        a record can say."""
        simkl = {"3": ["2026-01-30"], "4": ["2026-07-05"], "5": ["2026-02-02"]}
        self.assertEqual(self._finished({"simkl": simkl}),
                         ("2026-02-02", {"simkl": "2026-02-02"}))


def _ghosts() -> dict:
    """The Ghosts shape: the whole season early in 2020, then E1-E3 again."""
    log = {str(n): ["2020-02-%02d" % (n + 1)] for n in range(1, 14)}
    for n in (1, 2, 3):
        log[str(n)].append("2020-04-%02d" % n)
    return {"trakt": log}


class ChoosingARunSetsTheFloorTests(_RosterAddCase):
    """The answer half: the radio chosen IS the floor written."""

    USER = "chooser"
    GHOSTS = _ghosts()

    def test_every_run_is_offered(self):
        asked = RewatchPrompt(self._search_add(logs=self.GHOSTS).text)
        self.assertEqual(asked.choices, [
            ("2020-02-02", "Pass 1: 2 – 14 February 2020, E01–E13 · every episode"),
            ("2020-04-01", "Pass 2: 1 – 3 April 2020, E01–E03"),
            (self.TODAY, "Start fresh from today")])
        self.assertEqual(asked.finished_on, "14 February 2020")

    def test_the_chosen_run_sets_history_from(self):
        asked = RewatchPrompt(self._search_add(logs=self.GHOSTS).text)
        self._search_add(logs=self.GHOSTS, **asked.answer("2020-04-01"))
        row = self._row()
        self.assertIsNotNone(row, "the run in progress never made the list")
        self.assertEqual(row["history_from"], "2020-04-01")
        self.assertIsNone(self._completed())

    def test_starting_fresh_sets_today(self):
        """The Ghosts answer: a fresh run, at zero."""
        asked = RewatchPrompt(self._search_add(logs=self.GHOSTS).text)
        self._search_add(logs=self.GHOSTS, **asked.answer(self.TODAY))
        self.assertEqual(self._row()["history_from"], self.TODAY)

    def test_choosing_the_first_run_counts_everything_and_finishes_it(self):
        """A run holding every episode finishes the season: it is filed as
        completed on the month being looked at, and nothing is left on the list."""
        asked = RewatchPrompt(self._search_add(logs=self.GHOSTS).text)
        self._search_add(logs=self.GHOSTS, **asked.answer("2020-02-02"))
        done = self._completed()
        self.assertIsNotNone(done, "a run with every episode was not filed as finished")
        self.assertEqual((done["watched"], done["total"]), (13, 13))
        self.assertIsNone(self._row())

    def test_a_later_run_watched_right_through_finishes_it_too(self):
        logs = {"trakt": {str(n): ["2019-01-%02d" % n, "2023-08-%02d" % n]
                          for n in range(1, 14)}}
        asked = RewatchPrompt(self._search_add(logs=logs).text)
        self.assertEqual([value for value, _ in asked.choices],
                         ["2019-01-01", "2023-08-01", self.TODAY])
        self._search_add(logs=logs, **asked.answer("2023-08-01"))
        self.assertIsNotNone(self._completed())
        self.assertIsNone(self._row())

    def test_the_history_door_takes_the_same_answer(self):
        asked = RewatchPrompt(self._prompt_add(logs=self.GHOSTS).text)
        self.assertTrue(asked.asked)
        self._prompt_add(logs=self.GHOSTS, **asked.answer("2020-04-01"))
        self.assertEqual(self._row()["history_from"], "2020-04-01")


class AddingToAMonthThatIsOverDoesNotAskTests(_RosterAddCase):
    """NAMING A PAST MONTH IS THE ANSWER TO THE QUESTION.

    Everything above this is about the month under way, where "the history says
    this season is finished" genuinely has two readings and only the viewer can
    say which. Standing on a month that has ENDED removes the ambiguity: there is
    no current run to begin on a month that is over, so the add files the
    completion on the month that was named and asks nothing.

    The month is EXISTING-BUT-OPEN in these, which is the state the old rule got
    wrong. It keyed on whether the month had been frozen, which a past month that
    the rollover never reached has not been — so August in an account that was
    offline through it ran the whole re-watch flow and could be handed a fresh run
    at zero on a month nothing will ever advance.
    """

    PAST = "2026-08"

    def setUp(self):
        super().setUp()
        # Tracked but never frozen. A month with no row at all is a different
        # refusal (is_backfill_blocked) with its own tests.
        asyncio.run(store.save_month(self.user_id, store.new_month_doc(self.PAST)))

    def _add_to_past(self, **extra):
        return self._search_add(history=dict(self.OLD_RUN),
                                year=2026, month=8, **extra)

    def test_a_finished_season_added_to_a_past_month_is_not_questioned(self):
        """Asked of the MARKUP, because this page answers with the month drawn:
        the question is a dialog and its absence is what "not questioned" is."""
        resp = self._add_to_past()
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertFalse(RewatchPrompt(resp.text).asked)

    def test_it_lands_as_a_completion_on_the_month_that_was_named(self):
        self._add_to_past()
        record = self._completed(self.PAST)
        self.assertIsNotNone(record, "nothing was filed on the month")
        self.assertEqual((record["watched"], record["total"]), (13, 13))
        # Not on the viewer's list as well: a finished season is not something
        # anybody is part-way through, and both would draw it twice.
        self.assertIsNone(self._row())

    def test_the_month_ends_up_closed_like_every_other_past_month(self):
        """So it renders and imports from its own rows, with no provider calls."""
        self._add_to_past()
        doc = asyncio.run(store.load_month(self.user_id, self.PAST))
        self.assertTrue(doc["closed"])

    def test_a_season_no_source_can_size_is_refused_rather_than_filed_at_zero(self):
        """A settled record's counts are never recomputed, so a wrong one is
        wrong for ever — it would render as a part-watched season on a month
        nothing revisits and reach the ranker import as a wrong episode count."""
        resp = self._search_add(history=dict(self.OLD_RUN), detail={"total": 0},
                                year=2026, month=8)
        # 200 with the sentence swapped in, like every refusal on this page: a
        # non-200 is never swapped, so a status code would be a button that
        # silently did nothing.
        self.assertEqual(resp.status_code, 200)
        self.assertIn("cannot be recorded as finished", resp.text)
        self.assertIsNone(self._completed(self.PAST))

    def test_the_month_under_way_is_still_asked_about(self):
        """The boundary, pinned from this side too: the same add, the same
        history, one month later, still raises the question."""
        resp = self._search_add(history=dict(self.OLD_RUN))
        self.assertTrue(RewatchPrompt(resp.text).asked)
