"""The tracker with two services answering for one account.

The rule under test is stated in one sentence: where two services agree about a
season the viewer sees one number, and where they disagree the viewer sees BOTH,
each named. Nothing is unioned, averaged or picked, because the disagreement is
the honest part — one service received a play the other never did, and every way
of collapsing that asserts something neither of them said.

THE REGRESSION THAT MATTERS MOST IS AT THE BOTTOM OF THIS FILE: an account with
one linked service behaves exactly as it did before there could be two. It is
last because everything above it is what could break it.

THE OTHER REGRESSION IS THE LAST TWO CLASSES, and it is about what a service
being unreadable must NOT cost: an unreadable Simkl once erased every stored
Simkl season on the account and said nothing about it. Those two go deeper than
the rest of the file — through the real provider module, and over HTTP — because
what failed there was the composition of a dozen swallowed refusals into one
confident answer, which nothing shallower can reproduce.

No network. Both providers' sync modules are patched at the module object, which
is why the app calls across a package through the module rather than binding the
name at import — a name bound at import is a second reference no double reaches.
Where a test needs the real provider logic it patches one level lower, at the
transport's cached GET, and honours that function's contract exactly.
"""
from __future__ import annotations

import asyncio
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import assets, db, distrakt
from app.distrakt import (counts, discord_fmt, history_passes, lifecycle, live,
                          routes as distrakt_routes, store, watch_history as wh)
from app.providers.base import ItemKey, TitleFacts
from app.providers.simkl import SimklError
from tests.support import (AppTestCase, ORIGIN, mark_swept, migrated_db, store_watches,
                           tracker_month)

# What each account's request-scoped Settings looks like. A source is "linked"
# for the tracker exactly when this object carries a usable credential for it —
# see app/auth/viewer.py's settings_for_user, which is what puts one
# person's own tokens on it.
#
# THE CATALOGUE CREDENTIALS ARE THE OPERATOR'S AND ARE ON ALL THREE. What one
# viewer linked decides whose HISTORY can be read; whether a title's episode
# count can be looked up is the instance's client id and nobody's token (see
# live.detail_source, which skips a record whose only source is unconfigured).
# Keeping both true here is what leaves these tests measuring the account
# question they are about.
# TMDB's catalogue is OFF on all of them: these tests are about the two services
# that keep a watch history, and a TMDB that answered every season total would
# take the row out of the question they ask.
_CATALOGUE = {"trakt_catalogue_configured": True, "simkl_catalogue_configured": True,
              "tmdb_configured": False}
TRAKT_ONLY = SimpleNamespace(trakt_configured=True, simkl_configured=False, tmdb_account_configured=False, **_CATALOGUE)
SIMKL_ONLY = SimpleNamespace(trakt_configured=False, simkl_configured=True, tmdb_account_configured=False, **_CATALOGUE)
BOTH = SimpleNamespace(trakt_configured=True, simkl_configured=True, tmdb_account_configured=False, **_CATALOGUE)

LABELS = {"trakt": "Trakt", "simkl": "Simkl"}
ORDER = ("trakt", "simkl")

def KEY(tid) -> str:
    return f"show:tmdb:{tid}"


def _record(tid, season=1) -> dict:
    """A roster record naming the title to BOTH services, which is what lets each
    of them be asked about it with its own id."""
    return {"media": "show", "match_source": "tmdb", "match_id": str(tid),
            "season": season, "title": f"Show {tid}",
            "ids": {"trakt": tid, "simkl": tid, "tmdb": tid}}


def _episodes(*numbers) -> dict:
    return {n: "2026-07-0%d" % min(n, 9) for n in numbers}


class TwoSourceTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        migrated_db("two-sources")
        self.user_id = await self._account("viewer")

    async def _account(self, username: str) -> int:
        """A second (or third) account, so a test can put the same title in front
        of three different sets of linked services without one pass's stored rows
        answering for another's."""
        now = db.now()
        result = await db.execute(
            "INSERT INTO users (username, is_admin, calendar_approved, distrakt_approved, "
            "created_at, updated_at) VALUES (?, 1, 1, 1, ?, ?)", (username, now, now))
        return result.lastrowid

    async def asyncTearDown(self):
        db.close_thread_connection()

    async def _baseline(self, settings, records, *, trakt=None, simkl=None, unreadable=()):
        """Each service's history stored as its plays — {title id: {season:
        episodes}} — every service the settings link read whole, and the watch
        state a page would draw `records` from; `unreadable` the services a pass
        could not read this time."""
        for source, progress in (("trakt", trakt), ("simkl", simkl)):
            for tid, seasons in (progress or {}).items():
                await store_watches(self.user_id, KEY(tid), seasons, source,
                                    ids={source: tid})
            if getattr(settings, f"{source}_configured", False):
                await mark_swept(self.user_id, source)
        with patch.object(history_passes, "ensure_current",
                          AsyncMock(return_value=list(unreadable))):
            return await wh.current_state(settings, self.user_id, records)


