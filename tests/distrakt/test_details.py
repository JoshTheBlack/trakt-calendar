"""The panel behind a tracker row: GET /distrakt/fragments/details.

WHAT THIS FILE IS FOR is the one row the route could not answer about. A season
the month under way has already SETTLED — finished, or given up on — is drawn on
the page from that month's own record, and opening it read "Could not load
details from Trakt". The route was searching the way a watch-history
reconciliation searches, and that search deliberately steps over the month under
way's verdicts, so a season that completed this month missed all three of its
places: it had left the viewer's list when it settled, it is not a premiere, and
the settled walk starts one month earlier.

That is not a two-service problem and never was. Any season completed in the
month being looked at has always had it.

THE ROUTE ANSWERS WITH THE PANEL, not with a payload — the same
templates/_details.html the calendar and the share page open, plus the ticks only
this surface draws — so what is asserted below is what a viewer is shown.
tests.support.DetailsPanel is what reads those back out of the markup.

No network: the transport's pooled client is replaced with a stub that answers
every catalogue path, exactly as the panel's other tests do.
"""
from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, patch

from app import db, distrakt as distrakt_store, metadata
from app.clock import today
from app.config import Settings
from app.metadata import refresh as metadata_refresh
from app.providers.base import Media
from app.providers.trakt import transport
from tests.support import AppTestCase, DetailsPanel, ORIGIN, store_film_play


class _CatalogueClient:
    """An httpx.AsyncClient stand-in answering the three public catalogue paths
    the modal reads. It carries no credential and needs none."""

    def __init__(self, bodies: dict):
        self._bodies = bodies

    async def get(self, url, headers=None, timeout=None):
        path = url.split("?", 1)[0].split("api.trakt.tv/", 1)[-1]
        return _Response(self._bodies.get(path, {}))


class _Response:
    status_code = 200
    text = ""
    headers: dict = {}

    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


SHOW = {"title": "The Agency", "year": 2026, "overview": "Spies.",
        "status": "returning series", "network": "Paramount+", "runtime": 50,
        "genres": ["drama"], "rating": 8.0, "certification": "tv-ma",
        # Trakt publishes these without a scheme; its own reader adds one.
        "images": {"poster": ["walter.trakt.tv/agency.jpg"]}}
PEOPLE = {"cast": [{"person": {"name": "Michael"}, "character": "Martian"}]}
EPISODES = [{"number": n, "title": f"Ep {n}", "first_aired": "2026-08-01T20:00:00.000Z"}
            for n in range(1, 11)]
# The service's season list, which is where a panel's count of seasons comes from.
SEASONS = [{"number": n, "episode_count": 10, "aired_episodes": 10} for n in range(1, 5)]

KEY = "show:tmdb:1"


