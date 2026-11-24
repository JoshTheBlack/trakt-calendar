"""app/distrakt/marks.py — the one path a mark of the app's own history takes.

THE PROMISES:
  - WHEN is resolved per item by one pure rule: NOW, a moment, a day and a
    "between" stamp a whole mark with one instant; AIRED gives each episode its
    own air time, as the service the walk says answers for the season states it;
    UNKNOWN files no date; anything still ahead is refused, with the reason.
  - THE ID IS THE THING AND ITS INSTANT, and a film's is spelled exactly as a
    film added by hand always was.
  - ONE VIEWING LOGGED TWICE IS ONE: within the hour of another of the app's own
    plays of the same thing is "Already marked"; a service's play nearby is
    another log and refuses nothing; later is a re-watch.
  - A BETWEEN names plays by (source, play_id) and reads them back as THIS
    viewer's: another viewer's is refused.
  - A WRITE TAKES A FIXED NUMBER OF STATEMENTS however many episodes it marks.
"""
from __future__ import annotations

import asyncio
import unittest
import uuid
from datetime import date, datetime
from unittest import mock
from zoneinfo import ZoneInfo

from app import db, providers
from app.config import Settings
from app.distrakt import marks
from app.metadata import descriptions
from app.providers.base import Source
from tests.distrakt.test_store import DistraktTestCase, make_user
from tests.support import statements_per_transaction, store_watches

LOCAL = providers.LOCAL_HISTORY
SHOW = "show:tmdb:700"
FILM = "movie:tmdb:603"
SETTINGS = Settings()


def _at(text: str) -> int:
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())


NOW = _at("2026-03-01T20:00:00Z")
TODAY = date(2026, 3, 1)


class TheWhenRuleTests(unittest.TestCase):
    """`instants`, pure: no database, the instants handed in."""

    ITEMS = [marks.Item(1, 1), marks.Item(1, 2)]

    def resolve(self, when, **kw):
        return marks.instants(self.ITEMS, when, now=NOW, today=TODAY, **kw)

    def test_now_is_the_press_for_every_item(self):
        self.assertEqual([r.at for r in self.resolve(marks.NOW)], [NOW, NOW])

    def test_unknown_is_no_date(self):
        self.assertEqual([(r.at, r.why) for r in self.resolve(marks.UNKNOWN)],
                         [(None, ""), (None, "")])

    def test_a_moment_is_one_instant_and_one_still_ahead_is_refused(self):
        self.assertEqual([r.at for r in self.resolve(marks.At(NOW - 10))], [NOW - 10] * 2)
        self.assertEqual({r.why for r in self.resolve(marks.At(NOW + 1))}, {marks.NOT_YET})

    def test_a_day_is_its_noon_utc_and_a_day_ahead_is_refused(self):
        noon = _at("2026-02-14T12:00:00Z")
        self.assertEqual(marks.day_instant(date(2026, 2, 14)), noon)
        self.assertEqual([r.at for r in self.resolve(marks.On(date(2026, 2, 14)))], [noon] * 2)
        # Today is a day that has happened, whatever the hour.
        self.assertFalse({r.why for r in self.resolve(marks.On(TODAY))} - {""})
        self.assertEqual({r.why for r in self.resolve(marks.On(date(2026, 3, 2)))},
                         {marks.NOT_YET})

    def test_aired_is_each_items_own_and_says_why_it_cannot(self):
        got = marks.instants(
            [marks.Item(1, 1), marks.Item(1, 2), marks.Item(1, 3)], marks.AIRED,
            now=NOW, today=TODAY,
            aired={marks.Item(1, 1): NOW - 100, marks.Item(1, 2): NOW + 100})
        self.assertEqual([(r.at, r.why) for r in got],
                         [(NOW - 100, ""), (None, marks.NOT_AIRED), (None, marks.NO_AIR_DATE)])

    def test_between_is_the_midpoint_and_after_the_latest_a_minute_on_never_past_now(self):
        ref = marks.PlayRef("trakt", "x")
        self.assertEqual({r.at for r in self.resolve(marks.Between(ref, ref),
                                                     bounds=(1000, 2000))}, {1500})
        self.assertEqual({r.at for r in self.resolve(marks.Between(ref),
                                                     bounds=(1000, None))}, {1060})
        self.assertEqual({r.at for r in self.resolve(marks.Between(ref),
                                                     bounds=(NOW - 10, None))}, {NOW})
        self.assertEqual({r.why for r in self.resolve(marks.Between(ref, ref),
                                                      bounds=(2000, 1000))},
                         {marks.OUT_OF_ORDER})
        self.assertEqual({r.why for r in self.resolve(marks.Between(ref), bounds=None)},
                         {marks.VIEWING_GONE})


