"""Proxmox VE con un servidor HTTPS simulado y un llavero de mentira: nunca se toca el del usuario."""
import base64
import hashlib
import http.server
import json
import os
import shutil
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from boxemu import proxmox, spice
from boxemu import proxmox_manage as manage
from boxemu.containers import web_url
from boxemu.backend import OFF, PAUSED, RUNNING, SAVED, BackendError
from boxemu.hosts import open_host
from boxemu.importer import Cancelled
from boxemu.proxmox import ProxmoxHost, describe, make_uri
from tests import test_vnc as fake

SECRET = "12345678-aaaa-bbbb-cccc-1234567890ab"
VM = {"type": "qemu", "vmid": 100, "node": "pve", "name": "Servidor web", "status": "running", "maxmem": 4 * 2**30, "mem": 2**30,
      "maxcpu": 2, "cpu": 0.5, "netin": 1000, "netout": 500, "diskread": 0, "diskwrite": 0, "template": 0}
BOX = {**VM, "type": "lxc", "vmid": 101, "name": "correo", "status": "stopped", "node": "pve2"}
NODE = {"type": "node", "node": "pve", "maxcpu": 8}


TICKET = {"type": "spice", "host": "pvespiceproxy:pase", "tls-port": 61000, "proxy": "http://127.0.0.1:3128", "password": "una vez",
          "ca": "-----BEGIN CERTIFICATE-----\\nabc\\n-----END CERTIFICATE-----\\n", "host-subject": "OU=PVE Cluster Node,CN=pve"}


class Queue(list):
    """Respuestas distintas a la misma petición, en orden."""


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
        body = parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode(), keep_blank_values=True)
        if self.command == "DELETE":
            body = parse_qs(url.query)
        s.seen.append((self.command, path, body))
        code, data = 200, None
        if self.headers.get("Authorization") != f"PVEAPIToken=ana@pve!app={SECRET}":
            code = 401
        elif (self.command, path) in s.replies:
            data = s.replies[self.command, path]
            data = data.pop(0) if isinstance(data, Queue) else data
        elif path == "/access/permissions":
            data = s.permissions
        elif path == "/cluster/resources":
            data = [dict(r) for r in s.resources]
        elif path.endswith("/config"):
            data = s.configs.get(int(path.split("/")[4]), {})
        elif path.endswith("/status/current"):
            code, data = (200, s.current) if "/pve-ida/" not in path else (500, None)
        elif path.endswith("/vncproxy"):
            code, data = (200, {"port": "5900", "ticket": fake.PASSWORD, "cert": ""}) if s.console else (403, None)
        elif path.endswith("/vncwebsocket"):
            return self._screen(parse_qs(url.query))
        elif path.endswith("/spiceproxy"):
            code, data = (200, TICKET) if s.console else (403, None)
        elif path.endswith("/tasks"):
            data = s.tasks
        elif path.endswith("/log"):
            data = [{"n": 1, "t": "mount.nfs: Connection timed out"}, {"n": 2, "t": "TASK ERROR: start failed"}]
        elif "/tasks/" in path:
            data = {"status": "stopped", "exitstatus": s.result}
        elif self.command != "GET":
            if "overrule-shutdown" in body and s.old:
                code = 400
            data = "UPID:pve2:0001:0002:0003:accion:1:ana@pve!app:"
        elif path == "/version":
            data = {"version": "9.3"}
        raw = json.dumps({"data": data} if code == 200 else {
            "data": None, "message": "Permission check failed (/vms/100, VM.Console)"} if code == 403 else {
            "data": None, "message": "Parameter verification failed.", "errors": {"overrule-shutdown": "not defined"}}).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _screen(self, query):
        s, key = self.server, self.headers["Sec-WebSocket-Key"]
        good = query == {"port": ["5900"], "vncticket": [fake.PASSWORD]}
        mark = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.connection.sendall(f"HTTP/1.1 {'101 Switching Protocols' if good else '401 No'}\r\nSec-WebSocket-Accept: {mark}\r\n\r\n".encode())
        self.close_connection = True
        if good:
            s.entered.append(1)
            s.gate.wait(20)
            s.screens.append(fake.Server(self.connection, paint=s.paint))
            s.screens[-1].thread.join()

    do_GET = do_POST = do_PUT = do_DELETE = _answer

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
        server.current, server.result, server.old, server.console = {}, "OK", False, True
        server.screens, server.paint, server.replies = [], None, {}
        server.entered, server.gate = [], threading.Event()  # gate cerrada: el servidor aún no saluda
        server.gate.set()
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder, self.keyring = Path(folder.name), FakeKeyring()
        for patch in (mock.patch.dict(os.environ, {"XDG_DATA_HOME": folder.name}), mock.patch.dict(proxmox._secrets, clear=True),
                      mock.patch.object(proxmox, "keychain", None),  # el llavero simulado, también en Windows
                      mock.patch.object(proxmox, "_keyring", lambda: (self.keyring, None))):
            patch.start()
            self.addCleanup(patch.stop)
        self.server = self.serve()
        self.uri = make_uri(f"127.0.0.1:{self.server.server_port}", "ana@pve!app")

    def host(self) -> ProxmoxHost:
        proxmox.remember(self.uri, SECRET, proxmox.certificate(self.uri)[0])
        return open_host(self.uri)

    def sent(self):
        """[(método, ruta sin el nodo, valores)] de lo que cambia algo."""
        return [(m, path.partition("/pve")[2].removeprefix("2"), {k: v[0] for k, v in body.items()}) for m, path, body in self.server.seen if m != "GET"]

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
        self.assertEqual((vm.can, vm.can - box.can), ({"start", "pause", "shutdown", "reset", "poweroff", "show"}, {"pause"}))
        text = {title: rows for _, title, rows in vm.blocks}
        self.assertEqual(text["Almacenamiento"], (("scsi0", "local-lvm:vm-100-disk-0 (32G)"),))
        self.assertEqual(text["Red"], (("net0", "vmbr0"),))
        self.assertIn(("Firmware", "UEFI"), text["Sistema"])
        self.assertEqual({t: r for _, t, r in box.blocks}["Red"], (("eth0", "vmbr0 · dhcp"),))

    def test_states(self):
        see = lambda **changes: describe("u", {**VM, **changes}, {})
        self.assertEqual(see(status="stopped", lock="suspended").state, SAVED)
        self.assertEqual((see(qmpstatus="paused").state, see(qmpstatus="suspended").state, see(qmpstatus="running").state), (PAUSED, PAUSED, RUNNING))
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

    def test_pause(self):
        """El resumen del clúster no distingue una máquina en pausa."""
        host, listing = self.host(), "/nodes/pve/qemu"
        self.server.replies["GET", listing] = [{"vmid": 100, "status": "running", "qmpstatus": "paused"}]
        self.assertEqual({v.uuid: v.state for v in host.list_vms()}, {"100": PAUSED, "101": OFF})
        host.list_vms()
        self.assertEqual([(p, b) for _, p, b in self.server.seen if p.endswith("/qemu")], [(listing, {})])  # ni en cada sondeo ni en nodos sin máquinas encendidas
        self.server.current = {"status": "running", "qmpstatus": "paused"}
        host.start("100")
        self.server.current = {"status": "running", "qmpstatus": "running"}
        state = lambda: next(v.state for v in host.list_vms() if v.uuid == "100")
        self.assertEqual(state(), RUNNING)
        host._watch.clear()
        self.assertEqual(state(), RUNNING)  # al dejar de vigilarla no vuelve la pausa de antes
        host.pause("100")
        self.assertEqual(self.posts(), [("/nodes/pve/qemu/100/status/resume", {}), ("/nodes/pve/qemu/100/status/suspend", {})])
        host._watch.clear()
        host._asleep.clear()
        self.server.replies["GET", listing] = None  # sin respuesta útil se ve como dice el resumen
        self.assertEqual(state(), RUNNING)

    def test_gone(self):
        with self.assertRaisesRegex(BackendError, "ya no existe"):
            self.host().start("999")


