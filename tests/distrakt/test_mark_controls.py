"""The controls that mark something watched here, and take it back — the routes a
details panel's episode rows, a film's block and a tracker row post to
(app/distrakt/routes.py), and what each answers.

THE PROMISES:
  - A MARK IS OFFERED BY ONE PREDICATE (marks.offered) and every mark route asks
    it; a refused viewer is told so and nothing is written. Taking one's own
    plays back is NOT asked it.
  - A TARGET IS NAMED BY REFERENCE and read back from the store: a key the store
    has never met names nothing.
  - A CATCH-UP marks only episodes no source holds, up to the one pressed.
  - UNDO takes back exactly what its press inserted, by a signed token; a forged,
    expired or another viewer's token removes nothing and says so.
  - THE ✕ removes one play — the episode and the instant name it — and an
    undated one by the id the app spells for it.
  - THE SEASON WIPE is two presses on one route: the first writes nothing and
    shows the count; the second acts only while the count is still true.
  - A TRACKER ROW offers its next episode where marks are offered.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from zoneinfo import ZoneInfo

from app import db, distrakt as distrakt_store, providers
from app.distrakt import episode_progress, mark_undo, marks
from app.distrakt import routes as distrakt_routes
from app.metadata import descriptions
from app.metadata import plays as stored_plays
from app.providers.base import Source
from tests.distrakt.test_marks import _answer
from tests.distrakt.test_month_fragment import KEY, MonthFragmentTestCase
from tests.distrakt.test_without_a_service import _NoServiceCase
from tests.support import statements_per_transaction, store_watches

LOCAL = providers.LOCAL_HISTORY
SHOW = str(KEY)
STYLESHEET = (Path(__file__).resolve().parents[2] / "app" / "static" / "css"
              / "style.css").read_text(encoding="utf-8")


def _describe_show(aired=("2020-01-02", "2020-01-09", "2020-01-16", "2020-01-23", "")):
    """Season 1 of the show described by Trakt — the service the walk asks for a
    title carrying its id here — in the store, so the title is known and a block
    lists its episodes: four aired, the fifth undated."""
    answer = _answer("trakt", 500, 1, episodes=list(enumerate(aired, start=1)))
    answer["ids"] = {"trakt": 500, "tmdb": 500}
    asyncio.run(descriptions.store(Source.TRAKT, "show", "500", answer,
                                   asked_season=1, tz=ZoneInfo("UTC")))


class _ControlsCase(_NoServiceCase):

    def setUp(self):
        super().setUp()
        _describe_show()

    def post(self, path: str, body: dict, query: str = ""):
        resp = self.client.post(path + query, json=body)
        self.assertEqual(resp.status_code, 200, resp.text[:400])
        return resp

    def mark(self, body: dict, query: str = ""):
        return self.post("/api/distrakt/mark", {"key": SHOW, "season": 1, **body}, query)

    def local_plays(self, user_id=None) -> list[tuple]:
        return [tuple(row) for row in asyncio.run(db.fetch_all(
            "SELECT season, number, watched_at FROM watch_plays WHERE user_id = ? "
            "AND source = ? ORDER BY season, number, watched_at",
            (user_id or self.user_id, LOCAL)))]

    @staticmethod
    def undo_token(html: str) -> str:
        found = re.search(r'hx-post="/api/distrakt/undo"[^>]*hx-vals=\'([^\']*)\'', html)
        if found is None:
            found = re.search(r'hx-vals=\'([^\']*)\'[^>]*>Undo<', html)
        return json.loads(unescape(found.group(1)))["token"] if found else ""


class TheWhenPopupTests(_ControlsCase):

    def popup(self, query: str) -> str:
        resp = self.client.get(f"/distrakt/fragments/mark-when?{query}")
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        return unescape(resp.text)

    def test_it_offers_every_way_of_saying_when(self):
        html = self.popup(f"key={SHOW}&season=1&number=2")
        for said in ("Mark E02 watched — when?", "Just now", "On its air date", "Day unknown",
                     'type="datetime-local"', "Between viewings", 'hx-trigger="intersect once"'):
            self.assertIn(said, html)
        self.assertNotIn("disabled", html)

    def test_on_its_air_date_is_disabled_where_no_date_is_known(self):
        html = self.popup(f"key={SHOW}&season=1&number=5")
        self.assertIn('disabled title="No air date is known for it"', html)

    def test_a_catch_up_asks_about_every_episode_up_to_it(self):
        html = self.popup(f"key={SHOW}&season=1&number=5&upto=1")
        self.assertIn("Mark every episode up to E05 you haven't watched", html)
        self.assertIn("On their air dates", html)
        self.assertNotIn("disabled", html)

    def test_a_key_the_store_never_met_names_nothing(self):
        self.assertIn("That title isn't known here.",
                      self.popup("key=show:tmdb:999999&season=1&number=1"))

    def test_a_row_posts_into_the_month(self):
        year, month = self.current
        html = self.popup(f"key={SHOW}&season=1&number=1&on=row&year={year}&month={month}")
        self.assertIn(f'hx-post="/api/distrakt/mark?year={year}&month={month}"', html)
        self.assertIn('hx-target="#distraktShowList"', html)


class MarkingTests(_ControlsCase):

    def test_a_mark_from_a_panel_redraws_its_block_with_an_undo(self):
        resp = self.mark({"number": 3, "when": "now"})
        html = unescape(resp.text)
        self.assertIn('class="ep-progress" id="epProgress-1"', html)
        self.assertIn("Marked E03 watched.", html)
        self.assertTrue(self.undo_token(resp.text))
        self.assertIn("month-changed", resp.headers.get("HX-Trigger", ""))
        self.assertEqual([(s, n) for s, n, _at in self.local_plays()], [(1, 3)])

    def undo_in_the_panel(self, html: str, body: dict) -> str:
        """Press the Undo the panel's answer drew, as the panel posts it."""
        token = self.undo_token(html)
        self.assertTrue(token, "the answer drew no Undo")
        return unescape(self.post("/api/distrakt/undo", {"token": token, "on": "panel",
                                                         **body}).text)

    def test_a_panel_catch_up_says_what_it_marked_and_its_undo_takes_it_back(self):
        resp = self.mark({"number": 3, "upto": 1, "when": "now"})
        html = unescape(resp.text)
        self.assertIn('class="ep-progress" id="epProgress-1"', html)
        self.assertIn('class="ep-notice" role="status">Marked E01–E03 watched.', html)
        undone = self.undo_in_the_panel(resp.text, {"key": SHOW, "season": 1})
        self.assertIn("Took back 3 plays.", undone)
        self.assertIn('class="ep-progress" id="epProgress-1"', undone)
        self.assertEqual(self.local_plays(), [])

    def test_an_episodes_undo_from_the_panel_takes_it_back(self):
        resp = self.mark({"number": 2, "when": "now"})
        undone = self.undo_in_the_panel(resp.text, {"key": SHOW, "season": 1})
        self.assertIn("Took back 1 play.", undone)
        self.assertEqual(self.local_plays(), [])

    def test_a_films_panel_says_what_it_marked_and_its_undo_takes_it_back(self):
        asyncio.run(descriptions.store(Source.TRAKT, "movie", "603", {
            **_answer("trakt", 603, None, first_aired="1999-03-31"),
            "ids": {"trakt": 603, "tmdb": 603}}, asked_season=None, tz=ZoneInfo("UTC")))
        resp = self.post("/api/distrakt/mark", {"key": "movie:tmdb:603", "when": "now"})
        html = unescape(resp.text)
        self.assertIn("film-watched", html)
        self.assertIn('class="ep-notice" role="status">Marked watched.', html)
        undone = self.undo_in_the_panel(resp.text, {"key": "movie:tmdb:603"})
        self.assertIn("Took back 1 play.", undone)
        self.assertIn("film-watched", undone)
        self.assertEqual(asyncio.run(db.fetch_all(
            "SELECT 1 FROM watch_plays WHERE user_id = ? AND media = 'movie'",
            (self.user_id,))), [])

    def test_a_refused_panel_mark_keeps_the_block_and_says_why_in_it(self):
        """The panel's press swaps its whole block, so a refusal is drawn as the
        block again with the sentence as its notice — never the sentence alone,
        which took the season's episode rows off the panel."""
        html = unescape(self.mark({"number": 1, "when": "sometime"}).text)
        self.assertIn('class="ep-progress" id="epProgress-1"', html)
        self.assertIn('class="ep-notice err" role="status">Say when you watched it.', html)
        self.assertIn('class="ep-num">E01<', html)
        self.assertNotIn("mw-refusal", html)
        self.assertEqual(self.local_plays(), [])

    def test_on_its_air_date_files_each_episode_on_its_day(self):
        self.mark({"number": 4, "upto": 1, "when": "aired"})
        self.assertEqual([(n, datetime.fromtimestamp(at, timezone.utc).date().isoformat())
                          for _s, n, at in self.local_plays()],
                         [(1, "2020-01-02"), (2, "2020-01-09"), (3, "2020-01-16"),
                          (4, "2020-01-23")])

    def test_a_catch_up_marks_only_what_nothing_holds(self):
        asyncio.run(store_watches(self.user_id, SHOW, {1: [1, 2]}, "trakt",
                                  ids={"trakt": 500, "tmdb": 500}))
        resp = self.mark({"number": 4, "upto": 1, "when": "unknown"})
        self.assertIn("Marked E03–E04 watched.", unescape(resp.text))
        self.assertEqual([n for _s, n, _at in self.local_plays()], [3, 4])

    def test_a_catch_up_with_nothing_left_writes_nothing(self):
        self.mark({"number": 2, "upto": 1, "when": "now"})
        resp = self.mark({"number": 2, "upto": 1, "when": "now"})
        self.assertIn("Every episode up to it is already watched.", unescape(resp.text))
        self.assertEqual(len(self.local_plays()), 2)

    def test_a_moment_is_read_in_the_viewers_zone(self):
        when = distrakt_routes._when_of({"when": "at", "at": "2026-03-01T19:30"},
                                        ZoneInfo("America/New_York"))
        self.assertEqual(when, marks.At(int(datetime(2026, 3, 2, 0, 30,
                                                     tzinfo=timezone.utc).timestamp())))

    def test_a_moment_still_ahead_is_refused(self):
        resp = self.mark({"number": 1, "when": "at", "at": "2999-01-01T10:00"})
        self.assertIn(marks.NOT_YET, unescape(resp.text))
        self.assertEqual(self.local_plays(), [])

    def test_a_between_naming_another_viewers_play_is_refused(self):
        other = self.make_user("someone", distrakt_approved=True)
        asyncio.run(store_watches(other, SHOW, {1: {1: "2026-01-01T20:00:00Z"}}, "trakt",
                                  ids={"trakt": 500}))
        theirs = asyncio.run(db.fetch_one("SELECT play_id FROM watch_plays WHERE user_id = ?",
                                          (other,)))["play_id"]
        resp = self.mark({"number": 1, "when": "between",
                          "after_source": "trakt", "after_play": theirs})
        self.assertIn(marks.VIEWING_GONE, unescape(resp.text))
        self.assertEqual(self.local_plays(), [])

    def test_a_film_from_its_panel_is_the_same_play_add_a_film_makes(self):
        asyncio.run(descriptions.store(Source.TRAKT, "movie", "603", {
            **_answer("trakt", 603, None, first_aired="1999-03-31"),
            "ids": {"trakt": 603, "tmdb": 603}}, asked_season=None, tz=ZoneInfo("UTC")))
        resp = self.post("/api/distrakt/mark", {"key": "movie:tmdb:603", "when": "aired"})
        self.assertIn('film-watched', resp.text)
        noon = marks.day_instant(datetime(1999, 3, 31).date())
        (row,) = asyncio.run(db.fetch_all(
            "SELECT play_id FROM watch_plays WHERE user_id = ? AND media = 'movie'",
            (self.user_id,)))
        self.assertEqual(row["play_id"], marks.play_id("movie:tmdb:603", marks.Item(None, None),
                                                       noon))

    def test_a_viewer_with_a_service_is_offered_no_mark_and_nothing_is_written(self):
        self.link_identity(self.user_id, "trakt", 901, "tok")
        resp = self.mark({"number": 1, "when": "now"})
        self.assertIn(distrakt_routes.NOT_OFFERED, unescape(resp.text))
        self.assertIn('class="ep-progress"', resp.text)
        self.assertEqual(self.local_plays(), [])
        popup = self.client.get(f"/distrakt/fragments/mark-when?key={SHOW}&season=1&number=1")
        self.assertIn(distrakt_routes.NOT_OFFERED, unescape(popup.text))

    def test_a_row_mark_answers_with_the_month_and_its_undo(self):
        self.list_one()
        year, month = self.current
        outer, season, calendar = self.offline()
        with outer, season, calendar:
            resp = self.mark({"number": 1, "when": "now", "on": "row"},
                             f"?year={year}&month={month}")
        html = unescape(resp.text)
        self.assertIn("Marked E01 watched.", html)
        self.assertIn('hx-post="/api/distrakt/undo', html)
        self.assertIn("is-offer", html)


