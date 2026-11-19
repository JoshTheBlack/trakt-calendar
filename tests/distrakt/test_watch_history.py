"""app/distrakt/watch_history.py — the tracker's reading of a viewer's stored plays.

WHAT HOLDS:
  - the pure readers (counts, finish days, films in a month) over the state;
  - the load reads a source from its plays once its first read has finished, and
    from the tracker's old record until then; the app's own plays, which no pass
    reads, always from its plays;
  - a source that has read a whole history speaks about a title it holds a play
    of — every season asked about gets its slot — and a log-keeping one about a
    title its own id names too; a library-date source does not speak about a title
    it holds nothing of;
  - a play filed under another title by shared id reaches the tracked title that
    holds its source's own id;
  - an episode watched before its service says it aired is watched (nothing in
    the history bounds a play by an air date);
  - the fresh plays come keyed as the tracker files them, earliest first, and a
    play still waiting for its title's season is not acted on;
  - a film added by hand is the app's own play; taking a film off an open month
    hides the plays up to then and deletes none, and a later play in the month
    shows it again;
  - `load_state` will not read without being told which titles.

No network: plays are stored through the store's own writer.
"""
from __future__ import annotations

import inspect
import unittest
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app import db, providers
from app.distrakt import marks, watch_history as wh
from app.providers.base import parse_item_key
from tests.support import (mark_swept, migrated_db, store_film_play, store_watches)

UTC = ZoneInfo("UTC")


def SHOW(tid) -> str:
    return f"show:tmdb:{tid}"


def MOVIE(tid) -> str:
    return f"movie:tmdb:{tid}"


def _show(tid, seasons) -> dict:
    return {"ids": {"trakt": tid}, "seasons": seasons}


async def _make_user(username: str) -> int:
    now = db.now()
    result = await db.execute(
        "INSERT INTO users (username, is_admin, calendar_approved, distrakt_approved, "
        "created_at, updated_at) VALUES (?, 1, 1, 1, ?, ?)",
        (username, now, now),
    )
    return result.lastrowid


