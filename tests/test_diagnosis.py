"""Diagnóstico, limpieza e imágenes nuevas de contenedores, con respuestas simuladas."""
import json
import os
import subprocess
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from boxemu import cleanup, diagnosis, image_updates
from boxemu.backend import BackendError
from boxemu.containers import DOCKER, ContainerHost, parse_container
from boxemu.image_updates import LOCAL, NEW, SAME, UNKNOWN

NOW = datetime(2026, 1, 10, tzinfo=timezone.utc)


def stopped(**state):
    return {"State": {"Running": False, "StartedAt": "2026-01-01T10:00:00.5Z", "FinishedAt": "2026-01-01T11:00:00Z", "ExitCode": 0, **state}}


class DiagnosisTest(unittest.TestCase):
    def test_why_it_stopped(self):
        self.assertEqual(diagnosis.read(stopped()).problems, ())
        self.assertEqual(diagnosis.read(stopped(ExitCode=143)).problems, ())
        self.assertIn("memoria", diagnosis.read(stopped(ExitCode=137, OOMKilled=True)).problems[0])
        self.assertIn("no existe", diagnosis.read(stopped(ExitCode=127)).problems[0])
        self.assertIn("42", diagnosis.read(stopped(ExitCode=42)).problems[0])
        self.assertIn("5 veces", diagnosis.read({**stopped(ExitCode=1), "RestartCount": 5}).problems[1])
        self.assertIn("Nunca", diagnosis.read(stopped(StartedAt="0001-01-01T00:00:00Z")).lines[0][1])
        self.assertEqual(diagnosis.ago(NOW - timedelta(hours=3), NOW), "3 horas")

    def test_health_processes_and_files(self):
        info = {"State": {"Running": True, "StartedAt": "2026-01-01T10:00:00Z", "Health": {
            "Status": "unhealthy", "FailingStreak": 3, "Log": [{"Output": "viejo"}, {"Output": "conexión rechazada\n"}]}}}
        changes = [{"Kind": 0, "Path": "/etc"}, {"Kind": 1, "Path": "/etc/nuevo"}, {"Kind": 2, "Path": "/tmp/x"}, {"Kind": 0, "Path": "/tmp"}]
        d = diagnosis.read(info, {"Titles": ["PID"], "Processes": [["1"]]}, changes)
        self.assertIn("conexión rechazada", d.problems[0])
        self.assertEqual(d.processes, (("PID",), ("1",)))
        self.assertEqual(d.files, ((1, "/etc/nuevo"), (2, "/tmp/x")))

    def test_inspection_hides_passwords(self):
        text = diagnosis.inspection_text({"Config": {"Env": ["DB_PASSWORD=hola", "LANG=es"]}})
        self.assertNotIn("hola", text)
        self.assertIn("LANG=es", text)


class FakeHost:
    uri, calls = DOCKER, []

    def __init__(self, answers, details=None, digests=None):
        self.answers, self.details, self.digests, self.calls = answers, details or {}, digests or {}, []

    def _call(self, method, path, timeout=0, body=None, **query):
        self.calls.append((method, path, query))
        if path.endswith("/usada"):
            raise BackendError("en uso")
        return json.dumps(self.answers.get(path, {})).encode()

    def network_list(self):
        return [SimpleNamespace(id=n, name=n, used_by=u, builtin=b) for n, u, b in (
            ("bridge", (), True), ("vieja", (), False), ("viva", ("web",), False))]

    def delete_network(self, uuid):
        self.calls.append(("DELETE", uuid, {}))

    def list_vms(self):
        return [parse_container(DOCKER, c) for c in self.answers["/containers/json"]]

    def image_details(self, image):
        return self.details.get(image)

    def published_digest(self, image):
        if image not in self.digests:
            raise BackendError("privada")
        return self.digests[image]


