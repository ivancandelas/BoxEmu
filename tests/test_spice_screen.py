"""Pantalla SPICE en Qt, con canales simulados: no hace falta ninguna máquina."""
import ctypes
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtCore import QEvent, QMimeData, QPoint, QPointF, QRect, Qt, QUrl
    from PySide6.QtGui import QColor, QDropEvent, QFocusEvent, QKeyEvent, QMouseEvent, QWheelEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from boxemu.ui import spice_screen
    from boxemu.ui.spice_screen import GObject, Spice, SpiceScreen
except (ImportError, ValueError) as exc:
    raise unittest.SkipTest(f"Falta el visor Qt: {exc}")

from boxemu import keycodes, spice

if not spice.AVAILABLE:
    raise unittest.SkipTest("falta la biblioteca de SPICE")

app = QApplication.instance() or QApplication([])


LOCK_KEYS = spice_screen.lock_keys
SHARP = """
import ctypes
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget
from boxemu.ui.spice_screen import Spice, SpiceScreen
app = QApplication([])
window = QWidget()
column = QVBoxLayout(window, spacing=0)
column.setContentsMargins(0, 0, 0, 0)
label = QLabel()
label.setFixedHeight(25)
column.addWidget(label)
screen = SpiceScreen(Spice.Session())
column.addWidget(screen, 1)
window.resize(643, 431)
window.show()
ratio = window.devicePixelRatioF()
w, h = int(screen.width() * ratio) & ~7, int(screen.height() * ratio) & ~1
row = b"\\0\\0\\0\\0\\xff\\xff\\xff\\xff" * (w // 2)
memory = ctypes.create_string_buffer((row + row[4:] + row[:4]) * (h // 2))
screen._created(None, 32, w, h, w * 4, 0, ctypes.addressof(memory))
shot = window.grab().toImage()
frame = screen._frame()
x = round(frame.x() * ratio)
y = round((frame.y() + screen.y()) * ratio)
exact = all(shot.pixelColor(x + i, y + j).red() == (255 if (i + j) % 2 else 0)
            for j in (*range(20), *range(h - 20, h)) for i in range(w))
rgba = ctypes.create_string_buffer(b"\\xff\\0\\0\\xff" * 24 * 32)
screen._cursor_set(None, 24, 32, 8, 7, ctypes.addressof(rgba))
cursor = screen.cursor()
size = cursor.pixmap().deviceIndependentSize() * ratio
near = lambda a, b: b if abs(a - b) <= ratio else a
print(exact, (near(size.width(), 24), near(size.height(), 32)),
      (near(cursor.hotSpot().x() * ratio, 8), near(cursor.hotSpot().y() * ratio, 7)))
"""


class Inputs:
    def __init__(self):
        self.calls, self.locks = [], 0

    def get_property(self, _name):
        return self.locks

    def __getattr__(self, name):
        return lambda *args: self.calls.append((name, *args))


class Main:
    mode = 2
    update_display_enabled = update_display = lambda *_: None

    def get_property(self, _name):
        return self.mode


