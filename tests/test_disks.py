import gzip
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from boxemu import disks
from boxemu.disks import only_uefi, probe
from boxemu.importer import ApplianceError


def gpt(code=b""):
    start = bytearray(34 * 512)
    start[:len(code)] = code
    start[510:512], start[450] = b"\x55\xaa", 0xEE
    start[512:520] = b"EFI PART"
    start[1024 + 128:1024 + 144] = disks._ESP
    return bytes(start)


class UefiTest(unittest.TestCase):
    def test_cloud_names(self):
        for name in ("debian-13-genericcloud-amd64.qcow2", "debian-13-generic-amd64.qcow2",
                     "noble-server-cloudimg-amd64.img", "Fedora-Cloud-Base-Generic-43-1.6.x86_64.qcow2",
                     "nocloud_alpine-3.22.0-x86_64-bios-cloudinit-r0.qcow2"):
            self.assertTrue(disks.looks_cloud("/cloud/" + name), name)
        for name in ("debian-13-nocloud-amd64.qcow2", "freebsd-14.img", "disco.vdi"):
            self.assertFalse(disks.looks_cloud("/cloud/" + name), name)

    def test_only_uefi(self):
        self.assertTrue(only_uefi(gpt()))
        self.assertFalse(only_uefi(gpt(b"\xeb\x63")))  # también arranca con BIOS
        mbr = bytearray(34 * 512)
        mbr[510:512] = b"\x55\xaa"
        self.assertFalse(only_uefi(bytes(mbr)))
        mbr[450] = 0xEF
        self.assertTrue(only_uefi(bytes(mbr)))
        self.assertFalse(only_uefi(b""))


@unittest.skipUnless(shutil.which("qemu-img"), "falta qemu-img")
class ProbeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def make(self, name, fmt, start=b"", *options):
        raw = self.dir / "base.raw"
        raw.write_bytes(start.ljust(2**20, b"\0"))
        subprocess.run(["qemu-img", "convert", "-f", "raw", "-O", fmt, *options, raw, self.dir / name], check=True)
        return self.dir / name

    def refused(self, path, word):
        with self.assertRaisesRegex(ApplianceError, word):
            probe(path)

    def test_formats_are_read_not_guessed(self):
        found = probe(self.make("nube.img", "qcow2", gpt()))  # así se descargan las imágenes de nube
        self.assertEqual((found.format, found.size, found.uefi, found.direct), ("qcow2", 2**20, True, True))
        for name, fmt in (("a.vdi", "vdi"), ("a.vmdk", "vmdk"), ("a.vhdx", "vhdx"), ("a.vhd", "vpc")):
            found = probe(self.make(name, fmt, gpt()))
            self.assertEqual((found.format, found.uefi, found.direct), (fmt, True, False), name)
        fixed = probe(self.make("fijo.vhd", "vpc", b"", "-o", "subformat=fixed"))
        self.assertEqual(fixed.format, "vpc")
        self.assertEqual(probe(self.make("con espacio, y coma.raw", "raw")).format, "raw")

    def test_original_is_not_changed(self):
        path = self.make("d.qcow2", "qcow2", gpt())
        before = path.read_bytes()
        probe(path)
        self.assertEqual(path.read_bytes(), before)

    def test_what_is_not_a_disk(self):
        self.refused(self.dir / "nada", "existe")
        packed = self.dir / "d.img"
        packed.write_bytes(gzip.compress(b"x" * 4096))
        self.refused(packed, "comprimido")
        iso = self.dir / "cd.img"
        iso.write_bytes(bytes(32769) + b"CD001" + bytes(4096))
        self.refused(iso, "ISO")
        (self.dir / "m.ova").write_bytes(b"x")
        self.refused(self.dir / "m.ova", "Importar")
        (self.dir / "vacio.raw").write_bytes(b"")
        self.refused(self.dir / "vacio.raw", "disco virtual")

    def test_base_in_another_folder(self):
        base = self.make("base.qcow2", "qcow2")
        (self.dir / "otra").mkdir()
        child = self.dir / "otra" / "hijo.qcow2"
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", base, "-F", "qcow2", child], check=True)
        self.refused(child, "fuera de su carpeta")
        self.assertFalse(disks.has_children(base))
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", base.name, "-F", "qcow2",
                        self.dir / "vecino.qcow2"], check=True)
        self.assertTrue(disks.has_children(base))
        self.assertFalse(disks.has_children(self.dir / "vecino.qcow2"))


class FloppyTest(unittest.TestCase):
    def test_floppy(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "a.img")
            path.write_bytes(bytes(1440 * 1024))
            self.assertTrue(disks.is_floppy(path))
            path.write_bytes(bytes(2**20))
            self.assertFalse(disks.is_floppy(path))
        self.assertEqual([disks.is_floppy(f"/no/x.{e}") for e in ("ima", "iso")], [True, False])


if __name__ == "__main__":
    unittest.main()
