"""Lo propio de Windows: solo corre ahí."""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if sys.platform != "win32":
    raise unittest.SkipTest("solo en Windows")

from boxemu import autosnap, containers, external, keycodes, media, networks, windows
from boxemu.backend import BackendError
from boxemu.importer import Cancelled
from boxemu.usage import Meter


class PipeTest(unittest.TestCase):
    def serve(self, handler):
        """Una tubería de verdad, que atiende a uno."""
        import _winapi as api
        path = windows.PIPES + f"boxemu-{uuid.uuid4().hex}"
        handle = api.CreateNamedPipe(path, api.PIPE_ACCESS_DUPLEX, api.PIPE_WAIT, 1, 65536, 65536, 0, api.NULL)

        def run():
            try:
                api.ConnectNamedPipe(handle)
            except OSError:
                pass  # ya se había conectado
            try:
                handler(api, handle)
            finally:
                api.CloseHandle(handle)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        return path

    def host(self, path):
        host = containers.ContainerHost(containers.DOCKER)
        host.path = path
        return host

    def test_http(self):
        body = b'{"ok": "' + b"x" * 300_000 + b'"}'

        def answer(api, handle):
            api.ReadFile(handle, 65536)
            data = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body
            while data:
                done, _ = api.WriteFile(handle, data[:50_000])
                data = data[done:]
        self.assertEqual(self.host(self.serve(answer))._call("GET", "/x"), body)

    def test_timeout(self):
        gone = threading.Event()
        self.addCleanup(gone.set)
        path = self.serve(lambda api, handle: gone.wait(10))
        with self.assertRaisesRegex(containers.BackendError, "Docker"):
            self.host(path)._call("GET", "/x", timeout=0.5)

    def test_nobody_there(self):
        self.assertFalse(windows.pipe_exists(windows.PIPES + "boxemu-no"))
        with self.assertRaises(containers.BackendError):
            self.host(windows.PIPES + "boxemu-no").list_vms()

    @unittest.skipUnless(windows.pipe_exists(windows.DOCKER_PIPE), "sin Docker")
    def test_real_docker(self):
        self.assertIn(containers.DOCKER, containers.available_engines())
        self.assertIsInstance(containers.ContainerHost(containers.DOCKER).list_vms(), list)


class SystemTest(unittest.TestCase):
    def test_secret(self):
        name = f"BoxEmu prueba {uuid.uuid4().hex}"
        self.addCleanup(windows.forget_secret, name)
        self.assertEqual(windows.read_secret(name), "")
        self.assertTrue(windows.save_secret(name, "clavé-1"))
        self.assertEqual(windows.read_secret(name), "clavé-1")
        windows.forget_secret(name)
        self.assertEqual(windows.read_secret(name), "")

    def test_keys(self):
        for scan, code in ((0x1E, 0x1E), (0x11D, keycodes.CTRL_RIGHT), (0x148, 0x148), (0x145, 0x45), (0x45, 0x146), (0, 0)):
            self.assertEqual(keycodes.from_native(scan), code)

    def test_plans_are_locked_and_saved(self):
        with tempfile.TemporaryDirectory() as folder:
            plans = autosnap.Plans(Path(folder) / "p.json")
            plans.set(("a", "b"), autosnap.HOUR)
            self.assertTrue(plans.of(("a", "b")))


