"""Proyectos de Compose: archivos y órdenes con un `docker` simulado y, con BOXEMU_DOCKER_TESTS=1, Compose real."""
import os
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from boxemu import compose
from boxemu.backend import BackendError
from boxemu.compose import Project, Projects
from boxemu.containers import DOCKER, ContainerHost, parse_container
from boxemu.importer import Cancelled

FAKE = """#!/bin/sh
echo "$@" >> "$0.calls"
case "$*" in
  *version*) echo 2.30.0;;
  *pull*) echo "no such image: nada" ; exit 1;;
  *--build*) sleep 20;;
  *config*) while [ $# -gt 0 ]; do [ "$1" = -f ] && grep -q MAL "$2" && { echo "$2: line 3: malo" >&2; exit 1; }; shift; done
    echo 'time="x" level=warning msg="The \\"CLAVE\\" variable is not set."' >&2;;
esac
"""


def container(service, folder="/srv/tienda", files="/srv/tienda/compose.yaml", project="tienda"):
    prefix = "com.docker.compose."
    return parse_container(DOCKER, {"Id": service * 8, "Names": [f"/{project}-{service}-1"], "State": "running", "Labels": {
        prefix + "project": project, prefix + "service": service, prefix + "project.working_dir": folder,
        prefix + "project.config_files": files}})


class ComposeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.engine = self.folder / "docker"
        self.engine.write_text(FAKE)
        self.engine.chmod(0o755)
        self.file = self.folder / "compose.yaml"
        self.file.write_text("services: {}\n")
        self.project = Project(DOCKER, "tienda", str(self.folder), ("compose.yaml",))

    def calls(self):
        return (self.folder / "docker.calls").read_text().splitlines()

    def test_project_comes_from_its_containers(self):
        both = "/srv/tienda/compose.yaml,/srv/tienda/extra.yaml"
        found = compose.from_containers([container("a"), container("b", files=both), container("c", "/otra", "/otra/x.yaml")])
        self.assertEqual((found.folder, found.files), ("/srv/tienda", tuple(both.split(","))))
        self.assertIn("/srv/tienda/compose.yaml", found.problem())  # no existe en este equipo
        self.assertTrue(compose.from_containers([container("a", "", "")]).problem())
        self.assertEqual(self.project.problem(), "")

    def test_known_projects_survive(self):
        path = self.folder / "compose.json"
        Projects(path).keep(self.project)
        again = Projects(path)
        self.assertEqual(again.of((DOCKER, "tienda"), []), self.project)
        self.assertEqual(again.of((DOCKER, "tienda"), [container("a")]).folder, "/srv/tienda")  # manda lo que hay en marcha
        again.forget((DOCKER, "tienda"))
        self.assertEqual(Projects(path).known, {})
        path.write_text("roto")
        self.assertEqual(Projects(path).known, {})

    def test_orders(self):
        compose.run([str(self.engine)], self.project, compose.UP)
        self.assertEqual(self.calls()[-1], f"compose -p tienda --project-directory {self.folder} -f {self.file} up -d")
        with self.assertRaisesRegex(BackendError, "no such image"):  # sin la imagen nueva no se toca nada
            compose.run([str(self.engine)], self.project, *compose.update_orders())
        self.assertIn("pull", self.calls()[-1])
        start = time.monotonic()
        with self.assertRaises(Cancelled):
            compose.run([str(self.engine)], self.project, compose.REBUILD, cancelled=lambda: True)
        self.assertLess(time.monotonic() - start, 5)
        with self.assertRaisesRegex(BackendError, "Compose"):
            compose.run(["/no/existe"], self.project, compose.UP)

    def test_edit(self):
        env, engine = self.folder / ".env", [str(self.engine)]
        before = {self.file: compose.read(self.file), env: compose.read(env)}
        self.assertIsNone(before[env])
        texts = {self.file: "services: {a: 1}\n", env: "CLAVE=1\n"}
        self.assertEqual(compose.validate(engine, self.project, texts), 'The "CLAVE" variable is not set.')
        self.assertIn("--env-file /", self.calls()[-1])
        with self.assertRaisesRegex(BackendError, "^compose.yaml: line 3: malo$"):  # con el nombre real, no el temporal
            compose.validate(engine, self.project, {self.file: "MAL"})
        self.assertEqual(self.file.read_text(), "services: {}\n")
        self.file.chmod(0o640)
        compose.save(texts, before)
        self.assertEqual((self.file.read_text(), env.read_text()), tuple(texts.values()))
        self.assertEqual((self.file.stat().st_mode & 0o777, env.stat().st_mode & 0o777), (0o640, 0o600))
        with self.assertRaisesRegex(BackendError, "compose.yaml"):  # otro lo cambió mientras se editaba
            compose.save({self.file: "x"}, before)

    def test_names_and_output(self):
        self.assertEqual([compose.clean_name(n) for n in ("Mi Tienda", "_a-B_1", "ñ", "9x")], ["mitienda", "a-b_1", "", "9x"])
        self.assertEqual(compose.find_file(self.folder), self.file)
        mixed = compose._by_time("b-1  | 2026-01-01T10:00:02.5Z dos\na-1  | 2026-01-01T10:00:01.5Z uno\na-1  | 2026-01-01T10:00:03Z tres")
        self.assertEqual(mixed, "a-1  | 10:00:01  uno\nb-1  | 10:00:02  dos\na-1  | 10:00:03  tres")
        self.assertEqual(compose.why([" Container a-1  Starting", "Error response: puerto ocupado"]), "Error response: puerto ocupado")


@unittest.skipUnless(os.environ.get("BOXEMU_DOCKER_TESTS"), "usa Docker de verdad")
class RealComposeTest(unittest.TestCase):
    def test_whole_life(self):
        host, name = ContainerHost(DOCKER), "boxemu-test-" + uuid.uuid4().hex[:6]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "compose.yaml"
            text = "services:\n  a:\n    image: alpine\n    init: true\n    command: sh -c 'echo hola $$V; sleep 300'\n    environment: {V: \"$V\"}\n" \
                   "    volumes: [datos:/datos]\nvolumes: {datos: }\n"
            path.write_text(text)
            project = Project(DOCKER, name, folder, (str(path),))
            run = lambda *o, **k: compose.run(host.cli(), project, *o, **k)
            mine = lambda: [c for c in host.list_vms() if c.group == name]
            try:
                run(compose.UP)
                self.assertEqual(compose.from_containers(mine()), project)
                self.assertIn('"V"', compose.validate(host.cli(), project, {path: text}))
                with self.assertRaisesRegex(BackendError, "yaml|services"):
                    compose.validate(host.cli(), project, {path: "services: [1"})
                before = {path: text, project.env_path(): None}
                compose.save({path: text, project.env_path(): "V=mundo\n"}, before)
                run(*compose.update_orders())
                time.sleep(1)
                self.assertIn("hola mundo", compose.logs(host.cli(), project))
                run(compose.DOWN)
                self.assertEqual(mine(), [])
                self.assertIn(f"{name}_datos", host.volumes())  # los datos se quedan
                run(compose.UP)
                self.assertEqual(len(mine()), 1)
            finally:
                subprocess.run([*host.cli(), "compose", *project.arguments(), "down", "-v"], capture_output=True)


if __name__ == "__main__":
    unittest.main()
