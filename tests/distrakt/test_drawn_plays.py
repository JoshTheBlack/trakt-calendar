"""What a details panel draws of a viewer's plays: ticks for any title they
watched, how many times, and when.

THE RULES, each of which can break silently:
  - HOW MANY TIMES is the most any one service THAT LOGS EACH VIEWING logged —
    never the sum (one evening scrobbled to two services is one viewing), and a
    service keeping one library date per episode (Simkl) never adds to it;
  - every play is still LISTED, its day and its service, a library date
    labelled as one, so nothing the count leaves out is hidden;
  - a title nobody tracks ticks too: the plays are the whole history;
  - a film says "Watched N times";
  - a play's DAY is the viewer's, on every reader — a day cut from the UTC
    instant drew a season's per-service day after the day it was finished.

The share page's half — ticks and nothing else — is
tests/calendar/test_share_pages.py's `TheOwnersTicksAndNothingMoreTests`.
"""
from __future__ import annotations

import asyncio
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.config import Settings
from app.distrakt import episode_progress, marks, watch_history as wh
from app.metadata import plays as stored_plays
from app.providers.base import ItemKey, entry_play_id
from app.providers.simkl import transport as simkl_transport
from app.providers.trakt import transport as trakt_transport
from tests.calendar.test_detail_modal import _simkl_answers, _TraktClient
from tests.distrakt.test_details import _DetailsRouteTestCase
from tests.support import AppTestCase, DetailsPanel, ORIGIN, mark_swept

UTC = ZoneInfo("UTC")
NEW_YORK = ZoneInfo("America/New_York")
SHOW_KEY = "show:tmdb:777"
FILM_KEY = "movie:tmdb:555"


def _epoch(text: str) -> int:
    from datetime import datetime
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())


async def _plays(user_id: int, source: str, key: str, plays, *, own: str | None) -> None:
    """`plays` — [(play id, season, number, 'ISO instant' or None)] — as `source`'s
    stored plays of `key`, the source marked as read whole. A film's season and
    number are None."""
    media = key.split(":", 1)[0]
    ids = {key.split(":")[1]: key.split(":")[2], **({source: own} if own else {})}
    await stored_plays.upsert(user_id, source, [
        stored_plays.Play(play_id, media, _epoch(when) if when else None, ids=ids,
                          own_id=own, season=season, number=number, title_key=key)
        for play_id, season, number, when in plays], news=False)
    await mark_swept(user_id, source)


class HowManyTimesTests(AppTestCase):
    """`watch_history.times_watched` — the rule every count of plays is drawn by:
    within one source, plays within an hour are one viewing; across sources,
    viewings on the same day of the viewer's are one, and the days add up."""

    def times(self, plays, tz=UTC):
        return wh.times_watched(plays, tz)

    def test_two_services_on_the_same_day_are_one_viewing(self):
        """One evening logged by two services hours apart — Trakt's scrobble at
        2pm, the other picking it up at 5pm — is one viewing, not two."""
        self.assertEqual(self.times({"trakt": ["2025-02-01T14:00:00Z"],
                                     "local": ["2025-02-01T17:00:00Z"]}), 1)

    def test_two_services_on_different_days_add_up(self):
        """THE OWNER'S CASE: The Matrix, once by Trakt's log in 2013 and once
        added here in 2026, is twice — the most any one source logged called it
        once."""
        self.assertEqual(self.times({"trakt": ["2013-11-21T01:17:00Z"],
                                     "local": ["2026-11-18T12:00:00Z"]}), 2)

    def test_a_day_counts_the_most_any_one_source_logged_on_it(self):
        """Trakt watched it twice that day, the other service once: twice."""
        self.assertEqual(self.times({
            "trakt": ["2025-02-01T14:00:00Z", "2025-02-01T21:00:00Z"],
            "local": ["2025-02-01T15:00:00Z"]}), 2)

    def test_the_day_is_the_viewers(self):
        """An evening in New York is one day there, though UTC splits it."""
        plays = {"trakt": ["2025-02-02T01:30:00Z"], "local": ["2025-02-01T20:00:00Z"]}
        self.assertEqual(self.times(plays, NEW_YORK), 1)
        self.assertEqual(self.times(plays), 2)

    def test_a_library_date_never_adds(self):
        """Simkl keeps one date per episode — when it was marked — so a bulk mark
        years later is not one more viewing."""
        self.assertEqual(self.times({"trakt": ["2013-11-21T01:17:00Z"],
                                     "simkl": ["2020-02-02T18:30:14Z"]}), 1)
        self.assertEqual(self.times({"simkl": ["2020-02-02T18:30:14Z"]}), 0)

    def test_nothing_logged_is_zero(self):
        self.assertEqual(self.times({}), 0)

    def test_one_viewing_logged_twice_is_once(self):
        """MEASURED on one viewer's Trakt log: 1,129 repeats of an episode came
        within an hour of its play before — mostly a scrobble and then a
        "watched" mark of the same evening. Counted, each drew "×2". Further
        apart in one log, the same day or not, it is twice."""
        evening = ["2025-02-01T20:00:00.000Z", "2025-02-01T20:42:00.000Z"]
        self.assertEqual(self.times({"trakt": evening}), 1)
        self.assertEqual(self.times({"trakt": [*evening, "2025-02-03T20:00:00.000Z"]}), 2)
        self.assertEqual(self.times({"trakt": ["2025-02-01T20:00:00.000Z",
                                               "2025-02-01T21:00:01.000Z"]}), 2)

    def test_an_undated_play_counts_on_its_own(self):
        self.assertEqual(self.times({"trakt": ["", "", "2025-02-01T20:00:00.000Z"]}), 3)


