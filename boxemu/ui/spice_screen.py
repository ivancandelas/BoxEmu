"""Pantalla SPICE dibujada con Qt: imagen, teclado, ratón y puntero.

Usa spice-client-glib, sin GTK. En Linux, Qt y GLib comparten el ciclo de eventos,
así que las señales de SPICE llegan en el hilo de la ventana.
"""
from __future__ import annotations

import ctypes

import gi

gi.require_version("SpiceClientGLib", "2.0")
from gi.repository import GObject, SpiceClientGLib as Spice  # noqa: E402
from PySide6.QtCore import QPoint, QRect, QRectF, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QColor, QCursor, QImage, QPainter, QPixmap  # noqa: E402
from PySide6.QtWidgets import QWidget  # noqa: E402

from .. import keycodes  # noqa: E402

BUTTONS = {Qt.LeftButton: (1, 1), Qt.MiddleButton: (2, 2), Qt.RightButton: (3, 4),
           Qt.BackButton: (6, 32), Qt.ForwardButton: (7, 64)}
WHEEL_UP, WHEEL_DOWN = 4, 5
CLIENT_MOUSE = 2
FORMATS = {32: QImage.Format_RGB32, 16: QImage.Format_RGB555, 80: QImage.Format_RGB16}


def on_signal(obj, name, callback):
    """Session y Channel tienen su propio connect(), que tapa el de las señales."""
    return GObject.Object.connect(obj, name, callback)


