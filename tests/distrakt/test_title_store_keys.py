"""The tracker keys what a service tells it as the tracker files that title.

WHY THIS NEEDS SAYING: a service names a title by the ids it knows, and the
tracker files rows by the title store's answer — so a show Simkl knows only by its
tvdb id is the tracker's row filed under its tmdb id. Keyed by Simkl's ids alone,
that show's plays would fold into nothing and its library entry would read as "not
in the library"; a backup naming a key the store has since retired would restore
a second row beside the title's real one.

AND A SERVICE'S OWN ID COMES FIRST. Which TMDB title a service says its show is,
is a pointer it can move: Simkl moved The Great British Bake Off's (Simkl 21506,
one show of seventeen series) from TMDB's Channel 4 title to its BBC one, and the
season the tracker held under the first stopped counting while its plays came back
as a question about a show already on the page.
"""
from __future__ import annotations

import json
from zoneinfo import ZoneInfo

from app import clock, db, metadata
from app.distrakt import backup, lifecycle, store, watch_history
from app.metadata import plays
from app.providers.base import ItemKey, Media
from tests.distrakt.test_store import DistraktTestCase, a_record
from tests.support import mark_swept, store_watches

TRACKED = "show:tmdb:87012"


async def known_title():
    """A show the store knows by both ids — as another service's listing taught it."""
    await metadata.ensure(Media.SHOW, {"tmdb": 900, "tvdb": 4321})


class PlaysAreKeyedByTheStoreTests(DistraktTestCase):
    async def test_a_play_naming_a_show_by_tvdb_alone_lands_on_its_tmdb_title(self):
        await known_title()
        await plays.upsert(self.user_id, "simkl", [plays.Play(
            "5:S1E2", "show", 1_780_000_000, ids={"tvdb": 4321, "simkl": 5}, own_id="5",
            season=1, number=2)], news=False)
        await mark_swept(self.user_id, "simkl")
        state = await watch_history.load_state(
            self.user_id, [watch_history.Wanted("show:tmdb:900", {}, frozenset({1}))])
        self.assertEqual(watch_history.watched_map(state), {("show:tmdb:900", 1): {"simkl": 1}})