class TheStateKeepsEveryPlayTests(AppTestCase):
    """The state's play list (`season_plays`): every play, each service's own,
    oldest first — the shape the panel's counts and the re-watch passes both
    read."""

    def setUp(self):
        super().setUp()
        self.user_id = self.make_user("viewer", distrakt_approved=True)

    def _state(self, key=SHOW_KEY, ids=None, seasons=frozenset({2})):
        return asyncio.run(wh.load_state(self.user_id, [wh.Wanted(key, ids or {}, seasons)]))

    def test_every_play_per_service_oldest_first_and_the_latest_beside_them(self):
        asyncio.run(_plays(self.user_id, "trakt", SHOW_KEY, [
            ("t3", 2, 1, "2026-03-01T20:00:00Z"), ("t1", 2, 1, "2025-01-01T20:00:00Z"),
            ("t2", 2, 1, None), ("t4", 2, 2, "2026-03-02T20:00:00Z")], own="40"))
        asyncio.run(_plays(self.user_id, "simkl", SHOW_KEY, [
            (entry_play_id("90", 2, 1), 2, 1, "2026-03-05T10:00:00Z")], own="90"))
        state = self._state()
        self.assertEqual(wh.season_plays(state, SHOW_KEY, 2), {
            "trakt": {1: ["", "2025-01-01T20:00:00.000Z", "2026-03-01T20:00:00.000Z"],
                      2: ["2026-03-02T20:00:00.000Z"]},
            "simkl": {1: ["2026-03-05T10:00:00.000Z"]}})
        # The latest per service, as every other reader has always read it.
        self.assertEqual(wh.watched_map(state)[(SHOW_KEY, 2)], {"trakt": 2, "simkl": 1})

    def test_the_floor_takes_the_plays_before_it_off_the_list_too(self):
        """A reader of a floored state reading the list sees the same pass a
        reader of the latest plays does; an undated play is kept by both."""
        asyncio.run(_plays(self.user_id, "trakt", SHOW_KEY, [
            ("t1", 2, 1, "2025-01-01T20:00:00Z"), ("t2", 2, 1, "2026-03-01T20:00:00Z"),
            ("t3", 2, 2, "2025-01-02T20:00:00Z"), ("t4", 2, 3, None)], own="40"))
        floored = wh.apply_history_floor(self._state(), {(SHOW_KEY, 2): "2026-01-01"}, UTC)
        self.assertEqual(wh.season_plays(floored, SHOW_KEY, 2),
                         {"trakt": {1: ["2026-03-01T20:00:00.000Z"], 3: [""]}})

    def test_a_film_asked_about_by_name_is_read_whole(self):
        """A panel names one film and wants every play of it, whatever month."""
        asyncio.run(_plays(self.user_id, "trakt", FILM_KEY, [
            ("f1", None, None, "2019-05-01T20:00:00Z"),
            ("f2", None, None, "2026-02-01T20:00:00Z")], own="41"))
        state = self._state(FILM_KEY, seasons=frozenset())
        self.assertEqual(wh.film_plays(state, FILM_KEY), [
            ("2019-05-01T20:00:00.000Z", "trakt"), ("2026-02-01T20:00:00.000Z", "trakt")])

    def test_a_service_numbers_its_films_and_shows_apart(self):
        """Trakt's film 41 and Trakt's show 41 are two titles: a film asked about
        by its own id is handed no play of the show holding the same number, and
        the show none of the film's."""
        asyncio.run(_plays(self.user_id, "trakt", SHOW_KEY,
                           [("t1", 2, 1, "2026-03-01T20:00:00Z")], own="41"))
        asyncio.run(_plays(self.user_id, "trakt", "movie:tmdb:9",
                           [("f1", None, None, "2026-04-01T20:00:00Z")], own="41"))
        state = asyncio.run(wh.load_state(self.user_id, [
            wh.Wanted(FILM_KEY, {"trakt": "41"}),
            wh.Wanted("show:tmdb:1", {"trakt": "41"}, frozenset({2}))]))
        self.assertEqual(wh.film_plays(state, FILM_KEY),
                         [("2026-04-01T20:00:00.000Z", "trakt")])
        self.assertEqual(wh.film_plays(state, SHOW_KEY), [])
        self.assertEqual(wh.season_plays(state, "show:tmdb:1", 2),
                         {"trakt": {1: ["2026-03-01T20:00:00.000Z"]}})


