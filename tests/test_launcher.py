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

    def test_strange_paths(self):
        text = launcher.content('/opt/mi "py" $x 100%/python', Path("/srv/Mis cosas"))
        self.assertIn("Path=/srv/Mis cosas\n", text)
        self.assertIn(r'Exec="/opt/mi \\"py\\" \\$x 100%%/python" -m boxemu', text)


if __name__ == "__main__":
    unittest.main()