class WhoIsAskedTests(TwoSourceTestCase):
    """Which sources count, as the ACCOUNT's links say. The settings object says
    which services carry a usable credential; the identity rows say what the
    account has linked at all — the two agree in the app
    (auth.viewer.settings_for_user builds the one from the other), and each test
    states both."""

    async def _link(self, *services: str) -> None:
        from app import auth
        for number, service in enumerate(services, start=1):
            await db.transaction(lambda conn, service=service, number=number:
                                 auth.insert_linked_identity(
                                     conn, user_id=self.user_id, provider=service,
                                     provider_user_id=900 + number, access_token="t"))

    async def test_one_linked_service_is_asked_and_the_other_is_not(self):
        await self._link("trakt")
        self.assertEqual(await wh.history_sources(TRAKT_ONLY, self.user_id), ["trakt"])

    async def test_both_are_asked_when_both_are_linked_in_the_declared_order(self):
        """Trakt first, and the order is load-bearing: the first service with an
        answer is the account's primary, whose number a frozen month and the
        announcement post carry when there is room for only one."""
        await self._link("trakt", "simkl")
        self.assertEqual(await wh.history_sources(BOTH, self.user_id), ["trakt", "simkl"])

    async def test_the_apps_own_plays_count_once_it_holds_a_shows(self):
        """The app's own history is counted beside the services only where it
        holds a play of a show — named beside every season while it holds only
        films, it would read as a service that knows none of them."""
        await self._link("trakt")
        self.assertEqual(await wh.history_sources(TRAKT_ONLY, self.user_id), ["trakt"])
        await store_watches(self.user_id, KEY(9), {1: [1]}, "local")
        self.assertEqual(await wh.history_sources(TRAKT_ONLY, self.user_id),
                         ["trakt", "local"])

    async def test_an_account_with_no_linked_service_counts_the_apps_own_history(self):
        """With nothing linked that keeps a history, what the viewer marks here IS
        their record — counted before they have marked anything, so a roster
        draws rather than answering "Not configured"."""
        nothing = SimpleNamespace(trakt_configured=False, simkl_configured=False,
                                  tmdb_account_configured=False, **_CATALOGUE)
        self.assertEqual(await wh.history_sources(nothing, self.user_id), ["local"])

    async def test_a_withheld_link_is_still_a_link(self):
        """A service linked to another account than its history was read from is
        asked nothing until the Replace question is answered — and the account
        still HAS a service, so the app's own history is not drawn in its place."""
        await self._link("trakt")
        with patch.object(history_passes, "withheld",
                          AsyncMock(return_value=frozenset({"trakt"}))):
            self.assertEqual(await wh.history_sources(TRAKT_ONLY, self.user_id), [])

    async def test_the_viewers_tracker_order_may_put_the_apps_own_history_first(self):
        """Marks made before a service was linked are a second source, and which
        of the two decides a season is the viewer's to say."""
        from app.sources import prefs as source_prefs
        await self._link("trakt")
        await store_watches(self.user_id, KEY(9), {1: [1]}, "local")
        await source_prefs.save(source_prefs.SourcePrefs(
            user_id=self.user_id, tracker_priority=["local", "trakt"]))
        self.assertEqual(await wh.history_sources(TRAKT_ONLY, self.user_id),
                         ["local", "trakt"])

    async def test_the_stated_order_decides_the_primary_count(self):
        """The order is not decoration: the first source in it with a number for
        a season is the one the row's count, the bucket rule and a frozen month
        act on (counts.primary_count)."""
        from app.sources import prefs as source_prefs
        await self._link("trakt")
        await store_watches(self.user_id, KEY(9), {1: [1, 2, 3]}, "local")
        await store_watches(self.user_id, KEY(9), {1: [1]}, "trakt", ids={"trakt": 9})
        await mark_swept(self.user_id, "trakt")
        for stated, primary in ((["trakt", "local"], 1), (["local", "trakt"], 3)):
            with self.subTest(stated=stated):
                await source_prefs.save(source_prefs.SourcePrefs(
                    user_id=self.user_id, tracker_priority=stated))
                order = await wh.history_sources(TRAKT_ONLY, self.user_id)
                with patch.object(history_passes, "ensure_current", AsyncMock(return_value=[])):
                    state = await wh.current_state(TRAKT_ONLY, self.user_id, [_record(9)])
                per_source = wh.watched_map(state)[(KEY(9), 1)]
                self.assertEqual(counts.primary_count(per_source, order, 8), primary)


class AgreementTests(TwoSourceTestCase):
    async def test_two_services_agreeing_render_one_number(self):
        state = await self._baseline(
            BOTH, [_record(101)],
            trakt={101: {1: _episodes(1, 2, 3)}},
            simkl={101: {1: _episodes(1, 2, 3)}})
        per_source = wh.watched_map(state)[(KEY(101), 1)]
        self.assertEqual(per_source, {"trakt": 3, "simkl": 3})
        self.assertTrue(counts.agreed(per_source))
        self.assertEqual(counts.counts_label(per_source, 8, LABELS, ORDER, ORDER), "3/8")

    async def test_two_services_disagreeing_render_both_with_their_names(self):
        """Neither is wrong. One of them received a play the other never did, and
        a single number would have to throw one of those facts away."""
        state = await self._baseline(
            BOTH, [_record(101)],
            trakt={101: {1: _episodes(1, 2, 3)}},
            simkl={101: {1: _episodes(1, 2, 3, 4)}})
        per_source = wh.watched_map(state)[(KEY(101), 1)]
        self.assertEqual(per_source, {"trakt": 3, "simkl": 4})
        self.assertFalse(counts.agreed(per_source))
        self.assertEqual(counts.counts_label(per_source, 8, LABELS, ORDER, ORDER),
                         "3/8 (Trakt) · 4/8 (Simkl)")

    async def test_a_season_only_one_service_knows_carries_that_services_name(self):
        """It arrives as a single number exactly as agreement does, and it means
        something different: a claim the other service never made. (A record that
        carries Trakt's own id would hear Trakt's zero instead — its log read whole
        and holding none of the title — so this one names Simkl's alone.)"""
        record = {**_record(101), "ids": {"simkl": 101, "tmdb": 101}}
        state = await self._baseline(
            BOTH, [record], trakt={}, simkl={101: {1: _episodes(1, 2)}})
        per_source = wh.watched_map(state)[(KEY(101), 1)]
        self.assertEqual(per_source, {"simkl": 2})
        self.assertEqual(counts.counts_label(per_source, 8, LABELS, ORDER, ORDER),
                         "2/8 (Simkl)")

    async def test_a_row_shows_one_number_the_primarys_marked_when_split(self):
        """A row is a column every row shares, so a disagreement is the primary
        service's number, marked — while the label the posts use still writes
        each service's out."""
        split_row = counts.row_count({"trakt": 2, "simkl": 3}, 2, ORDER, ORDER)
        self.assertEqual((split_row.label, split_row.split), ("2/2", True))
        self.assertEqual(counts.counts_label({"trakt": 2, "simkl": 3}, 2, LABELS, ORDER, ORDER),
                         "2/2 (Trakt) · 3/2 (Simkl)")
        agreed = counts.row_count({"trakt": 3, "simkl": 3}, 8, ORDER, ORDER)
        self.assertEqual((agreed.label, agreed.split), ("3/8", False))

    async def test_a_season_only_one_of_two_holds_is_split_on_the_row(self):
        only = counts.row_count({"simkl": 2}, 8, ORDER, ORDER)
        self.assertEqual((only.label, only.split), ("2/8", True))
        # With one service read there is nothing for it to be split from.
        self.assertFalse(counts.row_count({"trakt": 2}, 8, ORDER, ("trakt",)).split)

    async def test_all_of_it_agrees_with_every_episode_counted(self):
        """A service that said "all of it" without itemizing agrees with one that
        counted every episode; resolving the claim against no total would have
        read it as a zero and split the row."""
        row = counts.row_count({"trakt": 8, "simkl": counts.ALL_EPISODES}, 8, ORDER, ORDER)
        self.assertEqual((row.label, row.split), ("8/8", False))

    async def test_a_bare_number_from_an_old_frozen_month_is_never_split(self):
        row = counts.row_count(5, 8)
        self.assertEqual((row.label, row.split), ("5/8", False))

    async def test_the_one_number_a_month_keeps_is_the_primary_services(self):
        """Not the highest and not the union: those would each be a different
        number depending on which services happened to answer, and a frozen month
        has to keep meaning the same thing years later."""
        per_source = {"simkl": 7, "trakt": 6}
        self.assertEqual(counts.primary_count(per_source, ORDER), 6)


