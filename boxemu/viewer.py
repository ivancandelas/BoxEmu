"""Ventana de la máquina virtual (GTK 3 + spice-gtk), en su propio proceso.

    python3 -m boxemu.viewer -c qemu:///session UUID

Imita la ventana de VirtualBox: menús Archivo, Máquina, Ver, Entrada, Dispositivos
y Ayuda, barra de estado y tecla anfitrión (Ctrl derecho).
"""
from __future__ import annotations

import argparse
import signal
import sys
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("SpiceClientGLib", "2.0")
gi.require_version("SpiceClientGtk", "3.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk, SpiceClientGLib, SpiceClientGtk  # noqa: E402

import libvirt  # noqa: E402

from .backend import (CRASHED, OFF, PAUSED, RUNNING, SAVED, STATE_TEXT, STOPPING,  # noqa: E402
                      TOOLS_COMMANDS, VIRTIO_WIN_URL, Host, explain)
from .domxml import (PRESETS, WINDOWS_SHARE_COMMAND, SharedFolder,  # noqa: E402
                     suggest_share_name)

# SPICE no dice el motivo: cierra al primer visor cuando se conecta otro.
LOST_TEXT = ("Se perdió la imagen. Lo más probable es que la máquina se haya abierto en otra ventana: "
             "solo se puede ver en una a la vez.")
HOST_KEY, HOST_NAME = Gdk.KEY_Control_R, "Ctrl derecho"
CTRL_ALT = [Gdk.KEY_Control_L, Gdk.KEY_Alt_L]


def run_async(work, on_done=None, on_error=None):
    def target():
        try:
            result = work()
        except Exception as exc:  # se muestra en la ventana
            if on_error:
                GLib.idle_add(lambda e=exc: on_error(e) and False)
        else:
            if on_done:
                GLib.idle_add(lambda: on_done(result) and False)
    threading.Thread(target=target, daemon=True).start()


def on_signal(obj, name, callback):
    """Session y Channel tienen su propio connect(), que tapa el de las señales."""
    GObject.Object.connect(obj, name, callback)


class VMWindow(Gtk.ApplicationWindow):
    def __init__(self, app, host: Host, uuid: str):
        super().__init__(application=app)
        self.host, self.uuid = host, uuid
        self.vm = host.get(uuid)
        self._closing = self._busy = self._polling = False
        self._lost = False  # se perdió la conexión SPICE
        self._host_down = self._host_used = self._fullscreen = False
        self._syncing = False  # evita que reflejar el estado dispare acciones
        self.set_default_size(1024, 768)
        self.set_icon_name("computer")

        self.session = SpiceClientGLib.Session()
        # Antes que los widgets: ellos conectan los canales, y cada canal pide su
        # descriptor en ese mismo instante.
        on_signal(self.session, "channel-new", self._on_channel)
        self.gtk_session = SpiceClientGtk.GtkSession.get(self.session)
        self.gtk_session.set_property("auto-clipboard", True)
        self.audio = SpiceClientGLib.Audio.get(self.session, None)
        self.display = SpiceClientGtk.Display.new(self.session, 0)
        self.display.set_property("scaling", True)
        # La tecla anfitrión la gestiona esta ventana, no el widget.
        self.display.set_grab_keys(SpiceClientGtk.GrabSequence.new([HOST_KEY]))
        self.display.connect("mouse-grab", self._on_grab)
        self.display.connect("button-press-event", self._on_click)
        self.display.connect("motion-notify-event", self._on_motion)
        self.connect("motion-notify-event", self._on_edge)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.menubar = self._build_menus()
        self.statusbar = self._build_status()
        self.scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.NEVER)
        self.scroll.add(self.display)
        self.overlay = Gtk.Overlay()
        self.overlay.add(self.scroll)
        self.minibar = self._build_minibar()
        self.overlay.add_overlay(self.minibar)
        self.notice = self._build_notice()
        self.box = box
        box.pack_start(self.menubar, False, False, 0)
        box.pack_start(self.notice, False, False, 0)
        box.pack_start(self.overlay, True, True, 0)
        box.pack_start(self.statusbar, False, False, 0)
        self.add(box)
        self.connect("key-press-event", self._on_key_press)
        self.connect("key-release-event", self._on_key_release)
        self.connect("focus-out-event", self._on_focus_out)
        self.connect("delete-event", self._on_close)
        self._refresh()
        self.show_all()
        self.display.grab_focus()
        # Sin puerto de red: libvirt entrega un descriptor por cada canal.
        self.session.open_fd(-1)
        GLib.timeout_add(1000, self._poll)

    # --- SPICE -----------------------------------------------------------------
    def _open_fd(self) -> int:
        dom = self.host.conn.lookupByUUIDString(self.uuid)
        return dom.openGraphicsFD(0, libvirt.VIR_DOMAIN_OPEN_GRAPHICS_SKIPAUTH)

    def _on_channel(self, _session, channel):
        on_signal(channel, "open-fd", self._on_open_fd)
        if isinstance(channel, SpiceClientGLib.MainChannel):
            on_signal(channel, "channel-event", self._on_main_event)

    def _on_open_fd(self, channel, _with_tls):
        try:
            channel.open_fd(self._open_fd())
        except libvirt.libvirtError as exc:
            if not self._closing:
                self._message(f"No se pudo abrir la pantalla: {exc}")

    def _on_main_event(self, _channel, event):
        if event == SpiceClientGLib.ChannelEvent.OPENED:
            self._lost = False
            self._refresh()
            self.display.set_property("resize-guest", self.resize_item.get_active())
        else:
            self._lost = True
            self._refresh()
            self._poll()

    def _reconnect(self):
        """SPICE admite un solo cliente: abrir otro visor desconecta este."""
        self.session.disconnect()

        def reopen():
            if not self._closing:
                self.session.open_fd(-1)
            return False
        GLib.timeout_add(500, reopen)  # deja cerrar los canales anteriores

    # --- Menús -------------------------------------------------------------------
    def _item(self, menu, text, action, key=""):
        item = Gtk.MenuItem()
        row = Gtk.Box(spacing=24)
        row.pack_start(Gtk.Label(label=text, xalign=0), True, True, 0)
        if key:
            hint = Gtk.Label(label=f"{HOST_NAME}+{key}", xalign=1)
            hint.get_style_context().add_class("dim-label")
            row.pack_end(hint, False, False, 0)
        item.add(row)
        item.connect("activate", lambda _: action())
        menu.append(item)
        return item

    def _check(self, menu, text, active, action, key=""):
        item = Gtk.CheckMenuItem(label=f"{text}  ({HOST_NAME}+{key})" if key else text, active=active)
        item.connect("toggled", lambda i: None if self._syncing else action(i.get_active()))
        menu.append(item)
        return item

    def _build_menus(self):
        bar = Gtk.MenuBar()

        def menu(title):
            head, body = Gtk.MenuItem(label=title), Gtk.Menu()
            head.set_submenu(body)
            bar.append(head)
            return body

        def line(m):
            m.append(Gtk.SeparatorMenuItem())
        file = menu("Archivo")
        self._item(file, "Cerrar…", self.close, "Q")

        machine = menu("Máquina")
        self.snapshot_item = self._item(machine, "Tomar instantánea…", self.take_snapshot, "T")
        line(machine)
        self.pause_item = self._check(machine, "Pausar", False, self.set_paused, "P")
        self._item(machine, "Reiniciar", self.reset, "R")
        line(machine)
        self._item(machine, "Guardar estado", lambda: self._do("Guardando estado", "save_state"), "S")
        self._item(machine, "Apagar", lambda: self._do("Enviando apagado", "shutdown"), "H")
        self._item(machine, "Apagar de golpe", self.power_off)

        view = menu("Ver")
        self.full_item = self._check(view, "Pantalla completa", False, self.set_fullscreen, "F")
        self.scale_item = self._check(view, "Modo escalado", True, self.set_scaling, "C")
        self.resize_item = self._check(
            view, "Ajustar automáticamente la resolución del invitado", True,
            lambda on: self.display.set_property("resize-guest", on), "G")
        line(view)
        self._item(view, "Ajustar ventana al tamaño de la máquina", self.fit_window, "A")
        self._item(view, "Capturar pantalla…", self.screenshot, "E")
        self._item(view, "Volver a conectar la pantalla", self._reconnect)

        inp = menu("Entrada")
        self._item(inp, "Enviar Ctrl+Alt+Supr", lambda: self.send([*CTRL_ALT, Gdk.KEY_Delete]), "Supr")
        self._item(inp, "Enviar Ctrl+Alt+Retroceso",
                   lambda: self.send([*CTRL_ALT, Gdk.KEY_BackSpace]), "Retroceso")
        self._item(inp, f"Enviar {HOST_NAME}", lambda: self.send([HOST_KEY]))
        line(inp)
        for n in range(1, 8):
            self._item(inp, f"Enviar Ctrl+Alt+F{n}",
                       lambda n=n: self.send([*CTRL_ALT, getattr(Gdk, f"KEY_F{n}")]))

        devices = menu("Dispositivos")
        for text, fill in (("Unidades ópticas", self._fill_optical), ("Red", self._fill_network)):
            head, body = Gtk.MenuItem(label=text), Gtk.Menu()
            head.set_submenu(body)
            # Se rellena al desplegar Dispositivos para mostrar el estado actual.
            devices.connect("show", lambda _m, b=body, f=fill: self._refill(b, f))
            devices.append(head)
        self._item(devices, "USB…", self.usb_dialog)
        self._item(devices, "Carpetas compartidas…", self.shares_dialog)
        line(devices)
        self._check(devices, "Portapapeles compartido", True,
                    lambda on: self.gtk_session.set_property("auto-clipboard", on))
        line(devices)
        self._item(devices, "Insertar herramientas del invitado…", self.tools_dialog)

        self._item(menu("Ayuda"), "Tecla anfitrión…", self.help)
        return bar

    @staticmethod
    def _refill(menu, fill):
        for child in menu.get_children():
            menu.remove(child)
        fill(menu)
        menu.show_all()

    def _fill_optical(self, menu):
        drives = [d for d in self.vm.config.disks if d.device == "cdrom"]
        for d in drives:
            title = Gtk.MenuItem(label=f"{d.target}: {Path(d.source).name or 'vacía'}", sensitive=False)
            menu.append(title)
            self._item(menu, "Elegir imagen de disco…", lambda t=d.target: self.choose_iso(t))
            if d.source:
                self._item(menu, "Expulsar", lambda t=d.target: self._do(
                    "Expulsando disco", "change_media", t, ""))
        if not drives:
            menu.append(Gtk.MenuItem(label="Sin unidades ópticas", sensitive=False))

    def _fill_network(self, menu):
        for i, nic in enumerate(self.vm.config.nics, 1):
            self._check(menu, f"Conectar adaptador de red {i}", nic.connected,
                        lambda on, mac=nic.mac: self._do("Cambiando red", "set_link", mac, on))

    # --- Barra de estado --------------------------------------------------------------
    def _build_status(self):
        bar = Gtk.Box(spacing=10, margin=4)
        self.status = Gtk.Label(xalign=0, ellipsize=3)
        bar.pack_start(self.status, True, True, 4)
        self.indicators = {}
        for key, name, action in (
                ("disk", "drive-harddisk-symbolic", self._fill_disks),
                ("cd", "media-optical-symbolic", self._fill_optical),
                ("net", "network-wired-symbolic", self._fill_network),
                ("usb", "media-removable-symbolic", self.usb_dialog),
                ("shares", "folder-symbolic", self.shares_dialog)):
            image = Gtk.Image.new_from_icon_name(name, Gtk.IconSize.MENU)
            button = Gtk.EventBox()
            button.add(image)
            button.connect("button-press-event", self._on_indicator, action,
                           action in (self.usb_dialog, self.shares_dialog))
            self.indicators[key] = image
            bar.pack_start(button, False, False, 0)
        self.capture = Gtk.Label(label=HOST_NAME)
        self.capture.set_tooltip_text(
            "Púlsala para soltar el teclado y el ratón, o con otra tecla para usar un atajo")
        bar.pack_end(self.capture, False, False, 6)
        return bar

    def _on_indicator(self, button, event, action, is_dialog):
        """Con cualquier botón: un menú con el dispositivo, o su ventana."""
        if event.type != Gdk.EventType.BUTTON_PRESS:
            return False
        if is_dialog:
            action()
        else:
            self._indicator_menu = menu = Gtk.Menu()  # la referencia lo mantiene vivo
            menu.attach_to_widget(button)
            self._refill(menu, action)
            menu.popup_at_widget(button, Gdk.Gravity.NORTH_WEST, Gdk.Gravity.SOUTH_WEST, event)
        return True

    def _fill_disks(self, menu):
        disks = [d for d in self.vm.config.disks if d.device == "disk"]
        for d in disks:
            menu.append(Gtk.MenuItem(label=f"{d.target}: {Path(d.source).name}", sensitive=False))
        if not disks:
            menu.append(Gtk.MenuItem(label="Sin discos", sensitive=False))

    # --- Barra mínima de pantalla completa -----------------------------------------------
    def _build_minibar(self):
        reveal = Gtk.Revealer(halign=Gtk.Align.CENTER, valign=Gtk.Align.START,
                              transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        events = Gtk.EventBox()  # con ventana propia, para saber si el ratón está encima
        events.get_style_context().add_class("background")
        self.minibox = Gtk.Box(spacing=4, margin=4)
        self.pin = Gtk.ToggleButton(image=Gtk.Image.new_from_icon_name("view-pin-symbolic", 1),
                                    tooltip_text="Mantener visible")
        self.pin.connect("toggled", lambda _: self._schedule_hide())
        self.minibox.pack_start(self.pin, False, False, 0)
        self.minititle = Gtk.Label(margin_start=8, margin_end=8)
        self.minibox.pack_end(self._mini_button("window-close-symbolic", "Cerrar…", self.close),
                              False, False, 0)
        self.minibox.pack_end(self._mini_button(
            "view-restore-symbolic", f"Salir de pantalla completa ({HOST_NAME}+F)",
            lambda: self.full_item.set_active(False)), False, False, 0)
        self.minibox.pack_end(self._mini_button("window-minimize-symbolic", "Minimizar",
                                                self.iconify), False, False, 0)
        self.minibox.pack_end(self.minititle, False, False, 0)
        for child in self.minibox.get_children():  # el teclado sigue en el invitado
            child.set_can_focus(False)
        events.add(self.minibox)
        events.connect("enter-notify-event", lambda *_: self._cancel_hide())
        events.connect("leave-notify-event", lambda *_: self._schedule_hide())
        reveal.add(events)
        self._hide_timer = 0
        return reveal

    @staticmethod
    def _mini_button(icon_name, tooltip, action):
        button = Gtk.Button(image=Gtk.Image.new_from_icon_name(icon_name, 1), tooltip_text=tooltip,
                            relief=Gtk.ReliefStyle.NONE)
        button.connect("clicked", lambda _: action())
        return button

    def _on_motion(self, _display, event):
        if self._fullscreen:
            if event.y <= 2:
                self._show_minibar()
            elif self.minibar.get_reveal_child() and not self._hide_timer:
                self._schedule_hide()
        return False

    def _on_edge(self, _window, event):
        """La barra oculta deja una franja de un píxel que no pertenece a la pantalla."""
        if self._fullscreen and event.y <= 2 and not self.minibar.get_reveal_child():
            self._show_minibar()
        return False

    def _show_minibar(self):
        self._cancel_hide()
        self.minibar.set_reveal_child(True)

    def _cancel_hide(self):
        if self._hide_timer:
            GLib.source_remove(self._hide_timer)
            self._hide_timer = 0
        return False

    def _schedule_hide(self, delay=1200):
        self._cancel_hide()
        self._hide_timer = GLib.timeout_add(delay, self._hide_minibar)
        return False

    def _hide_minibar(self):
        if self.pin.get_active() or self.menubar.get_selected_item():
            return True  # fijada o con un menú abierto: se vuelve a intentar
        self._hide_timer = 0
        self.minibar.set_reveal_child(False)
        return False

    def _build_notice(self):
        """Franja que explica por qué se detuvo la imagen."""
        bar = Gtk.InfoBar(message_type=Gtk.MessageType.WARNING, no_show_all=True)
        label = Gtk.Label(label=LOST_TEXT, xalign=0, wrap=True)
        label.show()
        bar.get_content_area().add(label)
        bar.add_button("Verla aquí", Gtk.ResponseType.OK)
        bar.connect("response", lambda *_: self._reconnect())
        return bar

    def _message(self, text):
        self.status.set_text(text)

    def _refresh(self):
        vm = self.vm
        self.minititle.set_text(vm.name)
        self.set_title(f"{vm.name} [{STATE_TEXT[vm.state]}] — BoxEmu")
        if not self._busy:
            self._message(STATE_TEXT[vm.state])
        self.notice.set_visible(self._lost and vm.active)
        self._syncing = True
        self.pause_item.set_active(vm.state == PAUSED)
        self._syncing = False
        self.display.set_opacity(0.5 if vm.state == PAUSED else 1.0)
        cfg = vm.config
        # Las máquinas UEFI solo admiten instantáneas estando apagadas.
        self.snapshot_item.set_sensitive(not cfg.efi)
        disks = [d for d in cfg.disks if d.device == "disk"]
        drives = [d for d in cfg.disks if d.device == "cdrom"]
        for key, lines, on in (
                ("disk", [f"{d.target}: {Path(d.source).name}" for d in disks], bool(disks)),
                ("cd", [f"{d.target}: {Path(d.source).name or 'vacía'}" for d in drives],
                 any(d.source for d in drives)),
                ("net", [f"Adaptador {i}: {'conectado' if n.connected else 'desconectado'}"
                         for i, n in enumerate(cfg.nics, 1)], any(n.connected for n in cfg.nics)),
                ("usb", ["Dispositivos USB"], cfg.root.find("devices/redirdev") is not None),
                ("shares", [f"{s.name}: {s.path}" for s in cfg.shares]
                 or ["Sin carpetas compartidas"], bool(cfg.shares))):
            self.indicators[key].set_tooltip_text("\n".join(lines) or "Ninguno")
            self.indicators[key].set_opacity(1.0 if on else 0.35)

    def _poll(self):
        if self._closing:
            return False
        if not self._polling:
            self._polling = True
            run_async(lambda: self.host.get(self.uuid), self._polled, self._poll_failed)
        return True

    def _polled(self, vm):
        self._polling = False
        self.vm = vm
        if vm.active:
            self._refresh()
        else:
            self._quit()

    def _poll_failed(self, exc):
        self._polling = False
        if isinstance(exc, libvirt.libvirtError) and \
                exc.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
            self._quit()
        else:
            self._message(f"Sin conexión con libvirt: {exc}")

    def _quit(self):
        self._cancel_hide()
        if not self._closing:
            self._closing = True
            self.session.disconnect()
            self.destroy()

    # --- Teclado y ratón ------------------------------------------------------------------
    def _shortcuts(self):
        flip = lambda item: item.set_active(not item.get_active())  # noqa: E731
        return {
            "f": lambda: flip(self.full_item), "c": lambda: flip(self.scale_item),
            "g": lambda: flip(self.resize_item), "p": lambda: flip(self.pause_item),
            "a": self.fit_window, "e": self.screenshot, "q": self.close, "r": self.reset,
            "s": lambda: self._do("Guardando estado", "save_state"),
            "h": lambda: self._do("Enviando apagado", "shutdown"),
            "t": lambda: self.take_snapshot() if self.snapshot_item.get_sensitive() else None,
            "delete": lambda: self.send([*CTRL_ALT, Gdk.KEY_Delete]),
            "backspace": lambda: self.send([*CTRL_ALT, Gdk.KEY_BackSpace])}

    def _on_key_press(self, _w, event):
        if event.keyval == HOST_KEY:
            if not self._host_down:
                self._host_down, self._host_used = True, False
            return True
        if self._host_down:
            self._host_used = True
            action = self._shortcuts().get((Gdk.keyval_name(event.keyval) or "").lower())
            if action:
                action()
            return True
        if self.display.has_focus():
            # Directo al invitado: si no, GTK se quedaría con F10 o Alt+letra.
            self.display.event(event)
            return True
        return False

    def _on_key_release(self, _w, event):
        if event.keyval == HOST_KEY:
            if self._host_down and not self._host_used:
                self.release_input()
            self._host_down = False
            return True
        if self.display.has_focus():
            self.display.event(event)
            return True
        return False

    def _on_focus_out(self, *_):
        self._host_down = False
        return False

    def release_input(self):
        self.display.mouse_ungrab()
        self.display.set_property("grab-keyboard", False)
        self._message("Teclado y ratón liberados; haz clic en la pantalla para capturarlos.")

    def _on_click(self, *_):
        self.display.set_property("grab-keyboard", True)
        return False

    def _on_grab(self, _display, grabbed):
        self.capture.set_markup(f"<b>{HOST_NAME}</b>" if grabbed else HOST_NAME)

    def send(self, keys):
        self.display.send_keys(keys, SpiceClientGtk.DisplayKeyEvent.CLICK)

    # --- Acciones ---------------------------------------------------------------------------
    def _do(self, title, method, *args):
        self._busy = True
        self._message(f"{title}…")

        def done(warnings=None):
            self._busy = False
            self._poll()
            if warnings:
                self._dialog(Gtk.MessageType.WARNING, title, "\n".join(warnings))

        def failed(exc):
            done()
            self._dialog(Gtk.MessageType.ERROR, title, explain(exc))
        run_async(lambda: getattr(self.host, method)(self.uuid, *args), done, failed)

    def _dialog(self, kind, title, text, buttons=Gtk.ButtonsType.OK):
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=kind,
                                   buttons=buttons, text=title, secondary_text=text)
        answer = dialog.run()
        dialog.destroy()
        return answer == Gtk.ResponseType.YES

    def _confirm(self, title, text):
        return self._dialog(Gtk.MessageType.QUESTION, title, text, Gtk.ButtonsType.YES_NO)

    def set_paused(self, on):
        self._do("Pausando" if on else "Reanudando", "pause" if on else "start")

    def reset(self):
        if self._confirm("Reiniciar", "Se perderán los datos no guardados. ¿Reiniciar?"):
            self._do("Reiniciando", "reset")

    def power_off(self):
        if self._confirm("Apagar de golpe", "Se perderán los datos no guardados. ¿Apagar?"):
            self._do("Apagando", "power_off")

    def set_fullscreen(self, on):
        self._fullscreen = on
        self.fullscreen() if on else self.unfullscreen()
        self.statusbar.set_visible(not on)
        # Los mismos menús pasan a la barra mínima y vuelven al salir.
        old, new = (self.box, self.minibox) if on else (self.minibox, self.box)
        old.remove(self.menubar)
        new.pack_start(self.menubar, False, False, 0)
        new.reorder_child(self.menubar, 1 if on else 0)
        self._cancel_hide()
        self.minibar.set_reveal_child(on)
        if on:
            self._schedule_hide(3000)  # visible al entrar, para que se sepa que existe

    def set_scaling(self, on):
        self.display.set_property("scaling", on)
        policy = Gtk.PolicyType.NEVER if on else Gtk.PolicyType.AUTOMATIC
        self.scroll.set_policy(policy, policy)

    def _pixbuf(self):
        return self.display.get_pixbuf() if self.display.get_property("ready") else None

    def fit_window(self):
        pixbuf = self._pixbuf()
        if pixbuf and not self._fullscreen:
            extra = sum(w.get_allocated_height() for w in (self.menubar, self.statusbar))
            self.resize(pixbuf.get_width(), pixbuf.get_height() + extra)

    def screenshot(self):
        pixbuf = self._pixbuf()
        if pixbuf is None:
            return
        dialog = Gtk.FileChooserNative.new("Guardar captura", self, Gtk.FileChooserAction.SAVE,
                                           "Guardar", "Cancelar")
        dialog.set_do_overwrite_confirmation(True)
        dialog.set_current_name(f"{self.vm.name} {time.strftime('%Y-%m-%d %H.%M.%S')}.png")
        if dialog.run() == Gtk.ResponseType.ACCEPT:
            try:
                pixbuf.savev(dialog.get_filename(), "png", [], [])
            except GLib.Error as exc:
                self._dialog(Gtk.MessageType.ERROR, "Guardar captura", exc.message)
        dialog.destroy()

    def take_snapshot(self):
        dialog = Gtk.Dialog(title="Tomar instantánea", transient_for=self, modal=True)
        dialog.add_buttons("Cancelar", Gtk.ResponseType.CANCEL, "Aceptar", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        name = Gtk.Entry(text=f"Instantánea {self.vm.snapshots + 1}", activates_default=True)
        area = dialog.get_content_area()
        area.set_property("margin", 12)
        area.set_spacing(8)
        area.add(Gtk.Label(label="Nombre:", xalign=0))
        area.add(name)
        dialog.show_all()
        accepted, text = dialog.run() == Gtk.ResponseType.OK, name.get_text().strip()
        dialog.destroy()
        if accepted:
            self._do("Tomando instantánea", "take_snapshot", text)

    def choose_iso(self, target):
        dialog = Gtk.FileChooserNative.new("Elegir imagen de disco", self,
                                           Gtk.FileChooserAction.OPEN, "Abrir", "Cancelar")
        images = Gtk.FileFilter()
        images.set_name("Imágenes de disco óptico")
        images.add_pattern("*.iso")
        dialog.add_filter(images)
        accepted, path = dialog.run() == Gtk.ResponseType.ACCEPT, dialog.get_filename()
        dialog.destroy()
        if accepted:
            self._do("Insertando disco", "change_media", target, path)

    def usb_dialog(self):
        dialog = Gtk.Dialog(title="Dispositivos USB", transient_for=self, modal=True)
        dialog.add_button("Cerrar", Gtk.ResponseType.CLOSE)
        area = dialog.get_content_area()
        area.set_property("margin", 12)
        if self.vm.config.root.find("devices/redirdev") is None:
            area.add(Gtk.Label(label="Esta máquina no tiene ranuras de redirección USB."))
        else:
            area.add(SpiceClientGtk.UsbDeviceWidget.new(self.session, None))
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def _panel(self, title):
        dialog = Gtk.Dialog(title=title, transient_for=self, modal=True)
        dialog.add_button("Cerrar", Gtk.ResponseType.CLOSE)
        dialog.set_default_size(560, -1)
        area = dialog.get_content_area()
        area.set_property("margin", 12)
        area.set_spacing(10)
        return dialog, area

    @staticmethod
    def _command_row(command):
        """Orden seleccionable con botón para copiarla."""
        row = Gtk.Box(spacing=6)
        row.pack_start(Gtk.Entry(text=command, editable=False), True, True, 0)
        button = Gtk.Button(label="Copiar")
        button.connect("clicked", lambda _: Gtk.Clipboard.get(
            Gdk.SELECTION_CLIPBOARD).set_text(command, -1))
        row.pack_end(button, False, False, 0)
        return row

    def shares_dialog(self):
        dialog, area = self._panel("Carpetas compartidas")
        windows, shares = PRESETS[self.vm.config.os_id].windows, self.vm.config.shares

        def apply(new):
            dialog.response(Gtk.ResponseType.CLOSE)
            self._do("Actualizando carpetas compartidas", "set_shares", new)
        for share in shares:
            row = Gtk.Box(spacing=6)
            row.pack_start(Gtk.Label(label=f"{share.name}  →  {share.path}", xalign=0,
                                     ellipsize=2), True, True, 0)
            remove = Gtk.Button(label="Quitar")
            remove.connect("clicked", lambda _, s=share: apply([x for x in shares if x != s]))
            row.pack_end(remove, False, False, 0)
            area.add(row)
            if not windows:
                area.add(self._command_row(share.mount_command))
        if windows and shares:
            area.add(self._command_row(WINDOWS_SHARE_COMMAND))
        text = ("Instala WinFsp y las herramientas virtio-win. Después ejecuta la orden una sola vez, "
                "en PowerShell como administrador. Windows muestra una sola carpeta, como unidad Z:."
                if windows else
                "Ejecuta la orden en el invitado para ver la carpeta en /mnt.")
        area.add(Gtk.Label(label=(text if shares else "Aún no hay carpetas compartidas.")
                           + " Mientras haya alguna no se puede guardar el estado.",
                           xalign=0, wrap=True, max_width_chars=60))
        add = Gtk.Button(label="Añadir carpeta…", halign=Gtk.Align.START)
        add.connect("clicked", lambda _: self._add_share(shares, apply))
        area.add(add)
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def _add_share(self, shares, apply):
        chooser = Gtk.FileChooserNative.new("Elegir carpeta", self,
                                            Gtk.FileChooserAction.SELECT_FOLDER, "Compartir",
                                            "Cancelar")
        accepted, path = chooser.run() == Gtk.ResponseType.ACCEPT, chooser.get_filename()
        chooser.destroy()
        if not accepted:
            return
        base = name = suggest_share_name(path)
        n, used = 1, {s.name for s in shares}
        while name in used:
            n += 1
            name = f"{base[:32]}-{n}"
        apply([*shares, SharedFolder(name, path)])

    def tools_dialog(self):
        run_async(lambda: self.host.guest_tools(self.uuid), self._show_tools,
                  lambda exc: self._message(str(exc)))

    def _show_tools(self, tools):
        dialog, area = self._panel("Herramientas del invitado")
        for active, text in ((tools.spice, "Portapapeles y resolución automática"),
                             (tools.agent, "Apagado ordenado e información del sistema")):
            area.add(Gtk.Label(label=f"{'✔' if active else '✘'}  {text}: "
                               f"{'activo' if active else 'sin instalar o detenido'}", xalign=0))
        if tools.ips:
            area.add(Gtk.Label(label="Dirección IP: " + ", ".join(tools.ips), xalign=0,
                               selectable=True))
        if PRESETS[self.vm.config.os_id].windows:
            self._windows_tools(dialog, area)
        elif not (tools.spice and tools.agent):
            area.add(Gtk.Label(label="Ejecuta en el invitado la orden de su distribución:", xalign=0))
            for distro, command in TOOLS_COMMANDS.items():
                area.add(Gtk.Label(label=distro, xalign=0))
                area.add(self._command_row(command))
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def _windows_tools(self, dialog, area):
        drive = next((d for d in self.vm.config.disks if d.device == "cdrom"), None)
        iso = self.host.find_virtio_win()
        area.add(Gtk.Label(label="En Windows se instalan desde el disco virtio-win, con "
                           "«virtio-win-guest-tools.exe».", xalign=0, wrap=True, max_width_chars=60))
        if drive is None:
            area.add(Gtk.Label(label="La máquina no tiene unidad óptica.", xalign=0))
            return

        def insert(_):
            dialog.response(Gtk.ResponseType.CLOSE)
            if iso:
                self._do("Insertando herramientas", "change_media", drive.target, iso)
            else:
                self.choose_iso(drive.target)
        button = Gtk.Button(label="Insertar disco" if iso else "Elegir virtio-win.iso…")
        button.connect("clicked", insert)
        area.add(button)
        if not iso:
            area.add(Gtk.LinkButton.new_with_label(VIRTIO_WIN_URL, "Descargar virtio-win.iso"))

    def help(self):
        self._dialog(Gtk.MessageType.INFO, f"Tecla anfitrión: {HOST_NAME}",
                     "Púlsala sola para liberar el teclado y el ratón.\n\n"
                     "Con otra tecla: F pantalla completa, C modo escalado, G ajuste automático, "
                     "A ajustar ventana, E captura, P pausar, T instantánea, S guardar estado, "
                     "H apagar, R reiniciar, Supr Ctrl+Alt+Supr, Q cerrar.")

    def _on_close(self, *_):
        dialog = Gtk.Dialog(title=f"Cerrar «{self.vm.name}»", transient_for=self, modal=True)
        dialog.add_buttons("Cancelar", Gtk.ResponseType.CANCEL, "Aceptar", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        area = dialog.get_content_area()
        area.set_property("margin", 12)
        area.set_spacing(8)
        area.add(Gtk.Label(label="¿Qué quieres hacer?", xalign=0))
        group, options = None, []
        shared = bool(self.vm.config.shares)
        if shared:
            area.add(Gtk.Label(label="Guardar el estado no está disponible con carpetas compartidas.",
                               xalign=0))
        for text, method in (("Guardar el estado de la máquina", "save_state"),
                             ("Enviar la señal de apagado", "shutdown"),
                             ("Apagar la máquina", "power_off"),
                             ("Continuar en segundo plano", None)):
            group = Gtk.RadioButton.new_with_label_from_widget(group, text)
            options.append((group, method))
            area.add(group)
            if shared and method == "save_state":
                group.set_sensitive(False)
            elif shared and method == "shutdown":
                group.set_active(True)
        dialog.show_all()
        accepted = dialog.run() == Gtk.ResponseType.OK
        method = next(m for button, m in options if button.get_active())
        dialog.destroy()
        if accepted and method:
            self._do("Cerrando", method)  # la ventana se cierra al detectar que se apagó
        elif accepted:
            self._quit()
        return True


def main():
    parser = argparse.ArgumentParser(prog="boxemu.viewer")
    parser.add_argument("-c", "--connect", required=True, metavar="URI")
    parser.add_argument("uuid")
    args = parser.parse_args()
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    # Un identificador por máquina: abrirla otra vez trae al frente la misma ventana.
    app = Gtk.Application(application_id="io.boxemu.vm" + args.uuid.replace("-", ""),
                          flags=Gio.ApplicationFlags.FLAGS_NONE)

    def activate(_app):
        if app.get_active_window():
            app.get_active_window().present()
            return
        try:
            VMWindow(app, Host(args.connect), args.uuid)
        except libvirt.libvirtError as exc:
            sys.exit(f"No se pudo abrir la máquina: {exc}")
    app.connect("activate", activate)
    sys.exit(app.run([]))


if __name__ == "__main__":
    main()
