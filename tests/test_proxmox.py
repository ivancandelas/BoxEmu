"""Proxmox VE con un servidor HTTPS simulado y un llavero de mentira: nunca se toca el del usuario."""
import http.server
import json
import os
import shutil
import socketserver
import ssl
import subprocess
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from boxemu import proxmox
from boxemu.backend import OFF, PAUSED, RUNNING, SAVED, BackendError
from boxemu.hosts import open_host
from boxemu.proxmox import ProxmoxHost, describe, make_uri

SECRET = "12345678-aaaa-bbbb-cccc-1234567890ab"
VM = {"type": "qemu", "vmid": 100, "node": "pve", "name": "Servidor web", "status": "running", "maxmem": 4 * 2**30, "mem": 2**30,
      "maxcpu": 2, "cpu": 0.5, "netin": 1000, "netout": 500, "diskread": 0, "diskwrite": 0, "template": 0}
BOX = {**VM, "type": "lxc", "vmid": 101, "name": "correo", "status": "stopped", "node": "pve2"}
NODE = {"type": "node", "node": "pve", "maxcpu": 8}


class FakeKeyring:
    COLLECTION_DEFAULT = "default"

    def __init__(self):
        self.kept, self.asked = {}, 0

    def password_store_sync(self, _, where, collection, label, secret, cancel):
        self.kept[where["uri"]] = secret
        return True

    def password_lookup_sync(self, _, where, cancel):
        self.asked += 1
        return self.kept.get(where["uri"])

    def password_clear_sync(self, _, where, cancel):
        self.kept.pop(where["uri"], None)


class FakeProxmox(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _answer(self):
        s, url = self.server, urlsplit(self.path)
        path = url.path.removeprefix("/api2/json")
        body = parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode())
        s.seen.append((self.command, path, body))
        code, data = 200, None
        if self.headers.get("Authorization") != f"PVEAPIToken=ana@pve!app={SECRET}":
            code = 401
        elif path == "/access/permissions":
            data = s.permissions
        elif path == "/cluster/resources":
            data = [dict(r) for r in s.resources]
        elif path.endswith("/config"):
            data = s.configs.get(int(path.split("/")[4]), {})
        elif path.endswith("/status/current"):
            data = s.current
        elif path.endswith("/tasks"):
            data = s.tasks
        elif path.endswith("/log"):
            data = [{"n": 1, "t": "mount.nfs: Connection timed out"}, {"n": 2, "t": "TASK ERROR: start failed"}]
        elif "/tasks/" in path:
            data = {"status": "stopped", "exitstatus": s.result}
        elif self.command == "POST":
            if "overrule-shutdown" in body and s.old:
                code = 400
            data = "UPID:pve2:0001:0002:0003:accion:1:ana@pve!app:"
        elif path == "/version":
            data = {"version": "9.3"}
        raw = json.dumps({"data": data} if code == 200 else {
            "data": None, "message": "Parameter verification failed.", "errors": {"overrule-shutdown": "not defined"}}).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = _answer

    def log_message(self, *_):
        pass


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

    def handle_error(self, *_):
        pass  # quien rechaza el certificado corta a medias


@unittest.skipUnless(shutil.which("openssl"), "hace falta openssl para el certificado")
class ProxmoxCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.certs = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.certs.cleanup)
        for name in ("uno", "otro"):
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
                            "-subj", "/CN=pve", "-keyout", f"{cls.certs.name}/{name}.key", "-out", f"{cls.certs.name}/{name}.pem"],
                           check=True, capture_output=True)

    def serve(self, cert="uno", port=0):
        server = Server(("127.0.0.1", port), FakeProxmox)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(f"{self.certs.name}/{cert}.pem", f"{self.certs.name}/{cert}.key")
        server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        server.seen, server.resources, server.configs, server.tasks = [], [VM, BOX, NODE], {}, []
        server.permissions = {"/": {"VM.Audit": 1, "VM.PowerMgmt": 1}}
        server.current, server.result, server.old = {}, "OK", False
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder, self.keyring = Path(folder.name), FakeKeyring()
        for patch in (mock.patch.dict(os.environ, {"XDG_DATA_HOME": folder.name}), mock.patch.dict(proxmox._secrets, clear=True),
                      mock.patch.object(proxmox, "_keyring", lambda: (self.keyring, None))):
            patch.start()
            self.addCleanup(patch.stop)
        self.server = self.serve()
        self.uri = make_uri(f"127.0.0.1:{self.server.server_port}", "ana@pve!app")

    def host(self) -> ProxmoxHost:
        proxmox.remember(self.uri, SECRET, proxmox.certificate(self.uri)[0])
        return open_host(self.uri)

    def posts(self):
        return [(path, body) for method, path, body in self.server.seen if method == "POST"]