class DegradationTests(TwoSourceTestCase):
    async def test_a_service_that_could_not_be_read_leaves_the_others_numbers(self):
        """Never a fabricated agreement and never a hard failure of the whole
        tracker: the season shows what answered, and the page says the other one
        could not be read."""
        state = await self._baseline(
            BOTH, [_record(101)], trakt={101: {1: _episodes(1, 2, 3)}}, unreadable=["simkl"])
        self.assertEqual(wh.watched_map(state)[(KEY(101), 1)], {"trakt": 3})
        self.assertEqual(wh.unreadable_sources(state), ["simkl"])

    async def test_what_the_missing_service_had_already_said_is_not_erased(self):
        """Its absence this pass says nothing about what it holds, so its plays
        stand exactly as they were."""
        await self._baseline(BOTH, [_record(101)],
                             trakt={101: {1: _episodes(1)}},
                             simkl={101: {1: _episodes(1, 2, 3, 4)}})
        state = await self._baseline(BOTH, [_record(101)], unreadable=["simkl"])
        self.assertEqual(wh.watched_map(state)[(KEY(101), 1)],
                         {"trakt": 1, "simkl": 4})

    async def test_a_stored_state_reports_nothing_unreadable(self):
        """The fact is about one attempt, not about the account, so it is never
        stored — otherwise a page would keep saying a service was down long after
        it came back."""
        await self._baseline(BOTH, [_record(101)], unreadable=["simkl"])
        self.assertEqual(wh.unreadable_sources(
            await wh.load_state(self.user_id, wh.wanted([_record(101)]))), [])

class TheRowTests(TwoSourceTestCase):
    """What a live row actually carries, built where the rule lives rather than
    in the browser — a copy in JavaScript could not be tested against the one a
    month is frozen with."""

    async def _rows(self, watched_lookup, sources_read):
        async def _season(settings, trakt_id, season, fresh=False, client=None):
            return {"total": 8, "cadence": "Tue", "premiere": "7/1", "finale": None,
                    "started_airing": True, "finished_airing": False}
        with patch("app.providers.trakt.detail.fetch_season_detail", _season):
            return await live.compute_live_shows(
                self.user_id, [_record(101)], BOTH, watched_lookup=watched_lookup,
                sources_read=sources_read)

    async def test_a_disagreement_reaches_the_row_as_both_numbers(self):
        row, = await self._rows({(KEY(101), 1): {"trakt": 3, "simkl": 4}}, ORDER)
        self.assertEqual(row["counts"], "3/8 (Trakt) · 4/8 (Simkl)")
        self.assertEqual(row["watched_by_source"], {"trakt": 3, "simkl": 4})
        # What the row itself draws: the primary's number, marked.
        self.assertEqual((row["count_label"], row["count_split"]), ("3/8", True))
        # The single number every existing reader asks for is the primary's.
        self.assertEqual(row["watched"], 3)

    async def test_agreement_reaches_the_row_as_one_number(self):
        row, = await self._rows({(KEY(101), 1): {"trakt": 3, "simkl": 3}}, ORDER)
        self.assertEqual(row["counts"], "3/8")

    async def test_one_linked_service_puts_no_badge_on_anything(self):
        row, = await self._rows({(KEY(101), 1): {"trakt": 3}}, ("trakt",))
        self.assertEqual(row["counts"], "3/8")
        self.assertEqual(row["watched"], 3)

    async def test_a_season_only_the_second_service_holds_is_its_to_count(self):
        """The ids join two catalogues' shows whose seasons need not line up (Simkl's
        anthology "Monster" under Trakt's "DAHMER – Monster", which has one season):
        a season Trakt holds nothing of is counted from Simkl, dated, and the
        total is credited to Simkl."""
        async def _trakt(settings, trakt_id, season, fresh=False, client=None):
            return {"season": season, "total": 0, "cadence": None, "premiere": None,
                    "finale": None, "started_airing": False, "finished_airing": False,
                    "air_dates": []}

        async def _simkl(settings, simkl_id, season, media="show", today=None):
            return {"season": season, "total": 8, "cadence": "b", "premiere": "9/17",
                    "finale": "9/17", "started_airing": True, "finished_airing": True,
                    "air_dates": ["2026-09-17"] * 8}

        with patch("app.providers.trakt.detail.fetch_season_detail", _trakt), \
                patch("app.providers.simkl.detail.fetch_season_detail", _simkl):
            row, = await live.compute_live_shows(
                self.user_id, [_record(101, season=4)], BOTH,
                watched_lookup={}, sources_read=ORDER)
        self.assertEqual((row["total"], row["premiere"], row["cadence"]), (8, "9/17", "b"))
        self.assertEqual(row["total_by_source"], {"simkl": 8})

    async def test_the_episode_total_is_recorded_against_the_service_asked(self):
        """A season's total comes from ONE service — it is catalogue data and
        paying a second call to learn the two count episodes slightly differently
        would spend the instance's budget on a disagreement nothing renders."""
        row, = await self._rows({(KEY(101), 1): {"trakt": 3, "simkl": 4}}, ORDER)
        self.assertEqual(row["total_by_source"], {"trakt": 8})


