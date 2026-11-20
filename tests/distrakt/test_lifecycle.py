"""What a season's record becomes as its life proceeds.

Every transition in app/distrakt/lifecycle.py, driven directly rather than
through a route: which table a season is in after each step, which month a
verdict lands on, and what survives a migration.

NOTHING IS PATCHED HERE, and that is itself part of what is under test. The
transitions are derived from facts a caller already holds — the season lookup's
air dates, the watch history's completion dates — so a test that had to patch a
fetch would mean one of them had started reaching for something. The one
transition that needs a provider is HANDED one, which is why a reopening is
tested with a plain callable that counts how often it was asked: how many lookups
a reopening costs is part of the rule, and a countable argument is how a test can
say so.

Every month is DERIVED FROM THE CLOCK. These rules compare a month key against
today, so a written-out "2026-08" would be a different distance from today every
month and would test the wrong rule most of them.
"""
from __future__ import annotations

import unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app import clock, db, distrakt
from app.config import Settings
from app.distrakt import discord_fmt, lifecycle, live, store, watch_history
from app.providers.base import ItemKey

from tests.support import migrated_db


def _key(tid: int) -> ItemKey:
    """The identity a fixture's numeric id is filed under. Its tmdb wins the
    identity waterfall, so a test can name a season without spelling the triple
    out and still be reading what the store actually keyed the row on."""
    return ItemKey("show", "tmdb", str(tid))


def _ids(tid: int) -> dict:
    return {"trakt": tid, "tmdb": tid, "slug": f"slug-{tid}"}


def _show(tid: int, season: int = 1, *, kind=None, watched: int = 0, total: int = 8,
          started: bool = True, finished: bool = False, cadence: str = "Mon",
          **extra) -> dict:
    """One season in the flat shape a live pass produces: the stored record's
    fields plus what the provider says about it right now."""
    show = {
        "media": "show", "ids": _ids(tid), "match_source": "tmdb",
        "match_id": str(tid), "key": str(_key(tid)),
        "season": season, "title": f"Show {tid}",
        "network": "Net", "watched": watched, "total": total, "cadence": cadence,
        "premiere": "1/6", "finale": "3/1" if finished else None,
        "started_airing": started, "finished_airing": finished,
        # A live pass's answer, so told it is known (discord_fmt.season_known).
        discord_fmt.SEASON_KNOWN: True,
    }
    if kind is not None:
        show["kind"] = str(kind)
    show.update(extra)
    return show


def _live_key(tid: int, season: int = 1) -> tuple[str, int]:
    return (str(_key(tid)), season)


