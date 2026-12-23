"""Asistente «Nueva máquina virtual» y diálogo de conexiones."""
from dataclasses import replace
from functools import partial
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QSizePolicy, QSlider, QSpinBox, QVBoxLayout, QWidget, QWizard,
                               QWizardPage)

from ..advice import Machine, recommend, size, warnings
from ..backend import Host, NewVM
from ..containers import DOCKER, PODMAN
from ..domxml import PRESETS, guess_os
from ..external import LOOSE, VBOX
from ..hosts import open_host
from ..osinfo import OSInfo, identify
from ..unattended import EDITIONS, Answers, iso_tool, system_locale, system_user
from .icons import icon, os_icon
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


class Recommended(QFrame):
    """Panel con lo que se sugiere y por qué; solo cambia algo al pulsar «Aplicar»."""

    def __init__(self, units):
        super().__init__(frameShape=QFrame.StyledPanel)
        self._units = units  # campo -> (nombre, función de texto)
        self.title, self.text = QLabel(), QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.title.setTextFormat(Qt.PlainText)
        font = self.title.font()
        font.setBold(True)
        self.title.setFont(font)
        self.apply = QPushButton("Aplicar")
        picture = QLabel()
        picture.setPixmap(icon("tip").pixmap(24, 24))
        head = QHBoxLayout()
        head.addWidget(picture)
        head.addWidget(self.title, 1)
        head.addWidget(self.apply)
        box = QVBoxLayout(self)
        box.addLayout(head)
        box.addWidget(self.text)

    def show_tips(self, name, tips):
        self.title.setText(f"Recomendado para {name}")
        self.text.setText("\n".join(f"{label}: {text(tips[field].value)}. {tips[field].why}"
                                    for field, (label, text) in self._units.items()))


def warning_label():
    label = QLabel(wordWrap=True, textFormat=Qt.PlainText, objectName="warning")
    label.setStyleSheet("#warning { background: #fff3cd; color: #664d03; border-radius: 4px; padding: 6px; }")
    label.hide()
    return label


