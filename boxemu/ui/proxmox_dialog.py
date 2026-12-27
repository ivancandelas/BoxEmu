"""Crear, configurar y respaldar máquinas y contenedores de Proxmox VE."""
import time
from dataclasses import replace

from PySide6.QtCore import QRegularExpression, Qt, Signal
from PySide6.QtGui import QRegularExpressionValidator
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QHeaderView,
                               QLabel, QLineEdit, QPlainTextEdit, QPushButton, QSpinBox, QTabWidget, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from ..advice import size
from ..backend import explain
from ..i18n import tr
from ..proxmox_manage import MODELS, SYSTEMS, WINDOWS, Drive, NewGuest, Nic, Place, Setup, problem, valid_name
from .icons import icon
from .tasks import run_async
from .widgets import confirm
from .wizard import warning_label

PAGES = {"general": 0, "system": 0, "storage": 1, "network": 2}


def name_edit(text="") -> QLineEdit:
    """Solo deja escribir lo que Proxmox admite en un nombre."""
    edit = QLineEdit(text, maxLength=63)
    edit.setValidator(QRegularExpressionValidator(QRegularExpression("[A-Za-z0-9.-]*"), edit))
    edit.setToolTip(tr("The name can only have letters without accents, numbers, hyphens and dots."))
    return edit


def _buttons(dialog, text):
    box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    box.button(QDialogButtonBox.Ok).setText(text)
    box.button(QDialogButtonBox.Ok).setProperty("primary", True)
    box.button(QDialogButtonBox.Cancel).setText(tr("Cancel"))
    box.accepted.connect(dialog.accept)
    box.rejected.connect(dialog.reject)
    return box


def _short(volume) -> str:
    """«local:iso/debian.iso» → «debian.iso (local)»."""
    store, _, name = volume.partition(":")
    return f"{name.rpartition('/')[2]} ({store})" if name else store


