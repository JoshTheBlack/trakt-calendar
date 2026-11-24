"""What the tracker does with a mark, and with one taken back — driven by the one
mark function (app/distrakt/marks.py) and read off the real month payload.

A MARK IS A NEW PLAY LIKE A SERVICE'S: an episode's is news, and the next load of
the month under way hands it to lifecycle.reconcile_history, which treats it
exactly as it treats a play a service reported. So:
  - a season on the list, or this month's premiere: no question; the count moves,
    and the ordinary transitions file a finish;
  - completed this month: left alone;
  - completed in an earlier month: an episode past its recorded finale reopens
    it silently; one inside it, played in a later month, asks the re-watch
    question; one filed on its air date — inside that earlier month — asks
    nothing;
  - abandoned: asks whether to take it back;
  - nowhere: "you watched this — add it?";
  - a film: no question.

AND A MARK TAKEN BACK (lifecycle.plays_removed): a completion the month under way
filed, no longer whole, goes back onto the list; an earlier, closed month is
untouched; a question whose episode holds no play any more is closed.

The account here has linked no service: the app's own history is its record. No
network: the season lookups are replaced, as the month fragment's tests replace
them.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app import db, distrakt as distrakt_store, providers
from app.distrakt import lifecycle, marks
from app.metadata import descriptions
from app.metadata import plays as stored_plays
from app.providers.base import ItemKey, Source
from tests.distrakt.test_marks import _answer
from tests.distrakt.test_month_fragment import KEY
from tests.distrakt.test_without_a_service import _NoServiceCase
from tests.support import tracker_month

LOCAL = providers.LOCAL_HISTORY
OTHER = ItemKey("show", "tmdb", "504")
FILM = "movie:tmdb:603"
Kind = distrakt_store.RecordKind


class _MarkedMonthCase(_NoServiceCase):

    def payload(self) -> dict:
        outer, season, calendar = self.offline()
        with outer, season, calendar:
            return tracker_month(self.user_id, *self.current)

    def mark_show(self, key: ItemKey, numbers, when=marks.NOW, season=1):
        return asyncio.run(marks.mark(
            self.user_id, marks.Episodes(str(key), season, tuple(numbers),
                                         {"tmdb": int(key.match_id)}),
            when, settings=self.settings()))

    def month_key(self, year_month) -> str:
        return distrakt_store.month_key(*year_month)

    def completed_on(self, month: str, key: ItemKey = KEY, season: int = 1):
        return asyncio.run(distrakt_store.find_month_record(
            self.user_id, month, Kind.COMPLETED, key, season))

    def listed(self, key: ItemKey = KEY, season: int = 1):
        return asyncio.run(distrakt_store.find_user_record(self.user_id, key, season))

    def file_earlier_completion(self, key: ItemKey = KEY, total: int = 10) -> str:
        """`key` season 1 recorded completed on the month six back, as an earlier
        month's verdict is — a closed month."""
        month = self.month_key(self.past)
        asyncio.run(distrakt_store.add_month_record(self.user_id, month, {
            "media": "show", "ids": {"tmdb": int(key.match_id)}, "season": 1,
            "title": "Finished Show", "network": "HBO", "kind": Kind.COMPLETED,
            "watched": total, "total": total}))
        asyncio.run(distrakt_store.set_month_closed(self.user_id, month))
        return month

    @staticmethod
    def asked(payload: dict) -> dict[str, list]:
        return {field: payload.get(field) or [] for field in
                ("unknown_episodes", "given_up_episodes", "rewatch_offers",
                 "finale_offers", "unbacked_verdicts")}

    def assert_nothing_asked(self, payload: dict) -> None:
        self.assertEqual({field: rows for field, rows in self.asked(payload).items() if rows}, {})

    def row(self, payload: dict, key: ItemKey = KEY, season: int = 1) -> dict:
        found = [show for show in payload["shows"]
                 if show.get("key") == str(key) and int(show.get("season") or 0) == season]
        self.assertEqual(len(found), 1, [s.get("key") for s in payload["shows"]])
        return found[0]


class AMarkOnTheListOrAPremiereTests(_MarkedMonthCase):

    def test_a_listed_season_moves_its_count_and_asks_nothing(self):
        self.list_one()
        self.payload()
        self.mark_show(KEY, (1, 2))
        payload = self.payload()
        self.assert_nothing_asked(payload)
        self.assertEqual(self.row(payload)["watched"], 2)

    def test_marked_whole_it_is_filed_finished_on_this_month(self):
        self.list_one()
        self.payload()
        self.mark_show(KEY, range(1, 11))
        payload = self.payload()
        self.assert_nothing_asked(payload)
        self.assertIsNotNone(self.completed_on(self.month_key(self.current)))
        self.assertIsNone(self.listed())

    def test_this_months_premiere_moves_its_count_and_asks_nothing(self):
        asyncio.run(distrakt_store.add_month_record(
            self.user_id, self.month_key(self.current), {
                "media": "show", "ids": {"tmdb": 500, "trakt": 500}, "season": 1,
                "title": "Premiere", "network": "HBO", "kind": Kind.SEASON_PREMIERE}))
        self.payload()
        self.mark_show(KEY, (1,))
        payload = self.payload()
        self.assert_nothing_asked(payload)
        self.assertEqual(self.row(payload)["watched"], 1)