class UndoTests(_ControlsCase):

    def test_undo_takes_back_exactly_what_its_press_inserted(self):
        self.mark({"number": 1, "when": "unknown"})
        resp = self.mark({"number": 3, "upto": 1, "when": "unknown"})
        token = self.undo_token(resp.text)
        undone = self.post("/api/distrakt/undo", {"token": token, "on": "panel",
                                                  "key": SHOW, "season": 1})
        self.assertIn("Took back 2 plays.", unescape(undone.text))
        self.assertEqual([n for _s, n, _at in self.local_plays()], [1])

    def test_a_press_that_inserted_nothing_offers_no_undo(self):
        self.mark({"number": 1, "when": "unknown"})
        again = self.mark({"number": 1, "when": "unknown"})
        self.assertIn(marks.ALREADY_MARKED, unescape(again.text))
        self.assertEqual(self.undo_token(again.text), "")

    def test_a_forged_expired_or_anothers_token_removes_nothing(self):
        resp = self.mark({"number": 1, "when": "now"})
        token = self.undo_token(resp.text)
        other = self.make_user("other viewer", distrakt_approved=True)
        theirs = mark_undo.mint(other, [marks.play_id(SHOW, marks.Item(1, 1), db.now())])
        expired = mark_undo.mint(self.user_id, [marks.play_id(SHOW, marks.Item(1, 1), 0)],
                                 now=0)
        for name, sent in (("forged", token[:-2] + ("AA" if not token.endswith("AA") else "BB")),
                           ("another's", theirs), ("expired", expired)):
            with self.subTest(name):
                undone = self.post("/api/distrakt/undo", {"token": sent, "on": "panel",
                                                          "key": SHOW, "season": 1})
                self.assertIn("nothing was removed", unescape(undone.text))
                self.assertEqual(len(self.local_plays()), 1)

    def test_an_undo_that_breaks_a_completion_says_it_reopened(self):
        self.list_one()
        self.month(*self.current)
        marked = asyncio.run(marks.mark(
            self.user_id, marks.Episodes(SHOW, 1, tuple(range(1, 11)), {"tmdb": 500}),
            marks.NOW, settings=self.settings()))
        self.month(*self.current)
        self.assertIsNotNone(asyncio.run(distrakt_store.find_month_record(
            self.user_id, distrakt_store.month_key(*self.current),
            distrakt_store.RecordKind.COMPLETED, KEY, 1)))
        outer, season, calendar = self.offline()
        with outer, season, calendar:
            undone = self.post("/api/distrakt/undo", {
                "token": mark_undo.mint(self.user_id, marked.inserted_ids),
                "on": "panel", "key": SHOW, "season": 1})
        self.assertIn("is back on your list", unescape(undone.text))


