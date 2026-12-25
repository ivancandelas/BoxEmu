import hashlib
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from boxemu import exporter, importer
from boxemu.exporter import Machine, describe, export, file_name
from boxemu.importer import ApplianceError, Cancelled, SourceDisk, read_appliance


class DescriptionTest(unittest.TestCase):
    def test_file_name(self):
        self.assertEqual(file_name("Mi máquina: a/b"), "Mi máquina- a-b")
        self.assertEqual(file_name("../"), "vm")

    def test_guest_systems_come_back(self):
        for os_id in exporter.SYSTEMS:
            vm = importer._parse_ovf(describe(Machine("m", os_id, 512, 1), []), None, "x")
            self.assertEqual(vm.os_id, os_id)

    def test_old_systems_get_their_controllers(self):
        def parts(os_id):
            files = [(f"{n}.vmdk", 1, 2) for n in range(3)]
            items = ET.fromstring(describe(Machine("m", os_id, 512, 1), files)).iter(f"{{{exporter.OVF}}}Item")
            fields = [{el.tag.rsplit("}", 1)[1]: el.text for el in item} for item in items]
            return ([f["ResourceSubType"] for f in fields if "ResourceSubType" in f],
                    [(f["Parent"], f["AddressOnParent"]) for f in fields if f["ResourceType"] == "17"])
        self.assertEqual(parts("winxp"), (["PIIX4", "PIIX4", "PCNet32"], [("3", "0"), ("3", "1"), ("4", "0")]))
        self.assertEqual(parts("win7"), (["PIIX4", "PIIX4", "E1000"], [("3", "0"), ("3", "1"), ("4", "0")]))
        self.assertEqual(parts("win10"), (["AHCI", "E1000"], [("3", "0"), ("3", "1"), ("3", "2")]))


@unittest.skipUnless(shutil.which("qemu-img"), "requiere qemu-img")
class ExportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.disks = []
        for n, fmt in ((1, "qcow2"), (2, "raw")):
            raw = self.dir / f"{n}.dat"
            raw.write_bytes((b"disco %d" % n).ljust(3 * 2**20, bytes([n])))
            path = self.dir / f"d, {n}.{fmt}"
            subprocess.run(["qemu-img", "convert", "-f", "raw", "-O", fmt, raw, path], check=True)
            self.disks.append(SourceDisk(path, fmt, path.name))
        self.vm = Machine("Año <1> & más", "linux", 1536, 3, True, "Línea 1\nLínea 2", self.disks, 2)
        self.target = self.dir / "salida" / "m.ova"
        self.target.parent.mkdir()

    def test_round_trip(self):
        steps = []
        export(self.vm, self.target, steps.append)
        self.assertEqual(steps, sorted(steps))
        self.assertEqual([p.name for p in self.target.parent.iterdir()], ["m.ova"])  # sin restos
        back = read_appliance(self.target)
        self.assertEqual((back.name, back.os_id, back.memory, back.cpus, back.efi, back.description, len(back.nics)),
                         ("Año <1> & más", "linux", 1536, 3, True, "Línea 1\nLínea 2", 2))
        for n, disk in enumerate(back.disks, 1):
            importer.check_disk(disk)
            importer.convert_disk(disk, self.dir / f"v{n}.qcow2")
            subprocess.run(["qemu-img", "compare", "-q", self.dir / f"v{n}.qcow2", self.disks[n - 1].path], check=True)

    def test_file_follows_the_format(self):
        export(self.vm, self.target)
        with tarfile.open(self.target) as tar:
            names = tar.getnames()
            self.assertTrue(names[0].endswith(".ovf"))  # el estándar pide que sea el primero
            sums = dict(re.findall(r"SHA256\((.+)\)= (\w+)", tar.extractfile(names[-1]).read().decode()))
            self.assertEqual(list(sums), names[:-1])
            for name, digest in sums.items():
                self.assertEqual(hashlib.sha256(tar.extractfile(name).read()).hexdigest(), digest)

    def test_cancel_and_failure_keep_the_old_file(self):
        self.target.write_text("anterior")
        with self.assertRaises(Cancelled):
            export(self.vm, self.target, None, lambda: True)
        self.vm.disks.append(SourceDisk(self.dir / "no existe", "qcow2", "x"))
        with self.assertRaises(ApplianceError):
            export(self.vm, self.target)
        self.vm.disks.pop()
        self.vm.description = "x" * exporter.CONFIG
        with self.assertRaises(ApplianceError):
            export(self.vm, self.target)
        self.assertEqual([(p.name, p.read_text()) for p in self.target.parent.iterdir()], [("m.ova", "anterior")])


if __name__ == "__main__":
    unittest.main()