class SpiceScreen(QWidget):
    resized = Signal(int, int)  # la máquina cambió de resolución
    painted = Signal()          # llegó una parte de la imagen
    lost = Signal()             # se cerró la conexión sin pedirlo
    opened = Signal()
    clicked = Signal()
    host_key = Signal(int)      # tecla pulsada junto con la anfitriona; 0 si se pulsó sola
    hovered = Signal(int)       # altura del ratón, para la barra de pantalla completa

    def __init__(self, session, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.scaling, self.fit_guest = True, True
        self._host_down = self._host_used = self._dim = False
        self.image: QImage | None = None
        self._source = None  # memoria de SPICE; se copia al llegar cada cambio
        self._down: set[int] = set()
        self._mask = self._wheel = 0
        self._pointer = QCursor(Qt.ArrowCursor)
        self.main = self.inputs = self.display = self.cursor_channel = None
        self._resize = QTimer(self, singleShot=True, interval=400, timeout=self.resize_guest)
        on_signal(session, "channel-new", self._channel)

    # --- Canales ---------------------------------------------------------------
    def _channel(self, _session, channel):
        if isinstance(channel, Spice.MainChannel):
            self.main = channel
            on_signal(channel, "main-agent-update", lambda *_: self._resize.start())
            on_signal(channel, "channel-event", self._main_event)
        elif isinstance(channel, Spice.InputsChannel):
            self.inputs = channel
            channel.connect()
        elif isinstance(channel, Spice.CursorChannel):
            self.cursor_channel = channel
            on_signal(channel, "cursor-set", self._cursor_set)
            on_signal(channel, "cursor-reset", self._cursor_reset)
            on_signal(channel, "cursor-hide", lambda *_: self.setCursor(Qt.BlankCursor))
            # No hay señal de «mostrar»: que se mueva es que vuelve a verse.
            on_signal(channel, "cursor-move", lambda *_: self.setCursor(self._pointer))
            channel.connect()
        elif isinstance(channel, Spice.DisplayChannel) and \
                channel.get_property("channel-id") == 0:
            self.display = channel
            on_signal(channel, "display-primary-create", self._created)
            on_signal(channel, "display-primary-destroy", self._destroyed)
            on_signal(channel, "display-invalidate", self._changed)
            channel.connect()

    def _main_event(self, channel, event):
        if channel is not self.main:
            return
        if event == Spice.ChannelEvent.OPENED:
            self.opened.emit()
        else:
            self.inputs = self._source = None
            self._down.clear()
            self._mask = 0
            self.lost.emit()

    def resize_guest(self):
        """Pide a la máquina la resolución de la ventana; lo atiende spice-vdagent."""
        if self.fit_guest and self.main and self.inputs and self.main.get_property("agent-connected"):
            ratio = self.devicePixelRatioF()
            width, height = int(self.width() * ratio) & ~7, int(self.height() * ratio) & ~1
            if self.image is None or (width, height) != (self.image.width(), self.image.height()):
                self.main.update_display_enabled(0, True, False)
                self.main.update_display(0, 0, 0, max(width, 320), max(height, 200), True)

    def resizeEvent(self, event):
        self._resize.start()
        super().resizeEvent(event)

    def _created(self, _channel, fmt, width, height, stride, _shmid, data):
        kind = FORMATS.get(int(fmt))
        if kind is None or not data:
            return
        self._source = (int(data), stride, kind)
        self.image = QImage(width, height, kind)
        self.image.fill(Qt.black)
        self._copy(QRect(0, 0, width, height))
        self._fix_size()
        self.resized.emit(width, height)
        self.update()

    def _destroyed(self, *_):
        self._source = None  # la última imagen se queda a la vista

    def _changed(self, _channel, x, y, width, height):
        if self._source is None:
            return
        area = QRect(x, y, width, height) & self.image.rect()
        self._copy(area)
        self.update(self._to_widget(area))
        self.painted.emit()

    def _copy(self, area: QRect):
        """Copia un rectángulo: SPICE puede liberar su memoria en cualquier momento."""
        address, stride, _kind = self._source
        if area.isEmpty():
            return
        depth, step = self.image.depth() // 8, self.image.bytesPerLine()
        target = ctypes.addressof(ctypes.c_char.from_buffer(self.image.bits()))
        if area.width() == self.image.width() and step == stride:
            ctypes.memmove(target + area.y() * step, address + area.y() * stride, area.height() * step)
        else:
            left, size = area.x() * depth, area.width() * depth
            for row in range(area.y(), area.y() + area.height()):
                ctypes.memmove(target + row * step + left, address + row * stride + left, size)
        if depth == 4:
            self._make_opaque(area)

    def _make_opaque(self, area: QRect):
        """SPICE no rellena el cuarto byte: en Wayland la ventana se vería transparente y parpadearía."""
        view = QImage(self.image.bits(), self.image.width(), self.image.height(), self.image.bytesPerLine(),
                      QImage.Format_ARGB32_Premultiplied)
        painter = QPainter(view)
        painter.setCompositionMode(QPainter.CompositionMode_DestinationOver)
        painter.fillRect(area, Qt.black)
        painter.end()

    # --- Dibujo -------------------------------------------------------------------
    def _frame(self) -> QRectF:
        """Dónde cae la imagen: centrada y sin deformar."""
        if self.image is None:
            return QRectF()
        w, h = self.image.width(), self.image.height()
        if self.scaling:
            k = min(self.width() / w, self.height() / h)
        else:
            k = 1 / self.devicePixelRatioF()
        return QRectF((self.width() - w * k) / 2, (self.height() - h * k) / 2, w * k, h * k)

    def set_scaling(self, on):
        self.scaling = on
        self._fix_size()

    def _fix_size(self):
        """Sin escalar, la ventana muestra barras si la imagen no cabe."""
        if self.scaling or self.image is None:
            self.setMinimumSize(0, 0)
        else:
            k = 1 / self.devicePixelRatioF()
            self.setMinimumSize(round(self.image.width() * k), round(self.image.height() * k))
        self.update()

    def set_dim(self, on):
        if on != self._dim:
            self._dim = on
            self.update()

    def _to_widget(self, area: QRect) -> QRect:
        frame = self._frame()
        k = frame.width() / self.image.width()
        return QRectF(frame.x() + area.x() * k, frame.y() + area.y() * k, area.width() * k,
                      area.height() * k).toAlignedRect().adjusted(-1, -1, 1, 1)

    def to_guest(self, point) -> QPoint:
        frame = self._frame()
        k = self.image.width() / frame.width()
        x, y = (point.x() - frame.x()) * k, (point.y() - frame.y()) * k
        return QPoint(max(0, min(self.image.width() - 1, int(x))),
                      max(0, min(self.image.height() - 1, int(y))))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(event.rect(), Qt.black)
        if self.image is not None:
            frame = self._frame()
            exact = abs(frame.width() * self.devicePixelRatioF() - self.image.width()) < 1
            painter.setRenderHint(QPainter.SmoothPixmapTransform, not exact)
            painter.drawImage(frame, self.image)
            if self._dim:
                painter.fillRect(frame, QColor(0, 0, 0, 128))

    # --- Puntero --------------------------------------------------------------------
    def _absolute(self) -> bool:
        return bool(self.main) and int(self.main.get_property("mouse-mode")) == CLIENT_MOUSE

    def _cursor_set(self, _channel, width, height, hot_x, hot_y, rgba):
        # Los datos llegan aquí y no por la propiedad «cursor»: su descripción para Python
        # tiene los campos desplazados y daría un tamaño equivocado.
        if not rgba or not width or not height:
            return
        raw = ctypes.string_at(int(rgba), width * height * 4)
        pixmap = QPixmap.fromImage(QImage(raw, width, height, width * 4, QImage.Format_RGBA8888))
        self._pointer = QCursor(pixmap, min(hot_x, width - 1), min(hot_y, height - 1))
        self.setCursor(self._pointer)

    def _cursor_reset(self, *_):
        self._pointer = QCursor(Qt.ArrowCursor)
        self.setCursor(self._pointer)

    def mouseMoveEvent(self, event):
        self.hovered.emit(int(event.position().y()))
        if self.inputs and self.image is not None and self._absolute():
            p = self.to_guest(event.position())
            self.inputs.position(p.x(), p.y(), 0, self._mask)

    def mousePressEvent(self, event):
        self.setFocus()
        self.clicked.emit()
        self.mouseMoveEvent(event)
        if self.inputs and event.button() in BUTTONS:
            number, bit = BUTTONS[event.button()]
            self._mask |= bit
            self.inputs.button_press(number, self._mask)

    mouseDoubleClickEvent = mousePressEvent

    def mouseReleaseEvent(self, event):
        if self.inputs and event.button() in BUTTONS:
            number, bit = BUTTONS[event.button()]
            self._mask &= ~bit
            self.inputs.button_release(number, self._mask)

    def wheelEvent(self, event):
        self._wheel += event.angleDelta().y()
        while self.inputs and abs(self._wheel) >= 120:
            button = WHEEL_UP if self._wheel > 0 else WHEEL_DOWN
            self._wheel -= 120 if self._wheel > 0 else -120
            self.inputs.button_press(button, self._mask)
            self.inputs.button_release(button, self._mask)

    # --- Teclado ------------------------------------------------------------------------
    def event(self, event):
        if event.type() == event.Type.ShortcutOverride:
            event.accept()  # ningún atajo de la ventana le quita teclas a la máquina
            return True
        if event.type() == event.Type.KeyPress:
            self.keyPressEvent(event)  # también Tab, que Qt usaría para cambiar de foco
            return True
        return super().event(event)

    def keyPressEvent(self, event):
        code = keycodes.from_evdev(event.nativeScanCode() - 8)
        if code == keycodes.CTRL_RIGHT:  # tecla anfitriona: no llega a la máquina
            if not event.isAutoRepeat():
                self._host_down, self._host_used = True, False
            return
        if self._host_down:
            self._host_used = True
            if not event.isAutoRepeat():
                self.host_key.emit(event.key())
            return
        if code and self.inputs:
            self._down.add(code)
            self.inputs.key_press(code)

    def keyReleaseEvent(self, event):
        code = keycodes.from_evdev(event.nativeScanCode() - 8)
        if code == keycodes.CTRL_RIGHT and not event.isAutoRepeat():
            if self._host_down and not self._host_used:
                self.host_key.emit(0)
            self._host_down = False
        elif code in self._down and not event.isAutoRepeat():
            self._down.discard(code)
            self.inputs.key_release(code)

    def focusOutEvent(self, event):
        self.release_keys()
        self._host_down = False
        super().focusOutEvent(event)

    def release_keys(self):
        """Para que ninguna tecla se quede pulsada en la máquina."""
        for code in self._down if self.inputs else ():
            self.inputs.key_release(code)
        self._down.clear()

    def send(self, codes):
        if not self.inputs:
            return
        for code in codes:
            self.inputs.key_press(code)
        for code in reversed(codes):
            self.inputs.key_release(code)
