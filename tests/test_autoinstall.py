"""Respuestas de la instalación desatendida de Ubuntu."""
import json
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from boxemu import autoinstall
from boxemu.autoinstall import DONE, FAILED, INFO, KERNEL, MARK, LinuxAnswers, Media, release, suggest_user, user_data
from boxemu.domxml import new_domain

GOOD = LinuxAnswers("ana", 'cla:ve "ñ"', "Mi máquina 1", "es_MX", "us+intl", "America/Mexico_City")


class AutoinstallTest(unittest.TestCase):
    def test_problems(self):
        self.assertEqual(GOOD.problem(), "")
        for bad in ({"user": ""}, {"user": "Ana"}, {"user": "1a"}, {"user": "a b"}, {"user": "root"}, {"user": "x" * 33},
                    {"password": ""}, {"password": "a\nb"}, {"language": "es-MX"}, {"keyboard": "us; x"}):
            self.assertTrue(replace(GOOD, **bad).problem(), bad)
        self.assertNotIn("cla:ve", repr(GOOD))
        self.assertEqual((suggest_user("Ana.Pérez"), suggest_user("9x"), suggest_user("root")), ("anaprez", "x", ""))

    def test_user_data(self):
        text = user_data(GOOD)
        self.assertTrue(text.startswith("#cloud-config\n"))
        self.assertNotIn("cla:ve", text)
        data = json.loads(text.split("\n", 1)[1])["autoinstall"]
        self.assertEqual(data["keyboard"], {"layout": "us", "variant": "intl"})
        self.assertEqual((data["identity"]["hostname"], data["locale"]), ("mi-m-quina-1", "es_MX.UTF-8"))
        self.assertTrue(data["identity"]["password"].startswith("$6$"))
        self.assertIn(DONE, data["late-commands"][-1])

    def test_installer_boot_is_only_for_that_start(self):
        cfg = new_domain("x", "linux", 512, 1)
        saved = cfg.to_xml()
        cfg.boot_installer("/k", "/i", "/l", autoinstall.CHANNEL)
        self.assertNotIn("<kernel>", saved)
        self.assertEqual((cfg.root.findtext("os/kernel"), cfg.root.findtext("os/initrd")), ("/k", "/i"))
        self.assertIn("autoinstall", cfg.root.findtext("os/cmdline"))

    @unittest.skipUnless(shutil.which("xorriso"), "falta xorriso")
    def test_media(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for name in (*KERNEL, MARK, INFO):
                path = tmp / "iso" / name[1:]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(name if name != INFO else
                                'Ubuntu-Server 26.04.1 LTS "Resolute Raccoon" - Release amd64 (20260806)')
            iso, old = tmp / "ubuntu.iso", tmp / "vieja.iso"
            for target, folder in ((iso, tmp / "iso"), (old, tmp / "iso" / "casper")):
                subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-r", "-o", target, folder], check=True,
                               capture_output=True)
            self.assertEqual([release(p) for p in (iso, old, tmp / "no.iso")],
                             [("Ubuntu 26.04 LTS", "26.04", "x86_64"), None, None])
            media = Media(tmp / "m-respuestas.iso")
            self.assertFalse(media.ready)
            media.build(GOOD, iso)
            self.assertTrue(media.ready)
            self.assertEqual((media.kernel.read_text(), media.iso.stat().st_mode & 0o777), (KERNEL[0], 0o600))
            self.assertEqual(media.state, "")
            for word in (FAILED, DONE):
                media.log.write_text(word + "\n")
                self.assertEqual(media.state, word)
            media.remove()
            self.assertFalse(media.folder.exists() or media.iso.exists())
            with self.assertRaises(RuntimeError):
                media.build(GOOD, old)
            self.assertFalse(media.folder.exists() or media.iso.exists())


if __name__ == "__main__":
    unittest.main()