WITH_SPICE = mock.patch.dict(sys.modules, {"gi": mock.Mock()})  # como si la biblioteca estuviera instalada


CONFIG = {"name": "web", "cores": 2, "sockets": 2, "memory": "2048", "balloon": 1024, "digest": "abc", "description": "hola\n",
          "scsi0": "local-lvm:vm-100-disk-0,iothread=1,size=32G", "ide2": "local:iso/viejo.iso,media=cdrom,size=4M",
          "unused0": "local-lvm:vm-100-disk-1", "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr0,firewall=1,tag=5"}
BOXED = {"hostname": "correo", "memory": 512, "rootfs": "local-lvm:vm-101-disk-0,size=8G", "mp0": "local-lvm:vm-101-disk-1,mp=/datos,backup=1,size=4G",
         "net0": "name=eth0,bridge=vmbr0,hwaddr=BC:24:11:00:00:02,ip=dhcp,type=veth"}


class SetupTest(unittest.TestCase):
    """Qué se envía al cambiar la configuración: solo lo que cambió."""

    def test_read(self):
        s = manage.read_setup(CONFIG, False)
        self.assertEqual((s.name, s.cpus, s.memory, s.autostart, s.notes), ("web", 4, 2048, False, "hola"))
        self.assertEqual([(d.key, d.gib, d.cd, d.unused) for d in s.drives],
                         [("ide2", 4 / 1024, True, False), ("scsi0", 32, False, False), ("unused0", 0, False, True)])
        self.assertEqual(s.nics, (manage.Nic("net0", "vmbr0", "virtio", ""),))
        s = manage.read_setup(BOXED, True)
        self.assertEqual(([(d.key, d.mount) for d in s.drives], s.cpus, s.nics[0].ip), ([("mp0", "/datos"), ("rootfs", "/")], 0, "dhcp"))
        self.assertEqual(manage.read_setup({"memory": "current=4096", "net0": "model=e1000,macaddr=BC:24:11:00:00:01"}, False).memory, 4096)

    def test_nothing_changed(self):
        for config, box in ((CONFIG, False), (BOXED, True)):
            self.assertEqual(manage.changes(config, manage.read_setup(config, box), box), ([], {}, []))

    def test_machine(self):
        s = manage.read_setup(CONFIG, False)
        cd, disk, loose = s.drives
        change = lambda **new: manage.changes(CONFIG, replace(s, **new), False)
        self.assertEqual(change(cpus=8, memory=512, name="otra", autostart=True, notes="")[1],
                         {"name": "otra", "cores": 4, "memory": 512, "balloon": 512, "onboot": 1, "description": ""})
        self.assertEqual(change(cpus=3)[1], {"cores": 3, "sockets": 1})
        self.assertEqual(change(drives=(cd, replace(disk, gib=40), loose)), ([], {}, [("scsi0", 40)]))
        self.assertEqual(change(drives=(cd, loose)), ([], {"delete": "scsi0"}, []))
        self.assertEqual(change(drives=(cd, disk)), (["unused0"], {}, []))
        self.assertEqual(change(drives=(cd, disk, manage.Drive("", loose.volume))), ([], {"scsi1": loose.volume}, []))  # se conecta: no se borra
        self.assertEqual(change(drives=(*s.drives, manage.Drive("", "zfs", 10)))[1], {"scsi1": "zfs:10"})
        self.assertEqual(change(drives=(*s.drives, manage.Drive("", "local", 10, qcow2=True)))[1], {"scsi1": "local:10,format=qcow2"})
        self.assertEqual(change(drives=(replace(cd, volume=""), disk, loose))[1], {"ide2": "none,media=cdrom"})
        self.assertEqual(change(nics=(replace(s.nics[0], model="e1000", bridge="vmbr1"), manage.Nic("", "vmbr2")))[1], {
            "net0": "e1000=BC:24:11:00:00:01,bridge=vmbr1,firewall=1,tag=5", "net1": "virtio,bridge=vmbr2,firewall=1"})
        self.assertEqual(change(nics=())[1], {"delete": "net0"})

    def test_container(self):
        s = manage.read_setup(BOXED, True)
        data, root = s.drives
        change = lambda **new: manage.changes(BOXED, replace(s, **new), True)
        self.assertEqual(change(cpus=2, name="mail")[1], {"cores": 2, "hostname": "mail"})
        self.assertEqual(manage.changes({**BOXED, "cores": 2}, s, True)[1], {"delete": "cores"})
        self.assertEqual(change(drives=(replace(data, mount="/srv"), root, manage.Drive("", "zfs", 3, mount="/mnt/x")))[1], {
            "mp0": "local-lvm:vm-101-disk-1,mp=/srv,backup=1,size=4G", "mp1": "zfs:3,mp=/mnt/x"})
        fixed = replace(s.nics[0], ip="10.0.0.5/24", gateway="10.0.0.1")
        value = change(nics=(fixed,))[1]["net0"]
        self.assertEqual(value, "name=eth0,bridge=vmbr0,hwaddr=BC:24:11:00:00:02,ip=10.0.0.5/24,type=veth,gw=10.0.0.1")
        self.assertEqual(manage.changes({**BOXED, "net0": value}, s, True)[1], {"net0": BOXED["net0"]})
        self.assertEqual(change(nics=(*s.nics, manage.Nic("", "vmbr1")))[1], {"net1": "name=eth1,bridge=vmbr1,firewall=1,type=veth,ip=dhcp"})

    def test_problems(self):
        s = manage.read_setup(BOXED, True)
        self.assertEqual(manage.problem(s, True), "")
        for wrong in ({"name": "mi correo"}, {"drives": (*s.drives, manage.Drive("", "zfs", 1))}, {"drives": (*s.drives, manage.Drive("", "zfs", 1, mount="/datos"))},
                      {"nics": (replace(s.nics[0], ip="10.0.0.5"),)}):
            self.assertTrue(manage.problem(replace(s, **wrong), True), wrong)

    def test_names(self):
        self.assertEqual([manage.host_name(t) for t in ("Mi máquina ñ", "a..b", "-x-", "日本")], ["Mi-maquina-n", "a.b", "x", ""])
        self.assertEqual(manage.snapshot_name("Instantánea 1"), "Instantanea_1")
        self.assertEqual(manage.snapshot_name("Instantánea 1", {"Instantanea_1"}), "Instantanea_1_2")
        for odd in ("1", "日本", "current", "", "x" * 90):
            self.assertRegex(manage.snapshot_name(odd), r"^(?!current$)[A-Za-z][A-Za-z0-9_-]{1,39}$")

    def test_creation(self):
        new = manage.NewGuest("pve", "web", False, 2, 2048, "zfs", 32, "vmbr0", "local:iso/a.iso")
        values = manage.creation(new, "105")
        self.assertEqual((values["scsi0"], values["net0"], values["boot"]), ("zfs:32,discard=on,iothread=1", "virtio,bridge=vmbr0,firewall=1", "order=scsi0;ide2;net0"))
        self.assertFalse({"bios", "tpmstate0", "vga"} & set(values))
        self.assertEqual(manage.creation(replace(new, qcow2=True), "105")["scsi0"], "zfs:32,format=qcow2,discard=on,iothread=1")
        everything = frozenset({"images"})
        self.assertEqual([s.name for s in manage.Place("pve", (manage.Storage("local", everything, 1, "dir"), manage.Storage("rapido", everything, 1, "lvmthin"))).keeping("images")],
                         ["rapido", "local"])
        values = manage.creation(replace(new, system="win11", bridge=""), "105")
        self.assertEqual((values["bios"], values["tpmstate0"], values["sata0"], values["boot"]), ("ovmf", "zfs:1,version=v2.0", "zfs:32,discard=on", "order=sata0;ide2"))
        values = manage.creation(replace(new, container=True, password="secreta", source="local:vztmpl/a.tar.zst"), "105")
        self.assertEqual((values["hostname"], values["rootfs"], values["unprivileged"]), ("web", "zfs:32", 1))