class NewVMWizard(QWizard):
    """hosts: [(Host, etiqueta, guests, {pool: GiB libres}, Machine)] ya consultados."""

    def __init__(self, parent, hosts):
        super().__init__(parent, windowTitle="Crear máquina virtual")
        self.setWizardStyle(QWizard.ModernStyle)
        self.resize(680, 520)
        self._hosts = hosts
        self._os_touched = self._guest_touched = self._setting = False
        self._touched = set()  # valores que cambió la persona: ya no se tocan solos
        self.info: OSInfo | None = None  # sistema reconocido en la ISO
        self._build_identity()
        self._build_hardware()
        self._build_disk()
        self._build_unattended()
        self._fields = {"memory": self.memory, "cpus": self.cpus, "disk": self.disk}
        for name, widget in self._fields.items():
            widget.spin.valueChanged.connect(partial(self._edited, name))
        self.hardware_tips.apply.clicked.connect(lambda: self._apply_tips("memory", "cpus"))
        self.disk_tips.apply.clicked.connect(lambda: self._apply_tips("disk"))
        self.host.currentIndexChanged.connect(self._host_changed)
        self.guest.currentIndexChanged.connect(self._guest_changed)
        self.pool.currentIndexChanged.connect(self._recommend)
        self.with_disk.toggled.connect(self._check)
        self.os.currentIndexChanged.connect(self._apply_preset)
        self._iso_timer = QTimer(self, singleShot=True, interval=400)
        self._iso_timer.timeout.connect(self._identify)
        self._host_changed()
        self._apply_preset()

    def _page(self, title, subtitle):
        page = QWizardPage()
        page.setTitle(title)
        page.setSubTitle(subtitle)
        self.addPage(page)
        form = QFormLayout()
        QVBoxLayout(page).addLayout(form)
        return page, form

    @staticmethod
    def _panels(page, *widgets):
        for widget in widgets:
            page.layout().addWidget(widget)
        page.layout().addStretch()

    def _build_identity(self):
        page, form = self._page("Nombre y sistema operativo",
                                "Elige un nombre y, si quieres, la imagen ISO de instalación.")
        self.name, self.iso = QLineEdit(), FilePicker("Elegir imagen ISO", ISO_FILTER)
        self.host, self.os, self.guest = QComboBox(), QComboBox(), QComboBox()
        self.found = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.general_warning = warning_label()
        for entry in self._hosts:
            self.host.addItem(entry[1])
        for p in PRESETS.values():
            self.os.addItem(os_icon(p.id), p.label, p.id)
        for label, widget in (("Nombre:", self.name), ("Conexión:", self.host),
                              ("Imagen ISO:", self.iso), ("", self.found), ("Tipo de sistema:", self.os),
                              ("Virtualización:", self.guest)):
            form.addRow(label, widget)
        self._panels(page, self.general_warning)
        page.registerField("name*", self.name)
        self.os.activated.connect(lambda _: setattr(self, "_os_touched", True))
        self.guest.activated.connect(lambda _: setattr(self, "_guest_touched", True))
        self.name.textEdited.connect(self._guess)
        self.iso.edit.textChanged.connect(self._iso_changed)

    def _build_hardware(self):
        page, form = self._page("Hardware", "Memoria, procesadores y firmware de la máquina.")
        self.memory = SliderSpin(128, 128, " MB", 128)  # el máximo lo pone _host_changed
        self.cpus = SliderSpin(1, 1)
        self.efi = QCheckBox("Habilitar UEFI")
        self.efi_note = QLabel("Con UEFI, las instantáneas solo se pueden tomar con la máquina apagada.",
                               wordWrap=True)
        self.hardware_tips = Recommended({"memory": ("Memoria", size), "cpus": ("Procesadores", str)})
        self.hardware_warning = warning_label()
        form.addRow("Memoria base:", self.memory)
        form.addRow("Procesadores:", self.cpus)
        form.addRow("", self.efi)
        form.addRow("", self.efi_note)
        self._panels(page, self.hardware_tips, self.hardware_warning)

    def _build_disk(self):
        page, form = self._page("Disco duro virtual",
                             "El archivo qcow2 crece según se usa, hasta el tamaño máximo.")
        self.with_disk = QCheckBox("Crear un disco duro virtual", checked=True)
        self.disk, self.pool = SliderSpin(1, 2048, " GB"), QComboBox()
        self.with_disk.toggled.connect(self.disk.setEnabled)
        self.with_disk.toggled.connect(self.pool.setEnabled)
        self.disk_tips = Recommended({"disk": ("Disco", lambda n: f"{n} GB")})
        self.disk_warning = warning_label()
        form.addRow("", self.with_disk)
        form.addRow("Tamaño:", self.disk)
        form.addRow("Guardar en el pool:", self.pool)
        self._panels(page, self.disk_tips, self.disk_warning)

    def _build_unattended(self):
        page, form = self._page("Instalación automática", "BoxEmu puede responder el instalador de Windows por ti.")
        self.auto = QCheckBox("Instalar Windows sin preguntas")
        self.user = QLineEdit(system_user(), maxLength=20)
        self.password, self.edition = QLineEdit(echoMode=QLineEdit.Password), QComboBox()
        for key, (label, _) in EDITIONS.items():
            self.edition.addItem(label, key)
        self.keyboard = QLineEdit(system_locale())
        tools = Host.find_virtio_win()
        self.tools = QCheckBox("Instalar los complementos (pantalla, portapapeles, red)", checked=bool(tools),
                               enabled=bool(tools))
        self.tools_note = QLabel("" if tools else "Para los complementos, descarga antes virtio-win.iso en tu "
                                 "carpeta de descargas.", wordWrap=True)
        self.license = QCheckBox("Acepto los términos de licencia de Windows")
        self.auto_problem = warning_label()
        form.addRow(self.auto)
        self._auto_fields = (self.user, self.password, self.edition, self.keyboard, self.license)
        for label, widget in (("Usuario:", self.user), ("Contraseña:", self.password),
                              ("Edición:", self.edition), ("Teclado y región:", self.keyboard),
                              ("", self.tools), ("", self.tools_note), ("", self.license)):
            form.addRow(label, widget)
        note = QLabel("La contraseña se guarda en un archivo que solo tú puedes leer y se borra al terminar. "
                      "Windows se instala sin activar; necesitas tu propia licencia.", wordWrap=True)
        self._panels(page, note, self.auto_problem)

        def toggle(on):
            for widget in self._auto_fields:
                widget.setEnabled(on)
            self.tools.setEnabled(on and bool(tools))
        self.auto.toggled.connect(toggle)
        toggle(False)

    def _can_automate(self) -> bool:
        info, host = self._known(), self._hosts[self.host.currentIndex()][0]
        return bool(info and info.preset == "win11" and info.arch == "x86_64" and info.language and iso_tool()
                    and host.can_import and self.with_disk.isChecked())

    def nextId(self):
        following = super().nextId()
        return -1 if following == self.pageIds()[-1] and not self._can_automate() else following

    def answers(self) -> Answers | None:
        if not (self._can_automate() and self.auto.isChecked()):
            return None
        return Answers(self.user.text().strip(), self.password.text(), "", self.edition.currentData(),
                       self._known().language, self.keyboard.text().strip(), self.tools.isChecked(),
                       self.license.isChecked())

    def validateCurrentPage(self):
        answers = self.answers() if self.currentId() == self.pageIds()[-1] else None
        problem = answers.problem() if answers else ""
        self.auto_problem.setText(problem)
        self.auto_problem.setVisible(bool(problem))
        return not problem and super().validateCurrentPage()

    # --- Reconocer el sistema ---------------------------------------------------------
    def _iso_changed(self, *_):
        self.info = None
        self.found.setText("")
        self._guess()
        self._recommend()
        self._iso_timer.start()

    def _identify(self):
        path = self.iso.edit.text().strip()
        host = self._hosts[self.host.currentIndex()][0]
        if not path or not host.local:  # en un servidor remoto la ruta es de allá
            return
        self.found.setText("Reconociendo la imagen…")

        def done(info):
            if self.iso.edit.text().strip() != path:
                return  # se eligió otra mientras tanto
            self.info = info
            self.found.setText(f"Se reconoció: {info.name}" if info else
                               "No se reconoció el sistema de esta imagen. Elígelo abajo."
                               if Path(path).is_file() else "No existe ese archivo.")
            self._guess()
            guest = next((i for i in range(self.guest.count())
                          if info and self.guest.itemData(i)[0] == info.arch), -1)
            if guest >= 0 and not self._guest_touched and self.guest.currentData()[0] != info.arch:
                self.guest.setCurrentIndex(guest)
            self._recommend()
        run_async(lambda: identify(path), done)

    def _guess(self, *_):
        found = self.info.preset if self.info else guess_os(
            f"{self.name.text()} {self.iso.edit.text().rsplit('/', 1)[-1]}")
        if found and not self._os_touched:
            self.os.setCurrentIndex(self.os.findData(found))

    def _known(self) -> OSInfo | None:
        """Los datos de la ISO solo sirven si no se eligió otro sistema a mano."""
        return self.info if self.info and self.info.preset == self.os.currentData() else None

    # --- Recomendaciones ----------------------------------------------------------------
    def _machine(self) -> Machine:
        entry = self._hosts[self.host.currentIndex()]
        return replace(entry[4], free_disk=entry[3].get(self.pool.currentText(), 0))

    def _edited(self, name, *_):
        if not self._setting:
            self._touched.add(name)
            self._check()

    def _set(self, name):
        self._setting = True
        self._fields[name].setValue(self.tips[name].value)
        self._setting = False

    def _apply_tips(self, *names):
        for name in names:
            self._touched.discard(name)
            self._set(name)
        self._check()

    def _recommend(self, *_):
        info = self._known()
        self.tips = recommend(self.os.currentData(), info, self._machine())
        name = info.name if info else PRESETS[self.os.currentData()].label
        for panel in (self.hardware_tips, self.disk_tips):
            panel.show_tips(name, self.tips)
        for field in self._fields:
            if field not in self._touched:
                self._set(field)
        self._check()

    def _check(self, *_):
        arch, virt = self.guest.currentData() or ("x86_64", "kvm")
        found = warnings(self._known(), self._machine(), memory=self.memory.value(),
                         cpus=self.cpus.value(), arch=arch, virt=virt,
                         disk=self.disk.value() if self.with_disk.isChecked() else 0)
        for label, texts in ((self.general_warning, found["general"]),
                             (self.hardware_warning, found["hardware"]),
                             (self.disk_warning, found["disk"])):
            label.setText("\n".join(texts))
            label.setVisible(bool(texts))
        differs = {n for n, w in self._fields.items() if w.value() != self.tips[n].value}
        self.hardware_tips.apply.setEnabled(bool(differs & {"memory", "cpus"}))
        self.disk_tips.apply.setEnabled("disk" in differs and self.with_disk.isChecked())

    def _host_changed(self, *_):
        host, _, guests, pools, machine = self._hosts[self.host.currentIndex()]
        self._setting = True
        self.memory.setMaximum(machine.memory)
        self.cpus.setMaximum(machine.cpus)
        self._setting = False
        self.guest.blockSignals(True)
        self.guest.clear()
        for arch, virt in guests:
            mode = "KVM, acelerada por hardware" if virt == "kvm" else "QEMU, emulación por software"
            self.guest.addItem(f"{arch} — {mode}", (arch, virt))
        self.guest.blockSignals(False)
        self.pool.blockSignals(True)
        self.pool.clear()
        self.pool.addItems(list(pools))
        self.pool.blockSignals(False)
        self._guest_changed()
        self._iso_changed()

    def _guest_changed(self, *_):
        x86 = (self.guest.currentData() or ("x86_64",))[0] == "x86_64"
        for i in range(self.os.count()):
            windows = PRESETS[self.os.itemData(i)].windows
            self.os.model().item(i).setEnabled(x86 or not windows)
        if not x86 and PRESETS[self.os.currentData()].windows:
            self.os.setCurrentIndex(self.os.findData("linux"))
        self._update_efi()
        self._recommend()

    def _update_efi(self):
        x86 = (self.guest.currentData() or ("x86_64",))[0] == "x86_64"
        secure = PRESETS[self.os.currentData()].secure
        self.efi.setEnabled(x86 and not secure)
        if not x86 or secure:
            self.efi.setChecked(True)

    def _apply_preset(self, *_):
        self.efi.setChecked(PRESETS[self.os.currentData()].efi)
        self._update_efi()
        self._recommend()

    def result_spec(self) -> tuple[Host, NewVM]:
        arch, virt = self.guest.currentData()
        info = self._known()
        return self._hosts[self.host.currentIndex()][0], NewVM(
            name=self.name.text().strip(), os_id=self.os.currentData(),
            memory=self.memory.value(), cpus=self.cpus.value(),
            disk_gib=self.disk.value() if self.with_disk.isChecked() else 0,
            iso=self.iso.edit.text().strip(), efi=self.efi.isChecked(),
            pool=self.pool.currentText(), virt=virt, arch=arch, osinfo=info.id if info else "",
            answers=self.answers())


CONNECTIONS = [
    ("QEMU/KVM — usuario", "qemu:///session"),
    ("QEMU/KVM — sistema", "qemu:///system"),
    ("QEMU/KVM — remoto por SSH", "qemu+ssh://usuario@servidor/system?no_tty=1"),
    ("Docker (contenedores)", DOCKER),
    ("Podman (contenedores del usuario)", PODMAN),
    ("VirtualBox", VBOX),
    ("QEMU iniciado fuera de BoxEmu", LOOSE),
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
        run_async(lambda: open_host(uri).list_vms(), lambda _: self.accept(), failed)
