"""Diálogos «Nueva máquina virtual» y «Añadir conexión»."""
import sys
from dataclasses import replace
from functools import partial
from html import escape
from pathlib import Path

from PySide6.QtCore import QStandardPaths, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea,
                               QSizePolicy, QSlider, QSpinBox, QVBoxLayout, QWidget)

from .. import autoinstall, cloudimages, disks, proxmox
from ..advice import Machine, recommend, size, warnings
from ..backend import BackendError, Host, NewVM
from ..containers import DOCKER, PODMAN
from ..domxml import PRESETS, guess_os
from ..external import LOOSE, VBOX
from ..hosts import open_host
from ..i18n import tr, trc
from ..incus import INCUS
from ..osinfo import OSInfo, expected, identify
from ..unattended import EDITIONS, Answers, iso_tool, system_locale, system_user
from ..versions import UEFI
from .icons import icon, os_icon
from .tasks import run_async
from .widgets import Expander, tool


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
        self.edit = QLineEdit(placeholderText=trc("fem", "None"))
        self.button = browse = QPushButton(tr("Browse…"))
        browse.clicked.connect(lambda: self._browse(title, pattern))
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.edit, 1)
        row.addWidget(browse)

    def _browse(self, title, pattern):
        path = QFileDialog.getOpenFileName(self, title, self.edit.text(), pattern)[0]
        if path:
            self.edit.setText(path)


def nearby_isos() -> list[str]:
    """Imágenes ISO de la carpeta de descargas, la más reciente primero."""
    folder = Path(QStandardPaths.writableLocation(QStandardPaths.DownloadLocation))
    try:
        return [str(p) for p in sorted(folder.glob("*.iso"), key=lambda p: -p.stat().st_mtime)]
    except OSError:
        return []


class IsoPicker(FilePicker):
    """Ofrece las ISO de Descargas; también se puede buscar, escribir otra o elegirla del catálogo."""
    only_download = Signal(object)  # isos.Iso
    offers_only = True

    def __init__(self):
        super().__init__(tr("Choose ISO image"), IMAGE_FILTER)
        self._pending = None  # (ruta que tendrá, isos.Iso)
        self.combo = QComboBox(editable=True)
        self.combo.setInsertPolicy(QComboBox.NoInsert)
        self.combo.addItems(["", *nearby_isos()])
        self.combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.combo.setMinimumContentsLength(20)
        self.combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.layout().replaceWidget(self.edit, self.combo)
        self.edit.deleteLater()
        self.edit = self.combo.lineEdit()
        self.edit.setPlaceholderText(tr("Choose an installation image, or leave it empty"))
        self.download = QPushButton(tr("Download…"))
        self.download.clicked.connect(self._download)
        self.layout().addWidget(self.download)

    def pending(self):
        """La ISO del catálogo que habrá que descargar, mientras no se elija otra."""
        return self._pending[1] if self._pending and self._pending[0] == self.edit.text() else None

    def _download(self):
        from .iso_dialog import IsoDialog
        dialog = IsoDialog(self.window())
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        dialog.only.setVisible(self.offers_only)

        def chosen():
            if dialog.only_download:
                self.only_download.emit(dialog.choice)
                return
            path = str(dialog.folder / dialog.choice.result.file)
            self._pending = path, dialog.choice
            self.edit.setText("")  # aunque fuera la misma ruta, se reconoce otra vez
            self.edit.setText(path)
        dialog.accepted.connect(chosen)
        dialog.open()


def mode_switch(dialog, current, available) -> QWidget:
    """Arriba de los dos diálogos de creación: pasa de máquina a contenedor y viceversa."""
    bar = QWidget()
    row = QHBoxLayout(bar)
    row.setContentsMargins(0, 0, 0, 0)
    for key, text in (("vm", tr("Virtual machine")), ("container", tr("Container"))):
        button = tool(text)
        button.setCheckable(True)
        button.setChecked(key == current)
        button.setEnabled(key == current or available)
        if key == current:
            button.clicked.connect(lambda _=False, b=button: b.setChecked(True))
        else:
            button.clicked.connect(lambda: (dialog.reject(), dialog.switched.emit()))
        row.addWidget(button)
    row.addStretch()
    return bar


NEW_DISK, OWN_DISK, CLOUD_DISK, NO_DISK = "new", "own", "cloud", "none"
ISO_FILTER = tr("Optical disc images (*.iso);;All files (*)")
IMAGE_FILTER = tr("Optical disc images (*.iso)") + ";;" + disks.FLOPPY_FILTER


class Recommended(QFrame):
    """Panel con lo que se sugiere y por qué; el botón solo sale si se cambió algo."""

    def __init__(self, units):
        super().__init__(frameShape=QFrame.StyledPanel)
        self._units = units  # campo -> (nombre, función de texto)
        self.title, self.text = QLabel(), QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.title.setTextFormat(Qt.PlainText)
        font = self.title.font()
        font.setBold(True)
        self.title.setFont(font)
        self.apply = QPushButton(tr("Back to the recommended settings"))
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
        self.title.setText(tr("Recommended for {name}", name=name))
        self.text.setText("\n".join(f"{label}: {text(tips[field].value)}. {tips[field].why}"
                                    for field, (label, text) in self._units.items() if field in tips))