class CleanupTest(unittest.TestCase):
    DF = {"BuildCache": [{"Size": 10, "LastUsedAt": "2026-01-01T00:00:00Z"}, {"Size": 5, "LastUsedAt": "2026-01-09T00:00:00Z"},
                         {"Size": 99, "InUse": True}],
          "Images": [{"Id": "sha256:a", "RepoTags": ["web:1"], "Size": 9, "SharedSize": 4, "Containers": 0},
                     {"Id": "sha256:b", "RepoTags": None, "RepoDigests": ["web@sha256:0"], "Size": 7},
                     {"Id": "sha256:c", "RepoTags": ["db:1"], "Size": 7}],
          "Volumes": [{"Name": "libre", "UsageData": {"RefCount": 0, "Size": 3}, "Labels": {"com.docker.compose.project": "tienda"}},
                      {"Name": "ocupado", "UsageData": {"RefCount": 1, "Size": 3}}]}

    def test_only_what_nobody_uses(self):
        found = cleanup.find(FakeHost({"/system/df": self.DF, "/containers/json": [{"ImageID": "sha256:c"}]}), NOW)
        self.assertEqual([(i.kind, i.name, i.size) for i in found if i.kind != cleanup.CACHE], [
            ("image", "web:1", 5), ("untagged", "b", 7), ("volume", "libre", 3), ("network", "vieja", -1)])
        self.assertEqual([(i.id, i.size) for i in found if i.kind == cleanup.CACHE], [("old", 10), ("all", 15)])

    def test_delete_goes_on_after_a_failure(self):
        host = FakeHost({})
        items = [cleanup.Item(DOCKER, kind, name, name) for kind, name in (
            ("cache", "old"), ("cache", "all"), ("volume", "usada"), ("image", "web:1"), ("network", "vieja"))]
        done, problems = cleanup.delete(host, items)
        self.assertEqual((len(done), problems), (4, ["usada: en uso"]))
        self.assertEqual([c for c in host.calls if "prune" in c[1]], [("POST", "/build/prune", {"all": "true"})])
        self.assertIn(("DELETE", "/images/web%3A1", {}), host.calls)


class ImageUpdatesTest(unittest.TestCase):
    def test_states(self):
        box = lambda name, image, image_id: {"Id": name, "Names": [f"/{name}"], "State": "running", "Image": image, "ImageID": image_id}
        details = {"nueva:1": {"Id": "n", "RepoDigests": ["nueva@sha256:1"]}, "igual:1": {"Id": "i", "RepoDigests": ["igual@sha256:2"]},
                   "mia": {"Id": "m", "RepoDigests": []}, "privada:1": {"Id": "p", "RepoDigests": ["privada@sha256:3"]}}
        host = FakeHost({"/containers/json": [box("a", "nueva:1", "n"), box("b", "igual:1", "i"), box("c", "mia", "m"),
                                              box("d", "privada:1", "p"), box("e", "igual:1", "vieja")]},
                        details, {"nueva:1": "sha256:9", "igual:1": "sha256:2"})
        self.assertEqual({s.vm.name: s.state for s in image_updates.check([host])},
                         {"a": NEW, "b": SAME, "c": LOCAL, "d": UNKNOWN, "e": NEW})  # «e» sigue con la que tenía antes esa etiqueta

    def test_database_jump(self):
        for old, new, jump in (("postgres:16", "postgres:17", True), ("postgres:16.1", "postgres:16.2-alpine", False), ("nginx:1", "nginx:2", False)):
            self.assertEqual(image_updates.is_database_jump(old, new), jump, new)


@unittest.skipUnless(os.environ.get("BOXEMU_DOCKER_TESTS"), "usa Docker de verdad")
class RealTest(unittest.TestCase):
    def test_diagnosis(self):
        host, name = ContainerHost(DOCKER), "boxemu-test-" + uuid.uuid4().hex[:6]
        docker = lambda *a: subprocess.run(["docker", *a], check=True, capture_output=True)
        try:
            docker("run", "-d", "--name", name, "--init", "alpine", "sh", "-c", "echo hola; touch /nuevo; sleep 60; exit 3")
            box = next(c for c in host.list_vms() if c.name == name)
            d = host.diagnosis(box.uuid)
            self.assertEqual(d.files, ((diagnosis.ADDED, "/nuevo"),))
            self.assertTrue(any("sleep 60" in " ".join(p) for p in d.processes))
            self.assertRegex(host.log_text(box, times=True), r"^20\d\d-\d\d-\d\d \d\d:\d\d:\d\d +hola")
            docker("kill", name)
            self.assertIn("fuerza", host.diagnosis(box.uuid).problems[0])
        finally:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)


if __name__ == "__main__":
    unittest.main()
