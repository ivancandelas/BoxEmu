"""Diálogos de Docker sin pantalla. Con BOXEMU_DOCKER_TESTS=1, la ventana con Docker de verdad."""
import os
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox

from boxemu import cleanup, compose, docker_run, image_updates, registries
from boxemu.backend import RUNNING, BackendError
from boxemu.container_files import Entry
from boxemu.containers import DOCKER
from boxemu.media import IMAGE, VOLUME, Medium
from boxemu.recipes import NVIDIA
from boxemu.ui.build_dialog import BuildDialog
from boxemu.ui.cleanup_dialog import CleanupDialog
from boxemu.ui.compose_dialog import ComposeWindow, NewProjectDialog
from boxemu.ui.container_dialog import ContainerDialog
from boxemu.ui.files_dialog import FilesDialog
from boxemu.ui.image_updates import ImageUpdatesDialog
from boxemu.ui.main_window import MainWindow
from boxemu.ui.media_dialog import MediaDialog
from boxemu.ui.registry_dialog import RegistryDialog
from tests.test_containers import fake_host
from tests.test_gui import parse_box, wait_for

app = QApplication.instance() or QApplication([])


class FakeFiles:
    def __init__(self):
        self.sent, self.closed, self.broken = [], 0, False

    def __enter__(self):
        return self

    def close(self):
        self.closed += 1

    def list(self, path):
        if self.broken:
            raise BackendError("no se pudo")
        return [Entry("etc", "dir", 0, 1), Entry("nota.txt", "file", 5, 1)] if path == "/" else []

    def upload(self, paths, folder, progress=None, cancelled=None):
        self.sent.append((paths, folder))

    def download(self, path, folder, progress=None, cancelled=None):
        return Path(folder, "nota (2).txt"), ["x"]


class DialogsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_files(self):
        files = FakeFiles()
        dialog = FilesDialog(None, files, "Archivos")
        self.assertTrue(wait_for(lambda: dialog.list.topLevelItemCount() == 2))
        self.assertFalse(dialog.get.isEnabled())
        dialog.list.setCurrentItem(dialog.list.topLevelItem(1))
        with mock.patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.tmp)):
            dialog.get.click()
        self.assertTrue(wait_for(lambda: "nota (2).txt" in dialog.status.text()))
        with mock.patch("boxemu.ui.files_dialog.confirm", return_value=False) as asked:
            dialog._send([str(self.tmp / "nota.txt")])  # ya existe: pregunta
        self.assertTrue(asked.called)
        self.assertEqual(files.sent, [])
        dialog._send([str(self.tmp / "otro")])
        self.assertTrue(wait_for(lambda: files.sent == [([str(self.tmp / "otro")], "/")] and dialog.put.isEnabled()))
        dialog._enter(dialog.list.topLevelItem(0))
        self.assertTrue(wait_for(lambda: dialog.path.text() == "/etc"))
        files.broken = True
        dialog.up()
        self.assertTrue(wait_for(lambda: dialog.status.text() == "no se pudo"))
        self.assertEqual(dialog.now, "/etc")  # sigue donde estaba
        dialog.close()
        self.assertTrue(wait_for(lambda: files.closed == 1))

    def test_pasted_docker_run(self):
        dialog = ContainerDialog(None, [(fake_host(self), "Docker", [], [], [], ["bridge", "mia"])])
        self.addCleanup(dialog.close)
        dialog.fill_from(*docker_run.parse("docker run --name app -p 8443:443 -v datos:/d -e A=1 --network mia --gpus all --cap-add NET_ADMIN "
                                           "--ulimit x=1 -u 5 --cpus 2 imagen:1 orden"))
        spec = dialog.spec()
        self.assertEqual((spec.name, spec.image, spec.command, spec.network, spec.gpu, spec.caps, spec.user, spec.cpus),
                         ("app", "imagen:1", "orden", "mia", NVIDIA, ("NET_ADMIN",), "5", 2))
        self.assertEqual((spec.ports[0].host, spec.mounts[0].source, spec.env), (8443, "datos", (("A", "1"),)))
        self.assertIn("--ulimit x=1", dialog.status.text())
        self.assertIn("--cap-add", dialog.status.text())

    def test_image_updates(self):
        found = [image_updates.Status(parse_box(name="a", id="1" * 64), "a:1", image_updates.NEW, "nueva"),
                 image_updates.Status(parse_box(name="b", id="2" * 64), "b:1", image_updates.SAME, "igual")]
        with mock.patch.object(image_updates, "check", return_value=found):
            dialog, chosen = ImageUpdatesDialog(None, [], None), []
            dialog.chosen.connect(chosen.extend)
            self.assertTrue(wait_for(lambda: dialog.list.topLevelItemCount() == 2))
        self.assertFalse(dialog.ok.isEnabled())
        self.assertIsNone(dialog.list.topLevelItem(1).data(0, Qt.CheckStateRole))
        dialog.list.topLevelItem(0).setCheckState(0, Qt.Checked)
        dialog.ok.click()
        self.assertEqual([s.image for s in chosen], ["a:1"])

    def test_cleanup(self):
        items = [cleanup.Item(DOCKER, cleanup.VOLUME, "datos", "datos", 10, ""), cleanup.Item(DOCKER, cleanup.IMAGE, "i", "i:1", 20, "")]
        with mock.patch.object(cleanup, "find", return_value=items), mock.patch.object(cleanup, "delete", return_value=(1, ["una falló"])) as delete:
            dialog = CleanupDialog(None, [("motor", "Docker")])
            self.addCleanup(dialog.close)
            self.assertTrue(wait_for(lambda: dialog.list.topLevelItemCount() == 2))
            self.assertEqual(dialog.picked(), [])
            dialog.list.topLevelItem(1).setCheckState(0, Qt.Checked)
            with mock.patch("boxemu.ui.cleanup_dialog.confirm", return_value=False):
                dialog.ok.click()
            self.assertFalse(delete.called)
            with mock.patch("boxemu.ui.cleanup_dialog.confirm", return_value=True) as asked:
                dialog.ok.click()
            self.assertIn("datos", asked.call_args.args[3])
            self.assertTrue(wait_for(lambda: dialog.warning.text() == "una falló"))
            self.assertEqual(delete.call_args.args, ("motor", items[:1]))

    def test_compose_files(self):
        path = self.tmp / "compose.yaml"
        path.write_text("services: {}\n")
        project = compose.Project(DOCKER, "tienda", str(self.tmp), (str(path),))
        with mock.patch.object(compose, "logs", return_value="web | hola"), mock.patch.object(compose, "validate", return_value="") as validate:
            window, applied = ComposeWindow(None, ["docker"], project, ["web"], "files"), []
            window.apply.connect(applied.append)
            edit = window.edits[path]
            self.assertFalse(window.save.isEnabled())
            edit.setPlainText("services: {web: {image: a}}\n")
            with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.No):
                self.assertFalse(window.close())  # hay cambios sin guardar
            validate.side_effect = BackendError("línea 1")
            window.save.click()
            self.assertTrue(wait_for(lambda: "línea 1" in window.warning.text()))
            self.assertEqual(path.read_text(), "services: {}\n")
            validate.side_effect = None
            window.save_apply.click()
            self.assertTrue(wait_for(lambda: applied == [project]))
            self.assertIn("image: a", path.read_text())
            self.assertFalse((self.tmp / ".env").exists())
            window.tabs.setCurrentIndex(0)
            window._load()
            self.assertTrue(wait_for(lambda: "hola" in window.log.view.toPlainText()))
            self.assertTrue(window.close())

    def test_new_project(self):
        with mock.patch.object(compose, "validate", return_value=""):
            dialog = NewProjectDialog(None, DOCKER, ["docker"], ["usado"])
            self.assertFalse(dialog.ok.isEnabled())
            dialog.folder.setText(str(self.tmp / "Mi Tienda"))
            self.assertTrue(dialog.ok.isEnabled(), dialog.name.text())
            dialog.name.setText("usado")
            self.assertFalse(dialog.ok.isEnabled())
            dialog.name.setText("tienda")
            dialog._create()
            self.assertTrue(wait_for(lambda: dialog.project))
        self.assertTrue((self.tmp / "Mi Tienda/compose.yaml").is_file())

    def test_build(self):
        (self.tmp / "Dockerfile").write_text("FROM x\n")
        dialog, built = BuildDialog(None, ["sh", "-c", "echo paso 1; exit 0"]), []
        dialog.built.connect(built.append)
        self.assertFalse(dialog.start.isEnabled())
        dialog.file.setText(str(self.tmp / "Dockerfile"))
        self.assertTrue(dialog.name.text().endswith(":1"))
        dialog.name.setText("Mala Imagen")
        self.assertFalse(dialog.start.isEnabled())
        dialog.name.setText("mia:1")
        dialog.arguments.setText("A=1 B=2")
        self.assertEqual(dialog.command()[3:], ["build", "-t", "mia:1", "-f", str(self.tmp / "Dockerfile"), "--build-arg", "A=1", "--build-arg", "B=2", str(self.tmp)])
        dialog.start.click()
        self.assertTrue(wait_for(lambda: not dialog.use.isHidden()))
        self.assertIn("paso 1", dialog.output.toPlainText())
        dialog.engine = ["sh", "-c", "echo fallo grave; exit 1"]
        dialog.start.click()
        self.assertTrue(wait_for(lambda: "fallo grave" in dialog.status.text()))
        self.assertTrue(dialog.use.isHidden())
        dialog.use.click()
        self.assertEqual(built, ["mia:1"])

    def test_registries(self):
        host = SimpleNamespace(scheme="docker", cli=lambda: ["docker"])
        with mock.patch.object(registries, "signed_in", return_value=["ghcr.io"]), mock.patch.object(registries, "login") as login, \
                mock.patch.object(registries, "logout") as logout:
            dialog = RegistryDialog(None, host)
            self.addCleanup(dialog.close)
            self.assertTrue(wait_for(lambda: dialog.list.count() == 1))
            dialog.user.setText("ana")
            dialog.secret.setText("clave")
            login.side_effect = BackendError("mala clave")
            dialog.enter.click()
            self.assertTrue(wait_for(lambda: dialog.status.text() == "mala clave"))
            login.side_effect = None
            dialog.enter.click()
            self.assertTrue(wait_for(lambda: not dialog.secret.text()))
            self.assertEqual(login.call_args.args, (["docker"], "docker.io", "ana", "clave"))
            self.assertTrue(wait_for(lambda: dialog.list.count() == 1))
            dialog.list.setCurrentRow(0)
            dialog.out.click()
            self.assertTrue(wait_for(lambda: logout.called))

    def test_media_buttons(self):
        host = SimpleNamespace(uri=DOCKER, volume_sizes=lambda: {})
        dialog = MediaDialog(None, [host], lambda uri: "Docker")
        self.addCleanup(dialog.close)
        got = []
        dialog.backup.connect(lambda m, path: got.append((m.name, path)))
        dialog.restore.connect(lambda h, path, name: got.append((h, path, name)))
        dialog.upload.connect(lambda m, name: got.append((m.name, name)))
        volume = Medium(DOCKER, VOLUME, "datos", "datos", 5, "")
        image = Medium(DOCKER, IMAGE, "app:1", "app:1", 5, "")
        with mock.patch.object(dialog, "selected", return_value=[volume]), mock.patch.object(QFileDialog, "getSaveFileName", return_value=("/x.tar.gz", "")):
            dialog._backup()
        with mock.patch.object(QFileDialog, "getOpenFileName", return_value=("/c/datos-2026-01-02.tar.gz", "")), \
                mock.patch.object(QInputDialog, "getText", side_effect=lambda *a, text="", **k: (text, True)):
            dialog._restore()
        with mock.patch.object(dialog, "selected", return_value=[image]), mock.patch.object(QInputDialog, "getText", return_value=("ana/app:1", True)):
            dialog._upload()
        self.assertEqual(got, [("datos", "/x.tar.gz"), (host, "/c/datos-2026-01-02.tar.gz", "datos"), ("app:1", "ana/app:1")])