class RemovingOnePlayTests(_ControlsCase):

    def test_the_cross_removes_that_episodes_play_and_keeps_the_others_at_that_instant(self):
        self.mark({"number": 3, "upto": 1, "when": "now"})
        (_s, _n, at), *_ = self.local_plays()
        stamp = datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")
        resp = self.post("/api/distrakt/remove-play", {"key": SHOW, "season": 1, "number": 2,
                                                       "at": stamp})
        self.assertIn("Play removed.", unescape(resp.text))
        self.assertEqual([n for _s, n, _at in self.local_plays()], [1, 3])

    def test_an_undated_play_is_named_by_the_id_the_app_spells_for_it(self):
        self.mark({"number": 2, "when": "unknown"})
        self.post("/api/distrakt/remove-play", {"key": SHOW, "season": 1, "number": 2, "at": ""})
        self.assertEqual(self.local_plays(), [])

    def test_a_services_play_at_the_same_moment_is_untouched(self):
        asyncio.run(store_watches(self.user_id, SHOW, {1: {2: "2026-01-01T20:00:00Z"}}, "trakt",
                                  ids={"trakt": 500, "tmdb": 500}))
        self.post("/api/distrakt/remove-play", {"key": SHOW, "season": 1, "number": 2,
                                                "at": "2026-01-01T20:00:00Z"})
        self.assertEqual(len(asyncio.run(db.fetch_all(
            "SELECT 1 FROM watch_plays WHERE user_id = ? AND source = 'trakt'",
            (self.user_id,)))), 1)

    def test_a_viewer_who_linked_a_service_may_still_take_their_marks_back(self):
        self.mark({"number": 2, "when": "unknown"})
        self.link_identity(self.user_id, "trakt", 902, "tok")
        self.post("/api/distrakt/remove-play", {"key": SHOW, "season": 1, "number": 2, "at": ""})
        self.assertEqual(self.local_plays(), [])


