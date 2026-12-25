"""Importación de VirtualBox y VMware con archivos generados aquí."""
import io
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from boxemu import importer
from boxemu.importer import ApplianceError, read_appliance

MARKS = (b"DISCO-UNO", b"DISCO-DOS")
HARDWARE = """<Hardware><Memory RAMSize="1536"/><Firmware type="EFI"/><CPU count="2"/><Network>
<Adapter slot="0" enabled="true" MACAddress="0800271A2B3C" type="82540EM"><NAT>
<Forwarding name="web" proto="1" hostip="127.0.0.1" hostport="{port}" guestport="80"/>
<Forwarding name="mala" proto="1" hostport="0" guestport="80"/></NAT></Adapter>
<Adapter slot="1" enabled="true" MACAddress="08002750FAE5" type="virtio" cable="false"><HostOnlyInterface/></Adapter>
<Adapter slot="2" enabled="false" type="82540EM"><NAT/></Adapter></Network>{storage}</Hardware>"""
STORAGE = """<StorageControllers><StorageController name="SATA" type="AHCI">
<AttachedDevice type="HardDisk" port="0"><Image uuid="{A1}"/></AttachedDevice>
<AttachedDevice type="DVD" port="1"/></StorageController></StorageControllers>"""
VBOX = """<VirtualBox xmlns="http://www.virtualbox.org/"><Machine name="Vieja" OSType="Ubuntu_64">
<Description>Notas &amp; más</Description><MediaRegistry><HardDisks>{disks}</HardDisks></MediaRegistry>
{hardware}</Machine></VirtualBox>"""
OVF = """<Envelope xmlns="http://schemas.dmtf.org/ovf/envelope/1" xmlns:ovf="http://schemas.dmtf.org/ovf/envelope/1"
 xmlns:rasd="urn:rasd" xmlns:vbox="urn:vbox"><References>
<File ovf:id="f1" ovf:href="uno.vmdk"/><File ovf:id="f2" ovf:href="{second}"/></References>
<DiskSection><Disk ovf:diskId="d1" ovf:fileRef="f1"/><Disk ovf:diskId="d2" ovf:fileRef="f2"/></DiskSection>
<VirtualSystem ovf:id="Vieja"><OperatingSystemSection ovf:id="94"><Description>Ubuntu_64</Description>
</OperatingSystemSection><VirtualHardwareSection>
<Item><rasd:InstanceID>1</rasd:InstanceID><rasd:ResourceType>3</rasd:ResourceType><rasd:VirtualQuantity>2</rasd:VirtualQuantity></Item>
<Item><rasd:AllocationUnits>{units}</rasd:AllocationUnits><rasd:InstanceID>2</rasd:InstanceID><rasd:ResourceType>4</rasd:ResourceType><rasd:VirtualQuantity>{memory}</rasd:VirtualQuantity></Item>
<Item><rasd:InstanceID>3</rasd:InstanceID><rasd:ResourceType>6</rasd:ResourceType></Item>
<Item><rasd:HostResource>ovf:/disk/d1</rasd:HostResource><rasd:InstanceID>5</rasd:InstanceID><rasd:Parent>3</rasd:Parent><rasd:ResourceType>17</rasd:ResourceType></Item>
<Item><rasd:HostResource>/disk/d2</rasd:HostResource><rasd:InstanceID>6</rasd:InstanceID><rasd:Parent>3</rasd:Parent><rasd:ResourceType>17</rasd:ResourceType></Item>
<Item><rasd:Connection>bridged</rasd:Connection><rasd:InstanceID>7</rasd:InstanceID><rasd:ResourceSubType>VmxNet3</rasd:ResourceSubType><rasd:ResourceType>10</rasd:ResourceType></Item>
</VirtualHardwareSection>{machine}</VirtualSystem></Envelope>"""
VMX = '''.encoding = "UTF-8"
displayName = "Oficina ñ"
guestOS = "windows9-64"
memsize = "3072"
numvcpus = "4"
firmware = "efi"
annotation = "uno|0Ados"
scsi0.present = "TRUE"
scsi0:0.present = "TRUE"
scsi0:0.fileName = "Disco uno.vmdk"
sata0:1.present = "TRUE"
sata0:1.fileName = "instalar.iso"
sata0:1.deviceType = "cdrom-image"
ide0:0.present = "FALSE"
ide0:0.fileName = "nada.vmdk"
ethernet0.present = "TRUE"
ethernet0.virtualDev = "e1000e"
ethernet0.connectionType = "nat"
ethernet0.generatedAddress = "00:0C:29:AA:BB:CC"
'''


