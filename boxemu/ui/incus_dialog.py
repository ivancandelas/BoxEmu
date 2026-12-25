"""Crear y configurar contenedores LXC de Incus."""
import os

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QHeaderView, QLabel, QLineEdit, QPushButton,
                               QSpinBox, QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import incus
from ..advice import size
from ..backend import explain
from ..i18n import tr
from ..incus import Settings
from ..recipes import Mount, Port, port_free
from .container_dialog import RowTable, _mount_row, _port_row
from .icons import container_icon, icon
from .tasks import run_async
from .widgets import Expander
from .wizard import warning_label

PAGES = {"general": 0, "system": 0, "ports": 1, "network": 1, "storage": 2, "shares": 2}


def _folder_row(m):
    source, target, read_only = _mount_row(m)
    source.setPlaceholderText("/home/…")
    target.setPlaceholderText("/mnt/…")
    return source, target, read_only


class SettingsForm(QTabWidget):
    """Lo común a crear y configurar."""
    changed = Signal()

    def __init__(self, s: Settings, taken_ports=()):
        super().__init__()
        self._taken, self._old = set(taken_ports), {(p.host, p.proto) for p in s.ports}
        self.cpus = QSpinBox(maximum=os.cpu_count() or 1, specialValueText=tr("No limit"), value=s.cpus)
        self.memory = QSpinBox(maximum=1 << 20, singleStep=256, suffix=" MB", specialValueText=tr("No limit"), value=s.memory)
        self.autostart = QCheckBox(tr("Start when the computer starts"), checked=s.autostart)
        self.nesting = QCheckBox(tr("Allow Docker inside"), checked=s.nesting)
        self.nesting.setToolTip(tr("Lets the container create other containers. It isolates it a little less from this computer."))
        general = QWidget()
        form = QFormLayout(general)
        for label, widget in ((tr("Processors:"), self.cpus), (tr("Memory limit:"), self.memory), ("", self.autostart),
                              ("", self.nesting)):
            form.addRow(label, widget)
        self.ports = RowTable([tr("On this computer"), tr("In the container"), tr("Protocol"), tr("Access")], _port_row,
                              lambda h, i, p, l: Port(h.value(), i.value(), p.currentText().lower(), l.isChecked()),
                              self.changed.emit, tr("Connects a port on the computer to the container."))
        self.mounts = RowTable([tr("Folder on this computer"), tr("Path in the container"), tr("Access")], _folder_row,
                               lambda s, t, r: Mount(s.text().strip(), t.text().strip(), r.isChecked()), self.changed.emit,
                               tr("What the container writes in them will belong to the administrator (root) of this computer."))
        self.ports.set_values(s.ports)
        self.mounts.set_values(s.mounts)
        for widget, name, title in ((general, "general", tr("General")), (self.ports, "network", tr("Ports")),
                                    (self.mounts, "shares", tr("Folders"))):
            self.addTab(widget, icon(name), title)

    def settings(self, name) -> Settings:
        return Settings(name, self.cpus.value(), self.memory.value(), self.autostart.isChecked(), self.nesting.isChecked(),
                        self.ports.values(), self.mounts.values())

    def warnings(self) -> list[str]:
        busy = [str(p.host) for p in self.ports.values() if (p.host, p.proto) not in self._old
                and (p.host in self._taken or not port_free(p.host, p.proto))]
        return [tr("Ports already in use on this computer: {ports}. The container will not start.", ports=", ".join(busy))] if busy else []


def _buttons(dialog, text):
    box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    box.button(QDialogButtonBox.Ok).setText(text)
    box.button(QDialogButtonBox.Ok).setProperty("primary", True)
    box.button(QDialogButtonBox.Cancel).setText(tr("Cancel"))
    box.accepted.connect(dialog.accept)
    box.rejected.connect(dialog.reject)
    return box


