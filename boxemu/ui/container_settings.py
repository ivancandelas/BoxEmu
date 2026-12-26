"""Configuración de un contenedor existente."""
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout, QFrame,
                               QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox, QTabWidget,
                               QVBoxLayout, QWidget)

from ..container_config import MB, Current, Settings, changed
from ..diagnosis import SECRET
from ..i18n import tr
from ..image_updates import is_database_jump
from ..recipes import RESTART, Mount, Port, port_free
from .container_dialog import Advanced, RowTable, _mount_row, _port_row
from .icons import icon
from .wizard import warning_label

PAGES = {"general": 0, "ports": 1, "network": 1, "storage": 2, "shares": 2, "env": 3}


def port_row(p):
    row = _port_row(p)
    if p and not p.host:
        row[0].setMinimum(0)
        row[0].setSpecialValueText(tr("Automatic"))
        row[0].setValue(0)
    return row


def env_row(pair):
    key, value = (QLineEdit(text) for text in pair or ("", ""))
    if SECRET.search(key.text()):
        value.setEchoMode(QLineEdit.PasswordEchoOnEdit)
        value.setToolTip(tr("Hidden because it looks like a password. It shows while you type."))
    return key, value


class ContainerSettingsDialog(QDialog):
    def __init__(self, parent, current: Current, taken_ports=(), names=(), page="general", local=True, networks=()):
        super().__init__(parent, windowTitle=tr("{name} settings", name=current.settings.name))
        self.resize(720, 480)
        self.current, self.old = current, current.settings
        self.taken, self.names = set(taken_ports), set(names) - {self.old.name}
        self.fixed, self.local = current.fixed_reason(), local

        self.name = QLineEdit(self.old.name)
        self.restart = QComboBox()
        for key, text in RESTART.items():
            self.restart.addItem(text, key)
        self.restart.setCurrentIndex(self.restart.findData(self.old.restart))
        self.restart.setEnabled(not current.temporary)
        self.memory = QSpinBox(maximum=current.total // MB, singleStep=128, suffix=" MB",
                               specialValueText=tr("No limit"), value=self.old.memory)
        self.cpus = QDoubleSpinBox(maximum=current.processors, singleStep=0.5, decimals=2, value=self.old.cpus,
                                   specialValueText=tr("No limit"))
        general = QWidget()
        form = QFormLayout(general)
        self.image, self.command = QLineEdit(self.old.image), QLineEdit(self.old.command)
        self.command.setPlaceholderText(tr("The one included in the image"))
        for widget in (self.image, self.command):
            widget.setReadOnly(bool(self.fixed))
            widget.setEnabled(not self.fixed)
        for label, widget in ((tr("Image:"), self.image), (tr("Name:"), self.name), (tr("Command:"), self.command), (tr("Automatic restart:"), self.restart),
                              (tr("Memory limit:"), self.memory), (tr("Processor limit:"), self.cpus)):
            form.addRow(label, widget)
        form.addRow("", QLabel(tr("This computer has {value} MB and {processors} processors.",
                                  value=current.total // MB, processors=current.processors),
                               objectName="dim"))

        self.ports = RowTable([tr("On this computer"), tr("In the container"), tr("Protocol"), tr("Access")], port_row,
                              lambda h, i, p, l: Port(h.value(), i.value(), p.currentText().lower(), l.isChecked()),
                              self._check, tr("Connects a port on the computer to the container."))
        self.mounts = RowTable([tr("Volume or folder"), tr("Path in the container"), tr("Access")], _mount_row,
                               lambda s, t, r: Mount(s.text().strip(), t.text().strip(), r.isChecked()),
                               self._check, tr("What is saved here is kept."))
        self.env = RowTable([tr("Variable"), tr("Value")], env_row, lambda k, v: (k.text().strip(), v.text()),
                            self._check, tr("Not counting those already in the image."))
        self.advanced = Advanced(self._check)
        self.advanced.set_networks(networks)
        self.advanced.fill(self.old)
        self.advanced.setEnabled(not self.fixed)
        self.tabs = QTabWidget()
        for widget, name, title in ((general, "general", tr("General")), (self.ports, "network", tr("Ports")),
                                    (self.mounts, "storage", tr("Volumes")), (self.env, "notes", tr("Variables")),
                                    (self.advanced, "settings", tr("Advanced"))):
            self.tabs.addTab(widget, icon(name), title)
        for table, values in ((self.ports, self.old.ports), (self.mounts, self.old.mounts), (self.env, self.old.env)):
            table.set_values(values)
            if self.fixed:
                table.set_read_only()
        self.tabs.setCurrentIndex(PAGES.get(page, 0))

        self.effect, self.warning = QLabel(wordWrap=True, textFormat=Qt.PlainText), warning_label()
        self.box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = self.box.button(QDialogButtonBox.Ok)
        self.ok.setProperty("primary", True)
        self.box.accepted.connect(self._accept)
        self.box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        if self.fixed:
            layout.addWidget(self._notice())
        layout.addWidget(self.tabs, 1)
        for widget in (self.warning, self.effect, self.box):
            layout.addWidget(widget)
        for signal in (self.name.textChanged, self.image.textChanged, self.command.textChanged, self.restart.currentIndexChanged, self.memory.valueChanged,
                       self.cpus.valueChanged):
            signal.connect(self._check)
        self._check()

    def _notice(self):
        bar = QFrame(objectName="banner")
        row = QHBoxLayout(bar)
        files = [f if Path(f).is_absolute() else str(Path(self.current.folder) / f) for f in self.current.files]
        row.addWidget(QLabel("\n".join([self.fixed, *files]), wordWrap=True, textFormat=Qt.PlainText,
                             textInteractionFlags=Qt.TextSelectableByMouse), 1)
        folder = Path(files[0]).parent if files else None
        if folder and folder.is_dir():
            row.addWidget(QPushButton(tr("Open folder"), autoDefault=False, clicked=lambda: QDesktopServices.openUrl(
                QUrl.fromLocalFile(str(folder)))))
        return bar

    def settings(self) -> Settings:
        return Settings(self.name.text().strip(), self.restart.currentData() or self.old.restart, self.memory.value(),
                        self.cpus.value(), self.ports.values(), self.mounts.values(), self.env.values(), self.image.text().strip(),
                        self.command.text().strip(), **self.advanced.values())

    def _check(self, *_):
        new, notes = self.settings(), []
        if new.name in self.names:
            notes.append(tr("A container named “{name}” already exists.", name=new.name))
        mine = {p.host for p in self.old.ports}
        for p in new.ports:
            if p.host and p.host not in mine and (p.host in self.taken or self.local and not port_free(p.host, p.proto)):
                notes.append(tr("Port {host} on this computer is already taken.", host=p.host))
        if lost := [m.target for m in self.old.mounts if m.target not in {n.target for n in new.mounts}]:
            notes.append(tr("It will no longer see the data in {names}. The volume or folder is not deleted.",
                            names=", ".join(lost)))
        if new.memory and new.memory != self.old.memory and new.memory * MB < self.current.used_memory:
            notes.append(tr("It is using {value} MB now: with less memory, the system may close its program.",
                            value=self.current.used_memory // MB))
        if new.network != self.old.network and new.network in ("host", "none") and len(self.current.networks()) > 1:
            notes.append(tr("With that network it leaves all the others."))
        if is_database_jump(self.old.image, new.image):
            notes.append(tr("Another major version of a database usually cannot open the data of the previous one. Make a backup "
                            "first."))
        if self.current.project and changed(self.old, new):
            notes.append(tr("The Compose file does not know about this: it may undo the change the next time you use "
                            "it."))
        self.warning.setText("\n".join(notes))
        self.warning.setVisible(bool(notes))
        rebuild, any_change = new.rebuilds(self.old), changed(self.old, new)
        on = self.current.info["State"]["Running"]
        self.effect.setText("" if not any_change else
                            tr("Docker does not allow changing this in an existing one: it will be recreated")
                            + (tr(", and it will stop for a few seconds.") if on else ".") if rebuild else
                            tr("Applied immediately, without stopping it."))
        self.ok.setText(tr("Save and recreate") if rebuild else tr("Save"))
        self.ok.setEnabled(any_change)

    def _accept(self):
        new = self.settings()
        if problem := new.problem(self.old):
            return QMessageBox.warning(self, tr("Settings"), problem)
        if new.rebuilds(self.old):
            text = (tr("“{name}” will be recreated with the changes. It keeps its volumes, networks and other "
                       "options.\n\nFiles saved outside the volumes are not carried over: they stay in the previous "
                       "one, which goes to the trash in case you need them.\n\nIf the new one does not start, "
                       "everything goes back to how it was.", name=new.name))
            if QMessageBox.question(self, tr("Recreate"), text + tr("\n\nContinue?"),
                                    defaultButton=QMessageBox.No) != QMessageBox.Yes:
                return None
        return self.accept()
