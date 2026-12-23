"""Pantalla SPICE en Qt, con canales simulados: no hace falta ninguna máquina."""
import ctypes
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
    from PySide6.QtGui import QColor, QFocusEvent, QKeyEvent, QWheelEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from boxemu.ui.spice_screen import GObject, Spice, SpiceScreen
except (ImportError, ValueError) as exc:
    raise unittest.SkipTest(f"Falta el visor Qt: {exc}")

from boxemu import keycodes

app = QApplication.instance() or QApplication([])


class Inputs:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *args: self.calls.append((name, *args))


class Main:
    mode = 2

    def get_property(self, _name):
        return self.mode


class ScreenTest(unittest.TestCase):
    def setUp(self):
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

    def test_keycodes(self):
        self.assertEqual([keycodes.from_evdev(c) for c in (1, 30, 86, 103, 97, 111, 0, 84, 500)],
                         [1, 30, 86, 0x148, keycodes.CTRL_RIGHT, keycodes.DELETE, 0, 0, 0])


if __name__ == "__main__":
    unittest.main()