class ConnectionTest(ProxmoxCase):
    def test_address(self):
        for typed, wanted in (("192.168.1.10", "192.168.1.10:8006"), ("https://pve.lan:8006/#v1:0", "pve.lan:8006"), (" pve.lan:443 ", "pve.lan:443"),
                              ("[fd00::1]", "[fd00::1]:8006")):
            self.assertEqual(make_uri(typed, "ana@pve!app"), f"proxmox://ana@pve!app@{wanted}")
        for server, token in (("", "ana@pve!app"), ("un servidor", "ana@pve!app"), ("pve:abc", "ana@pve!app"), ("pve", "ana@pve"), ("pve", "ana!app"),
                              ("ana@pve", "ana@pve!app")):
            with self.assertRaises(BackendError):
                make_uri(server, token)
        self.assertEqual(proxmox.label("proxmox://ana@pve!app@pve.lan:8006"), "Proxmox — pve.lan")
        self.assertEqual(ProxmoxHost("proxmox://ana@pve!app@pve.lan:8006").token, "ana@pve!app")

    def test_unknown_certificate_never_gets_the_token(self):
        fingerprint, trusted = proxmox.certificate(self.uri)
        self.assertFalse(trusted)
        self.assertRegex(fingerprint, r"^([0-9A-F]{2}:){31}[0-9A-F]{2}$")
        with self.assertRaisesRegex(BackendError, "no es de confianza"):
            ProxmoxHost(self.uri, SECRET).check()
        self.assertEqual(self.server.seen, [])

    def test_changed_certificate_never_gets_the_token(self):
        host, port = self.host(), self.server.server_port
        self.assertEqual(len(host.list_vms()), 2)
        self.server.shutdown()
        self.server.server_close()
        other = self.serve("otro", port)
        with self.assertRaisesRegex(BackendError, "cambió"):
            host.list_vms()
        self.assertEqual(other.seen, [])

    def test_secret_only_in_the_keyring(self):
        self.host()
        self.assertEqual(self.keyring.kept, {self.uri: SECRET})
        self.assertNotIn(SECRET, "".join(p.read_text() for p in self.folder.rglob("*") if p.is_file()))
        proxmox._secrets.clear()  # como al abrir BoxEmu otra vez
        self.assertEqual(len(open_host(self.uri).list_vms()), 2)
        proxmox.forget(self.uri)
        self.assertEqual((self.keyring.kept, proxmox._pins()), ({}, {}))

    def test_without_keyring(self):
        with mock.patch.object(proxmox, "_keyring", side_effect=ImportError):
            self.assertFalse(proxmox.remember(self.uri, SECRET, proxmox.certificate(self.uri)[0]))
            self.assertEqual(len(open_host(self.uri).list_vms()), 2)  # hasta cerrar BoxEmu
            proxmox._secrets.clear()
            with self.assertRaisesRegex(BackendError, "llavero"):
                open_host(self.uri).list_vms()

    def test_missing_secret_does_not_insist(self):
        for _ in range(3):
            self.assertEqual(proxmox.secret_of(self.uri), "")
        self.assertEqual(self.keyring.asked, 1)

    def test_problems(self):
        host = self.host()
        self.assertEqual(host.check(), "")
        self.server.permissions = {}
        self.assertIn("Privilege separation", host.check())
        with self.assertRaisesRegex(BackendError, "no aceptó el token"):
            ProxmoxHost(self.uri, "malo", proxmox.certificate(self.uri)[0]).check()
        self.server.shutdown()
        self.server.server_close()
        with self.assertRaisesRegex(BackendError, "No se pudo llegar a 127.0.0.1"):
            host.list_vms()