class FrozenMonthTests(TwoSourceTestCase):
    """A month that closed while the two disagreed keeps both numbers, and can
    still render the disagreement years later."""

    async def _listed(self, tid=101) -> dict:
        show = {**_record(tid), "kind": store.RecordKind.KEEPUP, "watched": 3,
                "total": 8, "network": "Net", "cadence": "Mon",
                "started_airing": True, "finished_airing": True,
                "premiere": "7/1", "finale": "7/29",
                "watched_by_source": {"trakt": 3, "simkl": 4},
                "total_by_source": {"trakt": 8}}
        await store.add_user_record(self.user_id, show)
        return show

    async def test_a_month_frozen_on_a_disagreement_reads_back_with_both(self):
        show = await self._listed()
        await lifecycle.finish(self.user_id, ItemKey("show", "tmdb", "101"), 1,
                               month="2026-07", by_source=lifecycle.by_source_of(show))
        record, = await store.month_records(self.user_id, "2026-07")
        self.assertEqual(record["watched_by_source"], {"trakt": 3, "simkl": 4})
        self.assertEqual(record["total_by_source"], {"trakt": 8})
        # And the single number every existing reader asks for is unchanged.
        self.assertEqual((record["watched"], record["total"]), (3, 8))

    async def test_the_frozen_breakdown_is_what_the_row_is_drawn_from(self):
        show = await self._listed()
        await lifecycle.finish(self.user_id, ItemKey("show", "tmdb", "101"), 1,
                               month="2026-07", by_source=lifecycle.by_source_of(show))
        record, = await store.month_records(self.user_id, "2026-07")
        self.assertEqual(
            counts.counts_label(record["watched_by_source"], record["total"],
                                LABELS, ORDER, ORDER),
            "3/8 (Trakt) · 4/8 (Simkl)")

    async def test_a_month_frozen_with_one_service_reads_back_as_one_number(self):
        """Identical to every month written before a second service existed, and
        so is a record that never carried a breakdown at all."""
        show = {**await self._listed(102), "watched_by_source": {"trakt": 3}}
        await store.add_user_record(self.user_id, show)
        await lifecycle.finish(self.user_id, ItemKey("show", "tmdb", "102"), 1,
                               month="2026-07", by_source=lifecycle.by_source_of(show))
        record, = await store.month_records(self.user_id, "2026-07")
        self.assertEqual(record["watched_by_source"], {"trakt": 3})
        self.assertEqual(counts.counts_label(record["watched_by_source"], 8, LABELS,
                                             ORDER, ("trakt",)), "3/8")

    async def test_a_record_written_before_the_breakdown_existed_reads_as_empty(self):
        """NULL means "nobody wrote a breakdown down", which is true — not "the
        services agreed on nothing"."""
        await store.add_month_record(self.user_id, "2026-06", {
            **_record(103), "kind": store.RecordKind.COMPLETED, "watched": 5, "total": 5})
        record, = await store.month_records(self.user_id, "2026-06")
        self.assertEqual(record["watched_by_source"], {})
        self.assertEqual(counts.counts_label(record["watched_by_source"] or record["watched"],
                                             5, LABELS, ORDER, ORDER), "5/5")


def _trakt_only_record(tid, season=1, **fields) -> dict:
    """A roster record as a title that entered from Trakt alone carries it: the
    shared id it is filed under, Trakt's own id, and NOTHING naming Simkl.

    Which is every title on a roster built before the account linked a second
    service — and the shape that made the failure this class is about: Simkl can
    answer for it, the library match proves so, and the record has never said so."""
    return {"media": "show", "match_source": "tmdb", "match_id": str(tid),
            "season": season, "title": f"Show {tid}",
            "ids": {"trakt": tid, "tmdb": tid}, **fields}


# An instance whose Trakt credential has gone: the account still admits both
# services, but only Simkl's catalogue can be asked about a title. This is the
# question live.detail_source puts, and the state the reported row was in.
SIMKL_CATALOGUE_ONLY = SimpleNamespace(
    trakt_configured=True, simkl_configured=True, tmdb_account_configured=False,
    trakt_catalogue_configured=False, simkl_catalogue_configured=True,
    tmdb_configured=False)


class TheIdALibraryMatchTeachesTests(TwoSourceTestCase):
    """A library match names a title with the matching service's OWN id, and that
    id has to reach the ROSTER RECORD — not only the watch state.

    The record is what source selection reads. A row could therefore report counts
    from both services (proof Simkl holds history for it) and still degrade to
    "Trakt isn't configured" the moment Trakt's credential went away, because
    nothing had written down what the match already knew.
    """

    async def _sync(self, record, tid=101):
        return await self._baseline(BOTH, [record],
                                    trakt={tid: {1: _episodes(1, 2, 3)}},
                                    simkl={tid: {1: _episodes(1, 2)}})

    async def test_the_record_learns_the_matching_services_own_id(self):
        record = _trakt_only_record(101, kind=store.RecordKind.KEEPUP)
        await store.add_user_record(self.user_id, record)
        before, = await store.user_records(self.user_id)
        self.assertNotIn("simkl", before["ids"])
        await self._sync(record)
        after, = await store.user_records(self.user_id)
        self.assertEqual(after["ids"]["simkl"], 101)
        # and the id it already had is untouched — this only ever adds.
        self.assertEqual(after["ids"]["trakt"], 101)

    async def test_the_row_then_degrades_to_the_other_service(self):
        """THE REPAIR, END TO END. Before the write the record names one service
        and losing that credential leaves nobody to ask; after it, the service that
        was answering all along can be."""
        record = _trakt_only_record(101, kind=store.RecordKind.KEEPUP)
        await store.add_user_record(self.user_id, record)
        before, = await store.user_records(self.user_id)
        self.assertIsNone(live.detail_source(before, SIMKL_CATALOGUE_ONLY))
        await self._sync(record)
        after, = await store.user_records(self.user_id)
        self.assertEqual(live.detail_source(after, SIMKL_CATALOGUE_ONLY), "simkl")

    async def test_a_month_premiere_record_learns_it_too(self):
        """The case the upsert path could not reach. A premiere record is corrected
        from the catalogue fields alone on every load and its ids are never
        restated, so an id it was filed without could arrive no other way."""
        record = _trakt_only_record(101, kind=store.RecordKind.SERIES_PREMIERE)
        await store.add_month_record(self.user_id, "2026-07", record)
        await self._sync(record)
        stored, = await store.month_records(self.user_id, "2026-07")
        self.assertEqual(stored["ids"]["simkl"], 101)

    async def test_a_title_no_library_holds_learns_nothing(self):
        """Silence is not an id. A title the matching service does not hold comes
        away exactly as it arrived, rather than gaining anything derived."""
        record = _trakt_only_record(102, kind=store.RecordKind.KEEPUP)
        await store.add_user_record(self.user_id, record)
        await self._sync(record, tid=101)
        after, = await store.user_records(self.user_id)
        self.assertEqual(after["ids"], {"trakt": 102, "tmdb": 102})


