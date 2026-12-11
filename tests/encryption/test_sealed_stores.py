"""app/auth/sealed_stores.py's STORES is every column this app seals — held from
two sides, so the next column like `linked_identities.session_token` (sealed by
design, named by none of the passes that walk sealed values) fails here instead
of being left behind by a key rotation.

  - AT RUN TIME: every code path that seals runs under a key, and then every text
    column of every table in the database is scanned for an `enc:v1:` value. One
    found in a column STORES does not declare fails, naming the column.
  - IN THE SOURCE: every module that calls `secrets_box.seal` is named below with
    what it seals. A new caller fails until it is placed — its column declared, or
    its reason to be outside the list written here.

No network.
"""
from __future__ import annotations

import asyncio
import os
import re
import unittest
from pathlib import Path

from cryptography.fernet import Fernet

from app import config, db, secrets_box, settings_routes
from app.auth import encryption_flow, handshakes, identities, sealed_stores, sessions
from app.config import Settings
from tests.support import migrated_db, save_settings

KEY = Fernet.generate_key().decode()
APP = Path(__file__).resolve().parents[2] / "app"

# Every module calling secrets_box.seal, and what it seals.
SEALERS = {
    "auth/identities.py": "linked_identities' tokens, single sign-on's id_token included",
    "auth/handshakes.py": "auth_handshakes.pkce_verifier",
    "auth/sessions.py": "sessions.refresh_token, as a sign-in hands it over",
    "auth/oidc_recheck.py": "sessions.refresh_token, as the provider replaces it",
    "config.py": "app_secrets.value",
    "auth/secrets_backfill.py": "whatever STORES declares, from plaintext",
    # Outside STORES on purpose, as sealed_stores' docstring says why: the
    # canary is encryption_flow's own, and a device pairing is a ten-minute
    # response-cache entry its reader forgets when no key opens it.
    "auth/encryption_flow.py": "the key-health canary",
    "settings_routes.py": "a Trakt device pairing in api_cache",
}

# Declared, and written sealed by no code yet (TMDB's v3 session, migration 49):
# the run-time half cannot see it sealed, so it is not asked to.
NOT_YET_WRITTEN = {"linked_identities.session_token"}


def sealed_columns(conn) -> set[str]:
    """Every `table.column` holding at least one `enc:v1:` text value."""
    found = set()
    tables = [row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    for table in tables:
        for column in conn.execute(f"PRAGMA table_info({table})"):
            name = column["name"]
            if conn.execute(
                    f"SELECT 1 FROM {table} WHERE typeof({name}) = 'text' "
                    f"AND {name} LIKE ? LIMIT 1", (secrets_box.PREFIX + "%",)).fetchone():
                found.add(f"{table}.{name}")
    return found


class EverySealedColumnIsDeclaredTests(unittest.TestCase):
    def setUp(self):
        migrated_db("sealedstores")
        os.environ[secrets_box.ENV_VAR] = KEY
        secrets_box.reset_cache()

    def tearDown(self):
        db.close_thread_connection()
        try:
            config.SETTINGS_FILE.unlink()
        except OSError:
            pass
        os.environ.pop(secrets_box.ENV_VAR, None)
        secrets_box.reset_cache()
        encryption_flow._health = encryption_flow.HEALTHY

    def run_every_sealing_path(self) -> None:
        """The writers that seal, each driven as the app drives it."""
        save_settings(Settings(sonarr_api_key="sonarr", trakt_access_token="trakt"))
        asyncio.run(encryption_flow.encrypt_now())
        user_id = asyncio.run(_make_user())

        def link(conn):
            return identities.insert_linked_identity(
                conn, user_id=user_id, provider="trakt", provider_user_id="u-1",
                access_token="a", refresh_token="r")
        identity_id = asyncio.run(db.transaction(link))
        asyncio.run(identities.store_identity_tokens(
            identity_id, access_token="a2", refresh_token="r2", token_expires_at=None))
        # The sign-out hint single sign-on keeps (made-up text, not a real token).
        asyncio.run(identities.store_id_token("trakt", "u-1", "made-up.id.token"))
        asyncio.run(sessions.create_session(
            user_id, replacing=None, signed_in_with="oidc", refresh_token="made-up-refresh"))
        state = asyncio.run(handshakes.create_handshake(
            provider="tmdb", purpose="login", pkce_verifier="v"))
        asyncio.run(handshakes.hold_on_handshake(state, "request-token"))
        asyncio.run(settings_routes._remember_pairing(
            user_id, {"device_code": "d", "user_code": "U"}, "client", "typed-secret"))

    def test_no_value_is_sealed_in_a_column_the_list_does_not_name(self):
        self.run_every_sealing_path()
        found = asyncio.run(db.run(sealed_columns))
        declared = {f"{store.table}.{column}" for store in sealed_stores.STORES
                    for column in store.columns}
        # The canary is the one sealed row of app_meta, and encryption_flow's.
        canary_rows = asyncio.run(db.fetch_value(
            "SELECT COUNT(*) FROM app_meta WHERE value LIKE ?", (secrets_box.PREFIX + "%",)))
        self.assertEqual(canary_rows, 1)
        undeclared = found - declared - {"app_meta.value"}
        self.assertEqual(undeclared, set(),
                         "sealed values in columns app/auth/sealed_stores.py's STORES does "
                         "not declare — declare them, or a key rotation leaves them behind")
        # And the run above reached every declared column a writer seals, so the
        # scan was shown something to find.
        self.assertEqual(declared - NOT_YET_WRITTEN - found, set())

    def test_every_module_that_seals_is_placed(self):
        callers = {path.relative_to(APP).as_posix() for path in APP.rglob("*.py")
                   if re.search(r"\bsecrets_box\.seal\(", path.read_text(encoding="utf-8"))}
        self.assertEqual(callers, set(SEALERS),
                         "a module calls secrets_box.seal that this test does not place: "
                         "declare its column in sealed_stores.STORES, then name it here")


async def _make_user() -> int:
    from app import auth
    return await auth.create_user(username="alice", password=None, settings=Settings())


if __name__ == "__main__":
    unittest.main()