def _month_back(count: int) -> str:
    """The key of the month `count` months before the one in progress. Derived
    from the clock so "an earlier month" keeps meaning that after the calendar
    rolls; count=0 is the month in progress."""
    today = clock.today()
    total = today.year * 12 + (today.month - 1) - count
    return store.month_key(total // 12, total % 12 + 1)


class LifecycleTestCase(unittest.IsolatedAsyncioTestCase):
    """Fresh database, one tracker user, and the months named relative to
    today."""

    async def asyncSetUp(self):
        migrated_db("lifecycle")
        self.this_month = _month_back(0)
        self.last_month = _month_back(1)
        now = db.now()
        result = await db.execute(
            "INSERT INTO users (username, is_admin, calendar_approved, distrakt_approved, "
            "created_at, updated_at) VALUES ('tracker', 1, 1, 1, ?, ?)", (now, now))
        self.user_id = result.lastrowid
        # THE TWO MONTHS THESE TESTS SETTLE ONTO ARE TRACKED, because a settle no
        # longer CREATES a month that does not exist (lifecycle.finish_if_done). A
        # fixture that leaves them absent is describing an account that never
        # tracked the month its own history is about, which is a different case
        # and has its own tests — see the class about a finish dated to an
        # untracked month.
        for month in (self.this_month, self.last_month):
            await store.save_month(self.user_id, store.new_month_doc(month))

    async def asyncTearDown(self):
        db.close_thread_connection()

    async def listed_kinds(self) -> dict[tuple[str, int], str]:
        return {(r["key"], r["season"]): r["kind"]
                for r in await store.user_records(self.user_id)}

    async def month_kinds(self, month: str) -> dict[tuple[str, int], str]:
        return {(r["key"], r["season"]): r["kind"]
                for r in await store.month_records(self.user_id, month)}


class WhichListASeasonIsOnTests(LifecycleTestCase):
    """Keeping up with something and being behind on it are two states of one
    row, and which one it is comes from the air dates already in hand."""

    def test_a_season_still_airing_weekly_is_kept_up_with(self):
        self.assertEqual(lifecycle.listed_kind(_show(1)), store.RecordKind.KEEPUP)

    def test_a_season_that_has_finished_airing_is_caught_up_on(self):
        self.assertEqual(lifecycle.listed_kind(_show(1, finished=True)),
                         store.RecordKind.CATCHUP)

    def test_a_binge_release_is_caught_up_on_from_the_start(self):
        """The whole season lands at once, so there is no pace to keep — it is a
        pile from the day it arrives, however recent that is."""
        self.assertEqual(lifecycle.listed_kind(_show(1, cadence="b")),
                         store.RecordKind.CATCHUP)

    def test_a_binge_release_still_weeks_away_is_not_a_pile_to_get_through(self):
        """Its cadence is 'b' from the moment the date is known, so reading the
        cadence alone offered a season to catch up on before a single episode of
        it existed — it turned up under Cleanup with its start date still ahead."""
        self.assertEqual(lifecycle.listed_kind(_show(1, cadence="b", started=False)),
                         store.RecordKind.KEEPUP)

    def test_a_season_whose_length_is_unknown_is_never_finished(self):
        """A lookup that could not say how long the season is must not read as a
        season with nothing in it — that would complete every title the provider
        was briefly unable to answer about."""
        self.assertFalse(lifecycle.is_finished(_show(1, watched=0, total=0)))
        self.assertTrue(lifecycle.is_finished(_show(1, watched=8, total=8)))

    async def test_the_finale_airing_moves_the_row_rather_than_adding_one(self):
        await lifecycle.follow(self.user_id, _show(1))
        self.assertEqual(await self.listed_kinds(),
                         {_live_key(1): store.RecordKind.KEEPUP})

        await lifecycle.follow(self.user_id, _show(1, finished=True))
        self.assertEqual(await self.listed_kinds(),
                         {_live_key(1): store.RecordKind.CATCHUP})


class APremiereThatStartsAiringTests(LifecycleTestCase):
    """The first episode airing copies the season onto the viewer's list, and the
    month keeps its announcement."""

    async def _announce(self, tid: int, season: int = 1) -> None:
        await store.add_month_record(self.user_id, self.this_month, _show(
            tid, season, kind=store.premiere_kind(season), started=False, total=0))

    async def test_it_joins_the_list_and_the_premiere_record_stays(self):
        await self._announce(1)
        shape = await lifecycle.advance(
            self.user_id, self.this_month,
            premieres=[_show(1, kind=store.RecordKind.SERIES_PREMIERE, started=True)],
            listed=[], completed_on={})

        self.assertEqual(await self.listed_kinds(),
                         {_live_key(1): store.RecordKind.KEEPUP})
        self.assertEqual(await self.month_kinds(self.this_month),
                         {_live_key(1): store.RecordKind.SERIES_PREMIERE})
        self.assertEqual([s["key"] for s in shape.series_premieres], [str(_key(1))])
        self.assertEqual([s["key"] for s in shape.listed], [str(_key(1))])

    async def test_a_season_that_has_not_aired_stays_only_an_announcement(self):
        await self._announce(2, season=2)
        shape = await lifecycle.advance(
            self.user_id, self.this_month,
            premieres=[_show(2, 2, kind=store.RecordKind.SEASON_PREMIERE, started=False)],
            listed=[], completed_on={})

        self.assertEqual(await self.listed_kinds(), {})
        self.assertEqual([s["key"] for s in shape.season_premieres], [str(_key(2))])
        self.assertEqual(shape.series_premieres, [])

    async def test_an_unaired_season_the_month_announces_comes_off_the_list(self):
        """A season on the list that has not started airing is in the wrong place:
        the list is what the viewer is in the MIDDLE of, and nothing has aired to
        be in the middle of. Held in both, it renders twice — once under its
        announcement and again under Keepup or Cleanup."""
        await self._announce(3)
        await lifecycle.follow(self.user_id, _show(3, started=False))
        self.assertEqual(await self.listed_kinds(), {_live_key(3): "keepup"})

        shape = await lifecycle.advance(
            self.user_id, self.this_month,
            premieres=[_show(3, kind=store.RecordKind.SERIES_PREMIERE, started=False)],
            listed=[_show(3, started=False)], completed_on={})

        self.assertEqual(await self.listed_kinds(), {},
                         "it stayed on the list as well as in the announcement")
        self.assertEqual(shape.listed, [])
        # Off the list, NOT off the page: the announcement still carries it.
        self.assertEqual([s["key"] for s in shape.series_premieres], [str(_key(3))])

    async def test_an_unaired_season_becomes_this_months_announcement(self):
        """The case a split cannot decide and a load can. Nothing announces it
        yet, but the live pass has just been told when it premieres — and that
        date falls in this month — so the month files it as its own announcement
        rather than leaving it sitting on the list as work in hand."""
        this_month_number = store.parse_month_key(self.this_month)[1]
        unaired = _show(4, started=False, premiere=f"{this_month_number}/20")
        await lifecycle.follow(self.user_id, unaired)
        self.assertEqual(await self.listed_kinds(), {_live_key(4): "keepup"})

        shape = await lifecycle.advance(
            self.user_id, self.this_month, premieres=[],
            listed=[unaired], completed_on={})

        self.assertEqual(await self.listed_kinds(), {},
                         "it was left on the list as something in hand")
        self.assertEqual(await self.month_kinds(self.this_month),
                         {_live_key(4): store.RecordKind.SERIES_PREMIERE})
        self.assertEqual([s["key"] for s in shape.series_premieres], [str(_key(4))])
        self.assertEqual(shape.listed, [])

    async def test_an_unaired_season_belonging_to_another_month_is_left_alone(self):
        """No rule here may make a row vanish. This month does not announce it and
        its premiere falls elsewhere, so the list is the only thing holding it —
        taking it off would remove it from the page rather than move it."""
        other = (store.parse_month_key(self.this_month)[1] % 12) + 1
        stray = _show(5, started=False, premiere=f"{other}/20")
        await lifecycle.follow(self.user_id, stray)
        shape = await lifecycle.advance(
            self.user_id, self.this_month, premieres=[],
            listed=[stray], completed_on={})

        self.assertEqual(await self.listed_kinds(), {_live_key(5): "keepup"})
        self.assertEqual([s["key"] for s in shape.listed], [str(_key(5))])
        self.assertEqual(await self.month_kinds(self.this_month), {})

    async def test_a_load_writes_nothing_onto_the_premiere_record(self):
        """What a premiere's season turned out to be is the title store's, laid
        on as the month is drawn: a load whose answer differs from what the
        record was filed with leaves the record exactly as it was."""
        await self._announce(3)
        before, = await store.month_records(self.user_id, self.this_month)
        shape = await lifecycle.advance(
            self.user_id, self.this_month,
            premieres=[_show(3, kind=store.RecordKind.SERIES_PREMIERE, total=12,
                             watched=9, started=False)],
            listed=[], completed_on={})

        after, = await store.month_records(self.user_id, self.this_month)
        self.assertEqual(after, before)
        self.assertEqual([s["total"] for s in shape.series_premieres], [0],
                         "the shape reported the answer rather than the record")


def _not_known(show: dict) -> dict:
    """`show` as a load draws it when nothing knows its season: no answer this
    load (its service could not be read) and no shape in the title store."""
    return {**show, **live.NOT_KNOWN}


class NotKnownIsNotFalseTests(LifecycleTestCase):
    """A season whose facts nothing knows right now moves nowhere. Its flags are
    None, and read as False they say "has not started": a season half watched
    would be filed back as the month's announcement, a catch-up moved to keep-up,
    or a season finished on a total nobody could confirm — because a service was
    down for one load."""

    def test_a_season_nothing_knows_keeps_its_kind(self):
        self.assertEqual(
            lifecycle.listed_kind(_not_known(_show(1, kind=store.RecordKind.CATCHUP))),
            store.RecordKind.CATCHUP)
        self.assertEqual(lifecycle.listed_kind(_not_known(_show(1))), store.RecordKind.KEEPUP)

    async def test_it_is_not_announced_moved_or_finished(self):
        this_month_number = store.parse_month_key(self.this_month)[1]
        # Every trigger at once: a premiere date in this month (announce
        # instead), a finished viewing dated to a tracked month (finish), and a
        # catch-up kind its absent flags would turn into keep-up.
        listed = _show(1, kind=store.RecordKind.CATCHUP, watched=8, total=8,
                       premiere=f"{this_month_number}/2", finished=True)
        await lifecycle.follow(self.user_id, listed)
        self.assertEqual(await self.listed_kinds(), {_live_key(1): "catchup"})

        shape = await lifecycle.advance(
            self.user_id, self.this_month, premieres=[],
            listed=[_not_known({**listed, "premiere": f"{this_month_number}/2"})],
            completed_on={_live_key(1): f"{self.this_month}-14"})

        self.assertEqual(await self.listed_kinds(), {_live_key(1): "catchup"})
        self.assertEqual(await self.month_kinds(self.this_month), {})
        row, = shape.listed
        self.assertIsNone(row["started_airing"], "not known was written down as an answer")

    async def test_a_premiere_nothing_knows_is_not_copied_onto_the_list(self):
        await store.add_month_record(self.user_id, self.this_month, _show(
            2, kind=store.RecordKind.SERIES_PREMIERE, started=False, total=0))
        await lifecycle.advance(
            self.user_id, self.this_month,
            premieres=[_not_known(_show(2, kind=store.RecordKind.SERIES_PREMIERE))],
            listed=[], completed_on={})
        self.assertEqual(await self.listed_kinds(), {})

    async def test_the_same_season_known_not_started_still_transitions(self):
        """The guard is about None, not about False: a season an answer says has
        not started is filed as its month's announcement, as it always was."""
        this_month_number = store.parse_month_key(self.this_month)[1]
        unaired = _show(3, started=False, premiere=f"{this_month_number}/20")
        await lifecycle.follow(self.user_id, unaired)

        await lifecycle.advance(self.user_id, self.this_month, premieres=[],
                                listed=[unaired], completed_on={})

        self.assertEqual(await self.listed_kinds(), {})
        self.assertEqual(await self.month_kinds(self.this_month),
                         {_live_key(3): store.RecordKind.SERIES_PREMIERE})

    async def test_the_same_season_known_finished_is_finished(self):
        await lifecycle.follow(self.user_id, _show(4, watched=8, total=8, finished=True))
        await lifecycle.advance(
            self.user_id, self.this_month, premieres=[],
            listed=[_show(4, kind=store.RecordKind.CATCHUP, watched=8, total=8,
                          finished=True)],
            completed_on={_live_key(4): f"{self.this_month}-14"})
        self.assertEqual(await self.month_kinds(self.this_month),
                         {_live_key(4): store.RecordKind.COMPLETED})


def _raw(show: dict) -> dict:
    """`show` as storage hands it over: its flags, if any, but no marker — a
    record no answer or overlay has touched."""
    return {name: value for name, value in show.items()
            if name != discord_fmt.SEASON_KNOWN}


class ARawRecordIsNotKnownTests(LifecycleTestCase):
    """KNOWN IS SOMETHING A SHOW IS TOLD. A record with no marker — however its
    flags read — decides nothing: a missing `started_airing` read as known was
    "not started", the misreading the not-known guard exists to stop."""

    def test_listed_kind_keeps_its_kind(self):
        self.assertEqual(lifecycle.listed_kind(_raw(_show(
            1, kind=store.RecordKind.CATCHUP, started=False))), store.RecordKind.CATCHUP)
        self.assertEqual(lifecycle.listed_kind(_raw(_show(1, finished=True))),
                         store.RecordKind.KEEPUP)
        self.assertEqual(lifecycle.listed_kind({"kind": "completed"}),
                         store.RecordKind.KEEPUP)

    async def test_follow_keeps_its_kind(self):
        await lifecycle.follow(self.user_id, _show(1, kind=store.RecordKind.CATCHUP,
                                                   finished=True))
        await lifecycle.follow(self.user_id, _raw(_show(1, kind=store.RecordKind.CATCHUP,
                                                        started=False)))
        self.assertEqual(await self.listed_kinds(), {_live_key(1): "catchup"})

    async def test_advance_neither_announces_moves_nor_finishes_it(self):
        this_month_number = store.parse_month_key(self.this_month)[1]
        listed = _show(1, kind=store.RecordKind.CATCHUP, watched=8, total=8,
                       premiere=f"{this_month_number}/2", finished=True)
        await lifecycle.follow(self.user_id, listed)
        await lifecycle.advance(
            self.user_id, self.this_month, premieres=[],
            listed=[_raw({**listed, "started_airing": None})],
            completed_on={_live_key(1): f"{self.this_month}-14"})
        self.assertEqual(await self.listed_kinds(), {_live_key(1): "catchup"})
        self.assertEqual(await self.month_kinds(self.this_month), {})

    async def test_a_raw_premiere_is_not_copied_onto_the_list(self):
        await lifecycle.advance(
            self.user_id, self.this_month,
            premieres=[_raw(_show(2, kind=store.RecordKind.SERIES_PREMIERE))],
            listed=[], completed_on={})
        self.assertEqual(await self.listed_kinds(), {})


class EveryProducerStampsKnownTests(unittest.IsolatedAsyncioTestCase):
    """Where season facts are PRODUCED, the show is told it is known — so a new
    producer that forgets fails here, not by filing a season wrongly."""

    ANSWER = {"season": 1, "total": 8, "cadence": "Mon", "premiere": "1/6", "finale": None,
              "started_airing": True, "finished_airing": False, "air_dates": []}

    async def test_the_season_lookup_stamps_its_answer(self):
        from unittest import mock
        from app.providers import detail_source
        answerer = mock.Mock(source="tmdb")
        with mock.patch.object(live, "detail_source", return_value="tmdb"),                 mock.patch.object(detail_source, "choose", return_value=answerer),                 mock.patch.object(detail_source, "for_season",
                                  mock.AsyncMock(return_value=(answerer, dict(self.ANSWER)))):
            got = await live.season_detail(Settings(), {"season": 1, "ids": {"tmdb": 1}})
        self.assertTrue(discord_fmt.season_known(got))

    async def test_a_lookup_nobody_could_answer_is_not_known(self):
        from unittest import mock
        with mock.patch.object(live, "detail_source", return_value=None):
            got = await live.season_detail(Settings(), {"season": 1, "ids": {}})
        self.assertFalse(discord_fmt.season_known(got))
        self.assertIsNone(got["started_airing"])

    def test_facts_of_and_the_live_merge_stamp_known(self):
        self.assertTrue(discord_fmt.season_known(live.facts_of(self.ANSWER)))
        self.assertFalse(discord_fmt.season_known(live.facts_of(None)))
        merged = live._merge_available(_show(1), dict(self.ANSWER), {}, Settings())
        self.assertTrue(discord_fmt.season_known(merged))

    def test_the_answered_half_of_month_facts_stamps_known(self):
        answered = live.answered_facts([live._merge_available(_show(1), dict(self.ANSWER),
                                                              {}, Settings())])
        self.assertTrue(all(discord_fmt.season_known(f) for f in answered.values()))


class TheViewerFinishesItTests(LifecycleTestCase):
    """Finishing takes the season off the list and onto the month the WATCH
    HISTORY dates it to — never the month on screen."""

    async def test_it_lands_on_the_month_the_history_names(self):
        await lifecycle.follow(self.user_id, _show(1, watched=8, total=8))
        await lifecycle.advance(
            self.user_id, self.this_month, premieres=[],
            listed=[_show(1, kind=store.RecordKind.CATCHUP, watched=8, total=8,
                          finished=True)],
            completed_on={_live_key(1): f"{self.last_month}-14"})

        self.assertEqual(await self.listed_kinds(), {})
        self.assertEqual(await self.month_kinds(self.last_month),
                         {_live_key(1): store.RecordKind.COMPLETED})
        self.assertEqual(await self.month_kinds(self.this_month), {})

    async def test_the_month_it_lands_on_is_the_one_this_month_reports(self):
        """Finished during the month being read, so this is one of its own
        verdicts and the shape it hands back says so."""
        await lifecycle.follow(self.user_id, _show(2, watched=8, total=8))
        shape = await lifecycle.advance(
            self.user_id, self.this_month, premieres=[],
            listed=[_show(2, kind=store.RecordKind.KEEPUP, watched=8, total=8)],
            completed_on={_live_key(2): f"{self.this_month}-02"})

        self.assertEqual([s["key"] for s in shape.settled], [str(_key(2))])
        self.assertEqual(shape.listed, [])

    async def test_a_finish_with_no_date_leaves_the_season_where_it_is(self):
        """"Finished, month unknown" would have to guess a month, and a completed
        record on the wrong one is worse than a season that lingers on the list."""
        await lifecycle.follow(self.user_id, _show(3, watched=8, total=8))
        shape = await lifecycle.advance(
            self.user_id, self.this_month, premieres=[],
            listed=[_show(3, kind=store.RecordKind.KEEPUP, watched=8, total=8)],
            completed_on={})

        self.assertEqual(list(await self.listed_kinds()), [_live_key(3)])
        self.assertEqual([s["key"] for s in shape.listed], [str(_key(3))])

    async def test_the_counts_it_settled_on_travel_with_the_verdict(self):
        await lifecycle.follow(self.user_id, _show(4, watched=6, total=6))
        await lifecycle.advance(
            self.user_id, self.this_month, premieres=[],
            listed=[_show(4, kind=store.RecordKind.CATCHUP, watched=6, total=6,
                          finished=True)],
            completed_on={_live_key(4): f"{self.this_month}-09"})

        record, = await store.month_records(self.user_id, self.this_month)
        self.assertEqual((record["watched"], record["total"]), (6, 6))


class TheViewerGivesUpTests(LifecycleTestCase):
    """Giving up is an ACT: it happens today, whichever month is on screen."""

    async def test_it_leaves_the_list_and_lands_on_the_month_it_is_given(self):
        await lifecycle.follow(self.user_id, _show(1, watched=2))
        record = await lifecycle.give_up(
            self.user_id, _show(1, watched=2), month=self.this_month,
            abandoned_form="`Show 1 S01 (2/8)`")

        self.assertEqual(record["kind"], store.RecordKind.ABANDONED)
        self.assertEqual(record["abandoned_form"], "`Show 1 S01 (2/8)`")
        self.assertEqual(await self.listed_kinds(), {})
        self.assertEqual(await self.month_kinds(self.this_month),
                         {_live_key(1): store.RecordKind.ABANDONED})

    async def test_a_season_that_was_never_on_the_list_is_still_given_up_on(self):
        """A premiere nobody ever started has no listed row to migrate, and
        refusing there would make the control do nothing on exactly the rows it is
        most often pressed on."""
        record = await lifecycle.give_up(
            self.user_id, _show(2, started=False, total=0), month=self.this_month,
            abandoned_form="`Show 2 S01 (0/0)`")

        self.assertEqual(record["kind"], store.RecordKind.ABANDONED)
        self.assertEqual(await self.month_kinds(self.this_month),
                         {_live_key(2): store.RecordKind.ABANDONED})

    async def test_a_month_that_premiered_it_holds_both_records(self):
        """Premiered and settled in the same month is two statements about that
        month, not a duplicate."""
        await store.add_month_record(self.user_id, self.this_month, _show(
            3, kind=store.RecordKind.SERIES_PREMIERE))
        await lifecycle.give_up(self.user_id, _show(3), month=self.this_month,
                                abandoned_form="`Show 3 S01 (0/8)`")

        kinds = sorted(r["kind"] for r in
                       await store.month_records(self.user_id, self.this_month))
        self.assertEqual(kinds, [store.RecordKind.ABANDONED,
                                 store.RecordKind.SERIES_PREMIERE])

    async def test_taking_it_back_migrates_it_and_the_month_row_does_not_survive(self):
        await lifecycle.follow(self.user_id, _show(4, watched=2, finished=True))
        await lifecycle.give_up(self.user_id, _show(4, watched=2, finished=True),
                                month=self.this_month, abandoned_form="`Show 4 S01 (2/8)`")

        restored = await lifecycle.take_back(self.user_id, _key(4), 1,
                                             month=self.this_month, settings=Settings())

        # BACK ON THE LIST, as the waiting kind: the abandoned record keeps no
        # copy of the season's air dates and the title store holds none either,
        # so the season is NOT KNOWN and claims nothing; the next load's answer
        # moves it between keepup and catchup (lifecycle.follow).
        self.assertEqual(restored["kind"], store.RecordKind.KEEPUP)
        self.assertEqual(await self.month_kinds(self.this_month), {},
                         "the month went on recording a verdict just withdrawn")

    async def test_taking_back_something_no_month_settled_says_so(self):
        self.assertIsNone(
            await lifecycle.take_back(self.user_id, _key(5), 1, month=self.this_month,
                                      settings=Settings()))


class WhereASeasonIsHeldTests(LifecycleTestCase):
    """The search order a watch-history reconciliation has to ask in: the
    viewer's own list, then this month's premieres, then back over what earlier
    months settled."""

    async def _find(self, tid: int):
        return await lifecycle.find_season(self.user_id, _key(tid), 1,
                                           month=self.this_month)

    async def test_the_viewers_own_list_answers_first(self):
        await lifecycle.follow(self.user_id, _show(1))
        placed = await self._find(1)
        self.assertEqual(placed.record["kind"], store.RecordKind.KEEPUP)
        self.assertIsNone(placed.month, "a viewer record was given a month")

    async def test_this_months_premieres_answer_next(self):
        await store.add_month_record(self.user_id, self.this_month,
                                     _show(2, kind=store.RecordKind.SERIES_PREMIERE))
        placed = await self._find(2)
        self.assertEqual(placed.record["kind"], store.RecordKind.SERIES_PREMIERE)
        self.assertEqual(placed.month, self.this_month)

    async def test_an_earlier_months_verdict_is_found_by_walking_back(self):
        await store.add_month_record(self.user_id, self.last_month,
                                     _show(3, kind=store.RecordKind.COMPLETED,
                                           watched=8))
        placed = await self._find(3)
        self.assertEqual(placed.record["kind"], store.RecordKind.COMPLETED)
        self.assertEqual(placed.month, self.last_month)

    async def test_nothing_anywhere_is_a_real_answer(self):
        """Not a failure: it is the case where guessing would cost a provider
        call for every unmatched episode of a viewing life."""
        self.assertIsNone(await self._find(4))

    async def test_the_list_wins_over_a_month_holding_the_same_season(self):
        await store.add_month_record(self.user_id, self.this_month,
                                     _show(5, kind=store.RecordKind.SERIES_PREMIERE))
        await lifecycle.follow(self.user_id, _show(5))
        placed = await self._find(5)
        self.assertIsNone(placed.month)

    async def test_a_verdict_the_month_under_way_reached_is_not_among_them(self):
        """THE BOUNDARY THE OTHER SEARCH EXISTS TO CROSS, pinned here so that
        widening it is a visibly failing test rather than a quiet change of what a
        play does. A reconciliation sets aside everything this month settled before
        it asks, so this search must not offer one back: a completed verdict handed
        to reconcile_history is reopened, and one reached from these very counts
        has nothing to withdraw."""
        await store.add_month_record(self.user_id, self.this_month,
                                     _show(6, kind=store.RecordKind.COMPLETED,
                                           watched=8))
        self.assertIsNone(await self._find(6))


class WhereARowThePageDrewIsHeldTests(LifecycleTestCase):
    """The page's own question, which covers one place more than a
    reconciliation's: what the month under way has already settled.

    A season finished this month has left the viewer's list, is not a premiere,
    and sits on a month the settled walk starts one step after — so all three of
    find_season's places miss it while the row is on screen with a modal to open.
    """

    async def _find(self, tid: int):
        return await lifecycle.find_shown_season(self.user_id, _key(tid), 1,
                                                 month=self.this_month)

    async def test_a_season_this_month_completed_is_found(self):
        await store.add_month_record(self.user_id, self.this_month,
                                     _show(1, kind=store.RecordKind.COMPLETED,
                                           watched=8))
        placed = await self._find(1)
        self.assertEqual(placed.record["kind"], store.RecordKind.COMPLETED)
        self.assertEqual(placed.month, self.this_month)

    async def test_a_season_this_month_was_given_up_on_is_found_too(self):
        """Both verdicts are rows the page draws, so both are rows the modal has
        to be able to answer about."""
        await store.add_month_record(self.user_id, self.this_month,
                                     _show(2, kind=store.RecordKind.ABANDONED))
        placed = await self._find(2)
        self.assertEqual(placed.record["kind"], store.RecordKind.ABANDONED)
        self.assertEqual(placed.month, self.this_month)

    async def test_an_earlier_months_verdict_still_answers(self):
        """The composition, not a replacement: everything the reconciliation
        search already found is still found, through that search."""
        await store.add_month_record(self.user_id, self.last_month,
                                     _show(3, kind=store.RecordKind.COMPLETED,
                                           watched=8))
        placed = await self._find(3)
        self.assertEqual(placed.month, self.last_month)

    async def test_the_viewers_own_list_still_answers_first(self):
        await lifecycle.follow(self.user_id, _show(4))
        self.assertIsNone((await self._find(4)).month)

    async def test_nothing_anywhere_is_still_a_real_answer(self):
        self.assertIsNone(await self._find(5))


class CountingLookup:
    """A season lookup that answers a fixed detail and counts how often it was
    asked. The counting IS the test in places: a reopening costs ONE lookup for
    the season, never one per episode watched of it."""

    def __init__(self, detail: dict | None = None):
        self.detail = detail or {}
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, record: dict, season: int) -> dict:
        self.calls.append((record["key"], season))
        return dict(self.detail)


