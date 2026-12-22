"""Asistente «Nueva máquina virtual» y diálogo de conexiones."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSlider,
                               QSizePolicy, QSpinBox, QWidget, QWizard, QWizardPage)

from ..backend import Host, NewVM
from ..domxml import PRESETS
from .icons import os_icon
from .tasks import run_async


class SliderSpin(QWidget):
    """Deslizador con cuadro numérico, como en VirtualBox."""

    def __init__(self, low, high, suffix="", step=1):
        super().__init__()
        self.slider, self.spin = QSlider(Qt.Horizontal), QSpinBox()
        for w in (self.slider, self.spin):
            w.setRange(low, max(low, high))
            w.setSingleStep(step)
        self.slider.setPageStep(step * 4)
        self.spin.setSuffix(suffix)
        self.slider.valueChanged.connect(self.spin.setValue)
        self.spin.valueChanged.connect(self.slider.setValue)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.slider, 1)
        row.addWidget(self.spin)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.value, self.setValue = self.spin.value, self.spin.setValue

    def setMaximum(self, high):
        for w in (self.slider, self.spin):
            w.setMaximum(max(high, w.minimum()))


class FilePicker(QWidget):
    def __init__(self, title, pattern):
        super().__init__()
        self.edit = QLineEdit(placeholderText="Ninguna")
        browse = QPushButton("Examinar…")
        browse.clicked.connect(lambda: self._browse(title, pattern))
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.edit, 1)
        row.addWidget(browse)

    def _browse(self, title, pattern):
        path = QFileDialog.getOpenFileName(self, title, self.edit.text(), pattern)[0]
        if path:
            self.edit.setText(path)


ISO_FILTER = "Imágenes de disco óptico (*.iso);;Todos los archivos (*)"


def guess_os(text: str) -> str | None:
    text = text.lower()
    for os_id, words in (
            ("win11", ("windows 11", "win11", "windows11")),
            ("win10", ("windows", "win10")), ("bsd", ("bsd",)),
            ("linux", ("ubuntu", "debian", "fedora", "arch", "mint", "suse", "centos", "rocky",
                       "alma", "kali", "alpine", "linux", "manjaro", "nixos"))):
        if any(w in text for w in words):
            return os_id
    return None


class NewVMWizard(QWizard):
    """hosts: [(Host, etiqueta, guests, pools, (ram, cpus))] ya consultados."""

    def __init__(self, parent, hosts):
        super().__init__(parent, windowTitle="Crear máquina virtual")
        self.setWizardStyle(QWizard.ModernStyle)
        self.resize(680, 460)
        self._hosts = hosts
        self._os_touched = False
        self._build_identity()
        self._build_hardware()
        self._build_disk()
        self.host.currentIndexChanged.connect(self._host_changed)
        self.guest.currentIndexChanged.connect(self._guest_changed)
        self.os.currentIndexChanged.connect(self._apply_preset)
        self._host_changed()
        self._apply_preset()

    def _page(self, title, subtitle):
        page = QWizardPage()
        page.setTitle(title)
        page.setSubTitle(subtitle)
        self.addPage(page)
        return page, QFormLayout(page)

    def _build_identity(self):
        page, form = self._page("Nombre y sistema operativo",
                                "Elige un nombre y, si quieres, la imagen ISO de instalación.")
        self.name, self.iso = QLineEdit(), FilePicker("Elegir imagen ISO", ISO_FILTER)
        self.host, self.os, self.guest = QComboBox(), QComboBox(), QComboBox()
        for entry in self._hosts:
            self.host.addItem(entry[1])
        for p in PRESETS.values():
            self.os.addItem(os_icon(p.id), p.label, p.id)
        for label, widget in (("Nombre:", self.name), ("Conexión:", self.host),
                              ("Imagen ISO:", self.iso), ("Tipo de sistema:", self.os),
                              ("Virtualización:", self.guest)):
            form.addRow(label, widget)
        page.registerField("name*", self.name)
        self.os.activated.connect(lambda _: setattr(self, "_os_touched", True))
        self.name.textEdited.connect(self._guess)
        self.iso.edit.textChanged.connect(self._guess)

    def _build_hardware(self):
        _, form = self._page("Hardware", "Memoria, procesadores y firmware de la máquina.")
        self.memory = SliderSpin(128, 128, " MB", 128)  # el máximo lo pone _host_changed
        self.cpus = SliderSpin(1, 1)
        self.efi = QCheckBox("Habilitar UEFI")
        self.efi_note = QLabel("Con UEFI, las instantáneas solo se pueden tomar con la máquina apagada.",
                               wordWrap=True)
        form.addRow("Memoria base:", self.memory)
        form.addRow("Procesadores:", self.cpus)
        form.addRow("", self.efi)
        form.addRow("", self.efi_note)

    def _build_disk(self):
        _, form = self._page("Disco duro virtual",
                             "El archivo qcow2 crece según se usa, hasta el tamaño máximo.")
        self.with_disk = QCheckBox("Crear un disco duro virtual", checked=True)
        self.disk, self.pool = SliderSpin(1, 2048, " GB"), QComboBox()
        self.with_disk.toggled.connect(self.disk.setEnabled)
        self.with_disk.toggled.connect(self.pool.setEnabled)
        form.addRow("", self.with_disk)
        form.addRow("Tamaño:", self.disk)
        form.addRow("Guardar en el pool:", self.pool)

    def _guess(self, *_):
        found = guess_os(f"{self.name.text()} {self.iso.edit.text().rsplit('/', 1)[-1]}")
        if found and not self._os_touched:
            self.os.setCurrentIndex(self.os.findData(found))

    def _host_changed(self, *_):
        _, _, guests, pools, (ram, cpus) = self._hosts[self.host.currentIndex()]
        self.memory.setMaximum(ram)
        self.cpus.setMaximum(cpus)
        self.guest.clear()
        for arch, virt in guests:
            mode = "KVM, acelerada por hardware" if virt == "kvm" else "QEMU, emulación por software"
            self.guest.addItem(f"{arch} — {mode}", (arch, virt))
        self.pool.clear()
        self.pool.addItems(pools)

    def _guest_changed(self, *_):
        x86 = (self.guest.currentData() or ("x86_64",))[0] == "x86_64"
        for i in range(self.os.count()):
            windows = PRESETS[self.os.itemData(i)].windows
            self.os.model().item(i).setEnabled(x86 or not windows)
        if not x86 and PRESETS[self.os.currentData()].windows:
            self.os.setCurrentIndex(self.os.findData("linux"))
        self._update_efi()

    def _update_efi(self):
        x86 = (self.guest.currentData() or ("x86_64",))[0] == "x86_64"
        secure = PRESETS[self.os.currentData()].secure
        self.efi.setEnabled(x86 and not secure)
        if not x86 or secure:
            self.efi.setChecked(True)

    def _apply_preset(self, *_):
        p = PRESETS[self.os.currentData()]
        self.memory.setValue(p.memory)
        self.cpus.setValue(p.cpus)
        self.disk.setValue(p.disk)
        self.efi.setChecked(p.efi)
        self._update_efi()

    def result_spec(self) -> tuple[Host, NewVM]:
        arch, virt = self.guest.currentData()
        return self._hosts[self.host.currentIndex()][0], NewVM(
            name=self.name.text().strip(), os_id=self.os.currentData(),
            memory=self.memory.value(), cpus=self.cpus.value(),
            disk_gib=self.disk.value() if self.with_disk.isChecked() else 0,
            iso=self.iso.edit.text().strip(), efi=self.efi.isChecked(),
            pool=self.pool.currentText(), virt=virt, arch=arch)


CONNECTIONS = [
    ("QEMU/KVM — usuario", "qemu:///session"),
    ("QEMU/KVM — sistema", "qemu:///system"),
    ("QEMU/KVM — remoto por SSH", "qemu+ssh://usuario@servidor/system?no_tty=1"),
    ("LXC (contenedores)", "lxc:///system"),
    ("Xen", "xen:///system"),
    ("bhyve (FreeBSD)", "bhyve+ssh://usuario@servidor/system?no_tty=1"),
    ("Otra URI de libvirt", ""),
]


class ConnectionDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent, windowTitle="Añadir conexión")
        self.setMinimumWidth(520)
        form = QFormLayout(self)
        self.kind, self.uri = QComboBox(), QLineEdit()
        for label, uri in CONNECTIONS:
            self.kind.addItem(label, uri)
        self.kind.currentIndexChanged.connect(lambda: self.uri.setText(self.kind.currentData()))
        self.kind.setCurrentIndex(2)
        self.status = QLabel("Las conexiones SSH necesitan acceso por llave, sin contraseña.",
                             wordWrap=True)
        form.addRow("Hipervisor:", self.kind)
        form.addRow("URI:", self.uri)
        form.addRow(self.status)
        self.box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.box.button(QDialogButtonBox.Ok).setText("Conectar")
        self.box.accepted.connect(self._try)
        self.box.rejected.connect(self.reject)
        form.addRow(self.box)

    def _try(self):
        uri = self.uri.text().strip()
        if not uri:
            return
        ok = self.box.button(QDialogButtonBox.Ok)
        ok.setEnabled(False)
        self.status.setText("Conectando…")

        def failed(exc):
            ok.setEnabled(True)
            self.status.setText(f"No se pudo conectar: {exc}")
        run_async(lambda: Host(uri).list_vms(), lambda _: self.accept(), failed)
