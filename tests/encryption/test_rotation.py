"""Rotating ENCRYPTION_KEY: values sealed under the keys being retired still open,
the re-seal pass moves every one of them to the current key, and nothing it cannot
open is ever touched.

app/secrets_box.py's MultiFernet and app/auth/key_rotation.py's pass, through
the real writers that seal each declared column (app/auth/sealed_stores.py) and,
for start-up, through the app's own lifespan. Every key is made here.

No network.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import os
import sqlite3
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import config, db, main, secrets_box, signed_tokens
from app.auth import encryption_flow, handshakes, identities, key_rotation, sealed_stores, sessions
from app.config import Settings
from tests.support import ORIGIN, load_settings, migrated_db, save_settings

OLD = Fernet.generate_key().decode()
NEW = Fernet.generate_key().decode()
STRANGER = Fernet.generate_key().decode()

CANARY = key_rotation.CANARY_PLACE


@contextlib.contextmanager
def keys(current: str | None, previous: str | None = None):
    """ENCRYPTION_KEY and ENCRYPTION_KEY_PREVIOUS as given (None: unset), read
    afresh, and put back as they were afterwards."""
    names = (secrets_box.ENV_VAR, secrets_box.PREVIOUS_ENV_VAR)
    before = {name: os.environ.get(name) for name in names}
    for name, value in zip(names, (current, previous)):
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    secrets_box.reset_cache()
    try:
        yield
    finally:
        for name, value in before.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        secrets_box.reset_cache()


def run(coro):
    return asyncio.run(coro)


def every_sealed_value() -> dict[tuple[str, object], str]:
    """Every declared value and the canary, by (place, row key) — what a pass
    may change, read raw."""
    def read(conn):
        found = {(value.place, value.key): value.stored for value in sealed_stores.read(conn)}
        canary = conn.execute("SELECT value FROM app_meta WHERE key = ?",
                              (encryption_flow.CANARY_KEY,)).fetchone()
        if canary:
            found[(CANARY, encryption_flow.CANARY_KEY)] = canary["value"]
        return found
    return run(db.run(read))


class RotationTestCase(unittest.TestCase):
    def setUp(self):
        migrated_db("rotation")
        with keys(None):
            save_settings(Settings())

    def tearDown(self):
        db.close_thread_connection()
        try:
            config.SETTINGS_FILE.unlink()
        except OSError:
            pass
        os.environ.pop(secrets_box.ENV_VAR, None)
        os.environ.pop(secrets_box.PREVIOUS_ENV_VAR, None)
        secrets_box.reset_cache()
        encryption_flow._health = encryption_flow.HEALTHY

    def seal_everything_under(self, key: str) -> None:
        """A value in every declared column, and the canary, each sealed under
        `key` by the code that seals it in the app."""
        with keys(key):
            save_settings(Settings(sonarr_api_key="sonarr-secret", tmdb_api_key="tmdb-secret",
                                   oidc_client_secret="made-up-oidc-secret"))
            run(encryption_flow.encrypt_now())
            user_id = run(_make_user())

            def link(conn):
                return identities.insert_linked_identity(
                    conn, user_id=user_id, provider="trakt", provider_user_id="u-1",
                    access_token="access-1", refresh_token="refresh-1")
            identity_id = run(db.transaction(link))
            # Single sign-on's kept sign-out hint, as its callback stores one.
            run(identities.store_id_token("trakt", "u-1", "made-up.id.token"))
            # And the refresh token on the session it made (oidc_recheck).
            run(sessions.create_session(user_id, replacing=None, signed_in_with="oidc",
                                        refresh_token="made-up-refresh"))
            # Nothing writes TMDB's v3 session yet; the column is declared sealed,
            # so it is sealed here as such a writer would.
            run(db.execute("UPDATE linked_identities SET session_token = ? WHERE id = ?",
                           (secrets_box.seal("session-1"), identity_id)))
            run(handshakes.create_handshake(provider="trakt", purpose="login",
                                            pkce_verifier="verifier-1"))
        self.identity_id = identity_id

    def plaintexts(self) -> dict:
        """Every sealed value, opened under whatever keys are configured now."""
        return {where: secrets_box.open_(stored) for where, stored in every_sealed_value().items()}


class OldKeysStillOpenTests(RotationTestCase):
    def test_current_key_alone(self):
        with keys(NEW):
            sealed = secrets_box.seal("a")
            self.assertEqual(secrets_box.open_(sealed), "a")
            self.assertIs(secrets_box.standing(sealed), secrets_box.Standing.CURRENT)
            self.assertFalse(secrets_box.rotating())
            self.assertEqual(run(key_rotation.reseal()), 0)

    def test_current_plus_previous_opens_both_and_seals_with_the_current(self):
        with keys(OLD):
            old_sealed = secrets_box.seal("from before")
        with keys(NEW, OLD):
            self.assertTrue(secrets_box.rotating())
            self.assertEqual(secrets_box.open_(old_sealed), "from before")
            self.assertIs(secrets_box.standing(old_sealed), secrets_box.Standing.PREVIOUS)
            fresh = secrets_box.seal("from now")
            self.assertTrue(fresh.startswith("enc:v1:"))
        # Sealed under the new key alone: it opens without the previous one.
        with keys(NEW):
            self.assertEqual(secrets_box.open_(fresh), "from now")

    def test_several_previous_keys_in_a_list(self):
        with keys(STRANGER):
            oldest = secrets_box.seal("oldest")
        with keys(NEW, f" {OLD} , {STRANGER} "):
            self.assertEqual(secrets_box.open_(oldest), "oldest")

    def test_no_configured_key_opens_it_still_fails_loud(self):
        with keys(STRANGER):
            sealed = secrets_box.seal("x")
        with keys(NEW, OLD):
            with self.assertRaises(secrets_box.SealedButWrongKey) as raised:
                secrets_box.open_(sealed)
            self.assertIn(secrets_box.PREVIOUS_ENV_VAR, str(raised.exception))

    def test_no_key_at_all_still_fails_open(self):
        with keys(OLD):
            sealed = secrets_box.seal("x")
        with keys(None):
            self.assertIsNone(secrets_box.open_(sealed))
            self.assertEqual(secrets_box.open_("plain"), "plain")
            self.assertEqual(run(key_rotation.census()), key_rotation.Census())

    def test_previous_keys_without_a_current_one_refuse(self):
        with keys(None, OLD):
            with self.assertRaises(secrets_box.InvalidKeyError) as raised:
                secrets_box.is_enabled()
            self.assertIn(secrets_box.ENV_VAR, str(raised.exception))
            self.assertNotIn(OLD, str(raised.exception))

    def test_a_malformed_previous_key_is_named_by_place_never_by_value(self):
        with keys(NEW, f"{OLD},not-a-key"):
            with self.assertRaises(secrets_box.InvalidKeyError) as raised:
                secrets_box.is_enabled()
            message = str(raised.exception)
            self.assertIn("entry 2", message)
            self.assertNotIn("not-a-key", message)
            self.assertNotIn(OLD, message)
            self.assertNotIn(NEW, message)

    def test_redacted_hides_every_spelling_of_every_configured_key(self):
        with keys(NEW, OLD):
            for key in (NEW, OLD):
                raw = base64.urlsafe_b64decode(key)
                for spelling in (key, base64.b64encode(raw).decode(), raw.hex(),
                                 repr(raw), raw[:16].hex(), repr(raw[16:])):
                    with self.subTest(spelling=spelling[:12]):
                        self.assertNotIn(spelling[2:-1] if spelling.startswith("b") else spelling,
                                         secrets_box.redacted(f"x {spelling} y"))
            self.assertEqual(secrets_box.redacted("enc:v1:gAAAA"), "enc:v1:gAAAA")
            self.assertNotIn(NEW, repr(secrets_box._keys()))

    def test_a_previous_key_equal_to_the_current_one_is_ignored_with_a_warning(self):
        with keys(NEW, f"{NEW},{OLD},{OLD}"):
            with self.assertLogs("app.secrets_box", "WARNING") as logged:
                self.assertTrue(secrets_box.rotating())
            self.assertEqual(secrets_box.duplicates_ignored(), 2)
            self.assertNotIn(NEW, "\n".join(logged.output))
        with keys(NEW, NEW):
            self.assertFalse(secrets_box.rotating())


class ResealTests(RotationTestCase):
    def test_every_declared_column_and_the_canary_move_to_the_current_key(self):
        self.seal_everything_under(OLD)
        before = every_sealed_value()
        with keys(OLD):
            opened = self.plaintexts()
        # Every declared column is in play, so the pass is shown each of them.
        declared = {f"{store.table}.{column}" for store in sealed_stores.STORES
                    for column in store.columns}
        self.assertEqual({place for place, _key in before}, declared | {CANARY})

        with keys(NEW, OLD):
            census = run(key_rotation.census())
            self.assertEqual(census.needing_previous, len(before))
            self.assertEqual(run(key_rotation.reseal()), len(before))
            after = run(key_rotation.census())
            self.assertEqual((after.needing_previous, after.opened_by_none), (0, 0))
            # A second pass has nothing to do and writes nothing.
            self.assertEqual(run(key_rotation.reseal()), 0)
        # The previous key removed: every value opens, to what it was, under the
        # new key alone, and the canary says the key is healthy.
        with keys(NEW):
            self.assertEqual(self.plaintexts(), opened)
            self.assertEqual(run(encryption_flow.refresh_health()), encryption_flow.HEALTHY)
        self.assertTrue(all(before[where] != stored for where, stored in every_sealed_value().items()))

    def test_an_interrupted_pass_changes_nothing_and_the_next_one_finishes(self):
        self.seal_everything_under(OLD)
        before = every_sealed_value()
        real_write = sealed_stores.write

        def write_then_fail(conn, changes):
            real_write(conn, changes)
            raise sqlite3.OperationalError("disk I/O error")

        with keys(NEW, OLD):
            with mock.patch.object(sealed_stores, "write", write_then_fail):
                with self.assertRaises(sqlite3.OperationalError):
                    run(key_rotation.reseal())
            # Rolled back whole: every value byte for byte as it was.
            self.assertEqual(every_sealed_value(), before)
            run(key_rotation.reseal())
            self.assertEqual(run(key_rotation.census()).needing_previous, 0)

    def test_a_pass_resumes_from_values_some_other_writer_already_moved(self):
        self.seal_everything_under(OLD)
        with keys(NEW, OLD):
            # A re-save seals the three secrets under the new key before the pass runs.
            save_settings(Settings(sonarr_api_key="sonarr-secret", tmdb_api_key="tmdb-secret",
                                   oidc_client_secret="made-up-oidc-secret"))
            moved = every_sealed_value()
            self.assertEqual(run(key_rotation.census()).needs_previous["app_secrets.value"], 0)
            written = run(key_rotation.reseal())
            self.assertEqual(written, len(moved) - 3)
            # What the other writer sealed was not rewritten.
            after = every_sealed_value()
            for where, stored in moved.items():
                if where[0] == "app_secrets.value":
                    self.assertEqual(after[where], stored)
            self.assertEqual(run(key_rotation.census()).needing_previous, 0)

    def test_two_passes_decided_together_cannot_undo_each_other(self):
        self.seal_everything_under(OLD)
        with keys(NEW, OLD):
            first = run(db.run(key_rotation._plan))
            second = run(db.run(key_rotation._plan))
            self.assertEqual(run(db.transaction(lambda conn: key_rotation._write(conn, first))),
                             len(first.changes) + 1)
            done = every_sealed_value()
            # The second finds nothing it read still there, and writes nothing.
            self.assertEqual(run(db.transaction(lambda conn: key_rotation._write(conn, second))), 0)
            self.assertEqual(every_sealed_value(), done)
        with keys(NEW):
            self.assertNotIn(None, self.plaintexts().values())

    def test_a_value_no_key_opens_is_left_untouched_and_the_rest_moves(self):
        self.seal_everything_under(OLD)
        with keys(STRANGER):
            stray = secrets_box.seal("sealed under a key nobody configured")
        run(db.execute("INSERT INTO app_secrets (name, value) VALUES ('radarr_api_key', ?)",
                       (stray,)))
        with keys(NEW, OLD):
            run(key_rotation.reseal())
            census = run(key_rotation.census())
            self.assertEqual(census.needing_previous, 0)
            self.assertEqual(dict(census.no_key_opens), {"app_secrets.value": 1})
            lines = [line for _level, line in key_rotation.status_lines(census)]
            self.assertTrue(any("can be removed" in line for line in lines))
            self.assertTrue(any("app_secrets.value ×1" in line for line in lines))
        # Byte for byte as it was: never blanked, never "reset".
        stored = run(db.fetch_value("SELECT value FROM app_secrets WHERE name = 'radarr_api_key'"))
        self.assertEqual(stored, stray)
        # The key it was sealed under, found later, recovers it.
        with keys(NEW, STRANGER):
            run(key_rotation.reseal())
            self.assertEqual(run(key_rotation.census()), key_rotation.Census())
        with keys(NEW):
            self.assertEqual(load_settings().radarr_api_key, "sealed under a key nobody configured")

    def test_no_line_of_the_status_carries_a_key_or_a_value(self):
        self.seal_everything_under(OLD)
        with keys(NEW, OLD):
            census = run(key_rotation.census())
            text = "\n".join(line for _level, line in key_rotation.status_lines(census))
        for secret in (OLD, NEW, "sonarr-secret", "access-1", "verifier-1"):
            self.assertNotIn(secret, text)


class StartupTests(RotationTestCase):
    """Through the app's own lifespan, with the heartbeat's network-bound loop
    replaced (tests/kernel/test_lifespan.py's shape)."""

    @contextlib.contextmanager
    def running_app(self):
        async def heartbeat():
            await asyncio.Event().wait()
        with mock.patch.object(main, "_heartbeat_loop", heartbeat), \
             TestClient(main.app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
            yield client

    def test_a_start_with_the_old_key_as_previous_is_healthy_and_reseals(self):
        self.seal_everything_under(OLD)
        with keys(NEW, OLD):
            with self.assertLogs("app.auth.key_rotation", "INFO") as logged, self.running_app():
                self.assertEqual(encryption_flow.health(), encryption_flow.HEALTHY)
            self.assertTrue(any("can be removed" in line for line in logged.output))
        with keys(NEW):
            self.assertEqual(run(encryption_flow.refresh_health()), encryption_flow.HEALTHY)
            self.assertNotIn(None, self.plaintexts().values())

    def test_a_start_with_the_new_key_alone_gates_to_recovery_and_writes_nothing(self):
        self.seal_everything_under(OLD)
        before = every_sealed_value()
        with keys(NEW), self.running_app() as client:
            self.assertEqual(encryption_flow.health(), encryption_flow.KEY_MISMATCH)
            gated = client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
            self.assertEqual(gated.status_code, 303)
        self.assertEqual(every_sealed_value(), before)

    def test_a_value_no_key_opens_reads_as_unset_and_every_page_still_draws(self):
        # The state the panel counts as "open under no configured key": the canary
        # is healthy, so nothing gates the app, and the settings load opens every
        # stored secret on every request — one stray value raising there was a 500
        # on every page. It reads as unset instead, a token as no token, and stays
        # in its row byte for byte.
        from app import auth
        from app.auth import trakt_routes
        self.seal_everything_under(OLD)
        with keys(STRANGER):
            stray = secrets_box.seal("sealed under a key nobody configured")
        run(db.execute("INSERT INTO app_secrets (name, value) VALUES ('radarr_api_key', ?)",
                       (stray,)))
        run(db.execute("UPDATE linked_identities SET access_token = ?, refresh_token = ? "
                       "WHERE id = ?", (stray, stray, self.identity_id)))
        with keys(NEW, OLD), self.running_app() as client:
            self.assertEqual(encryption_flow.health(), encryption_flow.HEALTHY)
            admin = run(auth.create_user(username="root", password=None, settings=Settings(),
                                         is_admin=True))
            client.cookies.set(auth.COOKIE_NAME_SECURE, run(auth.create_session(admin, replacing=None)))
            panel = client.get("/settings/fragments/panel")
            self.assertEqual(panel.status_code, 200)
            self.assertIn("3 sealed values open under no", panel.text)
            self.assertEqual(load_settings().radarr_api_key, "")
            owner = run(db.fetch_value("SELECT user_id FROM linked_identities WHERE id = ?",
                                       (self.identity_id,)))
            self.assertIsNone(run(trakt_routes.access_token_for_user(owner)))
        self.assertEqual(run(db.fetch_value(
            "SELECT value FROM app_secrets WHERE name = 'radarr_api_key'")), stray)
        self.assertEqual(run(db.fetch_value(
            "SELECT access_token FROM linked_identities WHERE id = ?", (self.identity_id,))), stray)

    def test_a_pass_that_fails_at_start_is_logged_and_the_app_still_starts(self):
        self.seal_everything_under(OLD)
        before = every_sealed_value()

        def fail(conn, changes):
            raise db.DatabaseError("database is locked")

        with keys(NEW, OLD), mock.patch.object(sealed_stores, "write", fail), \
             self.assertLogs("app.auth.key_rotation", "ERROR"), self.running_app() as client:
            self.assertEqual(client.get("/healthz").status_code, 200)
        self.assertEqual(every_sealed_value(), before)

    def test_a_pass_that_fails_with_anything_else_still_lets_the_app_start(self):
        self.seal_everything_under(OLD)
        before = every_sealed_value()

        def fail(conn, changes):
            raise RuntimeError("an unexpected value")

        with keys(NEW, OLD), mock.patch.object(sealed_stores, "write", fail), \
             self.assertLogs("app.auth.key_rotation", "ERROR") as logged, \
             self.running_app() as client:
            self.assertEqual(client.get("/healthz").status_code, 200)
        self.assertEqual(every_sealed_value(), before)
        text = "\n".join(logged.output)
        self.assertIn("the re-seal pass failed", text)
        self.assertIn("RuntimeError: an unexpected value", text)

    def test_a_failure_whose_text_carries_a_key_is_logged_without_it(self):
        self.seal_everything_under(OLD)
        raw = base64.urlsafe_b64decode(NEW)

        def fail(conn, changes):
            try:
                raise ValueError(f"underneath: {raw!r} {raw[16:].hex()}")
            except ValueError as exc:
                raise RuntimeError(f"a bug that formatted {NEW} and {OLD}") from exc

        with keys(NEW, OLD), mock.patch.object(sealed_stores, "write", fail), \
             self.assertLogs("app.auth.key_rotation", "ERROR") as logged:
            run(key_rotation.reseal_at_startup())
        text = "\n".join(logged.output)
        self.assertIn("RuntimeError: a bug that formatted [key redacted]", text)
        for spelling in (NEW, OLD, repr(raw)[2:-1], raw[16:].hex()):
            self.assertNotIn(spelling, text)

    def test_a_start_with_previous_keys_and_no_current_one_is_refused(self):
        with keys(None, OLD):
            with self.assertRaises(secrets_box.InvalidKeyError):
                with self.running_app():
                    pass


class NoRenewalWritesOverAValueNoKeyOpensTests(RotationTestCase):
    """A Trakt renewal writes the new pair over the stored one. Where the access
    token is stored but no configured key opens it, an automatic renewal — a
    request's expiry check, the heartbeat's tick — is nobody's decision, so it
    leaves the row byte for byte and asks Trakt nothing."""

    RENEWED = {"access_token": "renewed-access", "refresh_token": "renewed-refresh",
               "created_at": 0, "expires_in": 7776000}

    def stray(self) -> str:
        with keys(STRANGER):
            return secrets_box.seal("an access token sealed under a key nobody configured")

    def test_a_linked_account_due_a_renewal_is_left_as_it_is(self):
        from app.auth import trakt_routes
        self.seal_everything_under(NEW)
        stray = self.stray()
        run(db.execute("UPDATE linked_identities SET access_token = ?, token_expires_at = 1 "
                       "WHERE id = ?", (stray, self.identity_id)))
        owner = run(db.fetch_value("SELECT user_id FROM linked_identities WHERE id = ?",
                                   (self.identity_id,)))
        with keys(NEW):
            save_settings(Settings(trakt_client_id="cid", trakt_client_secret="csecret"))
            with mock.patch("app.auth.trakt.refresh_access_token",
                            mock.AsyncMock(return_value=self.RENEWED)) as renew:
                self.assertIsNone(run(trakt_routes.access_token_for_user(owner)))
            renew.assert_not_called()
        self.assertEqual(run(db.fetch_value(
            "SELECT access_token FROM linked_identities WHERE id = ?", (self.identity_id,))), stray)

    def test_the_heartbeat_leaves_the_app_wide_token_as_it_is(self):
        from app import settings_routes
        with keys(NEW):
            save_settings(Settings(trakt_client_id="cid", trakt_client_secret="csecret",
                                   trakt_access_token="access", trakt_refresh_token="refresh",
                                   trakt_token_expires_at=1))
        stray = self.stray()
        run(db.execute("UPDATE app_secrets SET value = ? WHERE name = 'trakt_access_token'",
                       (stray,)))
        with keys(NEW):
            self.assertFalse(encryption_flow.secret_writes_blocked())
            with mock.patch("app.auth.trakt.refresh_access_token",
                            mock.AsyncMock(return_value=self.RENEWED)) as renew:
                run(settings_routes.maybe_refresh_trakt_token())
            renew.assert_not_called()
        self.assertEqual(run(db.fetch_value(
            "SELECT value FROM app_secrets WHERE name = 'trakt_access_token'")), stray)


class DerivedKeyTests(RotationTestCase):
    """A rotation honours no token signed under a key derived from the old key:
    the rotation is usually made because that key may have been seen."""

    def test_derived_keys_come_from_the_current_key_alone(self):
        with keys(NEW, OLD):
            expected = hmac.new(base64.urlsafe_b64decode(NEW), b"purpose", hashlib.sha256).digest()
            self.assertEqual(secrets_box.derived_key("purpose"), expected)

    def test_a_token_signed_before_the_rotation_is_refused_after_it(self):
        with keys(OLD):
            token = signed_tokens.seal("purpose", b"payload")
            self.assertEqual(signed_tokens.opened("purpose", token), b"payload")
        with keys(NEW, OLD):
            self.assertIsNone(signed_tokens.opened("purpose", token))
            fresh = signed_tokens.seal("purpose", b"payload")
            self.assertEqual(signed_tokens.opened("purpose", fresh), b"payload")


async def _make_user() -> int:
    from app import auth
    return await auth.create_user(username="alice", password=None, settings=Settings())


if __name__ == "__main__":
    unittest.main()