class APlaysDayIsTheViewersTests(AppTestCase):
    """One zone rule for every day a play becomes. A season finished at 21:00 on
    11 November in New York is 02:00 UTC on the 12th: its finish day and each
    service's day are the 11th, and its floor is compared in the same zone."""

    STATE = {"shows": {SHOW_KEY: {"seasons": {"1": {
        "trakt": {"1": "2026-11-11T20:00:00.000Z", "2": "2026-11-12T02:00:00.000Z"}}}}}}

    def test_the_finish_day_and_each_services_day_agree(self):
        finished = wh.season_completed_map(self.STATE, NEW_YORK)[(SHOW_KEY, 1)]
        by_service = wh.season_dates_by_source(self.STATE, NEW_YORK)[(SHOW_KEY, 1)]
        self.assertEqual((finished, by_service), ("2026-11-11", {"trakt": "2026-11-11"}))

    def test_a_floor_is_compared_with_the_viewers_day(self):
        """A floor of the 12th — a day of the viewer's own — does not keep an
        evening of the 11th because UTC had already turned over."""
        floored = wh.apply_history_floor(self.STATE, {(SHOW_KEY, 1): "2026-11-12"}, NEW_YORK)
        self.assertEqual(wh.watched_map(floored)[(SHOW_KEY, 1)], {"trakt": 0})


class _CalendarPanelTestCase(AppTestCase):
    """The calendar's details panel, signed in, for a title this viewer has
    watched and never tracked."""

    def make_settings(self):
        return Settings(public_base_url=ORIGIN, trakt_client_id="tcid", timezone="UTC")

    def setUp(self):
        super().setUp()
        self.user_id = self.make_user("viewer", calendar_approved=True)
        self.sign_in_as(self.user_id)

    def _open(self, query: str, trakt: dict) -> DetailsPanel:
        with patch.object(trakt_transport, "shared_client", return_value=_TraktClient(trakt)), \
             patch.object(simkl_transport, "cached_get", new=_simkl_answers({})):
            resp = self.client.get(f"/calendar/fragments/details?{query}")
        self.assertEqual(resp.status_code, 200, resp.text)
        return DetailsPanel(resp.text)


