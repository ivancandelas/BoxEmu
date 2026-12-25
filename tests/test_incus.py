"""Contenedores LXC de Incus con un servicio simulado, que guarda lo que se le pide."""
import http.server
import json
import socketserver
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from boxemu import incus
from boxemu.backend import OFF, PAUSED, RUNNING, BackendError
from boxemu.importer import Cancelled
from boxemu.incus import Image, IncusHost, Settings, parse_container, parse_settings
from boxemu.recipes import Mount, Port

ALPINE = Image("Alpine 3.25", "alpine/3.25/default", "Alpine", "", 3 * 2**20)
WEB = {
    "name": "web", "type": "container", "status": "Running", "architecture": "x86_64", "description": "", "profiles": ["default"],
    "ephemeral": False,
    "config": {"volatile.uuid": "u-web", "image.description": "Debian 13", "limits.cpu": "2", "limits.memory": "512MiB",
               "user.nota": "ajena"},
    "devices": {"boxemu-tcp-8080": {"type": "proxy", "listen": "tcp:127.0.0.1:8080", "connect": "tcp:127.0.0.1:80"},
                "gpu": {"type": "gpu"}},
    "state": {"cpu": {"usage": 3 * 10**9}, "memory": {"usage": 1000},
              "network": {"lo": {"type": "loopback", "addresses": []}, "eth0": {
                  "type": "broadcast", "counters": {"bytes_received": 7, "bytes_sent": 9},
                  "addresses": [{"family": "inet6", "address": "fd42::1", "scope": "global"},
                                {"family": "inet", "address": "10.0.0.5", "scope": "global"}]}}}}


class FakeIncus(http.server.BaseHTTPRequestHandler):
    def _answer(self):
        s, path = self.server, self.path.partition("?")[0].removeprefix("/1.0")
        size = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size)) if size else None
        if self.command != "GET":
            s.calls.append((self.command, path, body))
        code, data = 200, {}
        name = path.split("/")[2] if path.startswith("/instances/") else ""
        if path.startswith("/operations/"):
            uuid = path.rsplit("/", 1)[1]
            if self.command == "DELETE":
                s.stopped.add(uuid)
            data = s.cancelled if uuid in s.stopped else s.operation(uuid)
        elif path == "":
            data = {"environment": {"firewall": "nftables"}}
        elif path == "/profiles/default":
            if body:
                s.profile = body
            data = s.profile
        elif path in ("/storage-pools", "/networks"):
            data = []
        elif path == "/instances" and self.command == "GET":
            data = list(s.instances.values())
        elif name and name not in s.instances:
            code = 404
        elif self.command == "GET":
            data = s.instances[name]
        if self.command != "GET" and code == 200 and path.startswith("/instances"):
            code, data = 202, {"id": f"op{len(s.calls)}"}
            if path == "/instances":
                s.instances[body["name"]] = {**body, "status": "Stopped", "config": {**body["config"], "volatile.uuid": "u-nuevo"}}
            elif self.command == "DELETE":
                del s.instances[name]
            elif path.endswith("/state"):
                s.instances[name]["status"] = {"stop": "Stopped", "freeze": "Frozen"}.get(body["action"], "Running")
            elif self.command == "POST":
                s.instances[body["name"]] = {**s.instances.pop(name), "name": body["name"]}
            else:
                s.instances[name].update(body)
        answer = json.dumps({"type": "async" if code == 202 else "sync", "metadata": data, "error": "" if code < 400 else "Not found"}).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    do_GET = do_POST = do_PUT = do_DELETE = _answer

    def address_string(self):
        return "local"

    def log_message(self, *_):
        pass


def fake_host(test, *instances) -> IncusHost:
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    server = socketserver.ThreadingUnixStreamServer(str(Path(tmp.name) / "i.sock"), FakeIncus)
    server.daemon_threads = True
    server.calls, server.stopped = [], set()
    server.instances = {i["name"]: json.loads(json.dumps(i)) for i in instances}
    server.profile = {"config": {}, "description": "", "devices": {"root": {"type": "disk", "path": "/", "pool": "default"}}}
    server.cancelled = {"status_code": 401, "status": "Cancelled"}
    server.operation = lambda uuid: {"status_code": 200, "metadata": {}}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    host = IncusHost()
    host.path, host.project, host.server = server.server_address, "default", server
    return host


