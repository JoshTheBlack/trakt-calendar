"""A tracker row no tracking service lists says so (app/distrakt/routes.py's
`_untracked`, drawn by _distrakt_rows.html's `untracked_mark`).

A search finds titles in a catalogue that keeps no watch history (TMDB), and the
lookups by shared id that teach a new row its Trakt and Simkl ids can find it at
neither. The add is allowed; a row whose counts can never move must not read as
"not watched yet".
"""
from __future__ import annotations

import asyncio
import unittest

from app import distrakt as distrakt_store, providers
from app.distrakt import routes as distrakt_routes
from app.metadata import plays as stored_plays
from app.providers.base import ItemKey, Media
from app.templating import templates
from tests.distrakt.test_month_fragment import MonthFragmentTestCase
from tests.distrakt.test_without_a_service import _NoServiceCase

LOCAL = providers.LOCAL_HISTORY


class UntrackedTests(unittest.TestCase):

    def test_a_row_no_tracking_service_lists_is_untracked(self):
        show = {"ids": {"tmdb": 1, "imdb": "tt1"}}
        self.assertTrue(distrakt_routes._untracked(show, ["trakt", "simkl"]))

    def test_any_one_tracking_service_listing_it_is_enough(self):
        self.assertFalse(distrakt_routes._untracked({"ids": {"tmdb": 1, "simkl": 9}},
                                                    ["trakt", "simkl"]))

    def test_only_the_services_this_viewer_tracks_with_count(self):
        """A Trakt id says nothing to a viewer whose tracker reads Simkl alone."""
        self.assertTrue(distrakt_routes._untracked({"ids": {"tmdb": 1, "trakt": 4}},
                                                   ["simkl"]))

    def test_a_frozen_month_reads_no_service_and_marks_nothing(self):
        self.assertFalse(distrakt_routes._untracked({"ids": {"tmdb": 1}}, None))

    def test_the_mark_is_drawn_with_the_reason_and_only_when_untracked(self):
        rows = templates.env.get_template("_distrakt_rows.html").module
        self.assertIn("untracked", str(rows.untracked_mark({"untracked": True})))
        self.assertIn("nothing you watch will be counted",
                      str(rows.untracked_mark({"untracked": True})))
        self.assertEqual(str(rows.untracked_mark({"untracked": False})).strip(), "")


class AHistoryTheViewerCanAddToTests(unittest.TestCase):
    """The app's own history holds every title only where the viewer can add to
    it — where marks are offered — never by its name."""

    def test_offered_marks_hold_every_title(self):
        self.assertFalse(distrakt_routes._untracked({"ids": {"tmdb": 1}}, [LOCAL],
                                                    marks_offered=True))

    def test_leftover_marks_beside_a_service_do_not(self):
        """Marks made before linking still count, but no more can be made: a
        title the service has no id for can never be filled."""
        self.assertTrue(distrakt_routes._untracked({"ids": {"tmdb": 1}}, ["trakt", LOCAL],
                                                   marks_offered=False))
        self.assertFalse(distrakt_routes._untracked({"ids": {"tmdb": 1, "trakt": 4}},
                                                    ["trakt", LOCAL], marks_offered=False))

    def test_no_service_to_judge_by_marks_nothing(self):
        self.assertFalse(distrakt_routes._untracked({"ids": {"tmdb": 1}}, [LOCAL],
                                                    marks_offered=False))


ID_LESS = ItemKey("show", "tmdb", "640")


def _list_id_less(user_id: int) -> None:
    """A season on the list that no tracking service has an id for."""
    asyncio.run(distrakt_store.add_user_record(user_id, {
        "media": Media.SHOW, "ids": {"tmdb": 640}, "season": 1,
        "title": "Nobody Lists It", "network": "HBO",
        "kind": distrakt_store.RecordKind.KEEPUP}))


class ThreeViewersOnTheMonthTests(MonthFragmentTestCase):
    """The month a viewer with Trakt linked draws."""

    def test_a_service_and_no_marks_is_unchanged(self):
        _list_id_less(self.user_id)
        self.assertIn("distrakt-untracked", self.month(*self.current).html)

    def test_a_service_and_leftover_marks_marks_the_row_again(self):
        asyncio.run(stored_plays.upsert(self.user_id, LOCAL, [stored_plays.Play(
            "before-linking", "show", 1767225600, ids={"tmdb": 641}, season=1, number=1,
            title_key="show:tmdb:641")], news=False))
        _list_id_less(self.user_id)
        self.assertIn("distrakt-untracked", self.month(*self.current).html)


class NoServiceOnTheMonthTests(_NoServiceCase):

    def test_no_service_marks_nothing_untracked(self):
        _list_id_less(self.user_id)
        self.assertNotIn("distrakt-untracked", self.month(*self.current).html)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