class TheSeasonWipeTests(_ControlsCase):

    def wipe(self, confirm: str = ""):
        return self.post("/api/distrakt/wipe-season",
                         {"key": SHOW, "season": 1, **({"confirm": confirm} if confirm else {})})

    @staticmethod
    def confirm_token(html: str) -> str:
        return json.loads(unescape(re.search(
            r'hx-vals=\'([^\']*"confirm"[^\']*)\'', html).group(1)))["confirm"]

    def test_the_first_press_writes_nothing_and_shows_the_count(self):
        self.mark({"number": 3, "upto": 1, "when": "now"})
        first = self.wipe()
        self.assertIn("This removes the 3 viewings", unescape(first.text))
        self.assertIn("data-open-modal", first.text)
        self.assertEqual(len(self.local_plays()), 3)

    def test_the_second_press_removes_them_and_a_services_plays_stay(self):
        asyncio.run(store_watches(self.user_id, SHOW, {1: [1]}, "trakt",
                                  ids={"trakt": 500, "tmdb": 500}))
        self.mark({"number": 3, "upto": 1, "when": "now"})
        second = self.wipe(self.confirm_token(self.wipe().text))
        self.assertIn("Removed 2 marked viewings of this season.", unescape(second.text))
        self.assertEqual(self.local_plays(), [])
        self.assertEqual(len(asyncio.run(db.fetch_all(
            "SELECT 1 FROM watch_plays WHERE user_id = ? AND source = 'trakt'",
            (self.user_id,)))), 1)

    def test_a_count_that_moved_is_asked_again(self):
        self.mark({"number": 2, "when": "now"})
        token = self.confirm_token(self.wipe().text)
        self.mark({"number": 3, "when": "now"})
        again = self.wipe(token)
        self.assertIn("This removes the 2 viewings", unescape(again.text))
        self.assertEqual(len(self.local_plays()), 2)

    def test_nothing_to_remove_says_so(self):
        self.assertIn("no marks of this season", unescape(self.wipe().text))


