import argparse
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

import agy_switch as app


class AdaptiveEnvironmentTests(unittest.TestCase):
    def test_detect_environment_wsl_detection(self):
        with patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}), \
             patch.object(app, "detect_environment", wraps=app.detect_environment) as wrapped:
            env = app.detect_environment()
            self.assertTrue(env["is_wsl"])

    def test_detect_environment_headless_fallback(self):
        env_clean = os.environ.copy()
        env_clean.pop("DBUS_SESSION_BUS_ADDRESS", None)
        with patch.dict(os.environ, env_clean, clear=True), \
             patch("sys.platform", "linux"):
            env = app.detect_environment()
            self.assertFalse(env["has_dbus"])
            self.assertFalse(env["has_secretservice"])
            self.assertEqual(env["active_backend"], "file")

    def test_adaptive_keyring_file_operations(self):
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            cred_file = temp_path / "antigravity-oauth-token"
            creds_dir = temp_path / "credentials"
            env = {
                "platform": "linux",
                "is_wsl": True,
                "has_dbus": False,
                "has_secretservice": False,
                "active_backend": "file",
            }
            with patch.object(app, "ACTIVE_TOKEN_FILE", cred_file), \
                 patch.object(app, "STANDALONE_TOKEN_FILE", temp_path / "jetski-standalone-oauth-token"), \
                 patch.object(app, "CREDENTIALS_DIR", creds_dir):
                backend = app.AdaptiveKeyring(env=env)

                # Active token
                self.assertIsNone(backend.get_password("gemini", "antigravity"))
                backend.set_password("gemini", "antigravity", '{"token": "test"}')
                self.assertEqual(backend.get_password("gemini", "antigravity"), '{"token": "test"}')
                self.assertTrue(cred_file.is_file())
                self.assertEqual(cred_file.stat().st_mode & 0o777, 0o600)

                backend.delete_password("gemini", "antigravity")
                self.assertIsNone(backend.get_password("gemini", "antigravity"))

                # Profile token
                backend.set_password("gemini-accounts", "user@example.com", '{"profile": 1}')
                self.assertEqual(backend.get_password("gemini-accounts", "user@example.com"), '{"profile": 1}')
                backend.delete_password("gemini-accounts", "user@example.com")
                self.assertIsNone(backend.get_password("gemini-accounts", "user@example.com"))

    def test_switch_updates_native_secretservice_item_and_removes_legacy_duplicate(self):
        from keyring.backends.SecretService import Keyring

        current = {"email": "current@example.com"}
        target = {"email": "target@example.com"}
        attributes = {"service": app.SERVICE_NAME, "username": app.ACTIVE_USERNAME}
        native = MagicMock(item_path="/native")
        legacy = MagicMock(item_path="/legacy")
        native.get_secret.return_value = json.dumps(current).encode()
        legacy.get_secret.return_value = json.dumps(target).encode()
        items = [native, legacy]
        legacy.delete.side_effect = lambda: items.remove(legacy)
        collection = MagicMock()
        collection.search_items.side_effect = lambda query: iter(items)

        def create_item(label, attributes_to_write, password, replace):
            item = native if attributes_to_write == attributes else legacy
            item.get_secret.return_value = password.encode()
            return item

        collection.create_item.side_effect = create_item
        backend = app.AdaptiveKeyring(env={"has_secretservice": True})
        meta = {"current": {"email": current["email"]}, "target": {"email": target["email"]}}
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(Keyring, "get_preferred_collection", return_value=collection), \
             patch.object(Keyring, "unlock"), \
             patch.object(app, "ACTIVE_TOKEN_FILE", Path(temp) / "active"), \
             patch.object(app, "STANDALONE_TOKEN_FILE", Path(temp) / "standalone"), \
             patch.object(app, "load_meta", return_value=meta), \
             patch.object(app, "get_profile_payload", return_value=target), \
             patch.object(app, "find_running_agy_processes", return_value=[]), \
             patch.object(app.keyring, "get_password", backend.get_password), \
             patch.object(app.keyring, "set_password", backend.set_password), \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            app.cmd_switch(argparse.Namespace(target="target", global_switch=True))
            self.assertIn("成功切换", output.getvalue())
            self.assertEqual(json.loads(native.get_secret()), target)
            self.assertEqual(items, [native])
            for path in (app.ACTIVE_TOKEN_FILE, app.STANDALONE_TOKEN_FILE):
                self.assertEqual(json.loads(path.read_text()), target)

    def test_cmd_doctor_runs_and_prints_info(self):
        output = io.StringIO()
        with patch.object(app, "detect_environment", return_value={
            "platform": "linux",
            "is_wsl": False,
            "has_dbus": True,
            "dbus_address": "unix:path=/test/bus",
            "has_secretservice": True,
            "secretservice_error": None,
            "active_backend": "secretservice",
        }), patch.object(app, "load_meta", return_value={"work": {"email": "test@gmail.com"}}), \
           patch.object(app, "get_current_keyring_token", return_value={"email": "test@gmail.com"}), \
           patch.object(app, "get_token_summary", return_value={"email": "test@gmail.com"}), \
           patch.object(app, "find_running_agy_processes", return_value=[]), \
           patch("sys.stdout", output):
            app.cmd_doctor(argparse.Namespace())

        text = output.getvalue()
        self.assertIn("=== agy-switch 环境诊断 ===", text)
        self.assertIn("操作系统", text)
        self.assertIn("Linux", text)
        self.assertIn("SecretService (系统密钥环)", text)
        self.assertIn("test@gmail.com", text)


if __name__ == "__main__":
    unittest.main()