def _month_back(count: int) -> str:
    """The key of the month `count` months before the one in progress, derived
    from the clock — a written-out month would be a different distance from today
    every month and would test the wrong rule most of them."""
    day = today()
    total = day.year * 12 + (day.month - 1) - count
    return distrakt_store.month_key(total // 12, total % 12 + 1)


def _settled(kind, tid: int = 1, season: int = 2) -> dict:
    return {"ids": {"trakt": 7, "tmdb": tid, "slug": "the-agency"},
            "season": season, "title": "The Agency", "network": "Paramount+",
            "media": "show", "kind": kind, "watched": 10, "total": 10,
            "started_airing": True, "finished_airing": True}


class _DetailsRouteTestCase(AppTestCase):
    """The scaffolding both classes below share: an approved account, a roster
    this route can find a row in, and one HTTP call at a stubbed catalogue.

    Split out rather than inherited from the first test class, because a test
    class that is also somebody's base runs its own cases again under the
    subclass's setUp — which is how a "nothing is on the roster" case ends up
    running against a roster the subclass just settled a row into.
    """

    def make_settings(self):
        # The catalogue half needs a client id and nothing else — the modal's
        # answer is public data plus this account's own stored progress.
        return Settings(public_base_url=ORIGIN, trakt_client_id="cid")

    def setUp(self):
        super().setUp()
        self.user_id = self.make_user("viewer", distrakt_approved=True,
                                      calendar_approved=True)
        self.link_identity(self.user_id, "trakt", 900, "user-token")
        self.sign_in_as(self.user_id)

    def _settle(self, month: str, kind=distrakt_store.RecordKind.COMPLETED,
                season: int = 2) -> None:
        asyncio.run(distrakt_store.add_month_record(
            self.user_id, month, _settled(kind, season=season)))

    def _details(self, season: int = 2, month: str = ""):
        client = _CatalogueClient({
            "shows/7": SHOW, "shows/7/people": PEOPLE, "shows/7/seasons": SEASONS,
            f"shows/7/seasons/{season}": EPISODES,
        })
        viewed = ""
        if month:
            year, number = distrakt_store.parse_month_key(month)
            viewed = f"&year={year}&month={number}"
        # SIMKL KNOWS NOTHING HERE, stubbed rather than left to reach out: a row
        # carrying a Simkl id has Simkl asked for its videos on a whole panel.
        with patch.object(transport, "shared_client", return_value=client), \
             patch("app.providers.simkl.transport.cached_get",
                   new=AsyncMock(return_value=None)):
            return self.client.get(
                f"/distrakt/fragments/details?key={KEY}&season={season}{viewed}")

    def _panel(self, season: int = 2, month: str = "") -> DetailsPanel:
        resp = self._details(season, month)
        self.assertEqual(resp.status_code, 200, resp.text)
        return DetailsPanel(resp.text)

    def _progress(self, source: str, watched: dict) -> None:
        asyncio.run(db.execute(
            "INSERT OR REPLACE INTO distrakt_show_progress "
            "(user_id, media, match_source, match_id, season, source, "
            "watched_episodes_json, trakt_id) VALUES (?,?,?,?,?,?,?,?)",
            (self.user_id, "show", "tmdb", "1", 2, source,
             json.dumps({str(ep): f"{day}T00:00:00Z" for ep, day in watched.items()}), 7)))


class ASeasonSettledInTheMonthBeingViewedTests(_DetailsRouteTestCase):
    """The regression. Everything here is one HTTP call against a roster holding
    exactly one record, which is what the failing page had."""

    def test_a_season_this_month_completed_opens(self):
        """The report, exactly: a season finished while the month was under way,
        answering with the panel reading "Could not load details from Trakt"."""
        self._settle(_month_back(0))
        self.assertIn("Spies.", self._panel().html)

    def test_a_season_this_month_was_given_up_on_opens_too(self):
        """The same row from the other verdict. Both are drawn by the page and
        both were unreachable for the same reason."""
        self._settle(_month_back(0), distrakt_store.RecordKind.ABANDONED)
        self.assertIn("Spies.", self._panel().html)

    def test_a_season_an_earlier_month_settled_still_opens(self):
        """What already worked has to go on working: the search it was already
        doing is still the first thing asked."""
        self._settle(_month_back(1))
        self.assertIn("Spies.", self._panel().html)

    def test_a_premiere_on_a_month_still_ahead_opens_from_that_month(self):
        """REPORTED: every row an import filed onto next month opened on "Not on
        your roster", because the row was looked up from today's month and a
        month ahead's premieres were never searched. The row names the month on
        screen, and the search starts there."""
        ahead = _month_back(-1)
        self._settle(ahead, distrakt_store.RecordKind.SEASON_PREMIERE)
        self.assertIn("Spies.", self._panel(month=ahead).html)
        tabs = self._panel(month=ahead).html
        year, number = distrakt_store.parse_month_key(ahead)
        self.assertIn(f"year={year}", tabs, "a season tab would search from today again")

    def test_a_season_still_on_the_viewers_list_still_opens(self):
        asyncio.run(distrakt_store.add_user_record(self.user_id, {
            **_settled(distrakt_store.RecordKind.KEEPUP), "watched": 3}))
        self.assertIn("Spies.", self._panel().html)

    def test_a_season_nothing_anywhere_knows_about_is_still_refused(self):
        """The refusal is the honest answer for a row this account cannot see,
        and it is what keeps the route from answering about somebody else's
        roster. DRAWN rather than signalled with a status, like every fragment
        here: a non-200 is never swapped into the page."""
        resp = self._details()
        self.assertIn("Not on your roster", resp.text)
        self.assertNotIn("Spies.", resp.text)

    def test_the_watched_episodes_come_back_with_it(self):
        """The private half of the modal, read from this app's own storage — the
        reason the row being findable matters at all is that the settled row is
        where somebody looks to see what they watched."""
        self._settle(_month_back(0))
        self._progress("trakt", {1: "2026-08-01", 2: "2026-08-02"})
        panel = self._panel()
        self.assertEqual(panel.watched, [1, 2])
        self.assertIn("2 watched", panel.html)


class WhoseTicksTheseAreTests(_DetailsRouteTestCase):
    """Which service's watched episodes a modal shows, on an account syncing two.

    THE STATE THIS REPLACED: the read had no `source` predicate, so with a row
    per service the ticks were whichever one the database returned first and the
    viewer was never told whose. Nothing was corrupted — this route only draws —
    but a season reading "6 watched" beside a row counting 8 had no explanation
    on screen, and the second service's ticks did not appear at all.

    THE ANSWER: the UNION, with each service's own list travelling beside it.
    Watching happens once and two services holding a record of it are two
    recordings of the same act, so an episode either saw is one that was watched;
    the per-service lists are what lets the modal say whose a tick is where they
    disagree.
    """

    def make_settings(self):
        # BOTH SERVICES SET UP BY THE OPERATOR, because a tick is only drawn for a
        # service this account can actually be asked about — an instance question
        # before it is an account one. The tests that are about a ONE-service
        # account simply do not link the second.
        return Settings(public_base_url=ORIGIN, trakt_client_id="cid",
                        simkl_client_id="scid", simkl_client_secret="ssecret",
                        simkl_access_token="operator-simkl-token")

    def setUp(self):
        super().setUp()
        self._settle(_month_back(0))

    def _link_simkl(self):
        self.link_identity(self.user_id, "simkl", 901, "simkl-token")

    def test_simkls_ticks_are_rendered_at_all(self):
        """Reported from a browser: an account whose only progress rows came from
        Simkl saw an empty checklist. The read is now per source, so the one row
        there is answers."""
        self._link_simkl()
        self._progress("simkl", {1: "2026-08-01", 3: "2026-08-03"})
        panel = self._panel()
        self.assertEqual(panel.watched, [1, 3])
        self.assertEqual(panel.by_source, {"simkl": [1, 3]})

    def test_two_services_are_a_union_and_not_a_coin_flip(self):
        """The decision, asserted rather than left implicit: neither service's
        list alone is the answer, and which row the database happened to return
        first decides nothing."""
        self._link_simkl()
        self._progress("trakt", {1: "2026-08-01", 2: "2026-08-02"})
        self._progress("simkl", {2: "2026-08-02", 3: "2026-08-03"})
        self.assertEqual(self._panel().watched, [1, 2, 3])

    def test_each_services_own_list_travels_with_it(self):
        """Without these the union would be a number nobody could account for.
        They are what the modal names a tick's recorder from."""
        self._link_simkl()
        self._progress("trakt", {1: "2026-08-01", 2: "2026-08-02"})
        self._progress("simkl", {2: "2026-08-02", 3: "2026-08-03"})
        panel = self._panel()
        self.assertEqual(panel.by_source, {"simkl": [2, 3], "trakt": [1, 2]})
        # And the disagreement is CAPTIONED, which is what those lists are for.
        self.assertIn("Trakt recorded 2", panel.html)
        self.assertIn("Simkl recorded 2", panel.html)

    def test_one_service_alone_still_says_which_one(self):
        """A single-service account gets the same shape rather than a special
        case — the panel decides on its own whether there is a disagreement worth
        captioning, and it can only do that if the attribution is always there.

        WITH ONE SERVICE THE TICK WEARS NO MARK, because there is nothing to
        disambiguate; that is the same rule the caption follows."""
        self._progress("trakt", {1: "2026-08-01"})
        panel = self._panel()
        self.assertEqual(panel.by_source, {"trakt": [1]})
        self.assertNotIn("ep-mark", panel.html)
        self.assertNotIn("recorded 1", panel.html)

    def test_a_season_nobody_watched_still_draws_its_rows_and_its_ticks(self):
        """The empty case is a hollow tick per service, not a missing checklist:
        the ticks are how a reader asks "has anything recorded this at all"."""
        panel = self._panel()
        self.assertEqual(panel.watched, [])
        self.assertEqual(panel.by_source, {})
        self.assertEqual(panel.episodes, list(range(1, 11)))
        self.assertEqual(panel.services, ["trakt"])


class ThePanelIsTheSameOneEverywhereTests(_DetailsRouteTestCase):
    """What this surface does NOT vary, and used to.

    The tracker drew a text-only hero because a roster row carries no picture of
    its own — which was true and was the wrong conclusion: the DESCRIBING SERVICE
    answers with one, on the same lookup this route already makes, so there was
    never a call to be saved by leaving it out. One panel means one panel.
    """

    def setUp(self):
        super().setUp()
        self._settle(_month_back(0))

    def test_a_roster_row_gets_the_describing_services_own_poster(self):
        # THROUGH THE SHARED IMAGE PROXY — this route passes no poster of its
        # own (a roster row has no picture), so the panel falls back to the
        # describing service's answer, and that answer is proxied at the
        # source (app/providers/trakt/detail.py) rather than hotlinked.
        self.assertIn(
            'src="https://wsrv.nl/?url=https%3A%2F%2Fwalter.trakt.tv%2Fagency.jpg&amp;q=90&amp;w=440&amp;we"',
            self._panel().html)

    def test_and_not_the_text_only_hero_it_used_to_get(self):
        """The class that laid the hero out without a picture. Its stylesheet rule
        is gone too, so a template still emitting this would draw a broken box."""
        self.assertNotIn("no-poster", self._panel().html)


class LinkingBackToTheSourceTests(_DetailsRouteTestCase):
    """The panel carries an outbound button per service that knows the title.

    NOT DECORATION: both services ask that their data be linked back to the page
    for the specific item rather than to a homepage, and Simkl's API rules say so
    in writing. A calendar card has drawn these since it existed; the tracker's
    rows carry a network logo and nothing else, so this panel is the only place
    one of its titles can be reached from at all.
    """

    def make_settings(self):
        return Settings(public_base_url=ORIGIN, trakt_client_id="cid",
                        simkl_client_id="scid", simkl_client_secret="ssecret",
                        simkl_access_token="operator-simkl-token")

    def setUp(self):
        super().setUp()
        self._settle(_month_back(0))

    def _relink(self, ids: dict):
        record = _settled(distrakt_store.RecordKind.COMPLETED)
        record["ids"] = ids
        asyncio.run(distrakt_store.add_month_record(
            self.user_id, _month_back(0), record))

    def test_a_title_one_service_knows_gets_one_button(self):
        """The fixture row carries only the old SHARED `slug`, which is nobody's
        in particular — so the link is built from the id, which reaches the same
        page. That is the rule, not a shortfall: handing a name only one service
        uses to the other one produced live 404s."""
        html = self._panel().html
        self.assertIn('href="https://trakt.tv/shows/7"', html)
        self.assertNotIn("simkl.com", html)

    def test_a_title_both_services_know_gets_one_button_each(self):
        self._relink({"trakt": 7, "trakt_slug": "the-agency", "tmdb": 1,
                      "simkl": 55512, "simkl_slug": "the-agency"})
        html = self._panel().html
        self.assertIn('href="https://trakt.tv/shows/the-agency"', html)
        self.assertIn('href="https://simkl.com/tv/55512/the-agency"', html)

    def test_the_readable_name_is_used_where_it_is_that_services_own(self):
        """The id is the FALLBACK. Both services ask that the readable name be
        sent when it is known, because resolving the numeric id costs them a
        lookup and a redirect they need not have done."""
        self._relink({"trakt": 7, "trakt_slug": "the-agency", "tmdb": 1})
        self.assertIn('href="https://trakt.tv/shows/the-agency"', self._panel().html)

    def test_a_name_only_the_other_service_uses_is_never_borrowed(self):
        """The shared column holds whichever service wrote last. A Simkl-only
        name handed to the Trakt link builder is a URL for a title Trakt has
        never heard of — measured as live 404s, which is why it is not read."""
        self._relink({"trakt": 7, "tmdb": 1, "slug": "shingeki-no-kyojin-oad",
                      "simkl_slug": "shingeki-no-kyojin-oad"})
        html = self._panel().html
        self.assertIn('href="https://trakt.tv/shows/7"', html)
        self.assertNotIn("shingeki", html)


class WhoWasASKEDTests(_DetailsRouteTestCase):
    """Every row names the services that could actually be ASKED about this
    title, not the ones that happened to answer yes.

    THE TWO FACTS ARE DIFFERENT AND ONLY ONE OF THEM WAS ON SCREEN. A tick says a
    service recorded an episode; this says the season was looked up there at all.
    Naming only the recorders made "Simkl has this and Trakt has not published it
    yet" and "only Simkl was ever consulted" render identically — and on a season
    where one service lists episodes the other has not, that is the whole question
    somebody opens the list to settle.

    SYNCING A SERVICE IS NOT BEING ABLE TO ASK IT ABOUT THIS TITLE, which is the
    correction the last class of these tests was written against. A record
    carrying no Simkl id cannot be looked up at Simkl however thoroughly the
    account syncs it, and a row saying otherwise reads as a service that checked
    and found nothing.
    """

    def make_settings(self):
        return Settings(public_base_url=ORIGIN, trakt_client_id="cid",
                        simkl_client_id="scid", simkl_client_secret="ssecret",
                        simkl_access_token="operator-simkl-token")

    def setUp(self):
        super().setUp()
        self.link_identity(self.user_id, "simkl", 901, "simkl-token")

    def _settle_with(self, ids: dict):
        """A roster row carrying exactly the ids given, so "which services can be
        asked" is the thing under test rather than a side effect of a fixture."""
        record = _settled(distrakt_store.RecordKind.COMPLETED)
        record["ids"] = ids
        asyncio.run(distrakt_store.add_month_record(
            self.user_id, _month_back(0), record))

    def _sources_per_row(self, panel):
        return re.findall(r'<span class="ep-source">(.*?)</span>', panel.html, re.S)

    def test_both_services_are_named_on_every_row_even_where_they_agree(self):
        self._settle_with({"trakt": 7, "simkl": 55512, "tmdb": 1})
        self._progress("trakt", {1: "2026-08-01"})
        self._progress("simkl", {1: "2026-08-01"})
        labels = self._sources_per_row(self._panel())
        self.assertEqual(len(labels), 10, "every row names who could be asked")
        for text in labels:
            self.assertIn("Trakt", text)
            self.assertIn("Simkl", text)

    def test_a_row_nobody_recorded_still_says_who_could_be_asked(self):
        """The case the recorders-only rule could not express: hollow ticks with
        no names beside them read as "nothing looked", which is not what
        happened."""
        self._settle_with({"trakt": 7, "simkl": 55512, "tmdb": 1})
        self._progress("trakt", {1: "2026-08-01"})
        panel = self._panel()
        self.assertEqual(panel.by_source, {"trakt": [1]})
        # Row 5 was recorded by nobody and is still attributed to both.
        self.assertIn("Simkl", self._sources_per_row(panel)[4])

    def test_a_title_only_one_service_has_an_id_for_names_nobody(self):
        """THE ROW THAT CAUGHT THE FALSE CLAIM, and it is the ordinary shape: a
        season added from one service keeps that service's id and no other, for
        ever, on an account that syncs both. Simkl cannot be asked about it, so
        saying it was would be a service reported as having checked and found
        nothing. The roster row's own counts note says "(Trakt)" for the same
        reason, and the two now agree."""
        self._settle_with({"trakt": 7, "tmdb": 1})
        self._progress("trakt", {1: "2026-08-01"})
        panel = self._panel()
        self.assertEqual(self._sources_per_row(panel), [])
        # The ticks are unchanged — every service the account syncs still gets
        # one, and Simkl's is drawn as text because there is nowhere to send it.
        self.assertEqual(panel.services, ["simkl", "trakt"])
        self.assertNotIn("simkl", panel.tick_links)

    def test_a_service_that_cannot_be_asked_is_drawn_as_not_asked(self):
        """KEPT, NOT OMITTED: the column stays a column down every row. But drawn
        as a dash saying it was never asked rather than a hollow tick, which read
        as "Simkl has not recorded this" about a service nobody had asked."""
        self._settle_with({"trakt": 7, "tmdb": 1})
        self._progress("trakt", {1: "2026-08-01"})
        panel = self._panel()
        self.assertEqual(panel.unasked, ["simkl"])
        self.assertEqual(panel.html.count("Simkl was not asked"), 10,
                         "every row keeps the slot, and says why it is empty")
        self.assertNotIn("Simkl has not recorded this", panel.html)

    def test_a_service_that_can_be_asked_answers_even_when_it_has_nothing(self):
        self._settle_with({"trakt": 7, "simkl": 55512, "tmdb": 1})
        self._progress("trakt", {1: "2026-08-01"})
        panel = self._panel()
        self.assertEqual(panel.unasked, [])
        self.assertIn("Simkl has not recorded this", panel.html)

    def test_a_service_that_recorded_something_was_asked_whatever_its_id(self):
        """Its record came from being asked — a library read matches on the
        shared identity rather than on an id — so a tick it filled is an answer."""
        self._settle_with({"trakt": 7, "tmdb": 1})
        self._progress("trakt", {1: "2026-08-01"})
        self._progress("simkl", {1: "2026-08-01"})
        panel = self._panel()
        self.assertEqual(panel.unasked, [])
        self.assertEqual(panel.by_source, {"trakt": [1], "simkl": [1]})

    def test_one_linked_service_names_nobody_either(self):
        """With one service there is nothing to disambiguate, and a name on every
        row of a one-service checklist is noise — the same rule that stops a
        single tick wearing a mark."""
        user_id = self.make_user("solo", distrakt_approved=True, calendar_approved=True)
        self.link_identity(user_id, "trakt", 905, "user-token")
        self.sign_in_as(user_id)
        asyncio.run(distrakt_store.add_month_record(
            user_id, _month_back(0), _settled(distrakt_store.RecordKind.COMPLETED)))
        self.assertEqual(self._sources_per_row(self._panel()), [])


class ATickPerServiceTests(_DetailsRouteTestCase):
    """What the checklist needs in order to draw a tick for each service and send
    each one somewhere useful.

    THE FAULT, REPORTED FROM A TWO-SERVICE ACCOUNT: every tick opened Trakt, even
    the episodes only the other service had recorded. A tick is what you press to
    go and correct a count, so one that always opens the same service is a
    control pointing at the wrong place for half the rows it is drawn on — and
    the panel had no way to say which half.

    TWO THINGS TRAVEL FOR IT, and neither can be worked out from the watched
    lists. WHICH SERVICES THIS ACCOUNT SYNCS, because a service that recorded
    nothing at all still needs a hollow tick — that empty mark is the whole
    answer to "which of them is missing this", and a service that fell out of the
    payload for having no episodes would leave "Simkl has not recorded this"
    indistinguishable from "this account has no Simkl". And WHICH ID EACH SERVICE
    KNOWS THE TITLE BY, since a service cannot be opened on a title by an id it
    does not issue.
    """

    def make_settings(self):
        # BOTH SERVICES SET UP BY THE OPERATOR, which the base class does not do
        # because its own subject is the catalogue half. Whether a service can be
        # asked for a history is an instance question before it is an account
        # one: a linked identity whose service the instance holds no credentials
        # for is nobody to ask, and must not be given a tick.
        return Settings(public_base_url=ORIGIN, trakt_client_id="cid",
                        simkl_client_id="scid", simkl_client_secret="ssecret",
                        simkl_access_token="operator-simkl-token")

    def setUp(self):
        super().setUp()
        self._settle(_month_back(0))

    def test_every_service_the_account_syncs_is_named(self):
        self.link_identity(self.user_id, "simkl", 901, "simkl-token")
        self._progress("trakt", {1: "2026-08-01"})
        self.assertEqual(self._panel().services, ["simkl", "trakt"])

    def test_a_service_that_recorded_nothing_is_still_named(self):
        """The case the watched lists cannot express. Simkl has a row for this
        account and nothing for this season; its tick has to be drawn hollow
        rather than left off."""
        self.link_identity(self.user_id, "simkl", 901, "simkl-token")
        self._progress("trakt", {1: "2026-08-01"})
        panel = self._panel()
        self.assertNotIn("simkl", panel.by_source)
        self.assertIn("simkl", panel.services)

    def test_one_linked_service_names_only_itself(self):
        """A one-service account must come out of this unchanged: one service
        named, so the checklist draws exactly the single tick it always did with
        no attribution on it."""
        self._progress("trakt", {1: "2026-08-01"})
        self.assertEqual(self._panel().services, ["trakt"])

    def test_each_service_travels_with_the_id_it_knows_the_title_by(self):
        """What a tick's link is built from. A service cannot look a title up
        under a namespace it does not issue, so one id is not enough."""
        self.link_identity(self.user_id, "simkl", 901, "simkl-token")
        links = self._panel().tick_links
        # Trakt is addressable down to the EPISODE, and by the id where no
        # service-specific slug has been learned for the row yet — the shared
        # `slug` beside it is not a safe fallback, because the two services do
        # not agree on what a title's readable name is.
        self.assertEqual(
            links["trakt"],
            "https://app.trakt.tv/shows/7?season=2&view=episode&episode=1")

    def test_a_service_the_row_has_no_id_for_gets_none(self):
        """Rather than a blank or a guess: the checklist draws that tick as plain
        text instead of as a link somewhere unhelpful."""
        self.link_identity(self.user_id, "simkl", 901, "simkl-token")
        panel = self._panel()
        self.assertNotIn("simkl", panel.tick_links)
        self.assertIn("simkl", panel.services)

    def test_an_id_the_roster_row_lacks_is_taken_off_the_progress_row(self):
        """WHERE THE MISSING HALF OF THE LINKS WAS. A season added from Trakt
        keeps a Trakt id and no Simkl one for ever, even on an account syncing
        both — but Simkl's own sync writes the id IT knows the title by onto the
        progress row it stores. Measured on a real roster: 41 of 46 seasons had
        no Simkl id upstairs and one downstairs. Without this, every Simkl tick
        on that roster was drawn as dead text."""
        self.link_identity(self.user_id, "simkl", 901, "simkl-token")
        asyncio.run(db.execute(
            "INSERT OR REPLACE INTO distrakt_show_progress "
            "(user_id, media, match_source, match_id, season, source, "
            "watched_episodes_json, trakt_id, simkl_id) VALUES (?,?,?,?,?,?,?,?,?)",
            (self.user_id, "show", "tmdb", "1", 2, "simkl",
             json.dumps({"1": "2026-08-01T00:00:00Z"}), 7, 55512)))
        self.assertEqual(self._panel().tick_links["simkl"],
                         "https://simkl.com/tv/55512")

    def test_the_roster_row_wins_where_both_hold_an_id(self):
        """The progress rows fill gaps; they do not overrule the record. A row's
        own ids are what every other part of the tracker reads it by."""
        self.link_identity(self.user_id, "simkl", 901, "simkl-token")
        asyncio.run(db.execute(
            "INSERT OR REPLACE INTO distrakt_show_progress "
            "(user_id, media, match_source, match_id, season, source, "
            "watched_episodes_json, trakt_id) VALUES (?,?,?,?,?,?,?,?)",
            (self.user_id, "show", "tmdb", "1", 2, "trakt",
             json.dumps({"1": "2026-08-01T00:00:00Z"}), 999999)))
        self.assertNotIn("999999", self._panel().html)


class TheChecklistsMarksComeFromTheMacroTests(_DetailsRouteTestCase):
    """Where the mark on a two-service tick comes from.

    RENDERED BY THE MACRO THAT OWNS THE FILENAMES (templates/_source_logo.html),
    which is the rule that file states — a third service is one edit there and
    the checklist picks it up. The page used to serialize those marks into a
    JavaScript map because the checklist was built in the browser; the panel is a
    template now, so it calls the macro directly and there is no map to keep in
    step. What is asserted is that each service's tick arrived carrying a mark,
    not what its file is called.
    """

    def make_settings(self):
        return Settings(public_base_url=ORIGIN, trakt_client_id="cid",
                        simkl_client_id="scid", simkl_client_secret="ssecret",
                        simkl_access_token="operator-simkl-token")

    def test_a_tick_for_each_service_carries_that_services_mark(self):
        self.link_identity(self.user_id, "simkl", 903, "simkl-token")
        self._settle(_month_back(0))
        panel = self._panel()
        self.assertEqual(panel.services, ["simkl", "trakt"])
        for source in panel.services:
            with self.subTest(source=source):
                self.assertRegex(
                    panel.html,
                    r'class="ep-check svc-%s[^"]*"[^>]*>\s*<img class="source-logo ep-mark"'
                    % source)


class SeasonTabsOnARosterRowTests(_DetailsRouteTestCase):
    """Paging back through the seasons of a show from its roster row.

    THE ROW IT IS AUTHORIZED BY IS NOT THE SEASON IT DESCRIBES, and that is the
    only thing this surface has to get right that the calendar's does not. A
    roster row is a title AND a season, and the seasons worth paging back through
    are exactly the ones somebody who started tracking a show at season 4 has no
    row for. So a tab's address pins the season the panel was opened from and
    asks about another one: the permission stays "this title is on your roster",
    which is a thing the caller could already see.
    """

    def setUp(self):
        super().setUp()
        self._settle(_month_back(0), season=4)

    def _open(self, season: int = 4) -> DetailsPanel:
        client = _CatalogueClient({
            "shows/7": SHOW, "shows/7/people": PEOPLE, "shows/7/seasons": SEASONS,
            f"shows/7/seasons/{season}": EPISODES,
        })
        with patch.object(transport, "shared_client", return_value=client):
            resp = self.client.get(
                f"/distrakt/fragments/details?key={KEY}&season={season}")
        self.assertEqual(resp.status_code, 200, resp.text)
        return DetailsPanel(resp.text)

    def _press(self, url: str) -> DetailsPanel:
        season = int(parse_qs(urlsplit(url).query)["season"][0])
        client = _CatalogueClient({f"shows/7/seasons/{season}": EPISODES})
        with patch.object(transport, "shared_client", return_value=client):
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200, resp.text)
        return DetailsPanel(resp.text)

    def test_the_services_season_count_is_how_many_tabs_there_are(self):
        """The row's season is a tab of its own, never a count: a season's number
        is not how many came before it."""
        panel = self._open()
        self.assertEqual(panel.season_tabs, [1, 2, 3, 4])
        self.assertEqual(panel.open_tab, 4)

    def test_a_tab_pins_the_row_it_was_opened_from(self):
        """Without this the roster search would be run for the season being
        asked about, and every earlier season of a show tracked from part-way
        through would answer "Not on your roster"."""
        url = self._open().tab_urls[1]
        self.assertEqual(parse_qs(urlsplit(url).query),
                         {"key": [KEY], "row": ["4"], "season": ["1"],
                          # The month the row was found from — today's, since
                          # this panel was opened without naming one.
                          "year": [str(today().year)], "month": [str(today().month)]})

    def test_a_season_the_roster_has_no_row_for_still_opens(self):
        """The case the picker exists for. Season 1 was never tracked; the title
        is on the roster and that is what the tab is allowed by."""
        rows = self._press(self._open().tab_urls[1])
        self.assertIn("Season 1 Episodes", rows.html)
        self.assertEqual(rows.episodes, list(range(1, 11)))

    def test_a_tab_for_a_title_that_is_not_on_the_roster_is_still_refused(self):
        """Widening the season did not widen the title, which is the half that
        keeps this route answering only about rows this account can see."""
        resp = self.client.get(
            "/distrakt/fragments/details/season?key=show:tmdb:999&row=4&season=1")
        self.assertIn("Not on your roster", resp.text)

    def test_the_ticks_are_the_ticks_of_the_season_that_was_asked_for(self):
        """The rows and the viewing arrive together, because they are one answer
        about one season."""
        self._progress("trakt", {1: "2026-08-01"})           # season 4's own
        asyncio.run(db.execute(
            "INSERT OR REPLACE INTO distrakt_show_progress "
            "(user_id, media, match_source, match_id, season, source, "
            "watched_episodes_json, trakt_id) VALUES (?,?,?,?,?,?,?,?)",
            (self.user_id, "show", "tmdb", "1", 1, "trakt",
             json.dumps({"6": "2026-08-01T00:00:00Z"}), 7)))
        self.assertEqual(self._press(self._open().tab_urls[1]).watched, [6])


