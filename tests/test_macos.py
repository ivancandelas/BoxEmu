"""Lo propio de macOS: solo corre ahí."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if sys.platform != "darwin":
    raise unittest.SkipTest("solo en macOS")

from boxemu import containers, external, keycodes, macos, media, networks
from boxemu.importer import Cancelled
from boxemu.usage import Meter


class SystemTest(unittest.TestCase):
    def test_keychain(self):
        name = "BoxEmu proxmox://prueba-" + uuid.uuid4().hex
        self.addCleanup(macos.forget_secret, name)
        self.assertEqual(macos.read_secret(name), "")
        for secret in ("secreto ñ 1", "otro más largo que el primero"):
            self.assertTrue(macos.save_secret(name, secret))
            self.assertEqual(macos.read_secret(name), secret)
        macos.forget_secret(name)
        self.assertEqual(macos.read_secret(name), "")

    def test_equipment(self):
        busy, used, total = macos.equipment()
        self.assertEqual(total, int(subprocess.check_output(["sysctl", "-n", "hw.memsize"])))
        self.assertTrue(total * .05 < used < total, (used, total))
        end = time.monotonic() + 1
        while time.monotonic() < end:
            pass
        self.assertGreater(macos.equipment()[0], busy + .5)
        meter = Meter()
        meter.equipment()
        time.sleep(.3)
        self.assertGreaterEqual(meter.equipment().cpu, 0)

    def test_processes(self):
        mine = next(p for p in macos.processes(Path(sys.executable).name, "Python", "python3") if p.pid == os.getpid())
        self.assertGreater(mine.memory, 5 << 20)
        self.assertEqual(macos._seconds("1-02:03:04"), 93784)
        self.assertEqual(macos._seconds("3:04.50"), 184.5)

    def test_present(self):
        self.assertFalse(macos.present([]))
        self.assertFalse(macos.present([999999]))

    def test_terminal(self):
        with tempfile.TemporaryDirectory() as folder:
            _, script = macos.terminal(["touch", folder + "/con espacio ñ"])
            subprocess.run([script], check=True)
            self.assertEqual((os.listdir(folder), os.path.exists(script)), (["con espacio ñ"], False))

    def test_sockets(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(Path, "home", lambda: Path(folder)):
            Path(folder, ".colima/default").mkdir(parents=True)
            Path(folder, ".colima/default/docker.sock").touch()
            wanted = "/var/run/docker.sock" if os.path.exists("/var/run/docker.sock") else folder + "/.colima/default/docker.sock"
            self.assertEqual(containers.socket_path(containers.DOCKER), wanted)

    def test_keys(self):
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QKeyEvent
        from boxemu.ui.vnc_screen import keysym
        for key, mac, code, text, symbol in ((Qt.Key_A, 0x00, 0x1E, "a", 0x61), (Qt.Key_Return, 0x24, 0x1C, "\r", 0xFF0D), (Qt.Key_Left, 0x7B, 0x14B, "", 0xFF51),
                                             (Qt.Key_Control, 0x37, 0x15B, "", 0xFFEB), (Qt.Key_Meta, 0x3B, 0x1D, "", 0xFFE3), (Qt.Key_Ntilde, 0x29, 0x27, "ñ", 0xF1)):
            event = QKeyEvent(QEvent.KeyPress, key, Qt.NoModifier, 1, mac, 0, text)
            self.assertEqual((keycodes.of_event(event), keysym(event)), (code, symbol), key)
        self.assertEqual(len(set(macos.CODES.values())), len(macos.CODES))


class WindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def spin(self, seconds, until=lambda: False):
        end = time.monotonic() + seconds
        while time.monotonic() < end and not until():
            self.app.processEvents()
            time.sleep(.02)

    def test_main_window(self):
        from boxemu.ui.main_window import MainWindow
        from boxemu.ui.wizard import PROXMOX, WITHOUT_LIBVIRT, ConnectionDialog
        window = MainWindow([external.VBOX] if shutil.which("VBoxManage") else [])
        self.addCleanup(window.close)
        window.show()
        dialog = ConnectionDialog(window)
        kinds = [dialog.kind.itemData(n) for n in range(dialog.kind.count())]
        self.assertEqual((sorted(kinds), dialog.kind.currentData()), (sorted(WITHOUT_LIBVIRT), PROXMOX))
        self.spin(5)
        if folder := os.environ.get("BOXEMU_SHOTS"):
            window.grab().save(folder + "/principal.png")
            dialog.grab().save(folder + "/conexion.png")
            window.activateWindow()
            self.spin(1)
            subprocess.run(["screencapture", "-x", folder + "/pantalla.png"])
            window.integrated.setChecked(True)
            self.spin(1)
            subprocess.run(["screencapture", "-x", folder + "/integrada.png"])
            window.integrated.setChecked(False)

    def test_mac_habits(self):
        from PySide6.QtGui import QAction, QKeySequence
        from boxemu.ui.main_window import MainWindow
        from boxemu.ui.widgets import ShortButton
        window = MainWindow([])
        self.addCleanup(window.close)
        window.show()
        self.spin(.3)
        self.assertFalse(window.trash_button.isVisible())
        self.assertTrue(window.findChild(ShortButton).long.endswith(" ⌘K"))
        # Al menú del programa solo van «Salir» y «Acerca de»; ⌘H es de macOS
        self.assertEqual({k for k, a in window.actions_.items() if a.menuRole() != QAction.NoRole}, {"quit", "about"})
        self.assertNotIn(QKeySequence("Ctrl+H"), [a.shortcut() for a in window.actions_.values()])

    @unittest.skipUnless(os.environ["QT_QPA_PLATFORM"] == "cocoa", "necesita el escritorio")
    def test_command_does_not_leave_keys_down(self):
        """macOS no avisa de que se soltó una tecla si ⌘ seguía pulsada."""
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QKeyEvent
        from boxemu.ui.vnc_screen import VncScreen
        seen, screen = [], VncScreen()
        self.addCleanup(screen.deleteLater)
        screen.inputs = mock.Mock(keysyms={}, key_press=lambda c: seen.append(c), key_release=lambda c: seen.append(-c))
        for kind, key, mac in ((QEvent.KeyPress, Qt.Key_Control, 0x37), (QEvent.KeyPress, Qt.Key_C, 0x08), (QEvent.KeyRelease, Qt.Key_Control, 0x37)):
            self.app.sendEvent(screen, QKeyEvent(kind, key, Qt.NoModifier, 1, mac, 0, ""))
        self.assertEqual(seen, [0x15B, 0x2E, -0x15B, -0x2E])
        screen.inputs = None


@unittest.skipUnless(shutil.which("VBoxManage"), "sin VirtualBox")
class VirtualBoxTest(unittest.TestCase):
    def test_networks(self):
        host, name = external.VirtualBoxHost(), "boxemu-test-" + uuid.uuid4().hex[:6]
        host.create_network(networks.NetworkSpec(name, subnet="10.99.7.0/24"))
        found = lambda: next((n for n in host.network_list() if n.name == name), None)
        self.assertEqual((found().kind, found().subnet), ("nat", "10.99.7.0/24"))
        host.delete_network(found().id)
        self.assertIsNone(found())

    def test_disks(self):
        host, name = external.VirtualBoxHost(), "boxemu-test-" + uuid.uuid4().hex[:6]
        host._run("createvm", "--name", name, "--register", "--platform-architecture", "arm" if os.uname().machine == "arm64" else "x86")
        vm = next(v for v in host.list_vms() if v.name == name)
        self.addCleanup(host._run, "unregistervm", vm.uuid, "--delete")
        found = lambda: {m.id: m for m in host.media()}
        with tempfile.TemporaryDirectory() as folder:
            folder = os.path.realpath(folder)
            host._run("storagectl", vm.uuid, "--name", "SATA", "--add", "sata")
            disk, seen = host.new_disk(folder, "uno ñ", 1, full=True, uuid=vm.uuid), []
            copy = host.duplicate_disk(disk, folder, "dos", progress=seen.append)
            self.assertEqual((found()[disk].used_by, found()[copy].used_by, seen[-1]), ((name,), (), 100))
            with self.assertRaises(Cancelled):
                host.duplicate_disk(disk, folder, "tres", cancelled=lambda: True)
            self.assertFalse(Path(folder, "tres.vdi").exists())
            disk = host.edit_disk(disk, folder, "movido ñ")
            self.assertEqual(found()[disk].used_by, (name,))
            self.assertGreaterEqual(host.compact(copy), 0)
            host.unplug_disk(disk)
            self.assertEqual(media.delete([host], [found()[disk], found()[copy]]), [])
            self.assertEqual(os.listdir(folder), [])
