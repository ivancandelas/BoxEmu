"""Respuestas de la instalación desatendida de Ubuntu, Debian y Fedora."""
import json
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from boxemu import autoinstall
from boxemu.autoinstall import (DEBIAN, DONE, ERROR, FAILED, FEDORA, INSTALLERS, UBUNTU, LinuxAnswers, Media, cpio,
                                debian_files, kickstart, preseed, release, suggest_user, user_data)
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
        cfg.boot_installer("/k", "/i", "/l", "autoinstall quiet", autoinstall.CHANNEL)
        self.assertNotIn("<kernel>", saved)
        self.assertEqual((cfg.root.findtext("os/kernel"), cfg.root.findtext("os/initrd")), ("/k", "/i"))
        self.assertIn("autoinstall", cfg.root.findtext("os/cmdline"))

    def test_preseed(self):
        text = preseed(replace(GOOD, system=DEBIAN))
        self.assertNotIn("cla:ve", text)
        lines = dict(ln.split(" ", 2)[1:] for ln in text.splitlines())
        self.assertEqual(lines["debian-installer/locale"], "string es_MX.UTF-8")
        self.assertTrue(lines["passwd/user-password-crypted"].startswith("password $6$"))
        self.assertIn("gnome-desktop", lines["tasksel/first"])
        self.assertIn('XKBVARIANT="intl"', lines["preseed/late_command"])
        self.assertIn(DONE, lines["preseed/late_command"])
        self.assertIn("^deb cdrom", lines["preseed/late_command"])
        self.assertEqual([lines["keyboard-configuration/" + k] for k in ("variant", "layoutcode", "variantcode")],
                         ["select ", "string us", "string intl"])
        self.assertRegex("main-menu[240]: WARNING **: Configuring 'x' failed with error code 1", ERROR)
        self.assertNotIn("gnome", preseed(replace(GOOD, system=DEBIAN, desktop=False)))

    def test_kickstart(self):
        text = kickstart(replace(GOOD, system=FEDORA))
        self.assertNotIn("cla:ve", text)
        for name in ("45", "Fedora 45"):  # netinst y DVD
            self.assertRegex(f"1793218763.409609\n{name}\nx86_64\n1\n", INSTALLERS[FEDORA].pattern)
        for line in ("cmdline", "lang es_MX.UTF-8", "keyboard --xlayouts='us (intl)'", "@^workstation-product-environment",
                     "spice-vdagent", "poweroff"):
            self.assertIn(line, text.splitlines())
        self.assertEqual(text.count("\n%end"), text.count("\n%p") + text.count("\n%onerror"))
        self.assertIn(FAILED, text.split("%onerror")[1])
        server = kickstart(replace(GOOD, system=FEDORA, desktop=False))
        self.assertNotIn("workstation", server)
        self.assertIn("--grow", server)

    def test_debian_watches_for_errors(self):
        mode, script = debian_files(replace(GOOD, system=DEBIAN))["lib/debian-installer-startup.d/S99boxemu"]
        self.assertEqual(mode, 0o755)
        subprocess.run(["sh", "-n"], input=script, text=True, check=True)
        self.assertIn(FAILED, script)
        self.assertNotRegex(script, ERROR)  # si acabara en el registro, no debe encontrarse a sí mismo

    @unittest.skipUnless(shutil.which("cpio"), "falta cpio")
    def test_cpio(self):
        for size in range(4):
            with tempfile.TemporaryDirectory() as tmp:
                subprocess.run(["cpio", "-id", "--quiet"], input=cpio({"a": (0o600, "x" * size), "b": (0o755, "ñ")}),
                               cwd=tmp, check=True)
                a, b = Path(tmp, "a"), Path(tmp, "b")
                self.assertEqual((a.read_text(), b.read_text()), ("x" * size, "ñ"))
                self.assertEqual([p.stat().st_mode & 0o777 for p in (a, b)], [0o600, 0o755])

    @unittest.skipUnless(shutil.which("xorriso"), "falta xorriso")
    def test_media(self):
        infos = {UBUNTU: 'Ubuntu-Server 26.04.1 LTS "Resolute Raccoon" - Release amd64 (20260806)',
                 DEBIAN: 'Debian GNU/Linux 13.8.0 "Trixie" - Official amd64 NETINST with firmware 20261205-10:20',
                 FEDORA: "1793216704.378361\n45\nx86_64\n"}
        names = {UBUNTU: ("Ubuntu 26.04 LTS", "26.04"), DEBIAN: ("Debian 13", "13"), FEDORA: ("Fedora 45", "45")}
        for system, installer in INSTALLERS.items():
            with self.subTest(system), tempfile.TemporaryDirectory() as tmp:
                self._try_media(Path(tmp), system, installer, infos[system], names[system])

    def _try_media(self, tmp, system, installer, info, names):
        for name in {installer.kernel, installer.initrd, installer.mark, installer.info}:
            path = tmp / "iso" / name[1:]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(info if name == installer.info else name)
        iso, old = tmp / "nueva.iso", tmp / "otra.iso"
        for target, folder in ((iso, tmp / "iso"), (old, tmp / "iso" / installer.kernel.split("/")[1])):
            subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-r", "-V", "ETIQUETA-1", "-o", target, folder], check=True,
                           capture_output=True)
        self.assertEqual([release(p) for p in (iso, old, tmp / "no.iso")], [(system, *names, "x86_64"), None, None])
        answers, media = replace(GOOD, system=system), Media(tmp / "m-respuestas.iso")
        self.assertFalse(media.ready)
        media.build(answers, iso)
        self.assertTrue(media.ready)
        self.assertEqual((media.kernel.read_text(), media.options), (installer.kernel, installer.options.format(label="ETIQUETA-1")))
        self.assertEqual(media.iso.exists(), system == UBUNTU)
        added = {DEBIAN: b"preseed.cfg", FEDORA: b"ks.cfg"}
        self.assertEqual([word in media.initrd.read_bytes() for word in added.values()], [s == system for s in added])
        for path in (media.initrd, *([media.iso] if system == UBUNTU else [])):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(media.state, "")
        for word in (FAILED, DONE):
            media.log.write_text(word + "\n")
            self.assertEqual(media.state, word)
        media.remove()
        self.assertFalse(media.folder.exists() or media.iso.exists())
        with self.assertRaises(RuntimeError):
            media.build(answers, old)
        self.assertFalse(media.folder.exists() or media.iso.exists())


if __name__ == "__main__":
    unittest.main()