class AMarkOfASettledSeasonTests(_MarkedMonthCase):

    def test_completed_this_month_is_left_alone(self):
        self.list_one()
        self.payload()
        self.mark_show(KEY, range(1, 11))
        self.payload()
        month = self.month_key(self.current)
        self.assertIsNotNone(self.completed_on(month))
        # Watched again — two hours earlier than the run, still this month, so
        # not the hour rule's same viewing.
        self.mark_show(KEY, (1,), marks.At(db.now() - 2 * 3600))
        payload = self.payload()
        self.assert_nothing_asked(payload)
        self.assertIsNotNone(self.completed_on(month))
        self.assertIsNone(self.listed())

    def test_completed_earlier_an_episode_past_its_finale_reopens_it_silently(self):
        earlier = self.file_earlier_completion(total=10)
        self.payload()
        self.mark_show(KEY, (11,))
        payload = self.payload()
        self.assert_nothing_asked(payload)
        self.assertIsNone(self.completed_on(earlier))
        self.assertTrue(self.listed()["came_back"])

    def test_completed_earlier_an_episode_inside_it_asks_the_rewatch_question(self):
        self.file_earlier_completion(total=10)
        self.payload()
        self.mark_show(KEY, (3,))
        payload = self.payload()
        offers = self.asked(payload)["rewatch_offers"]
        self.assertEqual([offer["key"] for offer in offers], [str(KEY)])
        self.assertIsNone(self.listed())

    def test_completed_earlier_a_mark_on_its_air_date_there_asks_nothing(self):
        """Filed on the day it aired, inside the month that settled it, it is
        part of the run that month recorded — not a later viewing."""
        earlier = self.file_earlier_completion(total=10)
        year, month = self.past
        asyncio.run(descriptions.store(Source.TMDB, "show", "500", _answer(
            "tmdb", 500, 1, episodes=[(n, f"{year:04d}-{month:02d}-{n:02d}T20:00:00Z")
                                      for n in range(1, 11)]),
            asked_season=1, tz=ZoneInfo("UTC")))
        self.payload()
        marked = self.mark_show(KEY, (3,), marks.AIRED)
        self.assertEqual((len(marked.inserted_ids), marked.refused), (1, ()))
        payload = self.payload()
        self.assert_nothing_asked(payload)
        self.assertIsNotNone(self.completed_on(earlier))

    def test_abandoned_asks_whether_to_take_it_back(self):
        asyncio.run(distrakt_store.add_month_record(
            self.user_id, self.month_key(self.current), {
                "media": "show", "ids": {"tmdb": 500}, "season": 1, "title": "Dropped",
                "network": "HBO", "kind": Kind.ABANDONED, "abandoned_form": "Dropped S01"}))
        self.payload()
        self.mark_show(KEY, (4,))
        payload = self.payload()
        self.assertEqual([row["key"] for row in self.asked(payload)["given_up_episodes"]],
                         [str(KEY)])


class AMarkOfAnythingElseTests(_MarkedMonthCase):

    def test_a_season_held_nowhere_asks_to_add_it(self):
        self.payload()
        self.mark_show(OTHER, (1,))
        payload = self.payload()
        self.assertEqual([row["key"] for row in self.asked(payload)["unknown_episodes"]],
                         [str(OTHER)])

    def test_a_film_asks_nothing(self):
        self.payload()
        asyncio.run(marks.mark(self.user_id, marks.Film(FILM, {"tmdb": 603}), marks.NOW,
                               settings=self.settings(), title="The Film", year=1999))
        payload = self.payload()
        self.assert_nothing_asked(payload)
        self.assertEqual([film["key"] for film in payload["movies"]], [FILM])