class ScreenTest(unittest.TestCase):
    def setUp(self):
        leds = mock.patch.object(spice_screen, "lock_keys", lambda: None)
        leds.start()
        self.addCleanup(leds.stop)
        self.session = Spice.Session()
        self.screen = SpiceScreen(self.session)
        self.inputs, self.screen.main = Inputs(), Main()
        self.screen.inputs = self.inputs
        self.memory = ctypes.create_string_buffer(b"\x10\x20\x30\x00" * 800 * 600)
        self.screen._created(None, 32, 800, 600, 3200, 0, ctypes.addressof(self.memory))
        self.screen.resize(1000, 600)  # la imagen queda centrada: 100 px a cada lado
        self.screen.show()
        self.inputs.calls.clear()

    def tearDown(self):
        self.screen.close()

    def key(self, kind, evdev, repeat=False):
        QApplication.sendEvent(self.screen, QKeyEvent(kind, 0, Qt.NoModifier, evdev + 8, 0, 0, "",
                                                      repeat))

    def test_image_copies_only_what_changed(self):
        self.assertEqual(self.screen.image.pixelColor(5, 5), QColor(0x30, 0x20, 0x10))
        ctypes.memset(self.memory, 0xFF, len(self.memory))
        self.screen._changed(None, 10, 20, 30, 40)
        color = self.screen.image.pixelColor
        self.assertEqual([color(*p).red() for p in ((9, 20), (10, 20), (39, 59), (40, 59), (10, 60))],
                         [0x30, 0xFF, 0xFF, 0x30, 0x30])
        self.screen._changed(None, 790, 590, 100, 100)  # se sale: se recorta
        self.screen._destroyed()
        self.screen._changed(None, 0, 0, 800, 600)  # sin memoria no se toca nada
        self.assertEqual(color(5, 5).red(), 0x30)

    def test_image_is_always_opaque(self):
        def pixels():  # los cuatro bytes: azul, verde, rojo y opacidad
            data = bytes(self.screen.image.bits())
            return {data[i:i + 4] for i in range(0, len(data), 4)}
        self.assertEqual(pixels(), {b"\x10\x20\x30\xff"})
        ctypes.memset(self.memory, 0xF0, len(self.memory))
        self.screen._changed(None, 10, 20, 30, 40)
        self.assertEqual(pixels(), {b"\x10\x20\x30\xff", b"\xf0\xf0\xf0\xff"})

    def test_pointer(self):
        channel = GObject.new(Spice.CursorChannel, **{"spice-session": self.session, "channel-id": 0,
                                                      "channel-type": 4})
        channel.connect = lambda: None
        self.screen._channel(None, channel)
        rgba = ctypes.create_string_buffer(b"\xff\x00\x00\xff" * 24 * 32)
        self.screen._cursor_set(channel, 24, 32, 8, 7, ctypes.addressof(rgba))
        cursor = self.screen.cursor()
        self.assertEqual((cursor.pixmap().size().toTuple(), cursor.hotSpot().toTuple()), ((24, 32), (8, 7)))
        self.assertEqual(cursor.pixmap().toImage().pixelColor(20, 30), QColor("red"))
        GObject.Object.emit(channel, "cursor-hide")
        self.assertEqual(self.screen.cursor().shape(), Qt.BlankCursor)
        GObject.Object.emit(channel, "cursor-move", 5, 5)
        self.assertEqual(self.screen.cursor().pixmap().size().toTuple(), (24, 32))
        GObject.Object.emit(channel, "cursor-reset")
        self.assertEqual(self.screen.cursor().shape(), Qt.ArrowCursor)

    def test_dimmed_image_is_still_visible(self):
        self.screen.set_dim(True)
        color = self.screen.grab().toImage().pixelColor(500, 300)
        self.assertTrue(0x10 <= color.red() <= 0x20, color.name())

    def test_click_goes_to_the_right_place(self):
        QTest.mouseClick(self.screen, Qt.LeftButton, pos=QPoint(500, 300))
        self.assertEqual(self.inputs.calls, [("position", 400, 300, 0, 0), ("button_press", 1, 1),
                                             ("button_release", 1, 0)])
        self.assertEqual(self.screen.to_guest(QPointF(5, 5)), QPoint(0, 5))  # franja negra
        self.assertEqual(self.screen._to_widget(QRect(0, 0, 800, 600)), QRect(99, -1, 802, 602))

    def test_drag_keeps_the_button(self):
        QTest.mousePress(self.screen, Qt.RightButton, pos=QPoint(200, 100))
        QTest.mouseMove(self.screen, QPoint(300, 100))
        QTest.mouseRelease(self.screen, Qt.RightButton, pos=QPoint(300, 100))
        self.assertIn(("position", 200, 100, 0, 4), self.inputs.calls)
        self.assertEqual(self.inputs.calls[-1], ("button_release", 3, 0))

    def test_button_is_not_left_pressed(self):
        """El escritorio se queda con el ratón a mitad de un clic y no avisa de que se soltó."""
        def mouse(kind, button, held, x=500):
            QApplication.sendEvent(self.screen, QMouseEvent(kind, QPointF(x, 300), QPointF(x, 300), button, held,
                                                            Qt.NoModifier))
        press, release = ("button_press", 1, 1), ("button_release", 1, 0)
        back = {"se mueve": lambda: mouse(QEvent.MouseMove, Qt.NoButton, Qt.NoButton, 510),
                "sale": lambda: QApplication.sendEvent(self.screen, QEvent(QEvent.Leave)),
                "pierde el foco": lambda: QApplication.sendEvent(self.screen, QFocusEvent(QEvent.FocusOut)),
                "pulsa otra vez": lambda: mouse(QEvent.MouseButtonPress, Qt.LeftButton, Qt.LeftButton)}
        for name, action in back.items():
            with self.subTest(name):
                self.screen._mask = 0
                self.inputs.calls.clear()
                mouse(QEvent.MouseButtonPress, Qt.LeftButton, Qt.LeftButton)
                action()
                clicks = [c for c in self.inputs.calls if c[0] != "position"]
                self.assertEqual(clicks, [press, release] + ([press] if name == "pulsa otra vez" else []))
        self.assertTrue(self.screen._mask)  # y con el botón pulsado de verdad, arrastrar no lo suelta
        mouse(QEvent.MouseMove, Qt.NoButton, Qt.LeftButton, 520)
        self.assertTrue(self.screen._mask)

    def test_capture_waits_for_the_release(self):
        order = []
        self.screen.clicked.connect(lambda: order.append(len(self.inputs.calls)))
        QTest.mousePress(self.screen, Qt.LeftButton, pos=QPoint(500, 300))
        self.assertEqual(order, [])
        QTest.mouseRelease(self.screen, Qt.LeftButton, pos=QPoint(500, 300))
        self.assertEqual((order, self.inputs.calls[-1]), ([len(self.inputs.calls)], ("button_release", 1, 0)))

    def display(self, number):
        channel = GObject.new(Spice.DisplayChannel, **{"spice-session": self.session, "channel-id": number,
                                                       "channel-type": 2})
        channel.connect = lambda: None
        self.screen._channel(None, channel)
        return channel

    def test_each_screen_shows_its_monitor(self):
        channels = [self.display(0), self.display(1)]
        second = ctypes.create_string_buffer(b"\xff\xff\xff\x00" * 400 * 300)
        self.screen._created(channels[0], 32, 800, 600, 3200, 0, ctypes.addressof(self.memory))
        self.screen._created(channels[1], 32, 400, 300, 1600, 0, ctypes.addressof(second))
        self.assertEqual(self.screen.image.width(), 800)  # el otro monitor no se cuela
        ctypes.memset(self.memory, 0x55, len(self.memory))
        self.screen._changed(channels[1], 0, 0, 400, 300)
        self.assertEqual(self.screen.image.pixelColor(5, 5).red(), 0x30)
        with mock.patch.object(Spice.Session, "get_channels", lambda _s: channels, create=True):
            self.assertEqual(self.screen.monitors(), 2)
            self.screen.show_monitor(1)
            self.assertEqual((self.screen.image.width(), self.screen.image.pixelColor(5, 5).red()), (400, 0xFF))
            QTest.mouseMove(self.screen, QPoint(500, 300))
            self.assertEqual([c[3] for c in self.inputs.calls if c[0] == "position"][-1:], [1])
            self.screen._destroyed(channels[0])
            self.screen.show_monitor(0)
        self.assertIsNone(self.screen.image)  # ya no existe esa imagen: no se lee memoria liberada

    def test_second_monitor_does_not_turn_off_the_first(self):
        asked = []
        main = self.screen.main = mock.Mock()
        main.get_property.return_value = 1
        main.update_display_enabled.side_effect = lambda *a: asked.append(a)
        main.update_display.side_effect = lambda *a: asked.append(a)
        self.screen._sources[0] = self.screen._source
        self.screen.monitor = 1
        self.screen.resize_guest()
        self.assertEqual(asked, [(0, True, False), (0, 0, 0, 800, 600, False), (1, True, True),
                                 (1, 0, 0, 1000, 600, True)])
        self.screen.turn_off(1)
        self.assertEqual(asked[-1], (1, False, True))

    def test_picture_from_the_graphics_card(self):
        """Cada cuadro se confirma una sola vez, aunque haya varias ventanas, tapadas o cerradas."""
        channel = self.display(0)
        done, image = [], mock.Mock(fd=5, width=640, height=480)
        channel.gl_draw_done = lambda: done.append(1)
        channel.get_gl_scanout = lambda: image
        frames = self.screen.frames
        other = SpiceScreen(self.session)
        other._frames = self.screen._frames
        frames.add(other)
        with mock.patch.object(SpiceScreen, "_new_surface", lambda _s: mock.Mock(isHidden=lambda: False)):
            frames._changed()
        self.assertEqual((self.screen.extent.toTuple(), self.screen.image, other.extent.toTuple()), ((640, 480), None, (640, 480)))
        self.assertEqual(self.screen.to_guest(QPointF(100 + 400, 300)), QPoint(320, 240))
        for screen in (self.screen, other):
            screen.surface.exposed.return_value = True
        frames._draw()
        frames.painted(self.screen)
        self.assertEqual(done, [])  # falta la otra
        frames.painted(other)
        frames.painted(other)
        self.assertEqual(done, [1])
        other.surface.exposed.return_value = False  # minimizada: no se la espera
        frames._draw()
        frames.painted(self.screen)
        self.assertEqual(done, [1, 1])
        self.screen.surface.exposed.return_value = False
        frames._draw()  # nadie pinta: la máquina sigue, más despacio
        self.assertEqual(done, [1, 1])
        QTest.qWait(200)
        self.assertEqual(done, [1, 1, 1])
        other.surface.exposed.return_value = True
        frames._draw()
        other.leave()  # se cierra a mitad de un cuadro
        self.assertEqual(done, [1, 1, 1, 1])
        image.fd = -1  # la máquina apaga la pantalla: se queda la última imagen
        frames._changed()
        self.assertEqual(self.screen.extent.toTuple(), (640, 480))
        self.screen._created(channel, 32, 800, 600, 3200, 0, ctypes.addressof(self.memory))
        self.screen.surface.hide.assert_called_once()
        self.screen.surface.isHidden = lambda: True
        self.assertEqual((self.screen.extent.toTuple(), self.screen.picture().width()), ((800, 600), 800))
        frames._draw()
        self.screen._main_event(self.screen.main, None)  # conexión perdida con un cuadro pendiente
        QTest.qWait(200)
        self.assertEqual((done, self.screen.frames), ([1, 1, 1, 1], None))

    def test_wheel_adds_up_small_steps(self):
        for _ in range(4):
            QApplication.sendEvent(self.screen, QWheelEvent(
                QPointF(500, 300), QPointF(500, 300), QPoint(), QPoint(0, -60), Qt.NoButton,
                Qt.NoModifier, Qt.NoScrollPhase, False))
        self.assertEqual(self.inputs.calls, [("button_press", 5, 0), ("button_release", 5, 0)] * 2)

    def test_keys(self):
        self.key(QEvent.KeyPress, 15)  # Tab llega a la máquina
        self.key(QEvent.KeyRelease, 15)
        self.key(QEvent.KeyPress, 125)  # Super
        self.key(QEvent.KeyRelease, 125, repeat=True)  # repetición: sigue pulsada
        self.key(QEvent.KeyPress, 125, repeat=True)
        QApplication.sendEvent(self.screen, QFocusEvent(QEvent.FocusOut))  # se suelta sola
        self.assertEqual(self.inputs.calls, [
            ("key_press", 15), ("key_release", 15), ("key_press", 0x15B), ("key_press", 0x15B),
            ("key_release", 0x15B)])

    def test_lock_keys_follow_the_computer(self):
        self.inputs.locks = 2
        with mock.patch.object(spice_screen, "lock_keys", lambda: 6):
            QApplication.sendEvent(self.screen, QFocusEvent(QEvent.FocusIn))
        with mock.patch.object(spice_screen, "lock_keys", lambda: 2):  # ya coinciden
            QApplication.sendEvent(self.screen, QFocusEvent(QEvent.FocusIn))
        self.assertEqual(self.inputs.calls, [("set_key_locks", 6)])

    def test_lock_keys_are_read_from_the_leds(self):
        with tempfile.TemporaryDirectory() as folder:
            with mock.patch.object(spice_screen, "LEDS", Path(folder)):
                self.assertIsNone(LOCK_KEYS())
                for name, value in (("input3::capslock", "1"), ("input3::numlock", "0"), ("input9::numlock", "1")):
                    (Path(folder) / name).mkdir()
                    (Path(folder) / name / "brightness").write_text(value + "\n")
                self.assertEqual(LOCK_KEYS(), 6)

    def test_mouse_without_tablet(self):
        self.screen.main.mode = 1
        QTest.mouseClick(self.screen, Qt.LeftButton, pos=QPoint(500, 300))
        self.assertEqual(self.inputs.calls, [])  # sin capturar, ni clics ni movimientos
        self.screen.lock_pointer()
        self.assertTrue(self.screen.pointer_locked)
        self.assertEqual(self.screen.cursor().shape(), Qt.BlankCursor)
        self.inputs.calls.clear()
        for _ in range(3):
            self.screen._moved(0.5, -2.5)  # no se pierden las fracciones
        self.assertEqual([sum(c[i] for c in self.inputs.calls) for i in (1, 2)], [1, -7])
        self.inputs.calls.clear()
        QTest.mousePress(self.screen, Qt.LeftButton, pos=QPoint(500, 300))
        self.screen.unlock_pointer()  # con un botón pulsado: se suelta
        QTest.mouseRelease(self.screen, Qt.LeftButton, pos=QPoint(500, 300))
        self.assertEqual([c for c in self.inputs.calls if c[0] != "motion"],
                         [("button_press", 1, 1), ("button_release", 1, 0)])
        self.assertEqual(self.screen.cursor().shape(), Qt.ArrowCursor)
        self.screen.lock_pointer()
        rgba = ctypes.create_string_buffer(b"\xff\x00\x00\xff" * 10 * 10)
        self.screen._cursor_set(None, 10, 10, 2, 2, ctypes.addressof(rgba))
        self.screen._cursor_moved(None, 402, 302)  # la máquina dice dónde está su puntero
        color = self.screen.grab().toImage().pixelColor
        self.assertEqual([color(*p) == QColor("red") for p in ((499, 300), (500, 300), (509, 309), (510, 310))],
                         [False, True, True, False])
        self.screen.main.mode = 2  # la máquina ya tiene tableta
        self.screen._mouse_mode()
        self.assertFalse(self.screen.pointer_locked)
        self.assertNotEqual(self.screen.grab().toImage().pixelColor(505, 305), QColor("red"))

    def test_dropped_files(self):
        got, mime = [], QMimeData()
        self.screen.dropped.connect(got.append)
        mime.setUrls([QUrl.fromLocalFile("/tmp/a.txt"), QUrl("https://example.org/b")])
        self.screen.dropEvent(QDropEvent(QPointF(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))
        self.assertEqual(got, [["/tmp/a.txt"]])

    def test_sharp_at_any_scale(self):
        """Un tablero de puntos negros y blancos debe llegar intacto a la pantalla."""
        jobs = [subprocess.Popen([sys.executable, "-c", SHARP], env={**os.environ, "QT_SCALE_FACTOR": scale},
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for scale in ("1", "1.25", "1.5", "2")]
        for job in jobs:
            out, err = job.communicate(timeout=60)
            self.assertEqual(out.strip(), "True (24, 32) (8, 7)", err)

    def test_keycodes(self):
        self.assertEqual([keycodes.from_evdev(c) for c in (1, 30, 86, 103, 97, 111, 0, 84, 500)],
                         [1, 30, 86, 0x148, keycodes.CTRL_RIGHT, keycodes.DELETE, 0, 0, 0])


if __name__ == "__main__":
    unittest.main()
