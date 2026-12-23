"""Ventana de la máquina virtual en Qt, en su propio proceso y sin GTK.

    python3 -m boxemu.qtviewer -c qemu:///session UUID
"""
from __future__ import annotations

import argparse
import signal
import sys
import time
from functools import partial
from pathlib import Path

import libvirt
from PySide6.QtCore import QEvent, QLibraryInfo, QSettings, Qt, QTimer, QTranslator, QUrl
from PySide6.QtGui import QAction, QDesktopServices, QShortcut
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFrame, QHBoxLayout,
                               QInputDialog, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox, QPushButton,
                               QRadioButton, QScrollArea, QToolButton, QVBoxLayout, QWidget)

from . import keycodes as K
from .backend import PAUSED, STATE_TEXT, TOOLS_COMMANDS, VIRTIO_WIN_URL, Host, explain
from .clipboard import Clipboard
from .domxml import PRESETS, WINDOWS_SHARE_COMMAND, SharedFolder, suggest_share_name
from .ui import theme
from .ui.about import AboutDialog
from .ui.frame import Frame, remember, wanted
from .ui.icons import icon
from .ui.spice_screen import Spice, SpiceScreen, on_signal
from .ui.tasks import run_async
from .ui.wayland_keys import ShortcutInhibitor

HOST_NAME = "Ctrl derecho"
CTRL_ALT = [K.CTRL, K.ALT]


