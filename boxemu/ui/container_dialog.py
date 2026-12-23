"""Diálogo «Nuevo contenedor», con recomendaciones según la imagen."""
import threading
from dataclasses import replace

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit, QProgressBar, QPushButton,
                               QSpinBox, QTableWidget, QTabWidget, QVBoxLayout, QWidget)

from .. import recipes
from ..backend import explain
from ..i18n import tr
from ..importer import Cancelled
from ..recipes import RESTART, Mount, NewContainer, Port
from .hub_dialog import HubDialog
from .icons import engine_icon, icon
from .tasks import on_ui, run_async
from .widgets import Expander
from .wizard import Recommended, mode_switch, warning_label


class RowTable(QWidget):
    """Tabla editable: cada fila es una lista de controles."""

    def __init__(self, columns, make_row, read_row, on_change, help_text):
        super().__init__()
        self._make, self._read, self._changed, self._loading = make_row, read_row, on_change, False
        self.table = QTableWidget(0, len(columns))
        self.table.setHorizontalHeaderLabels(columns)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.verticalHeader().hide()
        add, remove = QPushButton(icon("add"), tr("Add")), QPushButton(icon("delete"), tr("Remove"))
        add.clicked.connect(lambda: self._add(None))
        remove.clicked.connect(self._remove)
        self._buttons = add, remove
        bar = QHBoxLayout()
        bar.addWidget(add)
        bar.addWidget(remove)
        bar.addWidget(QLabel(help_text, wordWrap=True), 1)
        layout = QVBoxLayout(self)
        layout.addLayout(bar)
        layout.addWidget(self.table)

    def set_read_only(self):
        for button in self._buttons:
            button.hide()
        for row in range(self.table.rowCount()):
            for column in range(self.table.columnCount()):
                widget = self.table.cellWidget(row, column)
                widget.setReadOnly(True) if hasattr(widget, "setReadOnly") else widget.setEnabled(False)

    def _add(self, value):
        row = self.table.rowCount()
        self.table.insertRow(row)
        for column, widget in enumerate(self._make(value)):
            for signal in ("textChanged", "valueChanged", "toggled", "currentTextChanged"):
                if hasattr(widget, signal):
                    getattr(widget, signal).connect(self._notify)
            self.table.setCellWidget(row, column, widget)
        self._notify()

    def _remove(self):
        row = self.table.currentRow()
        self.table.removeRow(row if row >= 0 else self.table.rowCount() - 1)
        self._notify()

    def _notify(self, *_):
        if not self._loading:
            self._changed()

    def values(self) -> tuple:
        columns = range(self.table.columnCount())
        return tuple(self._read(*(self.table.cellWidget(r, c) for c in columns))
                     for r in range(self.table.rowCount()))

    def set_values(self, values):
        self._loading = True
        self.table.setRowCount(0)
        for value in values:
            self._add(value)
        self._loading = False


def _port_row(p):
    p = p or Port(8080, 80)
    ports = [QSpinBox(minimum=1, maximum=65535, value=n) for n in (p.host, p.inner)]
    proto = QComboBox()
    proto.addItems(["TCP", "UDP"])
    proto.setCurrentText(p.proto.upper())
    return *ports, proto, QCheckBox(tr("This computer only"), checked=p.local)


def _mount_row(m):
    m = m or Mount("", "")
    return (QLineEdit(m.source, placeholderText=tr("name or /folder")),
            QLineEdit(m.target, placeholderText="/ruta"), QCheckBox(tr("Read-only"), checked=m.read_only))