class GuestTest(ProxmoxCase):
    def test_list(self):
        self.server.configs = {100: {"ostype": "win11", "bios": "ovmf", "scsi0": "local-lvm:vm-100-disk-0,iothread=1,size=32G", "ide2": "none,media=cdrom",
                                     "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr0", "scsihw": "virtio-scsi-single"},
                               101: {"ostype": "debian", "rootfs": "local-lvm:vm-101-disk-0,size=8G",
                                     "net0": "name=eth0,bridge=vmbr0,hwaddr=BC:24:11:00:00:02,ip=dhcp,type=veth"}}
        box, vm = self.host().list_vms()
        self.assertEqual((vm.uuid, vm.name, vm.state, vm.os_id, vm.is_container, vm.node), ("100", "Servidor web", RUNNING, "win11", False, "pve"))
        self.assertEqual((box.state, box.os_id, box.is_container, box.max_memory), (OFF, "linux", True, 4 * 2**30))
        self.assertEqual(vm.can, {"start", "shutdown", "reset", "poweroff"})
        text = {title: rows for _, title, rows in vm.blocks}
        self.assertEqual(text["Almacenamiento"], (("scsi0", "local-lvm:vm-100-disk-0 (32G)"),))
        self.assertEqual(text["Red"], (("net0", "vmbr0"),))
        self.assertIn(("Firmware", "UEFI"), text["Sistema"])
        self.assertEqual({t: r for _, t, r in box.blocks}["Red"], (("eth0", "vmbr0 · dhcp"),))

    def test_states(self):
        see = lambda **changes: describe("u", {**VM, **changes}, {})
        self.assertEqual(see(status="stopped", lock="suspended").state, SAVED)
        self.assertEqual(see(qmpstatus="paused").state, PAUSED)
        self.assertEqual(see(template=1, status="stopped").can, frozenset())
        self.assertEqual((see(status="unknown").state, see(status="unknown").can), (OFF, frozenset()))

    def test_read_only_token(self):
        self.server.permissions = {"/": {"VM.Audit": 1}}
        self.assertEqual({v.can for v in self.host().list_vms()}, {frozenset()})

    def test_configurations_are_not_read_every_time(self):
        host, read = self.host(), lambda: sum(path.endswith("/config") for _, path, _ in self.server.seen)
        for _ in range(3):
            host.list_vms()
        self.assertEqual(read(), 2)
        host.AGE = -1
        host.list_vms()
        self.assertEqual(read(), 4)

    def test_loads(self):
        host = self.host()
        with mock.patch.object(proxmox, "time", SimpleNamespace(monotonic=lambda: self.now)):
            self.now = 100.0
            host.list_vms()
            first = host.loads()
            self.assertEqual(list(first), ["100"])  # la apagada no consume
            self.assertEqual((first["100"].cpu, first["100"].memory, first["100"].net), (12.5, 2**30, None))  # la mitad de 2 entre 8
            self.now = 110.0
            self.server.resources = [{**VM, "netin": 3000}, BOX]  # sin permiso para ver los nodos
            host.list_vms()
            again = host.loads()["100"]
            self.assertEqual((again.cpu, again.net, again.disk), (50.0, (200.0, 0.0), (0.0, 0.0)))
            self.now = 116.0
            host.list_vms()
            self.assertEqual(host.loads()["100"].net, (200.0, 0.0))  # el servidor aún no renueva sus datos
            self.now = 140.0
            self.server.resources = [{**VM, "netin": 3000, "cpu": -0.036}]
            host.list_vms()
            self.assertEqual(host.loads()["100"].cpu, 0)
            self.assertEqual(host.loads()["100"].net, (0.0, 0.0))

    def test_log(self):
        host = self.host()
        vm = host.get("100")
        self.assertIn("No hay tareas", host.log_text(vm))
        self.server.tasks = [{"starttime": 2, "type": "qmstop", "user": "ana@pve"}, {"starttime": 1, "type": "qmstart", "user": "ana@pve", "status": "OK"}]
        first, second = host.log_text(vm).splitlines()
        self.assertIn("qmstart", first)
        self.assertIn("En curso", second)


class ActionTest(ProxmoxCase):
    def test_actions(self):
        host = self.host()
        host.start("101")
        host.shutdown("100")
        host.reset("100")
        host.reset("101")
        host.power_off("101")
        self.assertEqual(self.posts(), [
            ("/nodes/pve2/lxc/101/status/start", {}), ("/nodes/pve/qemu/100/status/shutdown", {}), ("/nodes/pve/qemu/100/status/reset", {}),
            ("/nodes/pve2/lxc/101/status/reboot", {}), ("/nodes/pve2/lxc/101/status/stop", {"overrule-shutdown": ["1"]})])

    def test_old_server_does_not_know_the_option(self):
        self.server.old = True
        self.host().power_off("100")
        self.assertEqual([body for _, body in self.posts()], [{"overrule-shutdown": ["1"]}, {}])

    def test_failed_task(self):
        self.server.result = "start failed: storage 'nas' is not online"
        with self.assertRaisesRegex(BackendError, "'nas' is not online\nmount.nfs: Connection timed out$"):
            self.host().start("101")
        self.server.result = "WARNINGS: 1"
        self.host().start("101")

    def test_fresh_state_after_acting(self):
        """El resumen del clúster sigue diciendo «apagada» unos segundos."""
        host = self.host()
        self.server.current = {"status": "running", "qmpstatus": "running"}
        self.assertEqual(host.list_vms()[0].state, OFF)
        host.start("101")
        self.assertEqual(host.list_vms()[0].state, RUNNING)

    def test_gone(self):
        with self.assertRaisesRegex(BackendError, "ya no existe"):
            self.host().start("999")


