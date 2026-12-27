"""Pestaña «Instantáneas»."""
import time

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
                               QPlainTextEdit, QPushButton, QSpinBox, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import autosnap
from ..backend import SESSION, VM
from ..i18n import tr
from .icons import icon
from .widgets import confirm

STATE = {"running": tr("running"), "paused": tr("paused"), "shutoff": tr("powered off"),
         "disk-snapshot": tr("powered off"), "disks": tr("disks only")}
EVERY = {None: tr("Never"), autosnap.START: tr("Before each start"), autosnap.HOUR: tr("Every hour"),
         4 * autosnap.HOUR: tr("Every 4 hours"), 24 * autosnap.HOUR: tr("Every day"),
         7 * 24 * autosnap.HOUR: tr("Every week")}


class TakeDialog(QDialog):
    def __init__(self, parent, count, efi=False, memory=False):
        super().__init__(parent, windowTitle=tr("Take snapshot"))
        form = QFormLayout(self)
        self.name = QLineEdit(tr("Snapshot {value}", value=count + 1))
        self.description = QPlainTextEdit()
        self.description.setFixedHeight(90)
        form.addRow(tr("Name:"), self.name)
        form.addRow(tr("Description:"), self.description)
        if efi:  # la copia la hace BoxEmu, y solo puede en la conexión de usuario
            form.addRow(QLabel(tr("UEFI machine: the disks are saved, but not the firmware's boot configuration "
                                  "(NVRAM)."), wordWrap=True))
        self.memory = QCheckBox(tr("Save the memory too: when restored, it continues where it was"))
        if memory:
            form.addRow(self.memory)
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        form.addRow(box)
        self.name.selectAll()


class AutoDialog(QDialog):
    """Cada cuánto se toman solas y cuántas se conservan."""

    def __init__(self, parent, vm: VM, plan, limit=""):
        super().__init__(parent, windowTitle=tr("Automatic snapshots of “{name}”", name=vm.name))
        self._limit, self._memory = limit, vm.config.memory
        self._taken = bool(plan and plan.taken)
        self._able = all(d.format == "qcow2" for d in vm.config.disks if d.device == "disk")
        self.every, self.keep = QComboBox(), QSpinBox(minimum=1, maximum=50, value=plan.keep if plan else autosnap.KEEP)
        for value, text in EVERY.items():
            self.every.addItem(text, value)
        self.every.setCurrentIndex(list(EVERY).index(plan.every) if autosnap.is_on(plan) and plan.every in EVERY else 0)
        self.note = QLabel(wordWrap=True, objectName="dim", minimumWidth=430)
        form = QFormLayout(self)
        form.addRow(tr("Take one:"), self.every)
        form.addRow(tr("Keep the last:"), self.keep)
        form.addRow(self.note)
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        form.addRow(box)
        self.every.currentIndexChanged.connect(self._explain)
        self._explain()

    def _explain(self):
        every = self.every.currentData()
        self.keep.setEnabled(every is not None)
        self.every.setEnabled(self._able or every is not None)  # si ya estaba puesta, se puede quitar
        if not self._able:
            text = [tr("This machine cannot have snapshots: one of its disks is not in qcow2 format.")]
        elif every is None:
            text = [tr("The ones already taken stay until you delete them.")] if self._taken else []
        elif every == autosnap.START:
            text = [tr("It is taken with the machine powered off, so nothing is interrupted, but starting takes a little "
                       "longer. If it could not be taken, the machine starts anyway and BoxEmu tells you.")]
        else:
            text = [tr("BoxEmu has to be open. If the machine has not been used since the last one, none is taken.")]
            text.append(tr("While this machine is running they cannot be taken: BoxEmu waits until it is powered off.") + " "
                        + self._limit if self._limit else
                        tr("If the machine is running, it stops responding until the snapshot finishes, and each one can take "
                           "up as much disk as its memory: {value:.1f} GB.", value=self._memory / 1024))
        if self._able and every is not None:
            text.append(tr("When there are more than you chose, the oldest automatic one is deleted. The ones you take are never "
                           "deleted."))
        self.note.setText("\n\n".join(text))
        self.note.setVisible(bool(text))
        self.adjustSize()