class IncusTest(unittest.TestCase):
    def test_list_and_usage(self):
        host = fake_host(self, WEB, {**WEB, "name": "maquina", "type": "virtual-machine"})
        (web,) = host.list_vms()  # las máquinas virtuales de Incus no
        self.assertEqual((web.name, web.state, web.image, web.networks), ("web", RUNNING, "Debian 13", (("eth0", "10.0.0.5"),)))
        self.assertIn("8080 → 80/tcp", web.ports[0])
        self.assertTrue(web.is_container and web.kind == "incus")
        usage = host.counters()["u-web"]
        self.assertEqual((usage.cpu, usage.memory, usage.net), (3, 1000, (7, 9)))
        self.assertEqual([parse_container({**WEB, "status": s}).state for s in ("Frozen", "Stopped")], [PAUSED, OFF])

    def test_state_and_delete(self):
        host = fake_host(self, WEB)
        host.pause("u-web")
        self.assertEqual(host.get("u-web").state, PAUSED)
        host.start("u-web")
        self.assertEqual(host.server.calls[-1][2]["action"], "unfreeze")
        host.power_off("u-web")
        self.assertTrue(host.server.calls[-1][2]["force"])
        host.delete("u-web")
        with self.assertRaisesRegex(BackendError, "ya no existe"):
            host.get("u-web")

    def test_create(self):
        host, seen = fake_host(self, WEB), []
        steps = iter([{"status_code": 103, "metadata": {"download_progress": "rootfs: 45% (12MB/s)"}}])
        host.server.operation = lambda uuid: next(steps, {"status_code": 200})
        spec = Settings("nuevo", 1, 256, True, ports=(Port(8081, 80),))
        self.assertEqual(host.create(spec, ALPINE, seen.append), "u-nuevo")
        self.assertEqual(seen, [45.0])
        sent = host.server.calls[0][2]
        self.assertEqual((sent["source"]["server"], sent["source"]["alias"]), (incus.IMAGES, "alpine/3.25/default"))
        self.assertNotIn("security.nesting", sent["config"])
        self.assertEqual(host.configuration("u-nuevo"), spec)
        with self.assertRaisesRegex(BackendError, "nuevo"):
            host.create(spec, ALPINE)

    def test_first_time_prepares_storage_and_network(self):
        host = fake_host(self)
        host.server.profile = {"config": {}, "description": "", "devices": {}}
        host.create(Settings("uno"), ALPINE)
        self.assertEqual([c[1] for c in host.server.calls[:3]], ["/storage-pools", "/networks", "/profiles/default"])
        self.assertEqual(set(host.server.profile["devices"]), {"root", "eth0"})

    def test_failed_start_leaves_nothing(self):
        host = fake_host(self)
        host.server.operation = lambda uuid: (
            {"status_code": 400, "err": "bind: address already in use"} if uuid == "op2" else {"status_code": 200})
        with self.assertRaisesRegex(BackendError, "address already in use"):
            host.create(Settings("malo"), ALPINE)
        self.assertEqual(host.server.instances, {})

    def test_cancel(self):
        host = fake_host(self)
        host.server.operation = lambda uuid: {"status_code": 103, "may_cancel": True} if uuid == "op1" else {"status_code": 200}
        with self.assertRaises(Cancelled):
            host.create(Settings("a-medias"), ALPINE, cancelled=lambda: True)
        self.assertEqual(host.server.instances, {})

    def test_reconfigure_keeps_what_is_not_ours(self):
        host = fake_host(self, {**WEB, "config": {**WEB["config"], "limits.memory": "50%"}})
        old = host.configuration("u-web")
        self.assertEqual((old.cpus, old.memory, old.ports), (2, 0, (Port(8080, 80),)))
        with tempfile.TemporaryDirectory() as folder:
            host.reconfigure("u-web", replace(old, cpus=0, ports=(), mounts=(Mount(folder, "/mnt/x", True),)))
        now = host.server.instances["web"]
        self.assertEqual(set(now["devices"]), {"gpu", "boxemu-folder-0"})
        self.assertEqual((now["config"]["user.nota"], now["config"]["limits.memory"]), ("ajena", "50%"))
        self.assertNotIn("limits.cpu", now["config"])
        with self.assertRaisesRegex(BackendError, "Apaga"):
            host.reconfigure("u-web", replace(old, name="otro"))
        host.shutdown("u-web")
        host.reconfigure("u-web", replace(old, name="otro"))
        self.assertEqual(host.get("u-web").name, "otro")

    def test_settings_are_checked(self):
        for bad in ("", "1web", "con espacio", "web-", "ñu", "a" * 64):
            self.assertTrue(Settings(bad).problem(), bad)
        self.assertEqual(Settings("web-1").problem(), "")
        self.assertTrue(Settings("web", ports=(Port(80, 80), Port(80, 81))).problem())
        self.assertTrue(Settings("web", mounts=(Mount("/no/existe", "/mnt"),)).problem())
        self.assertTrue(Settings("web", mounts=(Mount("/tmp", "/"),)).problem())
        spec = Settings("web", 2, 512, True, True, (Port(80, 80, "udp", False),), (Mount("/tmp", "/mnt", True),))
        self.assertEqual(parse_settings({"name": "web", "config": spec.config(), "devices": spec.devices()}), spec)

    def test_catalog(self):
        def product(os_, release, title, variant, aliases, arch=incus.ARCH, items=("incus.tar.xz", "root.squashfs")):
            return {"os": os_, "release": release, "release_title": title, "variant": variant, "arch": arch, "aliases": aliases,
                    "versions": {"20261225": {"items": {i: {"size": 10} for i in items}}}}
        found = [incus._image(p) for p in (
            product("Debian", "trixie", "trixie", "default", "debian/trixie/default,debian/trixie,debian/13/default,debian/13"),
            product("Archlinux", "current", "current", "default", "archlinux/current/default"),
            product("Debian", "trixie", "trixie", "cloud", "debian/trixie/cloud"),
            product("Debian", "trixie", "trixie", "default", "debian/trixie", arch="riscv64"),
            product("Fedora", "44", "44", "default", "fedora/44", items=("incus.tar.xz", "disk.qcow2")))]
        self.assertEqual([i and i.name for i in found], ["Debian 13 (trixie)", "Arch Linux", None, None, None])
        with mock.patch.object(incus, "open_url", side_effect=OSError("sin red")), self.assertRaises(BackendError):
            incus.catalog()

    def test_service_errors(self):
        host = IncusHost()
        host.path = "/no/existe.sock"
        with self.assertRaisesRegex(BackendError, "Incus"):
            host.list_vms()


if __name__ == "__main__":
    unittest.main()
