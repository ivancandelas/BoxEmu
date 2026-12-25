import unittest
from datetime import date

from boxemu.advice import Machine, recommend, review, size, warnings
from boxemu.domxml import new_domain
from boxemu.osinfo import _WINDOWS_7, OSInfo, _freedos, identify, label

UBUNTU = OSInfo("http://ubuntu.com/ubuntu/24.04", "Ubuntu 24.04 LTS", "linux", "x86_64", "2029-05-31",
                3072, 1, 20, 4096, 0, 25)
WIN11 = OSInfo("http://microsoft.com/win/11", "Windows 11", "winnt", "x86_64", "", 4096, 2, 64)
BIG, SMALL = Machine(32768, 8), Machine(4096, 2)


def values(*args):
    return tuple(t.value for t in recommend(*args).values())


class AdviceTest(unittest.TestCase):
    def test_recommend(self):
        self.assertEqual(values("linux", UBUNTU, BIG), (4096, 2, 25))
        self.assertEqual(values("win11", WIN11, BIG), (8192, 4, 80))
        self.assertEqual(values("linux", None, BIG), (4096, 2, 25))
        self.assertEqual(values("win11", WIN11, SMALL), (2048, 1, 80))
        self.assertIn("preferiría más", recommend("win11", WIN11, SMALL)["memory"].why)
        alpine = OSInfo("x", "Alpine", "linux", min_memory=128, min_cpus=1, min_disk=1, memory=768, disk=4)
        self.assertEqual(values("linux", alpine, BIG), (768, 2, 4))

    def test_warnings(self):
        def check(info=UBUNTU, host=BIG, **changes):
            args = {"memory": 4096, "cpus": 2, "disk": 25, "today": date(2026, 1, 1)} | changes
            return warnings(info, host, **args)
        self.assertEqual(check(), {"general": [], "hardware": [], "disk": []})
        self.assertIn("al menos 3 GB", check(memory=1024)["hardware"][0])
        self.assertIn("al menos 20 GB", check(disk=5)["disk"][0])
        self.assertEqual(check(disk=0)["disk"], [])
        self.assertIn("no arrancará", check(arch="aarch64")["general"][0])
        self.assertIn("actualizaciones de seguridad", check(today=date(2030, 1, 1))["general"][0])
        self.assertIn("lenta", check(virt="qemu")["general"][0])
        self.assertEqual(len(check(host=SMALL)["hardware"]), 2)  # casi toda la memoria y los dos procesadores
        old = check(None, memory=1024, os_id="win9x")["hardware"]
        self.assertIn("512 MB", old[0])
        self.assertEqual(check(None, memory=512, os_id="win9x")["hardware"], [])
        busy = Machine(32768, 8, free_memory=2048, free_disk=10)
        self.assertIn("2 GB libres", check(host=busy)["hardware"][0])
        self.assertIn("10 GB libres", check(host=busy)["disk"][0])

    def test_presets_and_sizes(self):
        self.assertEqual((UBUNTU.preset, WIN11.preset), ("linux", "win11"))
        self.assertEqual(OSInfo("http://freebsd.org/freebsd/14.0", "", "freebsd").preset, "bsd")
        for system, preset in (("7", "win7"), ("2k3r2", "winxp"), ("98", "win9x"), ("8.1", "win10")):
            self.assertEqual(OSInfo(f"http://microsoft.com/win/{system}", "", "winnt").preset, preset)
        self.assertTrue(all(_WINDOWS_7.match(v) for v in ("GRMCENXEVAL_EN_DVD", "GRMCENEVAL_EN_DVD")))
        dos = _freedos("FD14-LiveCD")
        self.assertEqual((dos.preset, dos.name, _freedos("FEDORA")), ("dos", "FreeDOS 1.4", None))
        self.assertEqual(values("dos", dos, BIG), (64, 1, 2))
        self.assertEqual((size(512), size(4096), size(1536)), ("512 MB", "4 GB", "1,5 GB"))

    def test_unreadable_images(self):
        self.assertIsNone(identify("/no/existe.iso"))
        self.assertIsNone(identify(__file__))

    def test_review(self):
        cfg = new_domain("x", "linux", 2048, 2)
        self.assertEqual(review(cfg, BIG), [])
        cfg.add_disk("/x.qcow2", "sata")
        self.assertIn("VirtIO", review(cfg, BIG)[0][1])
        cfg.cpus = 16
        self.assertIn("16 procesadores", " ".join(t for _, t in review(cfg, BIG)))
        windows = new_domain("w", "win11", 8192, 4)
        self.assertEqual(review(windows, BIG), [])
        windows.tpm = False
        self.assertIn("TPM", review(windows, BIG)[0][1])

    def test_newer_than_osinfo_db(self):
        """Etiquetas reales, leídas de las ISO publicadas en diciembre de 2026."""
        for volume, name, arch in (
                ("Install-Leap-16.1-x86_64", "openSUSE Leap 16.1", "x86_64"), ("alpine-virt 3.25.1 x86_64", "Alpine Linux 3.25", "x86_64"),
                ("Rocky-9-9-x86_64-dvd", "Rocky Linux 9", "x86_64"), ("AlmaLinux-10-3-x86_64-dvd", "AlmaLinux 10", "x86_64"),
                ("Fedora-WS-Live-45", "Fedora 45", ""), ("openSUSE-Tumbleweed-NET-x86_64", "", ""), ("", "", "")):
            found = label(volume)
            self.assertEqual((found[1], found[3]), (name, arch))
            self.assertEqual(bool(found[0]), bool(name))

    def test_osinfo_metadata(self):
        cfg = new_domain("x", "linux", 2048, 2)
        self.assertEqual(cfg.osinfo_id, "")
        cfg.osinfo_id = UBUNTU.id
        self.assertEqual((cfg.osinfo_id, cfg.os_id), (UBUNTU.id, "linux"))


if __name__ == "__main__":
    unittest.main()