def make_ova(folder, port=18080, memory=512):
    """Un .ova como los de VirtualBox: dos discos comprimidos dentro de un tar."""
    machine = ("<vbox:Machine>" + HARDWARE.format(port=port, storage="") + "</vbox:Machine>")
    text = OVF.format(second="dos.vmdk", units="MegaBytes", memory=memory, machine=machine).encode()
    with tarfile.open(folder / "vm.ova", "w") as tar:
        info = tarfile.TarInfo("vm.ovf")
        info.size = len(text)
        tar.addfile(info, io.BytesIO(text))
        for name, mark in zip(("uno", "dos"), MARKS):
            raw = folder / f"{name}.raw"
            raw.write_bytes(bytes(2**20) + mark + bytes(7 * 2**20 - len(mark)))
            subprocess.run(["qemu-img", "convert", "-f", "raw", "-O", "vmdk", "-o",
                            "subformat=streamOptimized", raw, folder / f"{name}.vmdk"], check=True)
            tar.add(folder / f"{name}.vmdk", f"{name}.vmdk")


class FolderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve() / "vm"
        self.dir.mkdir()

    def write(self, name, text="x"):
        (self.dir / name).write_text(text)
        return self.dir / name

    def fails(self, path, words):
        with self.assertRaises(ApplianceError) as caught:
            read_appliance(path)
        self.assertIn(words, str(caught.exception))


class ImporterTest(FolderTest):
    def vbox(self, disks='<HardDisk uuid="{a1}" location="uno.vdi" format="VDI"/>'):
        hardware = HARDWARE.format(port=8080, storage=STORAGE)
        return self.write("v.vbox", VBOX.format(disks=disks, hardware=hardware))

    def test_vbox(self):
        self.write("uno.vdi")
        vm = read_appliance(self.vbox())
        self.assertEqual((vm.name, vm.os_id, vm.memory, vm.cpus, vm.efi, vm.description),
                         ("Vieja", "linux", 1536, 2, True, "Notas & más"))
        self.assertEqual([d.path for d in vm.disks], [self.dir / "uno.vdi"])
        self.assertEqual([(n.model, n.mac, n.connected) for n in vm.nics],
                         [("e1000", "08:00:27:1a:2b:3c", True), ("virtio", "08:00:27:50:fa:e5", False)])
        self.assertEqual([f.rule for f in vm.nics[0].forwards], ["tcp:127.0.0.1:8080-:80"])
        notes = " ".join(vm.notes)
        self.assertIn("«mala»", notes)
        self.assertIn("pasan a NAT", notes)
        self.assertEqual([n.mac for n in importer.without_macs(vm).nics], ["", ""])

    def test_vbox_with_snapshots_is_refused(self):
        self.write("uno.vdi")
        self.fails(self.vbox('<HardDisk uuid="{b2}" location="uno.vdi"><HardDisk uuid="{a1}" '
                             'location="Snapshots/x.vdi"/></HardDisk>'), "instantáneas")

    def test_vbox_missing_disk_and_encryption(self):
        self.fails(self.vbox(), "Falta el disco")
        self.write("uno.vdi")
        self.fails(self.vbox('<HardDisk uuid="{a1}" location="uno.vdi"><Property name="CRYPT/KeyId"/>'
                             '</HardDisk>'), "cifrado")
        self.fails(self.write("c.vbox", "<VirtualBox><MachineEncrypted/></VirtualBox>"), "cifrada")

    def test_vmware_ovf(self):
        self.write("uno.vmdk"), self.write("dos.vmdk")
        vm = read_appliance(self.write("v.ovf", OVF.format(
            second="dos.vmdk", units="byte * 2^30", memory=4, machine="")))
        self.assertEqual((vm.memory, vm.cpus, len(vm.disks), vm.nics[0].model), (4096, 2, 2, "vmxnet3"))
        self.assertIn("pasan a NAT", " ".join(vm.notes))

    def test_ovf_cannot_leave_its_folder(self):
        self.write("uno.vmdk")
        (self.dir.parent / "ajeno.vmdk").write_text("x")
        self.fails(self.write("v.ovf", OVF.format(second="../ajeno.vmdk", units="MB", memory=1, machine="")),
                   "fuera de la carpeta")

    def test_vmx(self):
        self.write("Disco uno.vmdk")
        path = self.write("v.vmx", VMX)
        vm = read_appliance(path)
        self.assertEqual((vm.name, vm.os_id, vm.memory, vm.cpus, vm.efi, vm.description),
                         ("Oficina ñ", "win10", 3072, 4, True, "uno\ndos"))
        self.assertEqual([d.name for d in vm.disks], ["Disco uno.vmdk"])
        self.assertEqual((vm.nics[0].model, vm.nics[0].mac), ("e1000e", "00:0c:29:aa:bb:cc"))
        self.assertIn("SATA", " ".join(vm.notes))
        (self.dir / "v.vmx.lck").mkdir()
        self.fails(path, "abierta")

    def test_old_windows_goes_to_ide(self):
        self.write("Disco uno.vmdk")
        for guest, os_id, moved in (("winxppro", "winxp", "IDE"), ("windows7-64", "win7", "IDE"), ("windows9-64", "win10", "SATA")):
            text = re.sub(r'(guestOS\s*=\s*)"[^"]*"', rf'\1"{guest}"', VMX, flags=re.I)
            vm = read_appliance(self.write("v.vmx", text))
            self.assertEqual(vm.os_id, os_id)
            self.assertIn(f"pasa de otro controlador a {moved}", " ".join(vm.notes))

    def test_windows_7_stays_on_sata(self):
        vm = importer.Appliance("x", "win7", sata=True)
        self.assertEqual((vm.bus, importer.replace(vm, sata=False).bus, importer.replace(vm, os_id="winxp").bus,
                          importer.replace(vm, os_id="win10").bus), ("sata", "ide", "ide", "sata"))

    def test_damaged_files(self):
        for name in ("a.ova", "a.ovf", "a.vbox"):
            self.fails(self.write(name, "basura"), "dañado")
        self.fails(self.write("a.txt"), "Elige")
        self.fails(self.write("e.vmx", 'encryption.keySafe = "x"'), "cifrada")

    def test_reading_does_not_depend_on_the_language(self):
        make_ova(self.dir)
        with patch.object(importer, "tr", lambda text, **_: "traducido"):
            self.assertTrue(read_appliance(self.dir / "vm.ova").efi)

    def test_guest_systems(self):
        for text, os_id in (("Windows11_64", "win11"), ("windows11-64", "win11"), ("winNetStandard", "winxp"),
                            ("rhel9-64", "linux"), ("other5xlinux-64", "linux"), ("FreeBSD_64", "bsd"),
                            ("darwin20-64", "other"), ("ArchLinux_64", "linux"),
                            ("Windows7_64", "win7"), ("winXPPro", "winxp"), ("Windows98", "win9x"), ("windows9-64", "win10")):
            self.assertEqual(importer._os_id(text), os_id, text)


