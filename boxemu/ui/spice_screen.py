"""Pantalla SPICE dibujada con Qt: imagen, teclado, ratón y puntero.

Usa spice-client-glib, sin GTK. En Linux, Qt y GLib comparten el ciclo de eventos,
así que las señales de SPICE llegan en el hilo de la ventana.
"""
from __future__ import annotations

import ctypes
import math
from pathlib import Path

import gi

gi.require_version("SpiceClientGLib", "2.0")
from gi.repository import GObject, SpiceClientGLib as Spice  # noqa: E402
from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QColor, QCursor, QGuiApplication, QImage, QPainter, QPixmap  # noqa: E402
from PySide6.QtWidgets import QWidget  # noqa: E402

from .. import keycodes  # noqa: E402
from .wayland import PointerLock  # noqa: E402

BUTTONS = {Qt.LeftButton: (1, 1), Qt.MiddleButton: (2, 2), Qt.RightButton: (3, 4),
           Qt.BackButton: (6, 32), Qt.ForwardButton: (7, 64)}
WHEEL_UP, WHEEL_DOWN = 4, 5
CLIENT_MOUSE = 2
LOCKS = {"scrolllock": 1, "numlock": 2, "capslock": 4}
LEDS = Path("/sys/class/leds")
FORMATS = {32: QImage.Format_RGB32, 16: QImage.Format_RGB555, 80: QImage.Format_RGB16}


def on_signal(obj, name, callback):
    """Session y Channel tienen su propio connect(), que tapa el de las señales."""
    return GObject.Object.connect(obj, name, callback)


def lock_keys() -> int | None:
    """Bloq Mayús y demás según las luces del teclado; None si no tiene. Ni Qt ni Wayland lo dicen."""
    found = None
    for name, bit in LOCKS.items():
        for led in LEDS.glob("input*::" + name):
            try:
                found = (found or 0) | (bit if int((led / "brightness").read_text()) else 0)
            except (OSError, ValueError):
                pass
    return found


