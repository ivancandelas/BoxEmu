"""Pruebas de la interfaz sin pantalla, con el controlador «test» de libvirt."""
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLabel, QTreeWidgetItem, QWidget

from boxemu import autosnap, importer, incus, usb
from boxemu.backend import BackendError, Host
from boxemu.cloudimages import CloudImage
from boxemu.advice import Machine
from boxemu.coexist import Coexist
from boxemu.containers import DOCKER, Container
from boxemu.hosts import open_host
from boxemu.isos import Iso
from boxemu.domxml import DomainConfig, Forward, Nic, SharedFolder, UsbFilter, new_domain
from boxemu.media import DISK, ISO, VOLUME, Medium
from boxemu.osinfo import OSInfo
from boxemu.usage import Load
from boxemu.ui import theme
from boxemu.ui.check_dialog import CheckDialog
from boxemu.ui.command_dialog import CommandDialog
from boxemu.ui.container_settings import ContainerSettingsDialog
from boxemu.ui.import_dialog import ImportDialog
from boxemu.ui.incus_dialog import IncusSettingsDialog, NewIncusDialog
from boxemu.ui.iso_dialog import IsoDialog
from boxemu.ui.main_window import HOST_ROLE, VM_ROLE, MainWindow
from boxemu.ui.files_dialog import FilesDialog
from boxemu.ui.disk_form import BringForm, DiskForm, IsoForm, OutsideDiskForm, VolumeForm
from boxemu.ui.media_dialog import MediaDialog
from boxemu.ui.snapshots import EVERY, AutoDialog, SnapshotsView
from boxemu.ui.settings import ForwardsDialog, SettingsDialog
from boxemu.ui.clone_dialog import CloneDialog
from boxemu.ui.usage_view import UsageView, ceiling
from boxemu.ui.widgets import Filter, confirm
from boxemu.external import VBOX
from boxemu.incus import INCUS
from boxemu.ui.wizard import ConnectionDialog, NewVMDialog
from boxemu.recipes import Port
from tests import test_incus
from tests.test_container_config import current
from tests.test_containers import FakeDocker, fake_host
from tests.test_importer import VMX
from tests.test_system_check import UBUNTU, FakeProbe

def parse_box(**values):
    data = {"id": "c" * 64, "name": "web", **values}
    return Container(DOCKER, data["id"], data["name"], "running", "Encendido", "nginx", "", "", (), (), ())


app = QApplication.instance() or QApplication([])


def wait_for(condition, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.02)  # deja correr los hilos de trabajo
    return False


def settings(cfg):
    return SettingsDialog(None, cfg, ["default"], (8192, 8), session=True, active=False)


