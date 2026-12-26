import base64
import unittest
import xml.etree.ElementTree as ET

from dataclasses import replace

from boxemu.advice import review
from boxemu.domxml import PRESETS, DomainConfig, Forward, Nic, SharedFolder, guess_os, new_domain, suggest_share_name, windows_id


class DomXmlTest(unittest.TestCase):
    def test_monitors(self):
        for video, cards in (("virtio", [("virtio", "3")]), ("qxl", [("qxl", "1")] * 3), ("vga", [("vga", None)])):
            with self.subTest(video):
                cfg = self.make()
                self.assertEqual(cfg.monitors, 1)
                cfg.video = video
                cfg.monitors = 3
                shown = [(m.get("type"), m.get("heads")) for m in cfg.root.findall("devices/video/model")]
                self.assertEqual((shown, cfg.monitors), (cards, 1 if video == "vga" else 3))
                cfg.monitors = 1
                self.assertEqual((len(cfg.root.findall("devices/video")), cfg.monitors), (1, 1))

    def make(self, os_id="linux", **kw):
        return new_domain("vm", os_id, 2048, 2, **kw)

    def test_roundtrip(self):
        for os_id in PRESETS:
            cfg = DomainConfig(self.make(os_id).to_xml())
            self.assertEqual((cfg.name, cfg.os_id, cfg.memory, cfg.cpus), ("vm", os_id, 2048, 2))
            self.assertEqual(cfg.efi, PRESETS[os_id].efi)
            self.assertEqual(cfg.tpm, PRESETS[os_id].secure)

    def test_targets_do_not_collide(self):
        cfg = self.make()
        self.assertEqual([cfg.add_disk("/a", "virtio"), cfg.add_disk("/b", "virtio"),
                          cfg.add_disk("", "sata", "cdrom")], ["vda", "vdb", "sda"])

    def test_media(self):
        cfg = self.make()
        t = cfg.add_disk("", "sata", "cdrom")
        cfg.set_media(t, "/x.iso")
        self.assertEqual(cfg.disks[0].source, "/x.iso")
        cfg.set_media(t, "")
        self.assertEqual(cfg.disks[0].source, "")

    def test_scsi_controller(self):
        models = lambda cfg: [c.get("model") for c in cfg.devices.findall("controller") if c.get("type") == "scsi"]
        cfg = new_domain("v", "linux", 1024, 1)
        cfg.add_disk("/a.qcow2", "virtio")
        self.assertEqual(models(cfg), [])
        cfg.add_disk("/b.qcow2", "scsi")
        cfg.add_disk("/c.qcow2", "scsi")
        self.assertEqual(models(cfg), ["virtio-scsi"])
        cfg = new_domain("v", "linux", 1024, 1)
        cfg.set_bus(cfg.add_disk("/a.qcow2", "virtio"), "scsi")
        self.assertEqual(models(cfg), ["virtio-scsi"])
        cfg.root.find("os/type").set("machine", "pc-i440fx-9.0")
        cfg.devices.remove(next(c for c in cfg.devices.findall("controller") if c.get("type") == "scsi"))
        cfg.add_disk("/d.qcow2", "scsi")
        self.assertEqual(models(cfg), [])  # el de LSI, que los antiguos sí conocen

    def test_unknown_xml_survives_edit(self):
        xml = """<domain type='kvm' xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'>
          <name>x</name><memory unit='GiB'>2</memory><vcpu current='1'>4</vcpu>
          <cpu><topology sockets='1' cores='4' threads='1'/></cpu>
          <devices><hostdev mode='subsystem'/>
          <interface type='network'><source network='n'/><filterref filter='f'/></interface></devices>
          <qemu:commandline><qemu:arg value='-foo'/></qemu:commandline></domain>"""
        cfg = DomainConfig(xml)
        self.assertEqual(cfg.memory, 2048)
        cfg.cpus = 6
        cfg.set_nics([replace(cfg.nics[0], source="otra", model="virtio", connected=False)])
        out = cfg.to_xml()
        for keep in ("hostdev", "qemu:arg", "-foo", "filterref"):
            self.assertIn(keep, out)
        self.assertNotIn("topology", out)
        self.assertEqual(cfg.nics[0].source, "otra")
        self.assertFalse(cfg.nics[0].connected)

    def test_removing_a_nic_does_not_mix_settings(self):
        cfg = DomainConfig("""<domain type='kvm'><name>x</name><devices>
          <interface type='network'><mac address='a'/><source network='A'/><filterref filter='fa'/></interface>
          <interface type='direct'><mac address='b'/><source dev='eth0' mode='bridge'/></interface>
          </devices></domain>""")
        cfg.set_nics([replace(cfg.nics[1], model="e1000e")])
        only, = cfg.root.findall("devices/interface")
        self.assertIsNone(only.find("filterref"))
        self.assertEqual(only.find("source").attrib, {"dev": "eth0", "mode": "bridge"})
        self.assertEqual((cfg.nics[0].mac, cfg.nics[0].model), ("b", "e1000e"))

    def test_forwards(self):
        cfg, ssh = self.make(), Forward("ssh", "tcp", "127.0.0.1", 2222, "", 22)
        self.assertEqual(ssh.rule, "tcp:127.0.0.1:2222-:22")
        cfg.set_nics([replace(cfg.nics[0], forwards=(ssh,))])
        cfg.os_id = "bsd"  # cambiar el sistema no debe perder las reglas
        again = DomainConfig(cfg.to_xml())
        self.assertEqual(again.nics[0].forwards, (ssh,))
        self.assertEqual(again.make_clone("c", {}).nics[0].forwards, ())
        for bad in (("ssh", "tcp", "1.2.3.4 -x", 1, "", 1), ("s", "tcp", "", 0, "", 1), ("s", "x", "", 1, "", 1)):
            self.assertRaises(ValueError, Forward, *bad)

    def test_automount(self):
        cfg = self.make()
        cfg.set_shares([SharedFolder("uno", "/a"), SharedFolder("dos", "/b", False), SharedFolder("..", "/c")])
        again = DomainConfig(cfg.to_xml())
        self.assertEqual([s.auto for s in again.shares], [True, False, False])
        entry = again.root.findtext("sysinfo/oemStrings/entry")
        self.assertEqual(base64.b64decode(entry.split("=", 1)[1]).decode(),
                         "# BoxEmu\nuno /mnt/uno virtiofs nofail,x-gvfs-show 0 0\n")
        self.assertEqual(again.root.find("os/smbios").get("mode"), "sysinfo")
        again.set_shares([replace(s, auto=s.name == "dos") for s in again.shares])  # solo cambia la casilla
        self.assertEqual([s.name for s in DomainConfig(again.to_xml()).shares if s.auto], ["dos"])
        again.set_shares([])
        self.assertNotIn("fstab", again.to_xml())
        cfg.os_id = "win11"
        cfg.set_shares(cfg.shares)
        self.assertNotIn("fstab", cfg.to_xml())

    def test_automount_keeps_what_is_not_ours(self):
        own = "io.systemd.credential:fstab.extra=x /x tmpfs"
        cfg = self.make()
        info = ET.SubElement(cfg.root, "sysinfo", type="smbios")
        ET.SubElement(ET.SubElement(info, "oemStrings"), "entry").text = own
        ET.SubElement(cfg.root.find("os"), "smbios", mode="sysinfo")
        cfg.set_shares([SharedFolder("uno", "/a")])
        cfg.set_shares([])
        self.assertEqual([e.text for e in cfg.root.iter("entry")], [own])
        cfg.root.find("os/smbios").set("mode", "host")  # imita al equipo: no caben datos propios
        cfg.set_shares([SharedFolder("uno", "/a")])
        self.assertFalse(cfg.shares[0].auto)

    def test_shares(self):
        cfg, docs = self.make(), SharedFolder("docs", "/home/x/docs")
        cfg.set_shares([docs], [(0, 100000, 1000), (1000, 1000, 1)])
        again = DomainConfig(cfg.to_xml())
        self.assertEqual(again.shares, [docs])
        self.assertTrue(again.shared_memory)
        self.assertEqual(len(again.root.findall("devices/filesystem/idmap/uid")), 2)
        again.set_shares([])
        self.assertEqual(again.shares, [])
        for bad in (("con espacio", "/x"), ("", "/x"), ("a", "relativa"), ("a;b", "/x")):
            self.assertRaises(ValueError, SharedFolder, *bad)
        self.assertEqual(suggest_share_name("/home/x/Música y más/"), "Musica-y-mas")

    def test_dos(self):
        cfg = self.make("dos", efi=True)  # DOS solo arranca con BIOS
        self.assertEqual((cfg.machine, cfg.efi, cfg.sound, cfg.nics[0].model, cfg.usb_slots),
                         ("pc", False, "sb16", "pcnet", 0))
        self.assertNotIn("virtio", cfg.to_xml())
        before = cfg.to_xml()
        self.assertEqual(cfg.root.find("clock/timer").attrib, {"name": "pit", "tickpolicy": "discard"})
        cfg.emulated = True
        self.assertEqual((cfg.root.get("type"), cfg.root.find("cpu"), cfg.root.find("clock/timer")), ("qemu", None, None))
        self.assertEqual(review(cfg), [])
        self.assertIsNone(self.make("dos", virt="qemu").root.find("clock/timer"))  # solo es de KVM
        cfg.emulated = False
        parts = lambda text: sorted(ET.tostring(el).strip() for el in ET.fromstring(text))
        self.assertEqual(parts(cfg.to_xml()), parts(before))
        models = lambda: [el.get("model") for el in cfg.root.findall("devices/sound")]
        self.assertEqual(models(), ["sb16", "pcspk"])
        cfg.sound = "ac97"
        self.assertEqual(models(), ["ac97"])
        cfg.sound = "sb16"
        self.assertEqual((models(), cfg.sound), (["sb16", "pcspk"], "sb16"))
        target = cfg.add_disk("/a.img", "fdc", "floppy")
        self.assertEqual((target, cfg.disks[0].format, cfg.disks[0].removable), ("fda", "raw", True))
        cfg.set_media(target, "/b.img")
        self.assertEqual(cfg.disks[0].source, "/b.img")
        self.assertRaises(ValueError, self.make, "dos", arch="aarch64")
        for text, found in (("FD14LIVE.iso", "dos"), ("FD13-LiveCD.iso", "dos"), ("MS-DOS 6.22", "dos"), ("DOS", "dos"),
                            ("windows 11", "win11"), ("servidor dos ubuntu", "linux"), ("los dos", None)):
            self.assertEqual(guess_os(text), found, text)

    def test_old_windows(self):
        for os_id, sound, nic in (("win7", "ich9", "e1000"), ("winxp", "ac97", "rtl8139")):
            with self.subTest(os_id):
                cfg, p = self.make(os_id, efi=True), PRESETS[os_id]
                self.assertEqual((cfg.machine, cfg.efi, p.bus, p.cd_bus, cfg.sound, cfg.nics[0].model, cfg.usb_slots),
                                 ("pc", False, "ide", "ide", sound, nic, 3))  # con SATA, Windows 7 se cuelga al instalar
                usb = [el.get("model") for el in cfg.root.findall("devices/controller[@type='usb']")]
                self.assertEqual(usb, ["ich9-ehci1", "ich9-uhci1", "ich9-uhci2", "ich9-uhci3"])
                self.assertEqual((cfg.shared_memory, cfg.root.find("devices/rng")), (False, None))
                self.assertEqual(cfg.root.find("devices/memballoon").get("model"), "none")
                self.assertIsNotNone(cfg.root.find("features/hyperv"))
                self.assertRaises(ValueError, self.make, os_id, arch="aarch64")
        cfg = self.make("win9x", efi=True)
        self.assertEqual((cfg.machine, cfg.efi, cfg.sound, cfg.video, cfg.usb_slots), ("pc", False, "sb16", "cirrus", 0))
        self.assertIsNone(cfg.root.find("features/acpi"))
        self.assertEqual([page for page, _ in review(cfg)], ["system"])  # 2 GB no le sirven
        cfg.memory = 256
        self.assertEqual(review(cfg), [])

    def test_windows_names(self):
        for text, found in (("en_winxp_sp3.iso", "winxp"), ("Windows 2000", "winxp"), ("WindowsXP_64", "winxp"),
                            ("Win98SE.iso", "win9x"), ("Windows ME.iso", "win9x"), ("win95", "win9x"), ("Win7_Pro", "win7"),
                            ("windows_vista", "win7"), ("Windows Server 2008 R2", "win7"), ("Windows Server 2022", "win10"),
                            ("Windows 8.1", "win10"), ("Windows 10", "win10"), ("Win11_24H2.iso", "win11"),
                            ("windows", "win10"), ("Windows menu", "win10"), ("darwin7", None), ("twin 7", None)):
            self.assertEqual(guess_os(text), found, text)
        for text, found in (("winNetStandard", "winxp"), ("longhorn-64", "win7"), ("2k8r2", "win7"), ("2k12", "win10"),
                            ("2k", "winxp"), ("2k3", "winxp"), ("me", "win9x"), ("11", "win11"), ("8.1", "win10")):
            self.assertEqual(windows_id(text), found, text)
        cfg = self.make("winxp")
        cfg.root.remove(cfg.root.find("metadata"))
        cfg.osinfo_id = "http://microsoft.com/win/xp"
        self.assertEqual(cfg.os_id, "winxp")

    def test_accel3d(self):
        cfg = self.make()
        before = cfg.to_xml()
        cfg.accel3d = True
        cfg.accel3d = True
        cfg = DomainConfig(cfg.to_xml())
        self.assertEqual((cfg.accel3d, cfg.graphics, len(cfg.root.findall("devices/graphics"))), (True, "spice", 2))
        cfg.monitors = 2
        self.assertTrue(cfg.accel3d)
        cfg.monitors = 1
        cfg.accel3d = False
        self.assertEqual((cfg.accel3d, cfg.root.findall("devices/graphics[@type='egl-headless']")), (False, []))
        self.assertEqual(DomainConfig(before).graphics, cfg.graphics)
        cfg.accel3d = True
        cfg.video = "qxl"  # es de la tarjeta virtio
        self.assertEqual((cfg.accel3d, len(cfg.root.findall("devices/graphics"))), (False, 1))
        cfg.accel3d = True
        self.assertFalse(cfg.accel3d)

    def test_picture_without_copies(self):
        cfg = self.make()
        self.assertFalse(cfg.show_directly("/dev/dri/renderD128"))  # sin 3D no hay nada que ganar
        cfg.accel3d = True
        saved = cfg.to_xml()
        self.assertTrue(cfg.show_directly("/dev/dri/renderD129"))
        cfg = DomainConfig(cfg.to_xml())
        self.assertEqual((cfg.accel3d, cfg.direct_picture, cfg.graphics, len(cfg.root.findall("devices/graphics")),
                          cfg.root.find("devices/graphics/gl").get("rendernode")), (True, True, "spice", 1, "/dev/dri/renderD129"))
        for old, new in (('<listen type="none"', '<listen type="address"'), ('type="spice"', 'type="spice" autoport="yes"')):
            cfg = DomainConfig(saved.replace(old, new))  # se ve desde otros equipos: se queda como está
            before = cfg.to_xml()
            self.assertFalse(cfg.show_directly("/dev/dri/renderD128"))
            self.assertEqual(cfg.to_xml(), before)

    def test_group(self):
        cfg = self.make()
        self.assertEqual(cfg.group, "")
        ns = "https://boxemu.invalid/xmlns/domain/1.0"
        old = cfg.to_xml().replace("</metadata>", f'<b:vm xmlns:b="{ns}"><b:group>Trabajo &amp; casa</b:group></b:vm></metadata>')
        self.assertEqual(DomainConfig(old).group, "Trabajo & casa")  # lo puso una versión anterior

    def test_clone(self):
        cfg = self.make()
        cfg.add_disk("/a.qcow2")
        cfg.set_nics([Nic("user", "", "virtio", "52:54:00:00:00:01", True)])
        clone = cfg.make_clone("c", {"/a.qcow2": "/b.qcow2"})
        self.assertEqual((clone.name, clone.disks[0].source, clone.nics[0].mac), ("c", "/b.qcow2", ""))
        self.assertEqual(cfg.disks[0].source, "/a.qcow2")

    def test_nvram_in_qcow2(self):
        cfg = new_domain("u", "win11", 2048, 2)
        self.assertEqual((cfg.nvram_format, cfg.nvram_template()), ("", ""))  # libvirt aún no eligió
        os_el = cfg.root.find("os")
        loader = ET.SubElement(os_el, "loader", readonly="yes", secure="yes", type="pflash")
        loader.text = "/usr/share/OVMF/CODE.fd"
        ET.SubElement(os_el, "nvram", template="/usr/share/OVMF/VARS.fd", templateFormat="raw", format="raw")
        self.assertEqual(cfg.nvram_template(), "/usr/share/OVMF/VARS.fd")
        cfg.use_nvram("/n/u.qcow2")
        self.assertEqual((cfg.nvram_format, cfg.efi, cfg.root.findtext("os/nvram")), ("qcow2", True, "/n/u.qcow2"))
        self.assertIsNone(os_el.get("firmware"))
        self.assertEqual(loader.get("secure"), "yes")
        self.assertEqual(cfg.nvram_template(), "")
        clone = cfg.make_clone("c", {})
        self.assertIsNone(clone.root.find("os/nvram"))  # no comparte el archivo con la original
        cfg.use_nvram("/n/u.qcow2", "/t/p.qcow2")
        self.assertEqual((cfg.nvram_format, cfg.nvram_template()), ("qcow2", ""))  # la plantilla ya no es raw
        self.assertEqual(cfg.root.find("os/nvram").get("templateFormat"), "qcow2")


if __name__ == "__main__":
    unittest.main()