@unittest.skipUnless(shutil.which("VBoxManage"), "sin VirtualBox")
class VirtualBoxTest(unittest.TestCase):
    def test_real_machine(self):
        name = f"boxemu-test ñandú {uuid.uuid4().hex[:6]}"
        subprocess.run(["VBoxManage", "createvm", "--name", name, "--ostype", "Linux26_64", "--register"], check=True, capture_output=True)
        self.addCleanup(subprocess.run, ["VBoxManage", "unregistervm", name, "--delete"], capture_output=True)
        self.assertIn(external.VBOX, external.available())
        host = external.VirtualBoxHost()
        vm = next(v for v in host.list_vms() if v.name.startswith("boxemu-test"))
        self.assertEqual((vm.name, vm.state), (name, external.OFF))
        self.assertEqual(host.counters(), {})
        self.assertTrue(shutil.which(host.window_command(vm.uuid)[0]))

    def test_disks(self):
        """Crear, conectar, ampliar y borrar, con acentos, y lo que no se debe borrar."""
        name = f"boxemu-test ñandú {uuid.uuid4().hex[:6]}"
        run = lambda *args: subprocess.run(["VBoxManage", *args], check=True, capture_output=True)
        run("createvm", "--name", name, "--ostype", "Linux26_64", "--register")
        self.addCleanup(subprocess.run, ["VBoxManage", "unregistervm", name, "--delete"], capture_output=True)
        run("storagectl", name, "--name", "SATA", "--add", "sata", "--portcount", "1")
        host = external.VirtualBoxHost()
        vms, usual = host.disk_targets()
        self.assertTrue(Path(usual).is_absolute(), usual)
        with tempfile.TemporaryDirectory() as folder:
            folder = os.path.realpath(folder)
            used = host.new_disk(folder, "usado ñ", 1, uuid=next(v.uuid for v in vms if v.name == name))
            loose = host.new_disk(folder, "suelto", 1)
            try:
                found = lambda: {m.id: m for m in host.media()}
                self.assertEqual((found()[used].used_by, found()[loose].used_by), ((name,), ()))
                self.assertIn(name, host.disk_users()[os.path.realpath(used)])
                with self.assertRaises(BackendError):
                    host.delete_medium("disk", used)
                host.resize_disk(used, 2)
                self.assertEqual(found()[used].capacity, 2 * 2**30)
                seen = []
                copy = host.duplicate_disk(used, folder, "copia ñ", progress=seen.append)
                self.assertEqual((found()[copy].used_by, seen[-1]), ((), 100))
                self.assertEqual(media.delete([host], [found()[copy]]), [])
                with self.assertRaises(Cancelled):
                    host.duplicate_disk(used, folder, "a medias", cancelled=lambda: True)
                self.assertFalse(Path(folder, "a-medias.vdi").exists())
                Path(folder, "otra").mkdir()
                used = host.edit_disk(used, str(Path(folder, "otra")), "movido ñ")  # con la máquina que lo usa
                self.assertEqual((found()[used].used_by, Path(used).name), ((name,), "movido-ñ.vdi"))
                self.assertGreaterEqual(host.compact(used), 0)
                shutil.copy(used, Path(folder, "de fuera.vdi"))
                run("internalcommands", "sethduuid", str(Path(folder, "de fuera.vdi")))
                brought = host.import_disk(str(Path(folder, "de fuera.vdi")), folder, "traído")
                self.assertIn(brought, found())
                self.assertNotIn(str(Path(folder, "de fuera.vdi")), found())  # el original no queda en su lista
                os.rename(brought, Path(folder, "guardado"))
                self.assertTrue(found()[brought].blocked)
                host.forget_disk(brought)
                self.assertNotIn(brought, found())
                host.unplug_disk(used)
                self.assertEqual(found()[used].used_by, ())
                host._plug(next(v.uuid for v in vms if v.name == name), used)
                self.assertEqual(media.delete([host], [found()[loose]]), [])
                self.assertFalse(Path(loose).exists())
                self.assertTrue(Path(used).exists())
            finally:
                run("storageattach", name, "--storagectl", "SATA", "--port", "0", "--device", "0", "--type", "hdd", "--medium", "none")
                host.delete_medium("disk", used)

    def test_networks(self):
        host, name = external.VirtualBoxHost(), "boxemu-test-" + uuid.uuid4().hex[:6]
        host.create_network(networks.NetworkSpec(name, subnet="10.99.7.0/24"))
        found = lambda: next((n for n in host.network_list() if n.name == name), None)
        try:
            self.assertEqual((found().kind, found().subnet, bool(found().dhcp), found().used_by), ("nat", "10.99.7.0/24", True, ()))
            host.edit_network(found().id, networks.NetworkSpec(name, subnet="10.99.8.0/24", dhcp=False))
            self.assertEqual((found().subnet, found().dhcp), ("10.99.8.0/24", None))
        finally:
            host.delete_network(f"nat:{name}")
        self.assertIsNone(found())

    def test_disk_and_usage(self):
        """Con espacios y acentos en las rutas. Donde el equipo deja encenderla, también su consumo."""
        name = f"boxemu-test ñandú {uuid.uuid4().hex[:6]}"
        run = lambda *args, **more: subprocess.run(["VBoxManage", *args], capture_output=True, text=True, errors="replace", **more)
        run("createvm", "--name", name, "--ostype", "Linux26_64", "--register", check=True)
        self.addCleanup(run, "unregistervm", name, "--delete")
        with tempfile.TemporaryDirectory() as folder:
            disk = Path(folder) / "disco ñ.vdi"
            run("createmedium", "disk", "--filename", str(disk), "--size", "16", check=True)
            run("storagectl", name, "--name", "SATA", "--add", "sata", check=True)
            run("storageattach", name, "--storagectl", "SATA", "--port", "0", "--device", "0", "--type", "hdd", "--medium", str(disk), check=True)
            host = external.VirtualBoxHost()
            vm = next(v for v in host.list_vms() if v.name == name)
            self.assertIn("disco ñ.vdi", str(vm.blocks))
            started = run("startvm", name, "--type", "headless", timeout=60)
            print("\nstartvm:", started.returncode, started.stdout, started.stderr)
            try:
                if started.returncode:
                    self.skipTest("aquí no se puede encender una máquina de VirtualBox")
                time.sleep(3)
                self.assertTrue(next(v for v in host.list_vms() if v.name == name).active)
                for p in windows.processes("VBoxHeadless.exe", "VirtualBoxVM.exe"):
                    print(p, windows.command_line(p.pid))
                first = host.counters()[vm.uuid]
                time.sleep(3)
                second = host.counters()[vm.uuid]
                print(first, second)
                self.assertGreater(second.cpu, first.cpu)
                self.assertGreater(second.memory, 2**20)
            finally:
                run("controlvm", name, "poweroff")
                time.sleep(2)
                run("storageattach", name, "--storagectl", "SATA", "--port", "0", "--device", "0", "--type", "hdd", "--medium", "none")
                run("closemedium", "disk", str(disk))


