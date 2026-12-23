"""Ventana del visor Qt con una máquina simulada."""
import ctypes
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtCore import QMimeData, QSettings, Qt, QTimer
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QCheckBox, QLabel, QMenu, QRadioButton

    from boxemu import qtviewer
    from boxemu.clipboard import AGENT_CRLF, BMP, BOTH, JPEG, OFF, PNG, TEXT, TO_GUEST, TO_HOST, Clipboard
    from boxemu.ui.spice_screen import GObject, Spice
except (ImportError, ValueError) as exc:
    raise unittest.SkipTest(f"Falta el visor Qt: {exc}")

import libvirt

from boxemu import __version__
from boxemu.domxml import new_domain
from boxemu.i18n import tr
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
    crlf, clipboard = False, True

    def __init__(self):
        self.sent = []

    def get_property(self, _name):
        return True

    def agent_test_capability(self, cap):
        return self.crlf if cap == AGENT_CRLF else self.clipboard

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

    def test_clipboard_choice_is_kept_per_machine(self):
        with tempfile.TemporaryDirectory() as folder:
            self.window.settings = QSettings(folder + "/a.ini", QSettings.IniFormat)
            menu = QMenu()
            self.window._fill_clipboard(menu)
            self.assertEqual([a.isChecked() for a in menu.actions()], [False, False, False, True])
            menu.actions()[1].trigger()
            self.assertEqual(self.window.clipboard.mode, TO_GUEST)
            for saved, expected in ((None, TO_GUEST), (False, OFF), (True, BOTH), ("raro", OFF)):
                if saved is not None:
                    self.window.settings.setValue("clipboard/u", saved)
                self.window.settings.sync()
                with mock.patch.object(qtviewer, "QSettings",
                                       lambda *_: QSettings(folder + "/a.ini", QSettings.IniFormat)):
                    other = qtviewer.VMWindow(self.host, "u")
                self.assertEqual(other.clipboard.mode, expected)
                other._quit()

    def test_mouse_capture_is_explained(self):
        self.window.screen.main = SimpleNamespace(get_property=lambda _n: 1)
        self.window.screen.inputs = Main()
        self.window._mouse_mode(True)
        self.window._mouse_mode(False)
        self.assertFalse(self.window._mouse_hint.isActive())
        self.window._mouse_mode(True)
        self.assertTrue(self.window._mouse_hint.isActive())
        self.window._explain_mouse()
        self.assertEqual(self.window.status.text(), tr("Click the display to use the mouse in the machine."))
        self.window._clicked()
        self.assertIn(qtviewer.HOST_NAME, self.window.status.text())
        self.window._host_key(0)
        self.assertFalse(self.window.screen.pointer_locked)
        self.window.screen.inputs = None

    def test_second_window_shares_the_machine(self):
        first = self.window
        memory = ctypes.create_string_buffer(b"\x10\x20\x30\x00" * 64 * 64)
        first.screen._created(None, 32, 64, 64, 256, 0, ctypes.addressof(memory))
        second = first.new_window()
        third = second.new_window()
        self.assertIs(second.session, first.session)
        self.assertIn("prueba (3)", third.windowTitle())
        self.assertEqual(second.screen.image.pixelColor(5, 5), QColor(0x30, 0x20, 0x10))
        self.assertEqual([w.screen.fit_guest for w in first.group], [True, False, False])
        second.fit_act.setChecked(True)  # solo una decide la resolución
        self.assertEqual([w.screen.fit_guest for w in first.group], [False, True, False])
        second.close()  # sin preguntar: la máquina sigue en la primera
        self.assertEqual((first.group, first.isVisible(), second.screen._signals), ([first, third], True, []))
        first._quit()
        self.assertFalse(third.isVisible())
        self.assertEqual(self.host.calls, [])

    def test_files(self):
        self.window.send_files(["/tmp"])
        self.assertEqual(self.window.status.text(), tr("Only files can be sent, not folders."))
        self.window.send_files([__file__])  # sin agente
        self.assertEqual(self.window.status.text(), tr("To send files, log in to the machine and install its guest tools."))
        main = self.window.transfers.main = Main()
        self.window.send_files([__file__, "/tmp"])
        self.assertEqual([f.get_path() for f in main.sent[0][1]], [os.path.abspath(__file__)])
        self.window.send_files([__file__])  # de uno en uno
        self.assertEqual(self.window.status.text(), tr("Wait for the current files to finish."))
        self.assertEqual(len(main.sent), 1)
        task = SimpleNamespace(file_copy_finish=mock.Mock(side_effect=OSError("disco lleno")))
        main.sent[0][-1](task, None)
        self.assertIn("disco lleno", self.window.status.text())
        self.window.send_files([__file__])
        self.window.transfers._give_up()
        self.assertTrue(main.sent[1][3].is_cancelled())
        main.sent[1][-1](task, None)  # si contesta tarde, ya no cuenta
        self.assertIn(tr("the machine does not answer. Log in to it and try again."), self.window.status.text())

    def test_usb_list_is_live(self):
        class Manager(GObject.Object):
            __gsignals__ = {n: (GObject.SignalFlags.RUN_FIRST, None, ()) for n in ("device-added", "device-removed")}
            devices = []

            def get_devices(self):
                return self.devices

            def is_device_connected(self, _device):
                return False
        manager = Manager()
        with mock.patch.object(self.window, "_usb_slots", lambda: True), \
                mock.patch.object(Spice.UsbDeviceManager, "get", lambda _s: manager):
            self.window.usb_dialog()
        dialog = app.activeModalWidget()
        self.assertTrue(any(tr("No USB devices connected.") == x.text() for x in dialog.findChildren(QLabel)))
        manager.devices = [SimpleNamespace(get_description=lambda _f: "Memoria de prueba")]
        GObject.Object.emit(manager, "device-added")
        self.assertEqual([b.text() for b in dialog.findChildren(QCheckBox)], ["Memoria de prueba"])
        dialog.reject()
        GObject.Object.emit(manager, "device-removed")  # cerrado: ya no escucha

    def test_about(self):
        text = AboutDialog(self.window).text.text()
        for part in (__version__, "Ivan Candelas", "Sponsored by <b>Nexus Core", "github.com/ivancandelas/BoxEmu"):
            self.assertIn(part, text)