FILM = {"title": "Coyote vs. Acme", "year": 2026, "overview": "A coyote sues.",
        "runtime": 100, "genres": ["comedy"], "rating": 7.5}


class AWatchedFilmOpensItsPanelTests(_DetailsRouteTestCase):
    """A film row was the one row on the tracker that opened nothing: it carried
    no opener, and the route answered only for a roster show and its season."""

    def _watch(self, ids=None) -> None:
        """A play of the film this month, from the service whose id it carries."""
        ids = ids or {"tmdb": 5, "trakt": 9}
        source = "simkl" if "simkl" in ids else "trakt"
        asyncio.run(store_film_play(self.user_id, "movie:tmdb:5",
                                    f"{today():%Y-%m}-01T12:00:00Z", source, ids=ids))

    def _film(self, key: str = "movie:tmdb:5", month: str = ""):
        client = _CatalogueClient({"movies/9": FILM, "movies/9/people": PEOPLE})
        viewed = ""
        if month:
            year, number = distrakt_store.parse_month_key(month)
            viewed = f"&year={year}&month={number}"
        with patch.object(transport, "shared_client", return_value=client), \
             patch("app.providers.simkl.transport.cached_get",
                   new=AsyncMock(return_value=None)):
            resp = self.client.get(f"/distrakt/fragments/details?key={key}{viewed}")
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.text

    def test_a_watched_film_opens_its_panel(self):
        self._watch()
        html = self._film()
        self.assertIn("A coyote sues.", html)
        self.assertIn('href="https://trakt.tv/movies/9"', html)
        self.assertIn('href="https://www.themoviedb.org/movie/5"', html)

    def test_the_store_lends_the_ids_the_watch_did_not_carry(self):
        """A play only Simkl reported keeps Simkl's id and the key's; the store
        knows the film's Trakt id, and that is who describes it here."""
        asyncio.run(metadata.ensure(Media.MOVIE, {"tmdb": 5, "trakt": 9}))
        self._watch({"tmdb": 5, "simkl": 77})
        self.assertIn("A coyote sues.", self._film())

    def test_a_film_the_viewer_has_not_watched_is_refused(self):
        self._watch()
        self.assertIn("Not among your watched films", self._film("movie:tmdb:6"))

    def test_a_film_a_frozen_month_recorded_opens_from_that_month(self):
        """Frozen months draw their Films from their own snapshot, so that is
        where a row on one is found."""
        month = _month_back(2)
        year, number = distrakt_store.parse_month_key(month)
        asyncio.run(distrakt_store.save_month(self.user_id, {
            "month": month, "closed": True, "shows": [],
            "movies": [{"key": "movie:tmdb:5", "ids": {"trakt": 9},
                        "title": "Coyote vs. Acme", "year": 2026,
                        "watched_at": f"{year:04d}-{number:02d}-02T12:00:00Z"}]}))
        self.assertIn("A coyote sues.", self._film(month=month))