class VMWindow(QMainWindow):
    def __init__(self, host: Host, uuid: str):
        super().__init__()
        self.host, self.uuid, self.vm = host, uuid, host.get(uuid)
        self._closing = self._busy = self._polling = self._lost = False
        self._note, self._note_end = "", 0.0
        self.inhibitor, self._captured = None, False
        self.session = Spice.Session()
        # Antes que la pantalla: cada canal pide su descriptor en cuanto se conecta.
        on_signal(self.session, "channel-new", self._channel)
        self.screen = SpiceScreen(self.session)
        self.clipboard = Clipboard(self.session, QApplication.clipboard())
        self.audio = Spice.Audio.get(self.session, None)
        self.screen.lost.connect(self._disconnected)
        self.screen.opened.connect(self._connected)
        self.screen.host_key.connect(self._host_key)
        self.screen.clicked.connect(self._capture)
        self.screen.hovered.connect(self._hovered)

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
        self._refresh()
        self.screen.setFocus()
        self.session.open_fd(-1)  # sin puerto de red: libvirt entrega un descriptor por canal
        self.timer = QTimer(self, interval=1000, timeout=self._poll)
        self.timer.start()

    # --- Conexión ------------------------------------------------------------------
    def _channel(self, _session, channel):
        on_signal(channel, "open-fd", self._open_fd)

    def _open_fd(self, channel, _with_tls):
        try:
            dom = self.host.conn.lookupByUUIDString(self.uuid)
            channel.open_fd(dom.openGraphicsFD(0, libvirt.VIR_DOMAIN_OPEN_GRAPHICS_SKIPAUTH))
        except libvirt.libvirtError as exc:
            if not self._closing:
                self._say(f"No se pudo abrir la pantalla: {exc}", 15000)

    def _connected(self):
        self._lost = False
        self._refresh()

    def _disconnected(self):
        if not self._closing:
            self._lost = True
            self._release()
            self._poll()  # al apagarse también se corta: el aviso espera a saber el estado

    def reconnect(self):
        """SPICE admite un solo visor: recuperar la imagen aquí la quita de la otra ventana."""
        self.session.disconnect()
        QTimer.singleShot(500, lambda: self._closing or self.session.open_fd(-1))

    # --- Partes de la ventana ----------------------------------------------------------
    def _build_notice(self):
        bar = QFrame(objectName="banner")
        row = QHBoxLayout(bar)
        text = QLabel("Se perdió la imagen. Lo más probable es que la máquina se haya abierto en otra ventana: "
                      "solo se puede ver en una a la vez.", wordWrap=True)
        row.addWidget(text, 1)
        self.recover = QPushButton("Verla aquí", clicked=self.reconnect)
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

        file = menu("Archivo")
        item(file, "Cerrar…", self.close, Qt.Key_Q, "Q")
        machine = menu("Máquina")
        self.snapshot_act = item(machine, "Tomar instantánea…", self.take_snapshot, Qt.Key_T, "T")
        machine.addSeparator()
        self.pause_act = item(machine, "Pausar", self.set_paused, Qt.Key_P, "P", False)
        item(machine, "Reiniciar", self.reset, Qt.Key_R, "R")
        machine.addSeparator()
        item(machine, "Guardar estado", partial(self._do, "Guardando estado", "save_state"), Qt.Key_S, "S")
        item(machine, "Apagar", partial(self._do, "Enviando apagado", "shutdown"), Qt.Key_H, "H")
        item(machine, "Apagar de golpe", self.power_off)
        view = menu("Ver")
        self.full_act = item(view, "Pantalla completa", self.set_fullscreen, Qt.Key_F, "F", False)
        item(view, "Modo escalado", self.set_scaling, Qt.Key_C, "C", True)
        item(view, "Ajustar la resolución de la máquina a la ventana", self.set_fit, Qt.Key_G, "G", True)
        self.integrated = item(view, "Barra integrada", self.set_integrated, check=False)
        view.addSeparator()
        item(view, "Ajustar ventana al tamaño de la máquina", self.fit_window, Qt.Key_A, "A")
        item(view, "Capturar pantalla…", self.screenshot, Qt.Key_E, "E")
        item(view, "Volver a conectar la pantalla", self.reconnect)
        inp = menu("Entrada")
        item(inp, "Enviar Ctrl+Alt+Supr", lambda: self.screen.send([*CTRL_ALT, K.DELETE]), Qt.Key_Delete, "Supr")
        item(inp, "Enviar Ctrl+Alt+Retroceso", lambda: self.screen.send([*CTRL_ALT, K.BACKSPACE]),
             Qt.Key_Backspace, "Retroceso")
        item(inp, f"Enviar {HOST_NAME}", lambda: self.screen.send([K.CTRL_RIGHT]))
        inp.addSeparator()
        for n in range(1, 8):
            item(inp, f"Enviar Ctrl+Alt+F{n}", partial(self.screen.send, [*CTRL_ALT, K.F1 + n - 1]))
        devices = menu("Dispositivos")
        for title, fill in (("Unidades ópticas", self._fill_optical), ("Red", self._fill_network)):
            sub = devices.addMenu(title)
            sub.aboutToShow.connect(partial(self._refill, sub, fill))
        item(devices, "USB…", self.usb_dialog)
        item(devices, "Carpetas compartidas…", self.shares_dialog)
        devices.addSeparator()
        item(devices, "Portapapeles compartido", lambda on: setattr(self.clipboard, "enabled", on), check=True)
        devices.addSeparator()
        item(devices, "Insertar herramientas del invitado…", self.tools_dialog)
        about = menu("Ayuda")
        item(about, "Tecla anfitrión…", self.help)
        item(about, "Acerca de BoxEmu", self.about)

    @staticmethod
    def _refill(menu, fill):
        menu.clear()
        fill(menu)

    def _fill_optical(self, menu):
        drives = [d for d in self.vm.config.disks if d.device == "cdrom"]
        for d in drives:
            menu.addAction(f"{d.target}: {Path(d.source).name or 'vacía'}").setEnabled(False)
            menu.addAction("Elegir imagen de disco…", partial(self.choose_iso, d.target))
            if d.source:
                menu.addAction("Expulsar", partial(self._do, "Expulsando disco", "change_media", d.target, ""))
        if not drives:
            menu.addAction("Sin unidades ópticas").setEnabled(False)

    def _fill_network(self, menu):
        for i, nic in enumerate(self.vm.config.nics, 1):
            act = menu.addAction(f"Conectar adaptador de red {i}")
            act.setCheckable(True)
            act.setChecked(nic.connected)
            act.toggled.connect(lambda on, mac=nic.mac: self._do("Cambiando red", "set_link", mac, on))
        if not self.vm.config.nics:
            menu.addAction("Sin adaptadores de red").setEnabled(False)

    def _build_status(self):
        self.status = QLabel()
        self.statusBar().addWidget(self.status, 1)
        self.buttons = {}
        for key, text, fill in (("cd", "Disco", self._fill_optical), ("net", "Red", self._fill_network),
                                ("usb", "USB", None), ("shares", "Carpetas", None)):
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
        self.capture = QLabel(HOST_NAME, toolTip="Púlsala para soltar el teclado, o con otra tecla para usar un atajo")
        self.statusBar().addPermanentWidget(self.capture)

    def _build_bar(self):
        row = QHBoxLayout(self.bar)
        row.setContentsMargins(10, 5, 10, 5)
        full = QToolButton(text="Pantalla completa", toolTip=f"{HOST_NAME}+F", focusPolicy=Qt.NoFocus,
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
        button = QToolButton(text="Menú", popupMode=QToolButton.InstantPopup, focusPolicy=Qt.NoFocus)
        self.mini_menu = QMenu(button)
        for m in self.menus:
            self.mini_menu.addMenu(m)
        button.setMenu(self.mini_menu)
        row.addWidget(button)
        self.mini_title = QLabel()
        row.addWidget(self.mini_title)
        for text, action in (("Minimizar", self.showMinimized), ("Salir de pantalla completa",
                                                                 lambda: self.full_act.setChecked(False)),
                             ("Cerrar…", self.close)):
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
        self.setWindowTitle(f"{vm.name} [{STATE_TEXT[vm.state]}] — BoxEmu")
        self.mini_title.setText(vm.name)
        if not self._busy:
            self.status.setText(self._note if time.monotonic() < self._note_end else STATE_TEXT[vm.state])
        self.notice.setVisible(self._lost and vm.active)
        self.pause_act.blockSignals(True)
        self.pause_act.setChecked(vm.state == PAUSED)
        self.pause_act.blockSignals(False)
        self.screen.set_dim(vm.state == PAUSED or self._lost)
        self.snapshot_act.setEnabled(not cfg.efi)  # las UEFI solo las admiten apagadas
        drives = [d for d in cfg.disks if d.device == "cdrom"]
        for key, on, tip in (
                ("cd", any(d.source for d in drives), [Path(d.source).name or "Unidad vacía" for d in drives]),
                ("net", any(n.connected for n in cfg.nics),
                 [f"Adaptador {i}: {'conectado' if n.connected else 'desconectado'}" for i, n in enumerate(cfg.nics, 1)]),
                ("usb", self._usb_slots(), ["Pasar dispositivos USB a la máquina"]),
                ("shares", bool(cfg.shares), [f"{s.name}: {s.path}" for s in cfg.shares] or ["Sin carpetas"])):
            self.buttons[key].setToolTip("\n".join(tip) or "Ninguno")
            self.buttons[key].setVisible(on or key in ("usb", "shares") or bool(tip))

    def _poll(self):
        if not self._polling and not self._closing:
            self._polling = True
            run_async(lambda: self.host.get(self.uuid), self._polled, self._poll_failed)

    def _polled(self, vm):
        self._polling, self.vm = False, vm
        if self._closing:
            return
        self._refresh() if vm.active else self._quit()

    def _poll_failed(self, exc):
        self._polling = False
        if isinstance(exc, libvirt.libvirtError) and exc.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
            self._quit()
        else:
            self.status.setText(f"Sin conexión con libvirt: {exc}")

    def _quit(self):
        if not self._closing:
            self._closing = True
            self.timer.stop()
            self._release()
            self.session.disconnect()
            self.close()

    # --- Teclado --------------------------------------------------------------------------
    def _capture(self):
        self._captured = True
        if self.isActiveWindow():
            if self.inhibitor is None:
                self.inhibitor = ShortcutInhibitor()
            self.inhibitor.grab(self.windowHandle())
            if QApplication.platformName() == "xcb":
                self.windowHandle().setKeyboardGrabEnabled(True)
            self.capture.setText(f"<b>{HOST_NAME}</b>")

    def _release(self):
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
            self._say("Teclado liberado; haz clic en la pantalla para capturarlo.", 5000)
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
        run_async(lambda: getattr(self.host, method)(self.uuid, *args), done, failed)

    def _confirm(self, title, text):
        self._release()
        return QMessageBox.question(self, title, text) == QMessageBox.Yes

    def set_paused(self, on):
        self._do("Pausando" if on else "Reanudando", "pause" if on else "start")

    def reset(self):
        if self._confirm("Reiniciar", "Se perderán los datos no guardados. ¿Reiniciar?"):
            self._do("Reiniciando", "reset")

    def power_off(self):
        if self._confirm("Apagar de golpe", "Se perderán los datos no guardados. ¿Apagar?"):
            self._do("Apagando", "power_off")

    def set_fullscreen(self, on):
        self.menuBar().setVisible(not on and not self.frame.on)
        self.bar.setVisible(not on and self.frame.on)
        self.statusBar().setVisible(not on)
        self.showFullScreen() if on else self.showNormal()
        if on:
            QTimer.singleShot(300, lambda: self._show_minibar(3000))  # para que se sepa que existe
        else:
            self.minibar.hide()
        self.screen.setFocus()

    def set_scaling(self, on):
        self.screen.set_scaling(on)

    def set_fit(self, on):
        self.screen.fit_guest = on
        self.screen.resize_guest()

    def fit_window(self):
        image = self.screen.image
        if image is not None and not self.isFullScreen():
            ratio = self.devicePixelRatioF()
            self.resize(self.width() - self.area.width() + round(image.width() / ratio),
                        self.height() - self.area.height() + round(image.height() / ratio))

    def screenshot(self):
        if self.screen.image is None:
            return
        image = self.screen.image.copy()
        name = f"{self.vm.name} {time.strftime('%Y-%m-%d %H.%M.%S')}.png".replace("/", "-")
        path, _ = QFileDialog.getSaveFileName(self, "Guardar captura", str(Path.home() / name), "Imagen PNG (*.png)")
        if path and not image.save(path, "PNG"):
            QMessageBox.critical(self, "Guardar captura", f"No se pudo escribir «{path}».")

    def take_snapshot(self):
        self._release()
        name, ok = QInputDialog.getText(self, "Tomar instantánea", "Nombre:",
                                        text=f"Instantánea {self.vm.snapshots + 1}")
        if ok and name.strip():
            self._do("Tomando instantánea", "take_snapshot", name.strip())

    def choose_iso(self, target):
        path, _ = QFileDialog.getOpenFileName(self, "Elegir imagen de disco", str(Path.home()),
                                              "Imágenes de disco óptico (*.iso)")
        if path:
            self._do("Insertando disco", "change_media", target, path)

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
        row.addWidget(QPushButton("Copiar", clicked=lambda: QApplication.clipboard().setText(command)))
        column.addLayout(row)

    def _usb_slots(self):
        return self.vm.config.root.find("devices/redirdev") is not None

    def usb_dialog(self):
        dialog, column = self._panel("Dispositivos USB")
        if not self._usb_slots():
            column.addWidget(QLabel("Esta máquina no tiene ranuras de redirección USB."))
            return dialog.open()
        manager = Spice.UsbDeviceManager.get(self.session)
        column.addWidget(QLabel("Marca un dispositivo para pasarlo a la máquina. Mientras tanto, este equipo "
                                "deja de verlo.", wordWrap=True))
        devices = manager.get_devices()
        for device in devices:
            box = QCheckBox(device.get_description("%s %s %s"))
            box.setChecked(manager.is_device_connected(device))
            box.toggled.connect(partial(self._toggle_usb, manager, device, box))
            column.addWidget(box)
        if not devices:
            column.addWidget(QLabel("No hay dispositivos USB conectados."))
        dialog.open()

    def _toggle_usb(self, manager, device, box, on):
        if not on:
            return manager.disconnect_device(device)

        def finished(source, result):
            try:
                source.connect_device_finish(result)
            except Exception as exc:  # GLib.Error
                try:
                    box.blockSignals(True)
                    box.setChecked(False)
                    box.blockSignals(False)
                except RuntimeError:
                    pass  # el diálogo ya se cerró
                QMessageBox.warning(self, "Dispositivos USB", getattr(exc, "message", str(exc)))
        manager.connect_device_async(device, None, finished)

    def shares_dialog(self):
        dialog, column = self._panel("Carpetas compartidas")
        windows, shares = PRESETS[self.vm.config.os_id].windows, self.vm.config.shares

        def apply(new):
            dialog.accept()
            self._do("Actualizando carpetas compartidas", "set_shares", new)
        for share in shares:
            row = QHBoxLayout()
            row.addWidget(QLabel(f"{share.name}  →  {share.path}"), 1)
            row.addWidget(QPushButton("Quitar", clicked=lambda _=False, s=share: apply([x for x in shares if x != s])))
            column.addLayout(row)
            if not windows:
                self._command_row(column, share.mount_command)
        if windows and shares:
            self._command_row(column, WINDOWS_SHARE_COMMAND)
        text = ("Instala WinFsp y las herramientas virtio-win. Después ejecuta la orden una sola vez, en PowerShell "
                "como administrador. Windows muestra una sola carpeta, como unidad Z:." if windows else
                "Ejecuta la orden en la máquina para ver la carpeta en /mnt.")
        column.addWidget(QLabel((text if shares else "Aún no hay carpetas compartidas.")
                                + " Mientras haya alguna no se puede guardar el estado.", wordWrap=True))
        column.addWidget(QPushButton("Añadir carpeta…", clicked=lambda: self._add_share(shares, apply)), 0, Qt.AlignLeft)
        dialog.open()

    def _add_share(self, shares, apply):
        path = QFileDialog.getExistingDirectory(self, "Elegir carpeta", str(Path.home()))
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
        dialog, column = self._panel("Herramientas del invitado")
        for active, text in ((tools.spice, "Portapapeles y resolución automática"),
                             (tools.agent, "Apagado ordenado e información del sistema")):
            column.addWidget(QLabel(f"{'✔' if active else '✘'}  {text}: "
                                    f"{'activo' if active else 'sin instalar o detenido'}"))
        if tools.ips:
            column.addWidget(QLabel("Dirección IP: " + ", ".join(tools.ips),
                                    textInteractionFlags=Qt.TextSelectableByMouse))
        if PRESETS[self.vm.config.os_id].windows:
            self._windows_tools(dialog, column)
        elif not (tools.spice and tools.agent):
            column.addWidget(QLabel("Ejecuta en la máquina la orden de su distribución:"))
            for distro, command in TOOLS_COMMANDS.items():
                column.addWidget(QLabel(distro))
                self._command_row(column, command)
        dialog.open()

    def _windows_tools(self, dialog, column):
        drive = next((d for d in self.vm.config.disks if d.device == "cdrom"), None)
        iso = self.host.find_virtio_win()
        column.addWidget(QLabel("En Windows se instalan desde el disco virtio-win, con «virtio-win-guest-tools.exe».",
                                wordWrap=True))
        if drive is None:
            return column.addWidget(QLabel("La máquina no tiene unidad óptica."))

        def insert():
            dialog.accept()
            if iso:
                self._do("Insertando herramientas", "change_media", drive.target, iso)
            else:
                self.choose_iso(drive.target)
        column.addWidget(QPushButton("Insertar disco" if iso else "Elegir virtio-win.iso…", clicked=insert), 0,
                         Qt.AlignLeft)
        if not iso:
            column.addWidget(QPushButton("Descargar virtio-win.iso", clicked=lambda: QDesktopServices.openUrl(
                QUrl(VIRTIO_WIN_URL))), 0, Qt.AlignLeft)

    def help(self):
        QMessageBox.information(self, f"Tecla anfitrión: {HOST_NAME}",
                                "Púlsala sola para liberar el teclado.\n\nCon otra tecla: F pantalla completa, "
                                "C modo escalado, G ajustar resolución, A ajustar ventana, E captura, P pausar, "
                                "T instantánea, S guardar estado, H apagar, R reiniciar, Supr Ctrl+Alt+Supr, Q cerrar.")

    def about(self):
        self._release()
        AboutDialog(self).open()

    def closeEvent(self, event):
        if self._closing:
            return event.accept()
        event.ignore()
        self._release()
        dialog = QDialog(self, windowTitle=f"Cerrar «{self.vm.name}»")
        column = QVBoxLayout(dialog)
        column.addWidget(QLabel("¿Qué quieres hacer?"))
        shared = bool(self.vm.config.shares)
        if shared:
            column.addWidget(QLabel("Guardar el estado no está disponible con carpetas compartidas."))
        options = []
        for text, method in (("Guardar el estado de la máquina", "save_state"), ("Enviar la señal de apagado", "shutdown"),
                             ("Apagar la máquina", "power_off"), ("Continuar en segundo plano", None)):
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
                self._do("Cerrando", method)  # la ventana se cierra al detectar que se apagó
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
    parser.add_argument("uuid")
    args = parser.parse_args()
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    app = QApplication(sys.argv[:1])
    app.setApplicationName("BoxEmu")
    app.setWindowIcon(icon("general"))
    translator = QTranslator(app)
    if translator.load("qtbase_es", QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
        app.installTranslator(translator)
    name = "boxemu-vm-" + args.uuid
    if _already_open(name):
        return
    QLocalServer.removeServer(name)
    server = QLocalServer(app)
    server.setSocketOptions(QLocalServer.UserAccessOption)
    server.listen(name)
    theme.setup(QSettings("boxemu", "boxemu").value("theme", theme.SYSTEM))
    try:
        window = VMWindow(Host(args.connect), args.uuid)
    except libvirt.libvirtError as exc:
        sys.exit(f"No se pudo abrir la máquina: {exc}")

    def show():
        server.nextPendingConnection()
        window.setWindowState(window.windowState() & ~Qt.WindowMinimized)
        window.raise_()
        window.activateWindow()
    server.newConnection.connect(show)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
