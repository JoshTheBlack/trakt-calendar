"""What a details panel draws of a viewer's plays.

THE RULE, which can break silently: a play's DAY is the viewer's, on every
reader — a day cut from the UTC instant drew a season's per-service day after
the day it was finished.
"""
from __future__ import annotations

from zoneinfo import ZoneInfo

from app.distrakt import watch_history as wh
from tests.support import AppTestCase

NEW_YORK = ZoneInfo("America/New_York")
SHOW_KEY = "show:tmdb:777"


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