class APanelOpenedIsATitleViewedTests(_DetailsRouteTestCase):
    """Opening a row's panel names the title, and the season on screen, to the
    title store's refresh queue (app/metadata/refresh.py) — behind the page."""

    def setUp(self):
        super().setUp()
        self.seen = []
        recorder = patch.object(metadata_refresh, "viewed",
                                lambda settings, wanted, **kw: self.seen.append(
                                    (list(wanted), kw)))
        recorder.start()
        self.addCleanup(recorder.stop)

    def test_a_shows_panel_names_its_season(self):
        self._settle(_month_back(0))
        self._panel()
        (wanted, kw), = self.seen
        self.assertEqual(kw["budget"], metadata_refresh.PANEL_BUDGET)
        self.assertEqual([(w.media, w.season, str(w.ids.get("trakt"))) for w in wanted],
                         [("show", 2, "7")])

    def test_a_films_panel_names_the_film(self):
        AWatchedFilmOpensItsPanelTests._watch(self)
        AWatchedFilmOpensItsPanelTests._film(self)
        (wanted, kw), = self.seen
        self.assertEqual(kw["budget"], metadata_refresh.PANEL_BUDGET)
        self.assertEqual([(w.media, w.season, str(w.ids.get("tmdb"))) for w in wanted],
                         [("movie", None, "5")])