class SpiceScreen(QWidget):
    resized = Signal(int, int)  # la máquina cambió de resolución
    painted = Signal()          # llegó una parte de la imagen
    lost = Signal()             # se cerró la conexión sin pedirlo
    opened = Signal()
    clicked = Signal()
    host_key = Signal(int)      # tecla pulsada junto con la anfitriona; 0 si se pulsó sola
    hovered = Signal(int)       # altura del ratón, para la barra de pantalla completa
    mouse_mode = Signal(bool)   # la máquina pasó a manejar ella el puntero (True) o a seguir al del equipo
    dropped = Signal(list)      # archivos soltados sobre la pantalla
    gl_failed = Signal()        # la imagen llega por la gráfica y aquí no se puede mostrar

    def __init__(self, session, parent=None, monitor=0, gl=False):
        """monitor: cuál de los de la máquina se ve aquí. SPICE da un canal de imagen y otro de puntero a cada uno.

        gl: la máquina manda la imagen por la gráfica. Si no se dice, se prepara al llegar la primera, pero entonces Qt
        vuelve a crear la ventana.
        """
        super().__init__(parent)
        self.monitor = monitor
        self._sources = {}  # memoria de la imagen de cada monitor, aunque ahora no se vea
        self._frames = {}  # lo mismo, cuando la imagen llega por la gráfica
        self._sized = set()  # monitores a los que ya se les pidió una resolución
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.scaling, self.fit_guest = True, True
        self._host_down = self._host_used = self._dim = False
        self.image: QImage | None = None
        self.extent: QSize | None = None  # tamaño de lo que se ve, llegue como llegue
        self.surface = self._new_surface() if gl else None
        self._source = None  # memoria de SPICE; se copia al llegar cada cambio
        self._down: set[int] = set()
        self._mask = self._wheel = 0
        self._clicking = False
        self._cursor = None  # imagen del puntero de la máquina y su punto activo; None es la flecha normal
        self._cursor_shown, self._cursor_scale = True, 0.0
        self._cursor_at = None  # dónde lo puso la máquina; solo cuenta si lo maneja ella
        self.pointer_locked, self._lock, self._rest = False, None, [0.0, 0.0]
        self._last, self._centering = QPoint(), False
        self.setAcceptDrops(True)
        self.main = self.inputs = self.display = self.cursor_channel = None
        self._resize = QTimer(self, singleShot=True, interval=400, timeout=self.resize_guest)
        self._session, self._signals = session, []
        if session:
            self._on(session, "channel-new", self._channel)

    # --- Canales ---------------------------------------------------------------
    def _on(self, obj, name, callback):
        self._signals.append((obj, on_signal(obj, name, callback)))

    def join(self, other):
        """Muestra lo mismo que otra pantalla ya conectada, con sus mismos canales."""
        self._sources, self._frames, self._sized = other._sources, other._frames, other._sized
        for channel in self._session.get_channels():
            self._channel(None, channel)
        if self.monitor == other.monitor:
            self._cursor, self._cursor_shown, self._cursor_at = other._cursor, other._cursor_shown, other._cursor_at
            if other.image is not None:
                self._source, self.image, self.extent = other._source, other.image.copy(), other.extent
                self._fix_size()
        if self.monitor != other.monitor or self.image is None:
            self._show_source()
        self._update_cursor(True)

    def monitors(self) -> int:
        """Cuántos monitores tiene la máquina, estén o no en uso."""
        return max(1, sum(isinstance(c, Spice.DisplayChannel) for c in self._session.get_channels()))

    def show_monitor(self, number):
        if number == self.monitor:
            return
        self._release_buttons()
        self._leave_frames()
        self.monitor, self.display, self.cursor_channel = number, None, None
        self._source = self.image = self.extent = self._cursor = self._cursor_at = None
        self._cursor_shown = True
        for channel in self._session.get_channels():
            self._use(channel)
        self._show_source()
        self._update_cursor(True)
        self._resize.start()
        self.update()

    def turn_off(self, number):
        """La máquina deja de usar ese monitor y recoge sus ventanas en los demás."""
        self._sized.discard(number)
        if self.main and self.main.get_property("agent-connected"):
            self.main.update_display_enabled(number, False, True)

    def _use(self, channel):
        """Se queda con los canales de su monitor y los abre."""
        if isinstance(channel, (Spice.DisplayChannel, Spice.CursorChannel)) and \
                channel.get_property("channel-id") == self.monitor:
            if isinstance(channel, Spice.DisplayChannel):
                self.display = channel
            else:
                self.cursor_channel = channel
            channel.connect()

    @staticmethod
    def _forget(signals):
        for obj, number in signals:
            GObject.Object.disconnect(obj, number)

    def leave(self):
        """Deja de escuchar a la conexión, que sigue para las demás ventanas."""
        self.unlock_pointer()
        self._resize.stop()
        self._forget(self._signals)
        self._signals.clear()
        self._leave_frames()
        self._source = self.main = self.inputs = None

    def _channel(self, _session, channel):
        if isinstance(channel, Spice.MainChannel):
            if self.main is not None:  # reconexión: los canales de antes ya no sirven
                self._forget(self._signals[1:])
                del self._signals[1:]
            self.main = channel
            self._on(channel, "main-agent-update", lambda *_: self._resize.start())
            self._on(channel, "main-mouse-update", self._mouse_mode)
            self._on(channel, "channel-event", self._main_event)
        elif isinstance(channel, Spice.InputsChannel):
            self.inputs = channel
            self._on(channel, "channel-event", lambda _c, event: self.sync_locks()
                      if event == Spice.ChannelEvent.OPENED and self.hasFocus() else None)
            channel.connect()
        elif isinstance(channel, Spice.CursorChannel):
            self._on(channel, "cursor-set", self._cursor_set)
            self._on(channel, "cursor-reset", self._cursor_reset)
            self._on(channel, "cursor-hide", self._cursor_hidden)
            # No hay señal de «mostrar»: que se mueva es que vuelve a verse.
            self._on(channel, "cursor-move", self._cursor_moved)
            self._use(channel)
        elif isinstance(channel, Spice.DisplayChannel):
            self._on(channel, "display-primary-create", self._created)
            self._on(channel, "display-primary-destroy", self._destroyed)
            self._on(channel, "display-invalidate", self._changed)
            self._watch_frames(channel)
            self._use(channel)

    def _main_event(self, channel, event):
        if channel is not self.main:
            return
        if event == Spice.ChannelEvent.OPENED:
            self.opened.emit()
        else:
            self.inputs = self._source = None
            self._sources.clear()
            for frames in self._frames.values():
                frames.stop(GObject.Object.disconnect)
            self._frames.clear()
            self._sized.clear()
            self._down.clear()
            self._mask = 0
            self.unlock_pointer()
            self.lost.emit()

    def resize_guest(self):
        """Pide a la máquina la resolución de la ventana; lo atiende spice-vdagent."""
        if self.fit_guest and self.main and self.inputs and self.main.get_property("agent-connected"):
            ratio = self.devicePixelRatioF()
            width, height = int(self.width() * ratio) & ~7, int(self.height() * ratio) & ~1
            if self.extent is None or self.monitor and self.monitor not in self._sized or \
                    (width, height) != self.extent.toTuple():
                first = self._extent_of(0)
                if self.monitor and first and 0 not in self._sized:
                    self._ask(0, *first.toTuple(), False)  # sin decirlo, la máquina apagaría el primero
                self._ask(self.monitor, max(width, 320), max(height, 200), True)

    def _ask(self, monitor, width, height, now):
        self._sized.add(monitor)
        self.main.update_display_enabled(monitor, True, now)  # con el mismo tamaño, lo siguiente no avisa
        self.main.update_display(monitor, 0, 0, width, height, now)

    def resizeEvent(self, event):
        self._resize.start()
        super().resizeEvent(event)
        if self.surface:
            self.surface.fit()
        self._update_cursor()

    def _mine(self, channel) -> bool:
        return channel is None or channel in (self.display, self.cursor_channel)

    def _created(self, channel, fmt, width, height, stride, _shmid, data):
        kind = FORMATS.get(int(fmt))
        if kind is None or not data:
            return
        number = channel.get_property("channel-id") if channel else self.monitor
        self._sources[number] = (int(data), stride, kind, width, height)
        if number in self._frames:
            self._frames[number].active = False  # desde ahora la imagen llega por aquí
        if number == self.monitor:
            self._show_source()

    def _extent_of(self, number) -> QSize | None:
        frames = self._frames.get(number)
        if frames and frames.active:
            return frames.size
        return QSize(*self._sources[number][3:]) if number in self._sources else None

    def _show_source(self):
        if self.frames and self.frames.active:
            return self.frames_changed()
        if self.surface:
            self.surface.hide()
        self._source = self._sources.get(self.monitor)
        if self._source is None:
            return
        *_, kind, width, height = self._source
        self.image, self.extent = QImage(width, height, kind), QSize(width, height)
        self.image.fill(Qt.black)
        self._copy(QRect(0, 0, width, height))
        self._fix_size()
        self._update_cursor()
        self.resized.emit(width, height)
        self.update()

    def _destroyed(self, channel=None):
        self._sources.pop(channel.get_property("channel-id") if channel else self.monitor, None)
        if self._mine(channel):
            self._source = None  # la última imagen se queda a la vista

    def _changed(self, channel, x, y, width, height):
        if self._source is None or not self._mine(channel):
            return
        area = QRect(x, y, width, height) & self.image.rect()
        self._copy(area)
        self.update(self._to_widget(area))
        self.painted.emit()

    def _copy(self, area: QRect):
        """Copia un rectángulo: SPICE puede liberar su memoria en cualquier momento."""
        address, stride = self._source[:2]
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

    # --- Imagen por la gráfica ----------------------------------------------------------
    @property
    def frames(self):
        return self._frames.get(self.monitor)

    def _new_surface(self):
        from .gl_surface import GlSurface  # solo si hace falta: carga OpenGL
        return GlSurface(self)

    def _watch_frames(self, channel):
        """Un solo Frames por monitor, compartido con las demás ventanas de la máquina."""
        number = channel.get_property("channel-id")
        if number not in self._frames or self._frames[number].channel is not channel:
            from .gl_surface import Frames
            self._frames[number] = Frames(channel, on_signal)
        if number == self.monitor:
            self.frames.add(self)

    def _leave_frames(self):
        if self.frames:
            self.frames.remove(self)

    def frames_changed(self):
        """Llegó otra imagen, casi siempre porque cambió la resolución."""
        self.surface = self.surface or self._new_surface()
        changed = self.extent != self.frames.size
        self._source, self.image, self.extent = None, None, self.frames.size
        self.surface.show()
        if changed:
            self._fix_size()
            self._update_cursor()
            self.resized.emit(*self.extent.toTuple())
        self.update()

    def frame_drawn(self) -> bool:
        """La máquina terminó un cuadro. Falso si esta ventana no lo va a pintar."""
        self.painted.emit()
        if not self.surface or not self.surface.exposed():
            return False
        self.surface.fit()
        self.surface.update()
        return True

    def picture(self) -> QImage | None:
        """Copia de la imagen de la máquina, a su tamaño."""
        if self.surface and not self.surface.isHidden():
            return self.surface.picture()
        return self.image.copy() if self.image is not None else None

    # --- Dibujo -------------------------------------------------------------------
    def _frame(self) -> QRectF:
        """Dónde cae la imagen: centrada, sin deformar y, si cabe, punto por punto."""
        if self.extent is None:
            return QRectF()
        ratio = self.devicePixelRatioF()
        w, h = self.extent.toTuple()
        free_x, free_y = self.width() * ratio - w, self.height() * ratio - h
        # La resolución se pide en múltiplos de 8: por ese resto no se amplía, que se vería borroso.
        if not self.scaling or (-1 < free_x < 8 and free_y > -1) or (-1 < free_y < 2 and free_x > -1):
            k = 1 / ratio
        else:
            k = min(self.width() / w, self.height() / h)
        # En un punto entero de la pantalla, también con escalas como 125 %.
        origin = self.mapTo(self.window(), QPoint(0, 0))
        x = round((origin.x() + (self.width() - w * k) / 2) * ratio) / ratio - origin.x()
        y = round((origin.y() + (self.height() - h * k) / 2) * ratio) / ratio - origin.y()
        return QRectF(x, y, w * k, h * k)

    def set_scaling(self, on):
        self.scaling = on
        self._fix_size()
        self._update_cursor()

    def _fix_size(self):
        """Sin escalar, la ventana muestra barras si la imagen no cabe."""
        if self.scaling or self.extent is None:
            self.setMinimumSize(0, 0)
        else:
            k = 1 / self.devicePixelRatioF()
            self.setMinimumSize(round(self.extent.width() * k), round(self.extent.height() * k))
        self.update()

    def set_dim(self, on):
        if on != self._dim:
            self._dim = on
            self.update()

    def _place(self, area: QRect) -> QRectF:
        frame = self._frame()
        k = frame.width() / self.extent.width()
        return QRectF(frame.x() + area.x() * k, frame.y() + area.y() * k, area.width() * k, area.height() * k)

    def _to_widget(self, area: QRect) -> QRect:
        return self._place(area).toAlignedRect().adjusted(-1, -1, 1, 1)

    def to_guest(self, point) -> QPoint:
        frame = self._frame()
        k = self.extent.width() / frame.width()
        x, y = (point.x() - frame.x()) * k, (point.y() - frame.y()) * k
        return QPoint(max(0, min(self.extent.width() - 1, int(x))),
                      max(0, min(self.extent.height() - 1, int(y))))

    def update(self, *area):
        surface = self.surface if self.surface and not self.surface.isHidden() else None
        surface.update() if surface else super().update(*area)

    def exact(self, frame) -> bool:
        """¿Cada punto de la máquina cae en uno de la pantalla?"""
        return abs(frame.width() * self.devicePixelRatioF() - self.extent.width()) < 1

    def paint_over(self, painter, frame):
        """Lo que va encima de la imagen: el puntero, si lo mueve la máquina, y el atenuado."""
        spot = self._cursor_area()
        if spot:
            painter.drawImage(self._place(spot), self._cursor[0])
        if self._dim:
            painter.fillRect(frame, QColor(0, 0, 0, 128))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(event.rect(), Qt.black)
        if self.image is not None:
            frame = self._frame()
            painter.setRenderHint(QPainter.SmoothPixmapTransform, not self.exact(frame))
            painter.drawImage(frame, self.image)
            self.paint_over(painter, frame)

    # --- Puntero --------------------------------------------------------------------
    def _absolute(self) -> bool:
        return bool(self.main) and int(self.main.get_property("mouse-mode")) == CLIENT_MOUSE

    def _cursor_set(self, channel, width, height, hot_x, hot_y, rgba):
        # Los datos llegan aquí y no por la propiedad «cursor»: su descripción para Python
        # tiene los campos desplazados y daría un tamaño equivocado.
        if not rgba or not width or not height or not self._mine(channel):
            return
        raw = ctypes.string_at(int(rgba), width * height * 4)
        image = QImage(raw, width, height, width * 4, QImage.Format_RGBA8888).copy()
        self._cursor = image, min(hot_x, width - 1), min(hot_y, height - 1)
        self._cursor_shown = True
        self._update_cursor(True)

    def _cursor_reset(self, channel=None):
        if self._mine(channel):
            self._cursor, self._cursor_shown = None, True
            self._update_cursor(True)

    def _cursor_hidden(self, channel=None):
        if self._mine(channel):
            self._show_cursor(False)

    def _cursor_area(self) -> QRect | None:
        """Sitio del puntero cuando lo mueve la máquina: hay que dibujarlo dentro de la imagen."""
        if self._cursor and self._cursor_at and self._cursor_shown and self.main and not self._absolute():
            image, x, y = self._cursor
            return QRect(self._cursor_at - QPoint(x, y), image.size())

    def _cursor_moved(self, channel, x, y):
        if not self._mine(channel):
            return
        before = self._cursor_area()
        self._cursor_at = QPoint(x, y)
        self._show_cursor(True)
        for area in (before, self._cursor_area()):
            if area and self.extent is not None:
                self.update(self._to_widget(area))

    def _show_cursor(self, on):
        if on != self._cursor_shown:
            self._cursor_shown = on
            self._update_cursor(True)

    def _update_cursor(self, changed=False):
        """El puntero de la máquina, al mismo tamaño que su imagen."""
        ratio = self.devicePixelRatioF()
        frame = self._frame()
        scale = max(0.5 / ratio, frame.width() / self.extent.width()) if self.extent and frame.width() else 1 / ratio
        if changed and self.main and not self._absolute():
            self.update()  # se dibuja dentro de la imagen
        if not changed and abs(scale - self._cursor_scale) < 0.01:
            return
        self._cursor_scale = scale
        if self.pointer_locked or not self._cursor_shown:
            return self.setCursor(Qt.BlankCursor)
        if self._cursor is None:
            return self.setCursor(Qt.ArrowCursor)
        image, x, y = self._cursor
        # Wayland solo admite punteros con densidad entera y un tamaño múltiplo de ella.
        density = math.ceil(ratio)
        width, height = (max(1, round(n * scale)) for n in (image.width(), image.height()))
        if (width * density, height * density) != (image.width(), image.height()):
            image = image.scaled(width * density, height * density, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(density)
        self.setCursor(QCursor(pixmap, min(int(x * scale), width - 1), min(int(y * scale), height - 1)))

    # --- Ratón relativo ----------------------------------------------------------------
    # Sin tableta USB ni agente, la máquina solo entiende movimientos: el puntero del equipo se queda
    # fijo y oculto mientras la usa, y la tecla anfitriona lo devuelve.
    def _mouse_mode(self, *_):
        if self._absolute():
            self.unlock_pointer()
        self._update_cursor(True)
        self.mouse_mode.emit(not self._absolute())

    def lock_pointer(self):
        if self.pointer_locked or self._absolute() or not self.inputs:
            return
        if QGuiApplication.platformName().startswith("wayland"):
            self._lock = self._lock or PointerLock(self._moved)
            if not self._lock.grab(self.window().windowHandle()):
                return
        else:
            self.grabMouse()
            self._last = QCursor.pos()
            self._recenter()
        self.pointer_locked, self._rest = True, [0.0, 0.0]
        self._update_cursor(True)

    def unlock_pointer(self):
        if not self.pointer_locked:
            return
        self.pointer_locked = False
        if self._lock:
            self._lock.release()
        else:
            self.releaseMouse()
        self._release_buttons()
        self._update_cursor(True)

    def _center(self):
        return self.mapToGlobal(self.visibleRegion().boundingRect().center())

    def _recenter(self):
        self._centering = True
        QCursor.setPos(self._center())

    def _follow(self, position):
        """En X11 el puntero se mueve de verdad: se devuelve al centro antes de que llegue al borde."""
        center = self._center()
        if self._centering and (position - center).manhattanLength() < (position - self._last).manhattanLength():
            self._last, self._centering = center, False  # ya volvió: ese salto no es movimiento
        moved = position - self._last
        self._last = position
        self._moved(moved.x(), moved.y())
        away = position - center
        if not self._centering and (abs(away.x()) > self.width() // 5 or abs(away.y()) > self.height() // 5):
            self._recenter()

    def _moved(self, dx, dy):
        if not self.pointer_locked or not self.inputs:
            return
        self._rest = [self._rest[0] + dx, self._rest[1] + dy]
        x, y = (int(n) for n in self._rest)
        if x or y:
            self._rest = [self._rest[0] - x, self._rest[1] - y]
            self.inputs.motion(x, y, self._mask)

    def _release_buttons(self, held=Qt.NoButton):
        """Suelta en la máquina los botones que ya no están pulsados.

        El escritorio puede quedarse con el ratón a mitad de un clic (un permiso, la vista de actividades)
        y entonces no avisa de que se soltó. Un botón atascado deja a la máquina sin responder a los clics.
        """
        for button, (number, bit) in BUTTONS.items():
            if self._mask & bit and not held & button:
                self._mask &= ~bit
                if self.inputs:
                    self.inputs.button_release(number, self._mask)

    def leaveEvent(self, event):
        self._release_buttons(QGuiApplication.mouseButtons())
        super().leaveEvent(event)

    def mouseMoveEvent(self, event):
        self._release_buttons(event.buttons())
        if self.pointer_locked:
            if self._lock is None:
                self._follow(event.globalPosition().toPoint())
            return
        self.hovered.emit(int(event.position().y()))
        if self.inputs and self.extent is not None and self._absolute():
            p = self.to_guest(event.position())
            self.inputs.position(p.x(), p.y(), self.monitor, self._mask)

    def mousePressEvent(self, event):
        self.setFocus()
        self._clicking = True
        if not self.pointer_locked and not self._absolute():
            return  # este clic solo captura el ratón
        if event.button() in BUTTONS and self._mask & BUTTONS[event.button()][1]:
            self._release_buttons(event.buttons() & ~event.button())  # quedó pulsado de antes
        self.mouseMoveEvent(event)
        if self.inputs and event.button() in BUTTONS:
            number, bit = BUTTONS[event.button()]
            self._mask |= bit
            self.inputs.button_press(number, self._mask)

    mouseDoubleClickEvent = mousePressEvent

    def mouseReleaseEvent(self, event):
        if self.inputs and event.button() in BUTTONS and self._mask & BUTTONS[event.button()][1]:
            number, bit = BUTTONS[event.button()]
            self._mask &= ~bit
            self.inputs.button_release(number, self._mask)
        if self._clicking and not event.buttons():
            self._clicking = False
            self.clicked.emit()  # al soltar: capturar antes puede abrir un permiso que se quede con el clic

    def wheelEvent(self, event):
        self._wheel += event.angleDelta().y()
        while self.inputs and abs(self._wheel) >= 120:
            button = WHEEL_UP if self._wheel > 0 else WHEEL_DOWN
            self._wheel -= 120 if self._wheel > 0 else -120
            self.inputs.button_press(button, self._mask)
            self.inputs.button_release(button, self._mask)

    # --- Archivos soltados -----------------------------------------------------------------
    @staticmethod
    def _files(event) -> list[str]:
        return [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]

    def dragEnterEvent(self, event):
        if self._files(event):
            event.setDropAction(Qt.CopyAction)
            event.accept()

    dragMoveEvent = dragEnterEvent

    def dropEvent(self, event):
        self.dragEnterEvent(event)
        self.dropped.emit(self._files(event))

    # --- Teclado ------------------------------------------------------------------------
    def event(self, event):
        if event.type() == event.Type.ShortcutOverride:
            event.accept()  # ningún atajo de la ventana le quita teclas a la máquina
            return True
        if event.type() == event.Type.KeyPress:
            self.keyPressEvent(event)  # también Tab, que Qt usaría para cambiar de foco
            return True
        if event.type() == event.Type.DevicePixelRatioChange:  # pasó a un monitor con otra escala
            self._resize.start()
            self._fix_size()
            self._update_cursor(True)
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

    def focusInEvent(self, event):
        self.sync_locks()
        super().focusInEvent(event)

    def sync_locks(self):
        """Bloq Mayús y Bloq Num pudieron cambiar fuera de esta ventana."""
        locks = lock_keys()
        if self.inputs and locks is not None and locks != int(self.inputs.get_property("key-modifiers")):
            self.inputs.set_key_locks(locks)

    def focusOutEvent(self, event):
        self.release_keys()
        self._release_buttons()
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
