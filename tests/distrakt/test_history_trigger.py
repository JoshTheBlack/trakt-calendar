"""app/distrakt/history_trigger.py — a tracker viewer's page load is what starts
their history passes.

WHAT HOLDS: a whole page answered for a signed-in viewer with tracker access
starts a check (history_passes.start_due) — a boosted navigation included — and
nothing else does: an htmx fragment, an API answer, a refused or missing page,
a viewer without the tracker, one with the tracker and no linked service to
read, and a request nobody signed in. When the check
starts — after the answer has gone — is tests/kernel/test_after_response.py's.

No network: the check itself is replaced by a recorder.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from app.distrakt import history_passes
from tests.distrakt.test_month_fragment import MonthFragmentTestCase
from tests.support import AppTestCase


class TheTrackersMonthWaitsForItsPassTests(MonthFragmentTestCase):
    """The tracker's own month is the one page that WAITS for the pass it is owed
    (history_passes.ensure_current, which never waits for a first read), and its
    Refresh is that pass whatever the hour."""

    def test_a_month_asks_for_the_pass_it_is_owed_and_refresh_forces_one(self):
        year, month = self.current
        with patch.object(history_passes, "ensure_current",
                          AsyncMock(return_value=[])) as ensured:
            self.month(year, month)
            outer, season, calendar = self.offline()
            with outer, season, calendar:
                self.client.post(f"/api/distrakt/refresh?year={year}&month={month}", json={})
        self.assertEqual([(call.args[1], call.kwargs) for call in ensured.await_args_list],
                         [(self.user_id, {"force": False}), (self.user_id, {"force": True})])


class APageLoadStartsTheViewersPassesTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.started: list[int] = []
        patcher = patch.object(history_passes, "start_due", self.started.append)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.viewer = self.make_user("watcher", calendar_approved=True, distrakt_approved=True)
        self.link_identity(self.viewer, "trakt", 4242, access_token="token")

    def test_a_whole_page_starts_a_check_for_its_viewer(self):
        self.sign_in_as(self.viewer)
        self.assertEqual(self.client.get("/distrakt").status_code, 200)
        self.assertEqual(self.started, [self.viewer])

    def test_a_boosted_navigation_is_a_page(self):
        self.sign_in_as(self.viewer)
        self.client.get("/distrakt", headers={"HX-Request": "true", "HX-Boosted": "true"})
        self.assertEqual(self.started, [self.viewer])

    def test_a_fragment_starts_nothing(self):
        self.sign_in_as(self.viewer)
        self.client.get("/distrakt", headers={"HX-Request": "true"})
        self.assertEqual(self.started, [])

    def test_an_api_answer_starts_nothing(self):
        self.sign_in_as(self.viewer)
        response = self.client.get("/api/distrakt/export")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("text/html", response.headers["content-type"])
        self.assertEqual(self.started, [])

    def test_a_page_that_is_not_there_starts_nothing(self):
        self.sign_in_as(self.viewer)
        self.client.get("/no-such-page", headers={"Accept": "text/html"})
        self.assertEqual(self.started, [])

    def test_a_viewer_without_the_tracker_starts_nothing(self):
        other = self.make_user("calendar-only", calendar_approved=True)
        self.link_identity(other, "trakt", 4343, access_token="token")
        self.sign_in_as(other)
        self.assertEqual(self.client.get("/me").status_code, 200)
        self.assertEqual(self.started, [])

    def test_a_tracker_viewer_with_no_linked_service_starts_nothing(self):
        """Their tracker opens — its gate is the grant alone — but a pass reads a
        linked service, and they have none for one to read."""
        unlinked = self.make_user("marks-only", calendar_approved=True, distrakt_approved=True)
        self.sign_in_as(unlinked)
        self.assertEqual(self.client.get("/distrakt").status_code, 200)
        self.assertEqual(self.started, [])

    def test_a_viewer_whose_tracker_access_was_withdrawn_starts_nothing_and_keeps_plays(self):
        import asyncio

        from app import db
        from app.metadata import plays
        from tests.distrakt.test_history_passes import trakt_play
        asyncio.run(plays.upsert(self.viewer, "trakt", [trakt_play(1, 7, 1)], news=False))
        asyncio.run(db.execute("UPDATE users SET distrakt_approved = 0 WHERE id = ?",
                               (self.viewer,)))
        self.sign_in_as(self.viewer)
        self.assertEqual(self.client.get("/me").status_code, 200)
        self.assertEqual(self.started, [])
        self.assertEqual(asyncio.run(plays.count(self.viewer, "trakt")), 1)

    def test_a_page_nobody_signed_in_to_starts_nothing(self):
        self.client.get("/login")
        self.assertEqual(self.started, [])
