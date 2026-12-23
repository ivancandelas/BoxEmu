"""Diálogo «Configuración» de una máquina."""
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit,
                               QPushButton, QSpinBox, QStackedWidget, QTableWidget, QTabWidget, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from ..domxml import (PRESETS, WINDOWS_SHARE_COMMAND, DomainConfig, Forward, Nic, SharedFolder,
                      suggest_share_name)
from .details import NIC_KINDS
from .icons import icon, os_icon
from .wizard import ISO_FILTER, SliderSpin

BOOT = {"cdrom": "Óptica", "hd": "Disco duro", "network": "Red", "fd": "Disquete"}


def fill(combo, values, current):
    """Llena el combo conservando un valor actual que no conozcamos."""
    for value, label in values.items():
        combo.addItem(label, value)
    if combo.findData(current) < 0:
        combo.addItem(current or "Ninguno", current)
    combo.setCurrentIndex(combo.findData(current))


class ForwardsDialog(QDialog):
    """Tabla de reglas de reenvío, con las mismas columnas que VirtualBox."""
    COLUMNS = ["Nombre", "Protocolo", "IP anfitrión", "Puerto anfitrión", "IP invitado",
               "Puerto invitado"]

    def __init__(self, parent, forwards):
        super().__init__(parent, windowTitle="Reglas de reenvío de puertos")
        self.resize(720, 320)
        self.forwards = tuple(forwards)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.horizontalHeader().setStretchLastSection(True)
        for f in forwards:
            self._add(f)
        add, remove = QPushButton(icon("add"), "Añadir regla"), QPushButton(icon("delete"), "Quitar regla")
        add.clicked.connect(lambda: self._add(Forward(
            f"Regla {self.table.rowCount() + 1}", "tcp", "127.0.0.1", 2222, "", 22)))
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
        layout.addWidget(QLabel("Con 127.0.0.1 solo este equipo puede conectarse. Deja vacía la IP "
                                "del anfitrión para aceptar conexiones de toda la red.", wordWrap=True))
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
                QLineEdit(f.guest_ip, placeholderText="Automática"), ports[1])):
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
                raise ValueError("Hay dos reglas con el mismo puerto del anfitrión.")
        except ValueError as exc:
            QMessageBox.warning(self, "Reenvío de puertos", str(exc))
            return
        self.forwards = tuple(rules)
        self.accept()