class PureStateTests(unittest.TestCase):
    def test_watched_map_counts_len(self):
        state = {"shows": {SHOW(101): _show(101, {"1": {"1": "", "2": "", "3": ""},
                                                 "2": {"1": ""}})}}
        self.assertEqual(wh.watched_map(state),
                         {(SHOW(101), 1): {"trakt": 3}, (SHOW(101), 2): {"trakt": 1}})

    def test_a_state_from_the_load_alone_reports_no_plays(self):
        """The plays a payload reconciles are put on the state by the caller that
        reads them; a load alone has nothing to act on."""
        self.assertEqual(wh.episode_plays({"shows": {}, "movies": {}}), [])

    def test_season_completed_map_is_the_day_the_last_episode_was_watched(self):
        state = {"shows": {SHOW(101): _show(101, {
            "1": {"1": "2026-07-02T00:00:00Z", "2": "2026-08-06T12:00:00Z"},
            "2": {"1": "", "2": ""},          # nothing dated -> no answer at all
        })}}
        self.assertEqual(wh.season_completed_map(state, UTC), {(SHOW(101), 1): "2026-08-06"})

    def test_an_episode_watched_again_later_does_not_move_the_finish(self):
        """The finale's day, not the latest play's: a finale on 2 February and
        episode four again on 5 July is a season finished in February."""
        state = {"shows": {SHOW(101): _show(101, {"1": {
            "3": "2026-01-30T00:00:00Z", "4": "2026-07-05T20:00:00Z",
            "5": "2026-02-02T21:00:00Z"}})}}
        self.assertEqual(wh.season_completed_map(state, UTC), {(SHOW(101), 1): "2026-02-02"})

    def test_the_finale_is_the_highest_episode_any_service_saw(self):
        state = {"shows": {SHOW(101): _show(101, {"1": {
            "trakt": {"1": "2026-03-01T00:00:00Z", "2": "2026-03-08T00:00:00Z"},
            "simkl": {"1": "2026-06-01T00:00:00Z", "2": "2026-03-09T00:00:00Z"}}})}}
        self.assertEqual(wh.season_completed_map(state, UTC), {(SHOW(101), 1): "2026-03-09"})

    def test_an_undated_finale_falls_back_to_the_latest_play(self):
        state = {"shows": {SHOW(101): _show(101, {"1": {
            "1": "2026-03-01T00:00:00Z", "2": "2026-03-08T00:00:00Z", "3": ""}})}}
        self.assertEqual(wh.season_completed_map(state, UTC), {(SHOW(101), 1): "2026-03-08"})

    def test_a_late_evening_finish_belongs_to_the_viewers_day(self):
        """MEASURED ON A LIVE ACCOUNT: two seasons finished at 22:24 and 23:59 on
        31 August in New York arrive from both services as 1 September UTC."""
        state = {"shows": {SHOW(101): _show(101, {
            "1": {"1": "2026-08-25T03:23:00Z", "2": "2026-09-01T02:24:00Z"},
        })}}
        self.assertEqual(wh.season_completed_map(state, ZoneInfo("America/New_York")),
                         {(SHOW(101), 1): "2026-08-31"})
        self.assertEqual(wh.season_completed_map(state, UTC), {(SHOW(101), 1): "2026-09-01"})

    def test_a_day_with_no_time_in_it_is_taken_as_it_stands(self):
        for name in ("America/New_York", "UTC", "Australia/Sydney"):
            with self.subTest(tz=name):
                self.assertEqual(wh.local_day("2026-08-31", ZoneInfo(name)), "2026-08-31")

    def test_an_unreadable_timestamp_is_not_guessed_at(self):
        self.assertEqual(wh.local_day("", UTC), "")
        self.assertEqual(wh.local_day(None, UTC), "")

    def test_the_zone_falls_back_rather_than_raising(self):
        self.assertEqual(str(wh.viewer_tz(SimpleNamespace(timezone="Mars/Olympus"))), "UTC")
        self.assertEqual(str(wh.viewer_tz(SimpleNamespace(timezone=""))), "UTC")
        self.assertEqual(str(wh.viewer_tz(SimpleNamespace(timezone="America/New_York"))),
                         "America/New_York")

    def test_a_late_evening_film_belongs_to_the_viewers_month(self):
        state = {"movies": {MOVIE(9): {"title": "Late", "year": 2026,
                                       "plays": [("2026-09-01T02:24:00Z", "trakt")]}}}
        east = ZoneInfo("America/New_York")
        self.assertEqual(
            [m["title"] for m in wh.movies_in_range(state, *wh.month_bounds("2026-08"), east)],
            ["Late"])
        self.assertEqual(wh.movies_in_range(state, *wh.month_bounds("2026-09"), east), [])

    def test_a_film_watched_in_two_months_is_in_both(self):
        """Every play counts, not only a film's latest."""
        state = {"movies": {MOVIE(1): {"title": "Twice", "year": 2026, "plays": [
            ("2026-01-15T12:00:00Z", "trakt"), ("2026-03-02T12:00:00Z", "trakt")]}}}
        for month in ("2026-01", "2026-03"):
            with self.subTest(month=month):
                self.assertEqual(len(wh.movies_in_range(state, *wh.month_bounds(month), UTC)), 1)
        self.assertEqual(wh.movies_in_range(state, *wh.month_bounds("2026-02"), UTC), [])

    def test_a_film_in_range_carries_the_identity_the_page_needs_to_name_it(self):
        state = {"movies": {MOVIE(4): {"ids": {"trakt": 4, "tmdb": 4}, "title": "Jul",
                                       "year": 2026,
                                       "plays": [("2026-07-15T00:00:00Z", "trakt")]}}}
        film = wh.movies_in_range(state, "2026-07-01", "2026-07-31", UTC)[0]
        self.assertEqual((film["key"], film["ids"]), (MOVIE(4), {"trakt": 4, "tmdb": 4}))

    def test_a_hidden_film_comes_back_on_a_later_play_in_its_month(self):
        """Hidden for the plays up to the removal; a re-watch later in the month
        shows it again, and another month never saw the hide."""
        removed = wh.watched_at_epoch("2026-07-20T00:00:00Z")
        state = {"movies": {MOVIE(4): {"title": "F", "year": 2026, "plays": [
            ("2026-07-15T00:00:00Z", "trakt")]}},
                 "hides": {("2026-07", MOVIE(4)): removed}}
        self.assertEqual(wh.movies_in_range(state, *wh.month_bounds("2026-07"), UTC), [])
        state["movies"][MOVIE(4)]["plays"].append(("2026-07-25T00:00:00Z", "local"))
        self.assertEqual([f["watched_at"] for f in
                          wh.movies_in_range(state, *wh.month_bounds("2026-07"), UTC)],
                         ["2026-07-25T00:00:00Z"])

    def test_month_bounds(self):
        self.assertEqual(wh.month_bounds("2026-07"), ("2026-07-01", "2026-07-31"))
        self.assertEqual(wh.month_bounds("2026-02"), ("2026-02-01", "2026-02-28"))

    def test_load_state_will_not_read_every_title(self):
        """A whole history is tens of thousands of plays; a reader names its
        titles, and there is no default that reads them all."""
        titles = inspect.signature(wh.load_state).parameters["titles"]
        self.assertIs(titles.default, inspect.Parameter.empty)


class WatchStateTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        migrated_db("wh")
        self.user_id = await _make_user("viewer")

    async def asyncTearDown(self):
        db.close_thread_connection()

    async def state(self, *titles: wh.Wanted, **kwargs) -> dict:
        return await wh.load_state(self.user_id, titles, **kwargs)


class TheLoadTests(WatchStateTestCase):
    async def test_a_swept_source_reads_its_plays(self):
        await store_watches(self.user_id, SHOW(101), {1: {1: "2026-07-01T10:00:00Z",
                                                          2: "2026-07-02T10:00:00Z"}},
                            ids={"trakt": 101})
        state = await self.state(wh.Wanted(SHOW(101), {"trakt": 101}, frozenset({1})))
        self.assertEqual(wh.watched_map(state), {(SHOW(101), 1): {"trakt": 2}})
        self.assertEqual(wh.season_dates_by_source(state, UTC),
                         {(SHOW(101), 1): {"trakt": "2026-07-02"}})

    async def test_a_source_whose_first_read_has_not_finished_reads_the_old_record(self):
        """The plays a first read has stored so far are half a history: the
        tracker's old record of that source is read until the read finishes."""
        await store_watches(self.user_id, SHOW(101), {1: {1: "2026-07-01T10:00:00Z"}})
        await db.execute("DELETE FROM watch_sweeps WHERE user_id = ?", (self.user_id,))
        await db.execute(
            "INSERT INTO distrakt_show_progress (user_id, media, match_source, match_id, "
            "season, source, watched_episodes_json, trakt_id) VALUES (?, 'show', 'tmdb', '101', "
            "1, 'trakt', ?, 101)",
            (self.user_id, '{"1": "2026-07-01T10:00:00Z", "2": "", "3": ""}'))
        wanted = wh.Wanted(SHOW(101), {"trakt": 101}, frozenset({1}))
        self.assertEqual(wh.watched_map(await self.state(wanted)), {(SHOW(101), 1): {"trakt": 3}})
        await mark_swept(self.user_id, "trakt")
        self.assertEqual(wh.watched_map(await self.state(wanted)), {(SHOW(101), 1): {"trakt": 1}})

    async def test_the_apps_own_plays_need_no_sweep_to_be_read(self):
        await store_watches(self.user_id, SHOW(101), {1: [1, 2]}, providers.LOCAL_HISTORY)
        state = await self.state(wh.Wanted(SHOW(101), {}, frozenset({1})))
        self.assertEqual(wh.watched_map(state), {(SHOW(101), 1): {providers.LOCAL_HISTORY: 2}})

    async def test_a_source_holding_a_title_speaks_about_every_season_asked(self):
        """A whole history read, a season it holds nothing of is a zero — beside
        another source's count, never a silence."""
        await store_watches(self.user_id, SHOW(101), {1: [1, 2]}, ids={"trakt": 101})
        await store_watches(self.user_id, SHOW(101), {2: [1]}, "simkl", ids={"simkl": 9})
        state = await self.state(wh.Wanted(SHOW(101), {"trakt": 101}, frozenset({1, 2, 3})))
        self.assertEqual(wh.watched_map(state)[(SHOW(101), 2)], {"trakt": 0, "simkl": 1})
        self.assertEqual(wh.season_counts(state, SHOW(101), 3), {"simkl": 0, "trakt": 0})

    async def test_a_log_speaks_about_a_title_its_own_id_names_and_a_library_does_not(self):
        """Trakt's log read whole, a title it identifies and holds no play of has
        been seen none of; Simkl's ids reach a record from the calendar for
        titles never in that library, so its id alone is no zero."""
        await mark_swept(self.user_id, "trakt")
        await mark_swept(self.user_id, "simkl")
        state = await self.state(wh.Wanted(SHOW(101), {"trakt": 101, "simkl": 9},
                                           frozenset({1})))
        self.assertEqual(wh.season_counts(state, SHOW(101), 1), {"trakt": 0})
        # ...and a row draws no zero for it: a log holding nothing of the title
        # is drawn as silence, never as a split against the other service.
        self.assertEqual(wh.watched_map(state), {})

    async def test_a_title_asked_about_with_nothing_anywhere_answers_nothing(self):
        state = await self.state(wh.Wanted(SHOW(101), {}, frozenset({1})))
        self.assertEqual((wh.watched_map(state), wh.season_counts(state, SHOW(101), 1)), ({}, {}))

    async def test_a_play_filed_under_another_title_reaches_the_one_holding_its_own_id(self):
        """Simkl re-points its shared ids and never its own: a play filed under
        another title still reaches the tracked title holding Simkl's own id."""
        await store_watches(self.user_id, SHOW(222), {3: [1, 2]}, "simkl", ids={"simkl": 21506})
        state = await self.state(wh.Wanted(SHOW(111), {"simkl": 21506}, frozenset({3})))
        self.assertEqual(wh.watched_map(state), {(SHOW(111), 3): {"simkl": 2}})

    async def test_an_own_id_two_tracked_titles_hold_places_nothing(self):
        await store_watches(self.user_id, SHOW(222), {3: [1]}, "simkl", ids={"simkl": 21506})
        state = await self.state(wh.Wanted(SHOW(111), {"simkl": 21506}, frozenset({3})),
                                 wh.Wanted(SHOW(333), {"simkl": 21506}, frozenset({3})))
        self.assertEqual(wh.watched_map(state), {})

    async def test_an_episode_watched_before_its_air_date_stays_watched(self):
        """The service's progress record dropped an episode watched before it
        says the episode aired; the history bounds no play by an air date."""
        await store_watches(self.user_id, SHOW(101), {1: {1: "2020-01-01T00:00:00Z"}},
                            ids={"trakt": 101})
        state = await self.state(wh.Wanted(SHOW(101), {"trakt": 101}, frozenset({1})))
        self.assertEqual(wh.watched_map(state), {(SHOW(101), 1): {"trakt": 1}})

    async def test_an_episode_keeps_its_latest_play(self):
        await store_watches(self.user_id, SHOW(101), {1: {1: "2026-07-01T00:00:00Z"}})
        from app.metadata import plays
        await plays.upsert(self.user_id, "trakt", [plays.Play(
            "again", "show", wh.watched_at_epoch("2026-09-01T00:00:00Z"),
            ids={"tmdb": "101"}, title_key=SHOW(101), season=1, number=1)], news=False)
        state = await self.state(wh.Wanted(SHOW(101), {}, frozenset({1})))
        self.assertEqual(state["shows"][SHOW(101)]["seasons"]["1"]["trakt"],
                         {"1": "2026-09-01T00:00:00.000Z"})

    async def test_the_films_of_a_month_are_named_by_the_store(self):
        await store_film_play(self.user_id, MOVIE(603), "2026-07-04T20:00:00Z")
        films = await wh.films_in_month(self.user_id, "2026-07", UTC)
        self.assertEqual([film["key"] for film in films], [MOVIE(603)])
        self.assertEqual(await wh.films_in_month(self.user_id, "2026-08", UTC), [])


