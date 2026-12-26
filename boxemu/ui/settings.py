"""Diálogo «Configuración» de una máquina."""
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit,
                               QPushButton, QSpinBox, QStackedWidget, QTableWidget, QTabWidget, QTreeWidget,
                               QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from .. import disks, usb
from ..domxml import (MAX_MONITORS, MULTI_MONITOR, PRESETS, WINDOWS_SHARE_COMMAND, DomainConfig, Forward, Nic,
                      SharedFolder, automount_text, suggest_share_name)
from ..i18n import tr, trc
from ..importer import ApplianceError
from ..storage import HOT, system_disk
from .details import NIC_KINDS
from .disk_form import DiskForm
from .icons import icon, os_icon
from .widgets import confirm
from .wizard import ISO_FILTER, SliderSpin

BOOT = {"cdrom": tr("Optical"), "hd": tr("Hard disk"), "network": tr("Network"), "fd": tr("Floppy")}


def fill(combo, values, current):
    """Llena el combo conservando un valor actual que no conozcamos."""
    for value, label in values.items():
        combo.addItem(label, value)
    if combo.findData(current) < 0:
        combo.addItem(current or tr("None"), current)
    combo.setCurrentIndex(combo.findData(current))


class ForwardsDialog(QDialog):
    """Tabla de reglas de reenvío, con las mismas columnas que VirtualBox."""
    COLUMNS = [tr("Name"), tr("Protocol"), tr("Host IP"), tr("Host port"), tr("Guest IP"),
               tr("Guest port")]

    def __init__(self, parent, forwards):
        super().__init__(parent, windowTitle=tr("Port forwarding rules"))
        self.resize(720, 320)
        self.forwards = tuple(forwards)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.horizontalHeader().setStretchLastSection(True)
        for f in forwards:
            self._add(f)
        add, remove = QPushButton(icon("add"), tr("Add rule")), QPushButton(icon("delete"), tr("Remove rule"))
        add.clicked.connect(lambda: self._add(Forward(
            tr("Rule {value}", value=self.table.rowCount() + 1), "tcp", "127.0.0.1", 2222, "", 22)))
        remove.clicked.connect(lambda: self.table.removeRow(self.table.currentRow()))
        bar = QHBoxLayout()
        bar.addWidget(add)
        bar.addWidget(remove)
        bar.addStretch()
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.accepted.connect(self._save)
        box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(bar)
        layout.addWidget(self.table)
        layout.addWidget(QLabel(tr("With 127.0.0.1 only this computer can connect. Leave the host IP empty to accept "
                                   "connections from the whole network."), wordWrap=True))
        layout.addWidget(box)

    def _add(self, f: Forward):
        row = self.table.rowCount()
        self.table.insertRow(row)
        proto = QComboBox()
        proto.addItems(["TCP", "UDP"])
        proto.setCurrentText(f.proto.upper())
        ports = []
        for value in (f.host_port, f.guest_port):
            spin = QSpinBox(minimum=1, maximum=65535)
            spin.setValue(value)
            ports.append(spin)
        for column, widget in enumerate((
                QLineEdit(f.name), proto, QLineEdit(f.host_ip), ports[0],
                QLineEdit(f.guest_ip, placeholderText=trc("ip", "Automatic")), ports[1])):
            self.table.setCellWidget(row, column, widget)

    def _save(self):
        rules = []
        try:
            for row in range(self.table.rowCount()):
                name, proto, host_ip, host_port, guest_ip, guest_port = (
                    self.table.cellWidget(row, c) for c in range(len(self.COLUMNS)))
                rules.append(Forward(name.text().strip(), proto.currentText().lower(),
                                     host_ip.text().strip(), host_port.value(),
                                     guest_ip.text().strip(), guest_port.value()))
            if len({(r.proto, r.host_port) for r in rules}) < len(rules):
                raise ValueError(tr("There are two rules with the same host port."))
        except ValueError as exc:
            QMessageBox.warning(self, tr("Port forwarding"), str(exc))
            return
        self.forwards = tuple(rules)
        self.accept()


