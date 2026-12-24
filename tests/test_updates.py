"""Aviso de versión nueva: comparar, consultar y explicar, sin Internet."""
import io
import json
import unittest
import urllib.error
from unittest import mock

from boxemu import __version__, launcher, updates
from boxemu.backend import BackendError


class UpdatesTest(unittest.TestCase):
    def ask(self, answer):
        """Lo que devuelve latest() con esa respuesta, y la petición que hizo."""
        with mock.patch("urllib.request.urlopen", **answer) as urlopen:
            try:
                return updates.latest()
            finally:
                self.request = urlopen.call_args[0][0]

    def test_versions(self):
        self.assertTrue(updates.is_newer("0.10.0", "0.9.0"))  # como números, no como texto
        self.assertTrue(updates.is_newer("v1.0", "0.10.0"))
        for same_or_older in ("0.10.0", "0.9.9", "", "otra", "1.0-beta"):
            self.assertFalse(updates.is_newer(same_or_older, "0.10.0"), same_or_older)
        self.assertTrue(updates.parse(__version__))

    def test_once_a_day(self):
        now = 1_800_000_000
        self.assertTrue(updates.is_due(0, now))
        self.assertFalse(updates.is_due(now - 3600, now))
        self.assertTrue(updates.is_due(now - updates.EVERY, now))
        self.assertTrue(updates.is_due(now + 3600, now))  # el reloj se atrasó

    def test_latest_sends_nothing_about_the_user(self):
        answer = io.BytesIO(json.dumps({"tag_name": "v0.11.0", "html_url": "https://example.com"}).encode())
        self.assertEqual(self.ask({"return_value": answer}), "0.11.0")
        self.assertEqual(dict(self.request.header_items()),
                         {"User-agent": "BoxEmu", "Accept": "application/vnd.github+json"})
        self.assertIsNone(self.request.data)
        self.assertEqual(updates.page("0.11.0"), "https://github.com/ivancandelas/BoxEmu/releases/tag/v0.11.0")

    def test_bad_answers(self):
        for body in (b"", b"<html>", b"[]", b"{}", b'{"tag_name": null}', b'{"tag_name": "x; rm"}', b"\xff"):
            with self.subTest(body), self.assertRaises(BackendError):
                self.ask({"return_value": io.BytesIO(body)})
        for error in (urllib.error.URLError("sin red"), TimeoutError()):
            with self.subTest(error), self.assertRaises(BackendError):
                self.ask({"side_effect": error})

    def test_how_to(self):
        with mock.patch.object(launcher, "appimage", return_value="/x/boxemu.appimage"):
            self.assertIn("/x/boxemu.appimage", updates.how_to("0.11.0"))
        with mock.patch.object(launcher, "appimage", return_value=""):
            with mock.patch.object(launcher, "packaged", return_value=True):
                self.assertIn("sudo apt install ./boxemu_0.11.0_amd64.deb", updates.how_to("0.11.0"))
            with mock.patch.object(launcher, "packaged", return_value=False):
                self.assertIn("git pull", updates.how_to("0.11.0"))


if __name__ == "__main__":
    unittest.main()
