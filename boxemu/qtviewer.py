"""Ventana de la máquina virtual en Qt, en su propio proceso y sin GTK.

    python3 -m boxemu.qtviewer -c qemu:///session UUID
    python3 -m boxemu.qtviewer -c proxmox://ana@pve!app@servidor:8006 100
"""
from __future__ import annotations

import argparse
import hashlib
import os
import signal
import sys
import tempfile
import time
from functools import partial
from pathlib import Path

from PySide6.QtCore import QEvent, QLibraryInfo, QSettings, Qt, QTimer, QTranslator, QUrl
from PySide6.QtGui import QAction, QActionGroup, QDesktopServices, QShortcut
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFrame, QHBoxLayout,
                               QInputDialog, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox, QProgressBar, QPushButton,
                               QRadioButton, QScrollArea, QToolButton, QVBoxLayout, QWidget)

from . import display, keycodes as K, proxmox, spice
from .backend import (PAUSED, STATE_TEXT, TOOLS_COMMANDS, VIRTIO_WIN_URL, BackendError, Host, accel3d_limit,
                      explain)
from .clipboard import BOTH, OFF, TO_GUEST, TO_HOST, Clipboard
from .disks import FLOPPY_FILTER
from .domxml import PRESETS, WINDOWS_SHARE_COMMAND, SharedFolder, automount_text, drive_text, suggest_share_name
from .file_transfer import FileTransfers
from .i18n import LANGUAGE, tr, trc
from .launcher import APP_ID
from .microphone import Microphone
from .spice import GLib
from .ui import theme
from .ui.about import AboutDialog
from .ui.frame import Frame, remember, wanted
from .ui.icons import app_icon
from .ui.spice_screen import Spice, SpiceScreen, on_signal
from .ui.tasks import on_ui, run_async
from .ui.vnc_screen import VncScreen
from .ui.wayland import ShortcutInhibitor
from .ui.widgets import confirm
from .usb import UsbDevices, identify, question, role_question
from .virt import libvirt

HOST_NAME = tr("Right ⌘") if sys.platform == "darwin" else tr("Right Ctrl")
CTRL_ALT = [K.CTRL, K.ALT]


def own_name(uri, uuid) -> str:
    """Nombre de la máquina para sus preferencias y su ventana. En Proxmox su número se repite en cada servidor."""
    return f"{hashlib.sha256(uri.encode()).hexdigest()[:16]}-{uuid}" if proxmox.is_proxmox(uri) else uuid


