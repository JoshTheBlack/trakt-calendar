"""The line under a calendar card and a tracker row's season summary, both
decided from the title store by one walk (app/metadata/panel.py's
`season_lines` and `season_summaries`).

THE PROMISES:
  - IT READS THE STORE AND ASKS NOBODY: a season a service has described draws
    its count and its days; one the store has not been told about draws nothing
    and names the service still owed it, for the page to queue.
  - IT IS detail_source's SEASON RULE: the describing service first; where the
    store says it holds nothing of the season, each later service in turn — and
    never past a service whose season the store does not know, which asking
    would have reached first.
"""
from __future__ import annotations

from datetime import date

from app import db
from app.config import Settings
from app.metadata import descriptions, panel
from tests.support import DatabaseTestCase

TODAY = date(2026, 9, 3)
# A TMDB read token's shape (three base64url segments), with nothing secret in it.
TMDB_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJhdWQiOiJyb3V0ZXMifQ.c2lnbmF0dXJl"
SETTINGS = Settings(trakt_client_id="cid", tmdb_api_key=TMDB_TOKEN)
IDS = {"tmdb": 900, "trakt": 77}
AIRED = ["2026-08-18", "2026-08-25", "2026-09-01", "2026-09-08", "2026-09-15"]


def _summary(days: list[str], season: int = 2) -> dict:
    """A service's season summary as a lookup answers it: its total and its days."""
    from app.providers import season as season_rules
    return {"season": season, **season_rules.derive_season(
        [date.fromisoformat(day) for day in days], TODAY)}


class _StoredSeasons(DatabaseTestCase):
    """A service's season summary filed as a lookup files it."""

    async def _keep(self, source: str, own_id, days: list[str], season: int = 2) -> None:
        await db.transaction(lambda conn: descriptions.write_season_summary(
            conn, source, "show", own_id, _summary(days, season), ids=IDS, now=db.now()))


class SeasonLinesTests(_StoredSeasons):

    async def _lines(self, *wanted_seasons, ids=IDS, media="show"):
        key = await db.fetch_value("SELECT title_key FROM titles LIMIT 1") or "show:tmdb:900"
        wanted = [panel.SeasonWanted(key, media, ids, season) for season in wanted_seasons]
        return await db.run(lambda conn: panel.season_lines(conn, SETTINGS, wanted, today=TODAY))

    def assertConfigured(self):
        self.assertTrue(SETTINGS.tmdb_configured, "the test's TMDB token reads as unset")

    async def test_a_described_season_draws_its_count_and_its_days(self):
        self.assertConfigured()
        await self._keep("tmdb", 900, AIRED)
        (found,) = await self._lines(2)
        self.assertIsNone(found.owed)
        self.assertEqual((found.line["episode_count"], found.line["last_aired"],
                          found.line["next_aired"]), (5, "2026-09-01", "2026-09-08"))

    async def test_a_season_the_store_does_not_know_draws_nothing_and_names_who_owes_it(self):
        await self._keep("tmdb", 900, AIRED, season=1)
        (found,) = await self._lines(2)
        self.assertIsNone(found.line)
        self.assertEqual((str(found.owed.source), found.owed.source_id), ("tmdb", "900"))

    async def test_a_season_the_first_service_holds_nothing_of_is_the_nexts(self):
        """detail_source.for_season's rule, decided from what the store holds."""
        await self._keep("tmdb", 900, [])
        await self._keep("trakt", 77, AIRED[:2])
        (found,) = await self._lines(2)
        self.assertIsNone(found.owed)
        self.assertEqual(found.line["episode_count"], 2)

    async def test_the_next_service_unknown_decides_nothing(self):
        """Asking would reach Trakt before settling for TMDB's empty answer, so
        a store that does not know Trakt's season cannot say what the line is."""
        await self._keep("tmdb", 900, [])
        (found,) = await self._lines(2)
        self.assertIsNone(found.line)
        self.assertEqual(str(found.owed.source), "trakt")

    async def test_nobody_holding_the_season_draws_nothing_and_owes_nothing(self):
        await self._keep("tmdb", 900, [])
        await self._keep("trakt", 77, [])
        (found,) = await self._lines(2)
        self.assertIsNone(found.owed)
        self.assertFalse(found.line and found.line["episode_count"])

    async def test_a_title_nobody_can_describe_or_a_film_draws_nothing(self):
        (no_ids,) = await self._lines(2, ids={})
        self.assertEqual(no_ids, panel.SeasonLine(None))
        (film,) = await self._lines(1, media="movie")
        self.assertEqual(film, panel.SeasonLine(None))

    async def test_one_read_for_every_season_asked(self):
        """However many cards a page draws, their seasons are one query."""
        await self._keep("tmdb", 900, AIRED)
        await self._keep("tmdb", 900, AIRED[:3], season=3)
        statements: list[str] = []

        def traced(conn):
            conn.set_trace_callback(statements.append)
            try:
                key = conn.execute("SELECT title_key FROM titles LIMIT 1").fetchone()[0]
                statements.clear()
                return panel.season_lines(
                    conn, SETTINGS, [panel.SeasonWanted(key, "show", IDS, season)
                                     for season in (2, 3, 2, 4)], today=TODAY)
            finally:
                conn.set_trace_callback(None)

        found = await db.run(traced)
        self.assertEqual(len(statements), 1)
        self.assertEqual([line.line["episode_count"] if line.line else None for line in found],
                         [5, 3, 5, None])

    async def test_a_viewers_order_decides_whose_line_is_drawn(self):
        await self._keep("tmdb", 900, AIRED)
        await self._keep("trakt", 77, AIRED[:2])
        key = await db.fetch_value("SELECT title_key FROM titles LIMIT 1")
        (found,) = await db.run(lambda conn: panel.season_lines(
            conn, SETTINGS, [panel.SeasonWanted(key, "show", IDS, 2)], today=TODAY,
            order=["trakt", "tmdb"]))
        self.assertEqual(found.line["episode_count"], 2)