class NewIncusDialog(QDialog):
    """Al aceptar, `image` y `settings()` dicen qué crear; aquí no se crea nada."""

    def __init__(self, parent, names=(), taken_ports=(), blocked=False):
        super().__init__(parent, windowTitle=tr("New LXC container"))
        self.resize(720, 560)
        self._names, self._name_touched, self._images = set(names), False, []
        about = QLabel(tr("A complete system that shares this computer's kernel: lighter than a virtual machine and, unlike a Docker "
                          "container, it keeps everything you install in it."), wordWrap=True, objectName="dim")
        self.term = QLineEdit(placeholderText=tr("Search: Debian, Ubuntu, Alpine…"), clearButtonEnabled=True)
        self.list = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True, objectName="flat")
        self.list.setHeaderLabels([tr("System"), tr("Variant"), tr("Download")])
        self.list.header().setStretchLastSection(False)
        self.list.header().setSectionResizeMode(0, QHeaderView.Stretch)
        for column in (1, 2):
            self.list.header().setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.status = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.retry = QPushButton(tr("Try again"), visible=False, autoDefault=False)
        self.name = QLineEdit(placeholderText=tr("Suggested when you choose the image"), maxLength=63)
        self.form = SettingsForm(Settings(""), taken_ports)
        self.more = Expander(tr("Change memory, ports, folders and more"), self.form)
        self.warning = warning_label()
        self.firewall = QLabel(tr("Docker's firewall may leave it without Internet. If that happens, run this in a terminal; it lasts "
                                  "until you restart the computer:") + "\n" + incus.OPEN_FIREWALL, wordWrap=True, visible=blocked,
                               textFormat=Qt.PlainText, textInteractionFlags=Qt.TextSelectableByMouse, objectName="dim")
        self.box = _buttons(self, tr("Create and start"))
        self.ok = self.box.button(QDialogButtonBox.Ok)
        layout, row = QVBoxLayout(self), QFormLayout()
        row.addRow(tr("Name:"), self.name)
        layout.addWidget(about)
        layout.addWidget(self.term)
        layout.addWidget(self.list, 1)
        layout.addWidget(self.status)
        layout.addWidget(self.retry, 0, Qt.AlignLeft)
        layout.addLayout(row)
        layout.addWidget(self.more)
        layout.addWidget(self.form)
        layout.addWidget(self.firewall)
        layout.addWidget(self.warning)
        layout.addWidget(self.box)
        self.term.textChanged.connect(self._filter)
        self.list.currentItemChanged.connect(self._selected)
        self.name.textEdited.connect(lambda text: setattr(self, "_name_touched", bool(text)))
        self.name.textChanged.connect(self._check)
        self.form.changed.connect(self._check)
        self.more.toggled.connect(lambda on: self.resize(self.width(), max(self.height(), 760) if on else 560))
        self.retry.clicked.connect(self._load)
        self._load()

    def _load(self):
        self.retry.hide()
        self.status.setText(tr("Reading the list of images…"))

        def show(found):
            self.status.hide()
            for image in found:
                item = QTreeWidgetItem([image.name, image.detail, size(max(1, image.size // 2**20))])
                item.setIcon(0, container_icon("incus"))
                item.setData(0, Qt.UserRole, image)
                self.list.addTopLevelItem(item)
            self._filter()
        run_async(incus.catalog, show, lambda exc: (self.status.setText(explain(exc)), self.retry.show()))
        self._check()

    def _filter(self, *_):
        words = self.term.text().casefold().split()
        for i in range(self.list.topLevelItemCount()):
            item = self.list.topLevelItem(i)
            item.setHidden(not all(w in f"{item.text(0)} {item.text(1)}".casefold() for w in words))
        if (item := self.list.currentItem()) and item.isHidden():
            self.list.setCurrentItem(None)
        self._check()

    @property
    def image(self) -> incus.Image | None:
        item = self.list.currentItem()
        return item.data(0, Qt.UserRole) if item else None

    def _selected(self, *_):
        if self.image and not self._name_touched:
            base = self.image.alias.split("/")[0]
            name, n = base, 2
            while name in self._names:
                name, n = f"{base}-{n}", n + 1
            self.name.setText(name)
        self._check()

    def settings(self) -> Settings:
        return self.form.settings(self.name.text().strip())

    def _problem(self) -> str:
        name = self.name.text().strip()
        if name in self._names:
            return tr("“{name}” already exists. Use another name.", name=name)
        return self.settings().problem() if name else ""

    def _check(self, *_):
        texts = [t for t in (self._problem(), *self.form.warnings()) if t]
        self.warning.setText("\n".join(texts))
        self.warning.setVisible(bool(texts))
        self.ok.setEnabled(bool(self.image and self.name.text().strip()) and not self._problem())


class IncusSettingsDialog(QDialog):
    def __init__(self, parent, current: Settings, active, names=(), taken_ports=(), page="general"):
        super().__init__(parent, windowTitle=tr("{name} settings", name=current.name))
        self.resize(680, 440)
        self.old, self._names = current, set(names) - {current.name}
        self.name = QLineEdit(current.name, maxLength=63, enabled=not active)
        self.name.setToolTip(tr("Shut down the container to change its name.") if active else "")
        self.form = SettingsForm(current, taken_ports)
        self.form.setCurrentIndex(PAGES.get(page, 0))
        self.warning, self.box = warning_label(), _buttons(self, tr("Save"))
        row, layout = QFormLayout(), QVBoxLayout(self)
        row.addRow(tr("Name:"), self.name)
        layout.addLayout(row)
        layout.addWidget(self.form, 1)
        if active:
            layout.addWidget(QLabel(tr("The changes are applied without restarting it."), objectName="dim"))
        layout.addWidget(self.warning)
        layout.addWidget(self.box)
        self.name.textChanged.connect(self._check)
        self.form.changed.connect(self._check)
        self._check()

    def settings(self) -> Settings:
        return self.form.settings(self.name.text().strip())

    def _check(self, *_):
        new = self.settings()
        problem = tr("“{name}” already exists. Use another name.", name=new.name) if new.name in self._names else new.problem()
        texts = [t for t in (problem, *self.form.warnings()) if t]
        self.warning.setText("\n".join(texts))
        self.warning.setVisible(bool(texts))
        self.box.button(QDialogButtonBox.Ok).setEnabled(not problem)
