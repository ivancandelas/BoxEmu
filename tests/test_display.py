"""La pantalla de las máquinas de libvirt: de este equipo por descriptor, de otro por SSH (simulado)."""
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from boxemu import display, qtviewer
from boxemu.backend import BackendError
from boxemu.domxml import new_domain
from boxemu.ui import main_window
from tests import test_vnc as fake
from tests.test_qtviewer import wait_for

SSH = """#!{python}
import os, socket, sys, threading
path, _, target = sys.argv[sys.argv.index("-L") + 1].partition(":")
if "mal" in target:
    sys.exit("Permission denied (publickey).")
host, _, port = target.rpartition(":")
server = socket.socket(socket.AF_UNIX)
server.bind(path + "~")
server.listen()
os.rename(path + "~", path)  # aparece cuando ya se puede entrar, como con ssh
def carry(a, b):
    while data := a.recv(65536):
        b.sendall(data)
    b.shutdown(socket.SHUT_WR)
while True:
    near = server.accept()[0]
    far = socket.create_connection((host, int(port)))
    for pair in ((near, far), (far, near)):
        threading.Thread(target=carry, args=pair, daemon=True).start()
"""


class Plain(fake.Server):
    """El mismo servidor, sin websocket."""

    def send(self, data, cut=None):
        self.sock.sendall(data)

    def read(self, size):
        return self._bytes(size)


def domain(graphics):
    return f"<domain><devices>{graphics}</devices></domain>"


