"""Aviso de versión nueva: comparar, consultar y explicar, sin Internet."""
import hashlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from boxemu import __version__, launcher, updates
from boxemu.backend import BackendError
from boxemu.importer import Cancelled


class UpdatesTest(unittest.TestCase):
    def ask(self, answer):
        """Lo que devuelve latest() con esa respuesta, y la petición que hizo."""
        with mock.patch("boxemu.download._opener.open", **answer) as urlopen:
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
            self.assertFalse(updates.can_install())  # la carpeta no existe
        with mock.patch.object(launcher, "appimage", return_value=""):
            with mock.patch.object(launcher, "packaged", return_value=True):
                self.assertIn("sudo apt install ./boxemu_0.11.0_amd64.deb", updates.how_to("0.11.0"))
            with mock.patch.object(launcher, "packaged", return_value=False):
                self.assertIn("git pull", updates.how_to("0.11.0"))
            with tempfile.TemporaryDirectory() as folder, mock.patch.object(updates.sys, "frozen", True, create=True), \
                    mock.patch.object(updates.sys, "executable", str(Path(folder) / "BoxEmu.exe")):
                for system, word in (("win32", "carpeta"), ("darwin", "Aplicaciones")):  # el .zip y el .dmg
                    with mock.patch.object(updates.sys, "platform", system):
                        self.assertIn(word, updates.how_to("0.11.0"))
                Path(folder, "unins000.exe").touch()
                self.assertTrue(updates.can_install())
                self.assertIn("instalarla", updates.how_to("0.11.0"))


@mock.patch("platform.machine", return_value="x86_64")
class InstallTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.image = Path(folder.name) / "boxemu.appimage"
        self.image.write_text("#!/bin/sh\nexit 0\n# vieja")
        self.image.chmod(0o755)
        self.link = Path(folder.name) / "enlace"
        self.link.symlink_to(self.image)
        patch = mock.patch.object(launcher, "appimage", return_value=str(self.link))
        patch.start()
        self.addCleanup(patch.stop)

    def install(self, body, digest="", size=None, **kw):
        info = {"assets": [{"name": "SHA256SUMS"}, {
            "name": "BoxEmu-9.0-x86_64.AppImage", "size": len(body) if size is None else size,
            "browser_download_url": "https://example.com/otro",
            "digest": "sha256:" + (digest or hashlib.sha256(body).hexdigest())}]}
        self.urls = []

        def answer(request, timeout):
            self.urls.append(request.full_url)
            return io.BytesIO(json.dumps(info).encode() if len(self.urls) == 1 else body)
        with mock.patch("boxemu.download._opener.open", answer):
            updates.install("9.0", **kw)

    def left(self):
        return sorted(p.name for p in self.image.parent.iterdir())

    def test_replaces(self, _machine):
        self.assertTrue(updates.can_install())
        seen, body = [], b"#!/bin/sh\nexit 0\n# nueva" + b" " * 2**19
        self.install(body, progress=seen.append)
        self.assertEqual((self.image.read_bytes(), seen[-1]), (body, 100))
        self.assertTrue(self.link.is_symlink() and os.access(self.image, os.X_OK))
        self.assertEqual(self.urls[1], "https://github.com/ivancandelas/BoxEmu/releases/download/v9.0/"
                                       "BoxEmu-9.0-x86_64.AppImage")  # nunca otra dirección
        self.assertEqual(self.left(), ["boxemu.appimage", "enlace"])

    def test_keeps_the_current_one_if_anything_fails(self, _machine):
        good, before = b"#!/bin/sh\nexit 0\n", self.image.read_bytes()
        for name, error, body, kw in (
                ("suma", BackendError, good, {"digest": "0" * 64}), ("suma rara", BackendError, good, {"digest": "x"}),
                ("cortada", BackendError, good, {"size": 99}), ("de más", BackendError, good, {"size": 3}),
                ("no arranca", BackendError, b"#!/bin/sh\necho falta algo >&2; exit 1\n", {}),
                ("cancelada", Cancelled, good, {"cancelled": lambda: True})):
            with self.subTest(name):
                with self.assertRaises(error):
                    self.install(body, **kw)
                self.assertEqual((self.image.read_bytes(), self.left()), (before, ["boxemu.appimage", "enlace"]))
        with mock.patch("boxemu.download._opener.open", side_effect=urllib.error.URLError("sin red")), \
                self.assertRaises(BackendError):
            updates.install("9.0")

    def test_windows_installer(self, _machine):
        """Se descarga y se comprueba; abrirlo es otro paso, ya con BoxEmu cerrado."""
        folder, body = self.image.parent, b"MZ instalador"
        setup = folder / "boxemu/BoxEmu-setup.exe"
        info = lambda digest: {"assets": [{"name": "BoxEmu-9.0-windows-x64-setup.exe", "size": len(body), "digest": "sha256:" + digest}]}
        with mock.patch.object(updates, "installed", return_value=True), mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(folder)}):
            for digest, right in ((hashlib.sha256(body).hexdigest(), True), ("0" * 64, False)):
                urls = []

                def answer(request, timeout):
                    urls.append(request.full_url)
                    return io.BytesIO(json.dumps(info(digest)).encode() if len(urls) == 1 else body)
                with mock.patch("boxemu.download._opener.open", answer):
                    if right:
                        updates.install("9.0")
                        self.assertEqual(setup.read_bytes(), body)
                        with mock.patch.object(updates.subprocess, "Popen") as opened:
                            updates.open_installer()
                        self.assertEqual(opened.call_args[0][0], [str(setup), *updates.SETUP_OPTIONS])
                    else:
                        self.assertRaises(BackendError, updates.install, "9.0")
                        self.assertFalse(setup.exists())
                self.assertTrue(urls[1].endswith("/releases/download/v9.0/BoxEmu-9.0-windows-x64-setup.exe"))
            setup.write_bytes(b"x")
            updates.tidy()
            updates.tidy()
            self.assertFalse(setup.exists())


if __name__ == "__main__":
    unittest.main()