class DiskTest(ProxmoxCase):
    """Los discos de Proxmox en «Discos e imágenes»."""

    def setUp(self):
        super().setUp()
        s = self.server
        store = {"type": "storage", "status": "available", "content": "images,rootdir"}
        s.resources = [VM, BOX, {**VM, "vmid": 102, "name": "molde", "template": 1}, {**store, "node": "pve", "storage": "lvm"}, {**store, "node": "pve2", "storage": "lvm"},
                       {**store, "node": "pve", "storage": "nas", "shared": 1}, {**store, "node": "pve2", "storage": "nas", "shared": 1},
                       {**store, "node": "pve", "storage": "iso", "content": "iso"}, {**store, "node": "pve", "storage": "roto", "status": "unknown"}]
        gib = 2**30
        disk = lambda volume, number, size=gib: {"volid": volume, "vmid": number, "size": size, "format": "raw", "content": "images"}
        s.replies = {
            ("GET", "/nodes/pve/qemu/100/pending"): [
                {"key": "scsi0", "value": "lvm:vm-100-disk-0,size=8G"}, {"key": "efidisk0", "value": "lvm:vm-100-disk-1,size=4M"},
                {"key": "ide2", "value": "iso:iso/a.iso,media=cdrom"}, {"key": "unused0", "value": "lvm:vm-100-disk-2"}, {"key": "memory", "value": 512},
                {"key": "scsi1", "value": "nas:100/vm-100-disk-0.qcow2,size=3G", "pending": "nas:100/vm-100-disk-1.qcow2,size=4G"}],
            ("GET", "/nodes/pve2/lxc/101/pending"): [{"key": "rootfs", "value": "lvm:vm-101-disk-0,size=2G"}, {"key": "mp0", "value": "volume=lvm:vm-100-disk-2,mp=/x,size=1G"}],
            ("GET", "/nodes/pve/qemu/102/pending"): [{"key": "scsi0", "value": "lvm:base-102-disk-0,size=2G"}],
            ("GET", "/nodes/pve/storage/lvm/content"): [
                disk("lvm:vm-100-disk-0", 100, 8 * gib), disk("lvm:vm-100-disk-1", 100, 2**22), disk("lvm:vm-100-disk-2", 100), disk("lvm:vm-100-disk-7", 100),
                disk("lvm:vm-900-disk-0", 900), disk("lvm:vm-901-disk-0", "901"), disk("lvm:base-102-disk-0", 102), disk("lvm:vm-100-cloudinit", 100, 2**22)],
            ("GET", "/nodes/pve2/storage/lvm/content"): [disk("lvm:vm-101-disk-0", 101, 2 * gib)],
            ("GET", "/nodes/pve/storage/nas/content"): [{**disk("nas:902/vm-902-disk-0.qcow2", 902), "used": 5}],
            ("GET", "/cluster/nextid"): Queue(["900"])}

    def test_list(self):
        found = {m.id: m for m in self.host().media()}
        self.assertEqual({k: (m.used_by, m.spare, m.grows) for k, m in found.items()}, {
            "pve|lvm:vm-100-disk-0": (("Servidor web",), "", True),
            "pve|lvm:vm-100-disk-2": ((), "Servidor web", False),  # en el otro nodo hay uno que se llama igual
            "pve2|lvm:vm-100-disk-2": (("correo",), "", True),
            "pve|lvm:vm-100-disk-7": (("Servidor web",), "", False),  # quizá de una instantánea
            "pve|nas:100/vm-100-disk-0.qcow2": (("Servidor web",), "", True), "pve|nas:100/vm-100-disk-1.qcow2": (("Servidor web",), "", True),
            "pve2|lvm:vm-101-disk-0": (("correo",), "", True), "pve|lvm:base-102-disk-0": (("molde",), "", False),
            "pve|lvm:vm-900-disk-0": ((), "", False), "pve|lvm:vm-901-disk-0": ((), "", False), "pve|nas:902/vm-902-disk-0.qcow2": ((), "", False)})
        disk, shared = found["pve|lvm:vm-100-disk-0"], found["pve|nas:902/vm-902-disk-0.qcow2"]
        self.assertEqual((disk.name, disk.place, disk.capacity, disk.size), ("vm-100-disk-0", "lvm", 8 * 2**30, -1))
        self.assertEqual((shared.name, shared.size), ("vm-902-disk-0.qcow2", 5))
        self.assertEqual(self.sent(), [])

    def test_delete(self):
        host = self.host()
        for key in ("pve|lvm:vm-100-disk-0", "pve|lvm:vm-100-disk-7", "pve2|lvm:vm-101-disk-0", "pve|nas:902/vm-902-disk-0.qcow2", "pve|lvm:no-existe"):
            with self.assertRaises(BackendError):
                host.delete_medium("disk", key)
        self.assertEqual(self.sent(), [])
        host.delete_medium("disk", "pve|lvm:vm-900-disk-0")
        self.assertEqual([x[:2] for x in self.sent()], [("DELETE", "/storage/lvm/content/lvm%3Avm-900-disk-0")])
        self.server.replies["GET", "/cluster/nextid"] = "555"  # el 901 está ocupado por una máquina que el token no ve
        with self.assertRaisesRegex(BackendError, "901"):
            host.delete_medium("disk", "pve|lvm:vm-901-disk-0")
        self.server.seen.clear()
        self.server.configs = {100: {"unused0": "lvm:otro", "digest": "abc"}}  # cambió entre que se miró y se borra
        with self.assertRaises(BackendError):
            host.delete_medium("disk", "pve|lvm:vm-100-disk-2")
        self.assertEqual(self.sent(), [])
        self.server.configs = {100: {"unused0": "lvm:vm-100-disk-2", "digest": "abc"}}
        host.delete_medium("disk", "pve|lvm:vm-100-disk-2")
        self.assertEqual(self.sent(), [("POST", "/qemu/100/config", {"delete": "unused0", "digest": "abc"})])

    def test_unplug(self):
        host = self.host()
        for key in ("pve2|lvm:vm-101-disk-0", "pve|lvm:vm-900-disk-0", "pve|lvm:vm-100-disk-7"):  # principal de un contenedor, sin máquina, de una instantánea
            with self.assertRaises(BackendError):
                host.unplug_disk(key)
        self.server.configs = {100: {"scsi0": "lvm:otro,size=8G", "digest": "abc"}}
        with self.assertRaises(BackendError):
            host.unplug_disk("pve|lvm:vm-100-disk-0")
        self.assertEqual(self.sent(), [])
        self.server.configs = {100: {"scsi0": "lvm:vm-100-disk-0,size=8G", "digest": "abc"}, 101: {"mp0": "volume=lvm:vm-100-disk-2,mp=/x", "digest": "def"}}
        self.assertEqual(host.unplug_disk("pve|lvm:vm-100-disk-0"), "")
        self.server.replies["GET", "/nodes/pve2/lxc/101/pending"].append({"key": "mp0", "value": "volume=lvm:vm-100-disk-2,mp=/x", "delete": 1})
        self.assertIn("correo", host.unplug_disk("pve2|lvm:vm-100-disk-2"))
        self.assertEqual(self.sent(), [("POST", "/qemu/100/config", {"delete": "scsi0", "digest": "abc"}), ("PUT", "/lxc/101/config", {"delete": "mp0", "digest": "def"})])

    def test_duplicate(self):
        host = self.host()
        self.server.configs = {100: {"scsi0": "lvm:vm-100-disk-0,size=8G", "digest": "abc"}}
        for key, target, said in (("pve|lvm:vm-100-disk-0", "100", "apagar"), ("pve2|lvm:vm-101-disk-0", "100", "contenedores"), ("pve|lvm:base-102-disk-0", "101", "contenedores")):
            with self.assertRaisesRegex(BackendError, said):
                host.duplicate_disk(key, target, "lvm")
        self.server.resources[0] = {**VM, "status": "stopped"}
        self.server.current = {"status": "running"}  # recién encendida: el resumen aún dice que no
        with self.assertRaisesRegex(BackendError, "apagar"):
            open_host(self.uri).duplicate_disk("pve|lvm:vm-100-disk-0", "100", "nas")
        self.assertEqual(self.sent(), [])
        self.server.current = {}
        host = open_host(self.uri)
        host.duplicate_disk("pve|lvm:vm-100-disk-0", "100", "nas", True)
        self.assertEqual(self.sent(), [("POST", "/qemu/100/config", {"scsi1": "nas:0,import-from=lvm:vm-100-disk-0,format=qcow2", "digest": "abc"})])

    def test_move_to_another_storage(self):
        host = self.host()
        self.assertEqual(host.edit_disk("pve|lvm:vm-100-disk-0", "lvm"), "pve|lvm:vm-100-disk-0")  # ya está ahí
        for key, said in (("pve|lvm:vm-100-disk-7", "conectados"), ("pve2|lvm:vm-101-disk-0", "apagar")):
            with self.assertRaisesRegex(BackendError, said):
                self.server.resources[1] = {**BOX, "status": "running"}
                open_host(self.uri).edit_disk(key, "nas")
        self.assertEqual(self.sent(), [])
        self.server.current = {"status": "stopped"}  # recién apagado: el resumen aún dice que no
        host = open_host(self.uri)
        host.edit_disk("pve|lvm:vm-100-disk-0", "nas", 9)  # las máquinas, también encendidas
        host.edit_disk("pve2|lvm:vm-101-disk-0", "nas")
        self.assertEqual(self.sent(), [("PUT", "/qemu/100/resize", {"disk": "scsi0", "size": "9G"}),
                                       ("POST", "/qemu/100/move_disk", {"disk": "scsi0", "storage": "nas", "delete": "1"}),
                                       ("POST", "/lxc/101/move_volume", {"volume": "rootfs", "storage": "nas", "delete": "1"})])

    def test_grow_and_create(self):
        host = self.host()
        with self.assertRaises(BackendError):
            host.resize_disk("pve|lvm:vm-100-disk-0", 8)
        with self.assertRaises(BackendError):
            host.resize_disk("pve|lvm:vm-100-disk-2", 9)  # no está conectado
        host.resize_disk("pve|lvm:vm-100-disk-0", 9)
        host.resize_disk("pve2|lvm:vm-101-disk-0", 3)
        self.assertEqual(self.sent(), [("PUT", "/qemu/100/resize", {"disk": "scsi0", "size": "9G"}), ("PUT", "/lxc/101/resize", {"disk": "rootfs", "size": "3G"})])
        self.server.seen.clear()
        self.server.configs = {100: {"scsi0": "lvm:vm-100-disk-0,size=8G", "digest": "abc"}, 101: {"rootfs": "lvm:vm-101-disk-0,size=2G"}}
        host.new_disk("100", "lvm", 5)
        host.new_disk("101", "lvm", 5, "/mnt/data")
        with self.assertRaises(BackendError):
            host.new_disk("101", "lvm", 5, "sin barra")
        self.assertEqual([x[1:] for x in self.sent()], [("/qemu/100/config", {"scsi1": "lvm:5", "digest": "abc"}),
                                                        ("/lxc/101/config", {"mp0": "lvm:5,mp=/mnt/data"})])