@unittest.skipUnless(shutil.which("qemu-img"), "requiere qemu-img")
class DiskTest(FolderTest):
    def qemu_img(self, *args):
        subprocess.run(["qemu-img", *args], check=True, stdout=subprocess.DEVNULL, cwd=self.dir)

    def test_ova_disks_are_converted_in_place(self):
        make_ova(self.dir)
        vm = read_appliance(self.dir / "vm.ova")
        for disk, mark in zip(vm.disks, MARKS, strict=True):
            self.assertGreater(importer.check_disk(disk), 0)
            target = self.dir / f"{mark.decode()}.qcow2"
            importer.convert_disk(disk, target)
            self.qemu_img("convert", "-O", "raw", target, "r.raw")
            self.assertEqual((self.dir / "r.raw").read_bytes()[2**20:][:len(mark)], mark)
            with self.assertRaises(FileExistsError):
                importer.convert_disk(disk, target)
            self.assertTrue(target.exists())

    def test_vmware_snapshot_chain(self):
        (self.dir / "b.raw").write_bytes(MARKS[0] + bytes(2**20 - len(MARKS[0])))
        self.qemu_img("convert", "-f", "raw", "-O", "vmdk", "-o", "subformat=monolithicFlat", "b.raw", "b.vmdk")
        self.qemu_img("create", "-f", "vmdk", "-b", "b.vmdk", "-F", "vmdk", "b-000001.vmdk")
        disk = importer._disk(self.dir / "b-000001.vmdk")
        importer.check_disk(disk)
        importer.convert_disk(disk, self.dir / "c.qcow2")
        self.qemu_img("convert", "-O", "raw", "c.qcow2", "c.raw")
        self.assertTrue((self.dir / "c.raw").read_bytes().startswith(MARKS[0]))

    def test_disk_cannot_read_other_files(self):
        secret = self.dir.parent / "secreto"
        secret.write_bytes(b"s" * 65536)
        for target in (secret, "../secreto"):
            path = self.write("malo.vmdk", '# Disk DescriptorFile\nversion=1\nCID=1\nparentCID=ffffffff\n'
                              f'createType="monolithicFlat"\nRW 128 FLAT "{target}" 0\n')
            with self.assertRaises(ApplianceError) as caught:
                importer.check_disk(importer._disk(path))
            self.assertIn("fuera de su carpeta", str(caught.exception))
        inside = importer.SourceDisk(path, "vmdk", "malo.vmdk", 0, path.stat().st_size)
        with self.assertRaises(ApplianceError):
            importer.check_disk(inside)


if __name__ == "__main__":
    unittest.main()
