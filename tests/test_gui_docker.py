"""Diálogos de Docker sin pantalla. Con BOXEMU_DOCKER_TESTS=1, la ventana con Docker de verdad."""
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox

from boxemu import cleanup, compose, container_files, docker_run, image_updates, networks, registries
from boxemu.backend import RUNNING, BackendError
from boxemu.container_files import Entry
from boxemu.containers import DOCKER
from boxemu.domxml import new_domain
from boxemu.media import DISK, IMAGE, ISO, PLACE, VOLUME, Medium
from boxemu.networks import NAT, Address, Network
from boxemu.recipes import NVIDIA
from boxemu.ui.build_dialog import BuildDialog
from boxemu.ui.cleanup_dialog import CleanupDialog
from boxemu.ui.compose_dialog import ComposeWindow, NewProjectDialog
from boxemu.ui.container_dialog import ContainerDialog
from boxemu.ui.files_dialog import FilesDialog
from boxemu.ui.image_updates import ImageUpdatesDialog
from boxemu.ui.container_settings import ContainerSettingsDialog
from boxemu.ui.main_window import MainWindow
from boxemu.ui.disk_form import CopyForm, DiskForm, PlaceForm, RestoreForm, VolumeForm
from boxemu.ui.media_dialog import TABS, MediaDialog
from boxemu.ui.settings import SettingsDialog
from boxemu.ui.network_dialog import AddressesDialog, NetworkDialog, NetworkForm, PickContainers
from boxemu.ui.registry_dialog import RegistryDialog
from tests.test_container_config import current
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
        dialog.show()
        gone = []
        dialog.destroyed.connect(lambda *_: gone.append(1))
        dialog.close_button.click()  # a la primera
        self.assertTrue(wait_for(lambda: gone))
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
            window.show()
            edit = window.edits[path]
            self.assertFalse(window.save.isEnabled())
            edit.setPlainText("services: {web: {image: a}}\n")
            with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.No):
                window.close()
            self.assertTrue(window.isVisible())  # hay cambios sin guardar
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

    def test_advanced_settings(self):
        failures = []
        with mock.patch.object(sys, "excepthook", lambda *exc: failures.append(exc)):  # lo que falla dentro de una señal solo se imprime
            dialog = ContainerSettingsDialog(None, current(lambda i: i["Config"].update(Labels={})), networks=["mia", "tienda_red"])
            self.addCleanup(dialog.close)
            self.assertFalse(dialog.ok.isEnabled())
            more = dialog.advanced
            self.assertEqual((more.network.currentData(), more.user.text()), ("tienda_red", "1000"))
            more.network.setCurrentIndex(more.network.findData("mia"))
            more.health.setText("true")
            self.assertTrue(dialog.ok.isEnabled())
            new = dialog.settings()
            self.assertEqual((new.network, new.health, new.rebuilds(dialog.old)), ("mia", "true", True))
        self.assertEqual(failures, [])

    def test_removed_services(self):
        path = self.tmp / "compose.yaml"
        path.write_text("services: {}\n")
        with mock.patch.object(compose, "logs", return_value=""), mock.patch.object(compose, "services", return_value={"web"}):
            window, asked = ComposeWindow(None, ["docker"], compose.Project(DOCKER, "t", str(self.tmp), (str(path),)), ["web", "vieja"], "files"), []
            window.leftovers.connect(asked.append)
            self.assertTrue(wait_for(lambda: not window.clean.isHidden()))
            self.assertIn("vieja", window.warning.text())
            window.clean.click()
            self.assertEqual(asked, [["vieja"]])
            self.assertTrue(window.clean.isHidden())
            window.close()

    def test_only_its_own_containers(self):
        box = lambda service, files: replace(parse_box(), group="t", service=service, compose=("/p", files, ""))
        project = compose.Project(DOCKER, "t", "/p", ("/p/a.yml", "/p/b.yml"))
        vms = [box("a", "/p/a.yml"), box("b", "/p/a.yml,/p/b.yml"), box("otra", "/p/c.yml"), replace(parse_box(), group="t", service="x")]
        self.assertEqual(compose.mine(project, vms), ["a", "b"])

    def test_edit_docker_network(self):
        made = []
        host = SimpleNamespace(uri=DOCKER, can_network=True, network_list=lambda: [], edit_network=lambda uuid, spec: made.append((uuid, spec)) or "")
        net = Network(DOCKER, "n1", "mia", NAT, True, "10.1.0.0/24", used_by=("web",), editable=True)
        with mock.patch("boxemu.networks.collect", return_value=([net], [])):
            dialog = NetworkDialog(None, [host], lambda uri: "Docker")
            self.addCleanup(dialog.close)
            self.assertTrue(wait_for(lambda: dialog.tree.topLevelItemCount() and not dialog.busy))
            dialog.tree.setCurrentItem(dialog.tree.topLevelItem(0))
            self.assertTrue(dialog.buttons["edit"].isEnabled())

            def change(form):
                form.subnet.setText("10.9.0.0/24")
                return True
            with mock.patch.object(NetworkForm, "exec", change), mock.patch.object(dialog, "_confirm", return_value=False) as asked:
                dialog._edit()
                self.assertIn("web", asked.call_args.args[2])
                self.assertEqual(made, [])
                asked.return_value = True
                dialog._edit()
                self.assertTrue(wait_for(lambda: made and not dialog.busy))
            self.assertEqual(made[0][1].subnet, "10.9.0.0/24")

    def test_virtualbox_networks(self):
        """Las NAT se crean y se cambian con lo que VirtualBox admite; las demás solo se ven."""
        made, uri = [], "vbox:///user"
        host = SimpleNamespace(uri=uri, can_network=True, network_kinds=(NAT,), network_list=lambda: [], create_network=lambda spec: made.append(spec),
                               edit_network=lambda key, spec: made.append((key, spec)) or "")
        nat = Network(uri, "nat:casa", "casa", NAT, True, "192.168.150.0/24", "192.168.150.1", ("192.168.150.2", "192.168.150.254"), editable=True)
        only = Network(uri, "host:vboxnet0", "vboxnet0", "host", True, "192.168.56.0/24", "192.168.56.1", ("192.168.56.101", "192.168.56.254"), fixed=True)
        with mock.patch("boxemu.networks.collect", return_value=([nat, only], [])):
            dialog = NetworkDialog(None, [host], lambda uri: "VirtualBox")
            self.addCleanup(dialog.close)
            self.assertTrue(wait_for(lambda: dialog.tree.topLevelItemCount() == 2 and not dialog.busy))
            for name, wanted in (("casa", {"new", "edit", "delete"}), ("vboxnet0", {"new"})):
                dialog.tree.setCurrentItem(dialog.tree.findItems(name, Qt.MatchExactly)[0])
                self.assertEqual({k for k, b in dialog.buttons.items() if b.isEnabled()}, wanted)

            def fill(form):
                form.name.setText("nueva")
                self.assertEqual((form.kind.count(), form.subnet.text(), form.ok.isEnabled()), (1, "192.168.151.0/24", True))
                self.assertFalse(form.more.isVisibleTo(form) or form.form.isRowVisible(form.autostart))
                return True
            with mock.patch.object(networks, "host_routes", return_value=[]), mock.patch.object(NetworkForm, "exec", fill):
                dialog._new()
                self.assertTrue(wait_for(lambda: made and not dialog.busy))
            self.assertEqual((made[0].name, made.pop().subnet), ("nueva", "192.168.151.0/24"))
            dialog.tree.setCurrentItem(dialog.tree.findItems("casa", Qt.MatchExactly)[0])

            def change(form):
                self.assertFalse(form.name.isEnabled())
                form.dhcp.setChecked(False)
                return True
            with mock.patch.object(networks, "host_routes", return_value=[]), mock.patch.object(NetworkForm, "exec", change):
                dialog._edit()
                self.assertTrue(wait_for(lambda: made and not dialog.busy))
            self.assertEqual((made[0][0], made[0][1].subnet, made[0][1].dhcp), ("nat:casa", "192.168.150.0/24", False))

    def test_network_form(self):
        host = SimpleNamespace(uri="qemu:///system")
        form = NetworkForm(None, [(host, "KVM"), (SimpleNamespace(uri=DOCKER), "Docker")], [])
        self.addCleanup(form.close)
        form.name.setText("mia")
        form._subnet_touched = True
        form.subnet.setText("10.9.0.0/24")
        spec = form.spec()
        self.assertEqual((spec.gateway, spec.dhcp_range, spec.domain, spec.ipv6), ("", ("10.9.0.2", "10.9.0.254"), "", ""))
        form.gateway.setText("10.9.0.254")
        self.assertEqual(form.first.placeholderText(), "10.9.0.1")
        form.with_ipv6.setChecked(True)
        self.assertTrue(form.ok.isEnabled(), form.warning.text())
        form.subnet.setText("10.8.0.0/24")  # la puerta de enlace anterior ya no sirve
        self.assertEqual((form.gateway.text(), form.ok.isEnabled()), ("", True))
        form.host.setCurrentIndex(1)
        form.pool.setText("10.8.0.128/25")
        spec = form.spec()
        self.assertEqual((spec.pool, spec.dhcp_range, spec.domain), ("10.8.0.128/25", None, None))
        net = Network("qemu:///system", "n", "mia", NAT, True, "10.9.0.0/24", "10.9.0.9", ("10.9.0.50", "10.9.0.60"), domain="casa", ipv6="fd00:1::/64")
        form = NetworkForm(None, [(host, "KVM")], [net], net)
        self.addCleanup(form.close)
        spec = form.spec()
        self.assertEqual((spec.gateway, spec.dhcp_range, spec.domain, spec.ipv6), (net.gateway, net.dhcp, "casa", "fd00:1::/64"))
        form.gateway.clear()
        self.assertEqual(form.spec().gateway, "10.9.0.1")  # vacío es automático, no «como estaba»

    def test_pick_containers(self):
        net = Network(DOCKER, "n", "mia", NAT, True, "10.9.0.0/24")
        form = PickContainers(None, "t", "x", {"1": ("web", True), "2": ("db", False)}, "Conectar", net)
        self.addCleanup(form.close)
        self.assertFalse(form.ok.isEnabled())
        form.list.item(0).setCheckState(Qt.Checked)
        form.alias.setText("w")
        form.ip.setText("10.8.0.5")
        self.assertFalse(form.ok.isEnabled())
        form.ip.setText("10.9.0.5")
        self.assertEqual((form.chosen(), form.values()), ({"1": "web"}, {"alias": "w", "ip": "10.9.0.5"}))
        form.list.item(1).setCheckState(Qt.Checked)
        self.assertEqual((len(form.chosen()), form.values(), form.ok.isEnabled()), (2, {}, True))  # una dirección no es de dos

    def test_pods(self):
        window = MainWindow([])
        self.addCleanup(window.close)
        boxes = [replace(parse_box(), group="pp", pod="pp")]
        self.assertTrue(window._is_pod(boxes))
        self.assertFalse(window._is_pod([replace(parse_box(), group="tienda", pod="pp")]))  # manda Compose
        self.assertFalse(window._is_pod([]))
        self.assertTrue(window.sets.why_not(boxes))
        calls = []
        window.hosts[DOCKER] = SimpleNamespace(uri=DOCKER, pod_action=lambda *a: calls.append(a))
        with mock.patch.object(window, "group_vms", return_value=boxes), mock.patch.object(window, "refresh"), \
                mock.patch.object(window, "_confirm", return_value=True):
            for text, slot in window._group_entries((DOCKER, "pp")):
                if text:
                    slot()
                    self.assertTrue(wait_for(lambda: calls and not window._busy))
                    wait_for(lambda: False, 0.2)
        self.assertEqual(calls, [("pp", a) for a in ("start", "stop", "restart", "delete")])
        window.hosts.pop(DOCKER)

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

    def test_volume_and_copy_forms(self):
        host = SimpleNamespace(uri=DOCKER)
        form = VolumeForm(None, [(host, "Docker")], {(DOCKER, "viejo")})
        self.addCleanup(form.close)
        form.name.setText("datos")
        self.assertTrue(form.ok.isEnabled())
        for kind, fill in ((1, {"folder": "/srv/datos"}), (2, {"server": "nas", "path": "/export"}), (3, {"server": "nas", "path": "docs"})):
            form.kind.setCurrentIndex(kind)
            for field in ("server", "path"):
                getattr(form, field).clear()
            form._sync()
            self.assertFalse(form.ok.isEnabled())
            for field, text in fill.items():
                widget = getattr(form, field)
                getattr(widget, "edit", widget).setText(text)
            self.assertTrue(form.ok.isEnabled(), form.warning.text())
        form.user.setText("ana")
        form.password.setText("a,b")
        self.assertFalse(form.ok.isEnabled())
        form.password.setText("ab")
        self.assertEqual(form.spec().body()["DriverOpts"], {"type": "cifs", "device": "//nas/docs", "o": "username=ana,password=ab"})
        form.kind.setCurrentIndex(2)
        form.path.setText("export")
        self.assertEqual(form.spec().body()["DriverOpts"], {"type": "nfs", "o": "addr=nas,rw", "device": ":/export"})

        taken = lambda uri, place, name: name == "otro"
        form = CopyForm(None, "t", [(host, "Docker")], "datos", "Guardar", taken, keep="Conservar", keep_only="Lo usa web")
        self.addCleanup(form.close)
        self.assertFalse(form.ok.isEnabled())  # nada cambió
        form.name.setText("otro")
        self.assertFalse(form.ok.isEnabled())
        form.name.setText("nuevo")
        self.assertEqual((form.ok.isEnabled(), form.keep.isEnabled(), form.values()), (True, False, (host, "nuevo", "", True)))

    def test_places(self):
        done, tasks, switched = [], [], []
        uri = "qemu:///session"
        place = lambda name, folder, drive="d1": Medium(PLACE, uri, folder, name, folder, 5, 2**30, drive=drive)
        items = [place("boxemu", "/p"), place("lento", "/q"), Medium(DISK, uri, "/p/a.qcow2", "a.qcow2", "boxemu", 5, 2**30, "qcow2", ("Casa",))]
        disk = SimpleNamespace(source="/p/a.qcow2", bus="virtio")
        host = SimpleNamespace(uri=uri, local=True, session=True, can_create=True, can_import=True, media=lambda: list(items),
                               pool_space=lambda: {"boxemu": 9, "lento": 9},
                               list_vms=lambda: [SimpleNamespace(name="Casa", uuid="u", active=True, config=SimpleNamespace(disks=[disk]))],
                               **{n: lambda *a, n=n: done.append((n, *a)) for n in ("add_place", "rename_place", "remove_place", "unplug", "compact")})
        engine = SimpleNamespace(uri=DOCKER, volume_sizes=lambda: {}, media=lambda: [Medium(VOLUME, DOCKER, "v", "v", "Docker", 1, used_by=("web",))])
        dialog = MediaDialog(None, [host, engine], str)
        self.addCleanup(dialog.close)
        dialog.task.connect(lambda title, work, text, _: tasks.append((work, text)))
        dialog.switch.connect(lambda *a: switched.append(a))
        idle = lambda: self.assertTrue(wait_for(lambda: not dialog.busy))

        def pick(kind, name):
            dialog.show()
            idle()
            dialog.filter.setText("")
            dialog.tabs.setCurrentIndex([t[0] for t in TABS].index(kind))
            tree = dialog.trees[kind]
            tree.clearSelection()
            next(i for i in map(tree.topLevelItem, range(tree.topLevelItemCount())) if i.text(0) == name).setSelected(True)
        form = lambda kind: next(f for f in dialog.findChildren(kind) if f.isVisible())
        pick(PLACE, "lento")
        with tempfile.TemporaryDirectory() as folder:
            dialog._add_place()
            new = form(PlaceForm)
            self.assertFalse(new.ok.isEnabled())
            for bad in ("/q", "/etc", folder + "/no"):
                new.folder.edit.setText(bad)
                self.assertFalse(new.ok.isEnabled(), bad)
            new.folder.edit.setText(folder)
            self.assertEqual((new.name.text(), new.ok.isEnabled()), (Path(folder).name, True), new.warning.text())
            new.name.setText("lento")
            self.assertFalse(new.ok.isEnabled())
            new.name.setText("mía")
            new.ok.click()
            idle()
            self.assertEqual(done.pop(), ("add_place", "mía", folder))
        pick(PLACE, "lento")
        dialog._edit_place()
        form(PlaceForm).name.setText("boxemu")
        self.assertFalse(form(PlaceForm).ok.isEnabled())
        form(PlaceForm).name.setText("grande")
        form(PlaceForm).ok.click()
        idle()
        self.assertEqual(done.pop(), ("rename_place", "lento", "grande"))
        pick(PLACE, "boxemu")
        dialog._content()
        self.assertEqual((dialog.kind(), [i.isHidden() for i in map(dialog.trees[DISK].topLevelItem, range(1))]), (DISK, [False]))
        with mock.patch.object(dialog, "_ask", return_value=False) as ask:
            pick(PLACE, "lento")
            dialog._remove_place()
            pick(DISK, "a.qcow2")
            dialog._compact()
            dialog._unplug()
            self.assertTrue(wait_for(lambda: ask.call_count == 3))
            idle()
            self.assertEqual((done, tasks), ([], []))
            ask.return_value = True
            pick(DISK, "a.qcow2")
            dialog._unplug()
            idle()
            self.assertEqual(done.pop(), ("unplug", "u", "/p/a.qcow2"))
            pick(PLACE, "lento")
            dialog._remove_place()
            idle()
            self.assertEqual(done.pop(), ("remove_place", "lento"))
            pick(DISK, "a.qcow2")
            dialog._compact()
            self.assertIn("5.0", tasks[0][1](5 * 2**30).replace(",", "."))
            self.assertIn("fstrim", tasks[0][1](0))
            with mock.patch.object(container_files, "outside", return_value="/srv/fotos"), mock.patch.object(container_files, "empty") as empty:
                pick(VOLUME, "v")
                dialog._empty()
                self.assertTrue(wait_for(lambda: empty.called))
                idle()
                self.assertIn("/srv/fotos", ask.call_args.args[2])
        pick(VOLUME, "v")
        dialog._edit_volume()
        copy = form(CopyForm)
        copy.name.setText("w")
        self.assertFalse(copy.switches())
        self.assertIn("web", copy.about.text())
        copy.switch.setChecked(True)
        self.assertNotIn("web", copy.about.text())
        copy.ok.click()
        self.assertEqual(switched, [(engine, "v", "w", 0)])

    def test_fixed_addresses(self):
        net = Network("a", "n", "mia", NAT, True, "10.1.0.0/24", "10.1.0.1", ("10.1.0.2", "10.1.0.254"))
        dialog = AddressesDialog(None, net, [Address("web", "m1", "", "10.1.0.7"), Address("db", "m2", "10.1.0.9", "10.1.0.9")])
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.ok.isEnabled())
        dialog.keep.click()
        self.assertEqual((dialog.changes(), dialog.ok.isEnabled()), ({"m1": "10.1.0.7"}, True))
        dialog.fields[0].setText("10.1.0.9")
        self.assertFalse(dialog.ok.isEnabled())
        dialog.fields[1].clear()
        self.assertEqual((dialog.changes(), dialog.ok.isEnabled()), ({"m1": "10.1.0.9", "m2": ""}, True))

    def test_disks_in_settings(self):
        cfg = new_domain("v", "linux", 1024, 1)
        cfg.add_disk("/p/sistema.qcow2", "virtio")
        cfg.add_disk("/p/datos.qcow2", "virtio")
        host = SimpleNamespace(uri="a", session=True, local=True, pool_space=lambda: {"p": 90}, media=lambda: [], list_vms=lambda: [])
        vm = SimpleNamespace(name="Casa", uuid="u", active=True, is_qemu=True, config=cfg)
        dialog = SettingsDialog(None, cfg, ["default"], (8192, 8), session=True, active=True, host=host, vm=vm)
        self.addCleanup(dialog.close)
        dialog._new_disk()
        form = dialog.findChild(DiskForm)
        self.assertTrue(wait_for(lambda: form.pool.count()))
        form.name.setText("extra")
        form.ok.click()
        self.assertEqual([(d["stem"], d["pool"], "uuid" in d) for d in dialog.new_disks], [("extra", "p", False)])
        rows = lambda: [dialog.disks.topLevelItem(i) for i in range(dialog.disks.topLevelItemCount())]
        dialog.disks.setCurrentItem(next(r for r in rows() if r.text(1) == "sistema.qcow2"))
        self.assertFalse(dialog._now(dialog._current()[1]))  # de ese arranca: solo al apagarla
        dialog.disks.setCurrentItem(next(r for r in rows() if r.text(1) == "datos.qcow2"))
        with mock.patch.object(dialog, "_now", return_value=True):
            dialog._remove()
        self.assertEqual((dialog.unplug, [d.source for d in cfg.disks if d.device == "disk"]), (["/p/datos.qcow2"], ["/p/sistema.qcow2"]))

    def test_every_media_action(self):
        """Cada acción abre lo suyo y manda el trabajo a la ventana principal."""
        host = SimpleNamespace(uri="qemu:///session", local=True, can_create=True, can_import=True, pool_space=lambda: {"p": 9, "q": 9}, media=lambda: [
            Medium(DISK, "qemu:///session", "/p/a.qcow2", "a.qcow2", "p", 1, 2**30, "qcow2"), Medium(ISO, "qemu:///session", "/p/d.iso", "d.iso", "p", 1)])
        engine = SimpleNamespace(uri=DOCKER, volume_sizes=lambda: {}, media=lambda: [
            Medium(IMAGE, DOCKER, "app:1", "app:1", "Docker", 1), Medium(VOLUME, DOCKER, "v", "v", "Docker", 1, used_by=("web",))])
        dialog, tasks = MediaDialog(None, [host, engine], str), []
        self.addCleanup(dialog.close)
        dialog.task.connect(lambda title, work, text, _: tasks.append(title))
        self.assertTrue(wait_for(lambda: not dialog.busy))

        def pick(tab):
            dialog.tabs.setCurrentIndex(tab)
            tree = dialog.trees[dialog.kind()]
            self.assertTrue(wait_for(lambda: not dialog.busy))
            tree.topLevelItem(0).setSelected(True)

        def fill(kind, name):
            self.assertTrue(wait_for(lambda: not dialog.busy and any(f.isVisible() for f in dialog.findChildren(kind))))
            form = next(f for f in dialog.findChildren(kind) if f.isVisible())
            form.name.setText(name)
            self.assertTrue(form.ok.isEnabled(), form.warning.text())
            form.ok.click()
        dialog.show()
        for tab, action in ((0, "_duplicate"), (1, "_edit_iso"), (3, "_edit_volume")):
            pick(tab)
            getattr(dialog, action)()
            fill(CopyForm, "nuevo")
            dialog.show()
        pick(2)
        self.assertTrue(dialog.buttons[IMAGE, "pull"].isEnabled() and dialog.buttons[IMAGE, "tag"].isEnabled())
        dialog._pull()
        with mock.patch.object(QFileDialog, "getSaveFileName", return_value=("/x.tar", "")), mock.patch.object(
                QFileDialog, "getOpenFileName", return_value=("/y.tar", "")):
            dialog._save_image()
            dialog._load_image()
        self.assertEqual(len(tasks), 6)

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
        with mock.patch.object(QFileDialog, "getOpenFileName", return_value=("/c/datos-2026-01-02.tar.gz", "")):
            dialog._restore()
            form = dialog.findChild(RestoreForm)
            self.assertFalse(form.ok.isEnabled())
            form._choose()
        self.assertEqual(form.name.text(), "datos")
        form.taken = {(DOCKER, "datos")}
        form._sync()
        self.assertFalse(form.ok.isEnabled())  # no se escribe encima de otro
        form.taken = set()
        form._sync()
        form.ok.click()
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
        self.assertTrue(wait_for(lambda: "dos" in editor.warning.text(), 20))  # su contenedor sigue: se avisa y se ofrece quitarlo
        self.assertTrue(wait_for(lambda: len({v.uuid for v in mine()} - old) == 1 and len(mine()) == 2, 40))
        with mock.patch.object(window, "_confirm", return_value=True), mock.patch.object(window.trash, "_save"):
            editor.clean.click()
            self.assertTrue(wait_for(lambda: len(mine()) == 1, 12), [(v.name, v.state, v.key in window.trash.items) for v in mine()])
        self.assertEqual([i["name"] if isinstance(i, dict) else i.name for i in window.trash.items.values()], [f"{name}-dos-1"])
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
        self.assertTrue(wait_for(lambda: not mine(), 40))


if __name__ == "__main__":
    unittest.main()