class DialogTest(ProxmoxCase):
    """La ventana «Añadir conexión» y la principal, sin pantalla."""

    def setUp(self):
        super().setUp()
        from tests import test_gui
        self.gui = test_gui

    def dialog(self):
        from boxemu.ui.wizard import PROXMOX, ConnectionDialog
        dialog = ConnectionDialog(None)
        self.addCleanup(dialog.deleteLater)
        self.assertTrue(dialog.form.isRowVisible(dialog.uri))
        self.assertFalse(dialog.form.isRowVisible(dialog.server))
        dialog.kind.setCurrentIndex(dialog.kind.findData(PROXMOX))
        self.assertFalse(dialog.form.isRowVisible(dialog.uri))
        dialog.server.setText(f"https://127.0.0.1:{self.server.server_port}/")
        dialog.token.setText("ana@pve!app")
        dialog.secret.setText(SECRET)
        return dialog

    def test_certificate_is_shown_before_sending_the_token(self):
        dialog = self.dialog()
        dialog._try()
        self.assertTrue(self.gui.wait_for(lambda: dialog._pin))
        self.assertIn(proxmox.certificate(self.uri)[0], dialog.status.text())
        self.assertEqual((self.server.seen, self.keyring.kept, dialog.result()), ([], {}, 0))
        dialog.server.textEdited.emit("")  # otro servidor: la aprobación ya no vale
        self.assertEqual(dialog._pin, "")
        dialog._try()
        self.assertTrue(self.gui.wait_for(lambda: dialog._pin))
        dialog._try()
        self.assertTrue(self.gui.wait_for(lambda: dialog.result() == 1))
        self.assertEqual((dialog.uri.text(), dialog.warning, self.keyring.kept), (self.uri, "", {self.uri: SECRET}))

    def test_wrong_secret_is_not_kept(self):
        dialog = self.dialog()
        dialog.secret.setText("malo")
        dialog._try()
        self.assertTrue(self.gui.wait_for(lambda: dialog._pin))
        dialog._try()
        self.assertTrue(self.gui.wait_for(lambda: "no aceptó" in dialog.status.text()))
        self.assertTrue(dialog.box.button(dialog.box.StandardButton.Ok).isEnabled())
        self.assertEqual((self.keyring.kept, proxmox._pins()), ({}, {}))

    def test_cancelled_while_connecting_keeps_nothing(self):
        dialog = self.dialog()
        dialog._try()
        self.assertTrue(self.gui.wait_for(lambda: dialog._pin))
        going = threading.Event()
        with mock.patch.object(ProxmoxHost, "check", lambda _: going.wait(5) and ""):
            dialog._try()
            dialog.reject()
            going.set()
            self.assertTrue(self.gui.wait_for(lambda: dialog.uri.text()))
        self.assertEqual((self.keyring.kept, proxmox._pins()), ({}, {}))

    def test_main_window(self):
        self.host()
        self.server.configs = {100: {"scsi0": "local-lvm:vm-100-disk-0,size=32G"}}
        window = self.gui.MainWindow([self.uri])
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        window.show()
        keys = [(self.uri, "100"), (self.uri, "101")]
        self.assertTrue(self.gui.wait_for(lambda: all(k in window.items for k in keys)))
        self.assertEqual(window.groups[self.uri].text(0), f"Proxmox — 127.0.0.1:{self.server.server_port}")
        enabled = lambda: {k for k in ("start", "show", "settings", "delete", "pause", "shutdown", "reset", "poweroff", "clone")
                           if window.actions_[k].isEnabled()}
        window.go_to(keys[0])
        self.assertEqual(enabled(), {"shutdown", "reset", "poweroff"})
        for key in keys:  # sin pantalla ni consola no hay nada que cargar
            window.details.preview.show_vm(replace(window.items[key].data(0, self.gui.VM_ROLE), state=RUNNING))
            self.assertIn("Sin imagen", window.details.preview.text())
        window.go_to(keys[1])
        self.assertEqual(enabled(), {"start"})
        window.start_vm()
        self.assertTrue(self.gui.wait_for(self.posts))
        self.assertEqual(self.posts()[0][0], "/nodes/pve2/lxc/101/status/start")
        self.assertTrue(self.gui.wait_for(lambda: not window._busy))


if __name__ == "__main__":
    unittest.main()
