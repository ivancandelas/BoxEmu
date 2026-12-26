"""Archivos de contenedores y copias de volúmenes. Con BOXEMU_DOCKER_TESTS=1, con Docker de verdad."""
import os
import subprocess
import tarfile
import tempfile
import unittest
import uuid
from pathlib import Path

from boxemu import container_files
from boxemu.backend import BackendError
from boxemu.container_files import Entry, Files
from boxemu.containers import DOCKER, HELPER, ContainerHost
from boxemu.importer import Cancelled


class FilesTest(unittest.TestCase):
    def test_listing(self):
        text = "regular file|5|100|b|con barra\ndirectory|4096|100|Z\nsymbolic link|3|x|a\nsocket|0|1|s\nregular empty file|0|1|0\nbasura"
        self.assertEqual(container_files.parse_listing(text), [
            Entry("Z", "dir", 4096, 100), Entry("0", "file", 0, 1), Entry("a", "link", 3, 0), Entry("b|con barra", "file", 5, 100),
            Entry("s", "other", 0, 1)])

    def test_paths_stay_inside(self):
        files = Files(None, volume="datos")
        self.assertEqual([files.real(p) for p in ("/", "/a/b", "/../../etc", "a/../b")], ["/boxemu", "/boxemu/a/b", "/boxemu/etc", "/boxemu/a/b"])
        self.assertEqual(Files(None, "c").real("/etc"), "/etc")

    def test_names_are_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("a.tar.gz", "a (2).tar.gz", ".env"):
                Path(tmp, name).touch()
            self.assertEqual([container_files.free_name(Path(tmp), n) for n in ("a.tar.gz", ".env", "b")], ["a (3).tar.gz", ".env (2)", "b"])

    def test_broken_backup_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            good, bad = Path(tmp, "a.tar.gz"), Path(tmp, "b.tar.gz")
            Path(tmp, "x").write_bytes(os.urandom(200000))
            with tarfile.open(good, "w:gz") as tar:
                tar.add(Path(tmp, "x"), "x")
            container_files.check(good)
            bad.write_bytes(good.read_bytes()[:100000])
            for path in (bad, Path(tmp, "x"), Path(tmp, "nada")):
                with self.assertRaises(BackendError):
                    container_files.check(path)


@unittest.skipUnless(os.environ.get("BOXEMU_DOCKER_TESTS"), "usa Docker de verdad")
class RealFilesTest(unittest.TestCase):
    def setUp(self):
        self.host, self.name = ContainerHost(DOCKER), "boxemu-test-" + uuid.uuid4().hex[:6]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def docker(self, *args):
        return subprocess.run(["docker", *args], check=True, capture_output=True, text=True).stdout.strip()

    def test_copy_in_and_out(self):
        self.addCleanup(subprocess.run, ["docker", "rm", "-f", self.name], capture_output=True)
        self.docker("run", "-d", "--init", "--name", self.name, "alpine", "sh", "-c",
                    "mkdir -p /d/sub; echo hola > '/d/con espacio'; ln -s /etc/passwd /d/fuera; ln '/d/con espacio' /d/sub/duro; chown -R 1234 /d; sleep 90")
        box = next(c for c in self.host.list_vms() if c.name == self.name)
        with Files(self.host, box.uuid) as files:
            self.assertEqual([(e.name, e.kind) for e in files.list("/d")], [("sub", "dir"), ("con espacio", "file"), ("fuera", "link")])
            where, skipped = files.download("/d", self.tmp)
            self.assertEqual(((where / "con espacio").read_text(), (where / "sub/duro").read_text(), skipped), ("hola\n", "hola\n", ["d/fuera"]))
            self.assertEqual(files.download("/d/con espacio", self.tmp)[0].read_text(), "hola\n")
            self.assertEqual(files.download("/d", self.tmp)[0].name, "d (2)")
            big = self.tmp / "subida"
            (big / "x").mkdir(parents=True)
            (big / "x/grande").write_bytes(os.urandom(3 * 2**20))
            seen = []
            files.upload([str(big)], "/d", seen.append)
            self.assertEqual(self.docker("exec", self.name, "stat", "-c", "%u %s", "/d/subida/x/grande"), f"1234 {3 * 2**20}")
            self.assertEqual(seen[-1], 100)
            with self.assertRaises(Cancelled):
                files.upload([str(big)], "/d", None, lambda: True)
            with self.assertRaises(BackendError):
                files.list("/no/existe")

    def test_volume(self):
        volumes = [self.name, self.name + "-copia"]
        self.addCleanup(subprocess.run, ["docker", "volume", "rm", "-f", *volumes], capture_output=True)
        self.docker("run", "--rm", "-v", f"{self.name}:/v", "alpine", "sh", "-c", "mkdir /v/sub; echo dato > /v/sub/x; chown 999:998 /v/sub/x; chmod 600 /v/sub/x; chown 999 /v")
        with Files(self.host, volume=self.name) as files:
            self.assertEqual([e.name for e in files.list("/")], ["sub"])
            self.assertNotIn(self.name, [c.name for c in self.host.list_vms()])
            self.assertEqual(files.download("/sub", self.tmp)[0], self.tmp / "sub")
            helper = files.container
            self.assertFalse([c for c in self.host.list_vms() if c.uuid == helper])  # no se enseña
        copy = self.tmp / "copia.tar.gz"
        container_files.backup(self.host, self.name, copy)
        self.assertEqual(copy.stat().st_mode & 0o777, 0o600)
        container_files.restore(self.host, copy, volumes[1])
        look = lambda v: self.docker("run", "--rm", "-v", f"{v}:/v", "alpine", "sh", "-c", "cat /v/sub/x; stat -c '%u %g %a %n' /v /v/sub /v/sub/x")
        self.assertEqual(look(volumes[1]), look(volumes[0]))
        with self.assertRaises(BackendError):
            container_files.restore(self.host, copy, volumes[1])  # ya existe: no se pisa
        self.assertEqual(self.docker("ps", "-aq", "--filter", f"label={HELPER}"), "")


if __name__ == "__main__":
    unittest.main()