class SnapshotsView(QWidget):
    # La máquina va en la señal: la selección puede cambiar mientras se pregunta.
    take = Signal(object, str, str, bool)  # máquina, nombre, descripción y si guarda la memoria
    restore = Signal(object, str)
    delete = Signal(object, str)
    automatic = Signal(object, object, int)  # máquina, cada cuánto (None: nunca) y cuántas

    def __init__(self):
        super().__init__()
        self._vm, self._names, self._boot, self._live, self._limit = None, [], set(), set(), ""
        self._plan, self._running_limit = None, ""
        self.buttons = {}
        bar = QHBoxLayout()
        for key, text, icon_name, slot in (
                ("take", tr("Take"), "snapshot", self._take),
                ("restore", tr("Restore"), "restore", self._restore),
                ("delete", tr("Delete"), "delete", self._delete)):
            button = self.buttons[key] = QPushButton(icon(icon_name), text)
            button.clicked.connect(slot)
            bar.addWidget(button)
        bar.addStretch()
        self.auto = QPushButton()
        self.auto.clicked.connect(self._automatic)
        bar.addWidget(self.auto)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([tr("Name"), tr("Taken"), tr("Description")])
        self.tree.setColumnWidth(0, 300)
        self.tree.setColumnWidth(1, 240)
        self.tree.currentItemChanged.connect(self._update_buttons)
        layout = QVBoxLayout(self)
        layout.addLayout(bar)
        layout.addWidget(self.tree)

    def _selected(self):
        item = self.tree.currentItem()
        return item.data(0, 256) if item else None

    def _title(self):
        return self.tree.currentItem().text(0)

    def _update_buttons(self, *_):
        self.buttons["restore"].setEnabled(bool(self._selected()))
        self.buttons["delete"].setEnabled(bool(self._selected()))

    def show_plan(self, plan):
        self._plan = plan
        self.auto.setText(tr("Automatic: {value}…", value=EVERY.get(plan.every if autosnap.is_on(plan) else None, "?")))

    def show_snapshots(self, vm: VM, snaps, limit="", running_limit="", plan=None):
        self._limit = limit  # vacío: libvirt incluye el arranque UEFI
        self._running_limit = running_limit
        self.show_plan(plan)
        self._vm, self._names = vm, [s.name for s in snaps]
        self._boot = {s.name for s in snaps if s.boot}
        self._live = {s.name for s in snaps if s.state == "running"}
        self.auto.setVisible(getattr(vm, "can", None) is None)  # las de Proxmox no las toma BoxEmu solo
        previous = self._selected()
        self.tree.clear()
        items, current = {}, None
        for s in snaps:
            when = time.strftime(tr("%Y-%m-%d %H:%M"), time.localtime(s.created))
            item = QTreeWidgetItem([s.title or s.name, f"{when} ({STATE.get(s.state, s.state)})", s.description])
            item.setIcon(0, icon("snapshot"))
            item.setData(0, 256, s.name)
            items[s.name] = item
            if s.current:
                current = item
        for s in snaps:
            parent = items.get(s.parent)
            parent.addChild(items[s.name]) if parent else self.tree.addTopLevelItem(items[s.name])
        now = QTreeWidgetItem([tr("Current state")])
        now.setIcon(0, icon("current"))
        current.addChild(now) if current else self.tree.addTopLevelItem(now)
        self.tree.expandAll()
        self.tree.setCurrentItem(items.get(previous, now))
        self._update_buttons()

    def _automatic(self):
        vm = self._vm
        if vm is None:
            return
        dialog = AutoDialog(self, vm, self._plan, self._running_limit)
        if dialog.exec():
            self.automatic.emit(vm, dialog.every.currentData(), dialog.keep.value())

    def _take(self):
        vm = self._vm
        dialog = TakeDialog(self, len(self._names), bool(self._limit) and vm.uri != SESSION,
                            vm.kind == "proxmox" and vm.active and not vm.is_container)
        if dialog.exec():
            self.take.emit(vm, dialog.name.text().strip(), dialog.description.toPlainText().strip(), dialog.memory.isChecked())

    def _restore(self):
        vm, name = self._vm, self._selected()
        note = (tr(" The UEFI boot configuration (NVRAM) stays as it is now.")
                if vm.config.efi and name not in self._boot else "")
        if vm.kind == "proxmox" and vm.active and name not in self._live:
            note += tr(" It will be left powered off.")
        if confirm(self, tr("Restore"), tr(
                "Restore “{name}”? The current state of “{name2}” will be lost unless you took another "
                            "snapshot.{note}", name=self._title(), name2=vm.name, note=note)):
            self.restore.emit(vm, name)

    def _delete(self):
        vm, name = self._vm, self._selected()
        if confirm(self, tr("Delete"), tr(
                "Delete the snapshot “{name}”? You will not be able to go back to that point.", name=self._title())):
            self.delete.emit(vm, name)