class APanelDrawsEveryWatchedTitleTests(_CalendarPanelTestCase):

    SHOW = {"title": "Rewatched", "overview": "Words.", "network": "HBO"}
    EPISODES = [{"number": n, "title": f"Ep {n}", "first_aired": "2025-01-01T20:00:00Z"}
                for n in (1, 2, 3)]

    def setUp(self):
        super().setUp()
        # Episode 1 three times at Trakt, once in Simkl's library; episode 2 once
        # at Trakt; episode 3 only in Simkl's library.
        asyncio.run(_plays(self.user_id, "trakt", SHOW_KEY, [
            ("t1", 2, 1, "2025-01-03T20:00:00Z"), ("t2", 2, 1, "2025-06-04T20:00:00Z"),
            ("t3", 2, 1, "2026-02-05T20:00:00Z"), ("t4", 2, 2, None)], own="203330"))
        asyncio.run(_plays(self.user_id, "simkl", SHOW_KEY, [
            (entry_play_id("90", 2, 1), 2, 1, "2025-01-03T21:00:00Z"),
            (entry_play_id("90", 2, 3), 2, 3, "2025-01-09T21:00:00Z")], own="90"))

    def _panel(self) -> DetailsPanel:
        return self._open("media=show&trakt=203330&season=2&key=show%3Atmdb%3A777", {
            "shows/203330": self.SHOW, "shows/203330/seasons/2": self.EPISODES})

    def test_a_title_nobody_tracks_draws_its_ticks(self):
        """No roster row, no tracker access: the plays are the whole history."""
        panel = self._panel()
        self.assertEqual(panel.watched, [1, 2, 3])
        self.assertEqual(panel.by_source, {"simkl": [1, 3], "trakt": [1, 2]})

    def test_times_watched_is_the_most_one_log_holds_and_every_play_is_listed(self):
        said, listed = self._panel().plays(1)
        self.assertEqual(said, "×3")
        self.assertEqual(listed, [
            ("5 February 2026", "Trakt"), ("4 June 2025", "Trakt"),
            ("3 January 2025", "Simkl · library date"), ("3 January 2025", "Trakt")])

    def test_once_is_said_by_the_tick_and_the_button_only_offers_when(self):
        said, listed = self._panel().plays(2)
        self.assertEqual(said, "📅")
        self.assertEqual(listed, [("Day not recorded", "Trakt")])

    def test_a_library_date_alone_counts_nothing_and_is_still_listed(self):
        panel = self._panel()
        said, listed = panel.plays(3)
        self.assertEqual(said, "📅")
        self.assertEqual(listed, [("9 January 2025", "Simkl · library date")])
        self.assertIn("<li class=\"p-head\">Watched</li>", panel.html)

    def test_the_popover_needs_no_script(self):
        """A `popovertarget` and the list it names — the browser opens it."""
        html = self._panel().html
        self.assertIn('popovertarget="epPlays-2-1"', html)
        self.assertIn('<ul class="plays-menu" id="epPlays-2-1" popover>', html)


class AnEpisodeMarkedHereTests(_CalendarPanelTestCase):
    """An episode play of the app's own history (providers.LOCAL_HISTORY) on a
    season pane: the app's own history is no service, so its tick names it by its
    history's label, links nowhere and wears no service mark — asking the
    services' table about it failed the whole pane, on every surface."""

    SHOW = APanelDrawsEveryWatchedTitleTests.SHOW
    EPISODES = APanelDrawsEveryWatchedTitleTests.EPISODES
    LOCAL = "local"

    def setUp(self):
        super().setUp()
        asyncio.run(_plays(self.user_id, "trakt", SHOW_KEY, [
            ("t1", 2, 1, "2025-01-03T20:00:00Z")], own="203330"))
        asyncio.run(_plays(self.user_id, self.LOCAL, SHOW_KEY, [
            ("mine", 2, 2, "2025-02-03T20:00:00Z")], own=None))

    def _panel(self) -> DetailsPanel:
        return self._open("media=show&trakt=203330&season=2&key=show%3Atmdb%3A777", {
            "shows/203330": self.SHOW, "shows/203330/seasons/2": self.EPISODES})

    def test_the_pane_draws_both_sources_ticks(self):
        from app import chrome
        panel = self._panel()
        self.assertEqual(panel.by_source, {"trakt": [1], self.LOCAL: [2]})
        self.assertEqual(panel.watched, [1, 2])
        # Its tick is text, not a link, and names the app's own history.
        self.assertNotIn(f'<a class="ep-check svc-{self.LOCAL}', panel.html)
        self.assertIn(f"{chrome.PRODUCT_NAME} recorded this", panel.html)
        # The disagreement note names both by their own names.
        self.assertIn(f"{chrome.PRODUCT_NAME} recorded 1", panel.html)
        self.assertNotIn("local recorded", panel.html)

    def test_its_play_is_listed_by_its_sources_name(self):
        from app import chrome
        said, listed = self._panel().plays(2)
        self.assertEqual(listed, [("3 February 2025", chrome.PRODUCT_NAME)])