class TheBetweenListTests(_ControlsCase):

    def test_it_pages_newest_first_and_each_gap_names_the_plays_either_side(self):
        # The sources that count for this viewer: the app's own history alone.
        for n in range(1, 13):
            asyncio.run(marks.mark(
                self.user_id, marks.Episodes("show:tmdb:800", 1, (n,), {"tmdb": 800}),
                marks.At(int(datetime(2026, 2, n, 20, tzinfo=timezone.utc).timestamp())),
                settings=self.settings()))
        first = self.client.get(f"/distrakt/fragments/mark-between?key={SHOW}&season=1&number=1")
        html = unescape(first.text)
        self.assertEqual(html.count('class="mw-play"'), 10)
        self.assertEqual(html.count("After your latest viewing"), 1)
        self.assertIn("S01E12", html.split('class="mw-play"')[1])
        sentinel = re.search(r'hx-get="(/distrakt/fragments/mark-between[^"]+)"', html)
        second = unescape(self.client.get(unescape(sentinel.group(1))).text)
        self.assertEqual(second.count('class="mw-play"'), 2)
        self.assertNotIn("After your latest viewing", second)
        self.assertIn('"before_play"', second)
        self.assertNotIn("mark-between", second)

    def test_thousands_of_plays_are_asked_for_a_page_at_a_time(self):
        """The popup asks for one page, and every page carries exactly one row
        asking for the next: what a browser loads is what is scrolled to, never
        the history whole."""
        start = int(datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp())
        asyncio.run(stored_plays.upsert(self.user_id, LOCAL, [
            stored_plays.Play(marks.play_id("show:tmdb:801", marks.Item(1, n), start + n * 3600),
                              "show", start + n * 3600, ids={"tmdb": 801}, season=1, number=n,
                              title_key="show:tmdb:801")
            for n in range(1, 2501)], news=False))
        popup = unescape(self.client.get(
            f"/distrakt/fragments/mark-when?key={SHOW}&season=1&number=1").text)
        self.assertEqual(popup.count('hx-trigger="intersect once"'), 1)
        address = re.search(r'hx-get="(/distrakt/fragments/mark-between[^"]+)"', popup).group(1)
        for _page in range(3):
            html = unescape(self.client.get(address).text)
            self.assertEqual(html.count('class="mw-play"'), distrakt_routes.BETWEEN_PAGE)
            self.assertEqual(html.count('hx-trigger="intersect once"'), 1)
            address = re.search(r'hx-get="(/distrakt/fragments/mark-between[^"]+)"',
                                html).group(1)

    def test_the_list_scrolls_in_a_box_of_its_own(self):
        """A row below the list's fold is out of view in every engine only where
        the list is its own scroll box — style.css's `.mw-between` says what
        Firefox did without one."""
        rule = re.search(r"\.mark-when \.mw-between \{([^}]*)\}", STYLESHEET)
        self.assertIsNotNone(rule)
        self.assertIn("max-height:", rule.group(1))
        self.assertIn("overflow-y: auto", rule.group(1))


