"""Formularios de «Discos e imágenes»: disco nuevo y restaurar la copia de un volumen, con todo a la vista."""
import os
import re
from functools import partial
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QSpinBox, QVBoxLayout)

from .. import disks
from ..backend import BackendError, explain
from ..container_files import CIFS, FOLDER, NFS, PLAIN, NewVolume
from ..i18n import tr
from ..storage import HOT, place_problem, unreachable
from .icons import engine_icon
from .tasks import run_async
from .widgets import grow_to_fit
from .wizard import FilePicker, IsoPicker, warning_label


def short(folder) -> str:
    home = str(Path.home())
    return "~" + folder[len(home):] if folder == home or folder.startswith(home + "/") else folder


class PlaceCombo(QComboBox):
    """Dónde guardar: cada ubicación con su carpeta. note avisa de las que comparten el espacio libre."""

    def __init__(self):
        super().__init__()
        self.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(24)
        self.note = QLabel(wordWrap=True, textFormat=Qt.PlainText, objectName="dim")
        self.note.hide()

    def fill(self, space):
        self.clear()
        folders, drives = getattr(space, "folders", {}), getattr(space, "drives", {})
        for name, free in space.items():
            title = f"{name} — {short(folders[name])}" if folders.get(name) else name
            self.addItem(tr("{pool} ({free} GB free)", pool=title, free=free) if free else title, name)
            self.setItemData(self.count() - 1, folders.get(name, ""), Qt.ToolTipRole)
        shared = [names for d in dict.fromkeys(filter(None, drives.values())) if len(names := [n for n in space if drives.get(n) == d]) > 1]
        self.note.setText("\n".join(tr("On the same drive, so they share the free space: {names}", names=", ".join(names)) for names in shared))
        self.note.setVisible(bool(shared))


class _Form(QDialog):
    """hosts: [(conexión, etiqueta)]."""

    def __init__(self, parent, title, hosts, action):
        super().__init__(parent, windowTitle=title)
        self.setMinimumWidth(580)
        self.hosts, self.name, self.where = hosts, QLineEdit(), QComboBox()
        for host, label in hosts:
            self.where.addItem(engine_icon(host.uri), label)
        self.warning = warning_label()
        self.form = QFormLayout()
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = box.button(QDialogButtonBox.Ok)
        self.ok.setText(action)
        self.ok.setProperty("primary", True)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(self.form)
        layout.addWidget(self.warning)
        layout.addStretch()
        layout.addWidget(box)

    def host(self):
        return self.hosts[self.where.currentIndex()][0]

    def _finish(self):
        """Tras añadir los campos: con una sola conexión no hay nada que elegir."""
        self.form.addRow(tr("Connection:"), self.where)
        self.form.setRowVisible(self.where, len(self.hosts) > 1)
        self.name.textChanged.connect(self._sync)
        self.name.setFocus()

    def _tell(self, text, valid):
        self.warning.setText(text)
        self.warning.setVisible(bool(text))
        self.ok.setEnabled(valid)
        QTimer.singleShot(0, self, partial(grow_to_fit, self))