class FocusTest(unittest.TestCase):
    def test_other_window(self):
        """La de otro proceso, minimizada, vuelve a verse."""
        import ctypes
        from boxemu.focus import present
        code = "import tkinter as t\nw=t.Tk()\nw.title('boxemu-test')\nw.update()\nw.iconify()\nw.update()\nprint('ya',flush=True)\nw.mainloop()"
        run = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(run.stdout.readline().strip(), "ya")
            window = ctypes.WinDLL("user32").FindWindowW(None, "boxemu-test")
            self.assertTrue(ctypes.WinDLL("user32").IsIconic(window))
            print("\ndelante:", present([run.pid]))  # quién puede tomar el foco lo decide Windows
            self.assertFalse(ctypes.WinDLL("user32").IsIconic(window))
            self.assertFalse(present([0]))
        finally:
            run.kill()
            run.communicate()


class UsageTest(unittest.TestCase):
    def test_equipment(self):
        import ctypes
        meter = Meter()
        first = meter.equipment()
        installed = ctypes.c_uint64()
        ctypes.WinDLL("kernel32").GetPhysicallyInstalledSystemMemory(ctypes.byref(installed))
        self.assertIsNone(first.cpu)
        self.assertTrue(0 < first.memory < first.memory_total)
        if installed.value:
            self.assertAlmostEqual(first.memory_total / 2**10 / installed.value, 1, delta=0.15)
        until = time.monotonic() + 2
        while time.monotonic() < until:  # un procesador entero
            pass
        cpu = meter.equipment().cpu
        self.assertTrue(70 / os.cpu_count() <= cpu <= 100, cpu)

    def test_machine_process(self):
        """Un proceso de verdad que se llama como los de VirtualBox: consumo, disco y a qué máquina pertenece."""
        found, other = str(uuid.uuid4()), str(uuid.uuid4())
        code = "import sys,time\nopen(sys.argv[1],'wb').write(bytes(3000000))\nx=bytearray(80<<20)\nx[::4096]=b'1'*len(x[::4096])\n" \
               "t=time.monotonic()+20\nwhile time.monotonic()<t: pass"
        with tempfile.TemporaryDirectory() as folder:
            base = Path(sys.base_prefix)
            for file in (*base.glob("*.dll"), base / "python.exe"):
                shutil.copy(file, Path(folder) / ("VBoxHeadless.exe" if file.name == "python.exe" else file.name))
            runs = [subprocess.Popen([f"{folder}\\VBoxHeadless.exe", "-c", code, f"{folder}\\{n}.bin", "--startvm", found],
                                     env={**os.environ, "PYTHONHOME": str(base)}) for n in range(2)]
            try:
                host = external.VirtualBoxHost()
                host._cache = {found: ("on",), other: ("on",)}
                meter = Meter()
                time.sleep(3)
                self.assertEqual({p.pid for p in windows.processes("VBoxHeadless.exe")}, {r.pid for r in runs})
                self.assertIn(found, windows.command_line(runs[0].pid))
                meter.read(host)
                time.sleep(2)
                loads = meter.read(host)
                self.assertEqual(list(loads), [(host.uri, found)])  # los dos procesos, sumados
                load, counted = loads[host.uri, found], host.counters()[found]
                self.assertTrue(100 / os.cpu_count() <= load.cpu <= 100, load)
                self.assertTrue(160 * 2**20 <= load.memory < 400 * 2**20, load)
                self.assertGreaterEqual(counted.disk[1], 6_000_000)
            finally:
                for r in runs:
                    r.kill()
                    r.wait()
        self.assertEqual((windows.command_line(runs[0].pid), host.counters()), ("", {}))


class WindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_letters(self):
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QKeyEvent

        from boxemu.ui.vnc_screen import keysym
        for key, mods, text, found in ((Qt.Key_A, Qt.NoModifier, "a", 0x61), (Qt.Key_A, Qt.ShiftModifier, "A", 0x41),
                                       (Qt.Key_C, Qt.ControlModifier, "\x03", 0x63), (Qt.Key_Return, Qt.NoModifier, "\r", 0xFF0D),
                                       (Qt.Key_F5, Qt.NoModifier, "", 0xFFC2), (Qt.Key_Ntilde, Qt.NoModifier, "ñ", 0xF1)):
            self.assertEqual(keysym(QKeyEvent(QEvent.KeyPress, key, mods, text)), found, text)

    @unittest.skipUnless(os.environ["QT_QPA_PLATFORM"] == "windows", "necesita el escritorio")
    def test_system_keys_reach_the_machine(self):
        """Pulsaciones de verdad: la máquina las recibe en orden y Windows no se entera."""
        import ctypes

        from PySide6.QtWidgets import QLineEdit, QMainWindow

        from boxemu.qtviewer import VMWindow
        from boxemu.ui.vnc_screen import VncScreen
        from boxemu.ui.winkeys import ShortcutGrabber
        user, seen = ctypes.WinDLL("user32"), []

        class Inputs:
            keysyms = {}

            def get_property(self, _name):
                return 0

            def set_key_locks(self, _locks):
                pass

            def key_press(self, code):
                seen.append((code, True))

            def key_release(self, code):
                seen.append((code, False))

        def press(vk, down):
            user.keybd_event(vk, user.MapVirtualKeyW(vk, 0), (0 if down else 2) | (vk in (windows.LEFT_WIN, windows.RIGHT_WIN)), 0)
            until = time.monotonic() + 0.15
            while time.monotonic() < until:
                self.app.processEvents()
                time.sleep(0.005)

        def held(vk):
            return bool(user.GetAsyncKeyState(vk) & 0x8000)
        alt, ctrl = 0x12, 0x11
        window, screen = QMainWindow(), VncScreen()
        window.setCentralWidget(screen)
        self.addCleanup(window.close)
        window.show()
        window.activateWindow()
        user.SetForegroundWindow(int(window.winId()))
        screen.setFocus()
        press(0x87, True)  # F24, solo para dar tiempo a que tome el foco
        press(0x87, False)
        self.assertTrue(window.isActiveWindow() and screen.hasFocus(), "la ventana no tomó el foco")
        screen.inputs = Inputs()
        keys = VMWindow._new_inhibitor(SimpleNamespace(screen=screen))  # como lo pide la ventana de la máquina
        self.assertIsInstance(keys, ShortcutGrabber)
        self.addCleanup(keys.release)
        self.assertTrue(keys._keys.grab())
        for first, second in ((windows.LEFT_WIN, ord("E")), (alt, windows.TAB), (alt, windows.ESCAPE), (ctrl, windows.ESCAPE),
                              (alt, windows.F4), (alt, windows.SPACE)):
            seen.clear()
            press(first, True)
            press(second, True)
            swallowed = first if first == windows.LEFT_WIN else second
            self.assertFalse(held(swallowed), hex(swallowed))
            press(second, False)
            press(first, False)
            a, b = (windows.CODES.get(vk) or {alt: keycodes.ALT, ctrl: keycodes.CTRL, ord("E"): 0x12}[vk] for vk in (first, second))
            self.assertEqual(seen, [(a, True), (b, True), (b, False), (a, False)], (hex(first), hex(second)))
            self.assertTrue(window.isActiveWindow() and window.isVisible(), (hex(first), hex(second)))
        # Sin otra tecla, Tab y Esc van por el camino de siempre.
        seen.clear()
        press(windows.TAB, True)
        self.assertTrue(held(windows.TAB))
        press(windows.TAB, False)
        self.assertEqual(seen, [(0x0F, True), (0x0F, False)])
        # Lo que Windows ya vio pulsado, también lo ve subir.
        keys.release()
        press(windows.LEFT_WIN, True)
        self.assertTrue(held(windows.LEFT_WIN))
        keys._keys.grab()
        seen.clear()
        press(windows.LEFT_WIN, True)
        press(windows.LEFT_WIN, False)
        self.assertFalse(held(windows.LEFT_WIN))
        self.assertEqual([k for k in seen if k[1]], [])
        press(windows.ESCAPE, True)  # cierra el menú Inicio si se abrió
        press(windows.ESCAPE, False)
        # Con el teclado en otra parte de la ventana, las teclas siguen siendo de Windows.
        other = QLineEdit(window)
        other.show()
        other.setFocus()
        self.assertFalse(keys._keys.take(windows.LEFT_WIN, True, False))

    def test_connections(self):
        from boxemu.ui.main_window import MainWindow
        from boxemu.ui.wizard import WITHOUT_LIBVIRT, PROXMOX, ConnectionDialog
        window = MainWindow([containers.DOCKER] if windows.pipe_exists(windows.DOCKER_PIPE) else [])
        self.addCleanup(window.close)
        window.show()
        dialog = ConnectionDialog(window)
        kinds = [dialog.kind.itemData(n) for n in range(dialog.kind.count())]
        self.assertEqual((sorted(kinds), dialog.kind.currentData()), (sorted(WITHOUT_LIBVIRT), PROXMOX))
        until = time.monotonic() + 5
        while time.monotonic() < until:  # deja llegar la respuesta de Docker
            self.app.processEvents()
            time.sleep(0.02)
        if folder := os.environ.get("BOXEMU_SHOTS"):
            window.grab().save(f"{folder}/principal.png")
            dialog.grab().save(f"{folder}/conexion.png")