class TheRowsNextEpisodeTests(_ControlsCase):

    def test_a_listed_row_offers_the_lowest_episode_nothing_holds(self):
        self.list_one()
        self.assertIn("＋ E01", self.month(*self.current).html)
        asyncio.run(marks.mark(self.user_id, marks.Episodes(SHOW, 1, (1, 2), {"tmdb": 500}),
                               marks.NOW, settings=self.settings()))
        self.assertIn("＋ E03", self.month(*self.current).html)

    def test_a_row_with_no_next_episode_holds_its_room(self):
        """So every column before the buttons lines up: a season with nothing
        left to mark — here finished, so on the month's Completed — draws an
        invisible copy of the control wherever another row draws one."""
        self.list_one(season=1)
        self.list_one(title="Finished Season", season=2)
        asyncio.run(marks.mark(self.user_id, marks.Episodes(SHOW, 2, tuple(range(1, 11)),
                                                            {"tmdb": 500}),
                               marks.NOW, settings=self.settings()))
        html = self.month(*self.current).html
        self.assertIn("＋ E01", html)
        self.assertEqual(html.count("distrakt-next is-placeholder"), 1)

    def test_no_row_holds_room_where_none_draws_the_control(self):
        self.list_one()
        asyncio.run(marks.mark(self.user_id, marks.Episodes(SHOW, 1, tuple(range(1, 11)),
                                                            {"tmdb": 500}),
                               marks.NOW, settings=self.settings()))
        self.assertNotIn("distrakt-next", self.month(*self.current).html)