class AFilmSaysHowManyTimesTests(_CalendarPanelTestCase):

    FILM = {"title": "Seen Twice", "overview": "A film."}

    def _panel(self) -> DetailsPanel:
        return self._open("media=movie&trakt=41&key=movie%3Atmdb%3A555",
                          {"movies/41": self.FILM})

    def test_a_film_watched_twice(self):
        asyncio.run(_plays(self.user_id, "trakt", FILM_KEY, [
            ("f1", None, None, "2019-05-01T20:00:00Z"),
            ("f2", None, None, "2026-02-01T20:00:00Z")], own="41"))
        self.assertEqual(self._panel().film_watched, (
            "Watched 2 times", "×2", [("1 February 2026", "Trakt"), ("1 May 2019", "Trakt")]))

    def test_a_film_watched_once(self):
        asyncio.run(_plays(self.user_id, "trakt", FILM_KEY,
                           [("f1", None, None, "2019-05-01T20:00:00Z")], own="41"))
        self.assertEqual(self._panel().film_watched,
                         ("Watched 1 time", "📅", [("1 May 2019", "Trakt")]))

    def test_a_film_added_by_hand_names_the_app_as_its_source(self):
        """The app's own play is no service and has no logo: it is named by its
        history source, and the panel draws rather than failing."""
        from app import chrome, providers
        asyncio.run(stored_plays.upsert(self.user_id, providers.LOCAL_HISTORY, [
            stored_plays.Play("hand-1", "movie", _epoch("2026-02-01T20:00:00Z"),
                              ids={"tmdb": "555"}, own_id=None, season=None, number=None,
                              title_key=FILM_KEY)], news=False))
        self.assertEqual(self._panel().film_watched, (
            "Watched 1 time", "📅", [("1 February 2026", chrome.PRODUCT_NAME)]))

    def test_a_film_never_watched_says_nothing(self):
        panel = self._panel()
        self.assertEqual(panel.film_watched, ("", "", []))
        self.assertFalse(panel.draws_plays)


class TheTrackersFilmPanelTests(_DetailsRouteTestCase):
    """A watched film's row on the tracker opens a panel that says the same."""

    def test_it_says_how_many_times(self):
        asyncio.run(_plays(self.user_id, "trakt", FILM_KEY, [
            ("f1", None, None, "2019-05-01T12:00:00Z"),
            ("f2", None, None, f"{wh.month_bounds(_this_month())[0]}T12:00:00Z")], own="41"))
        with patch.object(trakt_transport, "shared_client",
                          return_value=_TraktClient({"movies/41": {"title": "Seen Twice"}})), \
             patch.object(simkl_transport, "cached_get", new=_simkl_answers({})):
            resp = self.client.get(f"/distrakt/fragments/details?key={FILM_KEY}")
        self.assertEqual(resp.status_code, 200, resp.text)
        said, button, listed = DetailsPanel(resp.text).film_watched
        self.assertEqual((said, button, len(listed)), ("Watched 2 times", "×2", 2))


def _this_month() -> str:
    from app.clock import today
    day = today()
    return f"{day.year:04d}-{day.month:02d}"


class ARecordBuiltWithoutPlaysHoldsNoneTests(AppTestCase):
    """The share page's record: `for_season(..., plays=False)` holds no count and
    no day for a template to draw, whatever the viewer watched."""

    def test_no_plays_without_asking(self):
        user_id = self.make_user("owner")
        asyncio.run(_plays(user_id, "trakt", SHOW_KEY, [
            ("t1", 2, 1, "2025-01-03T20:00:00Z"), ("t2", 2, 1, "2026-02-05T20:00:00Z")],
            own="203330"))
        key = ItemKey("show", "tmdb", "777")
        ticks_only = asyncio.run(episode_progress.for_season(
            user_id, key, 2, {"trakt": "203330"}, plays=False))
        full = asyncio.run(episode_progress.for_season(
            user_id, key, 2, {"trakt": "203330"}, plays=True))
        self.assertTrue(ticks_only.watched(1))
        self.assertIsNone(ticks_only.plays(1))
        self.assertEqual(full.plays(1).times, 2)

    def test_plays_is_a_keyword_every_caller_states(self):
        import inspect
        parameter = inspect.signature(episode_progress.for_season).parameters["plays"]
        self.assertIs(parameter.default, inspect.Parameter.empty)
        self.assertIs(parameter.kind, inspect.Parameter.KEYWORD_ONLY)


