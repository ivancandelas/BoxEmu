"""La pantalla de una máquina que se ve por VNC: dibujo, puntero, ratón y teclado son los de SpiceScreen."""
from __future__ import annotations

import sys

from PySide6.QtCore import QRect, QSize, Qt, Signal
from PySide6.QtGui import QImage, QPainter

from .. import keycodes as K
from ..vnc import STILL, Vnc
from .spice_screen import CLIENT_MOUSE, WHEEL_DOWN, WHEEL_UP, SpiceScreen

# Las que se envían desde el menú; las que pulsa el usuario ya traen su letra. Hace falta si el servidor tiene un teclado puesto.
KEYSYMS = {K.ESC: 0xFF1B, K.BACKSPACE: 0xFF08, K.CTRL: 0xFFE3, K.ALT: 0xFFE9, K.CTRL_RIGHT: 0xFFE4, K.DELETE: 0xFFFF,
           **{K.F1 + n: 0xFFBE + n for n in range(10)}}
LOCKS = {1: (0x46, 0xFF14), 2: (0x45, 0xFF7F), 4: (0x3A, 0xFFE5)}  # luz → tecla que la cambia
BUTTONS = 7  # izquierdo, central y derecho: los de los lados serían la rueda

# Fuera de Linux, Qt no da el código de X11 de la tecla.
NAMED = {Qt.Key_Return: 0xFF0D, Qt.Key_Enter: 0xFF8D, Qt.Key_Tab: 0xFF09, Qt.Key_Backtab: 0xFF09, Qt.Key_Escape: 0xFF1B,
         Qt.Key_Backspace: 0xFF08, Qt.Key_Delete: 0xFFFF, Qt.Key_Insert: 0xFF63, Qt.Key_Home: 0xFF50, Qt.Key_End: 0xFF57,
         Qt.Key_Left: 0xFF51, Qt.Key_Up: 0xFF52, Qt.Key_Right: 0xFF53, Qt.Key_Down: 0xFF54, Qt.Key_PageUp: 0xFF55,
         Qt.Key_PageDown: 0xFF56, Qt.Key_Shift: 0xFFE1, Qt.Key_Control: 0xFFE3, Qt.Key_Alt: 0xFFE9, Qt.Key_AltGr: 0xFE03,
         Qt.Key_Meta: 0xFFEB, Qt.Key_CapsLock: 0xFFE5, Qt.Key_NumLock: 0xFF7F, Qt.Key_ScrollLock: 0xFF14, Qt.Key_Menu: 0xFF67,
         **{Qt.Key(Qt.Key_F1.value + n): 0xFFBE + n for n in range(12)}}


def keysym(event) -> int:
    if sys.platform not in ("win32", "darwin"):
        return event.nativeVirtualKey()
    if sys.platform == "darwin" and event.key() in (Qt.Key_Control, Qt.Key_Meta):  # Qt llama Control a ⌘, y Meta a Control
        return 0xFFEB if event.key() == Qt.Key_Control else 0xFFE3
    if event.key() in NAMED:
        return NAMED[event.key()]
    text = event.text()
    if len(text) != 1 or not text.isprintable():  # con Ctrl llega un código de control: se usa la letra de la tecla
        text = chr(event.key()).lower() if 32 < event.key() < 256 else ""
    return 0 if not text else ord(text) if ord(text) < 256 else 0x1000000 + ord(text)


class Wire:
    """Hace de los canales «main» e «inputs» de SPICE."""

    def __init__(self, vnc: Vnc):
        self.vnc, self.leds, self.keysyms, self._at = vnc, None, {}, (0, 0)

    def get_property(self, name):
        return {"mouse-mode": CLIENT_MOUSE if self.vnc.absolute else 1, "agent-connected": False,
                "key-modifiers": -1 if self.leds is None else self.leds}[name]

    def position(self, x, y, _monitor, mask):
        self._at = x, y
        self.vnc.pointer(mask & BUTTONS, x, y)

    def motion(self, dx, dy, mask):
        self.vnc.pointer(mask & BUTTONS, STILL + dx, STILL + dy)

    def _press(self, mask):
        self.vnc.pointer(mask, *(self._at if self.vnc.absolute else (STILL, STILL)))

    def button_press(self, button, mask):
        self._press(mask & BUTTONS | {WHEEL_UP: 8, WHEEL_DOWN: 16}.get(button, 0))

    def button_release(self, _button, mask):
        self._press(mask & BUTTONS)

    def key_press(self, code):
        self.vnc.key(code, self.keysyms.get(code) or KEYSYMS.get(code, 0), True)

    def key_release(self, code):
        self.vnc.key(code, self.keysyms.get(code) or KEYSYMS.get(code, 0), False)

    def set_key_locks(self, locks):
        for light, (code, keysym) in LOCKS.items() if self.leds is not None else ():
            if (locks ^ self.leds) & light:
                self.vnc.key(code, keysym, True)
                self.vnc.key(code, keysym, False)


