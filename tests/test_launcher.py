import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from boxemu import launcher


class LauncherTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        change = mock.patch.dict(os.environ, XDG_DATA_HOME=folder.name)
        change.start()
        self.addCleanup(change.stop)

    def test_install_and_remove(self):
        self.assertFalse(launcher.installed())
        path = launcher.install()
        self.assertTrue(launcher.installed())
        self.assertTrue((self.folder / "icons/hicolor/scalable/apps/boxemu.svg").exists())
        text = path.read_text(encoding="utf-8")
        self.assertIn("Icon=boxemu\n", text)
        self.assertIn(f"Path={Path(launcher.__file__).parent.parent}\n", text)
        launcher.install()  # repetirlo solo lo actualiza
        if shutil.which("desktop-file-validate"):
            answer = subprocess.run(["desktop-file-validate", path], capture_output=True, text=True)
            self.assertEqual(answer.stdout + answer.stderr, "")
        launcher.remove()
        self.assertEqual([p for p in self.folder.rglob("*") if p.is_file()], [])
        launcher.remove()

    def test_commands(self):
        """Cada forma de instalarlo abre los visores a su manera."""
        python = launcher.sys.executable
        self.assertEqual(launcher.command("viewer", "x"), [python, "-m", "boxemu.viewer", "x"])
        self.assertEqual(launcher.command(), [python, "-m", "boxemu"])
        package = self.folder / "mount/usr/lib/boxemu"
        package.mkdir(parents=True)
        (package / "run.py").touch()
        with mock.patch.object(launcher, "ROOT", package.resolve()):
            run = [python, str(package.resolve() / "run.py")]
            self.assertEqual(launcher.command("viewer", "x", detached=True), [*run, "--module", "viewer", "x"])
            image = {"APPIMAGE": "/home/yo/Mis apps/BoxEmu.AppImage", "APPDIR": str(self.folder / "mount")}
            with mock.patch.dict(os.environ, image):
                self.assertEqual(launcher.command("viewer", "x", detached=True),
                                 [image["APPIMAGE"], "--module", "viewer", "x"])
                self.assertEqual(launcher.command("osinfo"), [*run, "--module", "osinfo"])
                text = launcher.install().read_text(encoding="utf-8")
                self.assertIn('Exec="/home/yo/Mis apps/BoxEmu.AppImage"\n', text)
                self.assertNotIn("Path=", text)
        with mock.patch.dict(os.environ, image):  # un BoxEmu abierto desde una terminal de la AppImage
            self.assertEqual(launcher.command(detached=True), [python, "-m", "boxemu"])
        with mock.patch.object(launcher, "ROOT", Path("/usr/lib/boxemu")):
            self.assertFalse(launcher.available())

    def test_strange_paths(self):
        text = launcher.content("", '/opt/mi "py" $x 100%/python', Path("/srv/Mis cosas"))
        self.assertIn("Path=/srv/Mis cosas\n", text)
        self.assertIn(r'Exec="/opt/mi \\"py\\" \\$x 100%%/python" -m boxemu', text)


if __name__ == "__main__":
    unittest.main()