class WhoIsOfferedAMarkTests(DistraktTestCase):
    """`offered`: the tracker grant, and no linked service that keeps a watch
    history — each way an account can stand, by its stored rows."""

    async def link(self, provider: str, *, token: str | None = "t", user_id=None) -> None:
        from app import auth
        await db.transaction(lambda conn: auth.insert_linked_identity(
            conn, user_id=user_id or self.user_id, provider=provider,
            provider_user_id=f"{provider}-{user_id or self.user_id}", access_token=token))

    async def test_the_grant_and_nothing_linked_is_offered(self):
        self.assertTrue(await marks.offered(self.user_id))

    async def test_no_grant_is_not_offered(self):
        await db.execute("UPDATE users SET distrakt_approved = 0 WHERE id = ?", (self.user_id,))
        self.assertFalse(await marks.offered(self.user_id))

    async def test_an_account_that_does_not_exist_is_not_offered(self):
        self.assertFalse(await marks.offered(self.user_id + 999))

    async def test_a_linked_service_that_keeps_a_history_is_not_offered(self):
        for provider in ("trakt", "simkl"):
            with self.subTest(provider=provider):
                user_id = await make_user(f"linked-{provider}")
                await self.link(provider, user_id=user_id)
                self.assertFalse(await marks.offered(user_id))

    async def test_a_link_whose_credential_cannot_be_read_still_counts(self):
        """An identity row, not a usable token: what is offered never flips
        because a key went wrong."""
        await self.link("trakt", token=None)
        self.assertFalse(await marks.offered(self.user_id))

    async def test_a_withheld_link_still_counts(self):
        """A service linked to another account than its history was read from —
        waiting on the Replace question — is linked: the viewer has a service."""
        from app.distrakt import history_passes
        await self.link("trakt")
        with mock.patch.object(history_passes, "withheld",
                               mock.AsyncMock(return_value=frozenset({"trakt"}))):
            self.assertFalse(await marks.offered(self.user_id))

    async def test_an_unlinked_service_whose_plays_are_still_stored_does_not_count(self):
        await store_watches(self.user_id, SHOW, {1: [1, 2]}, "trakt", ids={"trakt": 700})
        self.assertTrue(await marks.offered(self.user_id))

    async def test_tmdb_and_plex_keep_no_history_and_do_not_count(self):
        await self.link("tmdb")
        await self.link("plex")
        self.assertTrue(await marks.offered(self.user_id))

    async def test_linking_after_marking_takes_the_offer_away_and_keeps_the_marks(self):
        """The marks stay, a second source beside the service's history; what
        goes is the offer to make more."""
        await marks.mark(self.user_id, marks.Episodes(SHOW, 1, (1,), {"tmdb": 700}),
                         marks.UNKNOWN, settings=SETTINGS)
        await self.link("simkl")
        self.assertFalse(await marks.offered(self.user_id))
        self.assertEqual(len(await db.fetch_all(
            "SELECT 1 FROM watch_plays WHERE user_id = ? AND source = ?",
            (self.user_id, LOCAL))), 1)