def _fill_storages(combo, storages):
    for s in storages:
        combo.addItem(tr("{pool} ({free} GB free)", pool=s.name, free=s.free // 2**30), s.name)
        combo.setItemData(combo.count() - 1, s.folder, Qt.UserRole + 1)


def _iso_combo(isos, current="") -> QComboBox:
    combo = QComboBox()
    combo.addItem(tr("Empty"), "")
    for volume in dict.fromkeys([*isos, *([current] if current not in ("", "none") else [])]):
        combo.addItem(_short(volume), volume)
    combo.setCurrentIndex(max(0, combo.findData(current)))
    return combo


def _tree(*titles) -> QTreeWidget:
    tree = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True, objectName="flat")
    tree.setHeaderLabels(titles)
    tree.header().setStretchLastSection(False)
    for column in range(len(titles)):
        tree.header().setSectionResizeMode(column, QHeaderView.Stretch if column == 1 else QHeaderView.ResizeToContents)
    return tree


class NewGuestDialog(QDialog):
    """Al aceptar, `guest()` dice qué crear; aquí no se crea nada. look(nodo) → Place, fuera del hilo de la ventana."""

    def __init__(self, parent, nodes, look):
        super().__init__(parent, windowTitle=tr("New in Proxmox"))
        self.setMinimumWidth(560)
        self._look, self._place, self._error = look, None, ""
        self.kind, self.node, self.name = QComboBox(), QComboBox(), name_edit()
        self.kind.addItem(tr("Virtual machine"), False)
        self.kind.addItem(tr("Container (LXC)"), True)
        self.node.addItems(nodes)
        self.system, self.source, self.storage, self.bridge = QComboBox(), QComboBox(), QComboBox(), QComboBox()
        for value, text in SYSTEMS:
            self.system.addItem(text, value)
        self.password, self.again = QLineEdit(echoMode=QLineEdit.Password), QLineEdit(echoMode=QLineEdit.Password)
        self.cpus = QSpinBox(minimum=1, maximum=512, value=2)
        self.memory = QSpinBox(minimum=16, maximum=1 << 24, singleStep=512, suffix=" MB", value=2048)
        self.disk = QSpinBox(minimum=1, maximum=1 << 17, suffix=" GB", value=32)
        self.efi = QCheckBox("UEFI")
        self.spice = QCheckBox(tr("SPICE display: shared clipboard, sound and USB"))
        self.autostart = QCheckBox(tr("Start when the server starts"))
        self.start = QCheckBox(tr("Start when finished"), checked=True)
        self.note = QLabel(wordWrap=True, textFormat=Qt.PlainText, objectName="dim")
        self.warning, self.box = warning_label(), _buttons(self, tr("Create"))
        self.form = form = QFormLayout(self)
        for label, widget in ((tr("Type:"), self.kind), (tr("Node:"), self.node), (tr("Name:"), self.name), (tr("System:"), self.system),
                              (tr("Installation disc:"), self.source), (tr("Password of root:"), self.password), (tr("Repeat it:"), self.again),
                              (tr("Processors:"), self.cpus), (tr("Memory:"), self.memory), (tr("Disk:"), self.disk), (tr("Save it in:"), self.storage),
                              (tr("Network:"), self.bridge), ("", self.efi), ("", self.spice), ("", self.autostart), ("", self.start)):
            form.addRow(label, widget)
        form.setRowVisible(self.node, len(nodes) > 1)
        for widget in (self.note, self.warning, self.box):
            form.addRow(widget)
        self.kind.currentIndexChanged.connect(self._switch)
        self.system.currentIndexChanged.connect(self._system_changed)
        self.node.currentIndexChanged.connect(self._load)
        for signal in (self.name.textChanged, self.password.textChanged, self.again.textChanged, self.source.currentIndexChanged):
            signal.connect(self._check)
        self._switch()
        self._load()

    @property
    def container(self) -> bool:
        return self.kind.currentData()

    def _load(self, *_):
        node = self.node.currentText()
        self._place, self._error = None, ""
        self._check()

        def show(place):
            if node == self.node.currentText():
                self._place = place
                self._fill()

        def failed(exc):
            if node == self.node.currentText():
                self._error = explain(exc)
                self._check()
        run_async(lambda: self._look(node), show, failed)

    def _switch(self, *_):
        box = self.container
        for widget, on in ((self.system, not box), (self.efi, not box), (self.spice, not box), (self.password, box), (self.again, box)):
            self.form.setRowVisible(widget, on)
        self.form.labelForField(self.source).setText(tr("Template:") if box else tr("Installation disc:"))
        self.memory.setValue(512 if box else 2048)
        self.cpus.setValue(1 if box else 2)
        self.disk.setValue(8 if box else 32)
        self._fill()

    def _system_changed(self, *_):
        windows = self.system.currentData() in WINDOWS
        self.memory.setValue(4096 if windows else 2048)
        self.disk.setValue(64 if windows else 32)
        self.efi.setChecked(self.system.currentData() == "win11")
        self.efi.setEnabled(self.system.currentData() != "win11")
        self._check()

    def _fill(self):
        place = self._place or Place("")
        for combo in (self.source, self.storage, self.bridge):
            combo.clear()
        if not self.container:
            self.source.addItem(tr("None"), "")
        for volume in place.templates if self.container else place.isos:
            self.source.addItem(_short(volume), volume)
        _fill_storages(self.storage, place.keeping("rootdir" if self.container else "images"))
        for name in place.bridges:
            self.bridge.addItem(name, name)
        self.bridge.addItem(tr("No network"), "")
        self._check()

    def _problem(self) -> str:
        if self._error or not self._place:
            return self._error
        if not self.storage.count():
            return tr("The token does not see any storage of this node for disks. It needs Datastore.Audit and Datastore.AllocateSpace.")
        if self.container and not self.source.count():
            return tr("There are no container templates on this node. Download one in Proxmox: storage → CT Templates → Templates.")
        if self.name.text() and not valid_name(self.name.text()):
            return tr("The name can only have letters without accents, numbers, hyphens and dots.")
        if self.container and self.password.text():
            if len(self.password.text()) < 5:
                return tr("Proxmox asks for a password of at least 5 characters.")
            if self.again.text() and self.again.text() != self.password.text():
                return tr("The passwords do not match.")
        return ""

    def _check(self, *_):
        found = self._problem()
        self.warning.setText(found)
        self.warning.setVisible(bool(found))
        note = "" if self._place or self._error else tr("Querying the server…")
        if self._place and not self.container:
            if not self._place.isos:
                note = tr("There are no ISO images on this node. Upload one in Proxmox: storage → ISO Images.")
            elif self.system.currentData() in WINDOWS:
                note = tr("The disk and the network use standard devices, which Windows recognizes without additional drivers.")
        self.note.setText(note)
        self.note.setVisible(bool(note))
        ready = self._place and self.name.text() and not found and (
            not self.container or self.password.text() and self.password.text() == self.again.text())
        self.box.button(QDialogButtonBox.Ok).setEnabled(bool(ready))

    def guest(self) -> NewGuest:
        return NewGuest(self.node.currentText(), self.name.text(), self.container, self.cpus.value(), self.memory.value(), self.storage.currentData(),
                        self.disk.value(), self.bridge.currentData() or "", self.source.currentData() or "", self.system.currentData(),
                        self.efi.isChecked(), self.spice.isChecked(), bool(self.storage.currentData(Qt.UserRole + 1)), self.password.text(), self.autostart.isChecked(), self.start.isChecked())


class DriveDialog(QDialog):
    """Un disco nuevo, uno que crece o el disco óptico."""

    def __init__(self, parent, place, container, drive=None):
        super().__init__(parent, windowTitle=tr("Add disk") if not drive else tr("Change “{name}”", name=drive.key))
        self.setMinimumWidth(420)
        self._old = drive
        old = drive or Drive("", "", 8, mount="/mnt/data" if container else "")
        form = QFormLayout(self)
        self.storage, self.iso, self.mount = QComboBox(), None, None
        _fill_storages(self.storage, place.keeping("rootdir" if container else "images"))
        self._container = container
        self.size = QSpinBox(minimum=max(1, int(-(-old.gib // 1))) if drive else 1, maximum=1 << 17, suffix=" GB", value=max(1, int(-(-old.gib // 1))))
        if old.cd:
            self.iso = _iso_combo(place.isos, old.volume)
            form.addRow(tr("Disc:"), self.iso)
        else:
            if not drive:
                form.addRow(tr("Save it in:"), self.storage)
            if not old.unused:
                form.addRow(tr("Size:"), self.size)
            if container and old.key != "rootfs":
                self.mount = QLineEdit(old.mount or "/mnt/data")
                form.addRow(tr("Path in the container:"), self.mount)
            if drive and not old.unused:
                form.addRow(QLabel(tr("A disk can grow, but not shrink. Afterwards, enlarge the partition from inside the system."), wordWrap=True,
                                   objectName="dim", visible=not container))
        box = _buttons(self, tr("Accept"))
        box.button(QDialogButtonBox.Ok).setEnabled(bool(drive or self.storage.count()))
        form.addRow(box)

    def drive(self) -> Drive:
        if self.iso:
            return replace(self._old, volume=self.iso.currentData())
        mount = self.mount.text().strip() if self.mount else ""
        if not self._old:
            return Drive("", self.storage.currentData(), self.size.value(), mount=mount,
                         qcow2=not self._container and bool(self.storage.currentData(Qt.UserRole + 1)))
        if self._old.unused:
            return Drive("", self._old.volume, self._old.gib, mount=mount)
        grown = self.size.value() if self.size.value() > self._old.gib else self._old.gib
        return replace(self._old, gib=grown, mount=mount or self._old.mount)


class NicDialog(QDialog):
    def __init__(self, parent, place, container, nic=None):
        super().__init__(parent, windowTitle=tr("Network adapter"))
        self.setMinimumWidth(420)
        self._old = old = nic or Nic("", place.bridges[0] if place.bridges else "vmbr0", "" if container else "virtio", "dhcp" if container else "")
        self.bridge, self.model = QComboBox(), QComboBox()
        self.bridge.addItems(list(dict.fromkeys(filter(None, (*place.bridges, old.bridge)))))
        self.bridge.setCurrentText(old.bridge)
        self.model.addItems(list(dict.fromkeys((*MODELS, *([old.model] if old.model else [])))))
        self.model.setCurrentText(old.model)
        self.ip, self.gateway = QLineEdit(old.ip, placeholderText="dhcp / 192.168.1.20/24"), QLineEdit(old.gateway)
        form = QFormLayout(self)
        form.addRow(tr("Bridge:"), self.bridge)
        if container:
            form.addRow(tr("Address:"), self.ip)
            form.addRow(tr("Gateway:"), self.gateway)
        else:
            form.addRow(tr("Model:"), self.model)
        form.addRow(_buttons(self, tr("Accept")))
        self._container = container

    def nic(self) -> Nic:
        if self._container:
            return replace(self._old, bridge=self.bridge.currentText(), ip=self.ip.text().strip().lower(), gateway=self.gateway.text().strip())
        return replace(self._old, bridge=self.bridge.currentText(), model=self.model.currentText())


class GuestSettingsDialog(QDialog):
    def __init__(self, parent, name, setup: Setup, place: Place, container, active, page="general"):
        super().__init__(parent, windowTitle=tr("{name} settings", name=name))
        self.resize(720, 460)
        self.old, self._place, self._container = setup, place, container
        self._drives, self._nics = list(setup.drives), list(setup.nics)
        self.name = name_edit(setup.name)
        self.cpus = QSpinBox(minimum=0 if container else 1, maximum=512, value=setup.cpus)
        if container:
            self.cpus.setSpecialValueText(tr("No limit"))
        self.memory = QSpinBox(minimum=16, maximum=1 << 24, singleStep=256, suffix=" MB", value=setup.memory)
        self.autostart = QCheckBox(tr("Start when the server starts"), checked=setup.autostart)
        self.notes = QPlainTextEdit(setup.notes)
        general = QWidget()
        form = QFormLayout(general)
        for label, widget in ((tr("Name:"), self.name), (tr("Processors:"), self.cpus), (tr("Memory:"), self.memory), ("", self.autostart),
                              (tr("Notes:"), self.notes)):
            form.addRow(label, widget)
        self.tabs = QTabWidget()
        self.drives = _tree(tr("Disk"), tr("Volume"), tr("Size"), *([tr("Path in the container")] if container else []))
        self.nics = _tree(tr("Adapter"), tr("Bridge"), tr("Address") if container else tr("Model"))
        self.change_drive, self.remove_drive = QPushButton(tr("Change…")), QPushButton(tr("Remove"))
        self.change_nic, self.remove_nic = QPushButton(tr("Change…")), QPushButton(tr("Remove"))
        storage = self._page(self.drives, tr("Add disk…"), self._add_drive, (self.change_drive, self._change_drive), (self.remove_drive, self._remove_drive))
        self.disk_note = QLabel(wordWrap=True, textFormat=Qt.PlainText, objectName="dim")
        storage.layout().addWidget(self.disk_note)
        network = self._page(self.nics, tr("Add adapter…"), self._add_nic, (self.change_nic, self._change_nic), (self.remove_nic, self._remove_nic))
        for widget, key, title in ((general, "general", tr("General")), (storage, "storage", tr("Storage")), (network, "network", tr("Network"))):
            self.tabs.addTab(widget, icon(key), title)
        self.tabs.setCurrentIndex(PAGES.get(page, 0))
        self.warning, self.box = warning_label(), _buttons(self, tr("Save"))
        layout = QVBoxLayout(self)
        layout.addWidget(self.tabs, 1)
        if active:
            layout.addWidget(QLabel(tr("It is running: some changes will wait until you shut it down and start it again."), objectName="dim", wordWrap=True))
        layout.addWidget(self.warning)
        layout.addWidget(self.box)
        self.drives.itemSelectionChanged.connect(self._sync)
        self.nics.itemSelectionChanged.connect(self._sync)
        self.drives.itemDoubleClicked.connect(lambda *_: self._change_drive())
        self.nics.itemDoubleClicked.connect(lambda *_: self._change_nic())
        self.name.textChanged.connect(self._check)
        self._show()

    @staticmethod
    def _page(tree, text, add, *others):
        page = QWidget()
        layout, bar, first = QVBoxLayout(page), QHBoxLayout(), QPushButton(icon("add"), text)
        for button, slot in ((first, add), *others):
            button.setAutoDefault(False)
            button.clicked.connect(lambda _=False, s=slot: s())
            bar.addWidget(button)
        bar.addStretch()
        layout.addLayout(bar)
        layout.addWidget(tree)
        return page

    def _show(self):
        chosen = [t.indexOfTopLevelItem(t.currentItem()) for t in (self.drives, self.nics)]
        self.drives.clear()
        self.nics.clear()
        for d in self._drives:
            text = (_short(d.volume) if d.volume not in ("", "none") else tr("Empty")) if d.cd else d.volume
            key = d.key or tr("To be created")
            row = QTreeWidgetItem([tr("{name} (not in use)", name=key) if d.unused else key, text, size(max(1, round(d.gib * 1024))) if d.gib and not d.cd else "",
                                   d.mount])
            row.setIcon(0, icon("cd" if d.cd else "storage"))
            self.drives.addTopLevelItem(row)
        for n in self._nics:
            row = QTreeWidgetItem([n.key or tr("To be created"), n.bridge, n.ip if self._container else n.model])
            row.setIcon(0, icon("network"))
            self.nics.addTopLevelItem(row)
        for tree, at in zip((self.drives, self.nics), chosen):
            tree.setCurrentItem(tree.topLevelItem(min(max(0, at), tree.topLevelItemCount() - 1)))
        self._sync()
        self._check()

    def _drive_at(self):
        at = self.drives.indexOfTopLevelItem(self.drives.currentItem())
        return at, self._drives[at] if at >= 0 else None

    def _nic_at(self):
        at = self.nics.indexOfTopLevelItem(self.nics.currentItem())
        return at, self._nics[at] if at >= 0 else None

    def _sync(self):
        _, d = self._drive_at()
        self.change_drive.setEnabled(bool(d) and bool(d.key))
        self.change_drive.setText(tr("Connect") if d and d.unused else tr("Change…"))
        self.remove_drive.setEnabled(bool(d) and d.key != "rootfs")
        self.remove_drive.setText(tr("Delete forever…") if d and d.unused else tr("Remove"))
        self.disk_note.setText(tr("A disk you remove is not erased: it stays in the list as not in use, and from there you can connect it again or delete it."))
        _, n = self._nic_at()
        self.change_nic.setEnabled(bool(n))
        self.remove_nic.setEnabled(bool(n))

    def _add_drive(self):
        dialog = DriveDialog(self, self._place, self._container)
        if dialog.exec():
            self._drives.append(dialog.drive())
            self._show()

    def _change_drive(self):
        at, d = self._drive_at()
        if not d or not d.key:
            return
        if d.unused and not self._container:  # no hay nada que elegir
            self._drives[at] = Drive("", d.volume, d.gib)
            return self._show()
        dialog = DriveDialog(self, self._place, self._container, d)
        if dialog.exec():
            self._drives[at] = dialog.drive()
            self._show()

    def _remove_drive(self):
        at, d = self._drive_at()
        if d.unused and not confirm(self, tr("Delete forever"), tr("Delete the disk “{name}” forever?", name=d.volume), tr(
                "Everything saved in it is lost when you save these settings.")):
            return
        del self._drives[at]
        self._show()

    def _add_nic(self):
        dialog = NicDialog(self, self._place, self._container)
        if dialog.exec():
            self._nics.append(dialog.nic())
            self._show()

    def _change_nic(self):
        at, n = self._nic_at()
        if n and (dialog := NicDialog(self, self._place, self._container, n)).exec():
            self._nics[at] = dialog.nic()
            self._show()

    def _remove_nic(self):
        del self._nics[self._nic_at()[0]]
        self._show()

    def setup(self) -> Setup:
        return Setup(self.name.text(), self.cpus.value(), self.memory.value(), self.autostart.isChecked(), self.notes.toPlainText().rstrip("\n"),
                     tuple(self._drives), tuple(self._nics))

    def _check(self, *_):
        found = problem(self.setup(), self._container) or ("" if self.name.text() else tr("Type a name."))
        self.warning.setText(found)
        self.warning.setVisible(bool(found))
        self.box.button(QDialogButtonBox.Ok).setEnabled(not found)


class BackupsDialog(QDialog):
    """Respaldos de una máquina. Lo que tarda se hace en la ventana principal, con su avance."""
    make = Signal(str, str, bool)  # almacén, notas, apagándola
    restore = Signal(object, bool)  # respaldo, en una nueva
    KEEP = Qt.UserRole

    def __init__(self, parent, vm, load, delete):
        super().__init__(parent, windowTitle=tr("Backups of “{name}”", name=vm.name))
        self.resize(720, 460)
        self._vm, self._load, self._delete_one, self._busy = vm, load, delete, False
        self.storage, self.notes = QComboBox(), QLineEdit(placeholderText=tr("Optional"))
        self.stop = QCheckBox(tr("Shut it down while it is copied"), visible=vm.active)
        self.stop.setToolTip(tr("The copy is the most reliable, but the machine stops working in the meantime. Then it starts again."))
        self.new = QPushButton(icon("export"), tr("Back up now"))
        self.new.setProperty("primary", True)
        self.tree = _tree(tr("Date"), tr("Notes"), tr("Size"), tr("Storage"))
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.back, self.apart, self.remove = QPushButton(tr("Restore…")), QPushButton(tr("Restore as a new one")), QPushButton(tr("Delete…"))
        self.status = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        form, bar, layout = QFormLayout(), QHBoxLayout(), QVBoxLayout(self)
        form.addRow(tr("Save it in:"), self.storage)
        form.addRow(tr("Notes:"), self.notes)
        form.addRow("", self.stop)
        form.addRow("", self.new)
        for button, slot in ((self.new, self._make), (self.back, self._restore), (self.apart, self._restore_apart), (self.remove, self._delete)):
            button.setAutoDefault(False)
            button.clicked.connect(lambda _=False, s=slot: s())
        for button in (self.back, self.apart, self.remove):
            bar.addWidget(button)
        bar.addStretch()
        box = QDialogButtonBox(QDialogButtonBox.Close)
        box.rejected.connect(self.reject)
        layout.addLayout(form)
        layout.addLayout(bar)
        layout.addWidget(self.tree, 1)
        layout.addWidget(self.status)
        layout.addWidget(box)
        self.tree.itemSelectionChanged.connect(self._sync)
        self.reload()

    def _work(self, text, work, done):
        self._busy = True
        self.status.setText(text)
        self._sync()

        def finish(message):
            self._busy = False
            self.status.setText(message)
            self._sync()
        run_async(work, lambda result: (finish(""), done(result)), lambda exc: finish(explain(exc)))

    def reload(self):
        self._work(tr("Querying the server…"), self._load, self._show)

    def _show(self, found):
        places, backups = found
        self.storage.clear()
        _fill_storages(self.storage, places)
        self.tree.clear()
        for b in backups:
            row = QTreeWidgetItem([time.strftime(tr("%Y-%m-%d %H:%M"), time.localtime(b.created)), b.notes.replace("\n", " "),
                                   size(max(1, b.size // 2**20)), b.volume.partition(":")[0]])
            row.setData(0, self.KEEP, b)
            self.tree.addTopLevelItem(row)
        if not places:
            self.status.setText(tr("No storage of this node accepts backups, or the token does not see it. Enable them in Proxmox: Datacenter → Storage → "
                                   "Content, and check that the token has Datastore.Audit and Datastore.AllocateSpace."))
        elif not backups:
            self.status.setText(tr("There are no backups yet."))
        self.tree.setCurrentItem(self.tree.topLevelItem(0))
        self._sync()

    def _chosen(self):
        item = self.tree.currentItem()
        return item.data(0, self.KEEP) if item else None

    def _sync(self):
        b, free = self._chosen(), not self._busy
        self.new.setEnabled(free and bool(self.storage.count()))
        can_create = "clone" in self._vm.can or "delete" in self._vm.can  # las dos piden VM.Allocate
        self.back.setEnabled(free and bool(b) and not self._vm.active and can_create)
        self.back.setToolTip(tr("Shut it down first.") if self._vm.active else "")
        self.apart.setEnabled(free and bool(b) and can_create)
        self.remove.setEnabled(free and bool(b) and not b.protected)
        self.remove.setToolTip(tr("It is protected in Proxmox.") if b and b.protected else "")

    def _make(self):
        self.make.emit(self.storage.currentData(), self.notes.text().strip(), self.stop.isChecked())
        self.accept()

    def _when(self):
        return self.tree.currentItem().text(0)

    def _restore(self):
        if confirm(self, tr("Restore"), tr("Restore the backup of {when} over “{name}”?", when=self._when(), name=self._vm.name), tr(
                "Its current disks are erased and replaced by those of the backup. This cannot be undone.")):
            self.restore.emit(self._chosen(), False)
            self.accept()

    def _restore_apart(self):
        self.restore.emit(self._chosen(), True)
        self.accept()

    def _delete(self):
        b = self._chosen()
        if confirm(self, tr("Delete"), tr("Delete the backup of {when}?", when=self._when()), tr("This cannot be undone.")):
            self._work(tr("Deleting…"), lambda: self._delete_one(b.volume), lambda _: self.reload())