class VMWindow(QMainWindow):
    PATIENCE = 30  # segundos para que una conexión VNC termine de abrirse antes de probar con otra

    def __init__(self, host: Host, uuid: str, first: VMWindow | None = None):
        """first: ventana ya abierta de la misma máquina; comparten la conexión, que solo puede ser una."""
        super().__init__()
        self.first = first
        self.group = first.group if first else []  # todas las ventanas de la máquina
        self.number = max((w.number for w in self.group), default=0) + 1
        self.group.append(self)
        self.host, self.uuid = host, uuid
        self.remote = getattr(host, "by_ticket", False) is True  # Proxmox: sin libvirt; varias cosas se hacen en su página
        self.vm = first.vm if first else self._ask()
        self.own = own_name(host.uri, uuid) if self.remote else uuid
        self.far = not self.remote and not host.local  # libvirt en otro equipo, por SSH
        self.vnc = not spice.AVAILABLE or not self.vm.is_container and not self.vm.spice if self.remote else self.vm.config.graphics == "vnc"
        self.door = first.door if first else display.Door(host, uuid) if self.far or self.vnc and not self.remote else None
        self._authority = None
        self._reached = bool(first)
        self._opening = 0.0  # desde cuándo se está conectando; 0 si no
        self._asked = False  # lo pidió la persona, quizá con un reintento ya en marcha
        self._closing = self._busy = self._polling = self._lost = False
        self._note, self._note_end = "", 0.0
        self.usb = None
        self.inhibitor, self._captured = None, False
        self.settings = QSettings("boxemu", "boxemu")
        gl = not self.remote and not self.far and not self.vnc and host.direct_picture(uuid)
        if self.vnc:  # no trae portapapeles, sonido, archivos ni USB
            self.session = self.clipboard = self.transfers = self.microphone = None
            self.screen = VncScreen()
        elif first:
            self.session, self.clipboard, self.transfers = first.session, first.clipboard, first.transfers
            self.microphone = first.microphone
            used = {w.screen.monitor for w in self.group if w is not self}
            free = [n for n in range(first.screen.monitors()) if n not in used]
            self.screen = SpiceScreen(self.session, monitor=free[0] if free else first.screen.monitor, gl=gl)
            self.screen.fit_guest = bool(free)  # si repite monitor, la resolución la sigue decidiendo la otra
            self._lost = first._lost
        else:
            self.session = Spice.Session()
            # Antes que la pantalla: cada canal pide su descriptor en cuanto se conecta.
            if not self.remote:
                on_signal(self.session, "channel-new", self._channel)
            self.screen = SpiceScreen(self.session, gl=gl)
            self.clipboard = Clipboard(self.session, QApplication.clipboard())
            mode = self.settings.value(f"clipboard/{self.own}", BOTH)
            # La versión 0.2.0 guardaba solo encendido o apagado.
            self.clipboard.mode = mode if mode in (TO_GUEST, TO_HOST, BOTH) else BOTH if str(mode).lower() == "true" else OFF
            self.transfers = FileTransfers(self.session)
            self.microphone = Microphone(self.session, self._microphone_asked)
            self.microphone.allowed = self.settings.value(f"microphone/{self.own}", False, bool)
            self.audio = Spice.Audio.get(self.session, None)
        if self.transfers:
            self.transfers.progress.connect(self._sending)
            self.transfers.finished.connect(self._sent)
            self.transfers.cancelled.connect(lambda: self._sent(None))
            self.screen.dropped.connect(self.send_files)
        self.screen.lost.connect(self._disconnected)
        self.screen.opened.connect(self._connected)
        self.screen.host_key.connect(self._host_key)
        self.screen.clicked.connect(self._clicked)
        self.screen.hovered.connect(self._hovered)
        self._mouse_hint = QTimer(self, singleShot=True, interval=1500, timeout=self._explain_mouse)
        self.screen.mouse_mode.connect(self._mouse_mode)
        self.screen.gl_failed.connect(self._gl_failed)

        self.area = QScrollArea(widget=self.screen, widgetResizable=True, frameShape=QFrame.NoFrame)
        self.area.setFocusPolicy(Qt.NoFocus)
        self.notice = self._build_notice()
        body = QWidget()
        column = QVBoxLayout(body, spacing=0, contentsMargins=self.contentsMargins())
        self.bar = QFrame(objectName="topBar")
        self.bar.hide()
        column.addWidget(self.bar)
        column.addWidget(self.notice)
        column.addWidget(self.area, 1)
        self.setCentralWidget(body)
        self._build_menus()
        self._build_status()
        self._build_minibar()
        self._build_bar()
        self.resize(1024, 768)
        if first:
            self.resize(first.size() * 0.75)
            self.screen.join(first.screen)
        self._refresh()
        self.screen.setFocus()
        if not first:
            self._open()
            if self._usb_slots() and not self.vnc:
                try:
                    self._usb_devices()  # desde ya, por si hay dispositivos que se pasan solos
                except GLib.Error:
                    pass  # se explica al abrir la lista
        self.timer = QTimer(self, interval=2000 if self.remote or self.far else 1000, timeout=self._poll)
        self.timer.start()

    # --- Conexión ------------------------------------------------------------------
    def _ask(self, known=None):
        return self.host.look(self.uuid, known) if self.remote else self.host.get(self.uuid)

    def _open(self, quiet=False):
        """quiet: es un reintento que nadie pidió, así que un fallo solo se dice en la barra."""
        if self._closing:
            return
        if not self.remote and not self.door:
            return self.session.open_fd(-1)  # sin puerto de red: libvirt entrega un descriptor por canal
        self._asked |= not quiet
        if self._opening:
            return
        self._opening = time.monotonic()
        self._say(tr("Connecting…"), 30000)
        run_async(self._knock, self._enter, self._no_ticket)

    def _knock(self):
        if not self.door:
            return (self.host.vnc if self.vnc else self.host.ticket)(self.vm)
        password = self.door.prepare()
        return (self.door.connect(), password, b"", False) if self.vnc else password

    def _enter(self, ticket):
        """En Proxmox todo va cifrado y pasa por el puerto 3128 del servidor; solo se acepta el certificado que él mismo indicó."""
        if self.vnc:  # sigue abriéndose hasta que llegue la imagen o se corte
            sock, *rest = ticket
            return sock.close() if self._closing else self.screen.open(sock, *rest)
        self._opening = 0.0
        if self._closing:
            return
        if self.door:
            self.session.set_property("password", ticket)
            return self.session.open_fd(-1)
        owner = self.first or self  # la sesión es de la primera ventana
        if owner._authority is None:  # como archivo: PyGObject no sabe pasar los bytes a la sesión
            owner._authority = tempfile.NamedTemporaryFile("w", prefix="boxemu-", suffix=".pem")
        owner._authority.seek(0)
        owner._authority.truncate()
        owner._authority.write(ticket["ca"].replace("\\n", "\n"))
        owner._authority.flush()
        for name, value in (("host", ticket["host"]), ("tls-port", str(ticket["tls-port"])), ("proxy", ticket["proxy"]),
                            ("password", ticket["password"]), ("ca-file", owner._authority.name),
                            ("cert-subject", ticket["host-subject"]), ("verify", Spice.SessionVerify.SUBJECT)):
            self.session.set_property(name, value)
        self.session.connect()

    def _no_ticket(self, exc):
        asked, self._asked, self._opening = self._asked, False, 0.0
        if not self._closing:
            self._say("", 0)
            self._lost = True
            self.notice_text.setText(tr("Could not open the display: {exc}", exc=explain(exc).partition("\n")[0]))
            self._refresh()
            if asked:
                QMessageBox.warning(self, tr("View display"), explain(exc))

    def _channel(self, _session, channel):
        on_signal(channel, "open-fd", self._open_fd)

    def _open_fd(self, channel, _with_tls):
        try:
            if self.door:
                return channel.open_fd(self.door.connect().detach())
            dom = self.host.conn.lookupByUUIDString(self.uuid)
            channel.open_fd(dom.openGraphicsFD(0, libvirt.VIR_DOMAIN_OPEN_GRAPHICS_SKIPAUTH))
        except (libvirt.libvirtError, BackendError) as exc:
            if not self._closing:
                self._say(tr("Could not open the display: {exc}", exc=exc), 15000)

    def _connected(self):
        for window in self.group:
            window._lost, window._reached = False, True
        self._opening, self._asked = 0.0, False
        if self.door:
            self._say("", 0)
        elif self.remote:  # una consola no repite lo que ya escribió: hasta pulsar algo se ve vacía
            self._say(tr("If the console looks empty, press Enter."), 15000) if self.vm.is_container else self._say("", 0)
        self._refresh()

    def _gl_failed(self):
        QMessageBox.warning(self, tr("3D acceleration"), tr(
            "The graphics driver of this computer cannot show the picture of this machine. Shut it down and turn off 3D "
            "acceleration in Settings → Display."))

    def _disconnected(self):
        if self.vnc:
            self._opening, self._asked = 0.0, False
        if not self._closing:
            self._lost = True
            if self.vnc:
                self.notice_text.setText(tr("The picture was lost. The machine restarted, or the connection was cut.") if self._reached else
                                         tr("Could not open the display: {exc}", exc=self.screen.reason))
            elif self.remote:
                self.notice_text.setText(tr(
                    "The picture was lost. The machine restarted, or it was opened in another window: it can only be viewed in one at a "
                    "time.") if self._reached else tr(
                    "Could not open the display. Check that this computer can reach port 3128 of {server}.", server=self.host.host))
            self._release()
            self._poll()  # al apagarse también se corta: el aviso espera a saber el estado

    def reconnect(self):
        """SPICE admite un solo visor: recuperar la imagen aquí la quita de la otra ventana."""
        if self.vnc:
            if self.screen.vnc:  # se corta aquí, y de eso no avisa
                self._opening = 0.0
            self.screen.stop()
        else:
            self.session.disconnect()
        QTimer.singleShot(500, lambda: self._open())

    # --- Partes de la ventana ----------------------------------------------------------
    def _build_notice(self):
        bar = QFrame(objectName="banner")
        row = QHBoxLayout(bar)
        text = self.notice_text = QLabel(tr("The picture was lost. Most likely the machine was opened in another window: it can only be "
                         "viewed in one at a time."), wordWrap=True)
        row.addWidget(text, 1)
        self.recover = QPushButton(tr("View it here"), clicked=self.reconnect)
        row.addWidget(self.recover)
        bar.hide()
        return bar

    def _build_menus(self):
        self.menus = []
        self._keys = {}

        def menu(title):
            m = QMenu(title, self)
            self.menuBar().addMenu(m)
            self.menus.append(m)
            return m

        def item(m, text, action, key=None, name="", check=None):
            act = QAction(f"{text}\t{HOST_NAME}+{name}" if key else text, self)
            if check is not None:
                act.setCheckable(True)
                act.setChecked(check)
                act.toggled.connect(action)
            else:
                act.triggered.connect(lambda _=False: action())
            m.addAction(act)
            if key:
                self._keys[key] = act
            return act

        file = menu(tr("File"))
        item(file, tr("Close…"), self.close, Qt.Key_Q, "Q")
        machine = menu(tr("Machine"))
        self.machine_menu = machine
        self.snapshot_act = snapshots = item(machine, tr("Take snapshot…"), self.take_snapshot, Qt.Key_T, "T")
        machine.addSeparator()
        self.pause_act = item(machine, tr("Pause"), self.set_paused, Qt.Key_P, "P", False)
        item(machine, tr("Restart"), self.reset, Qt.Key_R, "R")
        machine.addSeparator()
        save = item(machine, tr("Save state"), partial(self._do, tr("Saving state"), "save_state"), Qt.Key_S, "S")
        item(machine, tr("Shut down"), self.shut_down, Qt.Key_H, "H")
        item(machine, tr("Force off"), self.power_off)
        view = menu(tr("View"))
        self.full_act = item(view, tr("Full screen"), self.set_fullscreen, Qt.Key_F, "F", False)
        item(view, tr("Scaled mode"), self.set_scaling, Qt.Key_C, "C", True)
        self.fit_act = item(view, tr("Fit the machine's resolution to the window"), self.set_fit, Qt.Key_G, "G",
                            self.screen.fit_guest)
        self.integrated = item(view, tr("Integrated title bar"), self.set_integrated, check=False)
        view.addSeparator()
        window = item(view, tr("New window"), self.new_window, Qt.Key_N, "N")
        monitors = sub = view.addMenu(tr("Monitor of the machine"))
        sub.aboutToShow.connect(partial(self._refill, sub, self._fill_monitors))
        item(view, tr("Fit the window to the machine's size"), self.fit_window, Qt.Key_A, "A")
        item(view, tr("Take screenshot…"), self.screenshot, Qt.Key_E, "E")
        item(view, tr("Reconnect the display"), self.reconnect)
        inp = menu(tr("Input"))
        item(inp, tr("Send Ctrl+Alt+Del"), lambda: self.screen.send([*CTRL_ALT, K.DELETE]), Qt.Key_Delete, tr("Del"))
        item(inp, tr("Send Ctrl+Alt+Backspace"), lambda: self.screen.send([*CTRL_ALT, K.BACKSPACE]),
             Qt.Key_Backspace, tr("Backspace"))
        item(inp, tr("Send {host_name}", host_name=HOST_NAME), lambda: self.screen.send([K.HOST]))
        inp.addSeparator()
        for n in range(1, 8):
            item(inp, tr("Send Ctrl+Alt+F{n}", n=n), partial(self.screen.send, [*CTRL_ALT, K.F1 + n - 1]))
        devices = menu(tr("Devices"))
        own = []
        for title, fill in ((tr("Optical drives"), self._fill_optical), (tr("Network"), self._fill_network)):
            sub = devices.addMenu(title)
            own.append(sub.menuAction())
            sub.aboutToShow.connect(partial(self._refill, sub, fill))
        usb = item(devices, tr("USB…"), self.usb_dialog)
        own.append(item(devices, tr("Shared folders…"), self.shares_dialog))
        devices.addSeparator()
        clipboard = sub = devices.addMenu(tr("Shared clipboard"))
        sub.aboutToShow.connect(partial(self._refill, sub, self._fill_clipboard))
        files = item(devices, tr("Send files…"), self.choose_files)
        folder = item(devices, tr("Send folder…"), self.choose_folder)
        devices.addSeparator()
        self.microphone_act = item(devices, tr("Let the machine use the microphone"), self.set_microphone,
                                   check=bool(self.microphone and self.microphone.allowed))
        devices.addSeparator()
        tools = item(devices, tr("Insert guest tools…"), self.tools_dialog)
        about = menu(tr("Help"))
        item(about, tr("Host key…"), self.help)
        item(about, tr("About BoxEmu"), self.about)
        away = [snapshots, save, *own, tools, *([self.pause_act] if self.vm.is_container else [])] if self.remote else []
        if self.far:  # sus archivos y carpetas son los del servidor
            away += [own[-1], tools]
        if self.vnc:
            away += [monitors.menuAction(), window, usb, clipboard.menuAction(), files, folder, self.microphone_act]
            away += [devices.menuAction()] if self.remote else []
        for act in away:
            act.setVisible(False)
            act.setEnabled(False)  # así tampoco responde su atajo

    @staticmethod
    def _refill(menu, fill):
        menu.clear()
        fill(menu)

    def _fill_optical(self, menu):
        drives = [d for d in self.vm.config.disks if d.removable]
        for d in drives:
            menu.addAction(drive_text(d)).setEnabled(False)
            if not self.far:
                menu.addAction(tr("Choose disk image…"), partial(self.choose_iso, d.target))
            if d.source:
                menu.addAction(tr("Eject"), partial(self._do, tr("Ejecting disc"), "change_media", d.target, ""))
        if not drives:
            menu.addAction(tr("No optical drives")).setEnabled(False)

    def _fill_network(self, menu):
        for i, nic in enumerate(self.vm.config.nics, 1):
            act = menu.addAction(tr("Connect network adapter {i}", i=i))
            act.setCheckable(True)
            act.setChecked(nic.connected)
            act.toggled.connect(lambda on, mac=nic.mac: self._do(tr("Changing network"), "set_link", mac, on))
        if not self.vm.config.nics:
            menu.addAction(tr("No network adapters")).setEnabled(False)

    def _fill_clipboard(self, menu):
        choices = QActionGroup(menu)
        for mode, text in ((OFF, tr("Disabled")), (TO_GUEST, tr("From this computer to the machine")),
                           (TO_HOST, tr("From the machine to this computer")), (BOTH, tr("Both directions"))):
            act = choices.addAction(text)
            act.setCheckable(True)
            act.setChecked(mode == self.clipboard.mode)
            act.triggered.connect(partial(self.set_clipboard, mode))
            menu.addAction(act)

    def _fill_monitors(self, menu):
        count = self.screen.monitors()
        choices = QActionGroup(menu)
        for n in range(count):
            act = choices.addAction(tr("Monitor {n}", n=n + 1))
            act.setCheckable(True)
            act.setChecked(n == self.screen.monitor)
            act.triggered.connect(partial(self.show_monitor, n))
            menu.addAction(act)
        if count == 1 and not self.remote and not self.far:
            menu.addAction(tr("To add more, turn it off and go to Settings → Display")).setEnabled(False)

    def _build_status(self):
        self.status = QLabel()
        self.statusBar().addWidget(self.status, 1)
        self.buttons = {}
        for key, text, fill in (("cd", tr("Disk"), self._fill_optical), ("net", tr("Network"), self._fill_network),
                                ("usb", "USB", None), ("shares", tr("Folders"), None)):
            button = QToolButton(text=text, autoRaise=True, focusPolicy=Qt.NoFocus)
            button.setStyleSheet("QToolButton::menu-indicator { image: none; }")  # taparía el texto
            if fill:
                menu = QMenu(button)
                menu.aboutToShow.connect(partial(self._refill, menu, fill))
                button.setMenu(menu)
                button.setPopupMode(QToolButton.InstantPopup)
            else:
                button.clicked.connect(self.usb_dialog if key == "usb" else self.shares_dialog)
            self.buttons[key] = button
            self.statusBar().addPermanentWidget(button)
        self.transfer = QFrame()
        row = QHBoxLayout(self.transfer)
        row.setContentsMargins(6, 0, 6, 0)
        self.transfer_name, self.transfer_bar = QLabel(textFormat=Qt.PlainText), QProgressBar()
        self.transfer_bar.setFixedWidth(140)
        for widget in (self.transfer_name, self.transfer_bar, QToolButton(
                text=tr("Cancel"), clicked=lambda: self.transfers.cancel(), focusPolicy=Qt.NoFocus)):
            row.addWidget(widget)
        self.transfer_place = QHBoxLayout()  # su sitio cuando no flota
        self.transfer_place.setContentsMargins(0, 0, 0, 0)
        self.transfer_place.addWidget(self.transfer)
        holder = QWidget()
        holder.setLayout(self.transfer_place)
        self.statusBar().addPermanentWidget(holder)
        self.transfer.hide()
        self.capture = QLabel(HOST_NAME, toolTip=tr("Press it to release the keyboard, or with another key to use a "
                                                    "shortcut"))
        self.statusBar().addPermanentWidget(self.capture)

    def _build_bar(self):
        row = QHBoxLayout(self.bar)
        row.setContentsMargins(10, 5, 10, 5)
        full = QToolButton(text=tr("Full screen"), toolTip=f"{HOST_NAME}+F", focusPolicy=Qt.NoFocus,
                           clicked=lambda: self.full_act.setChecked(True))
        full.setProperty("button", True)
        row.addWidget(full)
        row.addStretch()
        self.frame = Frame(self, self.bar, row, 2, shortcuts=False)
        self.integrated.setChecked(wanted())
        self.integrated.toggled.connect(remember)

    def set_integrated(self, on):
        self._release()  # la ventana se vuelve a crear
        self.frame.set_on(on)
        self.bar.setVisible(on and not self.full_act.isChecked())
        self.screen.setFocus()

    def _build_minibar(self):
        self.minibar = QFrame(self.area, objectName="toast")
        row = QHBoxLayout(self.minibar)
        button = QToolButton(text=tr("Menu"), popupMode=QToolButton.InstantPopup, focusPolicy=Qt.NoFocus)
        self.mini_menu = QMenu(button)
        for m in self.menus:
            self.mini_menu.addMenu(m)
        button.setMenu(self.mini_menu)
        row.addWidget(button)
        self.mini_title = QLabel()
        row.addWidget(self.mini_title)
        for text, action in ((tr("Minimize"), self.showMinimized), (tr("Exit full screen"),
                                                                 lambda: self.full_act.setChecked(False)),
                             (tr("Close…"), self.close)):
            row.addWidget(QToolButton(text=text, clicked=lambda _=False, a=action: a(), focusPolicy=Qt.NoFocus))
        self.minibar.hide()
        self._hide = QTimer(self, singleShot=True, interval=1200, timeout=self._hide_minibar)

    def _show_minibar(self, delay=1200):
        self.minibar.adjustSize()
        self.minibar.move((self.area.width() - self.minibar.width()) // 2, 0)
        self.minibar.show()
        self.minibar.raise_()
        self._hide.start(delay)

    def _hide_minibar(self):
        if self.minibar.underMouse() or QApplication.activePopupWidget():
            self._hide.start(1200)
        else:
            self.minibar.hide()

    def _hovered(self, y):
        if self.isFullScreen() and y <= 2:
            self._show_minibar()

    def _say(self, text, ms=5000):
        """Aviso temporal en la barra; después vuelve el estado de la máquina."""
        self._note, self._note_end = text, time.monotonic() + ms / 1000
        self.status.setText(text)

    # --- Estado -------------------------------------------------------------------------
    def _refresh(self):
        vm, cfg = self.vm, self.vm.config
        name = f"{vm.name} ({self.number})" if self.first else vm.name
        if self.screen.monitors() > 1:
            name = tr("{name}, monitor {n}", name=name, n=self.screen.monitor + 1)
        self.setWindowTitle(f"{name} [{STATE_TEXT[vm.state]}] — BoxEmu")
        self.mini_title.setText(name)
        if not self._busy:
            self.status.setText(self._note if time.monotonic() < self._note_end else STATE_TEXT[vm.state])
        self.notice.setVisible(self._lost and vm.active)
        self.pause_act.blockSignals(True)
        self.pause_act.setChecked(vm.state == PAUSED)
        self.pause_act.blockSignals(False)
        self.screen.set_dim(vm.state == PAUSED or self._lost)
        if self.remote:
            for key, button in self.buttons.items():
                button.setVisible(key == "usb" and not self.vnc and bool(self._usb_slots()))
            self.buttons["usb"].setToolTip(tr("Pass USB devices to the machine"))
            return
        limit = accel3d_limit(cfg) or self.host.snapshot_limit(cfg)
        self.snapshot_act.setEnabled(not limit)
        self.snapshot_act.setToolTip(limit)
        self.machine_menu.setToolTipsVisible(bool(limit))  # sin límite, repetirían el texto
        drives = [d for d in cfg.disks if d.removable]
        for key, on, tip in (
                ("cd", any(d.source for d in drives), [Path(d.source).name or tr("Empty drive") for d in drives]),
                ("net", any(n.connected for n in cfg.nics),
                 [tr("Adapter {i}: {value}", i=i, value=tr("connected") if n.connected else tr("disconnected")) for i,
                  n in enumerate(cfg.nics, 1)]),
                ("usb", self._usb_slots(), [tr("Pass USB devices to the machine")]),
                ("shares", bool(cfg.shares), [f"{s.name}: {s.path}" for s in cfg.shares] or [tr("No folders")])):
            self.buttons[key].setToolTip("\n".join(tip) or tr("None"))
            self.buttons[key].setVisible((on or key in ("usb", "shares") or bool(tip)) and not (key == "usb" and self.vnc or key == "shares" and self.far))

    def _poll(self):
        if not self._polling and not self._closing:
            self._polling = True
            run_async(lambda: self._ask(self.vm), self._polled, self._poll_failed)

    def _polled(self, vm):
        self._polling, self.vm = False, vm
        if self._closing:
            return
        self._refresh() if vm.active else self._quit()
        if self.vnc and self._lost and self._reached and not self._closing:
            if self._opening and time.monotonic() - self._opening > self.PATIENCE and self.screen.vnc:
                self.screen.stop()  # se quedó a medias
                self._opening, self._asked = 0.0, False
            # VNC no le quita la imagen a nadie: se vuelve a entrar solo, por ejemplo tras un reinicio
            self._open(quiet=True)

    def _poll_failed(self, exc):
        self._polling = False
        if isinstance(exc, proxmox.Gone) or \
                isinstance(exc, libvirt.libvirtError) and exc.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
            self._quit()
        elif self.remote:
            self.status.setText(str(exc))
        else:
            self.status.setText(tr("No connection to libvirt: {exc}", exc=exc))

    def _quit(self):
        if not self._closing:
            self._closing = True
            self.timer.stop()
            self._release()
            self._mouse_hint.stop()
            self.group.remove(self)
            if self.first:
                self._free_monitor(self.screen.monitor)
                self.screen.leave()
            else:
                for window in list(self.group):
                    window._quit()
                if self.vnc:
                    self.screen.stop()
                elif self.usb:
                    self.usb.close(self.session.disconnect, lambda: GLib.MainContext.default().iteration(False))
                else:
                    self.session.disconnect()
                if self._authority:
                    self._authority.close()
                if self.door:
                    self.door.close()
            self.close()

    # --- Teclado --------------------------------------------------------------------------
    def _capture(self):
        self._captured = True
        if self.isActiveWindow():
            if self.inhibitor is None:
                self.inhibitor = self._new_inhibitor()
            self.inhibitor.grab(self.windowHandle())
            if QApplication.platformName() == "xcb":
                self.windowHandle().setKeyboardGrabEnabled(True)
            self.capture.setText(f"<b>{HOST_NAME}</b>")

    def _new_inhibitor(self):
        if QApplication.platformName() == "windows":
            from .ui.winkeys import ShortcutGrabber
            return ShortcutGrabber(self.screen)
        return ShortcutInhibitor()

    def _clicked(self):
        self._capture()
        self.screen.lock_pointer()
        if self.screen.pointer_locked:
            self._say(tr("The machine has the mouse. Press {host_name} to get it back.", host_name=HOST_NAME), 8000)

    def _mouse_mode(self, relative):
        """Al arrancar o conectar cambia enseguida: solo se explica si se queda así."""
        self._mouse_hint.start() if relative else self._mouse_hint.stop()

    def _explain_mouse(self):
        if not self.screen.pointer_locked and not self._lost:
            self._say(tr("Click the display to use the mouse in the machine."), 8000)

    def _release(self):
        self.screen.unlock_pointer()
        if self.inhibitor:
            self.inhibitor.release()
        if QApplication.platformName() == "xcb" and self.windowHandle():
            self.windowHandle().setKeyboardGrabEnabled(False)
        self.screen.release_keys()
        self.capture.setText(HOST_NAME)

    def _host_key(self, key):
        if not key:
            self._captured = False
            self._release()
            self._say(tr("Keyboard released; click the display to capture it."), 5000)
        elif key in self._keys and self._keys[key].isEnabled():
            self._keys[key].trigger()

    def changeEvent(self, event):
        if event.type() == QEvent.ActivationChange:
            if not self.isActiveWindow():
                self._release()
            elif self._captured:  # al volver a la ventana sigue como estaba
                self._capture()
        super().changeEvent(event)

    # --- Acciones --------------------------------------------------------------------------
    def _do(self, title, method, *args):
        self._busy = True
        self.status.setText(f"{title}…")

        def done(warnings=None):
            self._busy = False
            self._poll()
            if warnings and isinstance(warnings, list):
                QMessageBox.warning(self, title, "\n".join(warnings))

        def failed(exc):
            done()
            QMessageBox.critical(self, title, explain(exc))
        if method == "save_state":  # la única que informa del avance
            args = (lambda percent: on_ui(lambda: self._busy and self.status.setText(f"{title}… {percent:.0f} %")),)
        run_async(lambda: getattr(self.host, method)(self.uuid, *args), done, failed)

    def _confirm(self, title, text):
        self._release()
        return confirm(self, title, text)

    def set_paused(self, on):
        self._do(tr("Pausing") if on else tr("Resuming"), "pause" if on else "start")

    def reset(self):
        if self._confirm(tr("Restart"), tr("Unsaved data will be lost. Restart?")):
            self._do(trc("machine", "Restarting"), "reset")

    def shut_down(self):
        if self._confirm(tr("Shut down"), tr("Shut down the machine “{name}”?", name=self.vm.name)):
            self._do(tr("Sending shutdown"), "shutdown")

    def power_off(self):
        if self._confirm(tr("Force off"), tr("Unsaved data will be lost. Turn it off?")):
            self._do(tr("Turning off"), "power_off")

    def set_fullscreen(self, on):
        self.menuBar().setVisible(not on and not self.frame.on)
        self.bar.setVisible(not on and self.frame.on)
        self.statusBar().setVisible(not on)
        self.showFullScreen() if on else self.showNormal()
        if on:
            QTimer.singleShot(300, lambda: self._show_minibar(3000))  # para que se sepa que existe
        else:
            self.minibar.hide()
        QTimer.singleShot(350, self._place_transfer)  # cuando la ventana ya tenga su tamaño
        self.screen.setFocus()

    def set_scaling(self, on):
        self.screen.set_scaling(on)

    def set_fit(self, on):
        self.screen.fit_guest = on
        if on:
            for window in self.group:  # solo una puede decidir la de cada monitor
                if window is not self and window.screen.monitor == self.screen.monitor:
                    window.fit_act.setChecked(False)
        self.screen.resize_guest()

    def show_monitor(self, number, _checked=False):
        before = self.screen.monitor
        if number == before:
            return
        shared = any(w.screen.monitor == number for w in self.group)
        self.screen.show_monitor(number)
        self._free_monitor(before)
        self.fit_act.setChecked(not shared)
        self._refresh()
        if number and not self.screen.main.get_property("agent-connected"):
            self._say(tr("To use more than one monitor, log in to the machine and install its guest tools."), 10000)

    def _free_monitor(self, number):
        """El primero nunca se apaga: ahí arranca la máquina."""
        if number and self.group and all(w.screen.monitor != number for w in self.group):
            self.group[0].screen.turn_off(number)

    def new_window(self):
        self._release()
        window = VMWindow(self.host, self.uuid, self.first or self)
        window.show()
        return window

    def fit_window(self):
        image = self.screen.extent
        if image is not None and not self.isFullScreen():
            ratio = self.devicePixelRatioF()
            self.resize(self.width() - self.area.width() + round(image.width() / ratio),
                        self.height() - self.area.height() + round(image.height() / ratio))

    def screenshot(self):
        image = self.screen.picture()
        if image is None:
            return
        name = f"{self.vm.name} {time.strftime('%Y-%m-%d %H.%M.%S')}.png".replace("/", "-")
        path, _ = QFileDialog.getSaveFileName(self, tr("Save screenshot"), str(Path.home() / name),
                                              tr("PNG image (*.png)"))
        if path and not image.save(path, "PNG"):
            QMessageBox.critical(self, tr("Save screenshot"), tr("Could not write “{path}”.", path=path))

    def take_snapshot(self):
        self._release()
        name, ok = QInputDialog.getText(self, tr("Take snapshot"), tr("Name:"),
                                        text=tr("Snapshot {value}", value=self.vm.snapshots + 1))
        if ok and name.strip():
            self._do(tr("Taking snapshot"), "take_snapshot", name.strip())

    def choose_iso(self, target):
        floppy = any(d.target == target and d.device == "floppy" for d in self.vm.config.disks)
        path, _ = QFileDialog.getOpenFileName(self, tr("Choose disk image"), str(Path.home()),
                                              FLOPPY_FILTER if floppy else tr("Optical disc images (*.iso)"))
        if path:
            self._do(tr("Inserting disc"), "change_media", target, path)

    # --- Archivos y portapapeles ------------------------------------------------------------
    def set_clipboard(self, mode, _checked=False):
        self.clipboard.mode = mode
        self.settings.setValue(f"clipboard/{self.own}", mode)
        self.clipboard.offer()

    def choose_files(self):
        self._release()
        paths, _ = QFileDialog.getOpenFileNames(self, tr("Send files"), str(Path.home()))
        if paths:
            self.send_files(paths)

    def choose_folder(self):
        self._release()
        path = QFileDialog.getExistingDirectory(self, tr("Send folder"), str(Path.home()))
        if path:
            self.send_files([path])

    def send_files(self, paths):
        paths = [p for p in paths if Path(p).is_file() or Path(p).is_dir()]
        waiting = self.transfers.busy
        if paths and not self.transfers.send(paths):
            self._say(tr("To send files, log in to the machine and install its guest tools."), 10000)
        elif paths and waiting:
            self._say(tr("They will be sent after the current ones."), 8000)

    def _sending(self, name, percent):
        self.transfer_name.setText(self.transfer_name.fontMetrics().elidedText(
            tr("Preparing “{name}”", name=name) if percent < 0 else tr("Sending “{name}”", name=name),
            Qt.ElideMiddle, 260))
        self.transfer_bar.setRange(0, 0 if percent < 0 else 100)
        self.transfer_bar.setValue(percent)
        if self.transfer.isHidden():
            self.transfer.show()
            self._place_transfer()

    def _place_transfer(self):
        """A pantalla completa no hay barra de estado: flota abajo, sin quitarle sitio a la máquina."""
        shown, floating = not self.transfer.isHidden(), self.full_act.isChecked()
        if floating:
            self.transfer.setParent(self.area)
            self.transfer.adjustSize()
            self.transfer.move((self.area.width() - self.transfer.width()) // 2,
                               self.area.height() - self.transfer.height() - 12)
        elif self.transfer.parent() is self.area:
            self.transfer_place.addWidget(self.transfer)
        self.transfer.setAutoFillBackground(floating)  # si no, el nombre se lee sobre la imagen de la máquina
        self.transfer.setVisible(shown)
        if floating:
            self.transfer.raise_()

    def _sent(self, error):
        self.transfer.hide()
        self._say(tr("Sending cancelled.") if error is None else tr("Could not send: {error}", error=error) if error else
                  tr("Files sent. They are in the machine's downloads folder or desktop."), 10000)

    # --- Micrófono -----------------------------------------------------------------------------
    def set_microphone(self, on):
        self.settings.setValue(f"microphone/{self.own}", on)
        self.microphone.allow(on)
        for window in self.group:
            window.microphone_act.setChecked(on)

    def _microphone_asked(self):
        for window in self.group:
            window._say(tr("The machine wants to use the microphone. To allow it: Devices → Let the machine use the "
                           "microphone."), 12000)

    # --- Diálogos ------------------------------------------------------------------------------
    def _panel(self, title):
        self._release()
        dialog = QDialog(self, windowTitle=title)
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        dialog.setMinimumWidth(560)
        column = QVBoxLayout(dialog)
        inner = QVBoxLayout()
        column.addLayout(inner)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(dialog.reject)
        column.addWidget(buttons)
        return dialog, inner

    @staticmethod
    def _command_row(column, command):
        row = QHBoxLayout()
        row.addWidget(QLineEdit(command, readOnly=True), 1)
        row.addWidget(QPushButton(tr("Copy"), clicked=lambda: QApplication.clipboard().setText(command)))
        column.addLayout(row)

    def _usb_slots(self):
        return self.vm.config.usb_slots

    def usb_dialog(self):
        dialog, column = self._panel(tr("USB devices"))
        if not self._usb_slots():
            column.addWidget(QLabel(tr("This machine has no USB redirection slots.")))
            return dialog.open()
        try:
            usb = self._usb_devices()
        except GLib.Error as exc:
            column.addWidget(QLabel(exc.message, wordWrap=True))
            return dialog.open()
        column.addWidget(QLabel(tr("Check a device to pass it to the machine. In the meantime this computer stops "
                                   "seeing it."), wordWrap=True))
        rows = QVBoxLayout()
        column.addLayout(rows)

        def fill():
            while rows.count():
                rows.takeAt(0).widget().deleteLater()
            for device, name in usb.listed():
                holder, box, always = QWidget(), QCheckBox(name), QCheckBox(tr("Always pass it"))
                box.setChecked(usb.manager.is_device_connected(device))
                box.toggled.connect(partial(self._toggle_usb, usb, device, name, box))
                known = identify(usb.address(device))
                always.setVisible(bool(known) and not self.remote)
                always.setToolTip(tr("Whenever this window is open and the device is plugged in"))
                if known and not self.remote:
                    always.setChecked(known.id in usb.filters)
                    always.toggled.connect(partial(self._always_usb, usb, known, always))
                row = QHBoxLayout(holder)
                row.setContentsMargins(0, 0, 0, 0)
                row.addWidget(box, 1)
                row.addWidget(always)
                rows.addWidget(holder)
            if not rows.count():
                rows.addWidget(QLabel(tr("No USB devices connected.")))
        fill()
        stop = usb.watch(fill)  # lo que se conecte o desconecte con el diálogo abierto también aparece
        dialog.finished.connect(lambda _=0: stop())
        dialog.open()

    def _usb_devices(self):
        """Uno por conexión: lo comparten todas las ventanas de la máquina."""
        owner = self.first or self
        if owner.usb is None:
            owner.usb = UsbDevices(Spice.UsbDeviceManager.get(self.session), on_signal)
            if self.remote:  # no hay dónde guardar cuáles se pasan siempre
                return owner.usb
            owner.usb.automate(lambda: self.host.editable_config(self.uuid).usb_filters, run_async,
                               lambda ms, slot: QTimer.singleShot(ms, owner, slot), lambda text: owner._say(text, 15000))
        return owner.usb

    def _always_usb(self, usb, device, box, on):
        ask = role_question(device.id.name, device.role) if on else None
        if ask and not confirm(self, tr("USB devices"), *ask):
            box.blockSignals(True)
            box.setChecked(False)
            box.blockSignals(False)
            return
        run_async(lambda: self.host.set_usb_filter(self.uuid, device.id, on),
                  lambda filters: setattr(usb, "filters", filters),
                  lambda exc: QMessageBox.warning(self, tr("USB devices"), explain(exc)))

    def _toggle_usb(self, usb, device, name, box, on):
        if not on:
            return usb.manager.disconnect_device(device)

        def settle(done):
            try:
                box.setEnabled(True)
                box.blockSignals(True)
                box.setChecked(done)
                box.blockSignals(False)
            except RuntimeError:
                pass  # el diálogo ya se cerró

        def failed(exc):
            settle(False)
            QMessageBox.warning(self, tr("USB devices"), getattr(exc, "message", str(exc)))

        ask = question(name, usb.address(device))
        if ask and not confirm(self, tr("USB devices"), *ask):
            return settle(False)
        box.setEnabled(False)
        usb.pass_on(device, run_async, lambda: settle(True), failed)

    def shares_dialog(self):
        dialog, column = self._panel(tr("Shared folders"))
        windows, shares = PRESETS[self.vm.config.os_id].windows, self.vm.config.shares

        def apply(new):
            dialog.accept()
            self._do(tr("Updating shared folders"), "set_shares", new)
        for share in shares:
            row = QHBoxLayout()
            row.addWidget(QLabel(f"{share.name}  →  {share.path}"), 1)
            row.addWidget(QPushButton(tr("Remove"), clicked=lambda _=False,
                                      s=share: apply([x for x in shares if x != s])))
            column.addLayout(row)
            if not windows:
                self._command_row(column, share.mount_command)
        if windows and shares:
            self._command_row(column, WINDOWS_SHARE_COMMAND)
        text = (tr("Install WinFsp and the virtio-win tools. Then run the command once, in PowerShell as "
                   "administrator. Windows shows a single folder, as drive Z:.") if windows else
                automount_text("…") if self.vm.config.can_automount and any(s.auto for s in shares) else
                tr("Run the command in the machine to see the folder in /mnt."))
        column.addWidget(QLabel((text if shares else tr("There are no shared folders yet."))
                                + " " + self.host.shares_limit(), wordWrap=True))
        column.addWidget(QPushButton(tr("Add folder…"), clicked=lambda: self._add_share(shares, apply)), 0,
                         Qt.AlignLeft)
        dialog.open()

    def _add_share(self, shares, apply):
        path = QFileDialog.getExistingDirectory(self, tr("Choose folder"), str(Path.home()))
        if path:
            base = name = suggest_share_name(path)
            n, used = 1, {s.name for s in shares}
            while name in used:
                n += 1
                name = f"{base[:32]}-{n}"
            apply([*shares, SharedFolder(name, path)])

    def tools_dialog(self):
        run_async(lambda: self.host.guest_tools(self.uuid), self._show_tools,
                  lambda exc: self._say(str(exc), 10000))

    def _show_tools(self, tools):
        dialog, column = self._panel(tr("Guest tools"))
        for active, text in ((tools.spice, tr("Clipboard and automatic resolution")),
                             (tools.agent, tr("Clean shutdown and system information"))):
            column.addWidget(QLabel(f"{'✔' if active else '✘'}  {text}: "
                                    + (tr("active") if active else tr("not installed or stopped"))))
        if tools.ips:
            column.addWidget(QLabel(tr("IP address: ") + ", ".join(tools.ips),
                                    textInteractionFlags=Qt.TextSelectableByMouse))
        preset = PRESETS[self.vm.config.os_id]
        if preset.dos:
            column.addWidget(QLabel(tr("There are no guest tools for {name}.", name=preset.label)))
        elif preset.windows:
            self._windows_tools(dialog, column, preset.old)
        elif not (tools.spice and tools.agent):
            column.addWidget(QLabel(tr("Run the command for its distribution in the machine:")))
            for distro, command in TOOLS_COMMANDS.items():
                column.addWidget(QLabel(distro))
                self._command_row(column, command)
        dialog.open()

    def _windows_tools(self, dialog, column, old):
        drive = next((d for d in self.vm.config.disks if d.device == "cdrom"), None)
        iso = self.host.find_virtio_win()
        column.addWidget(QLabel(tr(
            "This Windows uses the SPICE tools: insert the disc and run “spice-guest-tools-0.141.exe” from it. The first "
            "time, BoxEmu downloads them from spice-space.org (10 MB).") if old else tr(
            "On Windows they are installed from the virtio-win disc, with “virtio-win-guest-tools.exe”."), wordWrap=True))
        if drive is None:
            return column.addWidget(QLabel(tr("The machine has no optical drive.")))

        def insert():
            dialog.accept()
            if old:
                self._do(tr("Inserting tools"), "insert_old_tools", drive.target)
            elif iso:
                self._do(tr("Inserting tools"), "change_media", drive.target, iso)
            else:
                self.choose_iso(drive.target)
        column.addWidget(QPushButton(tr("Insert disc") if iso or old else tr("Choose virtio-win.iso…"), clicked=insert), 0,
                         Qt.AlignLeft)
        if not (iso or old):
            column.addWidget(QPushButton(tr("Download virtio-win.iso"), clicked=lambda: QDesktopServices.openUrl(
                QUrl(VIRTIO_WIN_URL))), 0, Qt.AlignLeft)

    def help(self):
        QMessageBox.information(self, tr("Host key: {host_name}", host_name=HOST_NAME),
                                tr("Press it alone to release the keyboard and the mouse.\n\nWith another key: F full screen, N "
                                   "new window, C scaled mode, G fit resolution, A fit window, E screenshot, P pause, "
                                   "T snapshot, S save state, H shut down, R restart, Del Ctrl+Alt+Del, Q close."))

    def about(self):
        self._release()
        AboutDialog(self).open()

    def closeEvent(self, event):
        if self._closing:
            return event.accept()
        if self.first or self.remote or self.far:  # la máquina sigue: en la primera ventana, o en su servidor
            self._quit()
            return event.accept()
        event.ignore()
        self._release()
        dialog = QDialog(self, windowTitle=tr("Close “{name}”", name=self.vm.name))
        column = QVBoxLayout(dialog)
        column.addWidget(QLabel(tr("What do you want to do?")))
        shared = self.host.state_limit(self.vm.config)
        if shared:
            column.addWidget(QLabel(shared, wordWrap=True))
        options = []
        for text, method in ((tr("Save the machine state"), "save_state"), (tr("Send the shutdown signal"), "shutdown"),
                             (tr("Power off the machine"), "power_off"), (tr("Keep running in the background"), None)):
            button = QRadioButton(text, enabled=not (shared and method == "save_state"))
            options.append((button, method))
            column.addWidget(button)
        options[1 if shared else 0][0].setChecked(True)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        column.addWidget(buttons)
        for key in (Qt.Key_Return, Qt.Key_Enter):  # en GNOME, Intro solo pulsaría la opción marcada
            QShortcut(key, dialog, dialog.accept)
        if dialog.exec() == QDialog.Accepted:
            method = next(m for b, m in options if b.isChecked())
            if method:
                self._do(tr("Closing"), method)  # la ventana se cierra al detectar que se apagó
            else:
                self._quit()
                event.accept()


def _already_open(name) -> bool:
    """Si la máquina ya tiene ventana, la trae al frente."""
    socket = QLocalSocket()
    socket.connectToServer(name)
    return socket.waitForConnected(300)


def main():
    parser = argparse.ArgumentParser(prog="boxemu.qtviewer")
    parser.add_argument("-c", "--connect", required=True, metavar="URI")
    parser.add_argument("--secret-file", default="", metavar="FILE")
    parser.add_argument("uuid")
    args = parser.parse_args()
    secret = proxmox.borrow_secret(args.secret_file) if args.secret_file else ""
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    os.environ.setdefault("QT_XCB_GL_INTEGRATION", "xcb_egl")  # en X11, Qt usaría GLX, que no sabe mostrar el 3D completo
    # La ventana se vuelve a crear al cambiar la barra integrada: sin esto, la imagen por la gráfica se perdería.
    QApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    app = QApplication([APP_ID])
    app.setApplicationName("BoxEmu")
    if spice.AVAILABLE:
        GLib.set_application_name("BoxEmu")  # el nombre que muestra el control de volumen
    app.setDesktopFileName(APP_ID)  # se agrupa con la ventana principal
    app.setWindowIcon(app_icon())
    translator = QTranslator(app)
    if translator.load("qtbase_" + LANGUAGE, QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
        app.installTranslator(translator)
    name = "boxemu-vm-" + own_name(args.connect, args.uuid)
    if _already_open(name):
        return
    QLocalServer.removeServer(name)
    server = QLocalServer(app)
    server.setSocketOptions(QLocalServer.UserAccessOption)
    server.listen(name)
    theme.setup(QSettings("boxemu", "boxemu").value("theme", theme.SYSTEM))
    try:
        host = proxmox.ProxmoxHost(args.connect, secret) if proxmox.is_proxmox(args.connect) else Host(args.connect)
        window = VMWindow(host, args.uuid)
    except (libvirt.libvirtError, BackendError) as exc:
        if proxmox.is_proxmox(args.connect) or not Host(args.connect).local:  # se abre sin terminal: si no se dice en una ventana, nadie lo ve
            QMessageBox.critical(None, tr("View display"), str(exc))
        sys.exit(tr("Could not open the machine: {exc}", exc=exc))

    def show():
        server.nextPendingConnection()
        window.setWindowState(window.windowState() & ~Qt.WindowMinimized)
        window.raise_()
        window.activateWindow()
    server.newConnection.connect(show)
    window.show()
    code = app.exec()
    server.close()  # borra su archivo de la carpeta temporal
    sys.exit(code)


if __name__ == "__main__":
    main()