class TheLayoutTests(_ControlsCase):
    """What keeps columns in line is markup and stylesheet rules; these hold
    the parts a template or the stylesheet could quietly lose."""

    def test_a_between_play_names_its_episode_apart_from_its_title(self):
        asyncio.run(marks.mark(self.user_id, marks.Episodes(SHOW, 1, (5,), {"tmdb": 500}),
                               marks.At(int(datetime(2026, 2, 1, 20, tzinfo=timezone.utc)
                                            .timestamp())), settings=self.settings()))
        html = unescape(self.client.get(
            f"/distrakt/fragments/mark-between?key={SHOW}&season=1&number=1").text)
        self.assertRegex(html, r'<span class="mw-play-name">[^<]+</span>'
                               r'<span class="mw-play-ep">S01E05</span>')

    def test_episode_rows_share_the_lists_columns(self):
        self.assertRegex(STYLESHEET, r"\.ep-row \{[^}]*grid-template-columns: subgrid")
        for cell, column in (("ep-num", "num"), ("ep-plays", "plays"), ("mark-act", "mark"),
                             ("mark-act.catch-up", "catch"), ("ep-rating", "rating"),
                             ("ep-date", "date")):
            with self.subTest(cell):
                self.assertRegex(STYLESHEET, rf"\.ep-row > \.{cell} \{{ grid-column: {column};")


class AViewerWithAServiceIsOfferedNoNextEpisodeTests(MonthFragmentTestCase):

    def test_no_next_episode_control(self):
        self.list_one()
        self.assertNotIn("distrakt-next", self.month(*self.current).html)


class TheProgressRecordTests(_ControlsCase):

    def test_the_next_episode_is_the_lowest_unheld_or_none(self):
        self.assertEqual(episode_progress.next_episode(5, {1, 2, 4}), 3)
        self.assertIsNone(episode_progress.next_episode(2, {1, 2}))
        self.assertIsNone(episode_progress.next_episode(0, set()))

    def test_ticks_alone_are_never_markable(self):
        """The share page builds ticks with no plays: nothing to mark there."""
        progress = asyncio.run(episode_progress.for_season(
            self.user_id, KEY, 1, {"tmdb": 500}, plays=False))
        self.assertFalse(progress.markable)
        self.assertTrue(asyncio.run(episode_progress.for_season(
            self.user_id, KEY, 1, {"tmdb": 500}, plays=True)).markable)


class TheUndoTokenTests(_ControlsCase):

    IDS = [marks.play_id(SHOW, marks.Item(1, n), 100) for n in range(1, 4)]

    def test_it_names_its_viewer_and_its_plays_for_a_day(self):
        token = mark_undo.mint(self.user_id, self.IDS, now=1000)
        self.assertEqual(mark_undo.read(token, self.user_id, now=1000), tuple(self.IDS))
        self.assertIsNone(mark_undo.read(token, self.user_id + 1, now=1000))
        self.assertIsNone(mark_undo.read(token, self.user_id,
                                         now=1000 + mark_undo.TOKEN_SECONDS))

    def test_too_many_to_carry_is_no_token(self):
        ids = [marks.play_id(SHOW, marks.Item(1, n), 100) for n in range(mark_undo.MOST_IDS + 1)]
        self.assertIsNone(mark_undo.mint(self.user_id, ids))
        self.assertIsNotNone(mark_undo.mint(self.user_id, ids[:-1]))


class TheUndoDeleteTests(_ControlsCase):

    def test_its_statement_count_does_not_grow_with_what_it_removes(self):
        counts = []
        for size in (10, 100):
            numbers = tuple(range(1, size + 1))
            marked = asyncio.run(marks.mark(
                self.user_id, marks.Episodes(SHOW, 2, numbers, {"tmdb": 500}),
                marks.UNKNOWN, settings=self.settings()))
            with statements_per_transaction() as found:
                asyncio.run(stored_plays.remove_held_ids(self.user_id, LOCAL,
                                                         marked.inserted_ids))
            counts.append(found)
        self.assertEqual(counts[0], counts[1])
        self.assertEqual(counts[0], [2])
