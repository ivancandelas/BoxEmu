"""Diálogo «Importar máquina» para archivos de VirtualBox y VMware."""
import threading
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel,
                               QLineEdit, QProgressBar, QVBoxLayout, QWidget)

from .. import importer
from ..backend import explain
from ..domxml import PRESETS
from ..i18n import tr
from .icons import os_icon
from .tasks import on_ui, run_async
from .wizard import FilePicker, SliderSpin


class ImportDialog(QDialog):
    """host: conexión de usuario donde se crea la máquina; limits: (ram, cpus)."""

    def __init__(self, parent, host, limits):
        super().__init__(parent, windowTitle=tr("Import virtual machine"))
        self.resize(640, 520)
        self.host, self.appliance, self.uuid = host, None, None
        self._cancel = threading.Event()
        self._working, self._reading = False, 0
        intro = QLabel(tr("Choose a VirtualBox (.ova, .ovf, .vbox) or VMware (.vmx, .ova, .ovf) machine. Shut it down "
                          "first. A copy is made; the original is not modified."),
                       wordWrap=True)
        self.file = FilePicker(tr("Choose machine"), importer.FILTER)
        self.file.edit.textChanged.connect(self._read)
        self.name, self.os = QLineEdit(), QComboBox()
        for p in PRESETS.values():
            self.os.addItem(os_icon(p.id), p.label, p.id)
        self.os.currentIndexChanged.connect(self._os_changed)
        self.memory = SliderSpin(128, limits[0], " MB", 128)
        self.cpus = SliderSpin(1, limits[1])
        self.efi = QCheckBox(tr("Use UEFI"))
        self.macs = QCheckBox(tr("Keep the MAC addresses"), checked=True)
        self.disks = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.notes = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.details = QWidget(enabled=False)
        form = QFormLayout(self.details)
        form.setContentsMargins(0, 0, 0, 0)
        for label, widget in ((tr("Name:"), self.name), (tr("System type:"), self.os),
                              (tr("Base memory:"), self.memory), (tr("Processors:"), self.cpus),
                              ("", self.efi), ("", self.macs), (tr("Disks:"), self.disks),
                              (tr("Keep in mind:"), self.notes)):
            form.addRow(label, widget)
        self.status = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.bar = QProgressBar(visible=False)
        self.box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = self.box.button(QDialogButtonBox.Ok)
        self.ok.setText(tr("Import"))
        self.ok.setEnabled(False)
        self.box.accepted.connect(self._import)
        self.box.rejected.connect(self.reject)
        top = QFormLayout()
        top.addRow(tr("File:"), self.file)
        layout = QVBoxLayout(self)
        layout.addWidget(intro)
        layout.addLayout(top)
        layout.addWidget(self.details)
        layout.addStretch()
        for widget in (self.status, self.bar, self.box):
            layout.addWidget(widget)

    def _read(self, text):
        self._reading += 1
        token = self._reading
        self.appliance = None
        self.details.setEnabled(False)
        self.ok.setEnabled(False)
        self.status.clear()
        path = Path(text.strip())
        if not text.strip() or not path.is_file():
            return

        def show(vm):
            if token == self._reading:
                self._show(vm)

        def failed(exc):
            if token == self._reading:
                self.status.setText(str(exc))
        run_async(lambda: importer.read_appliance(path), show, failed)

    def _show(self, vm):
        self.appliance = vm
        self.name.setText(vm.name.replace("/", "-"))
        self.os.setCurrentIndex(self.os.findData(vm.os_id))
        self.efi.setChecked(vm.efi)
        self._os_changed()
        self.memory.setValue(vm.memory)
        self.cpus.setValue(vm.cpus)
        self.disks.setText("\n".join(d.name for d in vm.disks) or tr("None"))
        self.notes.setText("\n".join(f"• {n}" for n in vm.notes) or tr("Nothing in particular."))
        self.details.setEnabled(True)
        self.ok.setEnabled(True)

    def _os_changed(self, *_):
        preset = PRESETS[self.os.currentData()]
        self.efi.setEnabled(not (preset.secure or preset.bios))
        if not self.efi.isEnabled():
            self.efi.setChecked(preset.secure)

    def _import(self):
        vm = importer.replace(self.appliance, name=self.name.text().strip(), os_id=self.os.currentData(),
                              memory=self.memory.value(), cpus=self.cpus.value(),
                              efi=self.efi.isChecked())
        if not self.macs.isChecked():
            vm = importer.without_macs(vm)
        self._busy(True)
        self.status.setText(tr("Converting disks… It may take several minutes."))
        progress = lambda value: on_ui(lambda: self.bar.setValue(int(value)))
        run_async(lambda: self.host.import_appliance(vm, progress, self._cancel.is_set),
                  self._done, self._failed)

    def _busy(self, on):
        self._working = on
        self._cancel.clear()
        self.bar.setValue(0)
        self.bar.setVisible(on)
        for widget in (self.file, self.details, self.ok):
            widget.setEnabled(not on)

    def _done(self, uuid):
        self._working, self.uuid = False, uuid
        self.accept()

    def _failed(self, exc):
        cancelled = isinstance(exc, importer.Cancelled)
        self._busy(False)
        if cancelled:
            return super().reject()
        self.status.setText(explain(exc))

    def reject(self):
        """Durante la copia, primero se detiene y se borra lo que estaba a medias."""
        if self._working:
            self.status.setText(tr("Cancelling…"))
            self._cancel.set()
        else:
            super().reject()