class NicPage(QWidget):
    def __init__(self, nic: Nic | None, networks, session):
        super().__init__()
        self._origin = nic.origin if nic else None
        self._forwards = nic.forwards if nic else ()
        form = QFormLayout(self)
        self.enabled = QCheckBox(tr("Enable network adapter"), checked=nic is not None)
        nic = nic or (Nic("user", "", "virtio", "", True) if session else
                      Nic("network", networks[0] if networks else "", "virtio", "", True))
        self.kind, self.source, self.model = QComboBox(), QComboBox(editable=True), QComboBox()
        kinds = dict(NIC_KINDS)
        fill(self.kind, kinds, nic.kind)
        self.source.addItems(networks)
        self.source.setCurrentText(nic.source)
        fill(self.model, {"virtio": tr("Paravirtualized network (virtio)"), "e1000e": "Intel e1000e",
                          "e1000": "Intel e1000", "rtl8139": "Realtek RTL8139",
                          "pcnet": "AMD PCnet (DOS, Windows 95 / 98)"}, nic.model)
        self.mac = QLineEdit(nic.mac, placeholderText=tr("Generated automatically"))
        self.forward = QPushButton(tr("Port forwarding…"))
        self.forward.clicked.connect(self._edit_forwards)
        self.connected = QCheckBox(tr("Cable connected"), checked=nic.connected)
        rows = QWidget()
        inner = QFormLayout(rows)
        inner.setContentsMargins(0, 0, 0, 0)
        for label, w in ((tr("Attached to:"), self.kind), (tr("Network or bridge:"), self.source),
                         (tr("Adapter type:"), self.model), (tr("MAC address:"), self.mac),
                         ("", self.connected), ("", self.forward)):
            inner.addRow(label, w)
        form.addRow(self.enabled)
        form.addRow(rows)
        rows.setEnabled(self.enabled.isChecked())
        self.enabled.toggled.connect(rows.setEnabled)
        self.kind.currentIndexChanged.connect(self._sync)
        self._sync()

    def _sync(self):
        self.source.setEnabled(self.kind.currentData() in ("network", "bridge"))
        self.forward.setEnabled(self.kind.currentData() == "user")
        self.forward.setText(tr("Port forwarding ({forwards})…", forwards=len(self._forwards)))

    def _edit_forwards(self):
        dialog = ForwardsDialog(self, self._forwards)
        if dialog.exec():
            self._forwards = dialog.forwards
            self._sync()

    def value(self) -> Nic | None:
        if not self.enabled.isChecked():
            return None
        source = self.source.currentText().strip() if self.kind.currentData() != "user" else ""
        return Nic(self.kind.currentData(), source, self.model.currentData() or "",
                   self.mac.text().strip(), self.connected.isChecked(),
                   self._forwards if self.kind.currentData() == "user" else (), self._origin)