def _play(tid: int, season: int = 1, number: int = 1, title: str = "") -> watch_history.EpisodePlay:
    """One episode play in the shape the history pull hands over — the identity,
    the episode, the title as the event spelled it, and the ids it carried.
    Nothing looked up."""
    return watch_history.EpisodePlay(_key(tid), season, number,
                                     title or f"Show {tid}",
                                     {"trakt": tid, "tmdb": tid})


class ASeasonThatTurnedOutNotToBeFinishedTests(LifecycleTestCase):
    """A season is completed on the episode count known at the time, and
    providers learn of more later. The watch history is the signal."""

    async def _settle(self, tid: int, month: str, *, watched: int = 8, total: int = 8):
        return await store.add_month_record(
            self.user_id, month, _show(tid, kind=store.RecordKind.COMPLETED,
                                       watched=watched, total=total, finished=True))

    async def _reconcile(self, plays, lookup):
        """The plays nothing could place, which is what most of these assert on.
        The questions a pull raises are `_questions`."""
        return (await self._questions(plays, lookup)).unknown

    async def _questions(self, plays, lookup):
        return await lifecycle.reconcile_history(
            self.user_id, plays, month=self.this_month, look_up=lookup,
            tz=ZoneInfo("UTC"))

    async def test_a_verdict_on_a_past_month_is_withdrawn_and_the_season_relisted(self):
        """E09 of a season recorded finished at eight: the season grew."""
        await self._settle(1, self.last_month)
        lookup = CountingLookup({"total": 10, "finished_airing": False, "cadence": "Mon"})
        self.assertEqual(await self._reconcile([_play(1, 1, 9)], lookup), [])
        self.assertEqual(await self.month_kinds(self.last_month), {},
                         "the month went on recording a verdict it no longer settled")
        listed = await store.find_user_record(self.user_id, _key(1), 1)
        self.assertEqual(listed["kind"], store.RecordKind.KEEPUP)
        self.assertEqual(listed["total"], 10, "the lookup's new total was not written")

    async def test_a_closed_month_gives_a_false_verdict_up_like_any_other(self):
        """THE ONE CARVE-OUT IN "A FROZEN MONTH IS NEVER RECOMPUTED", and it is a
        different claim from the rule it looks like it breaks. A closed month is
        not re-derived from today's watch history — that is what settling means —
        but this is not a re-derivation: the season is not one the month finished
        and never was, and the app only ever had half the episode list when it
        said so. Leaving the row on a frozen month would have it go on announcing
        a completion that did not happen, where nothing can reach it.

        Pinned separately because closing a month is the state every other test
        here leaves out, and a guard added to the migration for some other reason
        would pass all of them."""
        await self._settle(1, self.last_month)
        await store.set_month_closed(self.user_id, self.last_month)

        await self._reconcile([_play(1, 1, 9)], CountingLookup({"total": 10}))

        self.assertEqual(await self.month_kinds(self.last_month), {},
                         "a frozen month kept a completion that turned out not to be one")
        doc = await store.load_month(self.user_id, self.last_month)
        self.assertTrue(doc["closed"], "the month stopped being frozen as a side effect")
        # Back on the viewer's list, where they can get through what turned up.
        # WHICH of the two listed kinds it lands under is the air dates' business
        # and is pinned by the test above this one.
        listed = await store.find_user_record(self.user_id, _key(1), 1)
        self.assertIn(listed["kind"], {store.RecordKind.KEEPUP, store.RecordKind.CATCHUP})
        self.assertTrue(listed["came_back"])

    async def test_the_came_back_marker_is_what_survives_the_migration(self):
        """The completed record was the only thing that remembered the season had
        ever been finished, and it is gone. The flag is all that is left to draw
        the marker from."""
        await self._settle(1, self.last_month)
        await self._reconcile([_play(1, 1, 9)], CountingLookup({"total": 10}))
        self.assertTrue((await store.find_user_record(self.user_id, _key(1), 1))["came_back"])

    async def test_a_later_counts_write_does_not_dismiss_the_marker(self):
        """Only the viewer clears it. A routine refresh writing the row back
        without the flag must not do it for them."""
        await self._settle(1, self.last_month)
        await self._reconcile([_play(1, 1, 9)], CountingLookup({"total": 10}))
        await lifecycle.follow(self.user_id, _show(1, watched=9, total=10))
        self.assertTrue((await store.find_user_record(self.user_id, _key(1), 1))["came_back"])

    async def test_a_lookup_that_knows_of_nothing_more_leaves_the_counts_alone(self):
        """It may go straight back to being completed on the next transition, and
        that is the honest answer when nothing further is known to exist."""
        await self._settle(1, self.last_month, watched=8, total=8)
        await self._reconcile([_play(1, 1, 9)], CountingLookup())
        listed = await store.find_user_record(self.user_id, _key(1), 1)
        self.assertEqual((listed["watched"], listed["total"]), (8, 8))
        self.assertTrue(lifecycle.is_finished(listed))

    async def test_a_whole_seasons_worth_of_episodes_costs_one_lookup(self):
        await self._settle(1, self.last_month)
        lookup = CountingLookup({"total": 9})
        await self._reconcile([_play(1, 1, n) for n in range(1, 10)], lookup)
        self.assertEqual(lookup.calls, [(str(_key(1)), 1)])

    async def test_two_seasons_of_one_show_are_two_questions(self):
        await self._settle(1, self.last_month)
        await store.add_month_record(
            self.user_id, self.last_month,
            {**_show(1, 2, kind=store.RecordKind.COMPLETED, watched=8), "season": 2})
        lookup = CountingLookup({"total": 9})
        await self._reconcile([_play(1, 1, 9), _play(1, 2, 9)], lookup)
        self.assertEqual(lookup.calls, [(str(_key(1)), 1), (str(_key(1)), 2)])

    async def test_a_season_already_on_the_list_is_left_where_it_is(self):
        """It is already the right place for it, so there is nothing to move and
        nothing to ask a provider."""
        await lifecycle.follow(self.user_id, _show(1, watched=3))
        lookup = CountingLookup({"total": 10})
        self.assertEqual(await self._reconcile([_play(1)], lookup), [])
        self.assertEqual(lookup.calls, [])
        self.assertFalse((await store.find_user_record(self.user_id, _key(1), 1))["came_back"])

    async def test_this_months_premiere_is_left_to_the_ordinary_transitions(self):
        await store.add_month_record(self.user_id, self.this_month,
                                     _show(2, kind=store.RecordKind.SERIES_PREMIERE))
        lookup = CountingLookup({"total": 10})
        self.assertEqual(await self._reconcile([_play(2)], lookup), [])
        self.assertEqual(lookup.calls, [])
        self.assertIsNone(await store.find_user_record(self.user_id, _key(2), 1))

    async def test_a_season_given_up_on_is_offered_back_rather_than_taken_back(self):
        """Watching it again is a real signal but not proof of a changed mind the
        way an extra episode is proof a season grew: a completed record is a claim
        about the show that the play disproves, an abandoned one is a decision only
        the viewer can withdraw. Reopening it silently would fight the calendar
        too — the turn-away still stands — so it is asked about."""
        await store.add_month_record(self.user_id, self.last_month,
                                     _show(3, kind=store.RecordKind.ABANDONED))
        lookup = CountingLookup({"total": 10})
        questions = await self._questions([_play(3)], lookup)
        self.assertEqual([str(p.key) for p in questions.given_up], [str(_key(3))])
        self.assertEqual(questions.unknown, [],
                         "a season the tracker plainly knows about was raised as unknown")
        self.assertEqual(lookup.calls, [], "asking must cost no lookup")
        self.assertIsNone(await store.find_user_record(self.user_id, _key(3), 1))
        self.assertIn((str(_key(3)), 1), await self.month_kinds(self.last_month),
                      "the verdict was withdrawn without the viewer saying so")

    async def test_a_season_this_month_settled_is_left_entirely_alone(self):
        """The verdict was reached this month from these very counts, so there is
        nothing to withdraw — and it is plainly known, so there is nothing to ask
        the viewer about either."""
        await self._settle(4, self.this_month)
        lookup = CountingLookup({"total": 10})
        self.assertEqual(await self._reconcile([_play(4)], lookup), [])
        self.assertEqual(lookup.calls, [])
        self.assertIn((str(_key(4)), 1), await self.month_kinds(self.this_month))

    async def test_a_season_this_month_was_given_up_on_IS_offered_back(self):
        """REVERSED DELIBERATELY, and the reason the old expectation was written
        is worth keeping in view: it feared that a season given up on this morning
        would ask to be re-added this afternoon, on every load. What it actually
        produced was worse and was reported from a real tracker — give up on a
        season and watch an episode of it the same month, and nothing was ever
        offered, on that load or any later one, because the guard fired before
        anything asked whether the verdict was a completion or an abandonment.

        THE FEAR DOES NOT SURVIVE HOW PLAYS ARRIVE. `plays` is what one
        incremental sync folded in, not the whole history, so the episodes watched
        BEFORE the verdict do not come back round — only an episode watched after
        it raises this. And a question raised once is now stored and answerable
        (see store.open_prompt), so saying no to it ends it rather than leaving it
        to be re-derived every load, which is what "every load" was really about.

        The completion half of the same guard is unchanged and is asserted just
        below: re-watching something finished this month is still not a question.
        """
        await store.add_month_record(self.user_id, self.this_month,
                                     _show(5, kind=store.RecordKind.ABANDONED))
        lookup = CountingLookup({"total": 10})
        questions = await self._questions([_play(5)], lookup)
        self.assertEqual([str(p.key) for p in questions.given_up], [str(_key(5))])
        self.assertEqual(questions.unknown, [],
                         "a season the tracker holds a verdict on is not unknown")
        self.assertEqual(lookup.calls, [],
                         "offering it back must still cost no season lookup")

    async def test_the_second_pass_over_the_same_plays_writes_nothing(self):
        """Once a season has come back, a page load that sees the same plays must
        not rewrite it or ask again — the row is on the viewer's list now, which
        is the first thing the search asks."""
        await self._settle(1, self.last_month)
        first = CountingLookup({"total": 10})
        await self._reconcile([_play(1, 1, 9)], first)
        before = await store.find_user_record(self.user_id, _key(1), 1)

        again = CountingLookup({"total": 10})
        await self._reconcile([_play(1, 1, 9)], again)
        self.assertEqual(again.calls, [])
        self.assertEqual(await store.find_user_record(self.user_id, _key(1), 1), before)

    async def test_an_empty_pull_asks_nothing_and_reads_nothing(self):
        """The ordinary load: the activity beacon had not moved, so no history was
        fetched and there is nothing to reconcile."""
        lookup = CountingLookup({"total": 10})
        self.assertEqual(await self._reconcile([], lookup), [])
        self.assertEqual(lookup.calls, [])