class DiskForm(_Form):
    """Crear un disco, o cambiar uno. taken: {(uri, ubicación, archivo)} que ya existen. edit: Medium. machine: la única a la que puede ir."""

    def __init__(self, parent, hosts, taken=(), edit=None, machine=None):
        super().__init__(parent, tr("Edit “{name}”", name=edit.name) if edit else tr("New disk"), hosts, tr("Save") if edit else tr("Create"))
        self.edit, self.machine, self._owners, self._filled = edit, machine, [], False
        self.taken, self._known = set(taken) - ({(edit.uri, edit.place, edit.name)} if edit else set()), {}  # _known: {uri: ({ubicación: GB libres}, máquinas, problema)}
        self.size, self.pool, self.format, self.full = QSpinBox(minimum=1, maximum=65536, value=20), PlaceCombo(), QComboBox(), QCheckBox(
            tr("Reserve all the space now"))
        self.vm, self.bus = QComboBox(), QComboBox()
        self.format_help, self.full_help = (QLabel(wordWrap=True, textFormat=Qt.PlainText) for _ in range(2))
        self.format.addItem(tr("qcow2 (recommended)"), "qcow2")
        self.format.addItem("raw", "raw")
        for key, text in (("", tr("Automatic")), ("virtio", tr("VirtIO: the fastest; Windows needs its drivers")),
                          ("sata", tr("SATA: works with almost any system")), ("usb", "USB")):
            self.bus.addItem(text, key)
        for label, widget in ((tr("Name:"), self.name), (tr("Maximum size (GB):"), self.size), ("", self.full), ("", self.full_help),
                              (tr("Format:"), self.format), ("", self.format_help)):
            self.form.addRow(label, widget)
        self._finish()
        for label, widget in ((tr("Save in:"), self.pool), ("", self.pool.note), (tr("Connect to machine:"), self.vm), (tr("Connector:"), self.bus)):
            self.form.addRow(label, widget)
        self.where.currentIndexChanged.connect(self._ask)
        for signal in (self.pool.currentIndexChanged, self.size.valueChanged, self.format.currentIndexChanged, self.full.toggled,
                       self.vm.currentIndexChanged, self.bus.currentIndexChanged):
            signal.connect(self._sync)
        if edit:
            self._gib = -(-edit.capacity // 2**30)
            self.name.setText(Path(edit.name).stem)
            self.size.setRange(self._gib, max(65536, self._gib))
            self.size.setValue(self._gib)
            if self.format.findData(edit.format) < 0:
                self.format.addItem(edit.format, edit.format)
            self.format.setCurrentIndex(self.format.findData(edit.format))
            self.form.setRowVisible(self.full, False)
        if machine:
            self.form.setRowVisible(self.vm, False)
            self.name.setText(tr("{name}-data", name=machine.name))
            self.name.selectAll()
        self._ask()

    def _ask(self, *_):
        """Se consulta aparte: una conexión remota puede tardar."""
        host = self.host()
        if host.uri not in self._known:
            run_async(lambda: (host.pool_space(), sorted((v for v in host.list_vms() if v.is_qemu), key=lambda v: v.name.lower()), ""),
                      partial(self._found, host.uri), lambda exc: self._found(host.uri, ({}, [], explain(exc))))
        self._fill()

    def _found(self, uri, known):
        self._known[uri] = known
        if uri == self.host().uri:
            self._fill()

    def _fill(self):
        space, vms, _ = self._known.get(self.host().uri, ({}, [], ""))
        for combo in (self.pool, self.vm):
            combo.blockSignals(True)
            combo.clear()
        self.pool.fill(space)
        if self.machine:
            vms = [self.machine]
        else:
            self.vm.addItem(tr("None for now"), None)
        for vm in vms:
            self.vm.addItem(vm.name, vm)
        if self.edit and space and not self._filled:
            self._filled = True
            self._owners = [v for v in vms if any(d.source == self.edit.id for d in v.config.disks)]
            self.pool.setCurrentIndex(self.pool.findData(self.edit.place))
            if len(self._owners) == 1:
                self.vm.setCurrentIndex(vms.index(self._owners[0]) + 1)
            self._bus = next((d.bus for v in self._owners[:1] for d in v.config.disks if d.source == self.edit.id), "")
            if self.bus.findData(self._bus) < 0:
                self.bus.addItem(self._bus.upper(), self._bus)
            self.bus.setCurrentIndex(self.bus.findData(self._bus))
        for combo in (self.pool, self.vm):
            combo.blockSignals(False)
        self._sync()

    def _file(self) -> str:
        """Como lo nombra Host.create_disk si no hay otro igual."""
        return re.sub(r"[/\s]+", "-", self.name.text().strip()) + (
            Path(self.edit.name).suffix if self.edit and self.format.currentData() == self.edit.format else "." + self.format.currentData())

    def _sync(self, *_):
        uri, pool, vm, full = self.host().uri, self.pool.currentData(), self.vm.currentData(), self.full.isChecked()
        raw = self.format.currentData() == "raw"
        self.pool.setEnabled(self.pool.count() > 1)
        self.form.setRowVisible(self.bus, vm is not None)
        self.full_help.setText(tr("It takes up its full size from the start, so it never runs out of room.") if full else
                               tr("It grows as it is used: it does not take up all that space from the start."))
        self.format_help.setText(tr("Somewhat faster and easy to use in other programs, but the machine that uses it cannot have snapshots.") if raw
                                 else tr("Allows the machine to have snapshots."))
        if uri not in self._known:
            return self._tell(tr("Querying…"), False)
        space, _, problem = self._known[uri]
        if pool is None:
            return self._tell(problem or tr("There is no active storage pool on this connection."), False)
        if self.edit:
            return self._sync_edit(space, vm, raw)
        named, free = bool(self.name.text().strip()), space[pool]
        if named and (uri, pool, self._file()) in self.taken:
            return self._tell(tr("There is already a disk with that name."), False)
        short = free and self.size.value() > free
        if short and full:
            return self._tell(tr("It does not fit: only {free} GB are free.", free=free), False)
        self._tell("\n".join(filter(None, (
            short and tr("Only {free_disk} GB are free: the disk will not be able to fill up.", free_disk=free),
            vm and raw and tr("“{name}” will no longer be able to have snapshots.", name=vm.name),
            vm and vm.active and self._when_seen(vm)))), named)

    def _when_seen(self, vm) -> str:
        bus = self.bus.currentData() or vm.config.usual_bus
        return tr("“{name}” is running: it will see the disk right away.", name=vm.name) if bus in HOT else tr(
            "“{name}” is running: it will see the disk the next time it starts. With the VirtIO or USB connector, right away.", name=vm.name)

    def _locked(self) -> str:
        """Por qué solo se puede agrandar, o vacío."""
        derived = set(self.edit.used_by) - {v.name for v in self._owners}
        busy = next((v for v in self._owners if v.active), None)
        snaps = next((v for v in self._owners if v.snapshots), None)
        return (tr("Other disks derive from this one: it cannot be changed.") if derived else
                tr("“{name}” is running: until you shut it down, the disk can only be enlarged.", name=busy.name) if busy else
                tr("“{name}” has snapshots, which would stop working: the disk can only be enlarged.", name=snaps.name) if snaps else "")

    def copies(self) -> bool:
        """Cambiar de formato o de lugar es hacer otro y borrar este: tarda. El nombre también, donde no se puede escribir."""
        renamed = self._file() != self.edit.name and not (self.host().local and os.access(Path(self.edit.id).parent, os.W_OK))
        return renamed or self.format.currentData() != self.edit.format or self.pool.currentData() != self.edit.place

    def _sync_edit(self, space, vm, raw):
        locked, shared = self._locked(), len(self._owners) > 1
        for field in (self.name, self.format, self.vm, self.bus, self.pool):
            field.setEnabled(not locked and not (shared and field in (self.vm, self.bus)) and (field is not self.pool or self.pool.count() > 1))
        self.full_help.setText(tr("It can only grow. Afterwards, enlarge the partition inside the guest system."))
        free, copies = space[self.pool.currentData()], self.copies()
        need = -(-self.edit.size // 2**30)
        if (self.host().uri, self.pool.currentData(), self._file()) in self.taken:
            return self._tell(tr("There is already a disk with that name."), False)
        if copies and free and need > free:
            return self._tell(tr("It does not fit: only {free} GB are free.", free=free), False)
        same = self._owners == ([vm] if vm else [])
        self._tell("\n".join(filter(None, (
            locked, shared and tr("Several machines use this disk. Change it in the settings of each one."),
            copies and tr("The whole disk is copied, and the previous one is deleted at the end. It may take a while."),
            vm and raw and (not same or self.edit.format != "raw") and tr("“{name}” will no longer be able to have snapshots.", name=vm.name),
            self._owners and not shared and not same and tr("“{name}” will no longer have this disk. If its system is there, it will not start.",
                                                            name=self._owners[0].name),
            vm and same and self.bus.currentData() != self._bus and tr("If the system is on this disk, it may not start with another connector: "
                                                                       "you can come back and undo it."),
            vm and not same and vm.active and tr("“{name}” is running: it will see the disk the next time it starts.", name=vm.name)))),
            bool(self.name.text().strip()) and bool(self.changes()))

    def owner_key(self):
        return self._owners[0].key if self._owners else None

    def changes(self) -> dict:
        """Los argumentos de Host.edit_disk que cambian."""
        vm, was = self.vm.currentData(), self._owners[0].uuid if self._owners else ""
        uuid, bus = vm.uuid if vm else "", self.bus.currentData()
        found = {"stem": self.name.text().strip() if self.name.text().strip() != Path(self.edit.name).stem else "",
                 "fmt": self.format.currentData() if self.format.currentData() != self.edit.format else "",
                 "pool": self.pool.currentData() if self.pool.currentData() != self.edit.place else "",
                 "gib": self.size.value() if self.size.value() > self._gib else 0,
                 "bus": bus if uuid and (uuid != was or bus != self._bus) else ""}
        found = {k: v for k, v in found.items() if v}
        return found | ({"owner": uuid} if uuid != was and len(self._owners) < 2 else {})

    def values(self) -> dict:
        """Los argumentos de Host.new_disk."""
        vm = self.vm.currentData()
        return {"stem": self.name.text().strip(), "gib": self.size.value(), "pool": self.pool.currentData(), "fmt": self.format.currentData(),
                "full": self.full.isChecked(), "uuid": vm.uuid if vm else "", "bus": self.bus.currentData() if vm else ""}


class IsoForm(_Form):
    """Añadir una imagen de disco óptico: un archivo o una del catálogo. taken: {(uri, ubicación, archivo)}."""

    def __init__(self, parent, hosts, taken=()):
        super().__init__(parent, tr("Add an ISO image"), hosts, tr("Add"))
        self.taken, self._known, self._guess = set(taken), {}, ""
        self.iso, self.pool = IsoPicker(), PlaceCombo()
        self.iso.offers_only = False
        self.move = QCheckBox(tr("Move it instead of copying it"))
        self.move.setToolTip(tr("It will no longer be in its current folder, and it does not take up twice the space."))
        self.form.addRow(tr("ISO image:"), self.iso)
        self.form.addRow("", self.move)
        self.form.addRow(tr("Name:"), self.name)
        self._finish()
        self.form.addRow(tr("Save in:"), self.pool)
        self.form.addRow("", self.pool.note)
        self.where.currentIndexChanged.connect(self._ask)
        self.pool.currentIndexChanged.connect(self._sync)
        self.iso.edit.textChanged.connect(self._chosen)
        self._ask()

    def _ask(self, *_):
        host = self.host()
        if host.uri not in self._known:
            run_async(lambda: (host.pool_space(), ""), partial(self._found, host.uri),
                      lambda exc: self._found(host.uri, ({}, explain(exc))))
        self._fill()

    def _found(self, uri, known):
        self._known[uri] = known
        if uri == self.host().uri:
            self._fill()

    def _fill(self):
        self.pool.blockSignals(True)
        self.pool.fill(self._known.get(self.host().uri, ({}, ""))[0])
        self.pool.blockSignals(False)
        self._sync()

    def _chosen(self, *_):
        path = self.iso.edit.text().strip()
        if self.name.text() == self._guess:  # no lo escribió la persona
            self._guess = Path(path).stem
            self.name.setText(self._guess)
        self.move.setChecked(bool(self.iso.pending()))  # recién descargada, no hace falta tenerla dos veces
        self._sync()

    def _sync(self, *_):
        uri, pool, path = self.host().uri, self.pool.currentData(), self.iso.edit.text().strip()
        pending = self.iso.pending()
        self.pool.setEnabled(self.pool.count() > 1)
        if uri not in self._known:
            return self._tell(tr("Querying…"), False)
        space, problem = self._known[uri]
        if pool is None:
            return self._tell(problem or tr("There is no active storage pool on this connection."), False)
        if not path:
            return self._tell("", False)
        if not pending and not Path(path).is_file():
            return self._tell(tr("That file does not exist."), False)
        if (uri, pool, re.sub(r"[/\s]+", "-", self.name.text().strip()) + ".iso") in self.taken:
            return self._tell(tr("There is already an image with that name."), False)
        need, free = (pending.size if pending else Path(path).stat().st_size) / 2**30, space[pool]
        if free and need > free:
            return self._tell(tr("It does not fit: only {free} GB are free.", free=free), False)
        self._tell(tr("It will be downloaded first.") if pending else "", bool(self.name.text().strip()))

    def values(self) -> tuple:
        """(conexión, imagen del catálogo o None, argumentos de Host.add_iso)."""
        return self.host(), self.iso.pending(), {"source": self.iso.edit.text().strip(), "pool": self.pool.currentData(),
                                                 "name": self.name.text().strip(), "move": self.move.isChecked()}


class VolumeForm(_Form):
    """taken: {(uri, volumen)} que ya existen."""

    def __init__(self, parent, hosts, taken=()):
        super().__init__(parent, tr("New volume"), hosts, tr("Create"))
        self.taken, self.kind, self.help = set(taken), QComboBox(), QLabel(wordWrap=True, textFormat=Qt.PlainText)
        for key, text in ((PLAIN, tr("Normal")), (FOLDER, tr("A folder of this computer")), (NFS, tr("Network folder (NFS)")),
                          (CIFS, tr("Windows shared folder (SMB)"))):
            self.kind.addItem(text, key)
        self.folder, self.server, self.path = FolderPicker(), QLineEdit(placeholderText="192.168.1.10"), QLineEdit()
        self.user, self.password = QLineEdit(placeholderText=tr("Guest")), QLineEdit(echoMode=QLineEdit.Password)
        self.form.addRow(tr("Name:"), self.name)
        self.form.addRow(tr("Where it is kept:"), self.kind)
        self.form.addRow("", self.help)
        for label, widget in ((tr("Folder:"), self.folder), (tr("Server:"), self.server), (tr("Shared folder:"), self.path),
                              (tr("User:"), self.user), (tr("Password:"), self.password)):
            self.form.addRow(label, widget)
        self._finish()
        for signal in (self.where.currentIndexChanged, self.kind.currentIndexChanged, self.folder.edit.textChanged, self.server.textChanged,
                       self.path.textChanged, self.user.textChanged, self.password.textChanged):
            signal.connect(self._sync)
        self._sync()

    def spec(self) -> NewVolume:
        kind = self.kind.currentData()
        smb = kind == CIFS
        return NewVolume(self.name.text().strip(), kind, self.server.text().strip() if kind in (NFS, CIFS) else "",
                         self.folder.edit.text().strip() if kind == FOLDER else self.path.text().strip() if kind != PLAIN else "",
                         self.user.text().strip() if smb else "", self.password.text() if smb else "")

    def _sync(self, *_):
        kind, spec = self.kind.currentData(), self.spec()
        for field, on in ((self.folder, kind == FOLDER), (self.server, kind in (NFS, CIFS)), (self.path, kind in (NFS, CIFS)),
                          (self.user, kind == CIFS), (self.password, kind == CIFS)):
            self.form.setRowVisible(field, on)
        self.path.setPlaceholderText("/export/data" if kind == NFS else tr("documents"))
        self.help.setText({PLAIN: tr("The engine keeps it and manages its space."),
                           FOLDER: tr("What the containers save is in that folder, and deleting the volume does not delete it."),
                           NFS: tr("The files are on another computer or a NAS. Deleting the volume does not delete them."),
                           CIFS: tr("The files are on another computer. The engine keeps the password unencrypted: use a user with few permissions.")}[kind])
        exists = (self.host().uri, spec.name) in self.taken
        problem = tr("There is already a volume with that name.") if exists else spec.problem()
        self._tell(problem if spec.name else "", not problem)


class CopyForm(_Form):
    """Otro nombre u otro lugar para algo que ya existe. keep: texto de la casilla para conservar el original, o vacío.

    places: {ubicación: GB libres}, si se puede elegir. taken: función (conexión, ubicación, nombre) → si ya existe.
    """

    def __init__(self, parent, title, hosts, name, action, taken, note="", keep="", keep_only="", places=None, place="", switch=""):
        super().__init__(parent, title, hosts, action)
        self._home = hosts[0][0].uri
        self.taken, self._was, self.pool, self.keep = taken, (hosts[0][0].uri, place, name), PlaceCombo(), QCheckBox(keep)
        self.pool.fill(places or {})
        self.pool.setCurrentIndex(max(0, self.pool.findData(place)))
        self.name.setText(name)
        self.form.addRow(tr("Name:"), self.name)
        self.form.addRow("", self.keep)
        self.form.setRowVisible(self.keep, bool(keep))
        self.keep.setChecked(bool(keep_only))
        self.keep.setEnabled(not keep_only)
        self.switch = QCheckBox(switch, checked=bool(switch))
        self.form.addRow("", self.switch)
        self.form.setRowVisible(self.switch, bool(switch))
        self._finish()
        self.form.addRow(tr("Save in:"), self.pool)
        self.form.addRow("", self.pool.note)
        self.form.setRowVisible(self.pool, self.pool.count() > 1)
        self.form.setRowVisible(self.pool.note, self.pool.count() > 1 and bool(self.pool.note.text()))
        self.notes, self.about = (note, keep_only), QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.form.addRow("", self.about)
        self.where.currentIndexChanged.connect(self._sync)
        self.pool.currentIndexChanged.connect(self._sync)
        self.switch.toggled.connect(self._sync)
        self._sync()

    def _sync(self, *_):
        now = self.host().uri, self.pool.currentData() or "", self.name.text().strip()
        self.switch.setEnabled(now[0] == self._home)
        self.about.setText("\n".join(filter(None, self.notes[:1] if self.switches() else self.notes)))
        exists = now != self._was and self.taken(*now)
        self._tell(tr("There is already another with that name.") if exists else "", bool(now[2]) and now != self._was and not exists)

    def switches(self) -> bool:
        return self.switch.isEnabled() and bool(self.switch.text()) and self.switch.isChecked()

    def values(self) -> tuple:
        """(conexión, nombre, ubicación, si se conserva)."""
        return self.host(), self.name.text().strip(), self.pool.currentData() or "", self.keep.isChecked()


class ImportForm(_Form):
    """Traer un disco de otra carpeta o de otro programa. places: {uri: {ubicación: GB libres}}."""

    def __init__(self, parent, hosts, taken, places):
        super().__init__(parent, tr("Import a disk"), hosts, tr("Import"))
        self.taken, self.places, self._guess = taken, places, ""
        self.file, self.pool, self.format = FilePicker(tr("Choose disk"), disks.FILTER), PlaceCombo(), QComboBox()
        self.format.addItem(tr("qcow2 (recommended)"), "qcow2")
        self.format.addItem("raw", "raw")
        self.form.addRow(tr("File:"), self.file)
        self.form.addRow("", QLabel(tr("A copy is made, converted if needed. The original is not touched."), wordWrap=True, textFormat=Qt.PlainText))
        self.form.addRow(tr("Name:"), self.name)
        self.form.addRow(tr("Format:"), self.format)
        self._finish()
        self.form.addRow(tr("Save in:"), self.pool)
        self.form.addRow("", self.pool.note)
        self.where.currentIndexChanged.connect(self._fill)
        self.format.currentIndexChanged.connect(self._sync)
        self.pool.currentIndexChanged.connect(self._sync)
        self.file.edit.textChanged.connect(self._chosen)
        self._fill()

    def _fill(self, *_):
        self.pool.fill(self.places[self.host().uri])
        self.pool.setEnabled(self.pool.count() > 1)
        self._sync()

    def _chosen(self, text):
        if self.name.text() == self._guess:
            self._guess = Path(text.strip()).stem
            self.name.setText(self._guess)
        self._sync()

    def _sync(self, *_):
        path, name = self.file.edit.text().strip(), self.name.text().strip()
        problem = ""
        if path:
            try:
                disks.probe(path)
            except BackendError as exc:
                problem = str(exc)
        if not problem and name and self.taken(self.host().uri, self.pool.currentData(), f"{name}.{self.format.currentData()}"):
            problem = tr("There is already a disk with that name.")
        self._tell(problem, bool(path and name and self.pool.count()) and not problem)

    def values(self) -> tuple:
        """(conexión, argumentos de Host.import_disk)."""
        return self.host(), {"source": self.file.edit.text().strip(), "stem": self.name.text().strip(), "pool": self.pool.currentData(),
                             "fmt": self.format.currentData()}


class PlaceForm(_Form):
    """Añadir una ubicación, o cambiarle el nombre. taken: {(uri, nombre)}. folders: {(uri, carpeta): nombre}."""

    def __init__(self, parent, hosts, taken=(), folders=None, edit=None):
        super().__init__(parent, tr("Edit “{name}”", name=edit.name) if edit else tr("Add location"), hosts, tr("Save") if edit else tr("Add"))
        self.taken, self.folders, self.edit, self._guess = set(taken), folders or {}, edit, ""
        self.folder = FolderPicker()
        self.form.addRow(tr("Folder:"), self.folder)
        self.form.addRow("", QLabel(tr("Its files stay as they are: BoxEmu shows the disks and ISO images it already has and can save more there."),
                                    wordWrap=True, textFormat=Qt.PlainText))
        self.form.addRow(tr("Name:"), self.name)
        if edit:
            self.folder.edit.setText(edit.place)
            self.folder.setEnabled(False)
            self.name.setText(edit.name)
        self._finish()
        self.folder.edit.textChanged.connect(self._chosen)
        self.where.currentIndexChanged.connect(self._sync)
        self._sync()

    def _chosen(self, text):
        if self.name.text() == self._guess:  # no lo escribió la persona
            self._guess = Path(text.strip()).name
            self.name.setText(self._guess)
        self._sync()

    def _sync(self, *_):
        host, name, folder = self.host(), self.name.text().strip(), self.folder.edit.text().strip()
        self.folder.button.setEnabled(host.local)
        if self.edit:
            other = name != self.edit.name and (host.uri, name) in self.taken
            return self._tell(tr("There is already a location with that name.") if other else "", bool(name) and name != self.edit.name and not other)
        problem = place_problem(folder, host.local) if folder else ""
        clean = os.path.normpath(folder) if folder else ""
        problem = problem or (tr("That folder is already the location “{name}”.", name=self.folders[host.uri, clean]) if (
            host.uri, clean) in self.folders else tr("There is already a location with that name.") if (host.uri, name) in self.taken else tr(
            "You do not have permission to write in that folder.") if folder and host.session and host.local and not os.access(clean, os.W_OK) else "")
        closed = unreachable(clean) if folder and not problem and host.local and not host.session else ""
        self._tell(problem or closed and tr("The machines of this connection may not be able to enter {folder}: other users have no access to it. "
                                            "With a folder of yours, the user connection is better.", folder=closed), bool(folder and name) and not problem)


class FolderPicker(FilePicker):
    def __init__(self):
        super().__init__(tr("Choose the folder."), "")

    def _browse(self, title, _pattern):
        if path := QFileDialog.getExistingDirectory(self, title, self.edit.text()):
            self.edit.setText(path)


class OutsideDiskForm(_Form):
    """Disco nuevo en VirtualBox o en Proxmox; cambiar uno (edit): tamaño, sitio y, en VirtualBox, nombre; o copiarlo (copy)."""

    def __init__(self, parent, host, label, edit=None, copy=None):
        super().__init__(parent, tr("Edit “{name}”", name=edit.name) if edit else tr("Duplicate “{name}”", name=copy.name) if copy else tr("New disk"),
                         [(host, label)], tr("Save") if edit else tr("Duplicate") if copy else tr("Create"))
        self.copy = copy
        self.edit, self._vbox, self._known, self._problem = edit, host.disk_form == "vbox", None, ""
        self.size, self.full, self.vm = QSpinBox(minimum=1, maximum=65536, value=20), QCheckBox(tr("Reserve all the space now")), QComboBox()
        self.folder, self.store, self.mount = FolderPicker(), QComboBox(), QLineEdit("/mnt/data")
        help = QLabel(tr("It can only grow. Afterwards, enlarge the partition inside the guest system."), wordWrap=True, textFormat=Qt.PlainText)
        for label, widget in ((tr("Name:"), self.name), (tr("Maximum size (GB):"), self.size), ("", self.full), ("", help), (tr("Save in:"), self.folder),
                              (tr("Connect to machine:"), self.vm), (tr("Save it in:"), self.store), (tr("Path in the container:"), self.mount)):
            self.form.addRow(label, widget)
        self._finish()
        for widget, shown in ((self.name, edit or self._vbox), (self.size, not copy), (self.full, self._vbox and not edit and not copy), (help, edit), (self.folder, self._vbox),
                              (self.vm, not edit and not (copy and self._vbox)), (self.store, not self._vbox), (self.mount, False)):
            self.form.setRowVisible(widget, bool(shown))
        if copy:
            self.name.setText(tr("{name}-copy", name=Path(copy.name).stem))
            self.size.setValue(max(1, -(-copy.capacity // 2**30)))
        if edit:
            self._gib = -(-edit.capacity // 2**30)
            self.name.setText(Path(edit.name).stem if self._vbox else edit.name)
            self.name.setEnabled(self._vbox)  # en Proxmox lo pone el servidor
            if self._vbox:
                self.folder.edit.setText(str(Path(edit.id).parent))
            self.size.setEnabled(edit.grows)
            self.size.setRange(self._gib, max(65536, self._gib))
            self.size.setValue(self._gib)
        self.vm.currentIndexChanged.connect(self._machine)
        self.size.valueChanged.connect(self._sync)
        self.store.currentIndexChanged.connect(self._sync)
        for field in (self.mount, self.folder.edit):
            field.textChanged.connect(self._sync)
        self._sync()
        if not edit or not self._vbox:
            run_async(host.disk_targets, self._found, self._failed)

    def _failed(self, exc):
        self._problem = explain(exc)
        self._sync()

    def _found(self, known):
        vms, self._known = known
        if self._vbox:
            self.folder.edit.setText(str(Path(self.copy.id).parent) if self.copy else self._known)
            self.vm.addItem(tr("None for now"), None)
        if self.edit:
            node = self.edit.id.partition("|")[0]
            vms = [v for v in vms if v.node == node and v.name in self.edit.used_by]
        if self.copy and not self._vbox:  # Proxmox solo copia discos de máquinas, y dentro del mismo nodo
            vms = [v for v in vms if not v.container and v.node == self.copy.id.partition("|")[0]]
        for vm in sorted(vms, key=lambda v: v.name.lower()):
            self.vm.addItem(vm.name, vm)
            if self.copy and vm.name in (*self.copy.used_by, self.copy.spare):
                self.vm.setCurrentIndex(self.vm.count() - 1)
        self._machine()

    def _machine(self, *_):
        vm = self.vm.currentData()
        if not self._vbox and vm:
            self.store.clear()
            for s in self._known.get(vm.node, ()):
                if ("rootdir" if vm.container else "images") in s.content:
                    self.store.addItem(tr("{pool} ({free} GB free)", pool=s.name, free=s.free // 2**30), s)
            self.form.setRowVisible(self.mount, vm.container and not self.edit)
            if self.edit:
                self.store.setCurrentIndex(next((i for i in range(self.store.count()) if self.store.itemData(i).name == self.edit.place), -1))
        self._sync()

    def _sync(self, *_):
        if self.edit:
            folder, valid = self.folder.edit.text().strip(), True
            if self._vbox:
                valid = os.path.isdir(folder) and bool(self.name.text().strip())
            return self._tell("" if not self._vbox or os.path.isdir(folder) else tr("Choose the folder."), valid and bool(self.changes()))
        if self._known is None:
            return self._tell(self._problem or tr("Querying…"), False)
        if self._vbox:
            folder = self.folder.edit.text().strip()
            return self._tell("" if os.path.isdir(folder) else tr("Choose the folder."), bool(self.name.text().strip()) and os.path.isdir(folder))
        vm, store = self.vm.currentData(), self.store.currentData()
        if not vm:
            return self._tell(tr("In Proxmox each disk belongs to a machine, and there is none this token can change."), False)
        if not store:
            return self._tell(tr("There is no storage for its disks."), False)
        free = store.free // 2**30
        self._tell(tr("Only {free_disk} GB are free: the disk will not be able to fill up.", free_disk=free) if self.size.value() > free else "",
                   not vm.container or self.mount.text().strip().startswith("/"))

    def changes(self) -> dict:
        """Lo que se cambió, como argumentos de edit_disk; vacío si nada."""
        gib, store = self.size.value() if self.size.value() > self._gib else 0, self.store.currentData()
        if not self._vbox:
            moved = store.name if store and store.name != self.edit.place else ""
            return {"storage": moved, "gib": gib} if moved or gib else {}
        folder, name, old = self.folder.edit.text().strip(), self.name.text().strip(), Path(self.edit.id)
        return {"folder": folder, "name": name, "gib": gib} if gib or name != old.stem or Path(folder) != old.parent else {}

    def moves(self) -> bool:
        """Si hay que copiarlo a otro sitio, que puede tardar."""
        return Path(self.folder.edit.text().strip()) != Path(self.edit.id).parent if self._vbox else bool(self.changes().get("storage"))

    def values(self) -> dict:
        """Los argumentos de new_disk o, si es una copia, de duplicate_disk."""
        vm, store = self.vm.currentData(), self.store.currentData()
        if self.copy:
            return {"folder": self.folder.edit.text().strip(), "name": self.name.text().strip()} if self._vbox else {
                "uuid": vm.uuid, "storage": store.name, "qcow2": store.folder}
        if self._vbox:
            return {"folder": self.folder.edit.text().strip(), "name": self.name.text().strip(), "gib": self.size.value(), "full": self.full.isChecked(),
                    "uuid": vm.uuid if vm else ""}
        return {"uuid": vm.uuid, "storage": store.name, "gib": self.size.value(), "mount": self.mount.text().strip() if vm.container else "",
                "qcow2": store.folder and not vm.container}


class BringForm(_Form):
    """Importar un disco en VirtualBox: una copia en VDI."""

    def __init__(self, parent, host, label):
        super().__init__(parent, tr("Import a disk"), [(host, label)], tr("Import"))
        self._guess, self.file, self.folder = "", FilePicker(tr("Choose disk"), "(*.vdi *.vmdk *.vhd)"), FolderPicker()
        self.form.addRow(tr("File:"), self.file)
        self.form.addRow("", QLabel(tr("A copy is made, converted if needed. The original is not touched."), wordWrap=True, textFormat=Qt.PlainText))
        self.form.addRow(tr("Name:"), self.name)
        self.form.addRow(tr("Save in:"), self.folder)
        self._finish()
        self.file.edit.textChanged.connect(self._chosen)
        self.folder.edit.textChanged.connect(self._sync)
        self._sync()
        run_async(host.disk_folder, lambda folder: self.folder.edit.text() or self.folder.edit.setText(folder), lambda _: None)

    def _chosen(self, text):
        if self.name.text() == self._guess:
            self._guess = Path(text.strip()).stem
            self.name.setText(self._guess)
        self._sync()

    def _sync(self, *_):
        path, folder = self.file.edit.text().strip(), self.folder.edit.text().strip()
        problem = tr("VirtualBox can only import VDI, VMDK and VHD disks.") if path and Path(path).suffix.lower() not in (".vdi", ".vmdk", ".vhd") else \
            tr("Choose the folder.") if folder and not os.path.isdir(folder) else ""
        self._tell(problem, not problem and os.path.isfile(path) and bool(folder and self.name.text().strip()))

    def values(self) -> dict:
        return {"source": self.file.edit.text().strip(), "folder": self.folder.edit.text().strip(), "name": self.name.text().strip()}


class RestoreForm(_Form):
    """taken: {(uri, volumen)} que ya existen."""

    def __init__(self, parent, hosts, taken=()):
        super().__init__(parent, tr("Restore a backup"), hosts, tr("Restore"))
        self.taken, self._guess = set(taken), ""
        self.path = QLineEdit(readOnly=True, placeholderText="*.tar.gz")
        choose = QPushButton(tr("Browse…"))
        choose.clicked.connect(self._choose)
        row = QHBoxLayout()
        row.addWidget(self.path, 1)
        row.addWidget(choose)
        self.form.addRow(tr("File:"), row)
        self.form.addRow(tr("Name of the new volume:"), self.name)
        self._finish()
        self.where.currentIndexChanged.connect(self._sync)
        self._sync()

    def _choose(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("Restore a backup"), str(Path(self.path.text()).parent if self.path.text() else Path.home()),
                                              "(*.tar.gz *.tgz *.tar)")
        if path:
            self.path.setText(path)
            if self.name.text() == self._guess:  # no lo escribió la persona
                self._guess = re.sub(r"(-\d{4}-\d\d-\d\d)?\.(tar\.gz|tgz|tar)$", "", Path(path).name)
                self.name.setText(self._guess)
            self._sync()

    def _sync(self, *_):
        name = self.name.text().strip()
        exists = (self.host().uri, name) in self.taken
        self._tell(tr("There is already a volume with that name.") if exists else "", bool(name and self.path.text()) and not exists)

    def values(self) -> tuple:
        """(conexión, archivo, nombre)."""
        return self.host(), self.path.text(), self.name.text().strip()
