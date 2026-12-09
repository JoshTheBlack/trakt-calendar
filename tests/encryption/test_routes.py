"""The encryption lifecycle through the HTTP surface: the admin consent endpoints,
the request gate that steers a wrong-key instance to the recovery screen, and the
recovery reset door.

The service layer is proven in test_encryption_flow; this file proves the WIRING —
that the consent endpoints drive the phase, that a derived key mismatch redirects a
browser to recovery and refuses the ordinary admin API, that the reset door needs
its typed phrase, and that the admin credential save is refused while the key is
unhealthy but a non-secret save is not.

No network.
"""
from __future__ import annotations

import asyncio
import os
import re
import unittest

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import auth, config, db, secrets_box
from app.auth import encryption_flow
from app.config import Settings
from tests.support import save_settings, settling
from app.auth.encryption_routes import RECOVERY_PATH, RESET_CONFIRM_PHRASE
from app.main import app
from tests.support import migrated_db

KEY = Fernet.generate_key().decode()
OTHER_KEY = Fernet.generate_key().decode()
HTML = {"Accept": "text/html"}


def _set_key(key: str | None) -> None:
    if key is None:
        os.environ.pop(secrets_box.ENV_VAR, None)
    else:
        os.environ[secrets_box.ENV_VAR] = key
    secrets_box.reset_cache()