class ManageTest(ProxmoxCase):
    ALL = dict.fromkeys(proxmox.MANAGE.split(), 1)

    def test_what_each_token_can_do(self):
        extra = {"snapshots", "backups", "clone", "delete", "settings"}
        host = self.host()
        self.assertFalse(host.list_vms()[0].can & extra or host.can_make)
        self.server.permissions, host = {"/": self.ALL}, open_host(self.uri)
        self.server.resources = [VM, {**BOX, "template": 1}]
        box, vm = host.list_vms()
        self.assertTrue(vm.can > extra and host.can_make)
        self.assertEqual(box.can, extra - {"snapshots"})
        self.assertIn(proxmox.MANAGE, proxmox.SETUP)

    def test_snapshots(self):
        host, path = self.host(), "/nodes/pve/qemu/100/snapshot"
        self.server.replies["GET", path] = [
            {"name": "current", "parent": "dos"}, {"name": "dos", "parent": "uno", "snaptime": 20, "vmstate": 1}, {"name": "uno", "snaptime": 10, "description": "x\n"}]
        one, two = host.snapshots("100")
        self.assertEqual((one.name, one.description, one.state, one.current, two.parent, two.state, two.current),
                         ("uno", "x", "disks", False, "uno", "running", True))
        host.take_snapshot("100", "uno", "nota", True)
        host.take_snapshot("100", "Año nuevo", "")
        host.restore_snapshot("100", "uno")
        host.delete_snapshot("100", "uno")
        self.assertEqual(self.sent(), [
            ("POST", "/qemu/100/snapshot", {"snapname": "uno_2", "description": "uno\nnota", "vmstate": "1"}),
            ("POST", "/qemu/100/snapshot", {"snapname": "Ano_nuevo", "description": "Año nuevo"}),
            ("POST", "/qemu/100/snapshot/uno/rollback", {}), ("DELETE", "/qemu/100/snapshot/uno", {})])

    def test_backups(self):
        host, seen = self.host(), []
        self.server.replies = {
            ("GET", "/nodes/pve2/storage"): [{"storage": "nas", "content": "backup,iso", "avail": 5 * 2**30, "active": 1}, {"storage": "roto", "content": "backup", "active": 0}],
            ("GET", "/nodes/pve2/storage/nas/content"): [{"volid": "nas:backup/a", "ctime": 1, "size": 9}, {"volid": "nas:backup/b", "ctime": 2, "size": 9, "protected": 1}],
            ("GET", "/cluster/nextid"): "200"}
        self.server.configs = {101: BOXED}
        places, found = host.backups("101")
        self.assertEqual(([p.name for p in places], [(b.volume, b.protected) for b in found]), (["nas"], [("nas:backup/b", True), ("nas:backup/a", False)]))
        host.back_up("101", "nas", "50 {{a}}\nx", True, seen.append)
        self.assertEqual(host.restore_backup("101", "nas:backup/a"), "101")
        self.assertEqual(host.restore_backup("101", "nas:backup/a", True), "200")
        self.assertEqual(host.restore_backup("100", "nas:backup/c"), "100")
        host.delete_backup("101", "nas:backup/a")
        box = {"ostemplate": "nas:backup/a", "restore": "1", "storage": "local-lvm"}
        self.assertEqual(self.sent(), [
            ("POST", "/vzdump", {"vmid": "101", "storage": "nas", "mode": "stop", "compress": "zstd", "notes-template": "50 { {a}}\\nx"}),
            ("POST", "/lxc", {"vmid": "101", "force": "1", **box}), ("POST", "/lxc", {"vmid": "200", "unique": "1", **box}),
            ("POST", "/qemu", {"vmid": "100", "force": "1", "archive": "nas:backup/c"}), ("DELETE", "/storage/nas/content/nas%3Abackup%2Fa", {})])

    def test_progress_and_cancel(self):
        host, seen, task = self.host(), [], "/nodes/pve2/tasks/UPID%3Apve2%3A0001%3A0002%3A0003%3Aaccion%3A1%3Aana%40pve%21app%3A"
        going = {"status": "running"}
        self.server.replies = {("GET", f"{task}/status"): Queue([going, going, {"status": "stopped", "exitstatus": "unexpected status"}]),
                               ("GET", f"{task}/log"): Queue([[{"n": 1, "t": "INFO:   7% (1 GiB of 9 GiB)"}, {"n": 2, "t": "fin"}], [{"n": 3, "t": "transferred 4 GiB (52.5%)"}]])}
        with mock.patch("boxemu.proxmox_manage.time.sleep"), self.assertRaises(Cancelled):
            host.back_up("100", "nas", progress=seen.append, cancelled=lambda: len(seen) > 0)
        self.assertEqual(seen, [7, 52.5])
        self.assertEqual([m for m, *_ in self.sent()], ["POST", "DELETE"])  # se cancela una sola vez

    def test_clone_and_delete(self):
        host = self.host()
        self.server.replies["GET", "/cluster/nextid"], self.server.current = "200", {"name": "Servidor web", "status": "stopped"}
        self.assertTrue(host.linked_clone_problem("100"))
        self.assertEqual((host.clone("100", "Mi copia"), host.linked_clone("101", "b")), ("200", "200"))
        with self.assertRaisesRegex(BackendError, "Servidor web"):  # el número es ahora de otra
            host.delete("100", True, name="la de antes")
        host.delete("100", True, name="Servidor web")
        self.assertEqual(self.sent(), [("POST", "/qemu/100/clone", {"newid": "200", "full": "1", "name": "Mi-copia"}),
                                       ("POST", "/lxc/101/clone", {"newid": "200", "full": "0", "hostname": "b"}), ("DELETE", "/qemu/100", {"purge": "1"})])

    def test_reconfigure(self):
        host = self.host()
        self.server.configs, self.server.replies = {100: CONFIG, 101: BOXED}, {("GET", "/nodes/pve/storage"): [], ("GET", "/nodes/pve/network"): [{"iface": "vmbr0"}],
                                                                              ("GET", "/nodes/pve/qemu/100/pending"): [{"key": "cores", "value": 2, "pending": 4}]}
        config, place = host.configuration("100")
        self.assertEqual(place.bridges, ("vmbr0",))
        old = manage.read_setup(config, False)
        cd, disk, loose = old.drives
        self.assertTrue(host.reconfigure("100", config, replace(old, cpus=8, drives=(cd, replace(disk, gib=40)))))
        self.assertEqual(self.sent(), [("POST", "/qemu/100/config", {"cores": "4", "digest": "abc"}), ("PUT", "/qemu/100/resize", {"disk": "scsi0", "size": "40G"}),
                                       ("POST", "/qemu/100/config", {"delete": "unused0"})])
        self.server.seen.clear()
        self.assertFalse(host.reconfigure("101", BOXED, replace(manage.read_setup(BOXED, True), memory=1024)))
        self.assertEqual(self.sent(), [("PUT", "/lxc/101/config", {"memory": "1024"})])

    def test_number_taken_meanwhile(self):
        host, made = self.host(), []

        def make(number):
            made.append(number)
            if len(made) == 1:
                raise BackendError("unable to create CT 101 - VM 101 already exists on node 'pve'")
        self.server.replies["GET", "/cluster/nextid"] = Queue(["101", "102"])
        self.assertEqual((host._numbered(make), made), ("102", ["101", "102"]))

    def test_create(self):
        host = self.host()
        self.server.replies["GET", "/cluster/nextid"] = "101"
        self.assertEqual(host.create(manage.NewGuest("pve2", "correo", True, 1, 512, "zfs", 4, "vmbr0", "local:vztmpl/a", password="secreta")), "101")
        (_, create, values), (_, start, _) = self.sent()
        self.assertEqual((create, values["vmid"], values["password"], start), ("/lxc", "101", "secreta", "/lxc/101/status/start"))