class NicPage(QWidget):
    def __init__(self, nic: Nic | None, networks, session):
        super().__init__()
        self._origin = nic.origin if nic else None
        self._forwards = nic.forwards if nic else ()
        form = QFormLayout(self)
        self.enabled = QCheckBox("Habilitar adaptador de red", checked=nic is not None)
        nic = nic or (Nic("user", "", "virtio", "", True) if session else
                      Nic("network", networks[0] if networks else "", "virtio", "", True))
        self.kind, self.source, self.model = QComboBox(), QComboBox(editable=True), QComboBox()
        kinds = dict(NIC_KINDS)
        fill(self.kind, kinds, nic.kind)
        self.source.addItems(networks)
        self.source.setCurrentText(nic.source)
        fill(self.model, {"virtio": "Red paravirtualizada (virtio)", "e1000e": "Intel e1000e",
                          "e1000": "Intel e1000", "rtl8139": "Realtek RTL8139"}, nic.model)
        self.mac = QLineEdit(nic.mac, placeholderText="Se genera automáticamente")
        self.forward = QPushButton("Reenvío de puertos…")
        self.forward.clicked.connect(self._edit_forwards)
        self.connected = QCheckBox("Cable conectado", checked=nic.connected)
        rows = QWidget()
        inner = QFormLayout(rows)
        inner.setContentsMargins(0, 0, 0, 0)
        for label, w in (("Conectado a:", self.kind), ("Red o puente:", self.source),
                         ("Tipo de adaptador:", self.model), ("Dirección MAC:", self.mac),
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
        self.forward.setText(f"Reenvío de puertos ({len(self._forwards)})…")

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
    """Edita cfg al aceptar; los discos nuevos quedan en new_disks como (GiB, bus)."""

    def __init__(self, parent, cfg: DomainConfig, networks, limits, *, session, active, page="general"):
        super().__init__(parent, windowTitle=f"{cfg.name} — Configuración")
        self.resize(800, 540)
        self.cfg, self.networks, self.limits, self.session = cfg, networks, limits, session
        self.new_disks: list[tuple[int, str]] = []
        self.nav, self.stack = QListWidget(), QStackedWidget()
        self.nav.setFixedWidth(205)
        self.nav.setIconSize(QSize(26, 26))
        self.pages = []
        for key, title, build in (
                ("general", "General", self._general), ("system", "Sistema", self._system),
                ("display", "Pantalla", self._display), ("storage", "Almacenamiento", self._storage),
                ("audio", "Audio", self._audio), ("network", "Red", self._network),
                ("shares", "Carpetas compartidas", self._shares)):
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
            layout.addWidget(QLabel("⚠ La máquina está encendida: los cambios se aplicarán cuando la "
                                    "apagues y vuelvas a iniciarla, salvo el reenvío de puertos y "
                                    "las carpetas compartidas, que son inmediatos.", wordWrap=True))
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
        form.addRow("Nombre:", self.name)
        form.addRow("Tipo de sistema:", self.os)
        form.addRow("Descripción:", self.description)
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
        self.boot.setToolTip("Arrastra para cambiar el orden" if self.cfg.boot_editable else
                             "Esta máquina define el orden de arranque en cada dispositivo")
        self.efi = QCheckBox("Habilitar UEFI", checked=self.cfg.efi)
        self.tpm = QCheckBox("Habilitar TPM 2.0", checked=self.cfg.tpm)
        form.addRow("Memoria base:", self.memory)
        form.addRow("Procesadores:", self.cpus)
        if not self.cfg.is_qemu:
            return page
        form.addRow("Orden de arranque:", self.boot)
        form.addRow("Firmware:", self.efi)
        form.addRow("", QLabel("Cambiar el firmware puede impedir que arranque un sistema ya instalado.",
                               wordWrap=True))
        form.addRow("", self.tpm)
        return page

    def _display(self):
        page, form = self._form()
        self.video = QComboBox()
        fill(self.video, {"virtio": "virtio (Linux)", "qxl": "QXL (Windows, SPICE)",
                          "vga": "VGA estándar", "bochs": "Bochs (UEFI)"}, self.cfg.video)
        form.addRow("Controlador gráfico:", self.video)
        form.addRow("Protocolo:", QLabel(self.cfg.graphics.upper() or "Ninguno"))
        return page

    def _audio(self):
        page, form = self._form()
        self.sound = QComboBox()
        fill(self.sound, {"": "Deshabilitado", "ich9": "Intel HD Audio (ICH9)",
                          "ich6": "Intel HD Audio (ICH6)", "ac97": "ICH AC97"}, self.cfg.sound)
        form.addRow("Controlador:", self.sound)
        return page

    # --- Almacenamiento --------------------------------------------------------
    def _storage(self):
        page = QWidget()
        layout, bar = QVBoxLayout(page), QHBoxLayout()
        self.disks = QTreeWidget()
        self.disks.setHeaderLabels(["Dispositivo", "Medio"])
        self.disks.setColumnWidth(0, 190)
        layout.addWidget(self.disks)
        self.storage_buttons = {}
        for key, text, slot in (("new", "Disco nuevo…", self._new_disk),
                                ("existing", "Disco existente…", self._existing_disk),
                                ("optical", "Unidad óptica", self._new_optical),
                                ("iso", "Elegir ISO…", self._choose_iso),
                                ("eject", "Expulsar", lambda: self._set_iso("")),
                                ("remove", "Quitar", self._remove)):
            button = self.storage_buttons[key] = QPushButton(text)
            button.clicked.connect(slot)
            bar.addWidget(button)
        layout.addLayout(bar)
        layout.addWidget(QLabel("Quitar un disco solo lo desconecta: el archivo no se borra."))
        self.disks.currentItemChanged.connect(self._sync_storage)
        self._reload_disks()
        return page

    def _reload_disks(self):
        self.disks.clear()
        for d in self.cfg.disks:
            item = QTreeWidgetItem([f"{d.bus.upper()} {d.target}", Path(d.source).name or "Vacío"])
            item.setToolTip(1, d.source)
            item.setIcon(0, icon("cd" if d.device == "cdrom" else "storage"))
            item.setData(0, Qt.UserRole, ("disk", d.target, d.device))
            self.disks.addTopLevelItem(item)
        for i, (gib, bus) in enumerate(self.new_disks):
            item = QTreeWidgetItem([f"{bus.upper()} (nuevo)", f"{gib} GB, se creará al aceptar"])
            item.setIcon(0, icon("new"))
            item.setData(0, Qt.UserRole, ("pending", i, "disk"))
            self.disks.addTopLevelItem(item)
        self._sync_storage()

    def _current(self):
        item = self.disks.currentItem()
        return item.data(0, Qt.UserRole) if item else None

    def _sync_storage(self, *_):
        cur = self._current()
        optical = bool(cur) and cur[2] == "cdrom"
        self.storage_buttons["iso"].setEnabled(optical)
        self.storage_buttons["eject"].setEnabled(optical)
        self.storage_buttons["remove"].setEnabled(bool(cur))

    def _bus(self):
        own = next((d.bus for d in self.cfg.disks if d.device == "disk"), None)
        return own or PRESETS[self.cfg.os_id].bus

    def _new_disk(self):
        gib, ok = QInputDialog.getInt(self, "Disco nuevo", "Tamaño máximo (GB):", 20, 1, 8192)
        if ok:
            self.new_disks.append((gib, self._bus()))
            self._reload_disks()

    def _existing_disk(self):
        path = QFileDialog.getOpenFileName(self, "Elegir disco", "",
                                           "Discos (*.qcow2 *.img *.raw *.vdi *.vmdk *.vhdx)")[0]
        if path:
            fmt = {".img": "raw", ".raw": "raw"}.get(Path(path).suffix, Path(path).suffix[1:])
            self.cfg.add_disk(path, self._bus(), fmt=fmt)
            self._reload_disks()

    def _new_optical(self):
        self.cfg.add_disk("", "sata" if "q35" in self.cfg.machine else "scsi", "cdrom")
        self._reload_disks()

    def _choose_iso(self):
        path = QFileDialog.getOpenFileName(self, "Elegir imagen ISO", "", ISO_FILTER)[0]
        if path:
            self._set_iso(path)

    def _set_iso(self, path):
        self.cfg.set_media(self._current()[1], path)
        self._reload_disks()

    def _remove(self):
        kind, ref, _ = self._current()
        self.new_disks.pop(ref) if kind == "pending" else self.cfg.remove_disk(ref)
        self._reload_disks()

    def _network(self):
        tabs, nics = QTabWidget(), self.cfg.nics
        self.nic_pages = []
        for i in range(max(4, len(nics))):
            page = NicPage(nics[i] if i < len(nics) else None, self.networks, self.session)
            self.nic_pages.append(page)
            tabs.addTab(page, f"Adaptador {i + 1}")
        return tabs

    def _shares(self):
        page = QWidget()
        layout, bar = QVBoxLayout(page), QHBoxLayout()
        self.shares = list(self.cfg.shares)
        self.share_list = QTreeWidget(rootIsDecorated=False)
        self.share_list.setHeaderLabels(["Nombre", "Ruta"])
        self.share_list.setColumnWidth(0, 160)
        self.share_help = QLabel(wordWrap=True)
        self.share_help.setTextInteractionFlags(Qt.TextSelectableByMouse)
        add, remove = QPushButton(icon("add"), "Añadir…"), QPushButton(icon("delete"), "Quitar")
        add.clicked.connect(self._add_share)
        remove.clicked.connect(self._remove_share)
        self.share_list.currentItemChanged.connect(self._share_selected)
        for widget in (add, remove):
            bar.addWidget(widget)
        bar.addStretch()
        layout.addWidget(self.share_list)
        layout.addLayout(bar)
        layout.addWidget(self.share_help)
        self._reload_shares()
        return page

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
        note = "Mientras haya carpetas conectadas no se puede guardar el estado de la máquina."
        if 0 <= row < len(self.shares):
            how = ("Instala WinFsp y las herramientas virtio-win. Después, una sola vez, en "
                   f"PowerShell como administrador:\n{WINDOWS_SHARE_COMMAND}\n"
                   "Windows muestra una sola carpeta, como unidad Z:." if PRESETS[self.cfg.os_id].windows
                   else f"Para verla en el invitado:\n{self.shares[row].mount_command}")
            note = f"{how}\n\n{note}"
        self.share_help.setText(note)

    def _add_share(self):
        path = QFileDialog.getExistingDirectory(self, "Elegir carpeta")
        if not path:
            return
        name, ok = QInputDialog.getText(self, "Carpeta compartida", "Nombre en el invitado:",
                                        text=suggest_share_name(path))
        if not ok:
            return
        try:
            share = SharedFolder(name.strip(), path)
            if share.name in {s.name for s in self.shares}:
                raise ValueError(f"Ya hay una carpeta llamada «{share.name}».")
        except ValueError as exc:
            QMessageBox.warning(self, "Carpeta compartida", str(exc))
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
        c.set_nics([n for n in (p.value() for p in self.nic_pages) if n])
        if not c.is_qemu:
            return self.accept()
        if self.cfg.boot_editable:
            items = [self.boot.item(i) for i in range(self.boot.count())]
            c.boot_order = [i.data(Qt.UserRole) for i in items if i.checkState() == Qt.Checked]
        c.efi, c.tpm = self.efi.isChecked(), self.tpm.isChecked()
        c.video, c.sound = self.video.currentData(), self.sound.currentData()
        self.accept()