class EncryptionRouteTestCase(unittest.TestCase):
    def setUp(self):
        migrated_db("encroutes")
        _set_key(None)
        save_settings(Settings())
        self.client = TestClient(settling(app), base_url="https://testserver",
                                 headers={"Origin": "https://testserver"})

    def tearDown(self):
        self.client.close()
        db.close_thread_connection()
        _set_key(None)
        try:
            config.SETTINGS_FILE.unlink()
        except OSError:
            pass
        # Shared module state — leave the process healthy for unrelated tests.
        encryption_flow._health = encryption_flow.HEALTHY

    def _onboard(self):
        resp = self.client.post("/onboarding", json={
            "username": "josh", "password": "hunter2hunter2",
            "password_confirm": "hunter2hunter2",
        })
        self.assertEqual(resp.status_code, 204, resp.text)

    def _encrypt_under(self, key: str, *, sonarr="sonarr-secret"):
        """Seed a plaintext secret and turn encryption on under `key`, as an instance
        that enabled it would end up. Leaves the environment holding `key`."""
        _set_key(None)
        save_settings(Settings(sonarr_api_key=sonarr))
        _set_key(key)
        asyncio.run(encryption_flow.encrypt_now())

    # -- consent flow --------------------------------------------------------

    def _phase(self) -> str:
        return asyncio.run(encryption_flow.get_phase())

    def test_consent_flow_generate_verify_encrypt(self):
        self._onboard()
        # A plaintext secret exists to be sealed by the flow.
        _set_key(None)
        save_settings(Settings(sonarr_api_key="sonarr-secret", trakt_client_id="pub"))
        self.assertEqual(self._phase(), encryption_flow.PHASE_NONE)

        enable = self.client.post("/admin/encryption/enable", json={"generate": True})
        self.assertEqual(enable.status_code, 200, enable.text)
        key = re.search(r'id="encryptionKey" readonly value="([^"]+)"', enable.text).group(1)
        Fernet(key)  # raises unless it is a usable key
        self.assertEqual(self._phase(), encryption_flow.PHASE_PENDING_KEY)

        # Operator saves the revealed key to the environment and restarts.
        _set_key(key)
        self.assertEqual(self.client.post("/admin/encryption/verify", json={}).status_code, 200)
        self.assertEqual(self._phase(), encryption_flow.PHASE_PENDING_ENCRYPT)

        encrypt = self.client.post("/admin/encryption/encrypt", json={})
        self.assertIn("Secrets encrypted at rest", encrypt.text)
        self.assertEqual(self._phase(), encryption_flow.PHASE_ENCRYPTED)

        raw = asyncio.run(db.fetch_value(
            "SELECT value FROM app_secrets WHERE name = 'sonarr_api_key'"))
        self.assertTrue(raw.startswith(secrets_box.PREFIX))

    def test_opt_out_records_the_phase(self):
        self._onboard()
        resp = self.client.post("/admin/encryption/opt-out", json={})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._phase(), encryption_flow.PHASE_OPTED_OUT)

    # -- key-mismatch gate + recovery ---------------------------------------

    def test_wrong_key_gates_to_recovery_and_refuses_ordinary_admin_api(self):
        self._onboard()
        self._encrypt_under(KEY)
        # Operator restarts with the WRONG key.
        _set_key(OTHER_KEY)
        self.assertEqual(asyncio.run(encryption_flow.refresh_health()),
                         encryption_flow.KEY_MISMATCH)

        # A browser navigation is redirected to the recovery screen.
        home = self.client.get("/", headers=HTML, follow_redirects=False)
        self.assertEqual(home.status_code, 303)
        self.assertTrue(home.headers["location"].endswith(RECOVERY_PATH))

        # The recovery screen itself renders, with its reset control.
        page = self.client.get(RECOVERY_PATH, headers=HTML)
        self.assertEqual(page.status_code, 200)
        self.assertIn(RESET_CONFIRM_PHRASE, page.text)

        # The ordinary admin API is refused while unhealthy.
        gated = self.client.get("/settings/fragments/panel")
        self.assertEqual(gated.status_code, 500)
        self.assertEqual(gated.json()["reason"], "key_mismatch")

    def test_the_recovery_page_offers_the_previous_key_before_the_reset(self):
        """A key rotated without the old one kept lands here, and the reset is the
        one thing on the page that turns that slip into loss — so the fix that loses
        nothing is read first."""
        self._onboard()
        self._encrypt_under(KEY)
        _set_key(OTHER_KEY)
        asyncio.run(encryption_flow.refresh_health())
        page = self.client.get(RECOVERY_PATH, headers=HTML).text
        hint = page.index("I just changed the key")
        self.assertIn(secrets_box.PREVIOUS_ENV_VAR, page[hint:hint + 400])
        self.assertLess(hint, page.index("/admin/encryption/recovery/reset"))

    def test_the_login_page_still_renders_under_a_wrong_key(self):
        """The one page that must not 500 on a key mismatch. Everything else is
        steered to the recovery screen, /login is exempt so an administrator whose
        session has lapsed can get back in — and the recovery screen sends a
        signed-out viewer to /login. A /login that raises while loading secrets is
        a closed loop with no way into the instance at all."""
        self._onboard()
        self._encrypt_under(KEY)
        _set_key(OTHER_KEY)
        self.assertEqual(asyncio.run(encryption_flow.refresh_health()),
                         encryption_flow.KEY_MISMATCH)

        # Signed out, exactly as an administrator coming back to a restarted
        # instance would be.
        self.client.cookies.clear()
        page = self.client.get("/login", headers=HTML)
        self.assertEqual(page.status_code, 200)
        # ...and it says what is wrong and what to do about it, because this is the
        # only place a person can be told.
        self.assertIn("encryption key", page.text.lower())
        self.assertIn("ENCRYPTION_KEY", page.text)
        # Trakt sign-in is off: the code exchange authenticates with the client
        # secret, which is one of the values that will not open.
        self.assertNotIn('href="/auth/trakt/start"', page.text)

    def test_missing_key_reaches_recovery_page_directly_with_generate_key_door(self):
        """KEY_MISSING does not gate the whole app (it fails open, by design), so
        nothing forces an admin here the way a wrong key does — but the page must
        still work when they find it themselves, offering a way to generate a key
        they've never had before rather than only "put the original back"."""
        self._onboard()
        self._encrypt_under(KEY)
        _set_key(None)
        self.assertEqual(asyncio.run(encryption_flow.refresh_health()),
                         encryption_flow.KEY_MISSING)

        # Ordinary navigation is NOT redirected — the app stays usable.
        home = self.client.get("/", headers=HTML, follow_redirects=False)
        self.assertNotEqual(home.status_code, 303)

        # But the recovery page itself renders when visited directly.
        page = self.client.get(RECOVERY_PATH, headers=HTML)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Generate a new key", page.text)
        self.assertIn('hx-post="/admin/encryption/recovery/generate-key"', page.text)
        # No key is drawn by the page itself — only an answer to the button is.
        self.assertNotIn('id="genKeyValue"', page.text)
        # The mismatch door's typed-confirm reset control is not offered here —
        # there is nothing to reset yet until a (new) key is actually in the
        # environment.
        self.assertNotIn("Discard unrecoverable secrets and reset", page.text)
        # Nothing on the page is script of its own.
        self.assertNotIn("<script>\n(function", page.text)
        self.assertNotIn("prompt(", page.text)

    def _generated_key(self, resp) -> str:
        self.assertEqual(resp.status_code, 200, resp.text)
        return re.search(r'id="genKeyValue" readonly value="([^"]+)"', resp.text).group(1)

    def test_generate_key_for_a_missing_key_is_stateless_and_shown_once(self):
        self._onboard()
        self._encrypt_under(KEY)
        _set_key(None)
        asyncio.run(encryption_flow.refresh_health())

        resp = self.client.post("/admin/encryption/recovery/generate-key", json={})
        key1 = self._generated_key(resp)
        Fernet(key1)  # raises unless it is a usable key
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        self.assertIn("Generate a different key", resp.text)
        # Calling it again gives a FRESH key rather than this one again, and the
        # page never draws one — so a key that has left the screen cannot come
        # back to it. Nothing is stored server-side.
        key2 = self._generated_key(
            self.client.post("/admin/encryption/recovery/generate-key", json={}))
        self.assertNotEqual(key1, key2)
        page = self.client.get(RECOVERY_PATH, headers=HTML).text
        self.assertNotIn(key1, page)
        self.assertNotIn(key2, page)
        self.assertEqual(asyncio.run(encryption_flow.get_phase()), encryption_flow.PHASE_ENCRYPTED)

    def test_setting_the_generated_key_and_restarting_lands_on_the_ordinary_mismatch_door(self):
        """The point of the generated key: once it's saved and the app restarts,
        KEY_MISSING becomes an ordinary KEY_MISMATCH, and the door-2 reset that
        already exists for that state is what actually cleans up from there."""
        self._onboard()
        self._encrypt_under(KEY)
        _set_key(None)
        new_key = self._generated_key(
            self.client.post("/admin/encryption/recovery/generate-key", json={}))

        _set_key(new_key)  # "restart" with the freshly generated key saved
        self.assertEqual(asyncio.run(encryption_flow.refresh_health()),
                         encryption_flow.KEY_MISMATCH)
        page = self.client.get(RECOVERY_PATH, headers=HTML)
        self.assertIn(RESET_CONFIRM_PHRASE, page.text)

        reset = self.client.post("/admin/encryption/recovery/reset",
                                 json={"confirm": RESET_CONFIRM_PHRASE})
        self.assertEqual(reset.status_code, 204, reset.text)
        self.assertEqual(reset.headers["HX-Redirect"], "/")
        self.assertEqual(encryption_flow.health(), encryption_flow.HEALTHY)

    def test_recovery_reset_requires_the_typed_phrase(self):
        self._onboard()
        self._encrypt_under(KEY)
        _set_key(OTHER_KEY)
        asyncio.run(encryption_flow.refresh_health())

        wrong = self.client.post("/admin/encryption/recovery/reset",
                                 json={"confirm": "nope"})
        # Drawn beside the form at 200, and nothing changed.
        self.assertEqual(wrong.status_code, 200)
        self.assertIn("Nothing was changed.", wrong.text)
        self.assertNotIn("HX-Redirect", wrong.headers)
        self.assertEqual(asyncio.run(encryption_flow.get_phase()),
                         encryption_flow.PHASE_ENCRYPTED)  # unchanged
        self.assertEqual(encryption_flow.health(), encryption_flow.KEY_MISMATCH)

    def test_the_reset_is_a_form_carrying_the_phrase_field(self):
        self._onboard()
        self._encrypt_under(KEY)
        _set_key(OTHER_KEY)
        asyncio.run(encryption_flow.refresh_health())
        page = self.client.get(RECOVERY_PATH, headers=HTML).text
        form = re.search(r'<form class="recovery-confirm"[^>]*>', page).group(0)
        self.assertIn('hx-post="/admin/encryption/recovery/reset"', form)
        self.assertIn("hx-json-enc", form)
        self.assertIn('name="confirm" required', page)

    def test_recovery_reset_door_clears_unrecoverable_and_heals(self):
        self._onboard()
        self._encrypt_under(KEY)
        _set_key(OTHER_KEY)
        asyncio.run(encryption_flow.refresh_health())

        reset = self.client.post("/admin/encryption/recovery/reset",
                                 json={"confirm": RESET_CONFIRM_PHRASE})
        self.assertEqual(reset.status_code, 204, reset.text)
        # Healed under the current key; the unrecoverable secret is gone.
        self.assertEqual(encryption_flow.health(), encryption_flow.HEALTHY)
        self.assertIsNone(asyncio.run(db.fetch_value(
            "SELECT value FROM app_secrets WHERE name = 'sonarr_api_key'")))
        # And the app is reachable again.
        self.assertEqual(self.client.get("/settings/fragments/panel").status_code, 200)

    def test_reset_refused_when_key_is_healthy(self):
        self._onboard()
        self._encrypt_under(KEY)
        asyncio.run(encryption_flow.refresh_health())  # healthy under KEY
        resp = self.client.post("/admin/encryption/recovery/reset",
                                json={"confirm": RESET_CONFIRM_PHRASE})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("nothing to reset", resp.text)
        self.assertEqual(asyncio.run(encryption_flow.get_phase()), encryption_flow.PHASE_ENCRYPTED)

    def test_both_recovery_actions_stay_administrator_only_and_json_only(self):
        """The page is PUBLIC so it can be reached while the key is wrong; its two
        actions are not, however they are drawn."""
        self._onboard()
        self._encrypt_under(KEY)
        _set_key(OTHER_KEY)
        asyncio.run(encryption_flow.refresh_health())
        for path, body in (("/admin/encryption/recovery/generate-key", {}),
                           ("/admin/encryption/recovery/reset", {"confirm": RESET_CONFIRM_PHRASE})):
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path, data=body).status_code, 415)
                self.assertEqual(self.client.post(path, json=["x"]).status_code, 400)
        asyncio.run(auth.create_user(username="member", password="hunter2hunter2",
                                     settings=Settings(), calendar_approved=True))
        self.client.cookies.clear()
        self.client.post("/login", json={"username": "member", "password": "hunter2hunter2"})
        for path, body in (("/admin/encryption/recovery/generate-key", {}),
                           ("/admin/encryption/recovery/reset", {"confirm": RESET_CONFIRM_PHRASE})):
            with self.subTest(path=path, who="member"):
                self.assertEqual(self.client.post(path, json=body).status_code, 403)
        self.assertEqual(encryption_flow.health(), encryption_flow.KEY_MISMATCH)

    # -- the unhealthy-write guard on the admin save -------------------------

    def test_settings_secret_save_blocked_while_key_missing_global_save_allowed(self):
        self._onboard()
        self._encrypt_under(KEY)
        # Key removed: degraded/fail-open, app still runs, but secret writes must be
        # refused so a re-save can't overwrite the recoverable ciphertext.
        _set_key(None)
        self.assertEqual(asyncio.run(encryption_flow.refresh_health()),
                         encryption_flow.KEY_MISSING)

        blocked = self.client.post("/settings", json={"sonarr_api_key": "new-key"})
        # Drawn beside the Save button at 200 — a statused refusal is never swapped.
        self.assertEqual(blocked.status_code, 200)
        self.assertIn("Encryption is unhealthy", blocked.text)
        self.assertIn(RECOVERY_PATH, blocked.text)

        allowed = self.client.post("/settings", json={"pagination_limit": "250"})
        self.assertEqual(allowed.status_code, 204, allowed.text)


if __name__ == "__main__":
    unittest.main()