class OneServiceIsUnchangedTests(TwoSourceTestCase):
    """The regression that matters most. An account that has linked one service
    reads, renders and freezes exactly as it did before there could be two — and
    it takes no code path of its own to do it."""

    async def test_the_other_service_says_nothing(self):
        state = await self._baseline(TRAKT_ONLY, [_record(101)],
                                     trakt={101: {1: _episodes(1, 2, 3)}})
        self.assertEqual(wh.watched_map(state), {(KEY(101), 1): {"trakt": 3}})
        self.assertEqual(wh.unreadable_sources(state), [])

    async def test_the_row_shows_one_number_with_no_badge(self):
        state = await self._baseline(TRAKT_ONLY, [_record(101)],
                                     trakt={101: {1: _episodes(1, 2, 3)}})
        per_source = wh.watched_map(state)[(KEY(101), 1)]
        self.assertEqual(counts.counts_label(per_source, 8, LABELS, ORDER, ("trakt",)),
                         "3/8")

    async def test_every_reader_that_wants_one_number_still_gets_one(self):
        """`watched` keeps meaning what it always meant — the bucket rule, the
        announcement post and a frozen month's column all read it."""
        state = await self._baseline(TRAKT_ONLY, [_record(101)],
                                     trakt={101: {1: _episodes(1, 2, 3)}})
        self.assertEqual(counts.primary_count(wh.watched_map(state)[(KEY(101), 1)], ORDER), 3)

    async def test_a_month_it_freezes_is_written_exactly_as_before(self):
        await store.add_user_record(self.user_id, {
            **_record(101), "kind": store.RecordKind.KEEPUP, "watched": 3, "total": 8,
            "network": "Net", "started_airing": True, "finished_airing": True})
        await lifecycle.finish(self.user_id, ItemKey("show", "tmdb", "101"), 1,
                               month="2026-07")
        record, = await store.month_records(self.user_id, "2026-07")
        self.assertEqual((record["watched"], record["total"]), (3, 8))
        self.assertEqual(record["watched_by_source"], {})


class TheMonthSaysWhichServiceCouldNotBeReadTests(AppTestCase):
    """End to end over HTTP, because the notice has been looked for three times
    in a browser and never once seen.

    Everything above works on the watch state; this asks the question a viewer
    actually asks — load the month with one service's pass failing and see what
    the page is told. It has to be HTTP 200 with the other service's counts
    rendered, the quiet one NAMED, and what it had stored left alone, because that
    combination is precisely what was missing: the page came back healthy,
    complete and silent while a service's history was being destroyed behind it.
    """

    def make_settings(self):
        from app.config import Settings

        # Both sources configured at the instance level. Each account's own token
        # is what makes a source readable FOR THEM, and it comes off the linked
        # identity below — see app/auth/viewer.py's settings_for_user.
        return Settings(public_base_url=ORIGIN, trakt_client_id="cid",
                        simkl_client_id="simkl-cid")

    def setUp(self):
        super().setUp()
        self.user_id = self.make_user("viewer", distrakt_approved=True,
                                      calendar_approved=True)
        self.link_identity(self.user_id, "trakt", 900, "trakt-token")
        self.link_identity(self.user_id, "simkl", 901, "simkl-token")
        asyncio.run(store.add_user_record(self.user_id, {
            "ids": {"trakt": 7, "simkl": 5, "tmdb": 1, "slug": "silo"}, "season": 3,
            "title": "Silo", "network": "Apple TV", "media": "show",
            "kind": store.RecordKind.KEEPUP,
        }))
        asyncio.run(store_watches(self.user_id, "show:tmdb:1",
                                  {3: {1: "2026-07-01", 2: "2026-07-02"}}, ids={"trakt": 7}))
        asyncio.run(store_watches(self.user_id, "show:tmdb:1",
                                  {3: {1: "2026-07-01", 2: "2026-07-02", 3: "2026-07-03"}},
                                  "simkl", ids={"simkl": 5}))
        self.sign_in_as(self.user_id)

    def _month(self, unreadable: str, *, force: bool = False):
        """One load of the month under way with `unreadable`'s pass failing."""
        async def _season(settings, source_id, season, fresh=False, client=None):
            return {"total": 8, "cadence": "Tue", "premiere": "7/1", "finale": None,
                    "started_airing": True, "finished_airing": False}

        today = date.today()
        with patch("app.calendar.cache.read_month", new=AsyncMock(return_value=([], None))), \
             patch("app.providers.trakt.sync.fetch_history", new=AsyncMock(return_value=[])), \
             patch("app.providers.trakt.detail.fetch_season_detail", _season), \
             patch("app.providers.simkl.detail.fetch_season_detail", _season), \
             patch.object(history_passes, "ensure_current",
                          AsyncMock(return_value=[unreadable])):
            return tracker_month(self.user_id, today.year, today.month, fresh=force)

    async def _plays(self):
        return [tuple(row) for row in await db.fetch_all(
            "SELECT source, play_id, season, number, watched_at FROM watch_plays "
            "WHERE user_id = ? ORDER BY source, play_id", (self.user_id,))]

    def test_the_month_renders_and_names_the_service_that_was_refused(self):
        for source, label in (("simkl", "Simkl"), ("trakt", "Trakt")):
            with self.subTest(source=source):
                body = self._month(source)
                self.assertTrue(body["ok"])
                # The page states it as a finished sentence rather than as a list
                # of names for the browser to build one out of — there is more
                # than one reason a count can be missing and they do not share a
                # wording.
                self.assertIn(f"{label} could not be read just now",
                              body["source_notices"][0])

    def test_the_other_services_counts_still_render(self):
        """Degrading is not failing. The row shows what each service last said,
        and the notice above it says one of them could not be read just now."""
        row, = self._month("simkl")["shows"]
        self.assertEqual((row["watched"], row["total"]), (2, 8))
        self.assertEqual(row["counts"], "2/8 (Trakt) · 3/8 (Simkl)")
        self.assertFalse(row["unavailable"])

    def test_the_stored_plays_are_left_exactly_as_they_were(self):
        """Degrading is not forgetting, on a plain load or a forced one."""
        before = asyncio.run(self._plays())
        self._month("trakt")
        self._month("trakt", force=True)
        self.assertEqual(asyncio.run(self._plays()), before)