class TheFreshPlaysTests(WatchStateTestCase):
    async def test_fresh_plays_come_earliest_first_keyed_as_the_tracker_files_them(self):
        await store_watches(self.user_id, SHOW(222), {1: {2: "2026-07-02T00:00:00Z",
                                                          1: "2026-07-01T00:00:00Z"}},
                            "simkl", ids={"simkl": 77}, news=True)
        fresh = await wh.fresh_plays(self.user_id, [wh.Wanted(SHOW(111), {"simkl": 77})])
        self.assertEqual([(str(p.key), p.season, p.number) for p in fresh.plays],
                         [(SHOW(111), 1, 1), (SHOW(111), 1, 2)])
        self.assertEqual(fresh.plays[0].ids.get("simkl"), "77")
        self.assertEqual(len(fresh.rowids), 2)

    async def test_settling_clears_exactly_the_plays_read(self):
        await store_watches(self.user_id, SHOW(101), {1: [1]}, news=True)
        fresh = await wh.fresh_plays(self.user_id, [])
        await store_watches(self.user_id, SHOW(102), {1: [1]}, news=True)
        await db.transaction(lambda conn: wh.settle_fresh(conn, fresh))
        left = await wh.fresh_plays(self.user_id, [])
        self.assertEqual([str(p.key) for p in left.plays], [SHOW(102)])

    async def test_a_play_waiting_for_its_season_is_not_acted_on(self):
        from app.metadata import plays
        await db.execute(
            "INSERT INTO watch_plays (user_id, source, play_id, media, title_key, own_id, "
            "season, number, watched_at, fresh) VALUES (?, 'simkl', '9:S1E1', 'show', ?, '9', "
            "NULL, 1, 1, 1)", (self.user_id, SHOW(101)))
        fresh = await wh.fresh_plays(self.user_id, [])
        self.assertEqual((fresh.plays, fresh.rowids), ([], []))
        self.assertTrue(plays)