class ContainerDialog(QDialog):
    """hosts: [(ContainerHost, etiqueta, imágenes, contenedores, volúmenes)] ya consultados."""

    switched = Signal()

    def __init__(self, parent, hosts, image="", machines=False):
        super().__init__(parent, windowTitle=tr("New container"))
        self.resize(700, 440)
        self.hosts, self.uuid = hosts, None
        self._cancel, self._working, self._setting = threading.Event(), False, False
        self._touched: set[str] = set()  # apartados que cambió la persona
        self._details, self._secrets = None, {}
        self.tips = NewContainer("", "")

        self.host, self.image, self.name = QComboBox(), QComboBox(editable=True), QLineEdit()
        for entry in hosts:
            self.host.addItem(engine_icon(entry[0].uri), entry[1])
        self.image.setInsertPolicy(QComboBox.NoInsert)
        self.image.lineEdit().setPlaceholderText(tr("Choose one or type its name, for example postgres:17"))
        self.origin = QLabel(textFormat=Qt.PlainText)
        self.command = QLineEdit(placeholderText=tr("The one included in the image"))
        self.restart = QComboBox()
        for key, text in RESTART.items():
            self.restart.addItem(text, key)
        self.memory = QSpinBox(maximum=1 << 20, singleStep=128, suffix=" MB", specialValueText=tr("No limit"))
        self.start = QCheckBox(tr("Start when finished"), checked=True)
        self.ports = RowTable([tr("On this computer"), tr("In the container"), tr("Protocol"), tr("Access")], _port_row,
                              lambda h, i, p, l: Port(h.value(), i.value(), p.currentText().lower(),
                                                      l.isChecked()),
                              lambda: self._edited("ports"), tr("Connects a port on the computer to the container."))
        self.mounts = RowTable([tr("Volume or folder"), tr("Path in the container"), tr("Access")], _mount_row,
                               lambda s, t, r: Mount(s.text().strip(), t.text().strip(), r.isChecked()),
                               lambda: self._edited("mounts"), tr("What is saved here is kept."))
        self.env = RowTable([tr("Variable"), tr("Value")], lambda v: (QLineEdit((v or ("", ""))[0]),
                                                              QLineEdit((v or ("", ""))[1])),
                            lambda k, v: (k.text().strip(), v.text()), lambda: self._edited("env"),
                            tr("Anyone with access to Docker can read these values."))
        self.panel, self.warning = Recommended({}), warning_label()
        self.panel.apply.clicked.connect(self._apply)

        search = QPushButton(icon("show"), "Docker Hub…", autoDefault=False)
        search.clicked.connect(self._search)
        self.picker = QWidget()
        row = QHBoxLayout(self.picker)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.image, 1)
        row.addWidget(search)
        top, general = QFormLayout(), QWidget()
        for label, widget in ((tr("Connection:"), self.host), (tr("Image:"), self.picker), ("", self.origin),
                              (tr("Name:"), self.name)):
            top.addRow(label, widget)
        form = QFormLayout(general)
        for label, widget in ((tr("Command:"), self.command), (tr("Automatic restart:"), self.restart),
                              (tr("Memory limit:"), self.memory), ("", self.start)):
            form.addRow(label, widget)
        self.tabs = QTabWidget()
        for widget, name, title in ((general, "general", tr("General")), (self.ports, "network", tr("Ports")),
                                    (self.mounts, "storage", tr("Volumes")), (self.env, "notes", tr("Variables"))):
            self.tabs.addTab(widget, icon(name), title)
        self.status, self.bar = QLabel(wordWrap=True, textFormat=Qt.PlainText), QProgressBar(visible=False)
        self.box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = self.box.button(QDialogButtonBox.Ok)
        self.ok.setProperty("primary", True)
        self.start.toggled.connect(lambda on: self.ok.setText(tr("Create and start") if on else tr("Create")))
        self.ok.setText(tr("Create and start"))
        self.more = Expander(tr("Change ports, volumes, variables and more"), self.tabs)
        self.more.toggled.connect(lambda on: self.resize(self.width(), max(self.height(), 680) if on else 440))
        self.box.accepted.connect(self._create)
        self.box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        self.mode = mode_switch(self, "container", machines)
        layout.addWidget(self.mode)
        layout.addLayout(top)
        layout.addWidget(self.panel)
        layout.addWidget(self.more)
        layout.addWidget(self.tabs, 1)
        layout.addStretch()
        for widget in (self.warning, self.status, self.bar, self.box):
            layout.addWidget(widget)

        self._timer = QTimer(self, singleShot=True, interval=300)
        self._timer.timeout.connect(self._inspect)
        self.host.currentIndexChanged.connect(self._host_changed)
        self.image.editTextChanged.connect(self._image_changed)
        self.name.textEdited.connect(self._name_edited)
        self.command.textEdited.connect(lambda: self._edited("command"))
        self.restart.activated.connect(lambda: self._edited("restart"))
        self.memory.valueChanged.connect(lambda: self._edited("memory"))
        self.image.setEditText(image)
        self._host_changed()

    def _search(self):
        dialog = HubDialog(self, self._entry()[0], picking=True)
        dialog.term.setText(recipes.split_image(self.image.currentText().strip())[0])
        dialog.finished.connect(lambda _: dialog.choice and self.image.setEditText(dialog.choice))
        dialog.open()
        dialog.search()

    # --- Datos de la conexión e imagen -------------------------------------------------
    def _entry(self):
        return self.hosts[self.host.currentIndex()]

    def _taken_ports(self):
        return {int(p.split(" ")[0]) for c in self._entry()[3] for p in c.ports if "→" in p}

    def _host_changed(self, *_):
        text, images = self.image.currentText(), self._entry()[2]
        self.image.blockSignals(True)
        self.image.clear()
        self.image.addItems(images)
        known = {recipes.split_image(i)[0] for i in images}
        for name, recipe in recipes.RECIPES.items():
            if name not in known:
                self.image.addItem(f"{name}:{recipe.tag}")
        self.image.setEditText(text)
        self.image.blockSignals(False)
        self._image_changed()

    def _image_changed(self, *_):
        self._details = None
        image = self.image.currentText().strip()
        self.origin.setText("" if not image else tr("Downloaded") if image in self._entry()[2]
                            else tr("It will be downloaded from the internet when the container is created"))
        self._recommend()
        self._timer.start()

    def _inspect(self):
        image, host = self.image.currentText().strip(), self._entry()[0]
        if image not in self._entry()[2]:
            return

        def show(details):
            if image == self.image.currentText().strip():
                self._details = details
                self._recommend()
        run_async(lambda: host.image_details(image), show, lambda exc: self.status.setText(explain(exc)))

    # --- Recomendaciones -----------------------------------------------------------------
    def _name_edited(self, *_):
        self._touched.add("name")
        self._recommend()

    def _edited(self, field):
        if not self._setting:
            self._touched.add(field)
            self._check()

    def _recommend(self):
        image, names = self.image.currentText().strip(), {c.name for c in self._entry()[3]}
        name = self.name.text().strip() if "name" in self._touched else (
            recipes.suggest_name(image, names) if image else "")
        self.tips, why = recipes.recommend(image, name, self._details, self._taken_ports())
        # La contraseña propuesta no debe cambiar mientras se escribe.
        self.tips = replace(self.tips, env=tuple((k, self._secrets.setdefault(k, v)) for k, v in self.tips.env))
        recipe = recipes.recipe_for(image)
        self.panel.setVisible(bool(why))
        self.panel.title.setText(tr("Recommended for {value}", value=recipe.label if recipe else image))
        self.panel.text.setText("\n".join(why))
        self._fill(self._touched)

    def _fill(self, keep):
        self._setting = True
        t = self.tips
        for field, show in (("name", lambda: self.name.setText(t.name)),
                            ("ports", lambda: self.ports.set_values(t.ports)),
                            ("mounts", lambda: self.mounts.set_values(t.mounts)),
                            ("env", lambda: self.env.set_values(t.env)),
                            ("command", lambda: self.command.setText(t.command)),
                            ("restart", lambda: self.restart.setCurrentIndex(self.restart.findData(t.restart))),
                            ("memory", lambda: self.memory.setValue(t.memory))):
            if field not in keep:
                show()
        self._setting = False
        self._check()

    def _apply(self):
        self._touched &= {"name"}
        self._fill(self._touched)

    def spec(self) -> NewContainer:
        return NewContainer(self.name.text().strip(), self.image.currentText().strip(), self.ports.values(),
                            self.mounts.values(), self.env.values(), self.command.text().strip(),
                            self.restart.currentData(), self.memory.value(), self.start.isChecked())

    def _check(self):
        spec = self.spec()
        self.panel.apply.setVisible(replace(self.tips, start=spec.start) != spec)
        self.ok.setEnabled(bool(spec.image and spec.name) and not self._working)
        texts = recipes.warnings(spec, self._taken_ports(), {c.name for c in self._entry()[3]},
                                 self._entry()[4], self._details) if spec.image else []
        self.warning.setText("\n".join(texts))
        self.warning.setVisible(bool(texts))

    # --- Crear -------------------------------------------------------------------------------
    def _create(self):
        spec, host = self.spec(), self._entry()[0]
        self.spec_host = host
        if problem := spec.problem():
            self.status.setText(problem)
            return
        self._busy(True)
        self.status.setText(tr("Creating the container…") if spec.image in self._entry()[2] else
                            tr("Downloading the image… It may take several minutes."))
        progress = lambda value: on_ui(lambda: self.bar.setValue(int(value)))
        run_async(lambda: host.create(spec, progress, self._cancel.is_set), self._done, self._failed)

    def _busy(self, on):
        self._working = on
        self._cancel.clear()
        self.bar.setValue(0)
        self.bar.setVisible(on)
        for widget in (self.mode, self.host, self.picker, self.name, self.panel, self.tabs, self.ok):
            widget.setEnabled(not on)

    def _done(self, uuid):
        self._working, self.uuid = False, uuid
        self.accept()

    def _failed(self, exc):
        self._busy(False)
        if isinstance(exc, Cancelled):
            return super().reject()
        self.status.setText(explain(exc))

    def reject(self):
        if self._working:
            self.status.setText(tr("Cancelling…"))
            self._cancel.set()
        else:
            super().reject()
