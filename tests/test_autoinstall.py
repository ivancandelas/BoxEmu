"""Respuestas de la instalación desatendida de Ubuntu, Debian, Fedora y FreeBSD."""
import json
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from boxemu import autoinstall
from boxemu.autoinstall import (DEBIAN, DONE, ERROR, FAILED, FEDORA, FREEBSD, INSTALLERS, UBUNTU, LinuxAnswers, Media,
                                cpio, debian_files, installerconfig, kickstart, preseed, release, suggest_user, user_data)
from boxemu.domxml import new_domain
from boxemu.unattended import iso_tool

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

    def test_cloud_data(self):
        text = autoinstall.cloud_data(GOOD)
        self.assertTrue(text.startswith("#cloud-config\n"))
        self.assertNotIn("cla:ve", text)
        data = json.loads(text.split("\n", 1)[1])
        user, = data["users"]
        self.assertEqual((user["name"], user["lock_passwd"], user["passwd"][:3]), ("ana", False, "$6$"))
        self.assertNotIn("NOPASSWD", user["sudo"])
        self.assertEqual((data["hostname"], data["keyboard"]), ("mi-m-quina-1", {"layout": "us", "variant": "intl"}))
        self.assertIn(DONE, data["runcmd"][-1])

    @unittest.skipUnless(iso_tool(), "falta xorriso")
    def test_cloud_media(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = Media(Path(tmp, "x-respuestas.iso"))
            media.build(replace(GOOD, system=autoinstall.CLOUD), "")
            self.assertEqual((media.cloud, media.ready, media.state), (True, False, ""))
            self.assertEqual(media.iso.stat().st_mode & 0o777, 0o600)
            media.log.write_text(DONE + "\n")
            self.assertEqual(media.state, DONE)
            media.remove()
            self.assertEqual(list(Path(tmp).iterdir()), [])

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

    def _bsd_iso(self, path, maker, label):
        path.write_bytes(bytes(16 * 2048 + 8) + maker.ljust(32).encode() + label.ljust(32).encode() + bytes(2048))
        return path

    def test_bsd_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            for maker, label, known, auto in (
                    ("FreeBSD", "15_2_RELEASE_AMD64_CD", ("freebsd", "FreeBSD 15.2", "15.2", "x86_64"), True),
                    ("FreeBSD", "15_2_RELEASE_AMD64_BO", ("freebsd", "FreeBSD 15.2", "15.2", "x86_64"), False),
                    ("OpenBSD", "OpenBSD/amd64   8.0 Install CD", ("openbsd", "OpenBSD 8.0", "8.0", "x86_64"), False)):
                iso = self._bsd_iso(Path(tmp, "x.iso"), maker, label)
                self.assertEqual(release(iso), known)
                self.assertEqual(autoinstall.can_install(iso, known[0]), auto and bool(shutil.which("xorriso")))

    def test_installerconfig(self):
        self.assertIn("FreeBSD", replace(GOOD, system=FREEBSD, user="toor").problem())
        self.assertFalse(replace(GOOD, system=FREEBSD, user="docker").problem())
        text = installerconfig(replace(GOOD, system=FREEBSD))
        self.assertNotIn("cla:ve", text)
        before, _, inside = text.partition("\n#!/bin/sh")  # el instalador lo parte ahí
        for part in (before, inside):
            subprocess.run(["sh", "-n"], input=part, text=True, check=True)
        self.assertIn(FAILED, before)
        out = subprocess.run(["sh"], input=next(x for x in inside.splitlines() if x.startswith("printf")).split(" > ")[0],
                             text=True, capture_output=True).stdout
        self.assertEqual(out, "me:\\\n\t:charset=UTF-8:\\\n\t:lang=es_MX.UTF-8:\n")
        self.assertIn("keymap=us.intl.acc.kbd", inside)
        self.assertTrue(inside.rstrip().endswith(autoinstall.CHANNEL))
        self.assertIn("keymap=latinamerican.kbd", installerconfig(replace(GOOD, keyboard="latam")))

    @unittest.skipUnless(shutil.which("xorriso"), "falta xorriso")
    def test_freebsd_disc(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "cd").mkdir()
            Path(tmp, "cd", "COPYRIGHT").write_text("c")
            iso, media, out = Path(tmp, "f.iso"), Media(Path(tmp, "m-respuestas.iso")), Path(tmp, "salida")
            subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-r", "-o", iso, Path(tmp, "cd")], check=True,
                           capture_output=True)
            media.build(replace(GOOD, system=FREEBSD), iso)
            self.assertTrue(media.ready)
            self.assertFalse(media.iso.exists())
            self.assertEqual(media.disc.stat().st_mode & 0o777, 0o600)
            subprocess.run(["xorriso", "-osirrox", "on", "-indev", media.disc, "-extract", "/etc/installerconfig", out],
                           check=True, capture_output=True)
            self.assertIn("PARTITIONS=DEFAULT", out.read_text())
            cfg = new_domain("m", "bsd", 2048, 2)
            cfg.add_disk(str(iso), "sata", "cdrom")
            cfg.boot_disc(str(media.disc), str(media.log), autoinstall.CHANNEL)
            self.assertEqual([d.source for d in cfg.disks], [str(media.disc)])
            self.assertEqual(cfg.root.findtext("on_reboot"), "destroy")
            media.remove()
            self.assertFalse(media.folder.exists())
            with patch("boxemu.autoinstall.shutil.copyfile", side_effect=OSError(28, "No space left")), \
                    self.assertRaisesRegex(RuntimeError, "No space left"):
                media.build(replace(GOOD, system=FREEBSD), iso)
            self.assertFalse(media.folder.exists())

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