class ACompletedRowShowsWhatEachServiceSawTests(TwoSourceTestCase):
    """A row in Completed, and the two things that have to be true of it.

    WHICH BUCKET IT IS IN IS NOT UNDER TEST AND DOES NOT MOVE. A season is
    bucketed on the primary service's number exactly as every other reader of one
    number works, so a season Trakt calls finished is Completed however far
    through it Simkl thinks the viewer is. What changes is that the ROW then says
    so, instead of drawing nothing and letting "Completed" stand as a claim both
    services made.

    THE ANNOUNCEMENT POST IS THE OTHER HALF OF THE SAME RULE. It is prose rather
    than a ledger, its completed line has never carried a count, and it gains none
    here — one number in the post, both on the row.
    """

    MONTH = "2026-07"

    async def _settle(self, watched_by_source: dict, *, watched: int, total: int = 10):
        """One completed verdict on a month, written the way a freeze writes one:
        the single number every one-number reader takes, plus what each service
        actually said beside it."""
        await store.add_month_record(self.user_id, self.MONTH, {
            **_record(101), "kind": store.RecordKind.COMPLETED,
            "title": "Show 101", "watched": watched, "total": total,
            "started_airing": True, "finished_airing": True,
            "watched_by_source": watched_by_source,
            "total_by_source": {"trakt": total},
        })
        return await store.month_records(self.user_id, self.MONTH, store.SETTLED_KINDS)

    async def _row(self, watched_by_source: dict, *, watched: int, total: int = 10):
        records = await self._settle(watched_by_source, watched=watched, total=total)
        rows = distrakt_routes._rows_for(lifecycle.shape_of(records),
                                         store.MonthStanding.CURRENT)
        self.assertEqual(len(rows), 1)
        return rows[0]

    async def test_a_completed_row_carries_a_count_at_all(self):
        """It used to carry none — the word Completed above it was the whole
        answer, and "how much of it did I see" had no answer on the page."""
        row = await self._row({"trakt": 10, "simkl": 10}, watched=10)
        self.assertEqual(row["bucket"], store.Bucket.COMPLETED)
        self.assertEqual(row["counts"], "10/10")

    async def test_a_completed_row_the_services_disagree_about_carries_both(self):
        """Each named, which is the same rule a listed row is drawn with — a
        completed row may not assert an agreement that does not exist."""
        row = await self._row({"trakt": 10, "simkl": 3}, watched=10)
        self.assertEqual(row["bucket"], store.Bucket.COMPLETED)
        self.assertEqual(row["counts"], "10/10 (Trakt) · 3/10 (Simkl)")

    async def test_the_bucket_still_follows_the_primary_service(self):
        """Stated as its own assertion because it is the part that deliberately
        did NOT change: the verdict is the primary's, and the row reports the
        disagreement rather than being moved by it."""
        row = await self._row({"trakt": 10, "simkl": 3}, watched=10)
        self.assertEqual(row["watched"], 10)
        self.assertEqual(row["bucket"], store.Bucket.COMPLETED)

    async def test_the_announcement_post_keeps_one_number_for_that_same_row(self):
        """The same row through the other renderer. Its completed line carries no
        count today and must gain none: a service name in a paragraph of prose
        reads as an aside about the tooling rather than as what was watched."""
        row = await self._row({"trakt": 10, "simkl": 3}, watched=10)
        post = discord_fmt.render_post2([row], {}, "📺",
                                        standing=store.MonthStanding.CURRENT)
        line, = [ln for ln in post.splitlines() if "Show 101" in ln]
        self.assertEqual(line, "> 📺 ~~`Show 101 S01`~~")
        self.assertNotIn("Simkl", post)
        self.assertNotIn("Trakt", post)


class TheRowTheCountsCellDrawsTests(unittest.TestCase):
    """The one decision left about a count: whether to draw the string the server
    wrote.

    ASSERTED AGAINST THE TEMPLATE, which is where the row is built now — it was
    JavaScript when this was written, and the rule it protects did not move with
    it. What it protects is that no bucket is singled out and blanked: the moment
    one is, the server's careful "10/10 (Trakt) · 3/10 (Simkl)" is computed,
    frozen onto a month, and thrown away one line before it is drawn.
    """

    def setUp(self):
        self.source = (assets.BASE_DIR / "templates/_distrakt_rows.html").read_text(
            encoding="utf-8")

    def counts_expression(self) -> str:
        """The expression that decides what a show row's counts cell holds."""
        return self.source.split("set counts =")[1].split("-%}")[0]

    def test_no_bucket_is_blanked_out_of_the_counts_cell(self):
        self.assertNotIn("bucket", self.counts_expression())

    def test_the_cell_is_drawn_from_the_string_the_server_wrote(self):
        """`show.count_label` and `show.count_split` are the server's
        (counts.row_count), and neither may be re-derived while rendering: the
        rule is the one a month is frozen with (app/distrakt/counts.py)."""
        self.assertIn("set xy = show.count_label", self.source)
        self.assertIn("set split = show.count_split", self.source)
        self.assertIn("xy", self.counts_expression())


