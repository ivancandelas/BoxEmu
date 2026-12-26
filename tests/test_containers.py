"""Contenedores: respuestas simuladas y, con BOXEMU_DOCKER_TESTS=1, Docker real.

La prueba real solo toca el contenedor que ella misma crea.
"""
import http.server
import json
import os
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

from boxemu import containers, media
from boxemu.backend import OFF, PAUSED, RUNNING, BackendError
from boxemu.containers import _disk_traffic, _net_traffic, DOCKER, ContainerHost, decode_log, parse_container, status_text
from boxemu.importer import Cancelled
from boxemu.recipes import Mount, NewContainer, Port, suggest_port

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
        if body:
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
                         ("tienda-db-1", RUNNING, "Encendido", "tienda", "db", "docker"))
        self.assertEqual(c.ports, ("5433 → 5432/tcp", "8080 → 80/tcp (solo este equipo)",
                                   "9000/udp (sin publicar)"))
        self.assertEqual((c.networks, c.mounts), ((("tienda_default", "172.18.0.2"),), (("/data", "datos"),)))
        bare = parse_container(DOCKER, {"Id": "b" * 64, "State": "exited", "Status": "Exited (137) 1 hour ago",
                                        "Names": None, "Ports": None, "Labels": None, "Mounts": None})
        self.assertEqual((bare.name, bare.state, bare.text), ("b" * 12, OFF, "Apagado (código 137)"))

    def test_status_text(self):
        for state, status, text in (("exited", "Exited (0) 2 days ago", "Apagado"),
                                    ("running", "Up 1 hour (unhealthy)", "Encendido, con problemas"),
                                    ("running", "Up 2 seconds (health: starting)", "Encendido, iniciándose"),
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
        # Sin contar los de otras pruebas que corran a la vez.
        others = {c.uuid: c.state for c in host.list_vms() if not c.name.startswith("boxemu-test-")}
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
        seconds, memory, _, net = host.counters()[cid]
        self.assertEqual(len(net), 2)
        self.assertGreaterEqual(seconds, 0)
        self.assertGreater(memory, 0)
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
        for _ in range(50):
            if host.get(cid).state == OFF:
                break
            time.sleep(0.1)
        self.assertEqual(host.get(cid).text, "Apagado")
        self.assertIn("adios", host.log_text(host.get(cid)))
        host.start(cid)
        host.power_off(cid)
        for _ in range(50):  # Docker contesta antes de que termine del todo
            if host.get(cid).state == OFF:
                break
            time.sleep(0.1)
        self.assertEqual(host.get(cid).text, "Apagado (código 137)")
        host.delete(cid, True)
        self.assertNotIn(cid, [x.uuid for x in host.list_vms()])
        now = {x.uuid: x.state for x in host.list_vms()}
        self.assertEqual({k: now.get(k) for k in others}, others)

    def test_create(self):
        host, name = ContainerHost(DOCKER), "boxemu-test-" + uuid.uuid4().hex[:6]
        volume = f"{name}-datos"
        clean = lambda: (subprocess.run(["docker", "rm", "-fv", name], capture_output=True),
                         subprocess.run(["docker", "volume", "rm", volume], capture_output=True))
        self.addCleanup(clean)
        port = suggest_port(20000)
        spec = NewContainer(name, "alpine:3", (Port(port, 80),), (Mount(volume, "/datos"),),
                            (("SALUDO", "hola ñ"),), "sh -c 'echo $SALUDO; echo x > /datos/f; sleep 60'",
                            "on-failure", 64)
        cid = host.create(spec)
        self.assertEqual(host.get(cid).ports, (f"{port} → 80/tcp (solo este equipo)",))
        self.assertIn(volume, host.volumes())
        time.sleep(0.5)
        self.assertEqual(host.log_text(host.get(cid)), "hola ñ\n")
        info = json.loads(subprocess.run(["docker", "inspect", cid], capture_output=True).stdout)[0]
        self.assertEqual((info["HostConfig"]["Memory"], info["HostConfig"]["RestartPolicy"]["Name"]),
                         (64 * 2**20, "on-failure"))
        host.power_off(cid)
        # Con el puerto ocupado no arranca, y no deja un contenedor a medias.
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            with self.assertRaises(BackendError):
                host.create(NewContainer(f"{name}-b", "alpine:3", (Port(busy.getsockname()[1], 80),)))
        self.assertNotIn(f"{name}-b", [c.name for c in host.list_vms()])

    def test_media(self):
        host, tag = ContainerHost(DOCKER), "boxemu-test-" + uuid.uuid4().hex[:6]
        run = lambda *a: subprocess.run(["docker", *a], capture_output=True, text=True)
        self.addCleanup(run, "volume", "rm", tag)
        self.addCleanup(run, "rmi", f"{tag}:1")
        self.addCleanup(run, "rm", "-f", tag)
        run("tag", "alpine:3", f"{tag}:1")
        run("volume", "create", tag)
        run("create", "--name", tag, "-v", f"{tag}:/x", f"{tag}:1")
        mine = lambda: [m for m in media.collect([host])[0] if m.id in (tag, f"{tag}:1")]
        self.assertEqual([tag in m.used_by for m in mine()], [True, True])
        self.assertEqual(len(media.delete([host], mine())), 2)
        self.assertEqual(len(mine()), 2)
        run("rm", tag)
        self.assertEqual(media.delete([host], mine()), [])
        self.assertEqual(mine(), [])
        self.assertTrue(host.image_details("alpine:3"))  # solo se quitó la etiqueta mía

    def test_pull(self):
        host, image = ContainerHost(DOCKER), "hello-world:linux"
        if host.image_details(image):
            self.skipTest("la imagen ya estaba")
        self.addCleanup(subprocess.run, ["docker", "rmi", image], capture_output=True)
        with self.assertRaises(Cancelled):
            host.pull(image, cancelled=lambda: True)
        seen = []
        host.pull(image, seen.append)
        self.assertTrue(host.image_details(image))
        with self.assertRaisesRegex(BackendError, "[Nn]o existe|denied|not exist"):
            host.pull("boxemu-no-existe/nada:1")


class TrafficTest(unittest.TestCase):
    def test_disk_layers_are_not_added(self):
        def entry(minor, op, value):
            return {"major": 8, "minor": minor, "op": op, "value": value}
        stats = {"blkio_stats": {"io_service_bytes_recursive": [
            entry(0, "read", 10), entry(0, "write", 4), entry(1, "Read", 10), entry(1, "Write", 4)]},
            "networks": {"eth0": {"rx_bytes": 1, "tx_bytes": 2}, "eth1": {"rx_bytes": 10, "tx_bytes": 20}}}
        self.assertEqual((_disk_traffic(stats), _net_traffic(stats)), ((10, 4), (11, 22)))
        self.assertEqual((_disk_traffic({"blkio_stats": {"io_service_bytes_recursive": None}}), _net_traffic({})),
                         (None, None))


if __name__ == "__main__":
    unittest.main()