class GuiTest(unittest.TestCase):
    def test_automatic_snapshots(self):
        window = MainWindow(["test:///default"])
        self.addCleanup(window.close)
        self.assertTrue(wait_for(lambda: window._vms()))
        vm, done = window._vms()[0], []
        with mock.patch.object(autosnap, "take", lambda host, plans, uuid: done.append(uuid) or "ocupada"):
            window._snap_when_due(vm.uri, window._vms())
            self.assertFalse(window._snapping)  # nadie la pidió
            window.set_automatic(vm, autosnap.HOUR, 3)
            window._snap_when_due(vm.uri, window._vms())
            self.assertFalse(window._snapping)  # aún no toca
            window.plans.change(vm.key, since=0)
            window._busy.add(vm.key)
            window._snap_when_due(vm.uri, window._vms())
            self.assertFalse(window._snapping)
            window._busy.clear()
            window._snap_when_due(vm.uri, window._vms())
            self.assertTrue(wait_for(lambda: done and not window._tasks))
            self.assertTrue(any("ocupada" in w.text() for w in window.banner.findChildren(QLabel)))

        def fail(*_):
            done.append("falló")
            raise BackendError("sin espacio")
        done.clear()
        window.set_automatic(vm, None, 3)
        window.set_automatic(vm, autosnap.HOUR, 3)
        window.plans.change(vm.key, since=0)
        with mock.patch.object(autosnap, "take", fail):
            for _ in range(3):
                window._snap_when_due(vm.uri, window._vms())
                self.assertTrue(wait_for(lambda: not window._tasks))
        self.assertEqual(done, ["falló"])  # no insiste en cada sondeo
        self.assertFalse(window._snapping)

    def test_automatic_snapshots_dialog(self):
        cfg = new_domain("m", "linux", 2048, 1)
        cfg.add_disk("/x/d.qcow2", "virtio")
        vm = SimpleNamespace(name="m", config=cfg)
        dialog = AutoDialog(None, vm, None)
        self.assertIsNone(dialog.every.currentData())
        self.assertFalse(dialog.keep.isEnabled())
        dialog.every.setCurrentIndex(dialog.every.findData(autosnap.HOUR))
        self.assertIn("2.0 GB", dialog.note.text())
        dialog = AutoDialog(None, vm, autosnap.Plan(24 * autosnap.HOUR, 7), "motivo")
        self.assertEqual((dialog.every.currentData(), dialog.keep.value()), (24 * autosnap.HOUR, 7))
        self.assertIn("motivo", dialog.note.text())
        dialog = AutoDialog(None, vm, autosnap.Plan(-1, 7, taken=[["a", 1]]))
        self.assertIsNone(dialog.every.currentData())
        self.assertTrue(dialog.note.text())
        cfg.root.find("devices/disk/driver").set("type", "raw")
        dialog = AutoDialog(None, vm, None)
        self.assertFalse(dialog.every.isEnabled())
        view = SnapshotsView()
        view.show_snapshots(SimpleNamespace(name="m", config=cfg, uri="", key=("", "")), [], plan=autosnap.Plan(0))
        self.assertIn(EVERY[autosnap.START], view.auto.text())

    def test_language_without_font_is_explained(self):
        window = MainWindow(["test:///default"])
        self.addCleanup(window.close)
        with mock.patch("boxemu.ui.main_window.can_draw", lambda text: text != "한국어"):
            actions = window._language_menu().actions()
        off = [a.text() for a in actions if not a.isEnabled()]
        self.assertEqual(len(off), 1)
        self.assertIn("Korean", off[0])

    def test_main_window_lists_and_operates(self):
        window = MainWindow(["test:///default"])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        self.assertTrue(wait_for(lambda: window.items))
        window.tree.setCurrentItem(next(iter(window.items.values())))
        self.assertTrue(window.actions_["pause"].isEnabled())
        window.actions_["pause"].trigger()
        self.assertTrue(wait_for(lambda: window.current_vm().state == "paused"))
        self.assertEqual(window.actions_["start"].text(), "Reanudar")
        # El controlador «test» se comparte en todo el proceso: se deja como estaba.
        window.actions_["start"].trigger()
        self.assertTrue(wait_for(lambda: window.current_vm().state == "running"))

    def test_groups(self):
        window = MainWindow(["test:///default"])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        self.assertTrue(wait_for(lambda: window.items))
        key, item = next(iter(window.items.items()))
        window.tree.setCurrentItem(item)
        window._drop([window.current_vm()], "Pruebas")
        self.assertEqual(item.parent().text(0), "Pruebas")
        self.assertEqual(window.current_vm().key, key)  # conserva la selección
        window.tree.setCurrentItem(item.parent())
        self.assertEqual([v.key for v in window.group_vms(window.current_group())], [key])
        self.assertIn("Pruebas", window.home_title.text())
        self.assertFalse(window.actions_["start"].isEnabled())  # ya está encendida
        with mock.patch("boxemu.ui.main_window.QInputDialog.getText", return_value=(" Otro ", True)):
            window.rename_group(window.current_group())
        self.assertEqual((item.parent().text(0), window.current_group()), ("Otro", ("", "Otro")))
        window._drop([item.data(0, VM_ROLE)], "")
        self.assertIs(item.parent(), window.groups[key[0]])
        self.assertIn(("", "Otro"), window.folders)  # vacío, sigue ahí
        window.tree.setCurrentItem(window.folders["", "Otro"])
        self.assertIn("vacío", window.home_text.text())
        window.dissolve_group(("", "Otro"))
        self.assertEqual(window.folders, {})

    def test_groups_mix_connections(self):
        window = MainWindow(["test:///default"])
        self.addCleanup(window.close)
        window.timer.stop()
        self.assertTrue(wait_for(lambda: window.items))
        window.hosts[DOCKER], window.groups[DOCKER] = SimpleNamespace(uri=DOCKER, limits=None), QTreeWidgetItem(["Docker"])
        window.tree.addTopLevelItem(window.groups[DOCKER])
        loose, shop = parse_box(name="web"), replace(parse_box(name="tienda-1"), uuid="d" * 64, group="tienda")
        window._update_group(DOCKER, [loose, shop])
        machine = next(v for v in window._vms() if not v.is_container)
        with mock.patch("boxemu.ui.main_window.QInputDialog.getText", return_value=("Trabajo", True)):
            window.new_group([machine, loose])
        folder = window.folders["", "Trabajo"]
        self.assertEqual({folder.child(n).data(0, VM_ROLE).name for n in range(folder.childCount())}, {"test", "web"})
        self.assertEqual(window.tree.indexOfTopLevelItem(folder), 1)  # arriba, tras Inicio
        window._update_group(DOCKER, [replace(loose, uuid="e" * 64), shop])  # se volvió a crear
        self.assertEqual(folder.childCount() if window.folders["", "Trabajo"] is folder else
                         window.folders["", "Trabajo"].childCount(), 2)
        self.assertEqual(window.table.rows[machine.key].text(3) if window._update_table() is None else "", "Trabajo")

        window._drop([shop], "Trabajo")
        self.assertIn("Compose", window.toast.text.text())
        self.assertEqual(window.sets.of(shop), (DOCKER, "tienda"))
        with mock.patch("boxemu.ui.main_window.QInputDialog.getText", return_value=("Vacío", True)):
            window.new_group()
        self.assertEqual(window.current_group(), ("", "Vacío"))
        window._update_group(DOCKER, [])
        self.assertEqual(window.folders["", "Trabajo"].childCount(), 1)

    def test_several_at_once(self):
        window = MainWindow(["test:///default"])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        window.show()
        self.assertTrue(wait_for(lambda: window.items))
        uri, tree = "test:///default", window.tree
        host = window.hosts[uri]
        for name in ("a1", "a2"):
            dom = host.conn.defineXML(f"<domain type='test'><name>{name}</name><memory>1024</memory><vcpu>1</vcpu>"
                                      "<os><type>hvm</type></os></domain>")
            self.addCleanup(lambda d=dom: (d.isActive() and d.destroy(), d.undefine()))
        window.refresh()
        self.assertTrue(wait_for(lambda: len(window.items) == 3))

        def item(name):
            return next(i for i in window.items.values() if i.data(0, VM_ROLE).name == name)

        def pick(*names):
            tree.clearSelection()
            for name in names:
                item(name).setSelected(True)

        def names():
            return sorted(v.name for v in window._several())
        pick("a1", "a2")
        self.assertIsNone(window.current_vm())
        self.assertEqual(names(), ["a1", "a2"])
        self.assertFalse(any(window.actions_[k].isEnabled() for k in ("start", "delete", "settings", "shutdown")))
        self.assertIn("a1\na2", window.home_text.text())
        labels = [text for text, _ in window._several_entries(window._several())]
        self.assertEqual(labels, ["Iniciar", "Mover a un grupo", "Mover a la papelera"])

        window._drop(window._several(), "Pares")
        self.assertEqual({item("a1").parent().text(0), item("a2").parent().text(0)}, {"Pares"})
        self.assertEqual(names(), ["a1", "a2"])  # siguen elegidas al rehacerse la lista
        self.assertIn("2 máquinas", window.toast.text.text())
        group = item("a1").parent()

        def at(place, view=tree):
            view.scrollToItem(place)
            return view._place(view.visualItemRect(place).center())
        tree._dragged = window._several()
        self.assertIsNone(at(group))  # ya están ahí
        self.assertIsNone(at(tree.topLevelItem(0)))  # Inicio
        self.assertEqual(at(window.groups[uri]), (window.groups[uri], ""))
        self.assertEqual(at(item("test")), (item("test"), None))  # con otra suelta, un grupo nuevo
        tree._dragged = [item("test").data(0, VM_ROLE)]
        self.assertEqual((at(group), at(item("a1"))), ((group, "Pares"),) * 2)
        self.assertIsNone(at(item("test")))
        tree._dragged = []
        window.set_view(1)
        table, rows = window.table.tree, {r.text(0): r for r in window.table.rows.values()}
        window.table.clear_checks()
        table.setCurrentItem(rows["test"])
        self.assertEqual([v.name for v in table.picked()], ["test"])
        table._dragged = table.picked()
        self.assertEqual(at(rows["a1"], table), (rows["a1"], "Pares"))
        table._dragged = []
        window.set_view(0)
        pick("a1", "a2")

        tree.clearSelection()
        group.setSelected(True)
        self.assertEqual(window.current_group(), ("", "Pares"))  # uno solo: la página del grupo, como siempre
        item("test").setSelected(True)
        self.assertEqual(names(), ["a1", "a2", "test"])
        pick("a1", "a2", "test")
        window.filters[0].text.setText("a1")
        self.assertEqual((window.current_vm().name, names()), ("a1", []))  # lo que no se ve no se toca
        self.assertEqual(window.head_name.text(), "a1")
        window.filters[0].text.setText("nada")
        self.assertFalse(window.actions_["start"].isEnabled())
        window.filters[0].text.clear()
        self.assertEqual(len(names()), 3)
        window.set_view(1)
        self.assertEqual(len(window.table.checked()), 3)
        window.table.clear_checks()
        window.set_view(0)

        pick("a1", "a2")
        window._bulk("start", window._several())
        self.assertTrue(wait_for(lambda: all(v.active for v in window._several())))
        self.assertIn("Apagar", [text for text, _ in window._several_entries(window._several())])
        window._drop(window._several(), "")
        self.assertTrue(wait_for(lambda: item("a1").parent() is window.groups[uri]))
        window.toast.button.click()  # deshacer
        self.assertTrue(wait_for(lambda: item("a1").parent().text(0) == item("a2").parent().text(0) == "Pares"))

    def test_opens_as_it_was_left(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        saved, uri = QSettings(folder.name + "/s.ini", QSettings.IniFormat), "test:///default"

        def window():
            made = MainWindow([uri])
            self.addCleanup(made.close)
            made.settings = saved
            made._recall()
            return made
        first = window()
        self.assertTrue(wait_for(lambda: first.items))
        first.timer.stop()
        key = next(iter(first.items))
        first.tree.select(first.items[key])
        first._filter(Filter("tes", "machines", frozenset(["running"]), frozenset(["test"])))
        first._remember()
        second = window()
        self.assertEqual(second.filters[1].value(), Filter("", "machines", frozenset(["running"]), frozenset(["test"])))
        self.assertTrue(wait_for(lambda: second.current_vm()))
        second.timer.stop()
        self.assertEqual((second.current_vm().key, second._last), (key, None))

        gone = window()
        gone._last = (uri, "ya no existe")
        self.assertTrue(wait_for(lambda: gone.items))
        gone.timer.stop()
        self.assertIsNone(gone.current_vm())
        gone._remember()
        self.assertIn(key[1], saved.value("machine"))  # su conexión podría contestar otro día
        gone.tree.select(gone.items[key])
        gone._refreshed()
        self.assertIsNone(gone._last)  # ya se eligió otra: no se cambia bajo el ratón
        for bad in ("{", "[]", "3", '["raro", 1, 2]'):
            saved.setValue("filter", bad), saved.setValue("machine", bad)
            window()

    def test_live_log(self):
        window = MainWindow([])
        self.addCleanup(window.close)
        window.resize(700, 400)
        log, text = window.log.view, "\n".join(f"línea {n}" for n in range(300))
        window.log.show_text(text, False)
        bar = log.verticalScrollBar()
        self.assertEqual(bar.value(), bar.maximum())
        window.log.show_text(text + "\nnueva", True)
        self.assertTrue(log.toPlainText().endswith("299\nnueva"))
        self.assertEqual(bar.value(), bar.maximum())  # sigue el final
        bar.setValue(10)
        cursor = log.textCursor()
        cursor.setPosition(0)
        cursor.setPosition(7, cursor.MoveMode.KeepAnchor)
        log.setTextCursor(cursor)
        bar.setValue(10)
        window.log.show_text(text + "\nnueva\notra", True)
        self.assertEqual((log.textCursor().selectedText(), bar.value()), ("línea 0", 10))
        window.log.show_text("otro registro", True)
        self.assertTrue(log.toPlainText().endswith("otra"))  # se está copiando
        window.log.show_text("de otra máquina", False)
        self.assertEqual(log.toPlainText(), "de otra máquina")

    def test_autostart(self):
        host = open_host("test:///default")
        uuid = host.list_vms()[0].uuid
        self.addCleanup(lambda: host._dom(uuid).setAutostart(False))
        for on in (True, False):
            cfg = host.editable_config(uuid)
            self.assertEqual(cfg.autostart, not on)
            dialog = settings(cfg)
            dialog.autostart.setChecked(on)
            dialog._save()
            host.apply_config(uuid, cfg)
            self.assertEqual(host.editable_config(uuid).autostart, on)
        self.assertIsNone(settings(new_domain("v", "linux", 1024, 1)).cfg.autostart)

    def test_settings_hide_qemu_pages_for_other_hypervisors(self):
        def visible(cfg):
            d = settings(cfg)
            return [k for i, k in enumerate(d.pages) if not d.nav.item(i).isHidden()]
        self.assertEqual(visible(DomainConfig(
            "<domain type='lxc'><name>c</name><memory>524288</memory><vcpu>1</vcpu></domain>")),
            ["general", "system", "network"])
        self.assertEqual(len(visible(new_domain("v", "linux", 1024, 1))), 8)

    def test_settings_without_changes_keep_the_xml(self):
        cfg = new_domain("v", "win11", 4096, 2)
        cfg.add_disk("/a.qcow2")
        before = cfg.to_xml()
        settings(cfg)._save()
        self.assertEqual(cfg.to_xml(), before)

    def test_emulated_dos(self):
        cfg = new_domain("v", "dos", 64, 1)
        dialog = settings(cfg)
        self.assertFalse(dialog.emulated.isChecked())
        dialog.emulated.setChecked(True)
        dialog._save()
        self.assertTrue(cfg.emulated)

    def test_old_windows(self):
        self.assertEqual((settings(new_domain("v", "winxp", 512, 1)).emulated.isVisibleTo(None)), False)
        dialog = NewVMDialog(None, [(Host("qemu:///session"), "A", [("x86_64", "kvm")], {"p": 500}, Machine(65536, 32))])
        for os_id, wanted in (("win7", (4096, 2, 40)), ("winxp", (1024, 1, 20)), ("win9x", (256, 1, 8))):
            dialog.os.setCurrentIndex(dialog.os.findData(os_id))
            spec = dialog.result_spec()[1]
            self.assertEqual((spec.os_id, spec.memory, spec.cpus, spec.disk_gib, spec.efi), (os_id, *wanted, False))
            self.assertFalse(dialog.efi.isEnabled())
        dialog.memory.setValue(1024)
        self.assertIn("512 MB", dialog.hardware_warning.text())

    def test_accel3d(self):
        cfg = new_domain("v", "linux", 1024, 1)
        dialog = settings(cfg)
        dialog.accel3d.setChecked(True)
        dialog.video.setCurrentIndex(dialog.video.findData("qxl"))
        self.assertFalse(dialog.accel3d.isEnabled())
        dialog.video.setCurrentIndex(dialog.video.findData("virtio"))
        self.assertTrue(dialog.accel3d.isEnabled())
        dialog._save()
        self.assertTrue(cfg.accel3d)
        for on in (True, False):  # donde no funciona, solo se puede quitar
            cfg.accel3d = on
            dialog = SettingsDialog(None, cfg, [], (8192, 8), session=True, active=False, accel3d_problem="no")
            self.assertEqual(dialog.accel3d.isEnabled(), on)

    def test_disabling_first_nic_keeps_the_second(self):
        cfg = new_domain("v", "linux", 1024, 1)
        cfg.add_nic(Nic("network", "default", "e1000e", "52:54:00:00:00:02", True))
        dialog = settings(cfg)
        dialog.nic_pages[0].enabled.setChecked(False)
        dialog._save()
        self.assertEqual([n.mac for n in cfg.nics], ["52:54:00:00:00:02"])

    def test_check_dialog(self):
        dialog = CheckDialog(None, UBUNTU, FakeProbe("swtpm", "libvirt"))
        self.assertTrue(wait_for(lambda: dialog.checks))
        self.assertEqual(dialog.table.rowCount(), len(dialog.checks))
        self.assertIn("imprescindible", dialog.summary.text())
        dialog.all_copy.click()
        self.assertIn("python3-libvirt", app.clipboard().text())

    def test_import_dialog(self):
        class FakeHost:
            def import_appliance(self, vm, progress, cancelled):
                self.vm = vm
                progress(50)
                while not cancelled():
                    time.sleep(0.01)
                raise importer.Cancelled
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "v.vmx"
            path.write_text(VMX)
            (Path(folder) / "Disco uno.vmdk").touch()
            host = FakeHost()
            dialog = ImportDialog(None, host, (8192, 8))
            dialog.file.edit.setText(str(path))
            self.assertTrue(wait_for(lambda: dialog.ok.isEnabled()))
            self.assertEqual((dialog.name.text(), dialog.memory.value(), dialog.cpus.value()),
                             ("Oficina ñ", 3072, 4))
            dialog.macs.setChecked(False)
            dialog.ok.click()
            self.assertTrue(wait_for(lambda: dialog.bar.value() == 50))
            self.assertEqual((host.vm.name, host.vm.nics[0].mac), ("Oficina ñ", ""))
            done = []
            dialog.finished.connect(done.append)
            dialog.reject()  # cancela y espera a que se borre la copia
            self.assertEqual(done, [])
            self.assertTrue(wait_for(lambda: done == [0]))
            dialog.file.edit.setText(folder + "/no-existe.ova")
            self.assertFalse(dialog.ok.isEnabled())

    def test_new_disk_in_one_form(self):
        made, disks = [], [Medium(DISK, "a", "/p/viejo.qcow2", "viejo.qcow2", "lento", 1)]

        def create(**spec):
            made.append(spec)
            disks.append(Medium(DISK, "a", "/p/nuevo.raw", "nuevo.raw", spec["pool"], 1))
            return "/p/nuevo.raw"
        vms = [SimpleNamespace(name="Casa", uuid="u1", is_qemu=True, active=True, config=SimpleNamespace(usual_bus="sata")),
               SimpleNamespace(name="otra", uuid="u2", is_qemu=False)]
        one = SimpleNamespace(uri="a", can_create=True, media=lambda: list(disks), pool_space=lambda: {"rápido": 50, "lento": 500}, new_disk=create, list_vms=lambda: vms,
                              plug=lambda uuid, path: "")
        two = SimpleNamespace(uri="b", can_create=True, media=lambda: [], pool_space=lambda: {}, list_vms=lambda: [])
        dialog = MediaDialog(None, [one, two], str)
        self.addCleanup(dialog.close)
        self.assertTrue(wait_for(lambda: not dialog.busy))
        dialog._new_disk()
        form = dialog.findChild(DiskForm)
        self.assertTrue(wait_for(lambda: form.pool.count() == 2))
        self.assertFalse(form.ok.isEnabled())
        form.name.setText("viejo")
        self.assertTrue(form.ok.isEnabled())
        form.pool.setCurrentIndex(1)
        self.assertFalse(form.ok.isEnabled())  # ahí ya hay uno que se llama así
        form.pool.setCurrentIndex(0)
        form.size.setValue(80)
        self.assertFalse(form.warning.isHidden())  # crece: se avisa, pero se puede
        form.full.setChecked(True)
        self.assertFalse(form.ok.isEnabled())  # reservado entero no cabe
        form.name.setText("nuevo")
        form.where.setCurrentIndex(1)
        self.assertTrue(wait_for(lambda: "b" in form._known))
        self.assertFalse(form.ok.isEnabled())
        form.where.setCurrentIndex(0)
        form.size.setValue(8)
        self.assertEqual(form.vm.count(), 2)
        self.assertFalse(form.form.isRowVisible(form.bus))
        form.vm.setCurrentIndex(1)
        form.format.setCurrentIndex(1)
        self.assertTrue(form.form.isRowVisible(form.bus))
        self.assertEqual(form.warning.text().count("Casa"), 2)  # sin instantáneas, y lo verá al volver a iniciar
        form.bus.setCurrentIndex(form.bus.findData("usb"))
        self.assertIn("al momento", form.warning.text())
        form.bus.setCurrentIndex(0)
        form.ok.click()
        self.assertTrue(wait_for(lambda: made and not dialog.busy and dialog.selected()))
        self.assertEqual(made, [{"stem": "nuevo", "gib": 8, "pool": "rápido", "fmt": "raw", "full": True, "uuid": "u1", "bus": ""}])
        self.assertEqual([m.name for m in dialog.selected()], ["nuevo.raw"])

    def test_outside_disks(self):
        """VirtualBox y Proxmox: qué se ofrece con cada disco, crear, ampliar y borrar."""
        done, vbox, pve = [], "vbox:///user", "proxmox://a@pve!b@x:8006"
        disk = lambda uri, name, **more: Medium(DISK, uri, f"/d/{name}", name, "d", 1, 5 * 2**30, "VDI", **more)
        disks = [disk(vbox, "en-uso.vdi", used_by=("Casa",)), disk(vbox, "lejos.vdi", blocked="No se abre"), disk(vbox, "suelto.vdi"),
                 disk(vbox, "con-instantanea.vdi", used_by=("Casa",), grows=False)]
        off = SimpleNamespace(name="Casa", uuid="u1")
        box = SimpleNamespace(uri=vbox, local=True, disk_form="vbox", media=lambda: list(disks), disk_targets=lambda: ([off], tempfile.gettempdir()),
                              new_disk=lambda **spec: done.append(spec) or "/d/suelto.vdi", resize_disk=lambda *a: done.append(a),
                              delete_medium=lambda *a: done.append(a))
        guest = lambda name, node, container: SimpleNamespace(name=name, uuid=name, node=node, container=container)
        store = lambda name, content, kind: SimpleNamespace(name=name, content=content, free=9 * 2**30, folder=kind == "dir")
        far = SimpleNamespace(uri=pve, local=False, disk_form="proxmox", media=lambda: [disk(pve, "vm-1-disk-3", spare="web")],
                              disk_targets=lambda: ([guest("web", "n1", False), guest("caja", "n2", True)],
                                                    {"n1": [store("local", {"images"}, "dir"), store("iso", {"iso"}, "dir")], "n2": [store("lvm", {"rootdir"}, "lvm")]}),
                              new_disk=lambda **spec: done.append(spec) or "")
        dialog = MediaDialog(None, [box, far], str)
        self.addCleanup(dialog.close)
        self.assertTrue(wait_for(lambda: not dialog.busy))
        able = lambda *keys: [dialog.buttons[DISK, k].isEnabled() for k in keys]

        def pick(name):
            tree = dialog.trees[DISK]
            tree.clearSelection()
            next(tree.topLevelItem(i) for i in range(tree.topLevelItemCount()) if tree.topLevelItem(i).text(0) == name).setSelected(True)
        for name, wanted in (("en-uso.vdi", [True, False, True]), ("lejos.vdi", [False, False, False]), ("suelto.vdi", [True, True, True]),
                             ("con-instantanea.vdi", [True, False, True]), ("vm-1-disk-3", [True, True, False])):
            pick(name)
            self.assertEqual(able("edit", "delete", "folder"), wanted, name)
            self.assertEqual(able("copy", "unplug", "compact", "vm"), [name != "lejos.vdi", name in ("en-uso.vdi", "con-instantanea.vdi"), False, False], name)
        self.assertTrue(able("new")[0])
        self.assertIn("web", dialog.trees[DISK].selectedItems()[0].text(3))
        pick("lejos.vdi")
        self.assertEqual(dialog.status.text(), "No se abre")

        box.forget_disk, box.compact = lambda *a: done.append(a), lambda *a: 5 * 2**20
        for name, wanted in (("en-uso.vdi", [True, False, True]), ("lejos.vdi", [False, True, True]), ("vm-1-disk-3", [False, False, True])):
            pick(name)
            self.assertEqual(able("compact", "forget", "import"), wanted, name)
        pick("lejos.vdi")
        with mock.patch.object(dialog, "_ask", return_value=True):
            dialog._forget()
        self.assertTrue(wait_for(lambda: done and not dialog.busy))
        self.assertEqual(done.pop(), ("/d/lejos.vdi",))
        long = []
        dialog.task.connect(lambda title, work, text, can_cancel: long.append((work, text, can_cancel)))
        pick("en-uso.vdi")
        with mock.patch.object(dialog, "_ask", return_value=True), mock.patch.object(dialog, "accept"):
            dialog._compact()
        work, text, can_cancel = long.pop()
        self.assertEqual((text(work(None, None)), can_cancel), ("«en-uso.vdi»: se recuperaron 5 MB.", False))
        self.assertIn("ceros", text(0))
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, "viejo.vmdk")
            source.touch()
            box.disk_folder, box.import_disk = lambda: folder, lambda **spec: done.append(spec)
            dialog._bring(box)
            form = dialog.findChildren(BringForm)[-1]
            self.assertTrue(wait_for(lambda: form.folder.edit.text() == folder))
            for path, right in (("/no/existe.vdi", False), (str(source) + ".qcow2", False), (str(source), True)):
                form.file.edit.setText(path)
                self.assertEqual(form.ok.isEnabled(), right, path)
            self.assertEqual(form.name.text(), "viejo")
            with mock.patch.object(dialog, "accept"):
                form.ok.click()
            work, _, can_cancel = long.pop()
            work(None, None)
            self.assertTrue(can_cancel)
            self.assertEqual({k: done[-1][k] for k in ("source", "folder", "name")}, {"source": str(source), "folder": folder, "name": "viejo"})
            done.pop()

        dialog._new_outside(box)
        form = dialog.findChildren(OutsideDiskForm)[-1]
        self.assertTrue(wait_for(lambda: form.vm.count() == 2))
        self.assertFalse(form.ok.isEnabled())
        form.name.setText("nuevo")
        self.assertTrue(form.ok.isEnabled())
        form.folder.edit.setText("/no/existe")
        self.assertFalse(form.ok.isEnabled())
        form.folder.edit.setText(tempfile.gettempdir())
        form.vm.setCurrentIndex(1)
        form.ok.click()
        self.assertTrue(wait_for(lambda: done and not dialog.busy))
        self.assertEqual(done.pop(), {"folder": tempfile.gettempdir(), "name": "nuevo", "gib": 20, "full": False, "uuid": "u1"})
        self.assertEqual([m.name for m in dialog.selected()], ["suelto.vdi"])  # el que se creó queda elegido

        dialog._edit()
        form = dialog.findChildren(OutsideDiskForm)[-1]
        self.assertEqual((form.size.minimum(), form.ok.isEnabled(), form.name.text()), (5, False, "suelto"))
        box.edit_disk = far.edit_disk = lambda *a, **spec: done.append((*a, spec)) or a[0]
        form.folder.edit.setText("/no/existe")
        self.assertFalse(form.ok.isEnabled())
        with mock.patch("boxemu.ui.disk_form.os.path.isdir", return_value=True):
            form.folder.edit.setText("/d")
            form.size.setValue(7)
            form.name.setText("otro")
            form.ok.click()
        self.assertTrue(wait_for(lambda: done and not dialog.busy))
        self.assertEqual(done.pop(), ("/d/suelto.vdi", {"folder": "/d", "name": "otro", "gib": 7}))
        moving = []
        dialog.task.connect(lambda title, work, text, can_cancel: moving.append((work, can_cancel)))
        dialog._edit()
        form = dialog.findChildren(OutsideDiskForm)[-1]
        form.folder.edit.setText(tempfile.gettempdir())
        with mock.patch.object(dialog, "accept"):
            form.ok.click()
        work, can_cancel = moving.pop()
        work(None, None)
        self.assertEqual((done.pop()[1]["folder"], can_cancel), (tempfile.gettempdir(), False))  # a otra carpeta puede tardar

        pick("en-uso.vdi")
        box.unplug_disk = lambda *a: done.append(a) or ""
        with mock.patch.object(dialog, "_ask", side_effect=[False, True]) as asked:
            dialog._unplug()
            dialog._unplug()
        self.assertTrue(wait_for(lambda: done and not dialog.busy))
        self.assertEqual((done.pop(), done, asked.call_count), (("/d/en-uso.vdi",), [], 2))
        started = []
        dialog.task.connect(lambda title, work, text, _: started.append(work))
        for host, name, wanted in ((box, "en-uso.vdi", {"folder": tempfile.gettempdir(), "name": "copia"}), (far, "vm-1-disk-3", {"uuid": "web", "storage": "local", "qcow2": True})):
            host.duplicate_disk = lambda key, **spec: done.append(spec)
            pick(name)
            with mock.patch.object(dialog, "accept"), mock.patch("boxemu.ui.disk_form.OutsideDiskForm._found", autospec=True, side_effect=OutsideDiskForm._found):
                m = replace(dialog.selected()[0], id="n1|x:vm-1-disk-3") if host is far else dialog.selected()[0]
                dialog._duplicate_outside(m, host)
                form = dialog.findChildren(OutsideDiskForm)[-1]
                self.assertTrue(wait_for(lambda: form._known is not None))
                self.assertFalse(form.form.isRowVisible(form.size))
                if host is box:
                    self.assertEqual(form.name.text(), "en-uso-copia")
                    form.name.setText("copia")
                    form.folder.edit.setText(tempfile.gettempdir())
                else:
                    self.assertEqual([form.vm.itemText(i) for i in range(form.vm.count())], ["web"])  # solo máquinas de ese nodo
                form.ok.click()
            started.pop()(None, None)
            self.assertEqual({k: v for k, v in done.pop().items() if k in wanted}, wanted)

        dialog._new_outside(far)
        form = dialog.findChildren(OutsideDiskForm)[-1]
        self.assertTrue(wait_for(lambda: form.vm.count() == 2))
        self.assertEqual((form.vm.currentText(), form.store.count(), form.form.isRowVisible(form.mount)), ("caja", 1, True))
        form.mount.setText("mal")
        self.assertFalse(form.ok.isEnabled())
        form.vm.setCurrentIndex(1)
        self.assertEqual((form.store.count(), form.form.isRowVisible(form.mount), form.ok.isEnabled()), (1, False, True))
        self.assertFalse(form.warning.isHidden())  # no cabe entero
        form.ok.click()
        self.assertTrue(wait_for(lambda: done and not dialog.busy))
        self.assertEqual(done.pop(), {"uuid": "web", "storage": "local", "gib": 20, "mount": "", "qcow2": True})

    def test_add_iso_form(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "Debian 13.iso")
            path.write_bytes(b"x")
            added, made = [], []
            host = SimpleNamespace(uri="a", can_create=True, media=lambda: [Medium(ISO, "a", "/p/ya.iso", "ya.iso", "uno", 1)], pool_space=lambda: {"uno": 50})
            engine = SimpleNamespace(uri=DOCKER, media=lambda: [Medium(VOLUME, DOCKER, "viejo", "viejo", "Docker", 1)], volume_sizes=lambda: {})
            dialog = MediaDialog(None, [host, engine], str)
            self.addCleanup(dialog.close)
            dialog.add_iso.connect(lambda *a: added.append(a))
            self.assertTrue(wait_for(lambda: not dialog.busy))
            dialog._new_volume()
            form = dialog.findChild(VolumeForm)
            for name, right in (("viejo", False), ("con espacio", False), ("nuevo", True)):
                form.name.setText(name)
                self.assertEqual(form.ok.isEnabled(), right, name)
            with mock.patch("boxemu.container_files.create_volume", side_effect=lambda h, spec: made.append(spec.name)):
                form.ok.click()
                self.assertTrue(wait_for(lambda: made == ["nuevo"] and not dialog.busy))
            dialog._add_iso()
            form = dialog.findChild(IsoForm)
            self.assertTrue(wait_for(lambda: form.pool.count()))
            self.assertFalse(form.ok.isEnabled())
            form.iso.edit.setText(str(path))
            self.assertEqual((form.name.text(), form.ok.isEnabled(), form.move.isChecked()), ("Debian 13", True, False))
            form.name.setText("ya")
            self.assertFalse(form.ok.isEnabled())
            form.name.setText("otra")
            form.ok.click()
            self.assertEqual(added, [(host, None, {"source": str(path), "pool": "uno", "name": "otra", "move": False})])

    def test_edit_disk_form(self):
        saved, moved = [], []
        disk = Medium(DISK, "a", "/p/viejo.qcow2", "viejo.qcow2", "lento", 2**30, 10 * 2**30, "qcow2", ("Casa",))
        vm = lambda name, active=False, snapshots=0, own=False: SimpleNamespace(
            name=name, uuid=name, key=("a", name), is_qemu=True, active=active, snapshots=snapshots,
            config=SimpleNamespace(disks=[SimpleNamespace(source=disk.id, bus="ide")] if own else []))
        vms = [vm("Casa", own=True), vm("otra")]
        host = SimpleNamespace(uri="a", local=True, can_create=True, media=lambda: [disk], pool_space=lambda: {"rápido": 50, "lento": 500},
                               list_vms=lambda: vms, edit_disk=lambda **spec: saved.append(spec) or ("/p/nuevo.qcow2", ""))
        dialog = MediaDialog(None, [host], str)
        self.addCleanup(dialog.close)
        dialog.move.connect(lambda *a: moved.append(a))
        self.assertTrue(wait_for(lambda: not dialog.busy))

        def edit():
            dialog.trees[DISK].topLevelItem(0).setSelected(True)
            dialog._edit()
            form = dialog.findChildren(DiskForm)[-1]
            self.assertTrue(wait_for(lambda: form._filled))
            return form
        with mock.patch("boxemu.ui.disk_form.os.access", return_value=True):
            form = edit()
            self.assertEqual((form.name.text(), form.pool.currentData(), form.vm.currentText(), form.bus.currentData(), form.changes()),
                             ("viejo", "lento", "Casa", "ide", {}))
            self.assertFalse(form.ok.isEnabled())  # nada que guardar
            form.name.setText("nuevo")
            form.size.setValue(20)
            form.ok.click()
            self.assertTrue(wait_for(lambda: saved and not dialog.busy))
            self.assertEqual(saved, [{"path": disk.id, "stem": "nuevo", "gib": 20}])
            form = edit()
            form.vm.setCurrentIndex(0)
            self.assertEqual(form.changes(), {"owner": ""})
            self.assertIn("Casa", form.warning.text())
            form.reject()
            for changed in (vm("Casa", active=True, own=True), vm("Casa", snapshots=1, own=True)):
                vms[0] = changed
                form = edit()
                self.assertFalse(form.name.isEnabled() or form.format.isEnabled() or form.vm.isEnabled())
                form.size.setValue(11)
                self.assertTrue(form.ok.isEnabled())
                form.reject()
            vms[0] = vm("Casa", own=True)
            form = edit()
            form.pool.setCurrentIndex(0)
            form.format.setCurrentIndex(1)
            form.ok.click()
        self.maxDiff = None
        self.assertEqual(moved, [(host, {"path": disk.id, "fmt": "raw", "pool": "rápido"}, ("a", "Casa"), "viejo.qcow2")])

    def test_files_of_a_volume_return_to_disks(self):
        window = MainWindow([])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        window.show()
        window.hosts = {DOCKER: SimpleNamespace(uri=DOCKER, volume_sizes=lambda: {}, media=lambda: [Medium(VOLUME, DOCKER, "v", "v", "Docker", 1)])}
        with mock.patch("boxemu.ui.main_window.Files") as files:
            files.return_value.list.return_value = []
            window.manage_media()
            dialog = window.findChild(MediaDialog)
            self.assertTrue(wait_for(lambda: not dialog.busy))
            dialog.browse.emit(dialog._items(VOLUME)[0])
            inside = dialog.findChild(FilesDialog)
            self.assertTrue(wait_for(lambda: inside.isVisible() and inside.put.isEnabled()))
            gone = []
            inside.destroyed.connect(lambda *_: gone.append(1))
            inside.close_button.click()
            self.assertTrue(wait_for(lambda: gone))
            self.assertTrue(dialog.isVisible())
            dialog.close()

    def test_one_dialog_at_a_time(self):
        window = MainWindow([])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        window._add_host(DOCKER)
        host = window.hosts[DOCKER] = fake_host(self)
        window.refresh()
        self.assertTrue(wait_for(lambda: window.items))
        window.tree.setCurrentItem(next(iter(window.items.values())))
        window.show()
        asked = []
        host.network_list = lambda: []
        host.configuration = lambda uuid: (time.sleep(0.1), asked.append(uuid), current())[2]
        opened = []

        def look():  # exec() no vuelve hasta que se cierra
            if isinstance(app.activeModalWidget(), ContainerSettingsDialog):
                opened.append(app.activeModalWidget())
                app.activeModalWidget().reject()
        timer = QTimer(interval=20, timeout=look)
        timer.start()
        self.addCleanup(timer.stop)
        window.edit_vm()
        other = QDialog(window)
        other.open()  # se abre mientras se consultaba la configuración
        self.assertTrue(wait_for(lambda: asked and not window._busy))
        self.assertFalse(wait_for(lambda: opened, 0.3))
        self.assertIs(app.activeModalWidget(), other)
        other.reject()
        window.edit_vm()
        self.assertTrue(wait_for(lambda: opened))

    def test_containers_in_main_window(self):
        window = MainWindow([])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        window._add_host(DOCKER)
        window.hosts[DOCKER] = fake_host(self)
        window.refresh()
        self.assertTrue(wait_for(lambda: window.items))
        item = next(iter(window.items.values()))
        self.assertEqual(item.parent().text(0), "tienda")
        window.tree.setCurrentItem(item)
        on = {k for k, a in window.actions_.items() if a.isEnabled()}
        self.assertLessEqual({"show", "pause", "reset", "shutdown", "poweroff"}, on)
        self.assertIn("settings", on)
        self.assertFalse({"clone", "media", "save", "group", "headless", "delete", "start"} & on)
        self.assertEqual(window.actions_["show"].text(), "Abrir terminal")
        self.assertFalse(window.grab().isNull())  # dibuja la etiqueta de tipo
        window._simple("Detener", "shutdown")
        self.assertTrue(wait_for(lambda: ("POST", f"/containers/{'a' * 64}/stop") in FakeDocker.calls))

    def test_incus_in_main_window(self):
        window = MainWindow([])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        window._add_host(incus.INCUS)
        host = window.hosts[incus.INCUS] = test_incus.fake_host(self, test_incus.WEB)
        window.refresh()
        self.assertTrue(wait_for(lambda: window.items))
        window.tree.setCurrentItem(next(iter(window.items.values())))
        self.assertTrue(window.actions_["show"].isEnabled() and window.actions_["settings"].isEnabled())
        self.assertFalse(window.grab().isNull())
        with mock.patch.object(incus, "catalog", lambda: [test_incus.ALPINE]):
            window.new_incus()
            self.assertTrue(wait_for(lambda: window.findChild(NewIncusDialog)))
            dialog = window.findChild(NewIncusDialog)
            self.assertTrue(wait_for(lambda: dialog.list.topLevelItemCount()))
        self.assertFalse(dialog.ok.isEnabled())
        dialog.list.setCurrentItem(dialog.list.topLevelItem(0))
        self.assertEqual(dialog.name.text(), "alpine")
        dialog.name.setText("web")  # repetido
        self.assertFalse(dialog.ok.isEnabled())
        dialog.name.setText("alpine")
        dialog.form.ports.set_values([Port(8080, 80)])  # lo usa el otro contenedor
        dialog._check()
        self.assertIn("8080", dialog.warning.text())
        dialog.form.ports.set_values([])
        dialog.accept()
        self.assertTrue(wait_for(lambda: "alpine" in host.server.instances))
        self.assertTrue(wait_for(lambda: len(window.items) == 2))

        form = IncusSettingsDialog(window, host.configuration("u-web"), True, page="ports")
        self.addCleanup(form.close)
        self.assertFalse(form.name.isEnabled())
        self.assertEqual(form.settings(), form.old)

    def test_search_views_and_commands(self):
        window = MainWindow(["test:///default"])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        window._add_host(DOCKER)
        window.hosts[DOCKER] = fake_host(self)
        window.refresh()
        self.assertTrue(wait_for(lambda: {k[0] for k in window.items} == {"test:///default", DOCKER}))
        machine = next(i for k, i in window.items.items() if k[0] != DOCKER)
        box = next(i for k, i in window.items.items() if k[0] == DOCKER)
        window.filters[0].text.setText("tienda")
        self.assertTrue(machine.isHidden())
        self.assertFalse(box.isHidden())
        self.assertEqual(window.filters[1].text.text(), "tienda")  # las dos vistas filtran igual
        window.go_to(("test:///default", machine.data(0, VM_ROLE).uuid))
        self.assertFalse(machine.isHidden())  # ir a una máquina oculta quita el filtro
        window.filters[1].chips["containers"].click()
        self.assertTrue(machine.isHidden())
        window.filters[1].chips["all"].click()

        window.set_view(1)
        self.assertEqual(len(window.table.rows), len(window.items))
        window.table.tree.setCurrentItem(window.table.rows[box.data(0, VM_ROLE).key])
        self.assertEqual(window.current_vm(), box.data(0, VM_ROLE))
        for row in window.table.rows.values():
            row.setCheckState(0, Qt.Checked)
        self.assertEqual(window.table.strip.currentIndex(), 1)
        self.assertFalse(window.table.bulk_buttons["group"].isEnabled())  # Compose manda en los suyos
        window.table.clear_checks()
        self.assertEqual(window.table.strip.currentIndex(), 0)

        window.search_command()
        dialog = window.findChild(CommandDialog)
        dialog.edit.setText("pausar TEST")
        self.assertEqual([i.text() for i in dialog._shown()], ["Pausar test"])
        dialog.edit.setText("nada de nada")
        self.assertFalse(dialog.none.isHidden())
        dialog.close()

    def test_filter_by_state_and_kind(self):
        window = MainWindow(["test:///default"])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        window._add_host(DOCKER)
        window.hosts[DOCKER] = fake_host(self)
        window.refresh()
        self.assertTrue(wait_for(lambda: {k[0] for k in window.items} == {"test:///default", DOCKER}))
        window.timer.stop()
        shown = lambda: {k[0] for k, i in window.items.items() if not i.isHidden()}
        bar, other = window.filters
        kinds = {key for group, key in bar.checks if group == "kind"}
        self.assertEqual(kinds, {"docker", "test"})
        bar.checks["kind", "docker"].trigger()
        self.assertEqual(shown(), {DOCKER})
        self.assertTrue(other.checks["kind", "docker"].isChecked())  # la tabla filtra igual
        self.assertIn("(1)", other.more.text())
        bar.checks["kind", "docker"].trigger()
        bar.checks["state", "off"].trigger()
        self.assertNotIn("test:///default", shown())  # esa máquina está encendida
        bar.checks["state", "running"].trigger()
        self.assertIn("test:///default", shown())
        bar.clear.trigger()
        self.assertEqual((shown(), bar.value()), ({"test:///default", DOCKER}, Filter()))

    def test_usage_tab(self):
        view = UsageView()
        view.resize(900, 500)
        vm = SimpleNamespace(active=True, can=None, is_container=False)
        samples = [(t, Load(None if t == -8 else 20.0 + t, 2**30, (1024.0, 0.0), None)) for t in (-8, -4, 0)]
        view.show_usage(vm, samples)
        cpu, disk, net = (view.charts[k] for k in ("cpu", "disk", "net"))
        self.assertEqual((cpu.values[0].text(), disk.values[0].text()), ("20,0 %", "1 KB/s"))
        self.assertIn("qemu-guest-agent", net.note.text())
        self.assertTrue(net.plot.isHidden())
        view._point(-5)
        self.assertEqual(cpu.values[0].text(), "16,0 %")
        view.grab()  # dibuja sin errores
        view.show_usage(SimpleNamespace(active=False), [])
        self.assertFalse(view.off.isHidden())
        self.assertEqual([ceiling(p, 10, 10) for p in (0, 10, 11, 60)], [10, 10, 20, 100])
        self.assertEqual([ceiling(p, 1024, 1024) for p in (0, 1500, 3 * 2**20)], [1024, 2048, 4 * 2**20])

    @unittest.skipUnless(shutil.which("qemu-img"), "falta qemu-img")
    def test_new_vm_with_own_disk(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name, "freebsd-14.img")
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", path, "1G"], check=True)
        host = Host("qemu:///session")
        dialog = NewVMDialog(None, [(host, "A", [("x86_64", "kvm")], {"p": 500}, Machine(65536, 32)),
                                    (Host("qemu:///system"), "B", [("x86_64", "kvm")], {"p": 500}, Machine(65536, 32))])
        dialog.disk_from.setCurrentIndex(dialog.disk_from.findData("own"))
        dialog.name.setText("m")
        dialog.create_only.click()
        self.assertFalse(dialog.problem.isHidden())  # falta elegirlo
        dialog.name.clear()
        dialog.own_disk.edit.setText(str(path))
        self.assertTrue(wait_for(lambda: dialog.own))
        self.assertEqual((dialog.name.text(), dialog.os.currentData()), ("freebsd-14", "bsd"))
        self.assertNotIn("20 GB", dialog.panel.text.text())  # no se recomienda un disco que no se crea
        spec = dialog.result_spec()[1]
        self.assertEqual((spec.own_disk.format, spec.copy_disk, spec.disk_gib), ("qcow2", False, 0))
        path.with_suffix(".vdi").write_bytes(b"")
        dialog.own_disk.edit.setText(str(path.with_suffix(".vdi")))
        self.assertTrue(wait_for(lambda: "disco virtual" in dialog.disk_note.text()))
        self.assertIsNone(dialog.result_spec()[1].own_disk)
        dialog.own_disk.edit.setText(str(path))
        dialog._probe_disk()
        dialog.own_disk.edit.clear()  # se borra mientras se lee
        self.assertFalse(wait_for(lambda: dialog.own or dialog.disk_note.text(), 1))
        if shutil.which("xorriso") or shutil.which("genisoimage"):
            self.assertTrue(dialog.unattended.isHidden())
            cloud = path.with_name("noble-server-cloudimg-amd64.img")
            shutil.copy(path, cloud)
            dialog.own_disk.edit.setText(str(cloud))
            self.assertTrue(wait_for(lambda: dialog.own))
            self.assertTrue(dialog.auto.isChecked() and not dialog.unattended.isHidden())
            dialog.user.setText("ana")
            dialog.password.setText("clave")
            spec = dialog.result_spec()[1]
            self.assertEqual((spec.os_id, spec.copy_disk, spec.answers.system, spec.answers.problem()),
                             ("linux", True, "cloud", ""))
            self.assertEqual((spec.grow_gib, spec.disk_gib), (dialog.disk.value(), 0))
            self.assertGreater(spec.grow_gib, 1)
            dialog.copy_disk.setChecked(False)  # el archivo original no se amplía
            self.assertEqual((dialog.disk.isEnabled(), dialog.result_spec()[1].grow_gib), (False, 0))
            images = [CloudImage("Debian 13", "https://example.com/d.qcow2", 2**28, "0" * 128, "sha512", "http://debian.org/debian/13")]
            dialog.name.clear()
            with mock.patch("boxemu.cloudimages.catalog", side_effect=[BackendError("sin red"), images]):
                dialog.disk_from.setCurrentIndex(dialog.disk_from.findData("cloud"))
                self.assertTrue(wait_for(lambda: "sin red" in dialog.disk_note.text()))
                self.assertIsNone(dialog.chosen_image())
                dialog.disk_from.setCurrentIndex(0)
                dialog.disk_from.setCurrentIndex(dialog.disk_from.findData("cloud"))  # se intenta otra vez
                self.assertTrue(wait_for(lambda: dialog.chosen_image()))
            self.assertEqual((dialog.auto.isChecked(), dialog.auto.isEnabled()), (True, False))
            spec = dialog.result_spec()[1]
            self.assertEqual((spec.name, spec.osinfo, spec.own_disk, spec.copy_disk, spec.answers.system),
                             ("Debian 13", images[0].osinfo, None, True, "cloud"))
            self.assertGreater(spec.grow_gib, 1)
            dialog.os.setCurrentIndex(dialog.os.findData("win11"))
            self.assertIn("Linux", dialog._disk_problem())
            self.assertIsNone(dialog.result_spec()[1].answers)
        dialog.host.setCurrentIndex(1)  # el sistema no puede leer la carpeta de la persona
        self.assertEqual(dialog.disk_from.currentData(), "new")

    def test_iso_catalog(self):
        def iso(system, name, detail, body=b"x", **kw):
            return Iso(name, f"https://example.com/{system}.iso", len(body), "0" * 64, "sha256", "", system=system, detail=detail, **kw)
        found = [iso("Debian", "Debian 13", "Red", auto=True), iso("Ubuntu", "Ubuntu 26.04", "Escritorio"),
                 iso("Ubuntu", "Ubuntu 26.04", "Servidor")]
        host = SimpleNamespace(uri="qemu:///session", local=True, can_import=True)
        away = SimpleNamespace(uri="qemu+ssh://x/system", local=False, can_import=False)
        machine = Machine(memory=16384, free_memory=8192, cpus=8)
        wizard = NewVMDialog(None, [(h, h.uri, [("x86_64", "kvm")], {"default": 100}, machine) for h in (host, away)])
        self.addCleanup(wizard.deleteLater)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("boxemu.ui.iso_dialog.QStandardPaths.writableLocation", return_value=tmp), \
                mock.patch("boxemu.isos.catalog", side_effect=[(found[:1], ["Ubuntu"]), (found, [])]):
            Path(tmp, "Debian.iso").write_bytes(b"x")
            wizard.show()
            wizard.iso.download.click()
            dialog = wizard.findChild(IsoDialog)
            self.assertTrue(wait_for(lambda: dialog.list.topLevelItemCount() == 1))
            self.assertIn("Ubuntu", dialog.status.text())
            dialog.retry.click()
            self.assertTrue(wait_for(lambda: dialog.list.topLevelItemCount() == 2))
            self.assertEqual((dialog.status.text(), dialog.retry.isVisible(), dialog.get.isEnabled()), ("", False, False))
            debian, ubuntu = (dialog.list.topLevelItem(i) for i in (0, 1))
            self.assertNotIn("MB", debian.child(0).text(2))  # ya está
            dialog.list.setCurrentItem(ubuntu.child(0))
            self.assertTrue(dialog.get.isEnabled() and dialog.only.isEnabled())
            dialog.term.setText("ubuntu serv")
            self.assertEqual([debian.isHidden(), ubuntu.child(0).isHidden(), ubuntu.child(1).isHidden(), ubuntu.isExpanded()],
                             [True, True, False, True])
            self.assertFalse(dialog.get.isEnabled() or dialog.only.isEnabled())  # lo elegido ya no se ve
            asked = []
            wizard.iso.only_download.connect(asked.append)
            dialog.list.setCurrentItem(ubuntu.child(1))
            dialog.only.click()
            self.assertEqual((asked, wizard.iso.edit.text(), wizard.chosen_iso()), ([found[2]], "", None))
            info = OSInfo("http://debian.org/debian/13", "Debian 13", "linux", "x86_64", memory=3072, auto="debian")
            with mock.patch("boxemu.isos.catalog", return_value=(found, [])), \
                    mock.patch("boxemu.ui.wizard.expected", return_value=info), \
                    mock.patch("boxemu.ui.wizard.identify", return_value=None):
                wizard.iso.download.click()
                dialog = wizard.findChildren(IsoDialog)[-1]
                self.assertTrue(wait_for(lambda: dialog.list.topLevelItemCount() == 2))
                dialog.list.setCurrentItem(dialog.list.topLevelItem(0).child(0))
                dialog.get.click()
                self.assertTrue(wait_for(lambda: wizard.info))
                self.assertEqual(wizard.chosen_iso(), found[0])
                spec = wizard.result_spec()[1]
                self.assertEqual((spec.name, spec.memory, spec.osinfo, spec.iso),
                                 ("Debian 13", 3072, info.id, str(Path(tmp, "Debian.iso"))))
                self.assertEqual(wizard._can_automate(), "debian")  # sin tener aún el archivo
                self.assertIn("Debian 13", wizard.found.text())
                wizard.iso.edit.setText("/otra.iso")
                self.assertIsNone(wizard.chosen_iso())
                wizard.iso.edit.setText(str(Path(tmp, "Debian.iso")))
                wizard.host.setCurrentIndex(1)
        self.assertEqual((wizard.iso.download.isEnabled(), wizard.iso.edit.text(), wizard.chosen_iso()), (False, "", None))
        wizard.close()

    def test_iso_downloads_in_background(self):
        """El asistente se cierra y la ventana sigue libre; al terminar, se crea la máquina."""
        window = MainWindow([])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        go = threading.Event()

        def fetch(iso, folder, progress, cancelled):
            progress(40)
            while not go.wait(0.01):
                if cancelled():
                    raise importer.Cancelled
            return Path(folder, "x.iso")
        iso = Iso("Debian 13", "https://example.com/x.iso", 1, "0" * 64, "sha256", "")
        with mock.patch("boxemu.isos.fetch", fetch):
            window._download_iso(iso)
            row = next(iter(window._tasks.values()))[0]
            self.assertTrue(wait_for(lambda: row.bar.value() == 40))
            self.assertTrue(window.isEnabled())
            row.cancel.click()
            self.assertTrue(wait_for(lambda: not window._tasks))
            window._download_iso(iso)
            go.set()
            self.assertTrue(wait_for(lambda: not window._tasks))
            self.assertIn("Debian 13", window.toast.text.text())

    def test_new_version_notice(self):
        window = MainWindow([])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        window.settings = saved = QSettings(folder.name + "/s.ini", QSettings.IniFormat)
        window.auto_updates.blockSignals(True)
        window.auto_updates.setChecked(False)
        window.auto_updates.blockSignals(False)
        window.show()
        banner = window.banner
        with mock.patch("boxemu.updates.latest", return_value="99.0.0") as latest:
            window._watch_updates()  # primero pregunta; sin respuesta no consulta
            self.assertTrue(banner.isVisible())
            banner.buttons[2].click()  # cerrar no es responder
            self.assertIsNone(saved.value("updates"))
            window._watch_updates()
            banner.buttons[1].click()
            self.assertEqual(saved.value("updates"), "off")
            window._watch_updates()
            wait_for(lambda: False, .2)
            self.assertFalse(banner.isVisible() or latest.called)
            window.auto_updates.setChecked(True)
            self.assertTrue(wait_for(banner.isVisible))
            self.assertIn("99.0.0", banner.title.text())
            banner.buttons[1].click()  # omitir esta versión
            saved.remove("updates_checked")
            window._watch_updates()
            self.assertTrue(wait_for(lambda: saved.value("updates_checked")))
            self.assertFalse(banner.isVisible())
            calls = latest.call_count
            window._watch_updates()  # ya se consultó hoy
            wait_for(lambda: False, .2)
            self.assertEqual(latest.call_count, calls)
            window.actions_["updates"].trigger()  # a mano sí se vuelve a decir
            self.assertTrue(wait_for(banner.isVisible))
            with mock.patch("boxemu.updates.can_install", return_value=True), \
                    mock.patch("boxemu.updates.install") as install, mock.patch.object(window, "restart") as restart:
                window._tell_version("99.0.0")
                banner.buttons[0].click()
                self.assertTrue(wait_for(lambda: window._updated))
                self.assertEqual(install.call_args[0][0], "99.0.0")
                window._tell_version("99.0.0")  # no vuelve a ofrecer lo que ya instaló
                banner.buttons[0].click()
                restart.assert_called_once()
            with mock.patch("boxemu.updates.installed", return_value=True), mock.patch("boxemu.updates.open_installer") as opened, \
                    mock.patch("boxemu.updates.ready", side_effect=(True, True, False)), \
                    mock.patch.object(window, "close", side_effect=(False, True)):
                window._tell_version("99.0.0")  # en Windows avisa de que se cerrarán las pantallas
                self.assertIn("pantallas", banner.text.text())
                window.restart()  # con trabajo en curso no se cierra, así que tampoco se instala
                opened.assert_not_called()
                window.restart()
                opened.assert_called_once()
                window.restart()  # el descargado ya no está: se ofrece de nuevo, sin cerrar
                self.assertEqual((window._updated, banner.buttons[0].text()), ("", "Actualizar ahora"))
            banner.tell("Otro aviso", "")
            saved.remove("updates_checked")
            window._watch_updates()
            self.assertEqual(banner.title.text(), "Otro aviso")  # no tapa lo que haya
            banner.hide()
            latest.return_value = "0.0.1"
            window.actions_["updates"].trigger()
            self.assertTrue(wait_for(window.toast.isVisible))
            latest.side_effect = OSError("sin red")
            window._watch_updates()  # el automático calla si falla
            wait_for(lambda: False, .3)
            self.assertFalse(banner.isVisible() or saved.value("updates_checked"))

    def test_usb_settings(self):
        stick = usb.Device((2, 12), UsbFilter("0951", "1666", "A1", "Memoria"))
        keyboard = usb.Device((1, 3), UsbFilter("3151", "5006", "", "Teclado"), usb.INPUT)
        cfg = DomainConfig(new_domain("m", "linux", 1024, 1).to_xml())
        gone = UsbFilter("046d", "08e3", "", "Cámara")
        cfg.usb_filters = [gone]
        with mock.patch("boxemu.usb.connected", return_value=[stick, keyboard, keyboard]), \
                mock.patch("boxemu.ui.settings.confirm", return_value=False) as ask:
            dialog = settings(cfg)
            rows = [dialog.usb_list.item(i) for i in range(dialog.usb_list.count())]
            self.assertEqual(len(rows), 3)
            rows[0].setCheckState(Qt.Checked)
            ask.assert_not_called()
            rows[1].setCheckState(Qt.Checked)  # el teclado se pregunta
            self.assertEqual((ask.call_count, rows[1].checkState()), (1, Qt.Unchecked))
            dialog._save()
        self.assertEqual(cfg.usb_filters, [stick.id, gone])

    def test_clone_dialog(self):
        dialog = CloneDialog(None, "Debian")
        self.assertTrue(dialog.full.isChecked() and dialog.linked.isEnabled())
        dialog.name.setText("  ")
        self.assertFalse(dialog.box.button(QDialogButtonBox.Ok).isEnabled())
        self.assertFalse(CloneDialog(None, "Debian", "No se puede.").linked.isEnabled())

    def test_export(self):
        window = MainWindow(["test:///default"])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        window.refresh()
        self.assertTrue(wait_for(lambda: window.items))
        window.timer.stop()
        key, calls = next(iter(window.items)), []
        window.go_to(key)
        host = SimpleNamespace(export=lambda *a: calls.append(a[:2]) or ["Aviso."])
        with mock.patch("boxemu.ui.main_window.QFileDialog.getSaveFileName", return_value=("/tmp/x", "")) as asked, \
                mock.patch.object(window, "current_host", lambda: host), \
                mock.patch("boxemu.ui.main_window.QMessageBox.open") as told:
            window.export_vm()
            self.assertTrue(asked.call_args.args[2].endswith(".ova"))
            self.assertTrue(wait_for(lambda: told.called))
        self.assertEqual(calls, [(key[1], "/tmp/x.ova")])

    def test_failures_are_told_with_a_fix(self):
        window = MainWindow(["test:///default"])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        self.assertTrue(wait_for(lambda: window.items))
        key = next(iter(window.items))
        window._tell_failure("Iniciar", Exception("network 'default' is not active"), key)
        self.assertEqual([b.text() for b in window.banner.buttons],
                         ["Iniciar la red «default» y reintentar", "Cerrar"])
        window._tell_failure("Iniciar", Exception("otro"), key)
        window.banner.buttons[0].click()
        self.assertTrue(window.banner.isHidden())
        self.assertIs(window.tabs.currentWidget(), window.log)

    def test_trash_and_undo(self):
        window = MainWindow(["test:///default"])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        self.assertTrue(wait_for(lambda: window.items))
        key = next(iter(window.items))
        host = window.hosts[key[0]]
        host.power_off(key[1])
        self.addCleanup(lambda: host.get(key[1]).active or host.start(key[1]))
        window.refresh()
        self.assertTrue(wait_for(lambda: window.items[key].data(0, VM_ROLE).state == "off"))
        window.tree.setCurrentItem(window.items[key])
        window._confirm = lambda *_: True
        window.actions_["delete"].trigger()
        self.assertNotIn(key, window.items)
        self.assertEqual(window.trash_button.text(), "Papelera (1)")
        self.assertEqual(host.get(key[1]).name, "test")  # sigue intacta
        window.refresh()
        self.assertFalse(wait_for(lambda: key in window.items, 0.5))
        window.toast.button.click()
        self.assertEqual(window.current_vm().key, key)
        window.actions_["delete"].trigger()
        host.start(key[1])  # la encendió otro programa: no debe quedar escondida
        window.refresh()
        self.assertTrue(wait_for(lambda: key in window.items))
        self.assertEqual(window.trash.items, {})

    def test_destructive_actions_ask_first(self):
        """Con «Cancelar» no se toca nada; al aceptar, solo aquello por lo que se preguntó."""
        window = MainWindow(["test:///default"])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        self.assertTrue(wait_for(lambda: window.items))
        window.timer.stop()
        vm = next(v for v in window._vms())
        window.tree.setCurrentItem(window.items[vm.key])
        asked, done, answer = [], [], [False]
        window._confirm = lambda title, text, *_: (asked.append(text), answer[0])[1]
        window._run = lambda title, work, *_, **__: done.append(title)
        window._to_trash = lambda vms: done.append("papelera")
        box = parse_box(name="web")
        both = [vm, box]
        window._vms = lambda: both
        window._allowed = lambda v: {"delete": True}
        window.table.checked = lambda: [v.key for v in both]
        window.table.clear_checks = lambda: None
        window.group_vms = lambda group: both
        doors = {"reset": window.reset_vm, "shutdown": window.actions_["shutdown"].trigger,
                 "poweroff": window.power_off_vm, "discard": window.discard_state, "delete": window.delete_vm,
                 "varias": lambda: window._bulk("shutdown", window._checked()), "varias a la papelera": lambda: window._bulk("trash", window._checked()),
                 "apagar grupo": lambda: window._each_in_group("Apagar grupo", "g", ("running",), "shutdown"),
                 "reiniciar grupo": lambda: window._each_in_group("Reiniciar grupo", "g", ("running",), "reset")}
        for name, act in doors.items():
            for answer[0] in (False, True):
                asked.clear(), done.clear()
                act()
                self.assertEqual((len(asked), len(done)), (1, int(answer[0])), name)
        answer[0] = False
        window.tree.setCurrentItem(window.groups["test:///default"])
        window.remove_connection()
        self.assertIn("test:///default", window.hosts)

    def test_connections_window(self):
        window = MainWindow(["test:///default", VBOX])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        window.timer.stop()
        self.assertTrue(wait_for(lambda: window.items and VBOX in window._states))
        window.show_connections()
        listed = window.connections
        self.assertEqual((listed.tree.topLevelItemCount(), listed.current()), (2, "test:///default"))
        listed.tree.setCurrentItem(listed.tree.topLevelItem(1))
        self.assertFalse(listed.buttons["edit"].isEnabled())  # un programa de este equipo
        window._states["test:///default"] = 7
        window._show_states()
        self.assertEqual((listed.tree.topLevelItem(0).text(1), listed.current()), ("Conectada (7)", VBOX))
        answer, asked = [False], []
        window._confirm = lambda *a: (asked.append(a[-1]), answer[0])[1]
        listed.buttons["remove"].click()
        self.assertEqual((list(window.hosts), asked), (["test:///default", VBOX], [listed]))
        answer[0] = True
        listed.buttons["remove"].click()
        self.assertEqual((list(window.hosts), listed.tree.topLevelItemCount(), VBOX in window.groups), (["test:///default"], 1, False))
        window._busy.add(("test:///default", "x"))
        with mock.patch("boxemu.ui.main_window.QMessageBox.information") as told:
            window.edit_connection("test:///default")
            told.assert_called_once()
        window._busy.clear()
        dialog = ConnectionDialog(None, window.hosts)
        self.addCleanup(dialog.deleteLater)
        dialog.uri.setText("test:///default")
        dialog._try()
        self.assertIn("ya está", dialog.status.text())
        listed.buttons["check"].click()
        self.assertEqual(listed.tree.topLevelItem(0).text(1), "Comprobando…")
        self.assertTrue(wait_for(lambda: listed.tree.topLevelItem(0).text(1) == "Conectada (1)"))
        listed.close()

    def test_connection_names_and_order(self):
        window = MainWindow(["test:///default", VBOX, INCUS])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        window.timer.stop()
        self.assertTrue(wait_for(lambda: window.items and {VBOX, INCUS} <= window._states.keys()))
        key = next(iter(window.items))
        window.sets.move([window.items[key].data(0, VM_ROLE)], "Casa")
        window._regrouped()
        window.go_to(key)
        window.groups[VBOX].setExpanded(False)
        window.show_connections()
        listed = window.connections
        self.addCleanup(listed.close)  # abierta, impediría abrir los diálogos de otras pruebas
        rows = lambda: [listed.tree.topLevelItem(i).text(0) for i in range(listed.tree.topLevelItemCount())]
        tree = lambda: [window.tree.topLevelItem(i).data(0, HOST_ROLE) for i in range(window.tree.topLevelItemCount())]
        listed.tree.setCurrentItem(listed.tree.topLevelItem(0))
        self.assertEqual([listed.buttons[k].isEnabled() for k in ("rename", "up", "down")], [True, False, True])

        def rename(answer, ok=True):
            with mock.patch("boxemu.ui.main_window.QInputDialog.getText", return_value=(answer, ok)), \
                    mock.patch("boxemu.ui.main_window.QMessageBox.information") as told:
                listed.buttons["rename"].click()
            return told.called
        self.assertFalse(rename("  Servidor de casa  "))
        self.assertEqual((rows()[0], window.groups["test:///default"].text(0)), ("Servidor de casa", "Servidor de casa"))
        window.tree.select(window.groups["test:///default"])
        self.assertFalse(rename("Casa de campo"))
        self.assertEqual(window.home_title.text(), "Casa de campo")
        self.assertFalse(rename("Servidor de casa"))
        window.go_to(key)
        self.assertFalse(rename("Otro", ok=False))
        self.assertTrue(rename("virtualbox"))  # ya hay otra que se llama así
        self.assertEqual(rows()[0], "Servidor de casa")
        window._poll_failed("test:///default", OSError("sin red"))
        self.assertEqual(window.groups["test:///default"].text(0), "Servidor de casa (sin conexión)")
        listed.buttons["down"].click()
        listed.buttons["down"].click()
        self.assertEqual((list(window.hosts), tree()[-3:]), ([VBOX, INCUS, "test:///default"],) * 2)
        self.assertEqual((rows()[2], listed.current(), listed.buttons["down"].isEnabled()), ("Servidor de casa", "test:///default", False))
        self.assertFalse(window.groups[VBOX].isExpanded())
        self.assertTrue(window.folders["", "Casa"].isExpanded())
        window.move_connection("test:///default", 1)  # ya es la última
        self.assertEqual(list(window.hosts)[2], "test:///default")
        listed.buttons["up"].click()
        self.assertEqual(list(window.hosts), [VBOX, "test:///default", INCUS])
        self.assertFalse(rename(""))
        self.assertEqual((rows()[1], window.names), ("test:///default", {}))

    def test_order_keeps_the_choice(self):
        window = MainWindow(["test:///default", VBOX])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        window.timer.stop()
        self.assertTrue(wait_for(lambda: window.items and VBOX in window._states))
        key = next(iter(window.items))
        window.go_to(key)
        window.move_connection("test:///default", 1)
        self.assertEqual((window.current_vm().key, window.items[key].parent()), (key, window.groups["test:///default"]))
        window.names[VBOX] = "Pruebas"
        window._confirm = lambda *_: True
        window.remove_connection(VBOX)
        self.assertEqual(window.names, {})

    def test_connection_names_are_saved(self):
        saved = {"connections": ["test:///default"], "connection_names": '{"test:///default": "Casa ñ"}', "engines": []}
        settings = mock.Mock(value=lambda key, default=None, kind=None: saved.get(key, default), setValue=saved.__setitem__)
        window = MainWindow([])
        self.addCleanup(window.close)
        window._persist, window.settings = True, settings
        window.names = window._saved_names()
        self.assertEqual((window.label("test:///default"), window.label(VBOX)), ("Casa ñ", "VirtualBox"))
        window.names[VBOX] = "Otra"
        window._save_hosts()
        self.assertEqual(window._saved_names(), {"test:///default": "Casa ñ", VBOX: "Otra"})
        for broken in ("", "no es json", "[]", None):
            saved["connection_names"] = broken
            self.assertEqual(window._saved_names(), {})
        window._persist = False

    def test_action_keeps_its_machine(self):
        """Si la selección cambia con la pregunta abierta, la acción sigue siendo sobre la que se preguntó."""
        window = MainWindow([])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        now, called = [parse_box(name="a", id="a" * 64)], []
        other = parse_box(name="b", id="b" * 64)

        class Recorder:
            def shutdown(self, uuid):
                called.append(uuid)
        window.hosts = {now[0].uri: Recorder()}
        window.current_vm = lambda: now[0]
        window._run = lambda title, work, *_, **__: work()

        def answer(*_):
            now[0] = other
            return True
        window._confirm = answer
        window.shut_down_vm()
        self.assertEqual(called, ["a" * 64])

    def test_confirmation_cancels_by_default(self):
        found = []

        def look():
            box = app.activeModalWidget()
            found.append((box.defaultButton().text(), box.escapeButton().text(), box.buttons()[0].text()))
            QTest.keyClick(box, Qt.Key_Return)
        QTimer.singleShot(50, look)
        self.assertFalse(confirm(None, "Mover a la papelera", "¿Mover?"))
        self.assertEqual(found[0][:2], ("Cancelar", "Cancelar"))

    def test_tasks_can_be_cancelled(self):
        window = MainWindow([])
        self.addCleanup(window.timer.stop)
        window.show()
        done = []

        def work(progress, cancelled):
            progress(40)
            while not cancelled():
                time.sleep(0.01)
            raise importer.Cancelled
        window._run_task("Clonando", work, done.append)
        row = next(iter(window._tasks.values()))[0]
        self.assertTrue(wait_for(lambda: row.bar.value() == 40))
        window._confirm = lambda *_: True
        window.close()  # primero cancela y limpia; luego se cierra sola
        self.assertTrue(window.isVisible())
        self.assertTrue(wait_for(lambda: not window.isVisible()))
        self.assertEqual((done, window._tasks), ([], {}))

    def test_new_vm_names(self):
        uri = "qemu:///session"
        dialog = NewVMDialog(None, [(Host(uri), "A", [("x86_64", "kvm")], {"p": 500}, Machine(65536, 32))],
                             {uri: {"debian-13": False, "vieja": True}})
        self.assertFalse(dialog.ok.isEnabled())
        dialog.iso.edit.setText("/no/debian-13.iso")
        self.assertEqual(dialog.name.text(), "debian-13 2")
        dialog.name.setText("vieja")
        dialog.ok.click()
        self.assertIn("papelera", dialog.problem.text())
        dialog.name.setText("nueva")
        dialog.create_only.click()
        self.assertEqual((dialog.result(), dialog.start_now), (1, False))

    def test_new_dos_machine(self):
        dialog = NewVMDialog(None, [(Host("qemu:///session"), "A", [("x86_64", "kvm"), ("aarch64", "qemu")], {"p": 500},
                                     Machine(65536, 32))])
        with tempfile.TemporaryDirectory() as tmp:
            floppy = Path(tmp, "disco1.img")
            floppy.write_bytes(bytes(1440 * 1024))
            dialog.iso.edit.setText(str(floppy))
            self.assertTrue(wait_for(lambda: "disquete" in dialog.found.text()))
        spec = dialog.result_spec()[1]
        self.assertEqual((spec.os_id, spec.memory, spec.cpus, spec.disk_gib, spec.efi), ("dos", 64, 1, 2, False))
        self.assertFalse(dialog.efi.isEnabled() or dialog.panel.apply.isVisibleTo(dialog))
        dialog.guest.setCurrentIndex(1)
        self.assertEqual((dialog.os.currentData(), dialog.efi.isChecked()), ("linux", True))

    def test_dialogs_shade_the_window(self):
        parent = QWidget()
        parent.show()
        theme.setup(theme.LIGHT)
        dialog = QDialog(parent)
        dialog.resize(300, 200)
        dialog.open()
        app.shade.watch(parent)
        dialog.close()
        dialog.open()  # sin que nadie le dé el foco
        self.assertTrue(wait_for(lambda: dialog in app.shade.covers))
        self.assertEqual(app.shade.covers[dialog].size(), parent.size())
        dialog.close()
        self.assertEqual(app.shade.covers, {})
        free = QDialog(parent)  # no impide usar la de atrás
        free.show()
        free.activateWindow()
        self.assertTrue(wait_for(lambda: free in app.shade.covers))
        parent.activateWindow()
        self.assertTrue(wait_for(lambda: not app.shade.covers))
        free.close()

    def test_themes(self):
        theme.setup(theme.DARK)
        self.addCleanup(theme.setup, theme.LIGHT)
        self.assertLess(app.palette().window().color().lightness(), 60)
        self.assertGreater(app.palette().windowText().color().lightness(), 200)

    def test_guard_splits_cpus_before_starting(self):
        window = MainWindow([])
        self.addCleanup(window.close)
        window.timer.stop()
        window.coexist = Coexist({"kvm": {0}, "vbox": {1}})
        log = []
        host = SimpleNamespace(local=True, list_vms=lambda: [], pin_cpus=lambda uuid, cpus: log.append((uuid, cpus)))
        vm = lambda kind, active: SimpleNamespace(state="running" if active else "off", text="", kind=kind, active=active, name=kind, uri="h", uuid=kind,
                                                  key=("h", kind))
        window._vms, window.hosts = lambda: [vm("kvm", True)], {"h": host}
        window._guard([vm("vbox", False)], lambda: log.append("inicia"))
        self.assertTrue(wait_for(lambda: "inicia" in log))
        self.assertEqual(log, [("kvm", {0}), "inicia"])
        window.coexist, told = Coexist({}), []  # sin forma de repartir: se explica y no se inicia
        window._explain_clash = lambda problems, running, ask=False: told.append((problems, running)) or False
        window._guard([vm("vbox", False)], lambda: log.append("no debe"))
        self.assertTrue(wait_for(lambda: told))
        self.assertIn("un solo procesador", told[0][0][0])
        self.assertEqual((told[0][1], log[-1]), (["kvm (h)"], "inicia"))
        window._guard([vm("docker", False)], lambda: log.append("otro"))
        self.assertEqual(log[-1], "otro")
        window.hosts = {}

    def test_volume_sizes_arrive_later(self):
        gate = threading.Event()

        class Engine:
            uri = "docker:///system"

            def media(self):
                return [Medium(VOLUME, self.uri, n, n, "Docker", -1) for n in ("chico", "grande")]

            def volume_sizes(self):
                gate.wait(10)
                return {"chico": 1024, "grande": 5 * 2**30}
        dialog = MediaDialog(None, [Engine()], str)
        tree = dialog.trees[VOLUME]
        self.assertTrue(wait_for(lambda: tree.topLevelItemCount() == 2 and not dialog.busy))
        self.assertEqual(tree.topLevelItem(0).text(1), "Midiendo…")
        tree.topLevelItem(1).setSelected(True)
        gate.set()
        self.assertTrue(wait_for(lambda: tree.topLevelItem(0).text(1) == "1 KB"))
        self.assertEqual((tree.topLevelItem(1).text(1), tree.selectedItems()[0].data(0, Qt.UserRole).size),
                         ("5,0 GB", 5 * 2**30))
        dialog.reload()  # mientras se vuelven a medir, se ve lo último que se supo
        self.assertTrue(wait_for(lambda: not dialog.busy))
        self.assertEqual((tree.topLevelItem(1).text(1), [i.text(0) for i in tree.selectedItems()]), ("5,0 GB", ["grande"]))

    def test_equipment_is_measured_at_once(self):
        window = MainWindow([])
        self.addCleanup(window.close)
        window.timer.stop()
        window.show()
        self.assertIsNotNone(window._equipment)
        self.assertTrue(wait_for(lambda: window._equipment.cpu is not None, 3))

    def test_unattended_install_restarts_or_explains(self):
        window = MainWindow([])
        self.addCleanup(window.close)
        window.timer.stop()
        started, told = [], []
        window._guard = lambda vms, start: start()
        window._start_vm = lambda vm, console, paused: started.append(vm.name)
        window.banner.tell = lambda title, text, *_: told.append(title)
        vm = SimpleNamespace(name="ubuntu", key=("h", "u"), active=True)
        window._installed(vm, (True, False, False, False))
        self.assertEqual(started, [])  # no se vio instalar en esta sesión: no se enciende sola
        window._installing.add(vm.key)
        window._installed(vm, (False, False, False, False))
        self.assertEqual((started, told), ([], []))
        for _ in range(2):
            window._installed(vm, (False, False, True, False))
        self.assertEqual(len(told), 1)
        window._installed(vm, (True, False, False, False))
        self.assertEqual(started, ["ubuntu"])
        self.assertNotIn(vm.key, window._installing)
        window._installing.add(vm.key)  # una imagen de nube no se vuelve a encender: ya estaba instalada
        window._installed(vm, (True, False, False, True))
        self.assertEqual((started, window._installing), (["ubuntu"], set()))
        self.assertIn("ubuntu", window.toast.text.text())

    def test_windows_share_help(self):
        cfg = new_domain("w", "win11", 4096, 2)
        cfg.set_shares([SharedFolder("datos", "/tmp")])
        dialog = SettingsDialog(None, cfg, ["default"], (8192, 8), session=True, active=False)
        dialog.share_list.setCurrentItem(dialog.share_list.topLevelItem(0))
        self.assertIn("VirtioFsSvc", dialog.share_help.text())

    def test_share_automount_option(self):
        cfg = new_domain("l", "linux", 1024, 1)
        cfg.set_shares([SharedFolder("uno", "/tmp"), SharedFolder("dos", "/var", False)])
        dialog = SettingsDialog(None, cfg, ["default"], (8192, 8), session=True, active=False)
        self.assertFalse(dialog.share_auto.isChecked())  # queda elegida la última
        self.assertNotIn("/mnt/dos cuando", dialog.share_help.text())
        dialog.share_auto.click()
        self.assertIn("/mnt/dos cuando", dialog.share_help.text())
        self.assertEqual([s.auto for s in dialog.shares], [True, True])
        cfg.os_id = "win11"
        dialog._share_selected()
        self.assertTrue(dialog.share_auto.isHidden())

    def test_forwards_dialog(self):
        rule = Forward("ssh", "tcp", "127.0.0.1", 2222, "", 22)
        dialog = ForwardsDialog(None, [rule])
        dialog._save()
        self.assertEqual(dialog.forwards, (rule,))

    def test_new_vm_limits_follow_the_selected_host(self):
        guests = [("x86_64", "kvm")]
        wizard = NewVMDialog(None, [(Host("qemu:///session"), "A", guests, {"p": 500}, Machine(65536, 32)),
                                    (Host("qemu:///system"), "B", guests, {"p": 50}, Machine(2048, 2))])
        wizard.os.setCurrentIndex(wizard.os.findData("win11"))
        self.assertEqual(wizard.memory.value(), 8192)
        wizard.host.setCurrentIndex(1)
        self.assertEqual((wizard.memory.value(), wizard.cpus.value()), (1024, 1))
        self.assertFalse(wizard.disk_warning.isHidden())  # 80 GB con 50 libres
        wizard.memory.setValue(512)  # lo elegido a mano se respeta hasta pulsar «Aplicar»
        wizard.os.setCurrentIndex(wizard.os.findData("linux"))
        self.assertEqual(wizard.memory.value(), 512)
        wizard.panel.apply.click()
        self.assertEqual(wizard.memory.value(), 1024)
        self.assertTrue(wizard.panel.apply.isHidden())


if __name__ == "__main__":
    unittest.main()