class SourceNamesTests(unittest.TestCase):
    """What a badge says comes off the providers themselves, so it can never
    spell a service differently from the rest of the app."""

    def test_the_labels_are_the_registrys_own(self):
        """And the app's own history by the name it goes by, never "local"."""
        from app import chrome
        self.assertEqual(live.source_labels(),
                         {"tmdb": "TMDB", "trakt": "Trakt", "simkl": "Simkl",
                          "local": chrome.PRODUCT_NAME})

    def test_the_order_is_the_declared_one(self):
        """TMDB first — it names a row's total wherever it answered one — and the
        two tracker services after it in the order every existing instance
        already reads them; the app's own history last, since a row's counts can
        come from it too."""
        self.assertEqual(live.source_order(), ("tmdb", "trakt", "simkl", "local"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class TheCountsTooltipTests(unittest.TestCase):
    """The long form behind "x/y", composed server-side for a row's tooltip.

    WHAT THE CELL CANNOT SAY. One line has room for the numbers and nothing else,
    so three different situations are indistinguishable in it: a service that
    agrees, a service nobody asked whose number is a leftover from before its link
    lapsed, and a service that reported a title finished without itemizing an
    episode of it. Telling them apart meant reading the database.
    """

    LABELS = {"trakt": "Trakt", "simkl": "Simkl"}
    ORDER = ("trakt", "simkl")

    def _detail(self, per_source, total=12, asked=ORDER, dates=None, linked=()):
        return counts.counts_detail(per_source, total, self.LABELS, self.ORDER,
                                    asked, dates, linked=linked)

    def test_each_service_gets_its_own_line_with_its_own_number(self):
        note = self._detail({"trakt": 0, "simkl": 12},
                            dates={"simkl": "2026-08-21"})
        self.assertEqual(note.splitlines()[0], "Trakt: 0 of 12")
        self.assertIn("Simkl: 12 of 12", note)
        self.assertIn("last watched 2026-08-21", note)

    def test_a_service_nobody_asked_says_so(self):
        """The amber mark says a number belongs to a service nobody asked; this
        says WHICH number. Without it a stale zero is indistinguishable from a
        service that genuinely has none of the season."""
        note = self._detail({"trakt": 0, "simkl": 12}, asked=("simkl",))
        self.assertIn("Trakt: 0 of 12 — not asked", note)
        self.assertNotIn("Simkl: 12 of 12 — not asked", note)

    def test_a_linked_service_holding_nothing_still_gets_a_line(self):
        """Its absence is exactly what somebody has opened this to find out, and
        an omitted line reads as a rendering fault rather than as an answer."""
        note = self._detail({"trakt": 3}, dates={"trakt": "2022-04-27"},
                            linked=("trakt", "simkl"))
        self.assertIn("Simkl: nothing recorded", note)

    def test_a_complete_season_with_no_dates_says_so(self):
        """THE ANSWER TO "why is this finished thing still on my list". A month is
        named by the day the last episode was watched, and a service that records
        no date leaves a season that counts in full and can never settle."""
        self.assertIn("Simkl: 12 of 12 — no watch dates",
                      self._detail({"simkl": 12}, asked=("simkl",)))

    def test_a_whole_title_claim_is_shown_as_the_number_it_comes_to(self):
        """A service can report a title finished without itemizing it. That claim
        travels as a sentinel and must never reach a viewer wearing one."""
        note = self._detail({"simkl": counts.ALL_EPISODES}, total=8, asked=("simkl",))
        self.assertIn("Simkl: 8 of 8", note)
        self.assertNotIn(str(counts.ALL_EPISODES), note)

    def test_nothing_is_marked_when_the_caller_did_not_say_what_it_asked(self):
        """A frozen month re-rendered, or a test. Inferring staleness from silence
        would put the mark on every row of a month waiting on nobody."""
        note = self._detail({"trakt": 0, "simkl": 12}, asked=())
        self.assertNotIn("not asked", note)

    def test_the_services_are_named_in_the_declared_order(self):
        """The same order every other per-service reading uses, so a row and its
        tooltip cannot list them differently."""
        note = self._detail({"simkl": 12, "trakt": 3})
        self.assertTrue(note.splitlines()[0].startswith("Trakt"))


class TheTooltipReachesTheRowTests(AppTestCase):
    """The composed sentence has to ARRIVE on the row, not merely exist.

    THE BUG THIS PINS, found in a browser: the per-service dates were built only
    inside compute_live_shows' own sync branch, and the month payload does its own
    sync and hands the results in — so on the real path nothing ever passed them
    and every service reported "no watch dates", including ones with years of
    dated history behind them. The composition was correct and unreachable, which
    is exactly the shape no test of the composition alone can catch. So this one
    goes over HTTP, like the notice tests above it and for the same reason.
    """

    def make_settings(self):
        from app.config import Settings
        return Settings(public_base_url=ORIGIN, trakt_client_id="cid")

    def setUp(self):
        super().setUp()
        self.user_id = self.make_user("viewer", distrakt_approved=True,
                                      calendar_approved=True)
        self.link_identity(self.user_id, "trakt", 900, "trakt-token")
        asyncio.run(store.add_user_record(self.user_id, {
            "ids": {"trakt": 7, "tmdb": 1, "slug": "silo"}, "season": 3,
            "title": "Silo", "network": "Apple TV", "media": "show",
            "kind": store.RecordKind.KEEPUP,
        }))
        asyncio.run(store_watches(self.user_id, "show:tmdb:1",
                                  {3: {1: "2026-07-01", 2: "2026-07-02"}}, ids={"trakt": 7}))
        self.sign_in_as(self.user_id)

    def _row(self):
        async def _season(settings, source_id, season, fresh=False, client=None):
            return {"total": 8, "cadence": "Tue", "premiere": "7/1", "finale": None,
                    "started_airing": True, "finished_airing": False}

        today = date.today()
        # The month is built on its first load, which offers what was recently
        # watched from the service's own recent-history read — nothing, here.
        with patch("app.calendar.cache.read_month", new=AsyncMock(return_value=([], None))), \
                patch("app.providers.trakt.sync.fetch_history", new=AsyncMock(return_value=[])), \
                patch("app.providers.trakt.detail.fetch_season_detail", _season):
            payload = tracker_month(self.user_id, today.year, today.month)
        row, = payload["shows"]
        return row

    def test_the_row_carries_the_service_by_service_breakdown(self):
        row = self._row()
        self.assertIn("Trakt: 2 of 8", row["counts_detail"])

    def test_the_date_each_service_reported_reaches_the_row(self):
        """THE REGRESSION. Trakt reported two episodes, the later on 2026-07-02,
        and the row has to say so — "no watch dates" against a service that gave
        two is the exact wrong answer this arrived as."""
        row = self._row()
        self.assertIn("last watched 2026-07-02", row["counts_detail"])
        self.assertNotIn("no watch dates", row["counts_detail"])


class AnOldFrozenMonthExplainsItselfTests(unittest.TestCase):
    """A month frozen before records kept a per-service breakdown has one bare
    number and no attribution — so there is no service to name, and the tooltip
    would otherwise be empty. An empty tooltip reads as a fault rather than as an
    answer, and the useful thing to say is WHY: the number is real, and the
    missing half is a fact about when the month was written rather than something
    a refresh could recover."""

    def test_a_bare_number_says_why_it_names_nobody(self):
        note = counts.counts_detail(2, 10, {"trakt": "Trakt"}, ("trakt", "simkl"))
        self.assertIn("2 of 10", note)
        self.assertIn("recorded before", note)

    def test_a_record_with_a_breakdown_is_unaffected(self):
        note = counts.counts_detail({"trakt": 2}, 10, {"trakt": "Trakt"},
                                    ("trakt",), ("trakt",))
        self.assertIn("Trakt: 2 of 10", note)
        self.assertNotIn("recorded before", note)


class WhoDescribesThisTests(unittest.IsolatedAsyncioTestCase):
    """live.title_facts — which service's words a tracker row is filed with.

    The describing service, by the same rule its season lookups use
    (detail_source), asked through its own DetailPort with ITS OWN id. What each
    port reads is tested with the port (tests/providers); this is the choice.
    """

    def settings(self):
        """Both catalogues configured at instance level, which is what
        detail_source actually asks about. Built in the method, as the rest of
        this file builds its Settings, rather than at import."""
        from app.config import Settings
        return Settings(trakt_client_id="id", trakt_client_secret="secret",
                        simkl_client_id="simkl-id")

    async def test_a_simkl_only_record_is_answered_by_simkl(self):
        """THE CASE THAT MUST NOT REGRESS. Reaching for Trakt first would answer
        nothing at all on a Simkl-only instance."""
        rec = {"ids": {"simkl": 1231401}, "season": 2, "media": "show"}
        with patch("app.providers.simkl.detail.fetch_title_facts",
                   AsyncMock(return_value=TitleFacts("Beastars", "Fuji TV"))) as simkl,              patch("app.providers.trakt.detail.fetch_title_facts", AsyncMock()) as trakt:
            got = await live.title_facts(self.settings(), rec)
        self.assertEqual(got, TitleFacts("Beastars", "Fuji TV"))
        self.assertEqual(simkl.await_args.args[1], 1231401)
        trakt.assert_not_awaited()

    async def test_a_record_trakt_can_describe_is_answered_by_trakt(self):
        rec = {"ids": {"trakt": 145309, "simkl": 1}, "season": 2, "media": "show"}
        with patch("app.providers.trakt.detail.fetch_title_facts",
                   AsyncMock(return_value=TitleFacts("Beastars", "Netflix"))) as trakt:
            got = await live.title_facts(self.settings(), rec)
        self.assertEqual(got.network, "Netflix")
        self.assertEqual(trakt.await_args.args[1], 145309)

    async def test_a_record_no_configured_source_can_name_answers_empty(self):
        """Not a zero to write down — the same shape detail_source already
        returns None for, and an empty answer leaves the row's own words."""
        rec = {"ids": {"tvdb": 4321}, "season": 1, "media": "show"}
        self.assertEqual(await live.title_facts(self.settings(), rec), TitleFacts("", ""))

    async def test_a_network_the_describer_leaves_blank_is_asked_of_the_next(self):
        """REPORTED: Juliet & Juliet drew no badge because the service describing
        it said null. The network comes from the next service the row carries an
        id for; the title stays the describing service's."""
        rec = {"ids": {"trakt": 5, "simkl": 2611545}, "season": 1, "media": "show"}
        with patch("app.providers.trakt.detail.fetch_title_facts",
                   AsyncMock(return_value=TitleFacts("Juliet & Juliet", ""))), \
             patch("app.providers.simkl.detail.fetch_title_facts",
                   AsyncMock(return_value=TitleFacts("Juliet and Juliet", "Rai 1"))) as simkl:
            got = await live.title_facts(self.settings(), rec)
        # The network is Simkl's, and says so: the title store files it there.
        self.assertEqual(got, TitleFacts("Juliet & Juliet", "Rai 1", network_from="simkl"))
        self.assertEqual(simkl.await_args.args[1], 2611545)

    async def test_a_stated_network_is_never_asked_about_again(self):
        rec = {"ids": {"trakt": 5, "simkl": 6}, "season": 1, "media": "show"}
        with patch("app.providers.trakt.detail.fetch_title_facts",
                   AsyncMock(return_value=TitleFacts("T", "Netflix"))), \
             patch("app.providers.simkl.detail.fetch_title_facts", AsyncMock()) as simkl:
            self.assertEqual((await live.title_facts(self.settings(), rec)).network, "Netflix")
        simkl.assert_not_awaited()

    async def test_no_other_id_means_no_second_ask_and_a_failure_leaves_it_blank(self):
        only = {"ids": {"simkl": 6}, "season": 1, "media": "show"}
        with patch("app.providers.simkl.detail.fetch_title_facts",
                   AsyncMock(return_value=TitleFacts("T", ""))), \
             patch("app.providers.trakt.detail.fetch_title_facts", AsyncMock()) as trakt:
            self.assertEqual(await live.title_facts(self.settings(), only), TitleFacts("T", ""))
        trakt.assert_not_awaited()
        both = {"ids": {"trakt": 5, "simkl": 6}, "season": 1, "media": "show"}
        with patch("app.providers.trakt.detail.fetch_title_facts",
                   AsyncMock(return_value=TitleFacts("T", ""))), \
             patch("app.providers.simkl.detail.fetch_title_facts",
                   AsyncMock(side_effect=SimklError("down"))):
            self.assertEqual(await live.title_facts(self.settings(), both), TitleFacts("T", ""))

    async def test_a_simkl_record_with_no_simkl_id_asks_nothing(self):
        """detail_source can only have named Simkl from an id, but the guard is
        cheap and a lookup on None is a request that cannot succeed."""
        rec = {"ids": {"simkl": ""}, "season": 1, "media": "show"}
        self.assertEqual(await live.title_facts(self.settings(), rec), TitleFacts("", ""))