class VncScreen(SpiceScreen):
    _heard = Signal(object, object)

    def __init__(self, parent=None):
        super().__init__(None, parent)
        self.reason = ""  # por qué se cerró
        self.vnc = None
        self._heard.connect(self._hear, Qt.QueuedConnection)

    def open(self, sock, password, extra=b"", web=True):
        self.stop()
        self.vnc = vnc = Vnc(sock, password, lambda *news: self._post(vnc, news), extra, web)
        vnc.start()

    def _post(self, vnc, news):
        try:
            self._heard.emit(vnc, news)
        except RuntimeError:  # la ventana ya no existe
            pass

    def stop(self):
        if self.vnc:
            self.unlock_pointer()
            self.vnc.close()
        self.vnc = self.main = self.inputs = None

    leave = stop

    def monitors(self):
        return 1

    def _hear(self, vnc, news):
        if vnc is self.vnc:  # lo que quedara de una conexión anterior ya no cuenta
            getattr(self, f"_on_{news[0]}")(*news[1:])

    def _on_size(self, width, height):
        first = self.inputs is None
        self.image, self.extent = QImage(width, height, QImage.Format_RGB32), QSize(width, height)
        self.image.fill(Qt.black)
        if first:
            self.main = self.inputs = Wire(self.vnc)
        self._fix_size()
        self._update_cursor(first)
        self.resized.emit(width, height)
        if first:
            self._resize.start()  # cuando el servidor ya haya dicho si deja cambiar el tamaño
            self.opened.emit()

    def _on_rects(self, rects):
        if rects and self.image is not None:
            painter = QPainter(self.image)
            painter.setCompositionMode(QPainter.CompositionMode_Source)
            for x, y, width, height, data in rects:
                if len(data) == 2:
                    painter.end()
                    part = self.image.copy(*data, width, height)
                    painter = QPainter(self.image)
                    painter.setCompositionMode(QPainter.CompositionMode_Source)
                else:
                    part = QImage(data, width, height, width * 4, QImage.Format_RGB32)
                painter.drawImage(x, y, part)
            painter.end()
            area = QRect()  # todo de una vez: una consola por serie manda miles de trozos
            for x, y, width, height, _ in rects:
                area |= QRect(x, y, width, height)
            area &= self.image.rect()
            self._make_opaque(area)
            self.update(self._to_widget(area))
            self.painted.emit()
        if self.vnc:
            self.vnc.more()  # se pide más al terminar de pintar: así nunca se acumula

    def _on_cursor(self, width, height, x, y, pixels, mask):
        if width and height:
            image = QImage(pixels, width, height, width * 4, QImage.Format_RGB32).convertToFormat(QImage.Format_ARGB32)
            shape = QImage(mask, width, height, (width + 7) // 8, QImage.Format_Mono)
            shape.setColorTable([0, 0xFFFFFFFF])
            painter = QPainter(image)
            painter.setCompositionMode(QPainter.CompositionMode_DestinationIn)
            painter.drawImage(0, 0, shape.convertToFormat(QImage.Format_ARGB32))
            painter.end()
            self._cursor = image, min(x, width - 1), min(y, height - 1)
        self._cursor_shown = bool(width and height)
        self._update_cursor(True)

    def _on_absolute(self, _on):
        self._mouse_mode()

    def _on_leds(self, leds):
        if self.inputs:
            first, self.inputs.leds = self.inputs.leds is None, leds
            if first and self.hasFocus():
                self.sync_locks()

    def _on_closed(self, reason):
        self.reason = reason
        self._down.clear()
        self._mask = 0
        self.unlock_pointer()
        self.vnc = self.main = self.inputs = None
        self.lost.emit()

    def resize_guest(self):
        """La máquina la cambia si su sistema atiende al monitor; con la tarjeta de fábrica no suele hacerlo."""
        if self.fit_guest and self.vnc and self.inputs:
            ratio = self.devicePixelRatioF()
            self.vnc.resize(max(320, int(self.width() * ratio) & ~7), max(200, int(self.height() * ratio) & ~1))

    def keyPressEvent(self, event):
        code = K.of_event(event)
        if self.inputs and code:
            self.inputs.keysyms[code] = keysym(event)  # la letra según el teclado de este equipo
        super().keyPressEvent(event)
