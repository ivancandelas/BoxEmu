"""Ventana del visor Qt con una máquina simulada."""
import ctypes
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtCore import QMimeData, QSettings, Qt, QTimer
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QCheckBox, QLabel, QMenu, QRadioButton

    from boxemu import file_transfer, qtviewer
    from boxemu.clipboard import AGENT_CRLF, BMP, BOTH, JPEG, OFF, PNG, TEXT, TO_GUEST, TO_HOST, Clipboard
    from boxemu.ui.spice_screen import GObject, Spice
except (ImportError, ValueError) as exc:
    raise unittest.SkipTest(f"Falta el visor Qt: {exc}")

from boxemu import spice, usb
from boxemu.virt import libvirt
from boxemu.backend import BackendError
from boxemu.domxml import UsbFilter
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
        self.calls, self.state, self.limit = [], "running", "hace falta otra versión"
        self.config = new_domain("prueba", "linux", 512, 1)

        def lookup(_uuid):
            raise libvirt.libvirtError("sin pantalla")
        self.conn = SimpleNamespace(lookupByUUIDString=lookup)

    def get(self, _uuid):
        return SimpleNamespace(name="prueba", state=self.state, active=self.state != "off", config=self.config,
                               snapshots=0)

    def direct_picture(self, _uuid):
        return False

    def snapshot_limit(self, cfg):
        return self.limit if cfg.efi else ""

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