class TakingAMarkBackTests(_MarkedMonthCase):

    def remove_one(self, key: ItemKey, number: int, season: int = 1) -> None:
        """Take back one of the app's own plays of an episode, as a ✕ does — by
        the title, the episode and the instant it is stored at."""
        (watched_at,) = asyncio.run(db.fetch_one(
            "SELECT watched_at FROM watch_plays WHERE user_id = ? AND source = ? "
            "AND title_key = ? AND season = ? AND number = ?",
            (self.user_id, LOCAL, str(key), season, number)))
        self.assertEqual(asyncio.run(stored_plays.remove_held(
            self.user_id, LOCAL, str(key), watched_at, season=season, number=number)), 1)

    def removed(self, *seasons) -> lifecycle.Unmarked:
        return asyncio.run(lifecycle.plays_removed(self.user_id, seasons,
                                                   settings=self.settings()))

    def test_a_completion_this_month_no_longer_whole_goes_back_on_the_list(self):
        self.list_one()
        self.payload()
        self.mark_show(KEY, range(1, 11))
        self.payload()
        month = self.month_key(self.current)
        self.assertIsNotNone(self.completed_on(month))

        self.remove_one(KEY, 7)
        done = self.removed((KEY, 1))
        self.assertEqual([(r["key"], r["season"]) for r in done.reopened], [(str(KEY), 1)])
        self.assertIsNone(self.completed_on(month))
        listed = self.listed()
        self.assertIsNotNone(listed)
        self.assertFalse(listed["came_back"])
        # And the month draws it back on the list, nine of ten, asking nothing.
        payload = self.payload()
        self.assert_nothing_asked(payload)
        self.assertEqual(self.row(payload)["watched"], 9)

    def test_a_reopened_season_that_finished_airing_goes_back_to_catch_up(self):
        """Listed under the kind the title store's facts say — every episode has
        aired, so a pile to catch up on — not the waiting kind a record with no
        facts would claim."""
        # Described by every service the row names — each answer naming the
        # title's tmdb id, so all are filed on one title — so whichever the walk
        # chooses holds the season.
        for source in (Source.TMDB, Source.TRAKT):
            answer = _answer(str(source), 500, 1,
                             episodes=[(n, f"2020-01-{n + 1:02d}") for n in range(1, 11)])
            answer["ids"] = {str(source): 500, "tmdb": 500}
            asyncio.run(descriptions.store(source, "show", "500", answer,
                                           asked_season=1, tz=ZoneInfo("UTC")))
        self.list_one()
        self.payload()
        self.mark_show(KEY, range(1, 11))
        self.payload()
        self.remove_one(KEY, 7)
        (reopened,) = self.removed((KEY, 1)).reopened
        self.assertEqual(reopened["kind"], Kind.CATCHUP)

    def test_a_completion_still_whole_without_the_play_stays(self):
        """Another counting source still holds every episode: whole is decided by
        the counting sources, not by the one a play was taken from."""
        self.list_one()
        self.payload()
        self.mark_show(KEY, range(1, 11))
        self.payload()
        # A second play of E7, a day earlier: taking one back leaves E7 watched.
        self.mark_show(KEY, (7,), marks.At(db.now() - 86400))
        self.remove_one_latest(KEY, 7)
        self.assertEqual(self.removed((KEY, 1)).reopened, [])
        self.assertIsNotNone(self.completed_on(self.month_key(self.current)))

    def remove_one_latest(self, key: ItemKey, number: int) -> None:
        (watched_at,) = asyncio.run(db.fetch_one(
            "SELECT MAX(watched_at) FROM watch_plays WHERE user_id = ? AND source = ? "
            "AND title_key = ? AND season = 1 AND number = ?",
            (self.user_id, LOCAL, str(key), number)))
        asyncio.run(stored_plays.remove_held(self.user_id, LOCAL, str(key), watched_at,
                                             season=1, number=number))

    def test_a_closed_months_completion_is_untouched(self):
        year, month = self.past
        earlier = self.file_earlier_completion(total=3)
        day = int(datetime(year, month, 10, 12, tzinfo=timezone.utc).timestamp())
        self.mark_show(KEY, (1, 2, 3), marks.At(day))
        self.remove_one(KEY, 2)
        self.assertEqual(self.removed((KEY, 1)), lifecycle.Unmarked([], []))
        self.assertIsNotNone(self.completed_on(earlier))
        self.assertIsNone(self.listed())

    def test_a_question_whose_play_has_gone_is_closed(self):
        self.payload()
        self.mark_show(OTHER, (1,))
        self.assertEqual(len(self.asked(self.payload())["unknown_episodes"]), 1)

        self.remove_one(OTHER, 1)
        self.assertEqual(self.removed((OTHER, 1)).closed, [(str(OTHER), 1)])
        self.assertEqual(self.asked(self.payload())["unknown_episodes"], [])

    def test_a_question_whose_episode_is_still_played_stands(self):
        self.payload()
        self.mark_show(OTHER, (1,))
        self.mark_show(OTHER, (1,), marks.At(db.now() - 86400))
        self.assertEqual(len(self.asked(self.payload())["unknown_episodes"]), 1)
        self.remove_one_latest(OTHER, 1)
        self.assertEqual(self.removed((OTHER, 1)).closed, [])
        self.assertEqual(len(self.asked(self.payload())["unknown_episodes"]), 1)

    def test_nothing_to_withdraw_reads_nothing_twice(self):
        self.assertEqual(self.removed(), lifecycle.Unmarked([], []))
        self.assertEqual(self.removed((KEY, 1)), lifecycle.Unmarked([], []))