class MarkTestCase(DistraktTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        pinned = mock.patch.object(db, "now", lambda: NOW)
        pinned.start()
        self.addCleanup(pinned.stop)
        today = mock.patch("app.clock.today", lambda: TODAY)
        today.start()
        self.addCleanup(today.stop)

    async def mark(self, target, when, user_id=None, **kw):
        return await marks.mark(user_id or self.user_id, target, when, settings=SETTINGS, **kw)

    async def plays(self, user_id=None) -> list[tuple]:
        return [tuple(row) for row in await db.fetch_all(
            "SELECT play_id, title_key, season, number, watched_at, fresh FROM watch_plays "
            "WHERE user_id = ? AND source = ? ORDER BY season, number, watched_at",
            (user_id or self.user_id, LOCAL))]

    def episodes(self, *numbers, season=1):
        return marks.Episodes(SHOW, season, tuple(numbers), {"tmdb": 700})


class MarkingTests(MarkTestCase):
    async def test_an_episode_mark_is_the_apps_own_play_and_news(self):
        marked = await self.mark(self.episodes(1, 2), marks.NOW)
        rows = await self.plays()
        self.assertEqual([(r[2], r[3], r[4], r[5]) for r in rows],
                         [(1, 1, NOW, 1), (1, 2, NOW, 1)])
        self.assertEqual(marked.inserted_ids, tuple(r[0] for r in rows))
        self.assertEqual(marked.refused, ())

    async def test_a_film_mark_is_not_news(self):
        await self.mark(marks.Film(FILM, {"tmdb": 603}), marks.At(NOW - 50))
        (row,) = await self.plays()
        self.assertEqual((row[2], row[3], row[4], row[5]), (None, None, NOW - 50, 0))

    async def test_a_double_press_inserts_nothing_the_second_time(self):
        first = await self.mark(self.episodes(1), marks.NOW)
        second = await self.mark(self.episodes(1), marks.NOW)
        self.assertEqual(len(first.inserted_ids), 1)
        self.assertEqual(second.inserted_ids, ())
        self.assertEqual(second.refused, (marks.Refused(marks.Item(1, 1), marks.ALREADY_MARKED),))
        self.assertEqual(len(await self.plays()), 1)

    async def test_a_day_unknown_twice_is_one_play(self):
        await self.mark(self.episodes(3), marks.UNKNOWN)
        again = await self.mark(self.episodes(3), marks.UNKNOWN)
        self.assertEqual(again.refused[0].why, marks.ALREADY_MARKED)
        (row,) = await self.plays()
        self.assertEqual((row[0], row[4]), (marks.play_id(SHOW, marks.Item(1, 3), None), None))

    async def test_a_moment_still_ahead_writes_nothing(self):
        marked = await self.mark(self.episodes(1), marks.At(NOW + 60))
        self.assertEqual(marked.refused[0].why, marks.NOT_YET)
        self.assertEqual(await self.plays(), [])

    async def test_two_marks_pressed_together_are_one_play(self):
        await asyncio.gather(self.mark(self.episodes(1), marks.At(NOW - 100)),
                             self.mark(self.episodes(1), marks.At(NOW - 90)))
        self.assertEqual(len(await self.plays()), 1)

    async def test_a_film_key_is_not_an_episode_and_a_show_key_is_not_a_film(self):
        with self.assertRaises(ValueError):
            await self.mark(marks.Episodes(FILM, 1, (1,)), marks.NOW)
        with self.assertRaises(ValueError):
            await self.mark(marks.Film(SHOW), marks.NOW)


class TheHourRuleTests(MarkTestCase):
    async def test_within_the_hour_of_its_own_play_is_already_marked(self):
        await self.mark(self.episodes(1), marks.At(NOW - 7200))
        marked = await self.mark(self.episodes(1), marks.At(NOW - 7200 + 3600))
        self.assertEqual(marked.refused[0].why, marks.ALREADY_MARKED)
        earlier = await self.mark(self.episodes(1), marks.At(NOW - 7200 - 1800))
        self.assertEqual(earlier.refused[0].why, marks.ALREADY_MARKED)
        self.assertEqual(len(await self.plays()), 1)

    async def test_past_the_hour_is_a_rewatch(self):
        await self.mark(self.episodes(1), marks.At(NOW - 7200))
        marked = await self.mark(self.episodes(1), marks.At(NOW - 7200 + 3660))
        self.assertEqual(len(marked.inserted_ids), 1)
        self.assertEqual([r[4] for r in await self.plays()], [NOW - 7200, NOW - 3540])

    async def test_a_services_play_nearby_refuses_nothing(self):
        await store_watches(self.user_id, SHOW, {1: {1: "2026-03-01T19:50:00Z"}})
        marked = await self.mark(self.episodes(1), marks.NOW)
        self.assertEqual(len(marked.inserted_ids), 1)

    async def test_another_episode_at_the_same_moment_is_its_own_play(self):
        await self.mark(self.episodes(1), marks.NOW)
        marked = await self.mark(self.episodes(2), marks.NOW)
        self.assertEqual(len(marked.inserted_ids), 1)


class ADayIsADayTests(MarkTestCase):
    """A mark with no time of day — a day the viewer named, an air date stated
    without a time — is the viewing the app's own plays already hold of that
    thing on the same viewer-local day. Real times keep the hour rule."""

    FILM = marks.Film(FILM, {"tmdb": 603})
    MARCH_1 = date(2026, 3, 1)

    async def test_just_now_then_the_film_added_for_that_day_is_one_play(self):
        await self.mark(self.FILM, marks.NOW)
        added = await self.mark(self.FILM, marks.On(self.MARCH_1))
        self.assertEqual(added.refused[0].why, marks.ALREADY_MARKED)
        self.assertEqual(len(await self.plays()), 1)

    async def test_the_film_added_for_a_day_then_just_now_is_one_play(self):
        await self.mark(self.FILM, marks.On(self.MARCH_1))
        now = await self.mark(self.FILM, marks.NOW)
        self.assertEqual(now.refused[0].why, marks.ALREADY_MARKED)
        self.assertEqual(len(await self.plays()), 1)

    async def test_two_days_are_two_plays(self):
        await self.mark(self.FILM, marks.On(date(2026, 2, 27)))
        await self.mark(self.FILM, marks.On(date(2026, 2, 28)))
        await self.mark(self.FILM, marks.NOW)
        self.assertEqual(len(await self.plays()), 3)

    async def test_a_real_time_61_minutes_after_another_is_still_a_second_viewing(self):
        await self.mark(self.FILM, marks.At(NOW - 3660))
        again = await self.mark(self.FILM, marks.At(NOW))
        self.assertEqual(len(again.inserted_ids), 1)
        self.assertEqual(len(await self.plays()), 2)

    async def test_the_day_is_the_viewers(self):
        """02:00 UTC on 2 March is the evening of 1 March in New York."""
        settings = Settings(timezone="America/New_York")
        evening = _at("2026-03-02T02:00:00Z")
        with mock.patch.object(db, "now", lambda: evening + 60), \
                mock.patch("app.clock.today", lambda: date(2026, 3, 2)):
            await marks.mark(self.user_id, self.FILM, marks.At(evening), settings=settings)
            same = await marks.mark(self.user_id, self.FILM, marks.On(self.MARCH_1),
                                    settings=settings)
            next_day = await marks.mark(self.user_id, self.FILM, marks.On(date(2026, 3, 2)),
                                        settings=settings)
        self.assertEqual(same.refused[0].why, marks.ALREADY_MARKED)
        self.assertEqual(len(next_day.inserted_ids), 1)

    def test_only_a_day_reads_as_one(self):
        self.assertTrue(marks.names_a_day(marks.day_instant(self.MARCH_1)))
        self.assertFalse(marks.names_a_day(NOW))


class AnAirDateIsADayOnlyWithoutATimeTests(MarkTestCase):
    """An air date stated as a day is a day; one stated with its time is the
    broadcast's real moment, and keeps the hour rule."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await descriptions.store(Source.TMDB, "show", "700", _answer(
            "tmdb", 700, 1, episodes=[(1, "2026-03-01T02:00:00Z"), (2, "2026-03-01")]),
            asked_season=1, tz=ZoneInfo("UTC"))

    async def test_a_dated_air_date_then_just_now_that_day_is_one_play(self):
        await self.mark(self.episodes(2), marks.AIRED)
        now = await self.mark(self.episodes(2), marks.NOW)
        self.assertEqual(now.refused[0].why, marks.ALREADY_MARKED)

    async def test_a_timed_air_date_then_just_now_hours_later_is_two(self):
        await self.mark(self.episodes(1), marks.AIRED)
        now = await self.mark(self.episodes(1), marks.NOW)
        self.assertEqual(len(now.inserted_ids), 1)


class ThePlayIdTests(MarkTestCase):
    async def test_a_films_id_is_the_one_every_hand_added_film_was_stored_with(self):
        """Spelled out literally rather than through marks.play_id, so a change to
        the spelling fails here: every film already stored names its play this
        way, and a new spelling would make each one a second viewing."""
        noon = marks.day_instant(date(2026, 2, 14))
        await self.mark(marks.Film(FILM, {"tmdb": 603}), marks.On(date(2026, 2, 14)))
        (row,) = await self.plays()
        self.assertEqual(row[0], str(uuid.uuid5(
            uuid.NAMESPACE_URL, f"distrakt-hand-play:movie:tmdb:603@{noon}")))

    async def test_a_film_stored_before_this_function_is_the_same_play(self):
        noon = marks.day_instant(date(2026, 2, 14))
        stored = str(uuid.uuid5(uuid.NAMESPACE_URL, f"distrakt-hand-play:{FILM}@{noon}"))
        await db.execute(
            "INSERT INTO watch_plays (user_id, source, play_id, media, title_key, watched_at, "
            "fresh) VALUES (?, ?, ?, 'movie', ?, ?, 0)", (self.user_id, LOCAL, stored, FILM, noon))
        marked = await self.mark(marks.Film(FILM, {"tmdb": 603}), marks.On(date(2026, 2, 14)))
        self.assertEqual(marked.inserted_ids, ())
        self.assertEqual([r[0] for r in await self.plays()], [stored])

    def test_an_episodes_id_names_its_coordinate_and_its_instant(self):
        self.assertEqual(marks.play_id(SHOW, marks.Item(2, 5), 100), str(uuid.uuid5(
            uuid.NAMESPACE_URL, f"distrakt-hand-play:{SHOW}:S2E5@100")))
        self.assertEqual(marks.play_id(SHOW, marks.Item(2, 5), None), str(uuid.uuid5(
            uuid.NAMESPACE_URL, f"distrakt-hand-play:{SHOW}:S2E5@unknown")))


def _answer(source: str, own_id: int, season, *, episodes=(), first_aired="") -> dict:
    """A service's description in DetailPort's key set."""
    return {
        "title": "T", "year": 2026, "overview": "", "season_overview": "", "status": "",
        "network": "", "country": "", "language": "", "anime_type": "",
        "release_types_by_country": {}, "ids": {source: own_id}, "poster": "",
        "runtime": None, "genres": [], "genre_slugs": [], "rating": None,
        "imdb_rating": None, "certification": "", "videos": [], "first_aired": first_aired,
        "homepage": "", "season": season, "season_title": "", "season_count": 1, "cast": [],
        "logo": "", "collection": {}, "next_episode": None, "season_videos": [],
        "episodes": [{"number": n, "title": "", "first_aired": aired, "rating": None,
                      "overview": "", "episode_type": "", "runtime": None}
                     for n, aired in episodes]}


class OnItsAirDateTests(MarkTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await descriptions.store(Source.TMDB, "show", "700", _answer(
            "tmdb", 700, 1, episodes=[(1, "2026-01-05T02:00:00Z"), (2, "2026-01-12"),
                                      (3, ""), (4, "2026-06-01T02:00:00Z")]),
            asked_season=1, tz=ZoneInfo("UTC"))

    async def test_each_episode_is_filed_at_its_own_air_time(self):
        marked = await self.mark(self.episodes(1, 2, 3, 4), marks.AIRED)
        self.assertEqual([r[4] for r in await self.plays()],
                         [_at("2026-01-05T02:00:00Z"), _at("2026-01-12T12:00:00Z")])
        self.assertEqual([(r.item.number, r.why) for r in marked.refused],
                         [(3, marks.NO_AIR_DATE), (4, marks.NOT_AIRED)])

    async def test_a_season_nobody_described_is_refused_whole(self):
        marked = await self.mark(self.episodes(1, season=2), marks.AIRED)
        self.assertEqual([r.why for r in marked.refused], [marks.NO_AIR_DATE])

    async def test_the_plays_ids_do_not_depend_on_when(self):
        """Every id the store knows is asked for the air date alone: the play
        registers the target's own ids whichever way "when" was said."""
        from app.metadata import identity, plays as stored_plays
        written = []
        real_upsert = stored_plays.upsert

        async def upsert(user_id, source, plays, *, news):
            written.extend(plays)
            return await real_upsert(user_id, source, plays, news=news)

        async def every_id(media, ids, *, key=None):
            return {**ids, "trakt": 7001}

        with mock.patch.object(stored_plays, "upsert", upsert), \
                mock.patch.object(identity, "every_id", every_id):
            await self.mark(self.episodes(1), marks.AIRED)
            await self.mark(self.episodes(2), marks.NOW)
        self.assertEqual([dict(play.ids) for play in written], [{"tmdb": 700}, {"tmdb": 700}])

    async def test_a_film_is_filed_at_its_release(self):
        await descriptions.store(Source.TMDB, "movie", "603",
                                 _answer("tmdb", 603, None, first_aired="1999-03-31"),
                                 asked_season=None, tz=ZoneInfo("UTC"))
        await self.mark(marks.Film(FILM, {"tmdb": 603}), marks.AIRED)
        self.assertEqual([r[4] for r in await self.plays()], [_at("1999-03-31T12:00:00Z")])


class BetweenViewingsTests(MarkTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await store_watches(self.user_id, "show:tmdb:800",
                            {1: {1: "2026-02-01T20:00:00Z", 2: "2026-02-03T20:00:00Z"}})
        rows = await db.fetch_all(
            "SELECT play_id, number FROM watch_plays WHERE user_id = ? ORDER BY number",
            (self.user_id,))
        self.first, self.second = (marks.PlayRef("trakt", r["play_id"]) for r in rows)

    async def test_between_two_viewings_is_their_midpoint(self):
        await self.mark(self.episodes(1), marks.Between(self.first, self.second))
        self.assertEqual([r[4] for r in await self.plays()], [_at("2026-02-02T20:00:00Z")])

    async def test_after_the_latest_is_a_minute_after_it(self):
        await self.mark(self.episodes(1), marks.Between(self.second))
        self.assertEqual([r[4] for r in await self.plays()], [_at("2026-02-03T20:01:00Z")])

    async def test_another_viewers_play_is_refused(self):
        other = await make_user("someone else")
        marked = await self.mark(self.episodes(1), marks.Between(self.first, self.second),
                                 user_id=other)
        self.assertEqual([r.why for r in marked.refused], [marks.VIEWING_GONE])
        self.assertEqual(await self.plays(other), [])


class AMarkWritesAFixedCountTests(MarkTestCase):
    async def test_ten_episodes_and_a_hundred_take_the_same_statements(self):
        # The title is registered by its first play, a statement the next marks
        # do not need: made first, so the two compared are like for like.
        await self.mark(self.episodes(1, season=3), marks.NOW)
        counts = []
        for season, many in ((1, 10), (2, 100)):
            with statements_per_transaction() as each:
                await self.mark(self.episodes(*range(1, many + 1), season=season), marks.NOW)
            counts.append(each)
        self.assertEqual(counts[0], counts[1])
        self.assertEqual(len(await self.plays()), 111)