def _stamp(offset_seconds: int = 0) -> str:
    """A play's watched_at, `offset_seconds` from now, as the services send it."""
    return datetime.fromtimestamp(db.now() + offset_seconds, timezone.utc) \
        .strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _dated(play: watch_history.EpisodePlay, watched_at: str) -> watch_history.EpisodePlay:
    return play._replace(watched_at=watched_at)


class ASeasonWatchedAgainTests(LifecycleTestCase):
    """An episode of a season an earlier month recorded finished, watched since.

    TWO OFFERS, NEITHER TAKEN UNASKED. A middle episode offers a re-watch; the
    finale offers to record the season completed again. What decided this is a
    real account: one episode watched again in July reopened a season finished in
    February, as if a season that grew."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await store.add_month_record(
            self.user_id, self.last_month,
            _show(1, kind=store.RecordKind.COMPLETED, watched=8, total=8, finished=True))

    async def _questions(self, plays, lookup=None):
        return await lifecycle.reconcile_history(
            self.user_id, plays, month=self.this_month,
            look_up=lookup or CountingLookup({"total": 8}), tz=ZoneInfo("UTC"))

    async def _standing(self):
        return await lifecycle.standing_questions(
            self.user_id, month=self.this_month, tz=ZoneInfo("UTC"))

    async def test_a_middle_episode_offers_a_rewatch_and_moves_nothing(self):
        lookup = CountingLookup({"total": 8})
        questions = await self._questions([_dated(_play(1, 1, 4), _stamp(-120))], lookup)
        self.assertEqual([(str(r.play.key), r.play.number, r.month, r.finale)
                          for r in questions.rewatched],
                         [(str(_key(1)), 4, self.last_month, False)])
        self.assertEqual(lookup.calls, [], "offering a re-watch must cost no lookup")
        self.assertIsNone(await store.find_user_record(self.user_id, _key(1), 1),
                          "the season went back on the list unasked")
        self.assertIn(_live_key(1), await self.month_kinds(self.last_month),
                      "the earlier month's verdict was withdrawn")

    async def test_four_episodes_in_one_pull_are_one_offer(self):
        plays = [_dated(_play(1, 1, n), _stamp(-400 + n)) for n in (2, 3, 4, 5)]
        questions = await self._questions(plays)
        self.assertEqual([r.play.number for r in questions.rewatched], [2],
                         "one offer per season, about where the re-watch began")
        self.assertEqual(len(await store.open_prompts(self.user_id)), 1)

    async def test_the_finale_offers_a_completion_instead(self):
        plays = [_dated(_play(1, 1, n), _stamp(-400 + n)) for n in (7, 8)]
        questions = await self._questions(plays)
        self.assertEqual([(r.play.number, r.finale) for r in questions.rewatched], [(8, True)])

    async def test_a_finale_after_an_unanswered_rewatch_offer_replaces_it(self):
        await self._questions([_dated(_play(1, 1, 3), _stamp(-800))])
        questions = await self._questions([_dated(_play(1, 1, 8), _stamp(-120))])
        self.assertEqual([(r.play.number, r.finale) for r in questions.rewatched], [(8, True)])

    async def test_a_play_from_the_month_that_finished_it_is_the_run_itself(self):
        """A sync can hand back the plays that finished the season — the cursor
        overlaps, a refresh re-reads — and those are what the record describes."""
        play = _dated(_play(1, 1, 8), f"{self.last_month}-20T20:00:00.000Z")
        self.assertEqual((await self._questions([play])).rewatched, [])
        self.assertEqual(await store.open_prompts(self.user_id), [])

    async def test_an_undated_play_cannot_show_it_is_a_rewatch(self):
        self.assertEqual((await self._questions([_play(1, 1, 4)])).rewatched, [])

    async def test_no_covers_those_plays_and_a_later_one_asks_again(self):
        """The watermark: declining settles the episodes watched so far, and
        watching more afterwards is new evidence."""
        await store.dismiss_prompt(self.user_id, _key(1), 1, store.DISMISSAL_HISTORY)
        await store.close_prompt(self.user_id, _key(1), 1)
        old = _dated(_play(1, 1, 4), _stamp(-120))
        self.assertEqual((await self._questions([old])).rewatched, [])
        new = _dated(_play(1, 1, 5), _stamp(3600))
        self.assertEqual([r.play.number for r in (await self._questions([old, new])).rewatched],
                         [5], "a later episode did not ask again, or an old one did")

    async def test_no_covers_the_plays_it_answered_not_a_moment_in_time(self):
        """MEASURED: a viewer declined a re-watch offer about E01, then logged E02,
        and Trakt stamped that play the same minute as E01's, before the refusal.
        Measured by the clock it read as answered and nothing asked. Measured by
        the plays the refusal answered, E02 is watching more."""
        answered = _stamp(-120)
        epoch = watch_history.watched_at_epoch(answered)
        await store.dismiss_prompt(self.user_id, _key(1), 1, store.DISMISSAL_HISTORY,
                                   covered={1: epoch, 3: epoch - 86400})
        await store.close_prompt(self.user_id, _key(1), 1)
        again = _dated(_play(1, 1, 1), answered)
        self.assertEqual((await self._questions([again])).rewatched, [],
                         "the play the refusal answered asked again")
        same_minute = _dated(_play(1, 1, 2), answered)
        self.assertEqual([r.play.number for r in (await self._questions([same_minute])).rewatched],
                         [2], "another episode stamped before the refusal stayed silent")

    async def test_a_later_play_of_an_answered_episode_asks_again(self):
        answered = _stamp(-120)
        epoch = watch_history.watched_at_epoch(answered)
        await store.dismiss_prompt(self.user_id, _key(1), 1, store.DISMISSAL_HISTORY,
                                   covered={4: epoch})
        await store.close_prompt(self.user_id, _key(1), 1)
        later = _dated(_play(1, 1, 4), _stamp(3600))
        self.assertEqual([r.play.number for r in (await self._questions([later])).rewatched], [4])

    async def test_what_a_refusal_answers_includes_the_play_that_asked(self):
        """The watch state may not hold the question's own play yet; the refusal
        is certainly about it, so it is folded in."""
        asked = {"number": 4, "watched_at": _stamp(-120)}
        covered = await lifecycle.plays_answered(self.user_id, _key(1), 1, asked)
        self.assertEqual(covered, {4: watch_history.watched_at_epoch(asked["watched_at"])})

    async def test_not_this_month_covers_the_month_and_lapses_with_it(self):
        await store.dismiss_prompt(self.user_id, _key(1), 1, store.DISMISSAL_MONTH)
        later_today = _dated(_play(1, 1, 5), _stamp(60))
        self.assertEqual((await self._questions([later_today])).rewatched, [],
                         "a play in the month the viewer put it off for asked anyway")
        next_month = _dated(_play(1, 1, 6), _stamp(40 * 86400))
        self.assertEqual([r.play.number for r in (await self._questions([next_month])).rewatched],
                         [6], "putting it off for a month lasted longer than the month")

    async def test_a_verdict_refusal_does_not_silence_a_rewatch(self):
        await store.dismiss_prompt(self.user_id, _key(1), 1, store.DISMISSAL_VERDICT)
        questions = await self._questions([_dated(_play(1, 1, 4), _stamp(-120))])
        self.assertEqual(len(questions.rewatched), 1)

    async def test_the_offer_survives_a_load_with_nothing_new(self):
        await self._questions([_dated(_play(1, 1, 4), _stamp(-120))])
        self.assertEqual([r.play.number for r in (await self._standing()).rewatched], [4])

    async def test_starting_the_rewatch_spends_the_offer(self):
        await self._questions([_dated(_play(1, 1, 4), _stamp(-120))])
        await lifecycle.follow(self.user_id, _show(1, watched=1))
        self.assertEqual((await self._standing()).rewatched, [])
        self.assertEqual(await store.open_prompts(self.user_id), [])

    async def test_recording_it_completed_this_month_spends_the_offer(self):
        await self._questions([_dated(_play(1, 1, 8), _stamp(-120))])
        await store.add_month_record(
            self.user_id, self.this_month,
            _show(1, kind=store.RecordKind.COMPLETED, watched=8, total=8, finished=True))
        self.assertEqual((await self._standing()).rewatched, [])


class AnEpisodeNothingKnowsAboutTests(LifecycleTestCase):
    """When the search runs out of data the play is handed back untouched, and
    nothing is looked up for it — that is the whole point of handing it back."""

    async def _reconcile(self, plays, lookup):
        """The plays nothing could place. A season the tracker holds a verdict on
        is a different question and is asserted on in its own class."""
        return (await lifecycle.reconcile_history(
            self.user_id, plays, month=self.this_month, look_up=lookup,
            tz=ZoneInfo("UTC"))).unknown

    async def test_it_comes_back_carrying_the_title_and_the_episode(self):
        lookup = CountingLookup({"total": 10})
        unknown = await self._reconcile([_play(9, 2, 5, "Something Else")], lookup)
        self.assertEqual([(str(p.key), p.season, p.number, p.title) for p in unknown],
                         [(str(_key(9)), 2, 5, "Something Else")])
        self.assertEqual(lookup.calls, [],
                         "a season lookup was paid for an episode nothing knows about")

    async def test_one_season_asks_once_however_many_episodes_were_watched(self):
        unknown = await self._reconcile(
            [_play(9, 2, n) for n in range(1, 6)], CountingLookup())
        self.assertEqual([(p.season, p.number) for p in unknown], [(2, 1)],
                         "the first play of the season is the one that carries on")

    async def test_it_is_reported_beside_a_season_that_did_reopen(self):
        await store.add_month_record(
            self.user_id, self.last_month,
            _show(1, kind=store.RecordKind.COMPLETED, watched=8))
        lookup = CountingLookup({"total": 10})
        unknown = await self._reconcile([_play(1, 1, 9), _play(9, 1, 1)], lookup)
        self.assertEqual([str(p.key) for p in unknown], [str(_key(9))])
        self.assertEqual(lookup.calls, [(str(_key(1)), 1)])

    async def test_it_carries_the_ids_the_event_named(self):
        """Saying yes to the row means looking the season up, and a lookup needs
        the id of the service being asked. The play is the last place those ids
        exist — it does not outlive the request that reported it."""
        unknown = await self._reconcile([_play(9, 2, 5)], CountingLookup())
        self.assertEqual(unknown[0].ids, {"trakt": 9, "tmdb": 9})

    async def test_a_season_already_declined_is_not_raised_again(self):
        """The row is re-derived from viewing every time viewing is read, so a
        refusal that was not written down would come straight back."""
        await store.dismiss_prompt(self.user_id, _key(9), 2)
        unknown = await self._reconcile([_play(9, 2, 5)], CountingLookup())
        self.assertEqual(unknown, [])

    async def test_declining_one_season_does_not_silence_another(self):
        await store.dismiss_prompt(self.user_id, _key(9), 2)
        unknown = await self._reconcile(
            [_play(9, 2, 5), _play(9, 3, 1), _play(11, 1, 1)], CountingLookup())
        self.assertEqual({(str(p.key), p.season) for p in unknown},
                         {(str(_key(9)), 3), (str(_key(11)), 1)})

    async def test_a_declined_season_is_not_offered_back_either(self):
        """One refusal covers both questions the page can ask: "nothing knows
        about this" and "you gave this up" are asked for different reasons, but no
        means the same thing to both."""
        await store.add_month_record(self.user_id, self.last_month,
                                     _show(3, kind=store.RecordKind.ABANDONED))
        await store.dismiss_prompt(self.user_id, _key(3), 1)
        questions = await lifecycle.reconcile_history(
            self.user_id, [_play(3)], month=self.this_month, look_up=CountingLookup(),
            tz=ZoneInfo("UTC"))
        self.assertEqual((questions.unknown, questions.given_up), ([], []))

    async def test_declining_says_nothing_about_a_season_later_recorded(self):
        """Declining to ADD a season is not a statement about what should happen
        if the tracker comes to hold it anyway — so the refusal is read only
        after the search has come up empty, never instead of it."""
        await store.dismiss_prompt(self.user_id, _key(1), 1)
        await store.add_month_record(
            self.user_id, self.last_month,
            _show(1, kind=store.RecordKind.COMPLETED, watched=8))
        lookup = CountingLookup({"total": 10})
        self.assertEqual(await self._reconcile([_play(1, 1, 9)], lookup), [])
        self.assertEqual(lookup.calls, [(str(_key(1)), 1)],
                         "a declined season that is now on record must still reopen")
        reopened = await store.find_user_record(self.user_id, _key(1), 1)
        self.assertIsNotNone(reopened, "the reopened season never reached the list")
        self.assertTrue(reopened["came_back"])


class WhatAMonthHandsItsReadersTests(LifecycleTestCase):
    """The four collections stay apart, and the two premiere kinds stay apart
    inside them."""

    async def test_the_two_premiere_kinds_are_never_one_list(self):
        shape = lifecycle.shape_of([
            _show(1, 1, kind=store.RecordKind.SERIES_PREMIERE),
            _show(2, 4, kind=store.RecordKind.SEASON_PREMIERE),
            _show(3, 1, kind=store.RecordKind.COMPLETED),
            _show(4, 1, kind=store.RecordKind.ABANDONED),
        ])
        self.assertEqual([s["match_id"] for s in shape.series_premieres], ["1"])
        self.assertEqual([s["match_id"] for s in shape.season_premieres], ["2"])
        self.assertEqual([s["match_id"] for s in shape.settled], ["3", "4"])
        self.assertEqual(shape.listed, [])
        self.assertEqual([s["match_id"] for s in shape.premieres()], ["1", "2"])

    async def test_a_month_that_is_not_under_way_has_no_viewer_list(self):
        """A month that is over settled its verdicts and one that has not begun
        has nothing in hand, so neither shows what the viewer is part-way
        through — even though the list itself is unchanged."""
        await lifecycle.follow(self.user_id, _show(1))
        await store.add_month_record(self.user_id, self.last_month,
                                     _show(2, kind=store.RecordKind.COMPLETED,
                                           watched=8))

        await store.add_month_record(self.user_id, self.last_month,
                                     _show(3, kind=store.RecordKind.SERIES_PREMIERE))

        shape = await lifecycle.announce(self.user_id, self.last_month)

        self.assertEqual(shape.listed, [])
        self.assertEqual([s["match_id"] for s in shape.settled], ["2"])
        self.assertEqual([s["match_id"] for s in shape.series_premieres], ["3"])
        self.assertEqual(len(await store.user_records(self.user_id)), 1)


class AFinishDatedToAnUntrackedMonthTests(LifecycleTestCase):
    """A completion the history dates to a month the account never tracked.

    THE REPORTED SHAPE: prior-year months appearing in a tracker that had never
    been pointed at them — open, unfrozen, holding one record nobody asked for and
    sitting years behind everything else. They were not created by VISITING them,
    which is where the search went first: the read path refuses to build a past
    month and does so correctly. They were created by an ordinary read of the
    month under way. The live pass noticed a season was finished, the watch
    history dated the last episode to 2022, and settling it there CREATED 2022,
    because the writes underneath open with an INSERT ... ON CONFLICT DO NOTHING.

    Filling a past month in is the backfill's job — it works months out from what
    was actually watched and writes them outright. A read of a different month is
    not allowed to do it as a side effect.
    """

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # LifecycleTestCase tracks this month and last. An untracked one has to be
        # further back than that, and it must stay untracked.
        self.untracked = _month_back(9)

    async def _finish_dated_to(self, month: str, trakt_id: int) -> None:
        await lifecycle.follow(self.user_id, _show(trakt_id, watched=8, total=8))
        await lifecycle.advance(
            self.user_id, self.this_month, premieres=[],
            listed=[_show(trakt_id, kind=store.RecordKind.CATCHUP, watched=8,
                          total=8, finished=True)],
            completed_on={_live_key(trakt_id): f"{month}-14"})

    async def test_the_month_is_not_created(self):
        await self._finish_dated_to(self.untracked, 41)
        self.assertNotIn(self.untracked, await store.list_months(self.user_id))

    async def test_the_season_stays_on_the_viewers_list(self):
        """The honest state: the tracker can see the completion and has nowhere
        it may record it. Settling is the viewer's to ask for."""
        await self._finish_dated_to(self.untracked, 42)
        self.assertEqual(list(await self.listed_kinds()), [_live_key(42)])

    async def test_no_verdict_is_filed_anywhere_else_instead(self):
        """Not re-dated onto the month being read either — that would put a
        verdict into a month the viewing had nothing to do with."""
        await self._finish_dated_to(self.untracked, 43)
        self.assertEqual(await self.month_kinds(self.this_month), {})
        self.assertEqual(await self.month_kinds(self.last_month), {})

    async def test_a_month_that_IS_tracked_still_takes_the_verdict(self):
        """The rule is about months the account never tracked, not about old
        months. One that exists — however far back, however empty — is a month
        the tracker knows, and settling onto it invents nothing."""
        await store.save_month(self.user_id, store.new_month_doc(self.untracked))
        await self._finish_dated_to(self.untracked, 44)
        self.assertEqual(await self.month_kinds(self.untracked),
                         {_live_key(44): store.RecordKind.COMPLETED})
        self.assertEqual(await self.listed_kinds(), {})
