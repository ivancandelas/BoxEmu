"""Contenedores: respuestas simuladas y, con BOXEMU_DOCKER_TESTS=1, Docker real.

La prueba real solo toca el contenedor que ella misma crea.
"""
import http.server
import json
import os
import socketserver
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

from boxemu import containers
from boxemu.backend import OFF, PAUSED, RUNNING, BackendError
from boxemu.containers import DOCKER, ContainerHost, decode_log, parse_container, status_text

DATA = {
    "Id": "a" * 64, "Names": ["/tienda-db-1"], "State": "running", "Status": "Up 2 hours (healthy)",
    "Image": "postgres:17", "Labels": {"com.docker.compose.project": "tienda",
                                       "com.docker.compose.service": "db"},
    "Ports": [{"IP": "0.0.0.0", "PrivatePort": 5432, "PublicPort": 5433, "Type": "tcp"},
              {"IP": "::", "PrivatePort": 5432, "PublicPort": 5433, "Type": "tcp"},
              {"IP": "127.0.0.1", "PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"},
              {"PrivatePort": 9000, "Type": "udp"}],
    "NetworkSettings": {"Networks": {"tienda_default": {"IPAddress": "172.18.0.2"}}},
    "Mounts": [{"Type": "volume", "Name": "datos", "Source": "/var/lib/x", "Destination": "/data"}]}


class FakeDocker(http.server.BaseHTTPRequestHandler):
    calls: list = []

    def _answer(self):
        self.calls.append((self.command, self.path.partition("?")[0].removeprefix(containers.API)))
        code, body = 204, b""
        if "/json" in self.path:
            code, body = 200, json.dumps([DATA]).encode()
        elif "/kill" in self.path:
            code, body = 409, b'{"message": "no esta corriendo"}'
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_DELETE = _answer

    def address_string(self):
        return "local"

    def log_message(self, *_):
        pass


def fake_host(test) -> ContainerHost:
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    server = socketserver.ThreadingUnixStreamServer(str(Path(tmp.name) / "d.sock"), FakeDocker)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    host = ContainerHost(DOCKER)
    host.path = server.server_address
    FakeDocker.calls.clear()
    return host


class ContainersTest(unittest.TestCase):
    def test_parse(self):
        c = parse_container(DOCKER, DATA)
        self.assertEqual((c.name, c.state, c.text, c.group, c.service, c.kind),
                         ("tienda-db-1", RUNNING, "Corriendo", "tienda", "db", "docker"))
        self.assertEqual(c.ports, ("5433 → 5432/tcp", "8080 → 80/tcp (solo este equipo)",
                                   "9000/udp (sin publicar)"))
        self.assertEqual((c.networks, c.mounts), ((("tienda_default", "172.18.0.2"),), (("/data", "datos"),)))
        bare = parse_container(DOCKER, {"Id": "b" * 64, "State": "exited", "Status": "Exited (137) 1 hour ago",
                                        "Names": None, "Ports": None, "Labels": None, "Mounts": None})
        self.assertEqual((bare.name, bare.state, bare.text), ("b" * 12, OFF, "Detenido (código 137)"))

    def test_status_text(self):
        for state, status, text in (("exited", "Exited (0) 2 days ago", "Detenido"),
                                    ("running", "Up 1 hour (unhealthy)", "Corriendo, con problemas"),
                                    ("running", "Up 2 seconds (health: starting)", "Corriendo, iniciándose"),
                                    ("restarting", "", "Reiniciándose"), ("created", "Created", "Sin iniciar")):
            self.assertEqual(status_text(state, status), text)

    def test_logs(self):
        frame = lambda n, t: bytes([n, 0, 0, 0]) + len(t).to_bytes(4, "big") + t
        self.assertEqual(decode_log(frame(1, "uno ñ\n".encode()) + frame(2, b"\x1b[31mdos\x1b[0m\n")),
                         "uno ñ\ndos\n")
        self.assertEqual(decode_log(b"con terminal\r\n"), "con terminal\n")
        self.assertEqual(decode_log(b""), "")

    def test_operations_and_errors(self):
        host = fake_host(self)
        c = host.list_vms()[0]
        host.start(c.uuid), host.shutdown(c.uuid), host.reset(c.uuid), host.delete(c.uuid)
        base = f"/containers/{c.uuid}"
        self.assertEqual([x for x in FakeDocker.calls if x[0] != "GET"],
                         [("POST", f"{base}/start"), ("POST", f"{base}/stop"), ("POST", f"{base}/restart"),
                          ("DELETE", base)])
        with self.assertRaisesRegex(BackendError, "no esta corriendo"):
            host.power_off(c.uuid)
        host.path = "/no/existe.sock"
        with self.assertRaisesRegex(BackendError, "no está en marcha"):
            host.list_vms()


@unittest.skipUnless(os.environ.get("BOXEMU_DOCKER_TESTS"), "requiere BOXEMU_DOCKER_TESTS=1")
class DockerTest(unittest.TestCase):
    def test_lifecycle(self):
        name = "boxemu-test-" + uuid.uuid4().hex[:6]
        host = ContainerHost(DOCKER)
        others = {c.uuid: c.state for c in host.list_vms()}
        cid = subprocess.run(
            ["docker", "create", "--pull=never", "--name", name, "--label", "com.docker.compose.project=boxemu",
             "-v", "/datos", "-p", "127.0.0.1::80", "alpine:3", "sh", "-c",
             "trap 'echo adios; exit 0' TERM; echo hola ñ; echo mal >&2; while :; do sleep 0.2; done"],
            capture_output=True, text=True, check=True).stdout.strip()
        self.addCleanup(subprocess.run, ["docker", "rm", "-fv", cid], capture_output=True)
        self.assertEqual(host.get(cid).text, "Sin iniciar")
        host.start(cid)
        c = host.get(cid)
        self.assertEqual((c.name, c.state, c.group), (name, RUNNING, "boxemu"))
        self.assertIn("80/tcp (solo este equipo)", c.ports[0])
        self.assertEqual(c.mounts[0][0], "/datos")
        time.sleep(0.5)
        self.assertEqual(sorted(host.log_text(c).split("\n")), ["", "hola ñ", "mal"])
        self.assertRegex(host.usage(cid), r"Procesador: [\d.]+ %\nMemoria: \d+ MB")
        command = host.terminal_command(cid)
        shell = subprocess.run([a if a != "-it" else "-i" for a in command], input="echo dentro; exit\n",
                               capture_output=True, text=True)
        self.assertEqual(shell.stdout.strip(), "dentro", shell.stderr)
        host.pause(cid)
        self.assertEqual(host.get(cid).state, PAUSED)
        host.start(cid)
        self.assertEqual(host.get(cid).state, RUNNING)
        with self.assertRaises(BackendError):
            host.delete(cid)  # encendido no se elimina
        host.shutdown(cid)
        self.assertEqual(host.get(cid).text, "Detenido")
        self.assertIn("adios", host.log_text(host.get(cid)))
        host.start(cid)
        host.power_off(cid)
        for _ in range(50):  # Docker contesta antes de que termine del todo
            if host.get(cid).state == OFF:
                break
            time.sleep(0.1)
        self.assertEqual(host.get(cid).text, "Detenido (código 137)")
        host.delete(cid, True)
        self.assertNotIn(cid, [x.uuid for x in host.list_vms()])
        now = {x.uuid: x.state for x in host.list_vms()}
        self.assertEqual({k: now.get(k) for k in others}, others)


if __name__ == "__main__":
    unittest.main()