class ScreenTest(ProxmoxCase):
    def setUp(self):
        super().setUp()
        self.server.current = {"status": "running", "qmpstatus": "running", "name": "Servidor web", "maxmem": 2**30, "cpus": 2, "spice": 1}
        self.server.configs = {100: {"usb0": "spice", "usb1": "host=1:2", "usb2": "spice,usb3=1"}}

    @WITH_SPICE
    def test_command(self):
        host = self.host()
        command = host.window_command("100")
        self.assertEqual(command[-3:], ["-c", self.uri, "100"])
        self.assertNotIn(SECRET, " ".join(command))
        self.assertEqual(host.window_command("101")[-1], "101")

    @WITH_SPICE
    def test_secret_without_keyring_reaches_the_window(self):
        with mock.patch.object(proxmox, "_keyring", side_effect=ImportError), mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.folder)}):
            command = self.host().window_command("100")
        path = Path(command[command.index("--secret-file") + 1])
        self.assertEqual(path.parent, self.folder)
        if sys.platform != "win32":  # ahí los permisos no son estos: vale el de la carpeta temporal, que es de cada usuario
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(SECRET, " ".join(command))
        self.assertEqual((proxmox.borrow_secret(path), path.exists(), proxmox.borrow_secret(path)), (SECRET, False, ""))
        self.host()  # ahora sí hay llavero
        self.assertEqual(proxmox.lend_secret(self.uri), "")

    def test_without_the_library(self):
        with mock.patch.dict(sys.modules, {"gi": None}):  # se ve por VNC
            self.assertEqual(self.host().window_command("100")[-1], "100")

    def test_ticket(self):
        host = self.host()
        vm = host.look("100")
        self.assertEqual((vm.state, vm.name, vm.config.usb_slots), (RUNNING, "Servidor web", 2))
        self.assertEqual(host.ticket(vm)["password"], "una vez")
        self.assertEqual(self.server.seen[-1], ("POST", "/nodes/pve/qemu/100/spiceproxy", {"proxy": ["127.0.0.1"]}))
        self.server.console = False
        with self.assertRaisesRegex(BackendError, "pveum role modify BoxEmu .*VM.Console"):
            host.ticket(vm)

    def test_look_follows_the_machine(self):
        host = self.host()
        vm = host.look("100")
        self.assertEqual(host.look("100", replace(vm, node="pve-ida")).node, "pve")
        self.server.resources = [NODE]
        with self.assertRaises(proxmox.Gone):
            host.look("100", replace(vm, node="pve-ida"))

    def test_who_may_open_it(self):
        host = self.host()
        for has, can in ((("VM.Audit",), set()), (("VM.Audit", "VM.Console"), {"show"})):
            self.server.permissions, host._can = {"/": dict.fromkeys(has, 1)}, (0, ())
            self.assertEqual(host.list_vms()[0].can, can)

    def test_page(self):
        self.assertEqual(web_url(describe(make_uri("pve.lan", "a@pve!b"), BOX, {})), "https://pve.lan:8006/#v1:0:=lxc%2F101")

    def test_vnc_window(self):
        try:
            from tests import test_qtviewer as gui
        except unittest.SkipTest as exc:
            self.skipTest(str(exc))
        viewer, vnc = gui.qtviewer, fake.vnc
        del self.server.current["spice"]
        red, blue = (0, 0, 255), (255, 0, 0)
        self.server.paint = lambda s: s.update(
            (0, 0, 64, 48, vnc.ZLIB, s.packed(fake.pixels(red, 64 * 48))), (0, 0, 8, 8, vnc.RAW, fake.pixels(blue, 64)),
            (32, 32, 8, 8, vnc.COPY, bytes(4)), (1, 1, 8, 1, vnc.CURSOR, fake.pixels((255, 255, 255), 8) + b"\xf0"))
        settings = gui.QSettings(str(self.folder / "v.ini"), gui.QSettings.IniFormat)
        with mock.patch.object(viewer, "QSettings", lambda *_: settings), \
                mock.patch("boxemu.ui.spice_screen.lock_keys", return_value=None), \
                mock.patch.object(viewer.QMessageBox, "warning") as told:
            window = viewer.VMWindow(self.host(), "100")
            self.addCleanup(window._quit)
            window.show()
            screen, color = window.screen, lambda x, y: screen.image.pixelColor(x, y).getRgb()
            self.assertTrue(gui.wait_for(lambda: screen._cursor and color(20, 20) == (255, 0, 0, 255)))  # el puntero llega antes que la imagen
            self.assertTrue(window._reached and not window._lost)
            self.assertEqual([color(20, 20), color(2, 2), color(34, 34)], [(255, 0, 0, 255), (0, 0, 255, 255), (0, 0, 255, 255)])
            cursor, x, y = screen._cursor
            self.assertEqual((x, y, cursor.pixelColor(0, 0).alpha(), cursor.pixelColor(7, 0).alpha()), (1, 0, 255, 0))
            server = self.server.screens[0]
            screen.send([0x1D, 0x38, 0x153])
            screen.inputs.position(5, 6, 0, 1)
            screen.inputs.button_press(4, 1)
            self.assertTrue(gui.wait_for(lambda: len(server.of("pointer")) == 2))
            self.assertEqual(server.of("key"), [(d, *k) for d, keys in ((1, range(3)), (0, range(2, -1, -1))) for k in
                                                [((0xFFE3, 0x1D), (0xFFE9, 0x38), (0xFFFF, 0xD3))[n] for n in keys]])
            self.assertEqual(server.of("pointer"), [(1, 5, 6), (9, 5, 6)])
            self.assertTrue(gui.wait_for(lambda: server.of("resize")))  # la resolución de la ventana
            self.assertFalse(any(a.isVisible() for a in (window.snapshot_act, window.microphone_act)))
            self.assertTrue(window.buttons["usb"].isHidden())
            server.sock.shutdown(2)  # como al reiniciarse la máquina: vuelve a entrar sola
            self.assertTrue(gui.wait_for(lambda: window._lost))
            self.assertIn("se cortó la conexión", window.notice_text.text())
            window._poll()
            self.assertTrue(gui.wait_for(lambda: len(self.server.screens) == 2 and not window._lost))
            self.server.console = False
            self.server.screens[1].sock.shutdown(2)
            self.assertTrue(gui.wait_for(lambda: window._lost))
            window._poll()
            self.assertTrue(gui.wait_for(lambda: "VM.Console" in window.notice_text.text()))
            told.assert_not_called()  # nadie lo pidió: solo se dice en la barra
            window.reconnect()
            self.assertTrue(gui.wait_for(lambda: told.called))
            self.assertTrue(gui.wait_for(lambda: not window._polling))
            window.close()
            self.assertTrue(window._closing)

    def test_asked_while_retrying(self):
        """Si la persona lo pide durante un reintento automático, el fallo se le dice."""
        try:
            from tests import test_qtviewer as gui
        except unittest.SkipTest as exc:
            self.skipTest(str(exc))
        viewer, gate = gui.qtviewer, threading.Event()
        del self.server.current["spice"]
        settings = gui.QSettings(str(self.folder / "v.ini"), gui.QSettings.IniFormat)

        def refused(_vm):
            gate.wait(10)
            raise BackendError("no se puede")
        with mock.patch.object(viewer, "QSettings", lambda *_: settings), mock.patch.object(viewer.QMessageBox, "warning") as told:
            window = viewer.VMWindow(self.host(), "100")
            self.addCleanup(window._quit)
            self.addCleanup(gate.set)
            window.timer.stop()
            self.assertTrue(gui.wait_for(lambda: window._reached and not window._opening))
            window.host.vnc = refused
            for asked in (True, False):  # y solo esa vez
                told.reset_mock()
                gate.clear()
                window._open(quiet=True)
                if asked:
                    window._open()
                gate.set()
                self.assertTrue(gui.wait_for(lambda: not window._opening))
                self.assertEqual(told.called, asked)

    def test_spice_machine_without_the_library(self):
        try:
            from tests import test_qtviewer as gui
        except unittest.SkipTest as exc:
            self.skipTest(str(exc))
        settings = gui.QSettings(str(self.folder / "v.ini"), gui.QSettings.IniFormat)
        with mock.patch.object(gui.qtviewer, "QSettings", lambda *_: settings), mock.patch.object(gui.qtviewer.spice, "AVAILABLE", False), \
                mock.patch.object(gui.qtviewer.VMWindow, "_open"):
            window = gui.qtviewer.VMWindow(self.host(), "100")
            self.addCleanup(window._quit)
            self.assertTrue(window.vm.spice and window.vnc)

    def test_slow_reconnection(self):
        """Mientras se está abriendo, los sondeos no la cortan para empezar otra: con una red lenta no acabaría nunca."""
        try:
            from tests import test_qtviewer as gui
        except unittest.SkipTest as exc:
            self.skipTest(str(exc))
        viewer = gui.qtviewer
        del self.server.current["spice"]
        settings = gui.QSettings(str(self.folder / "v.ini"), gui.QSettings.IniFormat)
        with mock.patch.object(viewer, "QSettings", lambda *_: settings), mock.patch.object(viewer.QMessageBox, "warning") as told:
            window = viewer.VMWindow(self.host(), "100")
            self.addCleanup(window._quit)
            self.addCleanup(self.server.gate.set)
            window.show()
            self.assertTrue(gui.wait_for(lambda: window._reached and self.server.screens))
            window.timer.stop()
            self.server.gate.clear()
            self.server.screens[0].sock.shutdown(2)
            self.assertTrue(gui.wait_for(lambda: len(self.server.entered) == 2))
            for _ in range(3):
                gui.wait_for(lambda: not window._polling)
                window._poll()
            gui.wait_for(lambda: not window._polling)
            gui.wait_for(lambda: False, 300)
            self.assertEqual((len(self.server.entered), window._lost), (2, True))
            window._opening -= window.PATIENCE + 1  # si se queda a medias, sí se prueba con otra
            window._poll()
            self.assertTrue(gui.wait_for(lambda: len(self.server.entered) == 3))
            self.server.gate.set()
            self.assertTrue(gui.wait_for(lambda: not window._lost))
            self.server.gate.clear()
            window.reconnect()  # a mano también, aunque haya una abierta
            self.assertTrue(gui.wait_for(lambda: len(self.server.entered) == 4 and window.screen.vnc))
            window.reconnect()  # y aunque la anterior siga a medias
            self.assertTrue(gui.wait_for(lambda: len(self.server.entered) == 5))
            told.assert_not_called()

    def test_vnc_refused(self):
        host = self.host()
        with mock.patch.object(fake, "PASSWORD", "caducado"), mock.patch.object(FakeProxmox, "_screen", lambda s, q: s.connection.sendall(
                b"HTTP/1.1 401 permiso caducado\r\n\r\n") or setattr(s, "close_connection", True)):
            with self.assertRaisesRegex(BackendError, "401 permiso caducado"):
                host.vnc(host.look("100"))

    @unittest.skipUnless(spice.AVAILABLE, "falta la biblioteca de SPICE")
    def test_window(self):
        try:
            from tests import test_qtviewer as gui
        except unittest.SkipTest as exc:
            self.skipTest(str(exc))
        viewer = gui.qtviewer
        settings = gui.QSettings(str(self.folder / "v.ini"), gui.QSettings.IniFormat)
        joined = []
        with mock.patch.object(viewer, "QSettings", lambda *_: settings), \
                mock.patch.object(viewer.Spice.Session, "connect", lambda s: joined.append(s)), \
                mock.patch.object(viewer.QMessageBox, "warning") as told:
            window = viewer.VMWindow(self.host(), "100")
            self.addCleanup(window._quit)
            self.assertTrue(gui.wait_for(lambda: joined))
            session = window.session
            self.assertEqual([session.get_property(p) for p in ("host", "tls-port", "proxy", "password", "cert-subject")],
                             [str(TICKET[p]) for p in ("host", "tls-port", "proxy", "password", "host-subject")])
            self.assertEqual(session.get_property("verify"), viewer.Spice.SessionVerify.SUBJECT)
            authority = Path(session.get_property("ca-file"))
            self.assertEqual(authority.read_text(), "-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----\n")
            self.assertFalse(window.snapshot_act.isEnabled())
            self.assertTrue(window.pause_act.isVisible() and window.pause_act.isEnabled())
            self.assertFalse(window.buttons["usb"].isHidden())
            self.assertTrue(window.buttons["cd"].isHidden())
            window._disconnected()
            self.assertIn("3128", window.notice_text.text())  # nunca llegó a verse
            window._connected()
            window._disconnected()
            self.assertNotIn("3128", window.notice_text.text())
            window.set_clipboard(gui.OFF)
            self.assertEqual([k for k in settings.allKeys() if k.startswith("clipboard/")], [f"clipboard/{viewer.own_name(self.uri, '100')}"])
            self.server.console = False
            window.reconnect()
            self.assertTrue(gui.wait_for(lambda: told.called))
            self.assertIn("VM.Console", window.notice_text.text())
            self.assertTrue(gui.wait_for(lambda: not window._polling))
            window.show()
            window.close()  # la máquina sigue en su servidor: no se pregunta qué hacer con ella
            self.assertTrue(window._closing)
            self.assertFalse(authority.exists())
            self.assertEqual({path.rpartition("/")[2] for path, _ in self.posts()}, {"spiceproxy"})  # nada de apagarla


