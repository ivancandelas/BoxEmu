"""Docker de otro equipo donde ssh no puede repartir su conexión (Windows)."""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from boxemu import containers
from boxemu.backend import BackendError

SSH = """#!{python}
import os, socket, sys, threading
open({log!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")
if "ana@cerrado" in sys.argv:
    sys.exit("ana@cerrado: Permission denied (publickey).")
s = socket.create_connection(("127.0.0.1", {port}))
def up():
    while data := os.read(0, 65536):
        s.sendall(data)
    s.shutdown(socket.SHUT_WR)
threading.Thread(target=up, daemon=True).start()
while data := s.recv(65536):
    os.write(1, data)
"""


class Docker(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.asked.append(self.command)
        if "/lento" in self.path:
            time.sleep(1)
        body = b"x" * 3_000_000 if "/grande" in self.path else b"[]"
        self.send_response(404 if "/nada" in self.path else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        if self.server.hang_up:  # se va sin avisar, como al reiniciar el servicio
            self.close_connection = True

    do_POST = do_GET

    def log_message(self, *_):
        pass


@unittest.skipIf(sys.platform == "win32", "ahí se prueba con el ssh de verdad")
class PipedSshTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Docker)
        self.server.daemon_threads, self.server.asked, self.server.hang_up = True, [], False
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.log, program = Path(folder.name, "log"), Path(folder.name, "ssh")
        program.write_text(SSH.format(python=sys.executable, log=str(self.log), port=self.server.server_port))
        program.chmod(0o755)
        for patch in (mock.patch.dict(os.environ, {"PATH": f"{folder.name}:{os.environ['PATH']}"}), mock.patch.object(containers, "SHARES", False)):
            patch.start()
            self.addCleanup(patch.stop)
        self.host = containers.ContainerHost("docker+ssh://ana@servidor:2200")
        self.addCleanup(self.host._tidy, True)

    def opened(self):
        return len(self.log.read_text().splitlines())

    def test_one_connection_for_many_questions(self):
        for _ in range(5):
            self.assertEqual(self.host.list_vms(), [])
        self.assertEqual(len(self.host._call("GET", "/grande")), 3_000_000)
        with self.assertRaises(containers.NotFound):
            self.host._call("GET", "/nada")
        self.host.list_vms()
        self.assertEqual(self.opened(), 1)
        self.assertIn("-p 2200 ana@servidor docker system dial-stdio", self.log.read_text())
        self.assertNotIn("Control", self.log.read_text())

    def test_changes_use_their_own(self):
        self.host.list_vms()
        self.host._call("POST", "/x", body={})
        self.assertEqual((self.opened(), len(self.host._idle)), (2, 1))

    def test_a_lost_one_is_replaced(self):
        self.server.hang_up = True
        for _ in range(3):
            self.assertEqual(self.host.list_vms(), [])
            time.sleep(0.2)
        self.assertEqual((self.opened(), len(self.server.asked)), (3, 3))

    def test_half_read(self):
        with self.host._open("GET", "/grande") as answer:
            answer.read(10)
        self.assertEqual(self.host._idle, [])
        self.assertEqual(self.host.list_vms(), [])

    def test_at_once(self):
        found = []
        threads = [threading.Thread(target=lambda: found.append(len(self.host._call("GET", "/grande")))) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        self.assertEqual(found, [3_000_000] * 6)

    def test_too_slow(self):
        self.host.list_vms()
        with self.assertRaisesRegex(BackendError, "tard|long"):
            self.host._call("GET", "/lento", 0.3)
        self.assertEqual(self.host._idle, [])

    def test_closed_when_unused(self):
        with mock.patch.object(containers, "IDLE", 0.3):
            self.host.list_vms()
            process = self.host._idle[0][1]._process
            until = time.monotonic() + 5
            while self.host._idle and time.monotonic() < until:
                time.sleep(0.05)
        self.assertEqual((self.host._idle, self.host._tidying), ([], False))
        process.wait(5)

    def test_says_why_not(self):
        with self.assertRaisesRegex(BackendError, "Permission denied"):
            containers.ContainerHost("docker+ssh://ana@cerrado").list_vms()
        with mock.patch.object(containers.subprocess, "Popen", side_effect=FileNotFoundError), self.assertRaisesRegex(BackendError, "“?«?ssh"):
            self.host.list_vms()

    def test_terminal_through_the_other_shell(self):
        with mock.patch.object(containers, "windows", object()):
            *start, line = self.host.terminal_command("abc")
        self.assertEqual(start, ["ssh", "-t", "-p", "2200", "ana@servidor"])
        said = subprocess.run(["sh", "-c", f"docker() {{ printf '%s|' \"$@\"; }}; {line}"], capture_output=True, text=True).stdout
        self.assertEqual(said, "exec|-it|abc|sh|-c|command -v bash >/dev/null && exec bash || exec sh|")


@unittest.skipUnless(os.environ.get("BOXEMU_SSH_BIN"), "sin servidor SSH de prueba")
class RealSshTest(unittest.TestCase):
    """El ssh de verdad donde no hay Docker (los Mac de GitHub): BOXEMU_SSH_URI es ese servidor y BOXEMU_SSH_BIN, donde busca `docker`."""

    def test_real_ssh(self):
        server, uri = ThreadingHTTPServer(("127.0.0.1", 0), Docker), os.environ["BOXEMU_SSH_URI"]
        server.daemon_threads, server.asked, server.hang_up = True, [], False
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        log, program = Path(os.environ["BOXEMU_SSH_BIN"], "log"), Path(os.environ["BOXEMU_SSH_BIN"], "docker")
        program.write_text(SSH.format(python=sys.executable, log=str(log), port=server.server_port))
        program.chmod(0o755)
        host = containers.ContainerHost(uri)
        self.addCleanup(host._tidy, True)
        for _ in range(4):
            self.assertEqual(host.list_vms(), [])
        self.assertEqual(len(host._call("GET", "/grande")), 3_000_000)
        self.assertEqual(set(log.read_text().splitlines()), {"system dial-stdio"})
        if not containers.SHARES:
            self.assertEqual(len(log.read_text().splitlines()), 1)
        with self.assertRaisesRegex(BackendError, "(?i)denied"):
            containers.ContainerHost(uri.replace("@", "-nadie@")).list_vms()


@unittest.skipUnless(os.environ.get("BOXEMU_SSH_DOCKER"), "sin otro equipo")
class RealTest(unittest.TestCase):
    """BOXEMU_SSH_DOCKER=docker+ssh://persona@equipo"""

    def test_real(self):
        uri = os.environ["BOXEMU_SSH_DOCKER"]
        host = containers.ContainerHost(uri)
        self.addCleanup(host._tidy, True)
        times = []
        for _ in range(6):
            start = time.monotonic()
            self.assertIsInstance(host.list_vms(), list)
            times.append(round(time.monotonic() - start, 3))
        print("\nsegundos por consulta:", times, "procesadores:", host.processors())
        name = f"boxemu-test-{os.getpid()}"
        host._call("POST", "/volumes/create", body={"Name": name})
        try:
            self.assertIn(name, host.volumes())
        finally:
            host._call("DELETE", f"/volumes/{name}")
        self.assertNotIn(name, host.volumes())
        if not containers.SHARES:
            self.assertEqual(len(host._idle), 1)
            process = host._idle[0][1]._process
            host._tidy(True)
            process.wait(5)
        user, _, _ = uri.rpartition("@")
        with self.assertRaisesRegex(BackendError, "(?i)denied|known|failed|resolve"):
            containers.ContainerHost(f"{user}-nadie@localhost").list_vms()