def warning_label():
    label = QLabel(wordWrap=True, textFormat=Qt.PlainText, objectName="warning")
    label.setStyleSheet("#warning { background: #fff3cd; color: #664d03; border-radius: 4px; padding: 6px; }")
    label.hide()
    return label


class NewVMDialog(QDialog):
    """hosts: [(Host, etiqueta, guests, {pool: GiB libres}, Machine)] ya consultados.

    names: {uri: {nombre: está en la papelera}}, para no repetirlos.
    """
    switched = Signal()

    def __init__(self, parent, hosts, names=None, containers=False):
        super().__init__(parent, windowTitle=tr("New virtual machine"))
        self._hosts, self._names = hosts, names or {}
        self._os_touched = self._guest_touched = self._setting = self._name_touched = False
        self._probing = ""  # disco que se está leyendo
        self._loading_images, self._images_error = False, ""
        self._touched = set()  # valores que cambió la persona: ya no se tocan solos
        self.info: OSInfo | None = None  # sistema reconocido en la ISO
        self.own: disks.DiskInfo | None = None  # el disco elegido, si sirve
        self.start_now = True
        self._build(containers)
        self._fields = {"memory": self.memory, "cpus": self.cpus, "disk": self.disk}
        for name, widget in self._fields.items():
            widget.spin.valueChanged.connect(partial(self._edited, name))
        self.panel.apply.clicked.connect(self._apply_tips)
        self.host.currentIndexChanged.connect(self._host_changed)
        self.guest.currentIndexChanged.connect(self._guest_changed)
        self.pool.currentIndexChanged.connect(self._recommend)
        self.disk_from.currentIndexChanged.connect(self._disk_from_changed)
        self.own_disk.edit.textChanged.connect(self._own_disk_changed)
        self.copy_disk.toggled.connect(self._explain_disk)
        self.copy_disk.toggled.connect(self._recommend)
        self.auto.toggled.connect(self._recommend)
        self.image.currentIndexChanged.connect(self._image_changed)
        self._disk_timer = QTimer(self, singleShot=True, interval=400)
        self._disk_timer.timeout.connect(self._probe_disk)
        self.os.currentIndexChanged.connect(self._apply_preset)
        self._iso_timer = QTimer(self, singleShot=True, interval=400)
        self._iso_timer.timeout.connect(self._identify)
        self._host_changed()
        self._apply_preset()
        self._fit()

    # --- Construcción -----------------------------------------------------------------
    def _build(self, containers):
        self.iso, self.name = IsoPicker(), QLineEdit(placeholderText=tr("Suggested when you choose the image"))
        self.host, self.os, self.guest = QComboBox(), QComboBox(), QComboBox()
        self.found = QLabel(wordWrap=True, textFormat=Qt.PlainText, objectName="dim")
        for entry in self._hosts:
            self.host.addItem(entry[1])
        for p in PRESETS.values():
            self.os.addItem(os_icon(p.id), p.label, p.id)
        self.disk_from = QComboBox()
        for text, key in ((tr("Create a new one"), NEW_DISK), (tr("Use one I already have"), OWN_DISK),
                          (tr("Download a system ready to use"), CLOUD_DISK),
                          (trc("disk", "None"), NO_DISK)):
            self.disk_from.addItem(text, key)
        self.own_disk = FilePicker(tr("Choose disk"), disks.FILTER)
        self.own_disk.edit.setPlaceholderText(tr("Disk image: qcow2, raw, VDI, VMDK or VHD"))
        self.image = QComboBox()
        self.copy_disk = QCheckBox(tr("Work on a copy and leave the original untouched"))
        self.disk_note = QLabel(wordWrap=True, textFormat=Qt.PlainText, objectName="dim")
        top = QFormLayout()
        for label, widget in ((tr("ISO image:"), self.iso), ("", self.found), (tr("System:"), self.os),
                              (tr("Name:"), self.name), (tr("Hard disk:"), self.disk_from), ("", self.own_disk),
                              ("", self.image), ("", self.copy_disk), ("", self.disk_note)):
            top.addRow(label, widget)
        self.top = top
        for widget in (self.own_disk, self.image, self.copy_disk, self.disk_note):
            top.setRowVisible(widget, False)
        self.panel = Recommended({"memory": (tr("Memory"), size), "cpus": (tr("Processors"), str),
                                  "disk": (tr("Disk"), lambda n: f"{n} GB")})

        self.memory = SliderSpin(64, 64, " MB", 64)  # el máximo lo pone _host_changed
        self.cpus = SliderSpin(1, 1)
        self.disk, self.pool = SliderSpin(1, 2048, " GB"), QComboBox()
        self.efi = QCheckBox(tr("Enable UEFI"))
        self.efi.setToolTip(tr("With UEFI, snapshots of a running machine need libvirt {version} or later.",
                                version=".".join(map(str, UEFI))))
        options = QWidget()
        form = QFormLayout(options)
        form.setContentsMargins(18, 0, 0, 0)
        for label, widget in ((tr("Memory:"), self.memory), (tr("Processors:"), self.cpus),
                              (tr("Disk size:"), self.disk), (tr("Store in pool:"), self.pool),
                              (tr("Connection:"), self.host), (tr("Virtualization:"), self.guest), ("", self.efi)):
            form.addRow(label, widget)
        self.more = Expander(tr("Change memory, disk, connection and more"), options)
        self.more.toggled.connect(lambda _: self._fit())
        self.general_warning, self.hardware_warning, self.disk_warning, self.problem = (
            warning_label() for _ in range(4))

        content = QWidget()
        column = QVBoxLayout(content)
        column.setSpacing(12)
        column.addWidget(mode_switch(self, "vm", containers))
        column.addLayout(top)
        for widget in (self.panel, self._build_unattended(), self.more, options, self.general_warning,
                       self.hardware_warning, self.disk_warning):
            column.addWidget(widget)
        column.addStretch()
        self.area = QScrollArea(widgetResizable=True)
        self.area.setWidget(content)

        self.box = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.create_only = self.box.addButton(tr("Create only"), QDialogButtonBox.ActionRole)
        self.ok = self.box.addButton(tr("Create and start"), QDialogButtonBox.AcceptRole)
        self.ok.setProperty("primary", True)
        self.ok.setDefault(True)
        self.create_only.clicked.connect(lambda: self._finish(False))
        self.box.accepted.connect(lambda: self._finish(True))
        self.box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(self.area, 1)
        layout.addWidget(self.problem)
        layout.addWidget(self.box)
        self.os.activated.connect(lambda _: setattr(self, "_os_touched", True))
        self.guest.activated.connect(lambda _: setattr(self, "_guest_touched", True))
        self.name.textEdited.connect(self._name_edited)
        self.name.textChanged.connect(self._check)
        self.iso.edit.textChanged.connect(self._iso_changed)

    def _fit(self):
        """Tan alto como haga falta, sin salirse de la pantalla."""
        self.area.widget().layout().activate()
        wanted = self.area.widget().sizeHint().height() + self.box.sizeHint().height() + 70
        self.resize(max(self.width(), 700), min(max(wanted, 430), int(self.screen().availableSize().height() * 0.88)))

    def _build_unattended(self) -> QWidget:
        self.auto = QCheckBox(tr("Install Windows without questions"))
        self.user = QLineEdit(maxLength=32)
        self.password, self.edition = QLineEdit(echoMode=QLineEdit.Password), QComboBox()
        for key, (label, _) in EDITIONS.items():
            self.edition.addItem(label, key)
        self.keyboard, self.language = QLineEdit(), QLineEdit(autoinstall.host_language())
        tools = Host.find_virtio_win()
        self.tools = QCheckBox(tr("Install the add-ons (display, clipboard, network)"), checked=bool(tools),
                               enabled=bool(tools))
        self.license = QCheckBox(tr("I accept the Windows license terms"))
        questions = QWidget()
        form = QFormLayout(questions)
        form.setContentsMargins(18, 0, 0, 0)
        self.desktop = QCheckBox(tr("Install the desktop (GNOME)"), checked=True)
        self.auto_note = QLabel(wordWrap=True, objectName="dim")
        for label, widget in ((tr("User:"), self.user), (tr("Password:"), self.password), (tr("Edition:"),
                                                                                           self.edition),
                              (tr("Language and region:"), self.language), (tr("Keyboard:"), self.keyboard),
                              ("", self.desktop), ("", self.tools), ("", self.license), ("", self.auto_note)):
            form.addRow(label, widget)
        self._auto_form, self._auto_system = form, ""
        questions.hide()
        self.auto.toggled.connect(questions.setVisible)
        self.auto.toggled.connect(lambda _: self._fit())
        self.unattended = QWidget()
        column = QVBoxLayout(self.unattended)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(self.auto)
        column.addWidget(questions)
        self.unattended.hide()
        return self.unattended

    def _can_automate(self) -> str:
        """El sistema que se puede instalar solo: «windows», «ubuntu», «debian», «fedora», «freebsd» o vacío.

        «cloud»: un disco ya instalado al que solo le falta el usuario.
        """
        info, host = self._known(), self._hosts[self.host.currentIndex()][0]
        if self.disk_from.currentData() == CLOUD_DISK:
            return autoinstall.CLOUD if self.image.currentData() and not self._image_problem() else ""
        if self.disk_from.currentData() == OWN_DISK:
            return autoinstall.CLOUD if self.own and self.os.currentData() == "linux" and iso_tool() else ""
        if not (info and host.can_import and self.disk_from.currentData() == NEW_DISK):
            return ""
        if info.auto:
            return info.auto
        return "windows" if info.preset == "win11" and info.arch == "x86_64" and info.language and iso_tool() else ""

    def _show_unattended(self, system):
        """Cada sistema pregunta lo suyo."""
        self.unattended.setVisible(bool(system))
        if system and system != self._auto_system:
            self._auto_system, windows, cloud = system, system == "windows", system == autoinstall.CLOUD
            download = self.disk_from.currentData() == CLOUD_DISK
            self.auto.setChecked(cloud and (download or disks.looks_cloud(self.own.path)))
            self.auto.setEnabled(not download)  # sin usuario no se podría entrar
            self.auto.setText(tr("Create the user (cloud images)") if cloud else
                              tr("Install Windows without questions") if windows else
                              tr("Install {system} without questions", system=autoinstall.BSD.get(system, system.title())))
            for widget in (self.edition, self.tools, self.license):
                self._auto_form.setRowVisible(widget, windows)
            self._auto_form.setRowVisible(self.language, not windows)
            self._auto_form.setRowVisible(self.desktop, system in (autoinstall.DEBIAN, autoinstall.FEDORA))
            self._auto_form.labelForField(self.keyboard).setText(tr("Keyboard and region:") if windows else tr("Keyboard:"))
            self.user.setText(system_user() if windows else autoinstall.suggest_user(system_user()))
            self.keyboard.setText(system_locale() if windows else autoinstall.host_keyboard())
            if windows:
                note = tr("The password is stored in a file only you can read and is deleted when finished. Windows is "
                          "installed unactivated; you need your own license.")
                if not self.tools.isEnabled():
                    note += tr(" For the add-ons, first download virtio-win.iso to your downloads folder.")
            elif cloud:
                note = tr("For images that include cloud-init: they come installed, but without a user. It is created on "
                          "the first start, which can take a couple of minutes. With a copy of the image, you can also "
                          "choose the disk size.")
            else:
                note = tr("It uses the whole virtual disk and takes a while. The machine turns off when finished, and "
                          "BoxEmu starts it again, ready to use.")
                if system == autoinstall.FREEBSD:
                    note += tr(" The password is also that of root. While it installs, a copy of the image is kept.")
                elif system != autoinstall.UBUNTU:
                    note += tr(" It downloads what the image does not include, so it needs Internet.")
            self.auto_note.setText(note)
        self._fit()

    def answers(self) -> Answers | autoinstall.LinuxAnswers | None:
        system = self._can_automate()
        if not (system and self.auto.isChecked()):
            return None
        if system != "windows":
            return autoinstall.LinuxAnswers(self.user.text().strip(), self.password.text(), "",
                                            self.language.text().strip(), self.keyboard.text().strip(),
                                            autoinstall.host_timezone(), system, self.desktop.isChecked())
        return Answers(self.user.text().strip(), self.password.text(), "", self.edition.currentData(),
                       self._known().language, self.keyboard.text().strip(), self.tools.isChecked(),
                       self.license.isChecked())

    def _finish(self, start):
        """Crea la máquina si no falta nada; si falta, dice qué."""
        answers = self.answers()
        problem = self._name_problem() or self._disk_problem() or (answers.problem() if answers else "")
        self.problem.setText(problem)
        self.problem.setVisible(bool(problem))
        if not problem:
            self.start_now = start
            self.accept()

    def _name_problem(self) -> str:
        name, taken = self.name.text().strip(), self._names.get(self._hosts[self.host.currentIndex()][0].uri, {})
        if not name:
            return tr("Type a name for the machine.")
        if name in taken:
            return (tr("“{name}” already exists and is in the trash. Recover it, delete it forever or "
                       "use another name.",
                       name=name) if taken[name] else tr("“{name}” already exists. Use another name.", name=name))
        return ""

    def _image_problem(self) -> str:
        """Por qué no sirven las imágenes de nube con lo elegido."""
        if not iso_tool():
            return tr("A program to create ISO images, such as xorriso, is missing.")
        arch = (self.guest.currentData() or ("x86_64",))[0]
        if self.os.currentData() != "linux" or arch != "x86_64":
            return tr("These images are for 64-bit Linux machines (x86_64). Change the system or the virtualization.")
        return ""

    def _disk_problem(self) -> str:
        if self.disk_from.currentData() == CLOUD_DISK:
            return self._image_problem() or ("" if self.image.currentData() else self.disk_note.text())
        if self.disk_from.currentData() != OWN_DISK or self.own:
            return ""
        if self._disk_timer.isActive() or self._probing:
            return tr("Reading the disk…")
        return self.disk_note.text() or tr("Choose the disk to use.")

    def _name_edited(self, text):
        self._name_touched = bool(text)
        self._guess()

    def _suggest_name(self):
        path = self.iso.edit.text().strip() or (
            self.own_disk.edit.text().strip() if self.disk_from.currentData() == OWN_DISK else "")
        image = self.image.currentData() if self.disk_from.currentData() == CLOUD_DISK else None
        if self._name_touched or not (path or image):
            return
        base = image.name if image else self.info.name if self.info else Path(path).stem
        taken = self._names.get(self._hosts[self.host.currentIndex()][0].uri, {})
        name, n = base.replace("/", "-"), 2
        while name in taken:
            name, n = f"{base} {n}", n + 1
        self.name.setText(name)

    # --- Un disco que ya existe ---------------------------------------------------------
    def _disk_from_changed(self, *_):
        self.top.setRowVisible(self.own_disk, self.disk_from.currentData() == OWN_DISK)
        cloud = self.disk_from.currentData() == CLOUD_DISK
        self.top.setRowVisible(self.image, cloud)
        self.pool.setEnabled(self.disk_from.currentData() != NO_DISK)
        self._auto_system = ""  # se decide otra vez
        self.auto.setEnabled(True)
        if cloud:
            self.os.setCurrentIndex(self.os.findData("linux"))
            if not self.image.count():
                self._load_images()
        self._own_disk_changed()
        self._recommend()
        self._fit()

    def _load_images(self):
        if self._loading_images:
            return
        self._loading_images = True

        def done(found):
            self._loading_images = False
            if isinstance(found, list):
                for image in found:
                    self.image.addItem(f"{image.name} — {size(image.size // 2**20)}", image)
            self._images_error = "" if isinstance(found, list) else str(found)
            self._explain_disk()
        run_async(cloudimages.catalog, done, done)

    def _image_changed(self, *_):
        self._explain_disk()
        self._suggest_name()
        self._recommend()

    def _own_disk_changed(self, *_):
        self.own, self._probing = None, ""  # lo que se estuviera leyendo ya no cuenta
        self._explain_disk()
        self._suggest_name()
        self._guess()
        self._disk_timer.start()

    def _probe_disk(self):
        path = self.own_disk.edit.text().strip()
        if not path or self.disk_from.currentData() != OWN_DISK:
            return
        self._probing = path
        self._explain_disk()

        def done(found):
            if self._probing != path or self.own_disk.edit.text().strip() != path:
                return  # se eligió otro mientras tanto
            self._probing = ""
            self.own = found if isinstance(found, disks.DiskInfo) else None
            if self.own:
                self.copy_disk.setEnabled(self.own.direct)
                cloud = disks.looks_cloud(path)  # la imagen descargada sirve para más máquinas
                self.copy_disk.setChecked(cloud or not self.own.direct)
                if self._auto_system == autoinstall.CLOUD:
                    self._auto_system = ""  # se decide otra vez para este disco
                if self.own.uefi and self.efi.isEnabled():
                    self.efi.setChecked(True)
            self._explain_disk("" if self.own else str(found))
            self._guess()
            self._recommend()
        run_async(lambda: disks.probe(path), done, done)

    def _explain_disk(self, problem=""):
        text = problem if isinstance(problem, str) else ""  # también llega el estado de la casilla
        if self.own:
            text = tr("{size} disk, {format} format.", size=size(self.own.size // 2**20),
                      format={"vpc": "VHD"}.get(self.own.format, self.own.format.upper()))
            if self.own.uefi and self.efi.isChecked():
                text += tr(" It starts with UEFI, which is now enabled.")
            if not self.own.direct:
                text += tr(" It is not in BoxEmu's format or cannot be written to, so a copy is used.")
            elif not self.copy_disk.isChecked():
                text += tr(" The machine will use and change that same file.")
                if self.own.format == "raw":
                    text += tr(" Snapshots need a copy, because this format does not allow them.")
        elif self._probing:
            text = tr("Reading the disk…")
        own, cloud = (self.disk_from.currentData() == kind for kind in (OWN_DISK, CLOUD_DISK))
        if cloud:
            text = tr("Official image, already installed. It is kept in your downloads folder, so it can be used for more "
                      "machines, and is not downloaded again while there is no newer one.") if self.image.count() else (
                self._images_error or tr("Reading the list of images…"))
        self.image.setEnabled(bool(self.image.count()))
        self.disk_note.setText(text)
        self.top.setRowVisible(self.disk_note, (own or cloud) and bool(text))
        self.top.setRowVisible(self.copy_disk, own and bool(self.own))
        self._fit()

    # --- Reconocer el sistema ---------------------------------------------------------
    def use_disk(self, path):
        self.disk_from.setCurrentIndex(self.disk_from.findData(OWN_DISK))
        self.own_disk.edit.setText(path)

    def _iso_changed(self, *_):
        self.info = None
        self.found.setText("")
        self._suggest_name()
        self._guess()
        self._recommend()
        self._iso_timer.start()

    def _identify(self):
        path = self.iso.edit.text().strip()
        host = self._hosts[self.host.currentIndex()][0]
        if not path or not host.local:  # en un servidor remoto la ruta es de allá
            return
        pending = self.iso.pending()
        if not pending and disks.is_floppy(path):
            self.found.setText(tr("Floppy disk image: the machine will start from it."))
            if not self._os_touched and self.os.currentData() != "dos" and not guess_os(Path(path).name):
                self.os.setCurrentIndex(self.os.findData("dos"))
            return
        self.found.setText(tr("Recognizing the image…"))

        def done(info):
            if self.iso.edit.text().strip() != path or self.iso.pending() != pending:
                return  # se eligió otra mientras tanto
            self.info = info
            self.found.setText(tr("Recognized: {name}", name=info.name) if info else
                               tr("The system in this image was not recognized. Choose it below.")
                               if Path(path).is_file() else tr("That file does not exist."))
            if pending:
                self.found.setText(tr("{name} will be downloaded when you create the machine ({size}). If it is already in your "
                                      "downloads folder, it is only checked.", name=pending.name, size=size(pending.size // 2**20)))
            if info and info.live:
                self.found.setText(self.found.text() + tr(
                    ". It is a live image: to install without questions, use the “netinst” one."))
            self._suggest_name()
            self._guess()
            guest = next((i for i in range(self.guest.count())
                          if info and self.guest.itemData(i)[0] == info.arch), -1)
            if guest >= 0 and not self._guest_touched and self.guest.currentData()[0] != info.arch:
                self.guest.setCurrentIndex(guest)
            self._recommend()
        run_async(lambda: expected(pending) if pending else identify(path), done)

    def _guess(self, *_):
        found = self.info.preset if self.info else guess_os(
            " ".join((self.name.text(), *(p.edit.text().rsplit("/", 1)[-1] for p in (self.iso, self.own_disk)))))
        if not found and self.own and disks.looks_cloud(self.own.path):
            found = "linux"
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

    def _apply_tips(self):
        for name in self._fields:
            self._touched.discard(name)
            self._set(name)
        self._check()

    def _grows(self) -> bool:
        """La copia de una imagen de nube se puede ampliar: ella sola ocupa el espacio nuevo."""
        return (self._can_automate() == autoinstall.CLOUD and self.auto.isChecked()
                and (self.copy_disk.isChecked() or self.disk_from.currentData() == CLOUD_DISK))

    def _recommend(self, *_):
        info = self._known()
        self.tips = recommend(self.os.currentData(), info, self._machine())
        name = info.name if info else PRESETS[self.os.currentData()].label
        fresh = self.disk_from.currentData() == NEW_DISK or self._grows()
        self.disk.setEnabled(fresh)
        self.panel.show_tips(name, {k: t for k, t in self.tips.items() if k != "disk" or fresh})
        for field in self._fields:
            if field not in self._touched:
                self._set(field)
        self._check()

    def _check(self, *_):
        arch, virt = self.guest.currentData() or ("x86_64", "kvm")
        found = warnings(self._known(), self._machine(), memory=self.memory.value(),
                         cpus=self.cpus.value(), arch=arch, virt=virt, os_id=self.os.currentData(),
                         disk=self.disk.value() if self.disk.isEnabled() else 0)
        for label, texts in ((self.general_warning, found["general"]),
                             (self.hardware_warning, found["hardware"]),
                             (self.disk_warning, found["disk"])):
            label.setText("\n".join(texts))
            label.setVisible(bool(texts))
        differs = {n for n, w in self._fields.items() if w.value() != self.tips[n].value}
        if not self.disk.isEnabled():
            differs.discard("disk")
        self.panel.apply.setVisible(bool(differs))
        named = bool(self.name.text().strip())
        for button in (self.ok, self.create_only):
            button.setEnabled(named)
        system = self._can_automate()
        if self.unattended.isHidden() == bool(system) or system and system != self._auto_system:
            self._show_unattended(system)

    def _host_changed(self, *_):
        host, _, guests, pools, machine = self._hosts[self.host.currentIndex()]
        self._setting = True
        self.memory.setMaximum(machine.memory)
        self.cpus.setMaximum(machine.cpus)
        self._setting = False
        self.guest.blockSignals(True)
        self.guest.clear()
        for arch, virt in guests:
            mode = tr("KVM, hardware accelerated") if virt == "kvm" else tr("QEMU, software emulation")
            self.guest.addItem(f"{arch} — {mode}", (arch, virt))
        self.guest.blockSignals(False)
        self.pool.blockSignals(True)
        self.pool.clear()
        self.pool.addItems(list(pools))
        self.pool.blockSignals(False)
        for kind, why in ((OWN_DISK, tr("An existing disk can only be used on this computer's user connection.")),
                          (CLOUD_DISK, tr("Images can only be downloaded for this computer's user connection."))):
            item = self.disk_from.model().item(self.disk_from.findData(kind))
            item.setEnabled(host.can_import)  # en otras conexiones el archivo no está al alcance de la máquina
            item.setToolTip("" if host.can_import else why)
        if not host.can_import and self.disk_from.currentData() in (OWN_DISK, CLOUD_DISK):
            self.disk_from.setCurrentIndex(0)
        if self.iso.pending() and not host.local:
            self.iso.edit.clear()
        self.iso.download.setEnabled(host.local)  # en un servidor remoto la ISO tiene que estar allá
        self.iso.download.setToolTip("" if host.local else tr("Images can only be downloaded for machines on this computer."))
        self._guest_changed()
        self._iso_changed()

    def _guest_changed(self, *_):
        x86 = (self.guest.currentData() or ("x86_64",))[0] == "x86_64"
        for i in range(self.os.count()):
            preset = PRESETS[self.os.itemData(i)]
            self.os.model().item(i).setEnabled(x86 or not (preset.windows or preset.dos))
        if not self.os.model().item(self.os.currentIndex()).isEnabled():
            self.os.setCurrentIndex(self.os.findData("linux"))
        self._update_efi()
        self._recommend()

    def _update_efi(self):
        x86 = (self.guest.currentData() or ("x86_64",))[0] == "x86_64"
        preset = PRESETS[self.os.currentData()]
        self.efi.setEnabled(x86 and not (preset.secure or preset.bios))
        if not self.efi.isEnabled():
            self.efi.setChecked(not preset.bios)

    def _apply_preset(self, *_):
        self.efi.setChecked(PRESETS[self.os.currentData()].efi or bool(self.own and self.own.uefi))
        self._update_efi()
        self._recommend()

    def chosen_image(self) -> cloudimages.CloudImage | None:
        """La que hay que descargar antes de crear la máquina; su disco será own_disk."""
        return self.image.currentData() if self.disk_from.currentData() == CLOUD_DISK else None

    def chosen_iso(self):
        """La ISO del catálogo que hay que descargar antes de crear la máquina."""
        return self.iso.pending()

    def result_spec(self) -> tuple[Host, NewVM]:
        arch, virt = self.guest.currentData()
        info, disk, image = self._known(), self.disk_from.currentData(), self.chosen_image()
        return self._hosts[self.host.currentIndex()][0], NewVM(
            name=self.name.text().strip(), os_id=self.os.currentData(),
            memory=self.memory.value(), cpus=self.cpus.value(),
            disk_gib=self.disk.value() if disk == NEW_DISK else 0,
            iso=self.iso.edit.text().strip(), efi=self.efi.isChecked(),
            pool=self.pool.currentText(), virt=virt, arch=arch, osinfo=image.osinfo if image else info.id if info else "",
            answers=self.answers(), own_disk=self.own if disk == OWN_DISK else None,
            copy_disk=self.copy_disk.isChecked() or bool(image), grow_gib=self.disk.value() if self._grows() else 0)


PROXMOX = "proxmox"
CONNECTIONS = [
    (tr("QEMU/KVM — user"), "qemu:///session"),
    (tr("QEMU/KVM — system"), "qemu:///system"),
    (tr("QEMU/KVM — remote over SSH"), tr("qemu+ssh://user@server/system?no_tty=1")),
    (tr("Docker (containers)"), DOCKER),
    (tr("Docker on another computer, over SSH"), tr("docker+ssh://user@server")),
    (tr("Podman (user containers)"), PODMAN),
    ("VirtualBox", VBOX),
    ("Proxmox VE", PROXMOX),
    (tr("QEMU started outside BoxEmu"), LOOSE),
    (tr("Incus (LXC containers)"), INCUS),
    (tr("LXC with libvirt (containers)"), "lxc:///system"),
    ("Xen", "xen:///system"),
    ("bhyve (FreeBSD)", tr("bhyve+ssh://user@server/system?no_tty=1")),
    (tr("Another libvirt URI"), ""),
]
WITHOUT_LIBVIRT = DOCKER, PODMAN, tr("docker+ssh://user@server"), VBOX, PROXMOX


class ConnectionDialog(QDialog):
    """Añadir una, o cambiar la dirección o el token de edit. taken: las que ya están."""

    def __init__(self, parent, taken=(), edit=""):
        super().__init__(parent, windowTitle=tr("Edit connection") if edit else tr("Add connection"))
        self.edit, self._taken, self.vms = edit, set(taken) - {edit}, []  # vms: las que contestó al comprobarla
        self.setMinimumWidth(560)
        self.form = form = QFormLayout(self)
        self.kind, self.uri = QComboBox(), QLineEdit()
        for label, uri in CONNECTIONS:
            if not edit and (sys.platform.startswith("linux") or uri in WITHOUT_LIBVIRT):
                self.kind.addItem(label, uri)
        if edit:
            self.kind.addItem("", PROXMOX if proxmox.is_proxmox(edit) else edit)
        self.server = QLineEdit(placeholderText=tr("192.168.1.10 or pve.example.com"))
        self.token = QLineEdit(placeholderText="boxemu@pve!app")
        self.secret = QLineEdit(echoMode=QLineEdit.Password, placeholderText="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx")
        self.setup = QLabel(wordWrap=True, textFormat=Qt.RichText, textInteractionFlags=Qt.TextSelectableByMouse)
        self.setup.setText(tr("Create the token in Proxmox, in Datacenter → Permissions → API Tokens, or with these commands in the "
                              "server's shell. To only look, without turning anything on or off, use the PVEAuditor role.")
                           + f"<pre>{escape(proxmox.SETUP)}</pre>")
        copy = QPushButton(tr("Copy commands"), autoDefault=False)
        copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(proxmox.SETUP))
        self.status = QLabel(wordWrap=True, textFormat=Qt.PlainText, textInteractionFlags=Qt.TextSelectableByMouse)
        form.addRow(tr("Hypervisor:"), self.kind)
        form.addRow("URI:", self.uri)
        form.addRow(tr("Server:"), self.server)
        form.addRow(tr("Token ID:"), self.token)
        form.addRow(tr("Secret:"), self.secret)
        form.addRow(self.setup)
        form.addRow("", copy)
        form.addRow(self.status)
        self._own = (self.server, self.token, self.secret, self.setup, copy)
        self.box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.box.accepted.connect(self._try)
        self.box.rejected.connect(self.reject)
        form.addRow(self.box)
        self._pin = ""  # huella del certificado que se acaba de mostrar
        self.warning = ""  # lo que conviene decir después de añadirla
        self._cancelled = False
        self.rejected.connect(lambda: setattr(self, "_cancelled", True))
        self.kind.currentIndexChanged.connect(self._chosen)
        if edit:
            self.form.setRowVisible(self.kind, False)
            self._chosen()
            if self._is_proxmox():
                host, port = proxmox.address(edit)
                self.server.setText(f"[{host}]:{port}" if ":" in host else f"{host}:{port}")
                self.token.setText(proxmox.ProxmoxHost(edit).token)
                self.secret.setPlaceholderText(tr("Leave it empty to keep the current one"))
        else:
            self.kind.setCurrentIndex(self.kind.findData(PROXMOX) if not sys.platform.startswith("linux") else 2)
        for edit in (self.server, self.token, self.secret):
            edit.textEdited.connect(self._reset)

    def _is_proxmox(self) -> bool:
        return self.kind.currentData() == PROXMOX

    def _chosen(self):
        own = self._is_proxmox()
        self.uri.setText("" if own else self.kind.currentData())
        self.form.setRowVisible(self.uri, not own)
        for widget in self._own:
            self.form.setRowVisible(widget, own and not (self.edit and widget in self._own[3:]))
        self._reset()
        self.adjustSize()

    def _reset(self):
        self._pin = ""
        self.box.button(QDialogButtonBox.Ok).setText(tr("Save") if self.edit else tr("Connect"))
        self.status.setText(tr("The secret is kept in the system keyring.") if self._is_proxmox()
                            else tr("SSH connections need key access, without a password."))

    def _busy(self, busy, text):
        self.box.button(QDialogButtonBox.Ok).setEnabled(not busy)
        for widget in (self.kind, self.uri, self.server, self.token, self.secret):
            widget.setEnabled(not busy)
        self.status.setText(text)

    def _failed(self, exc):
        self._busy(False, tr("Could not connect: {exc}", exc=exc))

    def _try(self):
        if self._is_proxmox():
            return self._try_proxmox()
        uri = self.uri.text().strip()
        if not uri:
            return
        if uri in self._taken:
            return self.status.setText(tr("That connection is already in the list."))
        self._busy(True, tr("Connecting…"))

        def done(vms):
            self.vms = vms
            self.accept()
        run_async(lambda: open_host(uri).list_vms(), done, self._failed)

    def _try_proxmox(self):
        typed, pin = self.secret.text().strip(), self._pin
        try:
            uri = proxmox.make_uri(self.server.text(), self.token.text())
        except BackendError as exc:
            return self.status.setText(str(exc))
        if uri in self._taken:
            return self.status.setText(tr("That connection is already in the list."))
        if not typed and not self.edit:
            return self.status.setText(tr("Type the secret that Proxmox showed when the token was created."))
        self._busy(True, tr("Connecting…"))

        def work():
            """(huella por aprobar, aviso). El token no se envía hasta saber con quién se habla."""
            found, trusted = proxmox.certificate(uri)
            known = {pin, proxmox.approved(self.edit)} if self.edit else {pin}  # con la misma huella es el mismo servidor
            if not trusted and found not in known:
                return found, "", []
            secret = typed or proxmox.secret_of(self.edit)
            if not secret:
                raise BackendError(tr("The secret of the token is not in the keyring. Type it again."))
            pinned = "" if trusted else found
            host = proxmox.ProxmoxHost(uri, secret, pinned)
            warning, vms = host.check(), host.list_vms() if self.edit else []
            if self._cancelled:
                return "", "", []  # no se guarda nada de una conexión que no se añadió
            if not proxmox.remember(uri, secret, pinned):
                warning = "\n\n".join(filter(None, (warning, tr("The system keyring could not be used, so the secret is only remembered "
                                                               "until you close BoxEmu. Installing gir1.2-secret-1 may fix it."))))
            return "", warning, vms

        def done(result):
            unknown, self.warning, self.vms = result
            if not unknown:
                self.uri.setText(uri)
                return self.accept()
            self._busy(False, tr("Your computer does not know who signed the certificate of this server, which is normal in Proxmox. "
                                 "Check that its SHA-256 fingerprint is the one shown in Proxmox, in the node → System → "
                                 "Certificates (pve-ssl.pem or pveproxy-ssl.pem):") + f"\n\n{unknown}")
            self._pin = unknown
            self.box.button(QDialogButtonBox.Ok).setText(tr("It is the same: connect"))
            self.adjustSize()
        run_async(work, done, self._failed)
