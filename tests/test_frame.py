import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QKeySequence  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QMainWindow, QVBoxLayout, QWidget  # noqa: E402

from boxemu.ui import frame  # noqa: E402

app = QApplication.instance() or QApplication([])


class LayoutTest(unittest.TestCase):
    def test_sides(self):
        self.assertEqual(frame.parse_layout("close,minimize:maximize"), (["close", "minimize"], ["maximize"]))
        self.assertEqual(frame.parse_layout("appmenu:close"), ([], ["close"]))

    def test_always_leaves_a_way_to_close(self):
        for text in ("", ":", "raro", "minimize:"):
            self.assertEqual(frame.parse_layout(text), frame.STANDARD)


class FrameTest(unittest.TestCase):
    def setUp(self):
        self.window, self.used = QMainWindow(), []
        self.addCleanup(self.window.deleteLater)
        menu = self.window.menuBar().addMenu("&Uno")
        menu.addAction("Hacer", QKeySequence("Ctrl+N"), lambda: self.used.append(1))
        body, self.bar = QWidget(), QFrame()
        row = QHBoxLayout(self.bar)
        row.addStretch()
        QVBoxLayout(body).addWidget(self.bar)
        self.window.setCentralWidget(body)
        with mock.patch.object(frame, "_desktop_setting", return_value=""):
            self.frame = frame.Frame(self.window, self.bar, row, 0)
        self.window.resize(500, 300)
        self.window.show()
        self.window.activateWindow()
        QTest.qWait(20)

    def test_switches_both_ways_while_open(self):
        for on in (True, False, True):
            self.frame.set_on(on)
            QTest.qWait(20)
            self.assertTrue(self.window.isVisible())
            self.assertEqual(self.window.size().toTuple(), (500, 300))
            self.assertEqual(bool(self.window.windowFlags() & Qt.FramelessWindowHint), on)
            self.assertEqual(self.window.menuBar().isVisible(), not on)
            self.assertEqual(self.frame.menu_button.isVisible(), on)

    def test_shortcut_works_once_in_both_modes(self):
        for on in (False, True):
            self.used.clear()
            self.frame.set_on(on)
            self.window.activateWindow()
            QTest.qWait(20)
            QTest.keyClick(self.window, Qt.Key_N, Qt.ControlModifier)
            self.assertEqual(self.used, [1])

    def test_grips_hide_when_maximized(self):
        self.frame.set_on(True)
        self.assertTrue(self.frame.rim.isVisible())
        self.frame.toggle_maximized()
        QTest.qWait(20)
        self.assertFalse(self.frame.rim.isVisible())
        self.assertFalse(any(g.isVisible() for g in self.frame.grips))


if __name__ == "__main__":
    unittest.main()