class AServicesOwnIdPlacesItsPlaysTests(DistraktTestCase):
    """A play of Simkl's entry 21506 filed under TMDB's other title (34549) — as
    after Simkl moved its pointer — reaches the season the tracker holds by
    Simkl's own id."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await store_watches(self.user_id, "show:tmdb:34549", {17: {5: "2026-10-25T20:12:07Z"}},
                            "simkl", ids={"simkl": 21506}, news=True)

    async def test_a_play_keeps_to_the_title_the_tracker_holds_by_its_services_id(self):
        fresh = await watch_history.fresh_plays(
            self.user_id, [watch_history.Wanted(TRACKED, {"simkl": 21506})])
        play, = fresh.plays
        self.assertEqual(str(play.key), TRACKED)
        state = await watch_history.load_state(
            self.user_id, [watch_history.Wanted(TRACKED, {"simkl": 21506}, frozenset({17}))])
        self.assertEqual(watch_history.watched_map(state), {(TRACKED, 17): {"simkl": 1}})

    async def test_only_the_reporting_services_own_id_places_it(self):
        """A Simkl play is placed by Simkl's id; a tracked title holding some
        other service's id of the same number is not Simkl's statement."""
        fresh = await watch_history.fresh_plays(
            self.user_id, [watch_history.Wanted(TRACKED, {"trakt": 21506})])
        self.assertEqual(str(fresh.plays[0].key), "show:tmdb:34549")

    async def test_an_id_two_tracked_titles_hold_places_nothing(self):
        fresh = await watch_history.fresh_plays(self.user_id, [
            watch_history.Wanted(TRACKED, {"simkl": 21506}),
            watch_history.Wanted("show:tmdb:34549000", {"simkl": 21506})])
        self.assertEqual(str(fresh.plays[0].key), "show:tmdb:34549")

    async def test_a_question_stored_under_the_services_old_pointer_is_spent(self):
        """The season is on the list under the tracked key; the question about
        it was stored under the title Simkl's shared ids named. Judged where the
        tracker holds it, it is no question at all."""
        await store.add_user_record(self.user_id, a_record(
            87012, season=17, kind=store.RecordKind.KEEPUP,
            ids={"tmdb": 87012, "simkl": 21506}, title="The Great British Bake Off"))
        await store.open_prompt(self.user_id, ItemKey("show", "tmdb", "34549"), 17, 5,
                                "The Great British Bake Off",
                                {"simkl": 21506, "tmdb": 34549}, "2026-10-25T20:12:07Z")
        today = clock.today()
        questions = await lifecycle.standing_questions(
            self.user_id, month=store.month_key(today.year, today.month), tz=ZoneInfo("UTC"))
        self.assertEqual(questions.unknown, [])
        self.assertEqual(await store.open_prompts(self.user_id), [])


async def _titles() -> dict[str, dict]:
    return {row["title_key"]: json.loads(row["ids_json"]) for row in
            await db.fetch_all("SELECT title_key, ids_json FROM titles")}


class WhatTheTrackerWritesIsRegisteredTests(DistraktTestCase):
    """Every title a history save or a month's film list names is registered as
    it is written — a show watched and never tracked included."""

    async def test_a_months_films_are_registered_by_both_writers(self):
        film = {"key": "movie:tmdb:603", "ids": {"tmdb": 603, "imdb": "tt0133093"},
                "title": "The Matrix", "year": 1999, "watched_at": "2026-09-02T20:00:00Z"}
        await store.save_month(self.user_id, {"month": "2026-09", "closed": True,
                                              "movies": [film], "shows": []})
        self.assertEqual((await _titles())["movie:tmdb:603"], {"tmdb": 603, "imdb": "tt0133093"})
        old_shape = {"trakt_id": 11, "title": "Before films had keys", "year": 1999}
        await store.set_month_movies(self.user_id, "2026-09", [
            old_shape, {**film, "key": "movie:tmdb:604", "ids": {"tmdb": 604}}])
        titles = await _titles()
        self.assertEqual(titles["movie:tmdb:604"], {"tmdb": 604})
        self.assertEqual(len(titles), 2, "an entry naming no key registers nothing")


class ARestoreLandsOnTheTitlesKeyTests(DistraktTestCase):
    async def test_a_backup_naming_a_retired_key_restores_under_the_current_one(self):
        await metadata.ensure(Media.SHOW, {"tvdb": 4321})
        await metadata.ensure(Media.SHOW, {"tvdb": 4321, "tmdb": 900},
                              filed_under="show:tvdb:4321")
        doc = {"schema": backup.EXPORT_SCHEMA, "distrakt_user_seasons": [{
            "kind": "keepup", "media": "show", "match_source": "tvdb", "match_id": "4321",
            "season": 1, "tvdb": 4321, "title": "A Show", "created_at": 1}]}
        await backup.restore_user_data(self.user_id, doc)
        row = await db.fetch_one("SELECT match_source, match_id, tmdb FROM distrakt_user_seasons")
        self.assertEqual(tuple(row), ("tmdb", "900", 900))

    async def test_a_restored_title_is_registered_with_the_store(self):
        doc = {"schema": backup.EXPORT_SCHEMA, "distrakt_user_seasons": [{
            "kind": "keepup", "media": "show", "match_source": "tmdb", "match_id": "1399",
            "season": 1, "tmdb": 1399, "trakt_id": 1390, "title": "Game of Thrones",
            "created_at": 1}]}
        await backup.restore_user_data(self.user_id, doc)
        ids = json.loads(await db.fetch_value(
            "SELECT ids_json FROM titles WHERE title_key = 'show:tmdb:1399'"))
        self.assertEqual(ids, {"tmdb": 1399, "trakt": 1390})