@unittest.skipUnless(os.environ.get("BOXEMU_DOCKER_TESTS"), "usa Docker de verdad")
class RealWindowTest(unittest.TestCase):
    def test_compose_project(self):
        name = "boxemutest" + uuid.uuid4().hex[:6]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name, "compose.yaml")
        path.write_text("services:\n  uno: {image: alpine, init: true, command: 'sh -c \"echo hola; sleep 300\"'}\n  dos: {image: alpine, init: true, command: sleep 300}\n")
        window = MainWindow([])
        self.addCleanup(window.close)
        self.addCleanup(window.timer.stop)
        self.addCleanup(subprocess.run, ["docker", "compose", "-p", name, "-f", str(path), "down", "-t", "0", "--remove-orphans"], capture_output=True)
        window._add_host(DOCKER)
        project = compose.Project(DOCKER, name, tmp.name, (str(path),))
        window._compose("Creando", project, compose.UP)
        mine = lambda: [v for v in window._vms() if v.group == name]
        self.assertTrue(wait_for(lambda: len(mine()) == 2 and all(v.state == RUNNING for v in mine()), 40))
        found = compose.from_containers(mine())
        self.assertIn(project.name, str(found))
        old = {v.uuid for v in mine()}
        window._project_window(project, mine(), "files")
        editor = window.findChild(ComposeWindow)
        editor.edits[path].setPlainText(path.read_text().replace("  dos: {image: alpine, init: true, command: sleep 300}\n", "").replace("hola", "adios"))
        editor.save_apply.click()
        self.assertTrue(wait_for(lambda: "dos" in editor.warning.text(), 20))  # su contenedor sigue: se avisa, no se borra
        self.assertTrue(wait_for(lambda: len({v.uuid for v in mine()} - old) == 1 and len(mine()) == 2, 40))
        editor.tabs.setCurrentIndex(0)
        self.assertTrue(wait_for(lambda: "adios" in editor.log.view.toPlainText(), 20))
        editor.close()
        window.tree.setCurrentItem(next(i for k, i in window.items.items() if k == mine()[0].key))
        self.assertTrue(window.actions_["files"].isEnabled())
        window.browse_files()
        dialog = window.findChild(FilesDialog)
        self.assertTrue(wait_for(lambda: dialog.list.topLevelItemCount() > 5))
        dialog.close()
        with mock.patch.object(window, "_confirm", return_value=True):
            window._compose_down(project, mine())
        self.assertTrue(wait_for(lambda: len(mine()) == 1, 40))


if __name__ == "__main__":
    unittest.main()