@unittest.skipUnless(spice.AVAILABLE, "falta la biblioteca de SPICE")
class ViewerTest(unittest.TestCase):
    def setUp(self):
        self.host = FakeHost()
        with mock.patch.object(qtviewer.Spice.Audio, "get"):  # sin tocar el sonido ni el micrófono del equipo
            self.window = qtviewer.VMWindow(self.host, "u")
        self.window.show()

    def tearDown(self):
        self.window._quit()

    def test_host_key_runs_shortcuts(self):
        self.window._host_key(Qt.Key_S)
        self.assertTrue(wait_for(lambda: "save_state" in [c[0] for c in self.host.calls]))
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
        self.assertTrue(wait_for(lambda: "save_state" in [c[0] for c in self.host.calls]))

    def test_uefi_snapshot_depends_on_the_host(self):
        self.host.config = new_domain("prueba", "linux", 512, 1, efi=True)
        for limit in (self.host.limit, ""):
            self.host.limit = limit
            self.window._polled(self.host.get("u"))
            self.assertEqual(self.window.snapshot_act.isEnabled(), not limit)
            self.assertIn(limit, self.window.snapshot_act.toolTip())

    def test_saving_shows_progress(self):
        self.window._do("Guardando", "save_state")
        self.assertTrue(wait_for(lambda: self.host.calls and not self.window._busy))
        self.window._busy = True  # aún guardando
        self.host.calls[-1][2](42.4)
        self.assertTrue(wait_for(lambda: self.window.status.text() == "Guardando… 42 %"))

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
        transfers, window = self.window.transfers, self.window
        window.send_files([__file__])  # sin agente
        self.assertEqual(window.status.text(), tr("To send files, log in to the machine and install its guest tools."))
        main = transfers.main = Main()
        window.send_files([__file__, "/no/existe"])
        self.assertEqual([f.get_path() for f in main.sent[0][1]], [os.path.abspath(__file__)])
        self.assertFalse(window.transfer.isHidden())
        window.send_files([__file__])  # espera su turno
        self.assertEqual(len(main.sent), 1)
        task = mock.Mock()
        transfers._tasks[task] = 0
        task.get_transferred_bytes.return_value = os.path.getsize(__file__) // 2
        transfers._advanced(task, None)
        self.assertIn(window.transfer_bar.value(), (49, 50))
        main.sent[0][-1](SimpleNamespace(file_copy_finish=lambda _r: True), None)
        self.assertEqual(len(main.sent), 2)  # sale el que esperaba
        main.sent[1][-1](SimpleNamespace(file_copy_finish=mock.Mock(side_effect=OSError("disco lleno"))), None)
        self.assertTrue(wait_for(lambda: "disco lleno" in window.status.text()))
        transfers._failed(None, SimpleNamespace(message="User's session is locked and cannot transfer files"))
        self.assertEqual(transfers._reason, tr("the machine is locked. Unlock it and try again."))
        self.assertTrue(window.transfer.isHidden())
        window.send_files([__file__])
        window.send_files([__file__])
        transfers.cancel()
        self.assertTrue(main.sent[2][3].is_cancelled())
        self.assertEqual((window.status.text(), transfers.busy, len(main.sent)), (tr("Sending cancelled."), False, 3))
        main.sent[2][-1](SimpleNamespace(file_copy_finish=lambda _r: True), None)  # si contesta tarde, ya no cuenta
        self.assertEqual(window.status.text(), tr("Sending cancelled."))
        window.send_files([__file__])
        transfers._give_up()
        self.assertTrue(main.sent[3][3].is_cancelled())
        self.assertIn(tr("the machine does not answer. Log in to it and try again."), window.status.text())

    def test_folder_travels_as_zip(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.object(file_transfer, "TEMP", Path(home) / "t"):
            folder = Path(home) / "año nuevo"
            (folder / "vacía").mkdir(parents=True)
            (folder / "nota.txt").write_text("hola")
            (folder / "roto").symlink_to("/no/existe")
            transfers, main = self.window.transfers, Main()
            transfers.main = main
            self.window.send_files([str(folder)])
            self.assertEqual(self.window.transfer_bar.maximum(), 0)  # preparando
            self.assertTrue(wait_for(lambda: main.sent))
            sent = main.sent[0][1][0].get_path()
            with zipfile.ZipFile(sent) as packed:
                self.assertEqual(sorted(packed.namelist()), ["año nuevo/nota.txt", "año nuevo/vacía/"])
            self.assertEqual(Path(sent).name, "año nuevo.zip")
            main.sent[0][-1](SimpleNamespace(file_copy_finish=lambda _r: True), None)
            self.assertEqual(list((Path(home) / "t").iterdir()), [])  # no deja copias
            self.window.send_files([str(folder)])
            transfers.cancel()  # mientras se prepara
            self.assertTrue(wait_for(lambda: not list((Path(home) / "t").iterdir())))
            self.assertEqual(len(main.sent), 1)

    def test_microphone_needs_permission(self):
        self.window.settings = mock.Mock()
        microphone, heard = self.window.microphone, []
        channel = Spice.Channel.new(self.window.session, 6, 0)  # de grabación; su dueña es la sesión
        self.assertIsInstance(channel, Spice.RecordChannel)
        for name in ("record-start", "record-stop"):  # lo que haría Spice.Audio, que llega después
            GObject.Object.connect(channel, name, lambda *_, n=name: heard.append(n))
        self.assertFalse(microphone.allowed)
        channel.emit("record-start", 1, 2, 48000)
        self.assertEqual(heard, [])
        self.assertIn(tr("Let the machine use the microphone").lower(), self.window.status.text().lower())
        self.window.microphone_act.setChecked(True)  # vale al momento
        self.assertEqual((heard, microphone.in_use), (["record-start"], True))
        self.window.microphone_act.setChecked(False)
        self.assertEqual((heard, microphone.in_use), (["record-start", "record-stop"], False))
        self.window.microphone_act.setChecked(True)
        channel.emit("record-stop")
        self.assertFalse(microphone.in_use)
        self.window.microphone_act.setChecked(False)
        self.assertEqual(heard[2:], ["record-start", "record-stop"])

    def test_windows_of_different_monitors(self):
        first = self.window
        with mock.patch.object(qtviewer.SpiceScreen, "monitors", lambda _s: 2), \
                mock.patch.object(qtviewer.SpiceScreen, "turn_off", autospec=True) as off:
            second, third = first.new_window(), first.new_window()
            self.assertEqual([w.screen.monitor for w in first.group], [0, 1, 0])
            self.assertEqual([w.screen.fit_guest for w in first.group], [True, True, False])
            self.assertIn(tr("{name}, monitor {n}", name="prueba (2)", n=2), second.windowTitle())
            third.screen.main = Main()
            third.show_monitor(1)
            second.close()
            off.assert_not_called()  # la otra ventana lo sigue usando
            third.close()
            self.assertEqual([c.args[1] for c in off.call_args_list], [1])
            first.new_window()
            first._quit()  # con otro monitor abierto
            self.assertEqual(first.group, [])

    def test_usb_list_is_live(self):
        class Manager(GObject.Object):
            __gsignals__ = {n: (GObject.SignalFlags.RUN_FIRST, None, (object,))
                            for n in ("device-added", "device-removed")}
            joined = ()

            def get_devices(self):
                raise AssertionError("desde Python libera dos veces cada dispositivo")

            def is_device_connected(self, device):
                return device in self.joined

            def connect_device_async(self, device, _cancel, done):
                self.joined = (device,)
                done(self, None)

            def connect_device_finish(self, _result):
                return True

            def disconnect_device(self, _device):
                self.joined = ()

        def device(name, address):
            return SimpleNamespace(get_description=lambda f: f"{name} {address}" if "%d" in f else name)
        manager, stick = Manager(), device("Memoria de prueba", "2-12")
        with mock.patch.object(self.window, "_usb_slots", lambda: True), \
                mock.patch.object(Spice.UsbDeviceManager, "get", lambda _s: manager):
            self.window.usb = None  # la del equipo de verdad, creada al abrir la ventana
            self.window.usb_dialog()
        dialog = app.activeModalWidget()
        self.assertTrue(any(tr("No USB devices connected.") == x.text() for x in dialog.findChildren(QLabel)))
        GObject.Object.emit(manager, "device-added", stick)
        box, always = dialog.findChildren(QCheckBox)
        self.assertEqual((box.text(), always.isVisible()), ("Memoria de prueba", False))  # el equipo no lo conoce
        ask = ("¿Seguro?", "Detalle", "Pasar")
        with mock.patch("boxemu.qtviewer.question", return_value=ask), \
                mock.patch("boxemu.usb.mounted", return_value=[("/dev/sdz1", "/media/a")]), \
                mock.patch("boxemu.usb.unmount") as unmount, \
                mock.patch("boxemu.qtviewer.confirm", return_value=False) as confirm:
            box.click()  # montada y no se acepta: no se toca
            self.assertFalse(box.isChecked() or manager.joined or unmount.called)
            confirm.return_value = True
            unmount.side_effect = BackendError("ocupada")
            with mock.patch("boxemu.qtviewer.QMessageBox.warning") as warning:
                box.click()
                self.assertTrue(wait_for(lambda: warning.called))
            self.assertFalse(box.isChecked() or manager.joined)  # si no se pudo desmontar, tampoco
            unmount.side_effect = None
            box.click()
            self.assertTrue(wait_for(lambda: manager.joined))
            self.assertTrue(box.isChecked() and box.isEnabled())
        box.click()
        self.assertFalse(manager.joined)
        dialog.reject()
        GObject.Object.emit(manager, "device-removed", stick)  # cerrado: ya no escucha

    def test_always_pass(self):
        known = usb.Device((2, 12), UsbFilter("0951", "1666", "A1", "Memoria"))
        keyboard = usb.Device((1, 3), UsbFilter("3151", "5006", "", "Teclado"), usb.INPUT)
        box, devices = QCheckBox(checkable=True), SimpleNamespace(filters=[])
        with mock.patch.object(self.window.host, "set_usb_filter", create=True, return_value=[known.id]) as save, \
                mock.patch("boxemu.qtviewer.confirm", return_value=False) as confirm:
            self.window._always_usb(devices, known, box, True)
            self.assertTrue(wait_for(lambda: devices.filters))
            save.assert_called_once_with(self.window.uuid, known.id, True)
            confirm.assert_not_called()
            box.setChecked(True)
            self.window._always_usb(devices, keyboard, box, True)  # el teclado se pregunta
            self.assertFalse(box.isChecked())
            self.assertEqual((confirm.call_count, save.call_count), (1, 1))

    def test_about(self):
        text = AboutDialog(self.window).text.text()
        for part in (__version__, "Ivan Candelas", "Sponsored by <b>Nexus Core", "github.com/ivancandelas/BoxEmu"):
            self.assertIn(part, text)


@unittest.skipUnless(spice.AVAILABLE, "falta la biblioteca de SPICE")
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
