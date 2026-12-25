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
from types import SimpleNamespace
from unittest import mock

import libvirt

from boxemu import autosnap, backend, disks, firmware, importer, media
from boxemu.importer import Cancelled
from boxemu.backend import SESSION, BackendError, Host, NewVM
from boxemu.domxml import PRESETS, Forward, Nic, SharedFolder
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

    def test_old_windows(self):
        """Arrancan y se les puede cambiar el disco; que el sistema se instale se prueba aparte."""
        h = self.host
        for os_id in ("win7", "winxp", "win9x"):
            with self.subTest(os_id):
                u = h.create(NewVM(self.tag + os_id, os_id, 256, 1, 1, efi=True))
                cfg = h.get(u).config
                self.assertEqual({d.device: d.bus for d in cfg.disks}["cdrom"], PRESETS[os_id].cd_bus)
                with self.assertRaisesRegex(BackendError, "Windows"):
                    h.set_shares(u, [SharedFolder("uno", self.tmp.name)])
                h.start(u)
                h.take_snapshot(u, "s", "")
                h.restore_snapshot(u, "s")
                h.power_off(u)

    def test_old_tools(self):
        h, folder, body = self.host, Path(self.tmp.name), b"MZ" * 9
        u = h.create(NewVM(self.tag, "winxp", 128, 1, 1))
        drive = next(d.target for d in h.get(u).config.disks if d.device == "cdrom")
        fetched = []

        def fetch(image, where, *_):
            fetched.append(image.url)
            (where / image.file).write_bytes(body)
            return where / image.file
        with mock.patch("boxemu.backend.SESSION_DIR", folder / "x"), mock.patch("boxemu.cloudimages.fetch", fetch):
            h.insert_old_tools(u, drive)
            h.insert_old_tools(u, drive)  # la segunda vez ya está
        disc = folder / "x" / "spice-guest-tools-0.141.iso"
        self.assertEqual((len(fetched), [p.name for p in disc.parent.iterdir()]), (1, [disc.name]))
        self.assertIn(body, disc.read_bytes())
        self.assertIn(str(disc), [d.source for d in h.get(u).config.disks])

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
            if h.shares_limit():
                for blocked in (h.save_state, lambda x: h.take_snapshot(x, "s")):
                    self.assertRaisesRegex(backend.BackendError, "carpetas compartidas", blocked, u)
            else:
                h.take_snapshot(u, "s")
                h.save_state(u)
                h.start(u)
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
        inside = h._version() >= backend.versions.UEFI  # la configuración es qcow2 y lleva dentro sus instantáneas

        def boot():
            if not inside:
                return nvram.read_bytes()
            raw = Path(self.tmp.name) / "arranque.raw"
            subprocess.run(["qemu-img", "convert", "-O", "raw", nvram, raw], check=True)
            return raw.read_bytes()
        first = boot()
        h.take_snapshot(u, "buena")
        self.assertEqual([s.boot for s in h.snapshots(u)], [True, True])
        if inside:
            subprocess.run(["qemu-io", "-f", "qcow2", "-c", "write -P 1 0 64k", nvram], check=True, capture_output=True)
        else:
            nvram.write_bytes(b"arranque roto")
        self.assertNotEqual(boot(), first)
        h.restore_snapshot(u, "buena")
        self.assertEqual(boot(), first)
        h.start(u)  # libvirt la acepta de vuelta
        h.power_off(u)
        h.delete_snapshot(u, "buena")
        h.restore_snapshot(u, "sin estrenar")
        self.assertEqual(nvram.exists(), inside)
        h.start(u)
        h.power_off(u)
        folder = firmware.folder(u)
        self.assertEqual(len(list(folder.iterdir())) if folder.exists() else 0, 0 if inside else 1)
        h.delete(u, with_disks=True)
        self.assertFalse(folder.exists())

    def test_automatic_snapshots_bios(self):
        self._automatic(self.new())

    def test_automatic_snapshots_uefi(self):
        self._automatic(self.new(efi=True))

    def test_automatic_snapshots_keep_the_data_bios(self):
        self._automatic_data(self.new())

    def test_automatic_snapshots_keep_the_data_uefi(self):
        self._automatic_data(self.new(efi=True))

    def test_separate_files_are_not_damaged(self):
        """UEFI con libvirt viejo y sin poder guardarla dentro del disco: tras volver a una, no se borra ninguna."""
        h, u = self.host, self.new(efi=True)
        if not h.snapshot_limit(h.get(u).config):
            self.skipTest("este libvirt ya las guarda dentro del disco")
        with mock.patch.object(Host, "_disks_for_inside", lambda *_: {}):
            for name in ("a", "b", "c"):
                h.take_snapshot(u, name)
            h.delete_snapshot(u, "b")  # en fila sí se puede
            h.restore_snapshot(u, "a")
            h.take_snapshot(u, "d")
            for name in ("a", "c", "d"):
                with self.assertRaises(BackendError):
                    h.delete_snapshot(u, name)
        h.take_snapshot(u, "e")  # sigue siendo de las otras: no se mezclan
        self.assertTrue(backend._is_external(h._dom(u).snapshotLookupByName("e")))
        time.sleep(1.1)
        h.restore_snapshot(u, "c")

    def test_any_name_works_while_running(self):
        h, u = self.host, self.new()
        h.start(u)
        names = ["Instantánea 1", "Instantanea 1", "スナップショット", "快照 2", "con-guion.y_punto"]
        for name in names:
            h.take_snapshot(u, name, "línea 1\nlínea 2")
        found = h.snapshots(u)
        self.assertEqual([s.title for s in found], names)
        self.assertEqual({s.description for s in found}, {"línea 1\nlínea 2"})
        self.assertEqual({s.state for s in found}, {"running"})
        with self.assertRaises(BackendError):
            h.take_snapshot(u, "Instantánea 1")
        h.restore_snapshot(u, "快照 2")
        for snap in found:
            h.delete_snapshot(u, snap.name)
        self.assertEqual(h.snapshots(u), [])

    def test_uefi_made_by_an_older_version_starts(self):
        h, u = self.host, self.new(efi=True)
        if h._version() < backend.versions.UEFI:
            self.skipTest("este libvirt no usa la configuración en qcow2")
        cfg = h.editable_config(u)
        path = firmware.nvram(cfg.to_xml())
        cfg.use_nvram(path)  # como hasta la 0.21: libvirt anota su plantilla, que es raw
        h.conn.defineXML(cfg.to_xml())
        self.assertTrue(h.editable_config(u).nvram_template())
        h.take_snapshot(u, "antes")
        h.start(u)
        h.power_off(u)
        self.assertEqual(firmware.nvram(h.editable_config(u).to_xml()), path)
        copy = h.clone(u, self.tag + "-clon")
        h.take_snapshot(copy, "sin estrenar")
        h.start(copy)
        h.power_off(copy)
        self.assertNotEqual(firmware.nvram(h.editable_config(copy).to_xml()), path)

    def test_repeated_snapshot_name(self):
        h, u = self.host, self.new(efi=True)
        h.take_snapshot(u, "igual")
        with self.assertRaises((BackendError, libvirt.libvirtError)):
            h.take_snapshot(u, "igual")
        self.assertEqual(len(h.snapshots(u)), 1)
        h.restore_snapshot(u, "igual")

    def _automatic_data(self, u):
        """Al borrar las viejas, el disco y las que quedan conservan lo que tenían."""
        h, key = self.host, (SESSION, u)
        h.plans = autosnap.Plans(Path(self.tmp.name) / "autosnap.json")
        h.plans.set(key, autosnap.START, 2)

        def disk(command):
            path = h.get(u).config.disks[0].source
            out = subprocess.run(["qemu-io", "-f", "qcow2", "-c", command, path], capture_output=True, text=True, check=True)
            self.assertNotIn("failed", out.stdout + out.stderr)

        def write(n):  # una zona que siempre cambia y otra que solo escribe ese paso
            disk(f"write -P {n} 0 1M")
            disk(f"write -P {n} {n}M 1M")

        def check(n):
            disk(f"read -P {n} 0 1M")
            for step in range(1, 9):
                disk(f"read -P {step if step <= n else 0} {step}M 1M")

        def take(n):
            before = {s.title for s in h.snapshots(u)}
            self.assertEqual(autosnap.take(h, h.plans, u), "")
            new, = {s.title for s in h.snapshots(u)} - before
            held[new] = n
            time.sleep(1.1)
        held = {"mía": 1}
        write(1)
        h.take_snapshot(u, "mía")
        for n in range(2, 6):
            write(n)
            take(n)
        write(6)
        check(6)
        names = [s.title for s in h.snapshots(u)]
        self.assertEqual([held[name] for name in names], [1, 4, 5])
        h.restore_snapshot(u, names[1])
        check(4)
        for _ in range(3):  # la primera borra esa misma, de la que salen dos caminos
            take(4)
            check(4)
            self.assertLessEqual(len(h.snapshots(u)), 3)
        for name in [s.title for s in h.snapshots(u)][::-1]:
            h.restore_snapshot(u, name)
            check(held[name])
        self.assertIn("mía", [s.title for s in h.snapshots(u)])
        h.start(u)
        h.power_off(u)
        self.assertEqual(h.delete(u, with_disks=True), [])
        self.assertEqual([f for f in self.files() if "autosnap" not in f], [])

    def _automatic(self, u):
        h, key = self.host, (SESSION, u)
        h.plans = autosnap.Plans(Path(self.tmp.name) / "autosnap.json")
        names = [s.title for s in h.snapshots(u)]
        self.assertEqual(names, [])
        h.take_snapshot(u, "mía")

        def start():
            self.assertEqual(h.start(u), [])
            h.power_off(u)
            time.sleep(1.1)  # el nombre lleva los segundos

        def automatic():
            found = h.snapshots(u)
            self.assertIn("mía", [s.title for s in found])
            return [s.title for s in found if s.title != "mía"]
        start()
        self.assertEqual(automatic(), [])  # apagado mientras nadie lo pida
        h.plans.set(key, autosnap.START, 2)
        for count in (1, 2, 2, 2):
            before = automatic()
            start()
            self.assertEqual(len(automatic()), count)
            self.assertNotEqual(automatic(), before)
        h.restore_snapshot(u, automatic()[0])  # sirven para volver
        # Encendida: una a la vez, borrando también las que se tomaron apagada.
        h.plans.set(key, autosnap.HOUR, 1)
        h.start(u)
        cfg = h.get(u).config
        limit = h.running_snapshot_limit(cfg)
        self.assertEqual(bool(limit), cfg.efi and bool(h.snapshot_limit(cfg)))
        self.assertFalse(autosnap.due(h.plans.of(key), cfg, running=True, limit=limit))
        h.plans.change(key, since=0)
        self.assertEqual(autosnap.due(h.plans.of(key), cfg, running=True, limit=limit), not limit)
        if limit:
            with self.assertRaises(BackendError):
                autosnap.take(h, h.plans, u)
            h.power_off(u)
            self.assertTrue(autosnap.due(h.plans.of(key), cfg, running=False, limit=limit))
        for _ in range(2):  # también se borra aquella a la que se volvió, de la que salían dos caminos
            self.assertEqual(autosnap.take(h, h.plans, u), "")
            self.assertEqual(len(automatic()), 1)
            time.sleep(1.1)
        self.assertEqual(h.get(u).active, not limit)
        if not limit:
            self.assertEqual(h.snapshots(u)[-1].state, "running")
            h.power_off(u)
            autosnap.take(h, h.plans, u)
        self.assertFalse(autosnap.has_news(h.plans.of(key), h.get(u).config))  # tomarla no cuenta como uso
        h.start(u)
        h.power_off(u)
        self.assertTrue(autosnap.has_news(h.plans.of(key), h.get(u).config))
        with mock.patch.object(importer.shutil, "disk_usage", lambda _: SimpleNamespace(free=2**30)):
            h.plans.set(key, autosnap.START, 2)
            h.start(u)  # apagada no hace falta sitio para la memoria
            with self.assertRaises(importer.ApplianceError):
                h.require_snapshot_room(u)

    def _snapshots(self, u):
        h = self.host
        h.take_snapshot(u, "uno", "primera")
        h.take_snapshot(u, "dos")
        self.assertEqual([(s.name, s.parent) for s in h.snapshots(u)], [("uno", ""), ("dos", "uno")])
        self.assertEqual([(s.title, s.description) for s in h.snapshots(u)], [("uno", "primera"), ("dos", "")])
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