class SettingsDialog(QDialog):
    """Edita cfg al aceptar; los discos nuevos quedan en new_disks, como los pide apply_config, y en unplug los que se quitan ya."""

    def __init__(self, parent, cfg: DomainConfig, networks, limits, *, session, active, page="general", shares_limit="",
                 accel3d_problem="", host=None, vm=None):
        super().__init__(parent, windowTitle=tr("{name} — Settings", name=cfg.name))
        self.resize(800, 540)
        self.cfg, self.networks, self.limits, self.session = cfg, networks, limits, session
        self.shares_limit, self.accel3d_problem = shares_limit, accel3d_problem
        self.new_disks: list[dict] = []
        self.unplug: list[str] = []
        self.host, self.vm, self.active = host, vm, active
        self.nav, self.stack = QListWidget(), QStackedWidget()
        self.nav.setFixedWidth(205)
        self.nav.setIconSize(QSize(26, 26))
        self.pages = []
        for key, title, build in (
                ("general", tr("General"), self._general), ("system", tr("System"), self._system),
                ("display", tr("Display"), self._display), ("storage", tr("Storage"), self._storage),
                ("audio", tr("Audio"), self._audio), ("network", tr("Network"), self._network),
                ("shares", tr("Shared folders"), self._shares), ("usb", tr("USB devices"), self._usb)):
            self.stack.addWidget(build())
            self.pages.append(key)
            item = QListWidgetItem(icon(key), title)
            self.nav.addItem(item)
            # Contenedores y otros hipervisores: solo lo que sabemos que admiten.
            item.setHidden(not cfg.is_qemu and key not in ("general", "system", "network"))
        self.nav.currentRowChanged.connect(self.stack.setCurrentIndex)
        row = self.pages.index(page)
        self.nav.setCurrentRow(0 if self.nav.item(row).isHidden() else row)
        layout, row = QVBoxLayout(self), QHBoxLayout()
        if active:
            layout.addWidget(QLabel(tr("⚠ The machine is running: changes will apply after you shut it down and start "
                                       "it again, except port forwarding, shared folders and new disks, which are immediate."),
                                       wordWrap=True))
        row.addWidget(self.nav)
        row.addWidget(self.stack, 1)
        layout.addLayout(row, 1)
        self.name.setEnabled(not active)
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.accepted.connect(self._save)
        box.rejected.connect(self.reject)
        layout.addWidget(box)

    def _form(self):
        page, form = QWidget(), QFormLayout()
        outer = QVBoxLayout(page)
        outer.addLayout(form)
        outer.addStretch()
        return page, form

    def _general(self):
        page, form = self._form()
        self.name, self.os = QLineEdit(self.cfg.name), QComboBox()
        for p in PRESETS.values():
            self.os.addItem(os_icon(p.id), p.label, p.id)
        self.os.setCurrentIndex(self.os.findData(self.cfg.os_id))
        self.description = QPlainTextEdit(self.cfg.description)
        form.addRow(tr("Name:"), self.name)
        form.addRow(tr("System type:"), self.os)
        form.addRow(tr("Description:"), self.description)
        self.autostart = QCheckBox(tr("Start it automatically"), checked=bool(self.cfg.autostart))
        if self.cfg.autostart is not None:
            form.addRow("", self.autostart)
            form.addRow("", QLabel(tr("It starts once each time you log in: when BoxEmu or another program first connects to "
                                      "your user's machines.") if self.session else tr("It starts when the computer starts."),
                                   wordWrap=True, objectName="dim"))
        return page

    def _system(self):
        page, form = self._form()
        ram, cpus = self.limits
        self.memory = SliderSpin(min(64, self.cfg.memory), max(ram, self.cfg.memory), " MB", 128)
        self.memory.setValue(self.cfg.memory)
        self.cpus = SliderSpin(1, max(cpus, self.cfg.cpus))
        self.cpus.setValue(self.cfg.cpus)
        self.boot = QListWidget()
        self.boot.setDragDropMode(QListWidget.InternalMove)
        self.boot.setFixedHeight(110)
        order = self.cfg.boot_order
        for dev in [*order, *(d for d in BOOT if d not in order)]:
            item = QListWidgetItem(BOOT.get(dev, dev))
            item.setData(Qt.UserRole, dev)
            item.setCheckState(Qt.Checked if dev in order else Qt.Unchecked)
            self.boot.addItem(item)
        self.boot.setEnabled(self.cfg.boot_editable)
        self.boot.setToolTip(tr("Drag to change the order") if self.cfg.boot_editable else
                             tr("This machine sets the boot order on each device"))
        self.efi = QCheckBox(tr("Enable UEFI"), checked=self.cfg.efi)
        self.tpm = QCheckBox(tr("Enable TPM 2.0"), checked=self.cfg.tpm)
        form.addRow(tr("Base memory:"), self.memory)
        form.addRow(tr("Processors:"), self.cpus)
        if not self.cfg.is_qemu:
            return page
        form.addRow(tr("Boot order:"), self.boot)
        form.addRow(tr("Firmware:"), self.efi)
        form.addRow("", QLabel(tr("Changing the firmware may prevent an already installed system from booting."),
                               wordWrap=True))
        form.addRow("", self.tpm)
        self.emulated = QCheckBox(tr("Emulate the processor"), checked=self.cfg.emulated)
        if PRESETS[self.cfg.os_id].dos:
            form.addRow("", self.emulated)
            form.addRow("", QLabel(
                tr("Slower at almost everything, but try it if Windows does not install or shows protection errors: on "
                   "recent processors it may fail with KVM.") if self.cfg.os_id == "win9x" else
                tr("Slower at almost everything, but some games, such as the original Doom, draw more smoothly."),
                wordWrap=True))
        return page

    def _display(self):
        page, form = self._form()
        self.video = QComboBox()
        fill(self.video, {"virtio": "virtio (Linux)", "qxl": "QXL (Windows, SPICE)",
                          "vga": tr("Standard VGA"), "cirrus": "Cirrus (Windows 95 / 98)", "bochs": "Bochs (UEFI)"}, self.cfg.video)
        form.addRow(tr("Graphics controller:"), self.video)
        self.monitors = QSpinBox(minimum=1, maximum=max(MAX_MONITORS, self.cfg.monitors), value=self.cfg.monitors)
        form.addRow(tr("Monitors:"), self.monitors)
        hint = QLabel(tr("Each one can be opened in its own window: View → New window. It needs the new viewer, and the "
                         "guest tools installed in the machine."), wordWrap=True)
        form.addRow("", hint)
        self.accel3d = QCheckBox(tr("3D acceleration"), checked=self.cfg.accel3d)
        form.addRow("", self.accel3d)
        form.addRow("", QLabel(self.accel3d_problem or tr(
            "For Linux machines with a desktop, with the virtio controller. It draws with this computer's graphics card: "
            "smoother and with less load on the processor. In exchange, there is no preview, and saving the state or taking "
            "snapshots while running is not possible."), wordWrap=True))
        self.video.currentIndexChanged.connect(self._limit_video)
        self._limit_video()
        form.addRow(tr("Protocol:"), QLabel(self.cfg.graphics.upper() or tr("None")))
        return page

    def _limit_video(self, *_):
        self.monitors.setEnabled(self.video.currentData() in MULTI_MONITOR)
        # Si ya está puesta se puede quitar, aunque aquí no funcione.
        self.accel3d.setEnabled(self.video.currentData() == "virtio" and (not self.accel3d_problem or self.cfg.accel3d))

    def _audio(self):
        page, form = self._form()
        self.sound = QComboBox()
        fill(self.sound, {"": tr("Disabled"), "ich9": "Intel HD Audio (ICH9)",
                          "ich6": "Intel HD Audio (ICH6)", "ac97": "ICH AC97",
                          "sb16": "Sound Blaster 16 (DOS)"}, self.cfg.sound)
        form.addRow(tr("Controller:"), self.sound)
        return page

    # --- Almacenamiento --------------------------------------------------------
    def _storage(self):
        page = QWidget()
        layout, bar = QVBoxLayout(page), QHBoxLayout()
        self.disks = QTreeWidget()
        self.disks.setHeaderLabels([tr("Device"), tr("Medium")])
        self.disks.setColumnWidth(0, 190)
        layout.addWidget(self.disks)
        self.storage_buttons = {}
        for key, text, slot in (("new", trc("attach", "New disk…"), self._new_disk),
                                ("existing", tr("Existing disk…"), self._existing_disk),
                                ("optical", tr("Optical drive"), self._new_optical),
                                ("iso", tr("Choose ISO…"), self._choose_iso),
                                ("eject", tr("Eject"), lambda: self._set_iso("")),
                                ("remove", tr("Remove"), self._remove)):
            button = self.storage_buttons[key] = QPushButton(text)
            button.clicked.connect(slot)
            bar.addWidget(button)
        layout.addLayout(bar)
        layout.addWidget(QLabel(tr("Removing a disk only disconnects it: the file is not deleted.")))
        self.disks.currentItemChanged.connect(self._sync_storage)
        self._reload_disks()
        return page

    def _reload_disks(self):
        self.disks.clear()
        for d in self.cfg.disks:
            item = QTreeWidgetItem([f"{d.bus.upper()} {d.target}", Path(d.source).name or tr("Empty")])
            item.setToolTip(1, d.source)
            item.setIcon(0, icon("cd" if d.device == "cdrom" else "storage"))
            item.setData(0, Qt.UserRole, ("disk", d.target, d.device))
            self.disks.addTopLevelItem(item)
        for i, spec in enumerate(self.new_disks):
            item = QTreeWidgetItem([tr("{bus} (new)", bus=(spec["bus"] or self.cfg.usual_bus).upper()), spec["stem"] + ": " + tr(
                "{gib} GB, will be created on accepting", gib=spec["gib"])])
            item.setIcon(0, icon("new"))
            item.setData(0, Qt.UserRole, ("pending", i, "disk"))
            self.disks.addTopLevelItem(item)
        self._sync_storage()

    def _current(self):
        item = self.disks.currentItem()
        return item.data(0, Qt.UserRole) if item else None

    def _sync_storage(self, *_):
        cur = self._current()
        floppy = bool(cur) and cur[2] == "floppy"
        removable = floppy or bool(cur) and cur[2] == "cdrom"
        self.storage_buttons["iso"].setText(tr("Browse…") if floppy else tr("Choose ISO…"))
        self.storage_buttons["iso"].setEnabled(removable)
        self.storage_buttons["eject"].setEnabled(removable)
        self.storage_buttons["remove"].setEnabled(bool(cur))

    def _new_disk(self):
        form = DiskForm(self, [(self.host, "")], machine=self.vm)

        def add():
            spec = form.values()
            spec.pop("uuid")
            self.new_disks.append(spec)
            self._reload_disks()
        form.accepted.connect(add)
        form.open()

    def _existing_disk(self):
        path = QFileDialog.getOpenFileName(self, tr("Choose disk"), "", disks.FILTER)[0]
        if not path:
            return
        try:
            self.cfg.add_disk(path, self.cfg.usual_bus, fmt=disks.probe(path).format)
        except ApplianceError as exc:
            QMessageBox.warning(self, tr("Choose disk"), str(exc))
        self._reload_disks()

    def _new_optical(self):
        self.cfg.add_disk("", {"q35": "sata", "i440fx": "ide"}.get(
            next((board for board in ("q35", "i440fx") if board in self.cfg.machine), ""), "scsi"), "cdrom")
        self._reload_disks()

    def _choose_iso(self):
        title, pattern = ((tr("Choose disk image"), disks.FLOPPY_FILTER) if self._current()[2] == "floppy" else
                          (tr("Choose ISO image"), ISO_FILTER))
        path = QFileDialog.getOpenFileName(self, title, "", pattern)[0]
        if path:
            self._set_iso(path)

    def _set_iso(self, path):
        self.cfg.set_media(self._current()[1], path)
        self._reload_disks()

    def _remove(self):
        kind, ref, _ = self._current()
        if kind == "pending":
            self.new_disks.pop(ref)
        else:
            if self._now(ref):
                self.unplug.append(next(d.source for d in self.cfg.disks if d.target == ref))
            self.cfg.remove_disk(ref)
        self._reload_disks()

    def _now(self, target) -> bool:
        """Encendida, un disco se puede quitar ya o al apagarla."""
        disk = next(d for d in self.cfg.disks if d.target == target)
        if not self.active or disk.device != "disk" or disk.bus not in HOT or target == system_disk(self.cfg):
            return False
        box = QMessageBox(QMessageBox.Question, tr("Disconnect disk"), tr("The machine is running. When should the disk be disconnected?"), parent=self)
        box.setInformativeText(tr("To do it now, unmount the disk inside it first, or unsaved data will be lost."))
        now = box.addButton(tr("On accepting"), QMessageBox.DestructiveRole)
        box.setDefaultButton(box.addButton(tr("When it shuts down"), QMessageBox.AcceptRole))
        box.exec()
        return box.clickedButton() is now

    def _network(self):
        tabs, nics = QTabWidget(), self.cfg.nics
        self.nic_pages = []
        for i in range(max(4, len(nics))):
            page = NicPage(nics[i] if i < len(nics) else None, self.networks, self.session)
            self.nic_pages.append(page)
            tabs.addTab(page, tr("Adapter {value}", value=i + 1))
        return tabs

    def _shares(self):
        page = QWidget()
        layout, bar = QVBoxLayout(page), QHBoxLayout()
        self.shares = list(self.cfg.shares)
        self.share_list = QTreeWidget(rootIsDecorated=False)
        self.share_list.setHeaderLabels([tr("Name"), tr("Path")])
        self.share_list.setColumnWidth(0, 160)
        self.share_help = QLabel(wordWrap=True)
        self.share_help.setTextInteractionFlags(Qt.TextSelectableByMouse)
        add, remove = QPushButton(icon("add"), tr("Add…")), QPushButton(icon("delete"), tr("Remove"))
        add.clicked.connect(self._add_share)
        remove.clicked.connect(self._remove_share)
        self.share_list.currentItemChanged.connect(self._share_selected)
        for widget in (add, remove):
            bar.addWidget(widget)
        bar.addStretch()
        self.share_auto = QCheckBox(tr("Mount it automatically when the machine starts"))
        self.share_auto.clicked.connect(self._share_auto_changed)
        layout.addWidget(self.share_list)
        layout.addLayout(bar)
        layout.addWidget(self.share_auto)
        layout.addWidget(self.share_help)
        self._reload_shares()
        return page

    def _usb(self):
        page = QWidget()
        layout, slots = QVBoxLayout(page), self.cfg.usb_slots
        self.usb_list = QListWidget()
        known, used = usb.connected(), self.cfg.usb_filters
        present = [device.id for device in known]
        for device in known + [usb.Device((0, 0), f) for f in used if f not in present]:
            if device.id in [self.usb_list.item(i).data(Qt.UserRole).id for i in range(self.usb_list.count())]:
                continue  # dos iguales y sin número de serie: es el mismo filtro
            item = QListWidgetItem(device.id.name if device.id in present else
                                   tr("{name} (not connected)", name=device.id.name))
            item.setData(Qt.UserRole, device)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if device.id in used else Qt.Unchecked)
            self.usb_list.addItem(item)
        self.usb_list.itemChanged.connect(self._usb_ticked)
        self.usb_list.setEnabled(bool(slots))
        text = tr("The ones you tick are passed to this machine by themselves, when its window is open and they are "
                  "plugged in. In the meantime this computer stops seeing them. Up to {n} at a time.", n=slots)
        layout.addWidget(QLabel(text if slots else tr("This machine has no USB redirection slots."), wordWrap=True))
        layout.addWidget(self.usb_list)
        return page

    def _usb_ticked(self, item):
        device = item.data(Qt.UserRole)
        ask = usb.role_question(device.id.name, device.role) if item.checkState() == Qt.Checked else None
        if ask and not confirm(self, tr("USB devices"), *ask):
            item.setCheckState(Qt.Unchecked)

    def _reload_shares(self):
        self.share_list.clear()
        for share in self.shares:
            self.share_list.addTopLevelItem(QTreeWidgetItem([share.name, share.path]))
        if self.shares:
            self.share_list.setCurrentItem(self.share_list.topLevelItem(len(self.shares) - 1))
        self._share_selected()

    def _share_selected(self, *_):
        row = self.share_list.indexOfTopLevelItem(self.share_list.currentItem()) \
            if self.share_list.currentItem() else -1
        note, chosen = self.shares_limit, 0 <= row < len(self.shares)
        self.share_auto.setVisible(chosen and self.cfg.can_automount)
        if chosen:
            self.share_auto.setChecked(self.shares[row].auto)
            how = (tr("Install WinFsp and the virtio-win tools. Then, just once, in PowerShell as "
                      "administrator:\n{windows_share_command}\nWindows shows a single folder, as drive Z:.",
                      windows_share_command=WINDOWS_SHARE_COMMAND) if PRESETS[self.cfg.os_id].windows
                   else tr("To see it in the guest:\n{mount_command}", mount_command=self.shares[row].mount_command))
            if self.cfg.can_automount and self.shares[row].auto:
                how = automount_text(self.shares[row].name) + "\n\n" + how
            note = f"{how}\n\n{note}".strip()
        self.share_help.setText(note)

    def _share_auto_changed(self, auto):
        row = self.share_list.indexOfTopLevelItem(self.share_list.currentItem())
        self.shares[row] = replace(self.shares[row], auto=auto)
        self._share_selected()

    def _add_share(self):
        path = QFileDialog.getExistingDirectory(self, tr("Choose folder"))
        if not path:
            return
        name, ok = QInputDialog.getText(self, tr("Shared folder"), tr("Name in the guest:"),
                                        text=suggest_share_name(path))
        if not ok:
            return
        try:
            share = SharedFolder(name.strip(), path)
            if share.name in {s.name for s in self.shares}:
                raise ValueError(tr("There is already a folder named “{name}”.", name=share.name))
        except ValueError as exc:
            QMessageBox.warning(self, tr("Shared folder"), str(exc))
            return
        self.shares.append(share)
        self._reload_shares()

    def _remove_share(self):
        item = self.share_list.currentItem()
        if item:
            del self.shares[self.share_list.indexOfTopLevelItem(item)]
            self._reload_shares()

    def _save(self):
        c = self.cfg
        c.name, c.description = self.name.text().strip(), self.description.toPlainText().strip()
        if self.os.currentData() != c.os_id:
            c.os_id = self.os.currentData()
        c.memory, c.cpus = self.memory.value(), self.cpus.value()
        if c.autostart is not None:
            c.autostart = self.autostart.isChecked()
        c.set_nics([n for n in (p.value() for p in self.nic_pages) if n])
        if not c.is_qemu:
            return self.accept()
        if self.cfg.boot_editable:
            items = [self.boot.item(i) for i in range(self.boot.count())]
            c.boot_order = [i.data(Qt.UserRole) for i in items if i.checkState() == Qt.Checked]
        c.efi, c.tpm = self.efi.isChecked(), self.tpm.isChecked()
        c.emulated = self.emulated.isChecked()
        c.video, c.sound = self.video.currentData(), self.sound.currentData()
        c.monitors = self.monitors.value()
        c.accel3d = self.accel3d.isChecked() and c.video == "virtio"
        items = [self.usb_list.item(i) for i in range(self.usb_list.count())]
        c.usb_filters = [i.data(Qt.UserRole).id for i in items if i.checkState() == Qt.Checked]
        self.accept()