class OutletTest(unittest.TestCase):
    def test_where_it_listens(self):
        for graphics, wanted in (
                ("<graphics type='vnc' port='5901' listen='0.0.0.0'><listen type='address' address='0.0.0.0'/></graphics>", ("vnc", 0, "127.0.0.1:5901")),
                ("<graphics type='egl-headless'/><graphics type='spice' port='5900'><listen type='address' address='10.0.0.5'/></graphics>", ("spice", 1, "10.0.0.5:5900")),
                ("<graphics type='vnc' port='5900'><listen type='address' address='::1'/></graphics>", ("vnc", 0, "[::1]:5900")),
                ("<graphics type='vnc' socket='/r/v.sock'><listen type='socket' socket='/r/v.sock'/></graphics>", ("vnc", 0, "/r/v.sock")),
                ("<graphics type='spice'><listen type='none'/></graphics>", ("spice", 0, "")),
                ("<graphics type='spice' port='-1' tlsPort='5902'/>", ("spice", 0, ""))):
            found = display.outlet(domain(graphics))
            self.assertEqual((found.kind, found.index, found.target), wanted)
        self.assertIsNone(display.outlet(domain("<graphics type='sdl'/>")))

    def test_which_connections(self):
        for uri, wanted in (("qemu:///system", True), ("qemu+unix:///session", True), ("qemu+ssh://a@b/system", True), ("qemu+libssh2://b/system", True),
                            ("qemu+tls://b/system", False), ("qemu+tcp://b/system", False), ("qemu://b/system", False)):
            self.assertEqual(display.reachable(uri), wanted, uri)

    def test_ssh_options(self):
        command = display.ssh_command("qemu+ssh://ana%40casa@nube.lan:2222/system?no_tty=1&no_verify=1&keyfile=/k/id", "/t/s:127.0.0.1:5900")
        text = " ".join(command)
        for part in ("ssh -N", "-L /t/s:127.0.0.1:5900", "BatchMode=yes", "StrictHostKeyChecking=no", "-i /k/id", "-p 2222", "-l ana@casa"):
            self.assertIn(part, text)
        self.assertEqual(command[-2:], ["--", "nube.lan"])
        self.assertNotIn("BatchMode", " ".join(display.ssh_command("qemu+ssh://nube.lan/system", "x")))

    def test_new_machine_in_another_server_has_a_port(self):
        cfg = new_domain("prueba", "linux", 512, 1)
        cfg.open_port()
        el = cfg.root.find("devices/graphics")
        self.assertEqual((el.get("autoport"), [dict(x.attrib) for x in el.findall("listen")]), ("yes", [{"type": "address", "address": "127.0.0.1"}]))

    def test_which_window(self):
        """La de GTK solo sabe SPICE de este equipo; virt-viewer queda para los servidores sin SSH."""
        ran = []
        for uri, kind, gtk, wanted in (("qemu:///session", "spice", True, "boxemu.viewer"), ("qemu:///session", "spice", False, "boxemu.qtviewer"),
                                       ("qemu:///session", "vnc", True, "boxemu.qtviewer"), ("qemu+ssh://b/system", "spice", True, "boxemu.qtviewer"),
                                       ("qemu+tls://b/system", "vnc", False, "virt-viewer")):
            vm = SimpleNamespace(uri=uri, uuid="u", key=(uri, "u"), is_container=False, can=None, config=SimpleNamespace(graphics=kind))
            window = SimpleNamespace(hosts={uri: SimpleNamespace(local=uri.startswith("qemu:///"))}, new_viewer=SimpleNamespace(isChecked=lambda g=gtk: not g))
            with mock.patch.object(main_window, "own_viewer_available", lambda: True), mock.patch.object(main_window.shutil, "which", lambda p: p), \
                    mock.patch.object(main_window.QProcess, "startDetached", lambda program, args, folder: ran.append([program, *args]) or (True, 1)):
                main_window.MainWindow.open_console(window, vm)
            self.assertIn(wanted, " ".join(ran.pop()), (uri, kind))


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "sin sockets de archivo")
class DoorTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ssh = Path(folder.name, "ssh")
        self.ssh.write_text(SSH.format(python=sys.executable))
        self.ssh.chmod(0o700)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.listener.close)
        self.target, self.screens = f"127.0.0.1:{self.listener.getsockname()[1]}", []
        patch = mock.patch.object(display.libvirt, "VIR_DOMAIN_XML_SECURE", 1, create=True)
        patch.start()
        self.addCleanup(patch.stop)

    def host(self, local=False, graphics=None):
        host, port = self.target.split(":")
        xml = domain(graphics or f"<graphics type='vnc' port='{port}' passwd='{fake.PASSWORD}'><listen type='address' address='{host}'/></graphics>")
        dom = SimpleNamespace(XMLDesc=lambda flags=0: xml, openGraphicsFD=lambda index, flags: self.serve(kinds=b"\1").detach())
        cfg = new_domain("prueba", "linux", 512, 1)
        cfg.root.find("devices/graphics").set("type", "vnc")
        vm = SimpleNamespace(name="prueba", state="running", active=True, config=cfg, snapshots=0)
        return SimpleNamespace(uri="qemu:///session" if local else f"qemu+ssh://nube/system?command={self.ssh}", local=local, get=lambda _uuid: vm,
                               conn=SimpleNamespace(lookupByUUIDString=lambda _uuid: dom), snapshot_limit=lambda cfg: "")

    def serve(self, **options):
        here, there = socket.socketpair()
        self.addCleanup(there.close)
        self.screens.append(Plain(there, **options))
        return here

    def test_tunnel(self):
        door = display.Door(self.host(), "u")
        self.addCleanup(door.close)
        self.assertEqual(door.prepare(), fake.PASSWORD)
        first = door._process
        for _ in range(2):  # un túnel para todas las conexiones: SPICE abre varias
            with door.connect() as near, self.listener.accept()[0] as far:
                near.sendall(b"hola")
                self.assertEqual(far.recv(4), b"hola")
            door.prepare()
        self.assertIs(door._process, first)
        folder = door._folder
        door.close()
        self.assertTrue(first.poll() is not None and not os.path.exists(folder))

    def test_what_ssh_says(self):
        self.target = "mal:1"
        door = display.Door(self.host(), "u")
        with self.assertRaisesRegex(BackendError, "Permission denied"):
            door.prepare()
        self.assertEqual((door._process, door._folder), (None, ""))
        with self.assertRaisesRegex(BackendError, "SSH"):
            display.Door(self.host(graphics="<graphics type='spice'><listen type='none'/></graphics>"), "u").prepare()

    def test_window(self):
        for local in (True, False):
            window = qtviewer.VMWindow(self.host(local), "u")
            self.addCleanup(window._quit)
            window.show()
            if not local:
                self.listener.settimeout(5)
                qtviewer.QApplication.processEvents()
                sock = self.listener.accept()[0]
                self.addCleanup(sock.close)
                self.screens.append(Plain(sock))
            self.assertTrue(wait_for(lambda: self.screens and self.screens[-1].of("more") and window._reached), local)
            self.assertIsNone(self.screens[-1].error)
            self.assertFalse(window._lost)
            self.assertTrue(window.buttons["usb"].isHidden())
            self.assertEqual((window.buttons["shares"].isHidden(), window.pause_act.isEnabled()), (not local, True))
            process = window.door._process
            window._quit()
            self.assertTrue(local or process.poll() is not None)


if __name__ == "__main__":
    unittest.main()
