"""Pestaña «Instantáneas»."""
import time

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
                               QPlainTextEdit, QPushButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from ..backend import SESSION, VM
from ..i18n import tr
from .icons import icon
from .widgets import confirm

STATE = {"running": tr("running"), "paused": tr("paused"), "shutoff": tr("powered off"),
         "disk-snapshot": tr("powered off")}


class TakeDialog(QDialog):
    def __init__(self, parent, count, efi=False):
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
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        form.addRow(box)
        self.name.selectAll()


class SnapshotsView(QWidget):
    # La máquina va en la señal: la selección puede cambiar mientras se pregunta.
    take = Signal(object, str, str)
    restore = Signal(object, str)
    delete = Signal(object, str)

    def __init__(self):
        super().__init__()
        self._vm, self._names, self._boot, self._limit = None, [], set(), ""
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
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([tr("Name"), tr("Taken"), tr("Description")])
        self.tree.setColumnWidth(0, 300)
        self.tree.setColumnWidth(1, 210)
        self.tree.currentItemChanged.connect(self._update_buttons)
        layout = QVBoxLayout(self)
        layout.addLayout(bar)
        layout.addWidget(self.tree)

    def _selected(self):
        item = self.tree.currentItem()
        return item.data(0, 256) if item else None

    def _update_buttons(self, *_):
        self.buttons["restore"].setEnabled(bool(self._selected()))
        self.buttons["delete"].setEnabled(bool(self._selected()))

    def show_snapshots(self, vm: VM, snaps, limit=""):
        self._limit = limit  # vacío: libvirt incluye el arranque UEFI
        self._vm, self._names = vm, [s.name for s in snaps]
        self._boot = {s.name for s in snaps if s.boot}
        previous = self._selected()
        self.tree.clear()
        items, current = {}, None
        for s in snaps:
            when = time.strftime(tr("%Y-%m-%d %H:%M"), time.localtime(s.created))
            item = QTreeWidgetItem([s.name, f"{when} ({STATE.get(s.state, s.state)})", s.description])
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

    def _take(self):
        vm = self._vm
        dialog = TakeDialog(self, len(self._names), bool(self._limit) and vm.uri != SESSION)
        if dialog.exec():
            self.take.emit(vm, dialog.name.text().strip(), dialog.description.toPlainText().strip())

    def _restore(self):
        vm, name = self._vm, self._selected()
        note = (tr(" The UEFI boot configuration (NVRAM) stays as it is now.")
                if vm.config.efi and name not in self._boot else "")
        if confirm(self, tr("Restore"), tr(
                "Restore “{name}”? The current state of “{name2}” will be lost unless you took another "
                            "snapshot.{note}", name=name, name2=vm.name, note=note)):
            self.restore.emit(vm, name)

    def _delete(self):
        vm, name = self._vm, self._selected()
        if confirm(self, tr("Delete"), tr(
                "Delete the snapshot “{name}”? You will not be able to go back to that point.", name=name)):
            self.delete.emit(vm, name)