class TakingBackAPlayMadeHereTests(_DetailsRouteTestCase):
    """The ✕ beside a play in a panel's list: offered on the app's own plays of a
    film alone, and answered with the film's block drawn again. A service's play
    is that service's record — its next pass would read it straight back."""

    FILM = {"title": "Seen Twice", "overview": "A film."}

    def setUp(self):
        super().setUp()
        asyncio.run(_plays(self.user_id, "trakt", FILM_KEY,
                           [("f1", None, None, "2013-11-21T01:17:00Z")], own="41"))
        asyncio.run(marks.mark(self.user_id, marks.Film(FILM_KEY, {"tmdb": 555}),
                               marks.At(_epoch("2026-02-01T12:00:00Z")), settings=None))

    def _panel(self) -> str:
        with patch.object(trakt_transport, "shared_client",
                          return_value=_TraktClient({"movies/41": self.FILM})), \
             patch.object(simkl_transport, "cached_get", new=_simkl_answers({})):
            resp = self.client.get("/calendar/fragments/details?media=movie&trakt=41"
                                   "&key=movie%3Atmdb%3A555")
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.text

    def _removals(self, html: str) -> list[dict]:
        import json
        import re
        from html import unescape
        return [json.loads(unescape(vals)) for vals in re.findall(
            r'class="p-remove".*?hx-vals=\'([^\']*)\'', html, re.S)]

    def _local_plays(self) -> int:
        from app import db, providers
        return asyncio.run(db.fetch_value(
            "SELECT COUNT(*) FROM watch_plays WHERE user_id = ? AND source = ?",
            (self.user_id, providers.LOCAL_HISTORY)))

    def test_only_the_apps_own_play_carries_a_remove(self):
        removals = self._removals(self._panel())
        self.assertEqual(len(removals), 1)
        self.assertEqual(removals[0]["key"], FILM_KEY)

    def test_removing_it_redraws_the_films_block_without_it(self):
        vals, = self._removals(self._panel())
        resp = self.client.post("/api/distrakt/remove-play", json=vals)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._local_plays(), 0)
        self.assertIn('class="details-section-title film-watched"', resp.text)
        self.assertIn("Watched 1 time", resp.text)
        self.assertNotIn("p-remove", resp.text)
        self.assertNotIn("1 February 2026", resp.text)

    def test_a_removal_asks_the_month_to_fetch_itself_again(self):
        """An open month's films are its plays: the film whose last play in the
        month this was leaves the list, rather than staying with nothing behind
        it and refusing its own Remove."""
        vals, = self._removals(self._panel())
        resp = self.client.post("/api/distrakt/remove-play", json=vals)
        self.assertIn("month-changed", resp.headers.get("HX-Trigger", ""))

    def test_a_services_play_is_not_removed_by_naming_its_instant(self):
        resp = self.client.post("/api/distrakt/remove-play",
                                json={"key": FILM_KEY, "at": "2013-11-21T01:17:00Z"})
        self.assertNotIn("month-changed", resp.headers.get("HX-Trigger", ""))
        from app import db
        self.assertEqual(asyncio.run(db.fetch_value(
            "SELECT COUNT(*) FROM watch_plays WHERE user_id = ? AND source = 'trakt'",
            (self.user_id,))), 1)
        self.assertEqual(self._local_plays(), 1)

    def test_the_store_refuses_a_source_read_back_from_its_service(self):
        with self.assertRaises(stored_plays.NotHeldHere):
            asyncio.run(stored_plays.remove_held(self.user_id, "trakt", FILM_KEY,
                                                 _epoch("2013-11-21T01:17:00Z")))