class FreshPlaysRaiseTheirQuestionsOnceTests(WatchStateTestCase):
    """The plays a pass wrote as news raise the lifecycle's questions, and are
    marked acted on in the transaction that writes them — so a failure before it
    commits raises them again, and raising one again changes nothing."""

    MONTH = "2026-09"
    PLAYED = "2026-09-03T21:00:00Z"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # A season nothing on the tracker holds, watched: a question to ask.
        await store_watches(self.user_id, SHOW(4242), {2: {1: self.PLAYED}}, ids={"trakt": 42},
                            news=True)

    async def reconcile(self):
        from unittest.mock import AsyncMock

        from app.distrakt import lifecycle
        fresh = await wh.fresh_plays(self.user_id, [])
        return await lifecycle.reconcile_history(
            self.user_id, fresh.plays, month=self.MONTH, look_up=AsyncMock(return_value={}),
            tz=UTC, settle=fresh)

    async def prompts(self):
        from app.distrakt import store
        return [(str(row["key"]), row["season"], row["number"])
                for row in await store.open_prompts(self.user_id)]

    async def test_a_fresh_play_asks_once_and_is_then_acted_on(self):
        questions = await self.reconcile()
        self.assertEqual([(str(p.key), p.season) for p in questions.unknown], [(SHOW(4242), 2)])
        self.assertEqual(await self.prompts(), [(SHOW(4242), 2, 1)])
        self.assertEqual((await wh.fresh_plays(self.user_id, [])).rowids, [])

    async def test_a_failure_before_the_questions_are_written_raises_them_again(self):
        from unittest.mock import patch

        from app.distrakt import store
        with patch.object(store, "open_prompts_in", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                await self.reconcile()
        self.assertEqual(await self.prompts(), [])
        self.assertEqual(len((await wh.fresh_plays(self.user_id, [])).plays), 1)
        await self.reconcile()
        self.assertEqual(await self.prompts(), [(SHOW(4242), 2, 1)])

    async def _raise_again(self):
        """The same play news once more — what a first read marks fresh on the
        day the tracker's old record had already reached and acted on."""
        await db.execute("UPDATE watch_plays SET fresh = 1 WHERE user_id = ?", (self.user_id,))
        return await self.reconcile()

    async def test_a_question_already_open_is_left_as_it_was(self):
        from app.distrakt import store
        from app.providers.base import ItemKey
        await store.open_prompt(self.user_id, ItemKey("show", "tmdb", "4242"), 2, 1,
                                "Asked before", {"trakt": 42}, self.PLAYED)
        await self._raise_again()
        rows = await store.open_prompts(self.user_id)
        self.assertEqual([(row["number"], row["title"]) for row in rows], [(1, "Asked before")])

    async def test_a_question_already_declined_is_not_asked_again(self):
        from app.distrakt import store
        from app.providers.base import ItemKey
        await self.reconcile()
        key = ItemKey("show", "tmdb", "4242")
        await store.close_prompt(self.user_id, key, 2)
        await store.dismiss_prompt(self.user_id, key, 2, store.DISMISSAL_HISTORY,
                                   covered={1: wh.watched_at_epoch(self.PLAYED)})
        questions = await self._raise_again()
        self.assertEqual((questions.unknown, await self.prompts()), ([], []))

    async def test_a_question_already_answered_is_not_asked_again(self):
        from app.distrakt import store
        await self.reconcile()
        await store.close_prompt(self.user_id, parse_item_key(SHOW(4242)), 2)
        await store.add_user_record(self.user_id, {
            "media": "show", "match_source": "tmdb", "match_id": "4242", "season": 2,
            "ids": {"trakt": 42, "tmdb": 4242}, "kind": store.RecordKind.KEEPUP})
        questions = await self._raise_again()
        self.assertEqual((questions.unknown, await self.prompts()), ([], []))
        self.assertEqual((await wh.fresh_plays(self.user_id, [])).rowids, [])


async def _add_film(user_id: int, key: str, ids: dict, at: str):
    """A film added by hand, as the tracker's add-a-film files it."""
    return await marks.mark(user_id, marks.Film(key, ids), marks.At(wh.watched_at_epoch(at)),
                            settings=None)


class TheAppsOwnFilmsTests(WatchStateTestCase):
    async def test_a_film_added_by_hand_is_the_apps_own_play(self):
        await _add_film(self.user_id, MOVIE(603), {"tmdb": 603}, "2026-07-04T12:00:00Z")
        rows = await db.fetch_all("SELECT source, own_id, fresh FROM watch_plays "
                                  "WHERE user_id = ?", (self.user_id,))
        self.assertEqual([tuple(row) for row in rows], [(providers.LOCAL_HISTORY, None, 0)])
        films = await wh.films_in_month(self.user_id, "2026-07", UTC)
        self.assertEqual([film["key"] for film in films], [MOVIE(603)])

    async def test_adding_the_same_film_on_two_days_is_two_viewings(self):
        for day in ("2026-07-04", "2026-07-05"):
            await _add_film(self.user_id, MOVIE(603), {"tmdb": 603}, f"{day}T12:00:00Z")
        self.assertEqual(await db.fetch_value(
            "SELECT COUNT(*) FROM watch_plays WHERE user_id = ?", (self.user_id,)), 2)

    async def test_adding_it_again_on_the_same_day_is_the_same_play(self):
        """Taken off a month and put back, or pressed twice: one play, not a
        second line in the panel's list."""
        for _ in range(2):
            await _add_film(self.user_id, MOVIE(603), {"tmdb": 603}, "2026-07-04T12:00:00Z")
        self.assertEqual(await db.fetch_value(
            "SELECT COUNT(*) FROM watch_plays WHERE user_id = ?", (self.user_id,)), 1)

    async def test_hiding_a_film_deletes_no_play_of_any_source(self):
        await store_film_play(self.user_id, MOVIE(603), "2026-07-04T20:00:00Z")
        await _add_film(self.user_id, MOVIE(603), {"tmdb": 603}, "2026-07-05T12:00:00Z")
        await wh.hide_film(self.user_id, MOVIE(603), "2026-07")
        self.assertEqual(await wh.films_in_month(self.user_id, "2026-07", UTC), [])
        self.assertEqual(await db.fetch_value(
            "SELECT COUNT(*) FROM watch_plays WHERE user_id = ?", (self.user_id,)), 2)

    async def test_a_later_play_in_the_month_shows_it_again(self):
        await store_film_play(self.user_id, MOVIE(603), "2026-07-04T20:00:00Z")
        await wh.hide_film(self.user_id, MOVIE(603), "2026-07")
        await db.execute("UPDATE distrakt_month_film_hides SET covered_until = ?",
                         (wh.watched_at_epoch("2026-07-10T00:00:00Z"),))
        await store_film_play(self.user_id, MOVIE(603), "2026-07-20T20:00:00Z")
        films = await wh.films_in_month(self.user_id, "2026-07", UTC)
        self.assertEqual([film["watched_at"][:10] for film in films], ["2026-07-20"])

    async def test_a_hidden_film_is_still_one_the_viewer_watched(self):
        """Hiding changes what a month shows; the rankings board's import still
        finds the film."""
        await store_film_play(self.user_id, MOVIE(603), "2026-07-04T20:00:00Z")
        await wh.hide_film(self.user_id, MOVIE(603), "2026-07")
        self.assertEqual([film["key"] for film in await wh.films_watched(self.user_id, UTC)],
                         [MOVIE(603)])

    async def test_adding_a_hidden_film_back_shows_it(self):
        await store_film_play(self.user_id, MOVIE(603), "2026-07-04T20:00:00Z")
        await wh.hide_film(self.user_id, MOVIE(603), "2026-07")
        await wh.unhide_film(self.user_id, MOVIE(603), "2026-07")
        self.assertEqual(len(await wh.films_in_month(self.user_id, "2026-07", UTC)), 1)


if __name__ == "__main__":
    unittest.main()
