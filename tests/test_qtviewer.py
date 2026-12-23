"""Ventana del visor Qt con una máquina simulada."""
import ctypes
import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QRadioButton

    from boxemu import qtviewer
    from boxemu.clipboard import TEXT, Clipboard
    from boxemu.ui.spice_screen import Spice
except (ImportError, ValueError) as exc:
    raise unittest.SkipTest(f"Falta el visor Qt: {exc}")

import libvirt

from boxemu import __version__
from boxemu.domxml import new_domain
from boxemu.ui.about import AboutDialog

app = QApplication.instance() or QApplication([])


def wait_for(done, ms=3000):
    for _ in range(ms // 10):
        if done():
            return True
        QTest.qWait(10)
    return False


class FakeHost:
    def __init__(self):
        self.calls, self.state = [], "running"
        self.config = new_domain("prueba", "linux", 512, 1)

        def lookup(_uuid):
            raise libvirt.libvirtError("sin pantalla")
        self.conn = SimpleNamespace(lookupByUUIDString=lookup)

    def get(self, _uuid):
        return SimpleNamespace(name="prueba", state=self.state, active=self.state != "off", config=self.config,
                               snapshots=0)

    def __getattr__(self, name):
        return lambda *args: self.calls.append((name, *args))


class Main:
    crlf = False

    def __init__(self):
        self.sent = []

    def get_property(self, _name):
        return True

    def agent_test_capability(self, _cap):
        return self.crlf

    def __getattr__(self, name):
        return lambda *args: self.sent.append((name, *args))


class ViewerTest(unittest.TestCase):
    def setUp(self):
        self.host = FakeHost()
        self.window = qtviewer.VMWindow(self.host, "u")
        self.window.show()

    def tearDown(self):
        self.window._quit()

    def test_host_key_runs_shortcuts(self):
        self.window._host_key(Qt.Key_S)
        self.assertTrue(wait_for(lambda: ("save_state", "u") in self.host.calls))
        self.window._host_key(Qt.Key_P)
        self.assertTrue(wait_for(lambda: ("pause", "u") in self.host.calls))
        self.window._host_key(Qt.Key_Z)  # sin atajo: no pasa nada

    def test_lost_screen_is_explained_only_while_running(self):
        self.window._disconnected()
        self.assertTrue(wait_for(self.window.notice.isVisible))
        self.window._connected()
        self.assertFalse(self.window.notice.isVisible())
        self.host.state = "off"
        self.window._disconnected()
        self.assertTrue(wait_for(lambda: not self.window.isVisible()))

    def test_enter_accepts_the_closing_dialog(self):
        def enter():
            dialog = app.activeModalWidget()
            QTest.keyClick(dialog.findChildren(QRadioButton)[0], Qt.Key_Return)
            if dialog.isVisible():
                dialog.reject()
        QTimer.singleShot(100, enter)
        self.window.close()
        self.assertTrue(wait_for(lambda: ("save_state", "u") in self.host.calls))

    def test_about(self):
        text = AboutDialog(self.window).text.text()
        for part in (__version__, "Ivan Candelas", "Sponsored by <b>Nexus Core", "github.com/ivancandelas/BoxEmu"):
            self.assertIn(part, text)


class ClipboardTest(unittest.TestCase):
    def setUp(self):
        self.shared = Clipboard(Spice.Session(), QApplication.clipboard())
        self.main = self.shared.main = Main()

    def test_text_goes_to_the_machine_only_when_pasted(self):
        QApplication.clipboard().setText("uno\ndos")
        self.assertEqual(self.main.sent, [("clipboard_selection_grab", 0, [TEXT])])
        self.main.crlf = True
        self.assertTrue(self.shared._requested(self.main, 0, TEXT))
        self.assertEqual(self.main.sent[-1], ("clipboard_selection_notify", 0, TEXT, b"uno\r\ndos"))
        self.assertFalse(self.shared._requested(self.main, 1, TEXT))  # la selección con el ratón no se comparte
        self.shared.enabled = False
        self.assertFalse(self.shared._requested(self.main, 0, TEXT))

    def test_text_from_the_machine_is_not_sent_back(self):
        types = (ctypes.c_uint32 * 2)(2, TEXT)
        self.assertTrue(self.shared._grabbed(self.main, 0, ctypes.addressof(types), 2))
        self.assertEqual(self.main.sent, [("clipboard_selection_request", 0, TEXT)])
        self.assertTrue(self.shared._grabbed(self.main, 0, [TEXT], 1))  # otra forma en que pueden llegar
        self.main.sent.pop()
        data = ctypes.create_string_buffer("añil".encode())
        self.shared._received(self.main, 0, TEXT, ctypes.addressof(data), 5)
        self.assertEqual((QApplication.clipboard().text(), len(self.main.sent)), ("añil", 1))


if __name__ == "__main__":
    unittest.main()