class DialogTest(ProxmoxCase):
    """La ventana «Añadir conexión» y la principal, sin pantalla."""

    def setUp(self):
        super().setUp()
        from tests import test_gui
        self.gui = test_gui

    def discard(self, window):
        """La cierra y espera sus sondeos: si acabaran después, avisarían a una ventana ya destruida."""
        window.close()
        window.timer.stop()
        self.assertTrue(self.gui.wait_for(lambda: not window._polling and not window._measuring))
        window.deleteLater()

    def dialog(self):
        from boxemu.ui.wizard import PROXMOX, ConnectionDialog
        dialog = ConnectionDialog(None)
        self.addCleanup(dialog.deleteLater)
        if not sys.platform.startswith("linux"):  # ahí empieza en Proxmox
            dialog.kind.setCurrentIndex(0)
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

    def test_editing(self):
        """Cambiar la dirección conserva su sitio y lo que se sabe de sus máquinas; cambiar solo el secreto, también."""
        from boxemu.ui import main_window
        self.host()
        window, wait = self.gui.MainWindow([self.uri, "test:///default"]), self.gui.wait_for
        self.addCleanup(self.discard, window)
        self.assertTrue(wait(lambda: (self.uri, "100") in window.items and window._states.get("test:///default")))
        vm = window._found[self.uri]
        web, mail = next(v for v in vm if v.uuid == "100"), next(v for v in vm if v.uuid == "101")
        window.sets.move([web, mail], "Casa")
        window.trash.put([mail])
        window.plans.set(web.key, 3600)
        window.show_connections()
        listed = window.connections
        self.addCleanup(listed.close)
        rows = lambda: [[listed.tree.topLevelItem(i).text(c) for c in range(3)] for i in range(listed.tree.topLevelItemCount())]
        port = self.server.server_port
        self.assertEqual(rows()[0], [f"Proxmox — 127.0.0.1:{port}", "Conectada (2)", f"ana@pve!app — 127.0.0.1:{port}"])
        self.assertEqual([listed.buttons[k].isEnabled() for k in ("edit", "check", "remove")], [True] * 3)
        moved = self.serve().server_port  # el mismo servidor, con otra dirección
        new = make_uri(f"127.0.0.1:{moved}", "ana@pve!app")

        def answer(server, secret, refused=""):
            """Rellena la ventana cuando se abra, y espera a que acepte o diga por qué no."""
            seen = []

            class Dialog(main_window.ConnectionDialog):
                def exec(self):
                    seen.append((self.server.text(), self.token.text(), self.secret.text(), self.form.isRowVisible(self.kind)))
                    self.server.setText(server)
                    self.secret.setText(secret)
                    self._try()
                    self_test.assertTrue(wait(lambda: self.result() or refused and refused in self.status.text()))
                    return self.result()
            self_test = self
            with mock.patch.object(main_window, "ConnectionDialog", Dialog):
                listed.buttons["edit"].click()
            return seen[0]
        self.assertEqual(answer(f"127.0.0.1:{port}", "malo", "no aceptó"), (f"127.0.0.1:{port}", "ana@pve!app", "", False))
        self.assertEqual((list(window.hosts), self.keyring.kept), ([self.uri, "test:///default"], {self.uri: SECRET}))
        window.names[self.uri] = "Mi servidor"
        answer(f"127.0.0.1:{moved}", "")  # misma huella y secreto: no se vuelve a preguntar nada
        self.assertEqual((list(window.hosts), window.tree.indexOfTopLevelItem(window.groups[new])), ([new, "test:///default"], window.tree.indexOfTopLevelItem(
            window.groups["test:///default"]) - 1))
        self.assertTrue(wait(lambda: (new, "100") in window.items and rows()[0][1] == "Conectada (2)"))
        self.assertNotIn((new, "101"), window.items)  # sigue en la papelera
        self.assertEqual([k for k in window.items if k[0] == self.uri], [])
        self.assertEqual(({k for k in window.trash.items}, set(window.plans.all())), ({(new, "101")}, {(new, "100")}))
        self.assertEqual(window.sets.of(window._found[new][0])[1], "Casa")
        self.assertEqual((window.names, window.groups[new].text(0)), ({new: "Mi servidor"}, "Mi servidor"))
        self.assertEqual(listed.current(), new)
        self.assertTrue(wait(lambda: self.keyring.kept == {new: SECRET}))
        self.assertEqual(list(proxmox._pins()), [new])

    def test_editing_to_another_server(self):
        """El mismo número con otro nombre es otra máquina: no hereda la papelera ni las instantáneas automáticas."""
        self.host()
        window, wait = self.gui.MainWindow([self.uri]), self.gui.wait_for
        self.addCleanup(self.discard, window)
        self.assertTrue(wait(lambda: (self.uri, "101") in window.items))
        web, mail = (next(v for v in window._found[self.uri] if v.uuid == n) for n in ("100", "101"))
        window.trash.put([mail])
        for v in (web, mail):
            window.plans.set(v.key, 3600)
        new = make_uri("127.0.0.2", "ana@pve!app")
        window._change_host(self.uri, new, [replace(web, uri=new), replace(mail, uri=new, name="otra")])
        self.assertEqual((window.trash.items, set(window.plans.all())), ({}, {(new, "100")}))
        self.assertTrue(wait(lambda: isinstance(window._states.get(new), str)))
        window.show_connections()
        self.assertTrue(window.connections.detail.text())  # por qué no contesta
        self.assertEqual(window.connections.tree.topLevelItem(0).text(1), "Sin conexión")
        window.connections.reject()
        self.assertIsNone(window.connections)

    def test_main_window(self):
        self.host()
        self.server.configs = {100: {"scsi0": "local-lvm:vm-100-disk-0,size=32G"}}
        window = self.gui.MainWindow([self.uri])
        self.addCleanup(self.discard, window)
        window.show()
        keys = [(self.uri, "100"), (self.uri, "101")]
        self.assertTrue(self.gui.wait_for(lambda: all(k in window.items for k in keys)))
        self.assertEqual(window.groups[self.uri].text(0), f"Proxmox — 127.0.0.1:{self.server.server_port}")
        enabled = lambda: {k for k in ("start", "show", "settings", "delete", "pause", "shutdown", "reset", "poweroff", "clone")
                           if window.actions_[k].isEnabled()}
        window.go_to(keys[0])
        self.assertEqual(enabled(), {"show", "pause", "shutdown", "reset", "poweroff"})
        for key in keys:  # el servidor no da la imagen: no hay nada que cargar
            window.details.preview.show_vm(replace(window.items[key].data(0, self.gui.VM_ROLE), state=RUNNING))
            self.assertIn("Sin imagen", window.details.preview.text())
        window.go_to(keys[1])
        self.assertEqual(enabled(), {"start"})
        window.start_vm()
        self.assertTrue(self.gui.wait_for(self.posts))
        self.assertEqual(self.posts()[0][0], "/nodes/pve2/lxc/101/status/start")
        self.assertTrue(self.gui.wait_for(lambda: not window._busy))

    def test_managing_from_the_window(self):
        from boxemu.ui import main_window, proxmox_dialog
        s = self.server
        s.permissions, s.configs = {"/": dict.fromkeys(proxmox.MANAGE.split(), 1)}, {100: CONFIG, 101: BOXED}
        s.replies = {("GET", "/nodes/pve2/storage"): [{"storage": "nas", "content": "backup,images,rootdir,iso,vztmpl", "avail": 5 * 2**30}],
                     ("GET", "/nodes/pve2/storage/nas/content"): [{"volid": "nas:vztmpl/debian.tar.zst", "ctime": 5, "size": 2**30}],
                     ("GET", "/nodes/pve2/network"): [{"iface": "vmbr0"}], ("GET", "/nodes"): [{"node": "pve2", "status": "online"}], ("GET", "/cluster/nextid"): "300",
                     ("GET", "/nodes/pve2/lxc/101/snapshot"): [{"name": "antes", "snaptime": 5}, {"name": "current", "parent": "antes"}],
                     ("GET", "/nodes/pve2/lxc/101/pending"): []}
        self.host()
        window = self.gui.MainWindow([self.uri])
        self.addCleanup(self.discard, window)
        window.show()
        key, wait = (self.uri, "101"), self.gui.wait_for
        self.assertTrue(wait(lambda: key in window.items))
        window.go_to(key)
        for name in ("settings", "clone", "backups", "delete", "start"):
            self.assertTrue(window.actions_[name].isEnabled(), name)
        self.assertFalse(window.actions_["export"].isEnabled())
        # Instantáneas
        window.tabs.setCurrentWidget(window.snaps)
        self.assertTrue(wait(lambda: window.snaps.tree.topLevelItemCount()))
        self.assertEqual((window.snaps.tree.topLevelItem(0).text(0), window.snaps.auto.isVisible()), ("antes", False))
        window.snaps.take.emit(window.current_vm(), "uno", "", False)
        self.assertTrue(wait(lambda: self.sent() and not window._busy))
        self.assertEqual(self.sent()[0][1], "/lxc/101/snapshot")
        # Configurar
        s.seen.clear()

        def change(dialog):
            dialog.memory.setValue(1024)
            dialog._drives.append(manage.Drive("", "nas", 2))
            dialog._show()
            self.assertFalse(dialog.box.button(dialog.box.StandardButton.Ok).isEnabled())  # falta la carpeta
            dialog._drives[-1] = manage.Drive("", "nas", 2, mount="/mnt/x")
            dialog._show()
            self.assertTrue(dialog.box.button(dialog.box.StandardButton.Ok).isEnabled())
            return True
        with mock.patch.object(main_window.GuestSettingsDialog, "exec", change):
            window.edit_vm("storage")
            self.assertTrue(wait(lambda: self.sent() and not window._busy))
        self.assertEqual(self.sent(), [("PUT", "/lxc/101/config", {"memory": "1024", "mp1": "nas:2,mp=/mnt/x"})])
        # Respaldos
        s.seen.clear()
        window.show_backups()
        dialog = window.findChild(proxmox_dialog.BackupsDialog)
        self.assertTrue(wait(lambda: dialog.tree.topLevelItemCount() and dialog.new.isEnabled()))
        self.assertTrue(dialog.back.isEnabled() and dialog.apart.isEnabled())
        dialog.new.click()
        self.assertTrue(wait(lambda: self.sent() and not window._busy))
        self.assertEqual(self.sent()[0][1:], ("/vzdump", {"vmid": "101", "storage": "nas", "mode": "snapshot", "compress": "zstd"}))
        # Crear un contenedor
        s.seen.clear()
        window.new_proxmox()
        self.assertTrue(wait(lambda: window.findChild(proxmox_dialog.NewGuestDialog)))
        dialog = window.findChild(proxmox_dialog.NewGuestDialog)
        dialog.kind.setCurrentIndex(1)
        self.assertTrue(wait(lambda: dialog.source.count()))
        ok = dialog.box.button(dialog.box.StandardButton.Ok)
        dialog.name.setText("nuevo")
        dialog.password.setText("secreta")
        self.assertFalse(ok.isEnabled())
        dialog.again.setText("secreta")
        self.assertTrue(ok.isEnabled())
        ok.click()
        self.assertTrue(wait(lambda: self.sent()))
        self.assertEqual((self.sent()[0][1], self.sent()[0][2]["ostemplate"]), ("/lxc", "nas:vztmpl/debian.tar.zst"))
        self.assertTrue(wait(lambda: not window._tasks))


if __name__ == "__main__":
    unittest.main()