class ClipboardTest(unittest.TestCase):
    def setUp(self):
        self.shared = Clipboard(Spice.Session(), QApplication.clipboard())
        self.main = self.shared.main = Main()

    def test_waits_until_the_agent_is_ready(self):
        self.main.clipboard = False
        QApplication.clipboard().setText("pronto")
        self.assertEqual(self.main.sent, [])
        self.main.clipboard = True
        self.shared.offer()
        self.assertEqual(self.main.sent, [("clipboard_selection_grab", 0, [TEXT])])

    def test_text_goes_to_the_machine_only_when_pasted(self):
        QApplication.clipboard().setText("uno\ndos")
        self.assertEqual(self.main.sent, [("clipboard_selection_grab", 0, [TEXT])])
        self.main.crlf = True
        self.assertTrue(self.shared._requested(self.main, 0, TEXT))
        self.assertEqual(self.main.sent[-1], ("clipboard_selection_notify", 0, TEXT, b"uno\r\ndos"))
        self.assertFalse(self.shared._requested(self.main, 1, TEXT))  # la selección con el ratón no se comparte
        self.shared.mode = OFF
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

    def test_direction(self):
        for mode, out, back in ((OFF, 0, False), (TO_GUEST, 1, False), (TO_HOST, 0, True), (BOTH, 1, True)):
            with self.subTest(mode):
                self.shared.mode = mode
                self.main.sent.clear()
                QApplication.clipboard().setText("equipo " + mode)
                self.assertEqual(len(self.main.sent), out)
                self.assertEqual(self.shared._requested(self.main, 0, TEXT), bool(out))
                self.assertEqual(self.shared._grabbed(self.main, 0, [TEXT], 1), back)
                self.shared._received(self.main, 0, TEXT, b"maquina", 7)
                self.assertEqual(QApplication.clipboard().text(), "maquina" if back else "equipo " + mode)

    def test_image_goes_to_the_machine(self):
        image = QImage(20, 10, QImage.Format_RGB32)
        image.fill(QColor("red"))
        QApplication.clipboard().setImage(image)
        self.assertEqual(self.main.sent, [("clipboard_selection_grab", 0, [PNG, BMP])])
        for kind, name in ((PNG, "PNG"), (BMP, "BMP")):
            self.assertTrue(self.shared._requested(self.main, 0, kind))
            got = QImage.fromData(self.main.sent[-1][3], name)
            self.assertEqual((got.width(), got.pixelColor(3, 3)), (20, QColor("red")))
        self.assertFalse(self.shared._requested(self.main, 0, JPEG))  # no se ofreció
        content = QMimeData()
        content.setData("image/png", b"tal cual")
        QApplication.clipboard().setMimeData(content)
        self.shared._requested(self.main, 0, PNG)
        self.assertEqual(self.main.sent[-1][3], b"tal cual")

    def test_text_and_image_from_the_machine(self):
        self.shared._grabbed(self.main, 0, [BMP, PNG, TEXT], 3)
        self.shared._received(self.main, 0, TEXT, b"hola", 4)
        self.shared._received(self.main, 0, BMP, b"x", 1)  # no se pidió
        self.shared._received(self.main, 0, PNG, b"datos", 5)
        self.assertEqual(self.main.sent, [("clipboard_selection_request", 0, TEXT),
                                          ("clipboard_selection_request", 0, PNG)])
        data = QApplication.clipboard().mimeData()
        self.assertEqual((data.text(), bytes(data.data("image/png"))), ("hola", b"datos"))


if __name__ == "__main__":
    unittest.main()
