"""Prueba real contra qemu:///session, con máquinas y pool desechables.

Solo corre con BOXEMU_QEMU_TESTS=1.
"""
import os
import random
import socket
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid as uuidlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from pathlib import Path

import libvirt

from boxemu import backend, disks, firmware, importer, media
from boxemu.importer import Cancelled
from boxemu.backend import SESSION, BackendError, Host, NewVM
from boxemu.domxml import Forward, Nic, SharedFolder
from tests.test_importer import MARKS, make_ova


@unittest.skipUnless(os.environ.get("BOXEMU_QEMU_TESTS"), "requiere BOXEMU_QEMU_TESTS=1")
class QemuTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tag = "boxemu-test-" + uuidlib.uuid4().hex[:6]
        self.saved = backend.SESSION_POOL, backend.SESSION_DIR
        backend.SESSION_POOL, backend.SESSION_DIR = self.tag, Path(self.tmp.name)
        self.host = Host(SESSION)

    def tearDown(self):
        for vm in self.host.list_vms():
            if vm.name.startswith(self.tag):
                if vm.active:
                    self.host.power_off(vm.uuid)
                self.host.delete(vm.uuid, with_disks=True)
        try:
            pool = self.host.conn.storagePoolLookupByName(self.tag)
            pool.destroy()
            pool.undefine()
        except backend.libvirt.libvirtError:
            pass
        backend.SESSION_POOL, backend.SESSION_DIR = self.saved
        self.tmp.cleanup()

    def files(self):
        return sorted(p.name for p in Path(self.tmp.name).iterdir())

    def new(self, os_id="linux", **kw):
        return self.host.create(NewVM(self.tag, os_id, 512, 1, 1, **kw))

    def test_own_disk(self):
        h, folder = self.host, Path(self.tmp.name) / "míos"
        folder.mkdir()
        mine = {}
        for fmt in ("qcow2", "raw", "vdi"):
            mine[fmt] = folder / f"disco, con espacio.{fmt}"
            subprocess.run(["qemu-img", "create", "-q", "-f", fmt, mine[fmt], "64M"], check=True)
        found = {fmt: disks.probe(path) for fmt, path in mine.items()}
        before = mine["vdi"].read_bytes()

        def spec(name, fmt, copy):
            return NewVM(self.tag + name, "linux", 256, 1, 0, own_disk=found[fmt], copy_disk=copy)
        direct = h.create(spec("a", "raw", False))
        disk = h.get(direct).config.disks[0]
        self.assertEqual((disk.source, disk.format), (str(mine["raw"]), "raw"))
        with self.assertRaisesRegex(BackendError, self.tag + "a"):  # dos máquinas dañarían el mismo disco
            h.create(spec("b", "raw", False))
        with self.assertRaises(BackendError):
            h.create(spec("b", "vdi", False))

        pool = Path(self.tmp.name)  # un disco del que depende otro
        shutil.copy(mine["qcow2"], pool / "base.qcow2")
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", pool / "base.qcow2", "-F", "qcow2",
                        pool / "hijo.qcow2"], check=True)
        found["base"] = disks.probe(pool / "base.qcow2")
        with self.assertRaisesRegex(BackendError, "derivan"):
            h.create(spec("b", "base", False))

        steps = []
        copied = h.create(spec("c", "vdi", True), steps.append, lambda: False)
        disk = h.get(copied).config.disks[0]
        self.assertEqual((Path(disk.source).parent, disk.format), (Path(self.tmp.name), "qcow2"))
        self.assertEqual(mine["vdi"].read_bytes(), before)
        files = self.files()
        with self.assertRaises(Cancelled):
            h.create(spec("d", "vdi", True), None, lambda: True)
        self.assertEqual(self.files(), files)

        h.start(direct)
        time.sleep(1)
        with self.assertRaisesRegex(importer.ApplianceError, "usando ese disco"):  # se encendió tras elegirlo
            h.create(spec("e", "raw", True))
        load = h.counters()[direct]
        self.assertGreater(load.cpu, 0)
        self.assertEqual((len(load.disk), load.net), (2, None))  # NAT de usuario y sin agente
        with self.assertRaisesRegex(importer.ApplianceError, "usando ese disco"):
            disks.probe(mine["raw"])
        h.power_off(direct)
        self.assertEqual(disks.probe(mine["raw"]).format, "raw")
        h.start(copied)
        time.sleep(1)
        with self.assertRaisesRegex(importer.ApplianceError, "usando ese disco"):
            disks.probe(h.get(copied).config.disks[0].source)
        h.power_off(copied)
        with self.assertRaises(backend.libvirt.libvirtError):  # lo que advierte el asistente
            h.take_snapshot(direct, "s", "")
        h.delete(direct, with_disks=True)
        self.assertTrue(mine["raw"].exists())  # está fuera de las carpetas de BoxEmu

    def test_dos(self):
        h, folder = self.host, Path(self.tmp.name)
        for name in ("a.img", "b.img"):
            (folder / name).write_bytes(bytes(1440 * 1024))
        u = h.create(NewVM(self.tag, "dos", 64, 1, 1, iso=str(folder / "a.img")))
        found = {d.device: (d.bus, d.source) for d in h.get(u).config.disks}
        self.assertEqual((found["cdrom"], found["floppy"]), (("ide", ""), ("fdc", str(folder / "a.img"))))
        self.assertEqual(found["disk"][0], "ide")
        cfg = h.editable_config(u)
        cfg.emulated = not cfg.emulated
        h.apply_config(u, cfg, [])
        cfg = h.editable_config(u)
        cfg.emulated = not cfg.emulated
        h.apply_config(u, cfg, [])
        with self.assertRaisesRegex(BackendError, "DOS"):
            h.set_shares(u, [SharedFolder("uno", self.tmp.name)])
        h.start(u)
        h.change_media(u, "fda", str(folder / "b.img"))
        self.assertIn(str(folder / "b.img"), [d.source for d in h.get(u).config.disks])
        h.change_media(u, "fda", "")
        h.take_snapshot(u, "s", "")
        h.power_off(u)
        self.assertTrue((folder / "a.img").exists())
        h.create(NewVM(self.tag + "l", "linux", 256, 1, 0, iso=str(folder / "a.img")))  # también en una placa moderna
        v = next(v for v in h.list_vms() if v.name == self.tag + "l")
        self.assertEqual(v.config.boot_order[0], "fd")
        h.start(v.uuid)

    def test_accel3d(self):
        h = self.host
        if h.accel3d_problem():
            self.skipTest(h.accel3d_problem())
        u = self.new()
        cfg = h.editable_config(u)
        cfg.accel3d = True
        h.apply_config(u, cfg, [])
        self.assertTrue(h.get(u).config.accel3d)
        h.start(u)
        for action in (partial(h.save_state, u), partial(h.take_snapshot, u, "s")):
            with self.assertRaisesRegex(BackendError, "3D"):
                action()
        h.power_off(u)
        h.take_snapshot(u, "s")
        self.assertEqual(len(h.snapshots(u)), 1)
        saved = h._dom(u).XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)
        for node, direct in ((str(min(Path("/dev/dri").glob("renderD*"))), True), ("/dev/dri/no-existe", False), ("", False)):
            with self.subTest(node):
                h.picture_node = lambda node=node: node
                h.start(u)  # con una gráfica que no sirve, arranca igual, como está guardada
                self.assertEqual(h.direct_picture(u), direct)
                self.assertEqual(h._dom(u).XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE), saved)
                with self.assertRaisesRegex(BackendError, "3D"):
                    h.save_state(u)
                h.power_off(u)
                self.assertTrue(h._dom(u).isPersistent())

    def test_export_and_import(self):
        h, target = self.host, Path(self.tmp.name) / "fuera" / "m.ova"
        target.parent.mkdir()
        u = h.create(NewVM(self.tag + "a", "linux", 512, 2, 1, efi=True))
        h.set_shares(u, [SharedFolder("uno", self.tmp.name)])
        notes = " ".join(h.export(u, target))
        self.assertTrue("UEFI" in notes and "carpetas compartidas" in notes and "TPM" not in notes, notes)
        vm = importer.read_appliance(target)
        vm.name = self.tag + "b"
        cfg = h.get(h.import_appliance(vm)).config
        self.assertEqual((cfg.memory, cfg.cpus, cfg.efi, cfg.os_id, len(cfg.nics)), (512, 2, True, "linux", 1))
        files = self.files()
        with self.assertRaises(Cancelled):
            h.export(u, target.with_name("n.ova"), None, lambda: True)
        self.assertEqual(([p.name for p in target.parent.iterdir()], self.files()), (["m.ova"], files))
        h.start(u)
        with self.assertRaisesRegex(BackendError, "Apaga"):
            h.export(u, target)
        h.power_off(u)

    def test_import_ova(self):
        folder = Path(self.tmp.name) / "origen"
        folder.mkdir()
        with socket.socket() as s:  # un puerto libre
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        make_ova(folder, port)
        before = (folder / "vm.ova").read_bytes()
        vm = replace(importer.read_appliance(folder / "vm.ova"), name=self.tag)
        steps = []
        u = self.host.import_appliance(vm, steps.append)
        self.assertEqual((folder / "vm.ova").read_bytes(), before)
        self.assertEqual((steps[-1], steps), (100, sorted(steps)))
        cfg = self.host.get(u).config
        disks = [d for d in cfg.disks if d.device == "disk"]
        raw = folder / "copia.raw"
        for disk, mark in zip(disks, MARKS, strict=True):
            subprocess.run(["qemu-img", "convert", "-O", "raw", disk.source, raw], check=True)
            self.assertEqual(raw.read_bytes()[2**20:2**20 + len(mark)], mark)
        self.assertEqual(cfg.nics[0].forwards[0].guest_port, 80)
        self.assertEqual(self.host.start(u), [])
        self.assertEqual(self.host.get(u).state, "running")
        with self.assertRaises(backend.BackendError):
            self.host.import_appliance(vm)  # nombre repetido

    def test_media(self):
        h, stem = self.host, self.tag + "-suelto"
        path = h.create_disk(stem, 1)
        self.addCleanup(h._delete_volumes, [path])
        find = lambda: next((m for m in media.collect([h])[0] if m.id == path), None)
        self.assertEqual((find().capacity, find().used_by), (2**30, ()))
        media.resize([h], find(), 2)
        self.assertEqual(find().capacity, 2 * 2**30)
        with self.assertRaisesRegex(BackendError, "agrandar"):
            media.resize([h], find(), 1)
        u = self.new()
        used = next(m for m in media.collect([h])[0] if self.tag in m.used_by)
        self.assertIn("lo usa", media.delete([h], [used])[0])
        h.start(u)  # encendida también se agranda
        media.resize([h], used, used.capacity // 2**30 + 1)
        self.assertGreater(h.disk_size(used.id), used.capacity)
        self.assertEqual(media.delete([h], [find()]), [])
        self.assertIsNone(find())

    def test_cancelled_import_leaves_nothing(self):
        folder = Path(self.tmp.name) / "origen"
        folder.mkdir()
        make_ova(folder)
        vm = replace(importer.read_appliance(folder / "vm.ova"), name=self.tag)
        calls = iter([False])
        with self.assertRaises(importer.Cancelled):
            self.host.import_appliance(vm, None, lambda: next(calls, True))
        self.assertEqual(self.files(), ["origen"])
        self.assertNotIn(self.tag, [v.name for v in self.host.list_vms()])

    def test_lifecycle(self):
        h, u = self.host, self.new()
        h.start(u)
        time.sleep(3)
        self.assertEqual(h.get(u).state, "running")
        self.assertGreater(len(h.screenshot(u)), 1000)
        iso = Path(self.tmp.name) / "x.iso"
        iso.write_bytes(b"\0" * 65536)
        h.change_media(u, "sda", str(iso))
        h.change_media(u, "sda", "")
        h.pause(u)
        self.assertEqual(h.get(u).state, "paused")
        h.start(u)
        h.save_state(u)
        self.assertEqual(h.get(u).state, "saved")
        h.start(u)
        self.assertEqual(h.get(u).state, "running")
        h.take_snapshot(u, "viva")
        h.power_off(u)
        h.restore_snapshot(u, "viva")
        self.assertEqual(h.get(u).state, "running")
        h.power_off(u)
        self.assertEqual(h.get(u).state, "off")

    def test_edit_clone_delete(self):
        h, u = self.host, self.new()
        cfg = h.editable_config(u)
        cfg.memory, cfg.cpus, cfg.name = 768, 2, self.tag + "-b"
        cfg.set_nics([*cfg.nics, Nic("user", "", "e1000e", "", False)])
        h.apply_config(u, cfg, [(1, "sata")])
        got = h.get(u)
        self.assertEqual((got.name, got.config.memory, got.config.cpus), (self.tag + "-b", 768, 2))
        self.assertEqual((len(got.config.disks), len(got.config.nics)), (3, 2))
        c = h.clone(u, self.tag + "-c")
        self.assertEqual(len(self.files()), 4)
        self.assertNotEqual(h.get(c).config.nics[0].mac, got.config.nics[0].mac)
        h.start(c)
        h.power_off(c)
        self.assertEqual(h.delete(c, with_disks=True), [])
        self.assertEqual(len(self.files()), 2)

    def test_clone_progress_and_cancel(self):
        h, u = self.host, self.new()
        before, seen = self.files(), []
        c = h.clone(u, self.tag + "-c", seen.append, lambda: False)
        self.assertEqual(seen[-1], 100)
        self.assertEqual(h.delete(c, with_disks=True), [])
        with self.assertRaises(Cancelled):
            h.clone(u, self.tag + "-d", None, lambda: True)
        self.assertEqual(self.files(), before)  # sin restos
        self.assertNotIn(self.tag + "-d", [v.name for v in h.list_vms()])

    def test_linked_clone(self):
        h, u, start = self.host, self.new(), self.files()
        disk = Path(h.get(u).config.disks[0].source)
        write = lambda path, mark: subprocess.run(["qemu-io", "-f", "qcow2", "-c", f"write -P {mark} 0 64k", path],
                                                  check=True, stdout=subprocess.DEVNULL)
        holds = lambda path, mark: "failed" not in subprocess.run(
            ["qemu-io", "-f", "qcow2", "-r", "-c", f"read -P {mark} 0 64k", path], text=True, capture_output=True).stdout
        write(disk, 1)
        a = h.linked_clone(u, self.tag + "-a")
        b = h.linked_clone(u, self.tag + "-b")  # sin cambios en la original comparten la misma base
        disk_a, disk_b = (Path(h.get(x).config.disks[0].source) for x in (a, b))
        bases = [f for f in Path(self.tmp.name).iterdir() if f.name.endswith(disks.BASE)]
        self.assertEqual(len(bases), 1)
        self.assertFalse(os.access(bases[0], os.W_OK))
        self.assertLess(disk_a.stat().st_size, 2**20)
        write(disk, 2)
        write(disk_a, 3)
        self.assertTrue(holds(disk, 2) and holds(disk_a, 3) and holds(disk_b, 1))  # cada una, lo suyo
        for x in (u, a, b):  # las tres a la vez
            h.start(x)
        time.sleep(1)
        self.assertEqual({h.get(x).state for x in (u, a, b)}, {backend.RUNNING})
        for x in (u, a, b):
            h.power_off(x)
        self.assertEqual(next(m for m in h.media() if m.id == str(bases[0])).used_by != (), True)
        full = h.clone(a, self.tag + "-f")  # la copia completa ya no depende de nadie
        disk_f = Path(h.get(full).config.disks[0].source)
        self.assertTrue(holds(disk_f, 3))
        self.assertNotIn("backing-filename", importer.qemu_img("info", "--output=json", str(disk_f)))
        h.delete(full, with_disks=True)
        self.assertEqual(h.delete(u, with_disks=True), [])  # borrar la original no afecta a los clones
        self.assertTrue(holds(disk_a, 3) and holds(disk_b, 1))
        h.delete(a, with_disks=True)
        self.assertTrue(bases[0].exists())
        h.delete(b, with_disks=True)
        self.assertEqual([f for f in self.files() if f not in start], [])  # la base se va con la última

    def test_linked_clone_chain_and_limits(self):
        h, u = self.host, self.new()
        disk = h.get(u).config.disks[0].source
        a = h.linked_clone(u, self.tag + "-a")
        subprocess.run(["qemu-io", "-f", "qcow2", "-c", "write -P 5 0 64k", disk], check=True, stdout=subprocess.DEVNULL)
        b = h.linked_clone(u, self.tag + "-b")  # ya cambió: hace falta otra base sobre la primera
        self.assertEqual(sum(f.endswith(disks.BASE) for f in map(str, self.files())), 2)
        for x in (a, u):
            h.delete(x, with_disks=True)
        self.assertEqual(sum(f.endswith(disks.BASE) for f in map(str, self.files())), 2)
        h.take_snapshot(b, "s")
        self.assertIn("instantáneas", h.linked_clone_problem(b))
        with self.assertRaises(BackendError):
            h.linked_clone(b, self.tag + "-c")
        h.delete(b, with_disks=True)
        self.assertEqual(sum(f.endswith(disks.BASE) for f in map(str, self.files())), 0)

    def test_port_forwarding(self):
        h, u = self.host, self.new()
        port = random.randrange(20000, 32000)  # fuera del rango efímero

        def rules(*forwards):
            cfg = h.editable_config(u)
            cfg.set_nics([replace(cfg.nics[0], forwards=forwards)])
            return h.apply_config(u, cfg)

        def is_open():
            with socket.socket() as s:
                return s.connect_ex(("127.0.0.1", port)) == 0
        rule = Forward("web", "tcp", "127.0.0.1", port, "", 80)
        self.assertEqual(rules(rule), [])
        self.assertEqual(h.start(u), [])
        self.assertTrue(is_open())
        self.assertEqual(h.sync_forwards(u), [])  # repetir no duplica ni falla
        self.assertEqual(rules(), [])
        self.assertEqual(rules(rule), [])
        h.sync_forwards(u, [(h.get(u).config.nics[0].mac, rule.endpoint)])
        others = [Host(SESSION) for _ in range(4)]  # varias ventanas de BoxEmu a la vez
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual([r for r in pool.map(lambda o: o.sync_forwards(u), others) if r], [])
        self.assertEqual(rules(), [])
        self.assertFalse(is_open())
        with socket.socket() as busy:
            busy.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            busy.bind(("127.0.0.1", port))
            busy.listen()
            self.assertEqual(len(rules(rule)), 1)
        mac = h.get(u).config.nics[0].mac
        h.set_link(u, mac, False)
        self.assertFalse(h.get(u).config.nics[0].connected)
        h.set_link(u, mac, True)
        self.assertTrue(h.get(u).config.nics[0].connected)

    def test_shared_folders(self):
        h, u = self.host, self.new()
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            a, b = SharedFolder("uno", one), SharedFolder("dos", two)
            h.set_shares(u, [a])
            h.start(u)
            self.assertEqual(h.set_shares(u, [a, b]), [])  # en caliente
            live = backend.DomainConfig(h._dom(u).XMLDesc())
            self.assertEqual(live.shares, [a, b])
            # El usuario 1000 del invitado debe ser quien ejecuta BoxEmu.
            maps = [Path(f"/proc/{pid}/uid_map").read_text().split() for pid in
                    subprocess.run(["pgrep", "-f", f"virtiofsd.*({one}|{two})"], text=True,
                                   capture_output=True).stdout.split()]
            self.assertIn(["1000", str(os.getuid()), "1"], maps)
            for blocked in (h.save_state, lambda x: h.take_snapshot(x, "s")):
                self.assertRaisesRegex(backend.BackendError, "carpetas compartidas", blocked, u)
            self.assertFalse(h.guest_tools(u).agent)
            h.power_off(u)
            h.take_snapshot(u, "apagada")
            self.assertRaises(backend.BackendError, h.set_shares, u, [SharedFolder("no", "/no/existe")])

    def test_backing_file_of_another_disk_is_kept(self):
        h, u = self.host, self.new()
        base = h.get(u).config.disks[0].source
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", base,
                        str(Path(self.tmp.name) / "hijo.qcow2")], check=True)
        self.assertEqual(h.removable_disks(u), [])
        h.delete(u, with_disks=True)
        self.assertTrue(Path(base).exists())

    def test_stale_volume_does_not_block_deletion(self):
        h, u = self.host, self.new()
        with tempfile.TemporaryDirectory() as other:
            name = self.tag + "-otro"
            pool = h.conn.storagePoolDefineXML(
                f"<pool type='dir'><name>{name}</name><target><path>{other}</path></target></pool>")
            pool.create()
            try:
                Path(h.create_disk("fantasma", 1, name)).unlink()
                self.assertEqual(h.delete(u, with_disks=True), [])
            finally:
                pool.destroy()
                pool.undefine()

    def test_snapshots_bios(self):
        self._snapshots(self.new())

    def test_snapshots_uefi(self):
        self._snapshots(self.new(efi=True))

    def test_snapshots_keep_uefi_boot(self):
        h, u = self.host, self.new(efi=True)
        h.take_snapshot(u, "sin estrenar")
        h.start(u)
        h.power_off(u)
        nvram = h._nvram(h._dom(u))
        first = nvram.read_bytes()
        h.take_snapshot(u, "buena")
        self.assertEqual([s.boot for s in h.snapshots(u)], [True, True])
        nvram.write_bytes(b"arranque roto")
        h.restore_snapshot(u, "buena")
        self.assertEqual(nvram.read_bytes(), first)
        h.start(u)  # libvirt la acepta de vuelta
        h.power_off(u)
        h.delete_snapshot(u, "buena")
        h.restore_snapshot(u, "sin estrenar")
        self.assertFalse(nvram.exists())
        h.start(u)
        h.power_off(u)
        folder = firmware.folder(u)
        self.assertEqual(len(list(folder.iterdir())), 1)
        h.delete(u, with_disks=True)
        self.assertFalse(folder.exists())

    def _snapshots(self, u):
        h = self.host
        h.take_snapshot(u, "uno", "primera")
        h.take_snapshot(u, "dos")
        self.assertEqual([(s.name, s.parent) for s in h.snapshots(u)], [("uno", ""), ("dos", "uno")])
        h.restore_snapshot(u, "uno")
        self.assertTrue(h.snapshots(u)[0].current)
        h.start(u)
        h.power_off(u)
        h.delete_snapshot(u, "dos")
        h.delete_snapshot(u, "uno")
        self.assertEqual(h.snapshots(u), [])
        self.assertEqual(h.delete(u, with_disks=True), [])
        self.assertEqual(self.files(), [])

    def test_every_offered_guest_starts(self):
        """KVM, emulación pura y cada arquitectura instalada en el anfitrión."""
        for arch, virt in self.host.guests():
            with self.subTest(arch=arch, virt=virt):
                u = self.new(arch=arch, virt=virt)
                self.host.start(u)
                self.assertEqual(self.host.get(u).state, "running")
                self.host.power_off(u)
                self.host.delete(u, with_disks=True)

    def test_windows11_boots(self):
        u = self.new("win11", efi=True)
        self.host.start(u)
        self.assertEqual(self.host.get(u).state, "running")


if __name__ == "__main__":
    unittest.main()
