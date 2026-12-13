# -*- coding: utf-8 -*-
"""Session/device file fail-closed regression tests."""
import json
import os
import stat
import tempfile
import unittest
from unittest import mock

from qianji_cli import session_store


class SessionFallbackTest(unittest.TestCase):
    def _write(self, path, payload, mode=0o600):
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.chmod(path, mode)

    def _assert_current_rejected_without_legacy(self, make_current):
        with tempfile.TemporaryDirectory() as td:
            current = os.path.join(td, "session.json")
            legacy = os.path.join(td, "legacy-session.json")
            make_current(current)
            self._write(legacy, {"uid": "old", "utoken": "old-token",
                                 "devid": "old-device"})
            with mock.patch.object(session_store, "SESSION_PATH", current), \
                    mock.patch.object(
                        session_store, "_legacy_path", return_value=legacy):
                with self.assertWarns(RuntimeWarning):
                    self.assertIsNone(session_store.load_session())

    def test_corrupt_current_session_does_not_fallback_to_legacy(self):
        self._assert_current_rejected_without_legacy(
            lambda path: self._write_bytes(path, b"{bad"))

    def test_unsafe_current_session_does_not_fallback_to_legacy(self):
        self._assert_current_rejected_without_legacy(
            lambda path: self._write(
                path, {"uid": "u", "utoken": "t", "devid": "d"}, 0o644))

    def test_symlink_current_session_does_not_fallback_to_legacy(self):
        def make_symlink(path):
            target = path + ".target"
            self._write(target, {"uid": "u", "utoken": "t", "devid": "d"})
            os.symlink(target, path)

        self._assert_current_rejected_without_legacy(make_symlink)

    def test_legacy_session_is_used_only_when_current_is_missing(self):
        with tempfile.TemporaryDirectory() as td:
            current = os.path.join(td, "missing-session.json")
            legacy = os.path.join(td, "legacy-session.json")
            self._write(legacy, {"uid": "old", "utoken": "old-token",
                                 "devid": "old-device"})
            with mock.patch.object(session_store, "SESSION_PATH", current), \
                    mock.patch.object(
                        session_store, "_legacy_path", return_value=legacy):
                self.assertEqual(session_store.load_session()["uid"], "old")

    def _write_bytes(self, path, payload):
        with open(path, "wb") as fh:
            fh.write(payload)
        os.chmod(path, 0o600)

    def test_corrupt_current_device_does_not_load_legacy_identity(self):
        with tempfile.TemporaryDirectory() as td:
            current = os.path.join(td, "device.json")
            legacy = os.path.join(td, "legacy-device.json")
            self._write_bytes(current, b"{bad")
            self._write(legacy, {"devid": "legacy-device"})
            with mock.patch.object(session_store, "DEVICE_PATH", current), \
                    mock.patch.object(
                        session_store, "_legacy_path", return_value=legacy):
                with self.assertWarns(RuntimeWarning):
                    devid = session_store.load_or_create_devid(lambda: "new-device")
            self.assertEqual(devid, "new-device")
            self.assertEqual(stat.S_IMODE(os.stat(current).st_mode), 0o600)
            with open(current, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["devid"], "new-device")

    def test_legacy_device_is_used_only_when_current_is_missing(self):
        with tempfile.TemporaryDirectory() as td:
            current = os.path.join(td, "missing-device.json")
            legacy = os.path.join(td, "legacy-device.json")
            self._write(legacy, {"devid": "legacy-device"})
            with mock.patch.object(session_store, "DEVICE_PATH", current), \
                    mock.patch.object(
                        session_store, "_legacy_path", return_value=legacy):
                self.assertEqual(
                    session_store.load_or_create_devid(lambda: "new-device"),
                    "legacy-device")


if __name__ == "__main__":
    unittest.main()