class SeasonSummariesTests(_StoredSeasons):
    """`season_summaries`: the tracker's reading of the same walk — the summary
    a premiere row draws, or the service still owed the season."""

    async def _summaries(self, *wanted_seasons, order=None, ids=IDS, media="show"):
        key = await db.fetch_value("SELECT title_key FROM titles LIMIT 1") or "show:tmdb:900"
        wanted = [panel.SeasonWanted(key, media, ids, season) for season in wanted_seasons]
        return await db.run(lambda conn: panel.season_summaries(
            conn, SETTINGS, wanted, order=order, today=TODAY))

    async def test_a_described_season_is_its_summary(self):
        await self._keep("tmdb", 900, AIRED)
        (found,) = await self._summaries(2)
        self.assertIsNone(found.owed)
        self.assertEqual(found.summary, _summary(AIRED))
        self.assertTrue(found.summary["started_airing"])
        self.assertFalse(found.summary["finished_airing"])

    async def test_an_empty_season_hands_over_to_the_next_service(self):
        await self._keep("tmdb", 900, [])
        await self._keep("trakt", 77, AIRED[:2])
        (found,) = await self._summaries(2)
        self.assertIsNone(found.owed)
        self.assertEqual(found.summary["total"], 2)

    async def test_the_order_decides_which_shape_answers(self):
        await self._keep("tmdb", 900, AIRED)
        await self._keep("trakt", 77, AIRED[:2])
        (declared,) = await self._summaries(2)
        (trakt_first,) = await self._summaries(2, order=["trakt", "tmdb"])
        self.assertEqual((declared.summary["total"], trakt_first.summary["total"]), (5, 2))

    async def test_the_order_is_the_order_the_handover_walks_too(self):
        """Trakt first and holding nothing of the season: the walk goes on to
        Simkl, the next in THIS order — not TMDB, the next in the declared one —
        and Simkl has not described it, so the season waits for Simkl."""
        settings = Settings(trakt_client_id="cid", tmdb_api_key=TMDB_TOKEN,
                            simkl_client_id="simkl-cid")
        self.assertTrue(settings.simkl_catalogue_configured)
        ids = {**IDS, "simkl": 55}
        await self._keep("trakt", 77, [])
        await self._keep("tmdb", 900, AIRED[:3])
        key = await db.fetch_value("SELECT title_key FROM titles LIMIT 1")
        (found,) = await db.run(lambda conn: panel.season_summaries(
            conn, settings, [panel.SeasonWanted(key, "show", ids, 2)],
            order=["trakt", "simkl", "tmdb"], today=TODAY))
        self.assertIsNone(found.summary)
        self.assertEqual(str(found.owed.source), "simkl")

    async def test_a_season_the_chosen_service_has_not_described_is_owed_by_it(self):
        """A later service holding the season does not answer while the one
        asking would reach first has not described it."""
        await self._keep("tmdb", 900, AIRED, season=1)
        await self._keep("trakt", 77, AIRED[:2])
        (found,) = await self._summaries(2)
        self.assertIsNone(found.summary)
        self.assertEqual((str(found.owed.source), found.owed.source_id), ("tmdb", "900"))
        (trakt_first,) = await self._summaries(2, order=["trakt", "tmdb"])
        self.assertEqual(trakt_first.summary["total"], 2)

    async def test_the_next_service_unknown_is_owed_the_season(self):
        await self._keep("tmdb", 900, [])
        (found,) = await self._summaries(2)
        self.assertIsNone(found.summary)
        self.assertEqual(str(found.owed.source), "trakt")

    async def test_nobody_counting_an_episode_is_an_empty_summary_not_unknown(self):
        """What asking would have answered: the chosen service's empty season,
        which says the season has not started."""
        await self._keep("tmdb", 900, [])
        await self._keep("trakt", 77, [])
        (found,) = await self._summaries(2)
        self.assertIsNone(found.owed)
        self.assertEqual(found.summary["total"], 0)
        self.assertFalse(found.summary["started_airing"])

    async def test_a_title_nobody_can_describe_or_a_film_is_not_known(self):
        (no_ids,) = await self._summaries(2, ids={})
        self.assertEqual(no_ids, panel.SeasonSummary(None))
        (film,) = await self._summaries(1, media="movie")
        self.assertEqual(film, panel.SeasonSummary(None))

    async def test_one_read_for_every_season_asked(self):
        await self._keep("tmdb", 900, AIRED)
        await self._keep("tmdb", 900, AIRED[:3], season=3)
        statements: list[str] = []

        def traced(conn):
            key = conn.execute("SELECT title_key FROM titles LIMIT 1").fetchone()[0]
            conn.set_trace_callback(statements.append)
            try:
                return panel.season_summaries(
                    conn, SETTINGS, [panel.SeasonWanted(key, "show", IDS, season)
                                     for season in (2, 3, 4)], order=None, today=TODAY)
            finally:
                conn.set_trace_callback(None)

        found = await db.run(traced)
        self.assertEqual(len(statements), 1)
        self.assertEqual([item.summary["total"] if item.summary else None for item in found],
                         [5, 3, None])
