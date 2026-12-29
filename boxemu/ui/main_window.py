"""Ventana principal: lista con detalle o tabla, e inicio con el resumen del equipo."""
import json
import re
import shutil
import sys
import threading
import time
from functools import partial
from pathlib import Path

from PySide6.QtCore import QByteArray, QItemSelectionModel, QProcess, QSettings, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QActionGroup, QColor, QDesktopServices, QIcon, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QFileDialog, QFrame, QHBoxLayout, QInputDialog, QLabel, QMainWindow,
                               QMenu, QMessageBox, QSplitter, QStackedWidget, QStyle,
                               QStyledItemDelegate, QTabWidget, QToolButton, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from ..backend import (CRASHED, OFF, PAUSED, RUNNING, SAVED, SESSION, STOPPING, SYSTEM, VM, Host,
                       BackendError, explain)
from ..coexist import RIVALS, Coexist
from ..containers import DOCKER, PODMAN, is_container_uri, web_url
from ..disks import FLOPPY_FILTER
from ..domxml import drive_text
from ..external import LOOSE, VBOX, available
from ..hosts import detected, open_host
from ..i18n import LANGUAGE, tr, trc, trn
from ..importer import Cancelled
from ..incus import INCUS
from ..container_config import USUAL
from ..container_files import Files
from ..system_check import own_viewer_available, picture_node
from ..groups import Groups
from ..trash import Trash, default_path
from ..usage import History, Meter
from ..proxmox_manage import host_name, read_setup
from .. import __version__, autosnap, compose, container_files, display, exporter, i18n, isos, launcher, macos, proxmox, updates, virt
from . import frame, theme
from .about import AboutDialog
from .check_dialog import CheckDialog
from .clone_dialog import CloneDialog
from .command_dialog import CommandDialog, plain
from .connections_dialog import ConnectionsDialog
from .container_dialog import ContainerDialog
from .container_settings import ContainerSettingsDialog
from .details import DetailsView
from .icons import STATE_COLORS, draw_kind, engine_icon, icon, item_icon, kind_label
from .home import HomeView, needs_attention
from .hub_dialog import HubDialog
from .import_dialog import ImportDialog
from .machine_tree import GROUP_ROLE, HOST_ROLE, VM_ROLE, MachineTree
from .media_dialog import MediaDialog
from .network_dialog import NetworkDialog
from .settings import SettingsDialog
from .snapshots import SnapshotsView
from .table_view import TableView, public_ports, show_load
from .tasks import on_ui, run_async
from .trash_dialog import TrashDialog
from .usage_view import UsageView
from .widgets import (ATTENTION, CONTAINERS, MACHINES, ON, ActionBar, Banner, Filter, FilterBar, Gauge,
                      ShortButton, TaskRow, Toast, can_draw, confirm, keys, tool)
from .incus_dialog import IncusSettingsDialog, NewIncusDialog
from .proxmox_dialog import BackupsDialog, GuestSettingsDialog, NewGuestDialog, name_edit
from .image_updates import ImageUpdatesDialog
from .files_dialog import FilesDialog
from .iso_dialog import downloads
from .log_view import LogView
from .cleanup_dialog import CleanupDialog
from .diagnosis_view import DiagnosisView, InspectionDialog
from .build_dialog import BuildDialog
from .registry_dialog import RegistryDialog
from .compose_dialog import ComposeWindow, NewProjectDialog
from .wizard import ISO_FILTER, ConnectionDialog, NewVMDialog

WINDOWS, MACOS = sys.platform == "win32", sys.platform == "darwin"
QEMU = virt.AVAILABLE or not (WINDOWS or MACOS)  # si no, aquí no se pueden crear ni importar máquinas de QEMU
HOST_LABELS = {SESSION: tr("QEMU/KVM — user"), SYSTEM: tr("QEMU/KVM — system"),
               DOCKER: "Docker", PODMAN: tr("Podman — user"), INCUS: tr("LXC — Incus"),
               VBOX: "VirtualBox", LOOSE: tr("QEMU outside BoxEmu")}
POLL_MS = 2000

PREVIEW_LINES = 20
LIST, TABLE = 0, 1


def _network_names(host) -> list[str]:
    """Las que se pueden elegir, además de la de costumbre."""
    return [n.name for n in host.network_list() if n.name not in USUAL]


def host_label(uri):
    if uri.startswith("docker+ssh://"):
        return f"Docker — {uri.partition('://')[2]}"
    if proxmox.is_proxmox(uri):
        return proxmox.label(uri)
    return HOST_LABELS.get(uri, uri.partition("?")[0])


def editable(uri) -> bool:
    """Las de programas de este equipo no tienen nada que cambiar."""
    return uri not in HOST_LABELS


SPLIT_TEXT = (tr("VirtualBox and KVM are running at the same time: the processors were shared out so that they do not "
                 "clash."))


class VMDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(200, 52 if index.data(VM_ROLE) else 28)

    def paint(self, painter: QPainter, option, index):
        vm: VM | None = index.data(VM_ROLE)
        if vm is None:
            return super().paint(painter, option, index)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        selected = option.state & QStyle.State_Selected
        palette = option.palette
        if selected or option.state & QStyle.State_MouseOver:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(theme.color("soft" if selected else "hover")))
            painter.drawRoundedRect(option.rect.adjusted(1, 1, -3, -1), 7, 7)
        r = option.rect.adjusted(6, 6, -6, -6)
        index.data(Qt.DecorationRole).paint(painter, r.x(), r.y(), 40, 40)
        text = r.adjusted(50, 0, 0, 0)
        painter.setPen(palette.text().color())
        font = painter.font()
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(text, Qt.AlignTop, painter.fontMetrics().elidedText(
            vm.name, Qt.ElideRight, text.width()))
        font.setBold(False)
        painter.setFont(font)
        limit = draw_kind(painter, vm.kind, text.right(), text.bottom()) - text.x() - 22
        painter.setPen(QColor(theme.color("dim")))
        painter.drawText(text.adjusted(16, 0, 0, 0), Qt.AlignBottom,
                         painter.fontMetrics().elidedText(vm.text, Qt.ElideRight, limit))
        state = QColor(STATE_COLORS[vm.state])
        painter.setPen(QPen(state, 2))
        painter.setBrush(Qt.NoBrush if vm.state in (OFF, SAVED) else state)
        painter.drawEllipse(text.x() + 1, text.bottom() - 12, 8, 8)
        painter.restore()


class MainWindow(QMainWindow):
    def __init__(self, uris=None):
        super().__init__(windowTitle=tr("BoxEmu — Virtual machine manager"))
        self.resize(1180, 740)
        self.settings = QSettings("boxemu", "boxemu")
        theme.setup(self.settings.value("theme", theme.SYSTEM))
        self._persist = uris is None
        self._arguments = [a for uri in uris or () for a in ("-c", uri)]
        saved = self.settings.value("connections") or ([SESSION, SYSTEM] if QEMU else [])
        self.names = self._saved_names() if self._persist else {}  # {conexión: cómo la llamó la persona}
        self.hosts: dict[str, Host] = {}
        self.groups: dict[str, QTreeWidgetItem] = {}
        self.items: dict[tuple, QTreeWidgetItem] = {}
        self.folders: dict[tuple, QTreeWidgetItem] = {}  # grupos: (ámbito, nombre)
        self._shown: dict[str, list] = {}  # lo último consultado, sin la papelera
        self._layout = None  # orden mostrado
        self._polling, self._busy = set(), set()
        self._shot_busy = self._log_busy = False
        self._snap_token = None
        self._ticks, self._guarding, self._clash_told = 0, False, []
        self._install_told = set()
        self._installing = set()  # instalaciones desatendidas que se han visto en marcha
        self.coexist = Coexist()
        self.coexist.reserve = self.settings.value("reserve_cpus", True, bool)
        self.history = History()
        self.meter, self.loads, self._measuring, self._equipment = Meter(), {}, set(), None

        self.trash = Trash(default_path() if self._persist else None)
        self.sets = Groups(default_path().with_name("groups.json") if self._persist else None)
        self._diagnosis_token = None
        self.projects = compose.Projects(default_path().with_name("compose.json") if self._persist else None)
        self.plans = autosnap.Plans(default_path().with_name("autosnap.json") if self._persist else None)
        self._snapping, self._snap_after = False, {}  # una automática a la vez; tras un fallo se espera
        self._found: dict[str, list] = {}  # lo último consultado, con lo que está en la papelera
        self._tasks, self._closing, self._want = {}, False, None
        self.connections, self._states = None, {}  # la ventana abierta; {conexión: máquinas, por qué no responde o None}
        self._last = None  # máquina elegida la última vez, hasta que aparezca
        self._updated = ""  # versión recién instalada, a falta de reiniciar

        self._build_actions()
        self._build_ui()
        if uris is None:
            uris = [saved] if isinstance(saved, str) else saved
        for uri in uris:
            self._add_host(uri)
        if self._persist:
            self._offer_engines()
            self.set_view(self.settings.value("view", LIST, int))
            self._recall()
        self._sync()
        self.timer = QTimer(self, interval=POLL_MS)
        self.timer.timeout.connect(lambda: self.refresh(False))
        self.timer.start()
        self.refresh()
        if self._persist:
            self.update_timer = QTimer(self, interval=3600_000)
            self.update_timer.timeout.connect(self._watch_updates)
            self.update_timer.start()
            QTimer.singleShot(4000, self, self._watch_updates)
            if updates.installed():
                QTimer.singleShot(10000, self, updates.tidy)

    # --- Construcción ----------------------------------------------------------
    def _action(self, key, text, slot, icon_name=None, shortcut=None):
        action = QAction(icon(icon_name) if icon_name else QIcon(), text, self)
        # Si no, macOS se lleva «Configuración» de la máquina al menú del programa, como si fueran sus preferencias
        action.setMenuRole({"quit": QAction.QuitRole, "about": QAction.AboutRole}.get(key, QAction.NoRole))
        action.triggered.connect(lambda _=False: slot())
        if shortcut:
            action.setShortcut(shortcut)
        self.actions_[key] = action
        return action

    def _build_actions(self):
        self.actions_: dict[str, QAction] = {}
        a = self._action
        a("new", tr("New"), self.new_item, "new", "Ctrl+N")
        a("new_container", tr("New container…"), self.new_container, "new", "Ctrl+Shift+N")
        a("new_incus", tr("New LXC container…"), self.new_incus, "new")
        a("new_proxmox", tr("New in Proxmox…"), self.new_proxmox, "new")
        a("backups", tr("Backups…"), self.show_backups, "export")
        a("new_project", tr("New Compose project…"), self.new_project, "new")
        a("media_manager", tr("Disks and images…"), self.manage_media, "storage", "Ctrl+D")
        a("commands", tr("Search for an action…"), self.search_command, "preview", "Ctrl+K")
        a("networks", tr("Networks…"), self.manage_networks, "network", "Ctrl+Shift+R")
        a("image_updates", tr("Update container images…"), self.update_images, "restore")
        a("cleanup", tr("Free up container space…"), self.free_space, "discard")
        a("build", tr("Build an image…"), self.build_image, "settings")
        a("registries", tr("Private registries…"), self.manage_registries, "settings")
        a("hub", tr("Search Docker Hub…"), self.search_hub, "show")
        a("import", tr("Import machine…"), self.import_vm, "storage", "Ctrl+I")
        a("settings", tr("Settings"), self.edit_vm, "settings", "Ctrl+S")
        a("clone", tr("Clone…"), self.clone_vm, "clone", "Ctrl+O")
        a("export", tr("Export…"), self.export_vm, "export")
        a("delete", tr("Move to trash"), self.delete_vm, "delete", "Del")
        a("trash", tr("Trash…"), self.show_trash, "delete")
        a("start", tr("Start"), self.start_vm, "start")
        a("headless", tr("Start without display"), partial(self.start_vm, False), "start")
        a("show", tr("View display"), self.open_console, "show")
        a("browse", tr("Open in browser"), self.open_web, "show")
        a("files", tr("Files…"), self.browse_files, "shares")
        a("pause", tr("Pause"), lambda: self._simple(tr("Pause"), "pause"), "pause", "Ctrl+P")
        a("reset", tr("Restart"), self.reset_vm, "restore", "Ctrl+T")
        a("save", tr("Save state"), self.save_state, "storage")
        a("shutdown", tr("Shut down"), self.shut_down_vm, "stop", "Ctrl+Shift+H" if MACOS else "Ctrl+H")  # ⌘H oculta el programa
        a("poweroff", tr("Force shutdown"), self.power_off_vm, "delete", "Ctrl+F")
        a("discard", tr("Discard saved state"), self.discard_state, "discard", "Ctrl+J")
        a("media", tr("Change optical disc…"), self.change_media, "cd")
        a("new_group", tr("New group…"), lambda: self.new_group(), "shares", "Ctrl+G")
        a("group", tr("Move to a group…"), self.move_to_group, "shares")
        a("ungroup", tr("Remove from group"), self.leave_group)
        a("connect", tr("Add connection…"), self.add_connection, "add")
        a("disconnect", tr("Remove connection"), self.remove_connection)
        a("edit_connection", tr("Edit connection…"), self.edit_connection)
        a("rename_connection", tr("Rename connection…"), self.rename_connection)
        a("connections", tr("Connections…"), self.show_connections, "network")
        a("quit", tr("Quit"), self.close, None, "Ctrl+Q")
        a("check", tr("Check computer…"), self.show_check, "system")
        a("updates", tr("Check for new versions…"), self.check_updates)
        a("about", tr("About BoxEmu"), self.about)
        a("launcher", "", self.switch_launcher)

        def menu(title, keys):
            m = self.menuBar().addMenu(title)
            for key in keys:
                m.addSeparator() if key is None else m.addAction(self.actions_[key])
            return m
        menu(tr("&File"), ["commands", None, "import", "media_manager", "networks", "trash", None, "connections", "connect",
                           "edit_connection", "rename_connection", "disconnect", None, "quit"])
        self.vm_menu = menu(tr("&Machine"), [
            "new", "new_container", "new_project", "new_incus", "new_proxmox", "settings", "clone", "export", "backups", "delete", None, "new_group", "group", "ungroup", None, "start", "headless",
            "show", "browse", "files", None,
            "pause", "reset", "media", None, "save", "shutdown", "poweroff", "discard"])
        menu(tr("&Containers"), ["new_container", "new_project", "new_incus", None, "hub", "build", "registries", None, "image_updates", "cleanup"])
        self._build_view_menu()
        self.help_menu = menu(tr("&Help"), ["check", *(["launcher"] if launcher.available() else []), None, "updates",
                                            None, "about"])
        self.auto_updates = QAction(tr("Tell me when there is a new version"), self, checkable=True)
        self.auto_updates.setChecked(self.settings.value("updates") == "on")
        self.auto_updates.toggled.connect(self.set_updates)
        self.help_menu.insertAction(self.help_menu.actions()[-2], self.auto_updates)
        self._show_launcher()

    def _build_view_menu(self):
        menu = self.menuBar().addMenu(tr("&View"))

        def choices(entries, current, chosen):
            group, made = QActionGroup(self), {}
            for value, text, shortcut in entries:
                action = QAction(text, self, checkable=True, checked=value == current)
                if shortcut:
                    action.setShortcut(shortcut)
                action.triggered.connect(lambda _=False, v=value: chosen(v))
                group.addAction(action)
                menu.addAction(action)
                made[value] = action
            return made
        self.view_actions = choices(((LIST, tr("List and details"), "Ctrl+1"), (TABLE, tr("Table"), "Ctrl+2")), LIST,
                                    self.set_view)
        menu.addSeparator()
        choices(((theme.SYSTEM, tr("System theme"), None), (theme.LIGHT, tr("Light theme"), None),
                 (theme.DARK, tr("Dark theme"), None)), self.settings.value("theme", theme.SYSTEM), self.set_theme)
        menu.addSeparator()
        menu.addMenu(self._language_menu())
        self.integrated = QAction(tr("Integrated title bar"), self, checkable=True)
        self.integrated.toggled.connect(self.set_integrated)
        menu.addAction(self.integrated)
        self.new_viewer = QAction(tr("Use the new viewer (testing)"), self, checkable=True)
        self.new_viewer.setChecked(self.settings.value("new_viewer", False, bool))
        self.new_viewer.setToolTip(tr("It applies to the windows you open from now on"))
        self.new_viewer.toggled.connect(lambda on: self.settings.setValue("new_viewer", on))
        menu.addAction(self.new_viewer)
        self.reserve = QAction(tr("Reserve processors for KVM"), self, checkable=True,
                               visible=VBOX in available())
        self.reserve.setToolTip(tr("VirtualBox machines start with half of the processors, so that KVM ones can be "
                                   "started later without clashing"))
        self.reserve.setChecked(self.coexist.reserve)
        self.reserve.toggled.connect(self.set_reserve)
        menu.addAction(self.reserve)
        menu.setToolTipsVisible(True)

    def _language_menu(self):
        # «Language» siempre a la vista, para encontrarlo aunque no se entienda el idioma actual.
        menu = QMenu(tr("Language") if LANGUAGE == "en" else tr("Language") + " (Language)", self)
        group = QActionGroup(self)
        for code, text in ((i18n.SYSTEM, tr("System language")), *i18n.NAMES.items()):
            action = QAction(text, group, checkable=True, checked=code == i18n.chosen())
            if not can_draw(text):  # se verían cuadros
                action.setText(tr("{language}: install a font for it, such as {package}",
                                  language=i18n.ENGLISH_NAMES.get(code, code), package="Noto Sans CJK"))
                action.setEnabled(False)
            action.triggered.connect(lambda _, c=code: self.set_language(c))
            menu.addAction(action)
        return menu

    def set_language(self, code):
        try:
            i18n.choose(code)
        except OSError as exc:
            return self.banner.tell(tr("The language could not be changed"), str(exc))
        self.toast.tell(tr("The language will change when you restart BoxEmu."), tr("Restart BoxEmu"), self.restart)

    def restart(self):
        """Solo esta ventana: las máquinas y sus visores siguen abiertos."""
        setup = self._updated and updates.installed()
        if setup and not updates.ready():
            version, self._updated = self._updated, ""
            return self._tell_version(version)  # hay que descargarla otra vez
        if self.close():
            if setup:
                return updates.open_installer()
            program, *args = launcher.command("", *self._arguments, detached=True)
            QProcess.startDetached(program, args, str(launcher.ROOT))

    def _show_launcher(self):
        self.actions_["launcher"].setText(tr("Remove from the applications menu") if launcher.installed() else
                                          tr("Add to the applications menu"))

    def switch_launcher(self):
        try:
            if launcher.installed():
                launcher.remove()
                text = tr("BoxEmu is no longer in the applications menu.")
            else:
                launcher.install()
                text = tr("BoxEmu is now in the applications menu.")
        except OSError as exc:
            return self.banner.tell(tr("The applications menu could not be changed"), str(exc))
        self._show_launcher()
        self.toast.tell(text)

    def set_theme(self, mode):
        self.settings.setValue("theme", mode)
        theme.setup(mode)

    def set_integrated(self, on):
        self.frame.set_on(on)
        if self._persist:
            frame.remember(on)

    def set_reserve(self, on):
        self.coexist.reserve = on
        if self._persist:
            self.settings.setValue("reserve_cpus", on)

    # --- Versiones nuevas ------------------------------------------------------
    def set_updates(self, on):
        self.settings.setValue("updates", "on" if on else "off")
        if on:
            self.settings.remove("updates_checked")
            self._watch_updates()

    def _watch_updates(self):
        """Sin un «sí» no se consulta nada. Si ya hay un aviso a la vista, se deja para la próxima vez."""
        if self.banner.isVisible():
            return
        if self.settings.value("updates") is None:
            return self.banner.tell(
                tr("Do you want BoxEmu to tell you when there is a new version?"),
                tr("It would ask GitHub once a day, without sending anything about you or your machines. You can change "
                   "it in the Help menu."),
                (tr("Yes, tell me"), partial(self.auto_updates.setChecked, True)),
                (tr("No"), partial(self.set_updates, False)))
        if self.auto_updates.isChecked() and updates.is_due(self.settings.value("updates_checked", 0.0, float), time.time()):
            run_async(updates.latest, self._automatic_version, lambda exc: None)  # sin Internet: se repite en una hora

    def _automatic_version(self, version):
        if not self.auto_updates.isChecked() or self.banner.isVisible():
            return
        self.settings.setValue("updates_checked", time.time())
        if updates.is_newer(version, __version__) and version != self.settings.value("updates_skip"):
            self._tell_version(version)

    def _tell_version(self, version):
        if version == self._updated:  # ya está en su sitio: solo falta reiniciar
            return self._tell_updated()
        install = ((tr("Update now"), partial(self._update, version)),) if updates.can_install() else ()
        self.banner.tell(tr("BoxEmu {version} is available; you have {current}", version=version, current=__version__),
                         updates.how_to(version), *install,
                         (tr("See what is new"), lambda: QDesktopServices.openUrl(QUrl(updates.page(version)))),
                         (tr("Skip this version"), lambda: self.settings.setValue("updates_skip", version)))

    def _update(self, version):
        def done(_):
            self._updated = version
            self._tell_updated()
        self._run_task(tr("Downloading BoxEmu {version}", version=version),
                       lambda *report: updates.install(version, *report), done)

    def _tell_updated(self):
        if updates.installed():  # descargada; los archivos en uso no se pueden reemplazar
            return self.banner.tell(tr("BoxEmu {version} is ready", version=self._updated),
                                    tr("BoxEmu will close to install it and open again, which takes a few seconds. The displays "
                                       "you have open will close too; your machines stay on."),
                                    (tr("Close and install"), self.restart))
        self.banner.tell(tr("BoxEmu {version} is ready", version=self._updated),
                         tr("Restart BoxEmu to use it. Your machines and their windows stay open."),
                         (tr("Restart BoxEmu"), self.restart))

    def check_updates(self):
        """La pide la persona: se consulta aunque el aviso automático esté apagado."""
        def show(version):
            if updates.is_newer(version, __version__):
                self._tell_version(version)
            else:
                self.toast.tell(tr("You have the latest version: {version}", version=__version__))
        self._run(tr("Check for new versions"), updates.latest, on_done=show)

    def set_view(self, view):
        view = TABLE if view == TABLE else LIST
        if view == TABLE and self.pages.currentIndex() == LIST:
            self.table.check(v.key for v in self._several())  # lo elegido en la lista sigue elegido
        self.pages.setCurrentIndex(view)
        self.view_actions[view].setChecked(True)
        self.view_buttons[view].setChecked(True)
        if self._persist:
            self.settings.setValue("view", view)
        self._sync()

    def _remember(self):
        self.settings.setValue("geometry", self.saveGeometry())
        now, vm = self.filters[LIST].value(), self.current_vm()
        self.settings.setValue("filter", json.dumps([now.chip, sorted(now.states), sorted(now.kinds)]))
        if vm:
            self.settings.setValue("machine", json.dumps(vm.key))
        elif not self._last:  # si su conexión no llegó a contestar, se intentará la próxima vez
            self.settings.remove("machine")

    def _recall(self):
        """El filtro y la máquina de la última vez. El texto buscado no: escondería máquinas sin que se note por qué."""
        self.restoreGeometry(self.settings.value("geometry") or QByteArray())
        try:
            chip, states, kinds = json.loads(self.settings.value("filter") or "")
            if chip in self.filters[LIST].chips:
                self._filter(Filter("", chip, frozenset(states), frozenset(kinds)))
        except (ValueError, TypeError):
            pass
        try:
            uri, uuid = json.loads(self.settings.value("machine") or "")
            self._last = uri, uuid
        except (ValueError, TypeError):
            pass

    def closeEvent(self, event):
        if self._tasks:  # cerrar ahora dejaría archivos a medias
            event.ignore()
            if not self._closing and self._confirm(tr("Quit"), tr("There is work in progress. Cancel it, or wait for what cannot be cancelled, and quit?")):
                self._closing = True
                for row, stop in list(self._tasks.values()):
                    stop.set()
                    row.stopping() if row.can_cancel else None
            return
        if self._persist:
            self._remember()
        if not self.coexist.active:  # si hay de los dos tipos encendidas, siguen separadas
            for host in self.hosts.values():
                if hasattr(host, "hold_service"):
                    host.hold_service(release=True)
        super().closeEvent(event)

    def _build_top(self):
        top = QFrame(objectName="topBar")
        row = QHBoxLayout(top)
        row.setContentsMargins(12, 8, 12, 8)
        new = tool(tr("New"), slot=lambda: self.new_item(), primary=True, tip=keys("Ctrl+N"))
        kinds = QMenu(self)
        if QEMU:
            kinds.addAction(tr("Virtual machine…"), lambda: self.new_vm())
        self.actions_["import"].setVisible(QEMU)
        for key in ("new_container", "new_project", "new_incus", "new_proxmox", "import", "new_group"):
            kinds.addAction(self.actions_[key])
        new.setMenu(kinds)
        new.setPopupMode(QToolButton.MenuButtonPopup)
        for button in (new, tool(tr("Networks"), slot=self.manage_networks), tool(tr("Disks and images"),
                                                                                  slot=self.manage_media)):
            row.addWidget(button)
        row.addStretch()
        self.view_buttons = {}
        for view, text in ((LIST, tr("List")), (TABLE, tr("Table"))):
            button = tool(text, slot=lambda v=view: self.set_view(v), tip=keys(f"Ctrl+{view + 1}"))
            button.setCheckable(True)
            button.setAutoExclusive(True)
            row.addWidget(button)
            self.view_buttons[view] = button
        self.view_buttons[LIST].setChecked(True)
        row.addSpacing(10)
        search, short = tr("Search actions  Ctrl+K"), keys("Ctrl+K")
        if MACOS:
            search = search.rpartition(" ")[0] + " " + short
        row.addWidget(ShortButton(search, short, self.search_command))
        self.top_bar, self.top_row = top, row
        return top

    def _build_ui(self):
        self.tree = MachineTree(self.sets)
        self.tree.setItemDelegate(VMDelegate(self.tree))
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(
            self._tree_menu)
        home = QTreeWidgetItem([tr("Home")])
        home.setIcon(0, icon("home"))
        self.tree.addTopLevelItem(home)
        self.tree.select(home)
        self.tree.itemDoubleClicked.connect(self._double_click)

        self.details = DetailsView()
        self.details.edit_requested.connect(self.edit_vm)
        self.snaps = SnapshotsView()
        self.snaps.take.connect(self.take_snapshot)
        self.snaps.restore.connect(
            lambda vm, name: self._long(tr("Restoring “{name}”", name=vm.name), vm, "restore_snapshot", name))
        self.snaps.delete.connect(lambda vm, name: self._simple(tr("Delete"), "delete_snapshot", name, vm=vm))
        self.snaps.automatic.connect(self.set_automatic)
        self.log = LogView()
        self.tabs = QTabWidget(documentMode=True, objectName="tabs")
        self.tabs.addTab(self.details, icon("notes"), tr("Details"))
        self.usage = UsageView()
        self.tabs.addTab(self.usage, icon("usage"), tr("Usage"))
        self.tabs.addTab(self.snaps, icon("snapshot"), tr("Snapshots"))
        self.tabs.addTab(self.log, icon("general"), tr("Log"))
        self.log.times_changed.connect(lambda: self._load_tab(True))
        self.diagnosis = DiagnosisView()
        self.tabs.addTab(self.diagnosis, icon("tip"), tr("Diagnosis"))
        self.diagnosis.refresh_requested.connect(lambda: self._load_tab(True))
        self.diagnosis.inspection_requested.connect(self._inspect_container)
        self.tabs.tabBar().setDrawBase(False)
        self.tabs.currentChanged.connect(lambda *_: self._load_tab(force=True))

        self.head_icon, self.head_name = QLabel(), QLabel(objectName="title", textFormat=Qt.PlainText)
        self.head_state = QLabel(objectName="dim", textFormat=Qt.PlainText)
        self.action_bar = ActionBar(self.actions_)
        self.stop_button = self.action_bar.buttons["stop"]
        self.cpu, self.memory = Gauge(tr("Processor")), Gauge(tr("Memory"))
        names, head, gauges = QVBoxLayout(), QHBoxLayout(), QHBoxLayout()
        names.setSpacing(0)
        names.addWidget(self.head_name)
        names.addWidget(self.head_state)
        head.setSpacing(12)
        head.addWidget(self.head_icon)
        head.addLayout(names, 1)
        gauges.setSpacing(26)
        gauges.addWidget(self.cpu)
        gauges.addWidget(self.memory)
        self.detail = QWidget()
        layout = QVBoxLayout(self.detail)
        layout.setContentsMargins(20, 16, 14, 0)
        layout.setSpacing(12)
        layout.addLayout(head)
        layout.addWidget(self.action_bar)
        layout.addLayout(gauges)
        layout.addWidget(self.tabs, 1)

        a = self.actions_
        self.welcome = HomeView([tile for tile, shown in (
            ((tr("Create a virtual machine"), tr("Choose an ISO and the rest is suggested."), a["new"].icon(),
              lambda: self.new_vm()), QEMU),
            ((tr("Create a container"), tr("From a Docker or Podman image."), a["new_container"].icon(),
              a["new_container"].trigger), True),
            ((tr("Import from VirtualBox or VMware"), tr("Copies a machine you already have."), a["import"].icon(),
              a["import"].trigger), QEMU),
            ((tr("Add a connection"), "Proxmox VE, Docker, Podman, VirtualBox" if WINDOWS or MACOS else
              tr("Another computer, Podman, LXC, Xen or bhyve."), a["connect"].icon(),
              a["connect"].trigger), True)) if shown])
        self.welcome.chosen.connect(self.go_to)
        self.place = self._build_place()
        self.right = QStackedWidget()
        for page in (self.welcome, self.place, self.detail):
            self.right.addWidget(page)

        self.filters = [FilterBar(True), FilterBar(False)]
        for bar in self.filters:
            bar.changed.connect(self._filter)
        side = QFrame(objectName="side")
        column = QVBoxLayout(side)
        column.setContentsMargins(10, 10, 6, 6)
        column.addWidget(self.filters[LIST])
        self.no_match = QLabel(tr("Nothing matches the search."), objectName="dim")
        self.no_match.hide()
        column.addWidget(self.no_match)
        column.addWidget(self.tree)
        self.trash_button = tool(slot=self.show_trash)
        self.trash_button.hide()  # sin conexiones nadie la actualizaría
        column.addWidget(self.trash_button)
        split = QSplitter()
        split.addWidget(side)
        split.addWidget(self.right)
        split.setSizes([330, 850])
        split.setStretchFactor(1, 1)
        split.setCollapsible(0, False)

        self.table = TableView(self.actions_, self.sets)
        for tree in (self.tree, self.table.tree):
            tree.moved.connect(self._drop)
            tree.joined.connect(self.new_group)
            tree.refused.connect(lambda why: self.toast.tell(why))
        self.table.chosen.connect(lambda key: self.tree.select(self.items[key]))
        self.table.opened.connect(lambda: self._double_click(self.tree.only(), 0))
        self.table.menu_requested.connect(self._context_menu)
        self.table.bulk.connect(lambda what: self._bulk(what, self._checked()))
        table = QWidget()
        column = QVBoxLayout(table)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        filters = QHBoxLayout()
        filters.setContentsMargins(12, 8, 12, 8)
        filters.addWidget(self.filters[TABLE])
        column.addLayout(filters)
        column.addWidget(self.table)

        self.pages = QStackedWidget()
        self.pages.addWidget(split)
        self.pages.addWidget(table)
        self.banner = Banner()
        center = QWidget()
        column = QVBoxLayout(center)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        for widget in (self._build_top(), self.banner):
            column.addWidget(widget)
        column.addWidget(self.pages, 1)
        self.task_box = QVBoxLayout()
        column.addLayout(self.task_box)
        self.setCentralWidget(center)
        self.toast = Toast(self.pages)
        self.tree.itemSelectionChanged.connect(self._sync)
        self.statusBar()
        self.frame = frame.Frame(self, self.top_bar, self.top_row, 4, "BoxEmu")
        self.integrated.setChecked(self._persist and frame.wanted())

    def _build_place(self):
        """Página de un grupo o de una conexión."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(14)
        self.home_title = QLabel(objectName="title", textFormat=Qt.PlainText)
        self.home_text = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.place_rows, self._place_entries = QVBoxLayout(), None
        layout.addWidget(self.home_title)
        layout.addWidget(self.home_text)
        layout.addLayout(self.place_rows)
        layout.addStretch()
        return page

    def _show_place(self, title, text, entries):
        self.right.setCurrentWidget(self.place)
        self.home_title.setText(title)
        self.home_text.setText(text)
        texts = [title] + [e[0] for e in entries]
        if texts == self._place_entries:
            return
        self._place_entries = texts
        while row := self.place_rows.takeAt(0):
            while item := row.takeAt(0):
                if item.widget():
                    item.widget().deleteLater()
        row = None
        for n, (label, slot) in enumerate(entries):
            if label is None or not row:  # un separador del menú empieza otra fila
                row = QHBoxLayout()
                self.place_rows.addLayout(row)
            if label:
                row.addWidget(tool(label, slot=slot, primary=n == 0))
        for i in range(self.place_rows.count()):
            self.place_rows.itemAt(i).addStretch()

    # --- Búsqueda -------------------------------------------------------------------
    def _matches(self, vm) -> bool:
        text, chip, states, kinds = self.filters[LIST].value()
        if chip == ON and not vm.active or chip == MACHINES and vm.is_container \
                or chip == CONTAINERS and not vm.is_container or kinds and vm.kind not in kinds:
            return False
        state = {STOPPING: RUNNING, CRASHED: OFF}.get(vm.state, vm.state)
        if states and state not in states and not (ATTENTION in states and needs_attention(vm)):
            return False
        where = plain(" ".join((vm.name, kind_label(vm.kind)[0], self.sets.of(vm)[1], vm.text, public_ports(vm),
                                getattr(vm, "image", ""))))
        return all(word in where for word in plain(text).split())

    def _filter(self, wanted):
        for bar in self.filters:
            bar.set_value(wanted)
        self._apply_filter()
        self._update_table()
        self._sync()  # lo que se oculta deja de estar elegido

    def _apply_filter(self):
        filtering, found = self.filters[LIST].value() != Filter(), False
        self.tree.topLevelItem(0).setHidden(filtering)
        for (scope, _), folder in self.folders.items():
            if not scope:
                shown = False
                for leaf in (folder.child(n) for n in range(folder.childCount())):
                    vm = leaf.data(0, VM_ROLE)
                    ok = bool(vm) and self._matches(vm)
                    leaf.setHidden(not ok)
                    shown |= ok
                folder.setHidden(filtering and not shown)
                found |= shown
        for uri, root in self.groups.items():
            any_here = False
            for n in range(root.childCount()):
                child = root.child(n)
                leaves = [child] if child.data(0, VM_ROLE) else [child.child(i) for i in range(child.childCount())]
                shown = False
                for leaf in leaves:
                    vm = leaf.data(0, VM_ROLE)
                    ok = bool(vm) and self._matches(vm)
                    leaf.setHidden(not ok)
                    shown |= ok
                child.setHidden(not shown)
                any_here |= shown
            empty = not root.childCount() and getattr(self.hosts[uri], "hide_empty", False)
            root.setHidden(not any_here if filtering else empty)
            found |= any_here
        self.no_match.setVisible(filtering and not found)

    def _update_table(self):
        self.table.update_rows({v.key: v for v in self._vms()}, self.loads, self._matches)

    def go_to(self, key):
        """Selecciona una máquina aunque el filtro la oculte."""
        if key not in self.items:
            return
        if self.items[key].isHidden():
            self._filter(Filter())
        self.tree.select(self.items[key])

    def search_command(self):
        """Todo lo que se puede hacer ahora, con su nombre."""
        commands = []
        for key in ("new_container", "new_project", "new_incus", "new_proxmox", "new_group", "import", "media_manager", "networks", "hub", "image_updates", "cleanup", "build", "registries", "trash", "connections", "connect", "check", "quit"):
            action = self.actions_[key]
            if action.isVisible():
                commands.append((action.text().rstrip("…"), action.icon(), action.trigger))
        if QEMU:
            commands.insert(0, (tr("New virtual machine"), self.actions_["new"].icon(), lambda: self.new_vm()))
        commands += [(tr("View as list"), icon("notes"), lambda: self.set_view(LIST)),
                     (tr("View as table"), icon("general"), lambda: self.set_view(TABLE)),
                     (tr("Use light theme"), icon("display"), lambda: self.set_theme(theme.LIGHT)),
                     (tr("Use dark theme"), icon("display"), lambda: self.set_theme(theme.DARK))]

        def on(key, action):
            self.go_to(key)
            current = self.current_vm()
            if current and current.key == key and self.actions_[action].isEnabled():
                self.actions_[action].trigger()
        for vm in self._vms():
            allowed = self._allowed(vm)
            for action, text in (("start", tr("Resume") if vm.state == PAUSED else tr("Start")),
                                 ("show", tr("Open terminal of") if vm.is_container else tr("View display of")),
                                 ("browse", tr("Open in browser")), ("pause", tr("Pause")), ("shutdown",
                                                                                             tr("Shut down")),
                                 ("reset", tr("Restart")), ("settings", tr("Configure"))):
                if allowed[action]:
                    commands.append((f"{text} {vm.name}", item_icon(vm), partial(on, vm.key, action)))
            commands.append((tr("Go to {name}", name=vm.name), item_icon(vm), partial(self.go_to, vm.key)))
        CommandDialog(self, commands).open()

    def open_web(self):
        QDesktopServices.openUrl(QUrl(web_url(self.current_vm())))

    # --- Conexiones y sondeo -----------------------------------------------------
    def _saved_names(self) -> dict:
        try:
            return {str(uri): str(name) for uri, name in json.loads(self.settings.value("connection_names") or "{}").items()}
        except (ValueError, TypeError, AttributeError):
            return {}  # dañado: se ven con su nombre de siempre

    def label(self, uri) -> str:
        return self.names.get(uri) or host_label(uri)

    def _add_host(self, uri):
        if uri in self.hosts:
            return
        self.hosts[uri] = open_host(uri)
        self.hosts[uri].picture_node = picture_node
        self.hosts[uri].plans = self.plans
        group = self.groups[uri] = QTreeWidgetItem([self.label(uri)])
        group.setIcon(0, engine_icon(uri))
        group.setData(0, HOST_ROLE, uri)
        group.setToolTip(0, uri)
        self.tree.addTopLevelItem(group)
        group.setExpanded(True)

    def _offer_engines(self):
        """Añade lo que se detecta por primera vez en el equipo; si se quita, no vuelve."""
        offered = self.settings.value("engines") or []
        offered = [offered] if isinstance(offered, str) else list(offered)
        new = [uri for uri in detected() if uri not in offered]
        for uri in new:
            self._add_host(uri)
        if new:
            self.settings.setValue("engines", offered + new)
            self._save_hosts()

    def _save_hosts(self):
        if self._persist:
            self.settings.setValue("connections", list(self.hosts))
            self.settings.setValue("connection_names", json.dumps(self.names, ensure_ascii=False))

    def show_connections(self):
        """Todas, con su estado al día mientras esté abierta."""
        self.connections = dialog = ConnectionsDialog(self, self.label, editable)

        def added():
            self.add_connection(dialog)

        def check(uri):
            self._states[uri] = None
            self.refresh()
            self._show_states()
        dialog.add.connect(added)
        dialog.edit.connect(lambda uri: self.edit_connection(uri, dialog))
        dialog.check.connect(check)
        dialog.remove.connect(lambda uri: self.remove_connection(uri, dialog))
        dialog.rename.connect(lambda uri: self.rename_connection(uri, dialog))
        dialog.move_by.connect(self.move_connection)
        dialog.finished.connect(lambda _: setattr(self, "connections", None))
        item = self.tree.only()
        self._show_states(item.data(0, HOST_ROLE) if item else "")
        dialog.open()

    def _show_states(self, select=""):
        if self.connections:
            self.connections.show_states({uri: self._states.get(uri) for uri in self.hosts}, select or "")

    def add_connection(self, parent=None):
        dialog = ConnectionDialog(parent or self, self.hosts)
        if dialog.exec():
            uri = dialog.uri.text().strip()
            self._add_host(uri)
            self._save_hosts()
            self.refresh()
            self._show_states(uri)
            if dialog.warning:
                self.banner.tell(tr("The connection was added, with a warning"), dialog.warning)

    def _chosen_connection(self) -> str:
        item = self.tree.only()
        return item and item.data(0, HOST_ROLE) or ""

    def edit_connection(self, uri="", parent=None):
        uri = uri or self._chosen_connection()
        if uri not in self.hosts or not editable(uri):
            return
        if any(key[0] == uri for key in self._busy):
            return QMessageBox.information(parent or self, tr("Edit connection"), tr("One of its machines is busy. Try again when it finishes."))
        dialog = ConnectionDialog(parent or self, self.hosts, uri)
        if dialog.exec() and uri in self.hosts:
            self._change_host(uri, dialog.uri.text().strip(), dialog.vms)
            if dialog.warning:
                self.banner.tell(tr("The connection was changed, with a warning"), dialog.warning)

    def rename_connection(self, uri="", parent=None):
        uri = uri or self._chosen_connection()
        if uri not in self.hosts:
            return
        title = tr("Rename connection")
        name, ok = QInputDialog.getText(parent or self, title, tr("Name (empty to use “{name}”):", name=host_label(uri)), text=self.label(uri))
        name = name.strip()
        if not ok or uri not in self.hosts:
            return
        if name.casefold() in {self.label(u).casefold() for u in self.hosts if u != uri}:
            return QMessageBox.information(parent or self, title, tr("There is already another with that name."))
        if name and name != host_label(uri):
            self.names[uri] = name
        else:
            self.names.pop(uri, None)
        self._save_hosts()
        self._show_name(uri)
        self._sync()
        self._show_states(uri)

    def _show_name(self, uri):
        text = self.label(uri)
        self.groups[uri].setText(0, tr("{uri} (disconnected)", uri=text) if isinstance(self._states.get(uri), str) else text)

    def move_connection(self, uri, step):
        """La sube (-1) o la baja (1) un lugar."""
        order = list(self.hosts)
        at = order.index(uri) if uri in order else -1
        if at < 0 or not 0 <= at + step < len(order):
            return
        order.insert(at + step, order.pop(at))
        self._reorder(order)
        self._save_hosts()
        self._show_states(uri)

    def _reorder(self, order):
        """Pone las conexiones en ese orden, con lo desplegado y lo elegido como estaba."""
        hosts = dict(self.hosts)
        self.hosts.clear()
        self.hosts.update((uri, hosts[uri]) for uri in order)
        items = [self.groups[uri] for uri in order]
        open_ = [i for i in [*items, *self.folders.values()] if i.isExpanded()]
        chosen, current = self.tree.selectedItems(), self.tree.currentItem()
        self.tree.aim(None)
        self.tree.blockSignals(True)
        for item in items:
            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(item))
        self.tree.addTopLevelItems(items)
        for item in open_:
            item.setExpanded(True)
        self.tree.setCurrentItem(current, 0, QItemSelectionModel.NoUpdate)
        self.tree.clearSelection()
        for item in chosen:
            item.setSelected(True)
        self.tree.blockSignals(False)
        self._apply_filter()  # al moverlas se olvida cuáles estaban ocultas

    def _change_host(self, old, new, vms):
        """Pasa a la dirección nueva sin perder su sitio, ni los grupos, la papelera y las instantáneas automáticas de sus máquinas."""
        if new != old:
            # Otro Proxmox puede usar los mismos números: si el nombre no coincide, es otra máquina.
            before = {v.uuid: v.name for v in self._found.get(old, ())} | {i.uuid: i.name for i in self.trash.items.values() if i.uri == old}
            others = {v.uuid for v in vms if before.get(v.uuid, v.name) != v.name}
            for kept in (self.sets, self.trash, self.plans):
                kept.change_address(old, new, others)
            self.projects.change_address(old, new)
            if old in self.names:
                self.names[new] = self.names.pop(old)
        order, open_ = list(self.hosts), self.groups[old].isExpanded()
        self._drop_host(old)
        self._add_host(new)
        self._reorder([new if u == old else u for u in order])
        self.groups[new].setExpanded(open_)
        self._save_hosts()
        if new != old and proxmox.is_proxmox(old):
            run_async(lambda: proxmox.forget(old), lambda _: None, lambda _: None)
        self._sync()
        self.refresh()
        self._show_states(new)

    def _drop_host(self, uri):
        del self.hosts[uri]
        for known in (self._shown, self._found, self._states):
            known.pop(uri, None)
        self._arrange()
        self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(self.groups.pop(uri)))

    def remove_connection(self, uri="", parent=None):
        uri = uri or self._chosen_connection()
        if not uri or not self._confirm(tr("Remove connection"), tr("Remove the connection “{name}”?", name=self.label(uri)),
                                  tr("Its machines are not touched: they only stop appearing in BoxEmu."), "", parent):
            return
        if uri not in self.hosts:
            return
        self._drop_host(uri)
        self.names.pop(uri, None)
        self._save_hosts()
        self._show_states()
        if proxmox.is_proxmox(uri):
            run_async(lambda: proxmox.forget(uri), lambda _: None, lambda _: None)
        self._sync()

    def showEvent(self, event):
        super().showEvent(event)
        if not event.spontaneous() and self._equipment is None:
            self._measure_all()
            QTimer.singleShot(400, self, self._measure_all)  # los porcentajes necesitan dos lecturas

    def _measure_all(self):
        self._equipment = self.meter.equipment()
        for uri, host in self.hosts.items():
            self._measure(uri, host)
        self._show_loads()

    def refresh(self, now=True):
        # Un sondeo por conexión: un servidor remoto lento no frena a los demás.
        self._ticks += 1
        if self._ticks % 2 == 1 and self.isVisible():
            self._equipment = self.meter.equipment()
        for uri, host in self.hosts.items():
            if uri in self._polling or self._ticks % getattr(host, "interval", 1) and not now:
                continue
            self._polling.add(uri)
            if self._ticks % 2 == 1 or getattr(host, "interval", 1) % 2 == 0:  # con intervalo par nunca coincidiría
                self._measure(uri, host)
            run_async(host.list_vms, partial(self._polled, uri), partial(self._poll_failed, uri))

    def _measure(self, uri, host):
        if uri in self._measuring or not self.isVisible() or self.isMinimized():
            return
        self._measuring.add(uri)

        def done(found=None):
            self._measuring.discard(uri)
            if found is not None:
                self.history.add(uri, found)
            self.loads = {k: v for k, v in self.loads.items() if k[0] != uri} | (found or {})
            self._show_loads()
        run_async(lambda: self.meter.read(host), done, lambda _: done())  # sin datos no se muestra

    def _show_loads(self):
        vm = self.current_vm()
        load = self.loads.get(vm.key) if vm else None
        limits = self.hosts[vm.uri].limits if vm else None
        total = getattr(vm, "max_memory", 0) or (
            limits.memory * 2**20 if limits else self._equipment.memory_total if self._equipment else 0)
        show_load(self.cpu, self.memory, vm, load, total)
        self.table.show_load(vm, load, total)
        if vm and self.tabs.currentWidget() is self.usage:
            self.usage.show_usage(vm, self.history.of(vm.key))
        if self.pages.currentIndex() == TABLE:
            self._update_table()
        elif self.right.currentWidget() is self.welcome:
            self._show_home()

    def _show_home(self):
        self.welcome.show_state(self._vms(), self.loads, self._equipment)

    def _poll_failed(self, uri, exc):
        self._polling.discard(uri)
        if uri in self.groups:
            self._states[uri] = explain(exc)
            self._show_states()
            self._update_group(uri, [])
            self._show_name(uri)
            self.groups[uri].setToolTip(0, f"{uri}\n{exc}")
            self._refreshed()

    def _polled(self, uri, vms):
        self._polling.discard(uri)
        if uri in self.groups:
            self.groups[uri].setToolTip(0, uri)
            self._found[uri], self._states[uri] = vms, len(vms)
            self._show_name(uri)
            self._show_states()
            self._update_group(uri, self.trash.visible(uri, vms))
            self._check_coexist()
            self._refreshed()
            self._snap_when_due(uri, vms)

    def _refreshed(self):
        if self._want in self.items:
            self._want, key = None, self._want
            self.go_to(key)
            self._last = None
        if self._last:
            chosen = self.tree.selectedItems()
            if chosen and chosen != [self.tree.topLevelItem(0)] or self.table.checked():
                self._last = None  # ya se eligió otra cosa
            elif self._last in self.items:
                last, self._last = self.items[self._last], None
                if self._matches(last.data(0, VM_ROLE)):
                    self.tree.select(last)
        count = len(self.trash.items)
        self.trash_button.setText(tr("Trash ({count})", count=count))
        self.trash_button.setVisible(bool(count))
        for bar in self.filters:
            bar.set_kinds(vm.kind for vm in self._vms())
        self._apply_filter()
        self._update_table()
        self._sync()

    def _update_group(self, uri, vms):
        self._shown[uri] = vms
        self._arrange()
        for vm in vms:
            item = self.items[vm.key]
            old = item.data(0, VM_ROLE)
            if vm.active and not (old and old.active) and vm.has_forwards:
                # También cubre máquinas iniciadas fuera de BoxEmu.
                run_async(partial(self.hosts[uri].sync_forwards, vm.uuid), self._warn)
            if vm.can is None and vm.config.answers and self._ticks % 5 == 0 and vm.key not in self._busy:
                if vm.active:
                    self._installing.add(vm.key)
                run_async(partial(self._check_install, self.hosts[uri], vm.uuid), partial(self._installed, vm),
                          lambda exc: self.statusBar().showMessage(str(exc), 8000))
            if old != vm:
                item.setData(0, VM_ROLE, vm)
                item.setIcon(0, item_icon(vm))

    @staticmethod
    def _check_install(host, uuid):
        """(terminó, sigue encendida, falló, era una imagen de nube)"""
        cloud = host.cloud_pending(uuid)
        done = host.finish_unattended(uuid)
        return done, done and host.get(uuid).active, not done and host.install_failed(uuid), cloud

    def _installed(self, vm, state):
        finished, active, failed, cloud = state
        if not failed:
            self._install_told.discard(vm.key)
        elif vm.key not in self._install_told:  # una vez, no en cada sondeo
            self._install_told.add(vm.key)
            self.banner.tell(tr("“{name}” could not be installed", name=vm.name), tr(
                "The installer stopped with an error; its screen says why. Check that the machine has Internet and "
                "enough disk. To try again from the beginning, power it off and start it."))
        if finished and cloud:
            self._installing.discard(vm.key)
            self.toast.tell(tr("“{name}” is ready: sign in with the user you chose.", name=vm.name))
        elif finished:
            self.statusBar().showMessage(tr("“{name}” is now installed; its answer disk was deleted.", name=vm.name),
                                         15000)
            if not active and vm.key in self._installing:  # Linux se apaga al terminar; se vio instalarse ahora
                self._guard([vm], lambda: self._start_vm(vm, True, False))
            self._installing.discard(vm.key)

    def _arrange(self):
        """Coloca las máquinas: arriba los grupos de la persona; en cada conexión, los de Compose y luego las sueltas."""
        shown = sorted((vm for vms in self._shown.values() for vm in vms), key=lambda vm: vm.name.lower())
        layout = [(self.sets.of(vm), vm.key) for vm in shown]
        folders = {("", name) for name in self.sets.names} | {group for group, _ in layout if group[1]} | {
            key for key in self.projects.known if key[0] in self.groups}
        layout = sorted(folders, key=lambda g: (g[0], g[1].lower())), layout
        if layout == self._layout:
            return
        self._layout = layout

        def name_of(item):
            vm = item.data(0, VM_ROLE)
            return vm.key if vm else item.data(0, GROUP_ROLE)
        selected = {name_of(i) for i in self.tree.selectedItems()} - {None}
        self.tree.aim(None)
        self.tree.blockSignals(True)
        closed = {group for group, item in self.folders.items() if not item.isExpanded()}
        for item in [*self.folders.values(), *self.groups.values()]:
            item.takeChildren()
        for group in [g for g in self.folders if not g[0]]:
            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(self.folders[group]))
        self.folders = {}
        for key in self.items.keys() - {key for _, key in layout[1]}:
            del self.items[key]
        for group in layout[0]:
            item = self.folders[group] = QTreeWidgetItem([group[1]])
            item.setIcon(0, icon("shares"))
            item.setData(0, GROUP_ROLE, group)
            if group[0]:
                self.groups[group[0]].addChild(item)
            else:
                self.tree.insertTopLevelItem(len(self.folders), item)  # después de Inicio
        for group, key in layout[1]:
            parent = self.folders[group] if group[1] else self.groups[key[0]]
            parent.addChild(self.items.setdefault(key, QTreeWidgetItem()))
        for group, item in self.folders.items():
            item.setExpanded(group not in closed)
        for name, item in [*self.folders.items(), *self.items.items()]:
            if name in selected:
                self.tree.setCurrentItem(item, 0, QItemSelectionModel.Select | QItemSelectionModel.Rows)
        self.tree.blockSignals(False)

    def current_group(self) -> tuple[str, str] | None:
        """(ámbito, nombre), como lo da Groups.of()."""
        item = self.tree.only()
        return item.data(0, GROUP_ROLE) if item else None

    def group_vms(self, group) -> list[VM]:
        return [vm for vm in self._vms() if self.sets.of(vm) == group]

    def current_vm(self) -> VM | None:
        """La máquina elegida; con varias, ninguna: lo que se hace con una sola no debe tocar a otra."""
        item = self.tree.only()
        return item.data(0, VM_ROLE) if item else None

    def _several(self) -> list[VM]:
        """Las máquinas elegidas a la vez en la lista."""
        return [] if self.tree.only() else self.tree.picked()

    def _checked(self) -> list[VM]:
        """Las filas marcadas en la tabla."""
        keys = set(self.table.checked())
        return [v for v in self._vms() if v.key in keys]

    def current_host(self) -> Host:
        return self.hosts[self.current_vm().uri]

    def _allowed(self, vm) -> dict[str, bool]:
        """Qué se puede hacer ahora con una máquina o contenedor."""
        state = vm.state if vm and vm.key not in self._busy else None
        qemu = bool(vm) and vm.is_qemu
        box = bool(vm) and vm.is_container
        live = state in (RUNNING, PAUSED, STOPPING)
        stopped = state in (OFF, CRASHED)
        enabled = {
            "settings": stopped or live, "clone": stopped and (qemu or bool(vm.can)), "backups": (stopped or live) and vm.can is not None, "export": stopped and qemu,
            "delete": stopped or state == SAVED, "start": stopped or state in (SAVED, PAUSED), "headless": stopped or state == SAVED,
            "show": state == RUNNING if box else live, "pause": state == RUNNING,
            "reset": live,
            "save": state in (RUNNING, PAUSED),
            "shutdown": state == RUNNING, "poweroff": live, "discard": state == SAVED,
            "media": qemu and (live or stopped),
            "files": box and state == RUNNING,
            }
        if vm and vm.can is not None:
            enabled = {key: value and key in vm.can for key, value in enabled.items()}
        elif not qemu:
            enabled |= {"reset": False, "save": False}  # LXC y otros de libvirt no lo admiten
        movable = bool(vm) and not self.sets.why_not([vm])
        return {key: bool(value) for key, value in enabled.items()} | {
            "browse": bool(state and vm and web_url(vm)), "group": movable,
            "ungroup": movable and bool(self.sets.of(vm)[1])}

    def _sync(self):
        """Pone acciones y panel derecho de acuerdo con la selección."""
        vm = self.current_vm()
        enabled, busy = self._allowed(vm), bool(vm) and vm.key in self._busy
        state = vm.state if vm and not busy else None
        box = bool(vm) and vm.is_container
        for key, value in enabled.items():
            self.actions_[key].setEnabled(value)
        self.actions_["start"].setText(tr("Resume") if state == PAUSED else tr("Start"))
        self.actions_["show"].setText(tr("Open terminal") if box else tr("View display"))
        group = self.current_group()
        if group:
            self.actions_["start"].setEnabled(
                any(v.state in (OFF, SAVED, CRASHED) for v in self.group_vms(group)))
        item, several = self.tree.only(), self._several()
        for key in ("disconnect", "rename_connection"):
            self.actions_[key].setEnabled(bool(item and item.data(0, HOST_ROLE)))
        self.actions_["edit_connection"].setEnabled(bool(item and item.data(0, HOST_ROLE)) and editable(item.data(0, HOST_ROLE)))
        for button in self.snaps.buttons.values():
            button.setEnabled(state is not None)
        self.table.select(vm.key if vm else None)
        self.table.show_current(vm, busy)
        if vm is None:
            if item and item.data(0, HOST_ROLE):
                self._show_place(item.text(0), item.toolTip(0), [
                    (trc("connection", "Check again"), self.refresh),
                    *([(tr("Edit connection…"), self.edit_connection)] if editable(item.data(0, HOST_ROLE)) else []),
                    (tr("Remove connection"), self.remove_connection)])
            elif group:
                vms = self.group_vms(group)
                states = [v.text for v in vms]
                text = tr("Total: {count}  ·  ", count=len(vms)) + "  ·  ".join(
                    f"{s}: {states.count(s)}" for s in dict.fromkeys(states))
                pod = self._is_pod(vms)
                if pod:
                    text += "\n" + tr("Its containers share the network and the ports.")
                elif group[0]:
                    project = self.projects.of(group, vms)
                    text = "\n".join(filter(None, (text if vms else tr("It is not created: it only has its files."), project.folder,
                                                   project.problem())))
                elif not vms:
                    text = tr("It is empty. Drag machines here, or right-click one and choose “Move to a group”.")
                self._show_place(tr("Pod “{name}”", name=group[1]) if pod else tr("Project “{name}”", name=group[1]) if group[0] else tr("Group “{group}”", group=group[1]), text,
                                 self._group_entries(group))
            elif several:
                states = [v.text for v in several]
                self._show_place(trn("{count} selected", "{count} selected", len(several)), "  ·  ".join(
                    f"{s}: {states.count(s)}" for s in dict.fromkeys(states)) + "\n\n" + self._names_of(several).strip(),
                    self._several_entries(several))
            else:
                self.right.setCurrentWidget(self.welcome)
                self._show_home()
            return
        self.snaps._update_buttons() if state else None
        self.right.setCurrentWidget(self.detail)
        self.head_icon.setPixmap(item_icon(vm).pixmap(40, 40))
        self.head_name.setText(vm.name)
        self.head_state.setText(f"{vm.text}  ·  {kind_label(vm.kind)[0]}")
        self.action_bar.sync(busy)
        self.tabs.setTabVisible(self.tabs.indexOf(self.snaps), vm.is_qemu or "snapshots" in (vm.can or ()))
        self.tabs.setTabVisible(self.tabs.indexOf(self.diagnosis), is_container_uri(vm.uri))
        self.log.times.setVisible(is_container_uri(vm.uri))
        self.details.show_vm(vm, self.hosts[vm.uri].limits)
        self._show_loads()
        if self.pages.currentIndex() == LIST:
            self._load_tab()
        self._take_preview(vm)

    def _take_preview(self, vm):
        table = self.pages.currentIndex() == TABLE
        if vm.state != RUNNING or self._shot_busy or not getattr(vm, "previews", True) or not (table or self.tabs.currentWidget() is self.details) \
                or not ("show" in vm.can if vm.can is not None else vm.is_container or vm.config.video):
            return
        self._shot_busy = True
        view, host = self.table.preview if table else self.details.preview, self.hosts[vm.uri]

        def done(data=None):
            self._shot_busy = False
            if data is not None:
                (view.set_lines if vm.is_container else view.set_image)(vm.key, data)
        run_async(lambda: host.log_text(vm, PREVIEW_LINES) if vm.is_container else host.screenshot(vm.uuid),
                  done, lambda _: done())

    def _load_tab(self, force=False):
        vm = self.current_vm()
        if vm is None:
            return
        host = self.hosts[vm.uri]
        if self.tabs.currentWidget() is self.usage:
            self.usage.show_usage(vm, self.history.of(vm.key))
        elif self.tabs.currentWidget() is self.snaps:
            token = (vm.key, vm.snapshots, vm.state)
            if force or token != self._snap_token:
                self._snap_token = token
                run_async(lambda: (host.snapshots(vm.uuid), host.snapshot_limit(vm.config),
                                   host.running_snapshot_limit(vm.config), self.plans.of(vm.key)), partial(self._show_snapshots, vm),
                          lambda exc: self.statusBar().showMessage(str(exc), 8000))
        elif self.tabs.currentWidget() is self.log and not self._log_busy and (
                force or self.log.property("vm") != vm.key or self.isVisible() and not self.isMinimized()):
            self._log_busy = True

            def show(text):
                self._log_busy = False
                current = self.current_vm()
                if not current or current.key != vm.key:
                    return self._load_tab()  # se eligió otra mientras tanto
                same = self.log.property("vm") == vm.key
                self.log.setProperty("vm", vm.key)
                self.log.name = vm.name
                self.log.show_text(text, same)
            read = partial(host.log_text, vm, times=True) if self.log.times.isChecked() and is_container_uri(vm.uri) else partial(host.log_text, vm)
            run_async(read, show, lambda exc: show(str(exc)))
        elif self.tabs.currentWidget() is self.diagnosis:
            token = (vm.key, vm.state, vm.text)
            if force or token != self._diagnosis_token:
                self._diagnosis_token = token

                def told(found):
                    if (now := self.current_vm()) and now.key == vm.key:
                        self.diagnosis.show_diagnosis(found)
                run_async(lambda: host.diagnosis(vm.uuid), told, lambda exc: self.statusBar().showMessage(str(exc), 8000))

    def _inspect_container(self):
        vm = self.current_vm()
        host = self.hosts[vm.uri]
        self._run(tr("Querying the containers"), lambda: host.inspection(vm.uuid),
                  on_done=lambda text: self._dialog_open() or InspectionDialog(self, vm.name, text).open())

    def _show_snapshots(self, vm, found):
        current = self.current_vm()
        if current and current.key == vm.key:
            self.snaps.show_snapshots(vm, *found)

    # --- Ejecución de operaciones ---------------------------------------------------
    def _run(self, title, work, key=None, on_done=None):
        if key:
            self._busy.add(key)
            self._sync()
        self.statusBar().showMessage(f"{title}…")

        def finish():
            self._busy.discard(key)
            self._snap_token = None
            self.statusBar().clearMessage()
            self.refresh()
            self._sync()

        def done(result):
            finish()
            if on_done:
                on_done(result)

        def failed(exc):
            finish()
            self._tell_failure(title, exc, key)
        run_async(work, done, failed)

    def _run_task(self, title, work, on_done=None, key=None, can_cancel=True, cancelled=""):
        """Trabajo largo: work(progreso, cancelado). No bloquea la ventana; con key, tampoco deja tocar esa máquina."""
        stop, token = threading.Event(), object()
        row = TaskRow(title, (lambda: (stop.set(), row.stopping(tr("Cancelling…") if cancelled else ""))) if can_cancel else None)
        if key:
            self._busy.add(key)
            self._sync()
        self.task_box.addWidget(row)
        self._tasks[token] = (row, stop)

        def finish():
            del self._tasks[token]
            row.hide()
            row.deleteLater()
            if self._closing and not self._tasks:
                self.close()
            if key:
                self._busy.discard(key)
                self._snap_token = None
                self._sync()
            self.refresh()

        def done(result):
            finish()
            if on_done:
                on_done(result)

        def failed(exc):
            finish()
            if isinstance(exc, Cancelled):
                self.toast.tell(cancelled or tr("It was cancelled and the unfinished work was deleted."))
            else:
                self._tell_failure(title, exc, key)
        run_async(lambda: work(lambda percent: on_ui(lambda: token in self._tasks and row.show_progress(percent)),
                               stop.is_set), done, failed)

    def _tell_failure(self, title, exc, key):
        """Explica el fallo dentro de la ventana, con la solución a un clic cuando se conoce."""
        vm = self.items[key].data(0, VM_ROLE) if key in self.items else None
        actions = []
        network = re.search(r"network '([^']+)' is not active", str(exc))
        if vm and network:
            host = self.hosts[vm.uri]

            def fix():
                host.start_network(next(n.id for n in host.network_list() if n.name == network[1]))
            actions.append((tr("Start the network “{network}” and retry", network=network[1]), lambda: self._run(
                tr("Start network"), fix, key, lambda _: (self.go_to(key), self.start_vm()))))
        elif vm and vm.is_container and "settings" in vm.can and re.search(
                r"port is already allocated|address already in use", str(exc)):
            actions.append((tr("Change ports…"), lambda: (self.set_view(LIST), self.go_to(key), self.edit_vm("ports"))))
        elif vm:
            actions.append((tr("View log"), lambda: (self.set_view(LIST), self.go_to(key),
                                                     self.tabs.setCurrentWidget(self.log))))
        self.banner.tell(tr("{title}: could not be done", title=title) + (tr(" with “{name}”",
                                                                             name=vm.name) if vm else ""), explain(exc),
                                                                             *actions)

    def save_state(self):
        vm = self.current_vm()
        if vm.can is not None:  # VirtualBox no informa del avance
            return self._simple(tr("Save state"), "save_state", vm=vm)
        host = self.hosts[vm.uri]
        self._run_task(tr("Saving the state of “{name}”", name=vm.name),
                       lambda progress, cancelled: host.save_state(vm.uuid, progress, cancelled), key=vm.key)

    def take_snapshot(self, vm, name, description, memory=False):
        if vm.kind == proxmox.SCHEME:  # sigue funcionando mientras se toma
            return self._long(tr("Taking a snapshot of “{name}”", name=vm.name), vm, "take_snapshot", name, description, memory)
        title = tr("Taking a snapshot of “{name}”: it stops responding until it finishes", name=vm.name) if vm.active \
            else tr("Taking a snapshot of “{name}”", name=vm.name)
        self._long(title, vm, "take_snapshot", name, description)

    def set_automatic(self, vm, every, keep):
        self.plans.set(vm.key, every, keep)
        self._snap_after.pop(vm.key, None)
        current = self.current_vm()
        if current and current.key == vm.key:
            self.snaps.show_plan(self.plans.of(vm.key))

    def _snap_when_due(self, uri, vms):
        """Toma la automática que toque. Las que van antes de cada inicio las toma Host.start()."""
        self.plans.forget_missing(uri, {vm.uuid for vm in vms})
        plans, host = self.plans.all(), self.hosts[uri]
        for vm in self._shown.get(uri, ()):
            plan = plans.get(vm.key)
            if vm.can is not None or not autosnap.is_on(plan):
                continue
            if vm.active and not plan.used:
                self.plans.change(vm.key, used=True)
            running = vm.state in (RUNNING, PAUSED)
            cfg = vm.config
            if self._snapping or self._closing or vm.key in self._busy or time.monotonic() < self._snap_after.get(vm.key, 0) \
                    or not (running or vm.state == OFF) or cfg.answers or not autosnap.due(
                        plan, cfg, running=running, limit=host.running_snapshot_limit(cfg) if running else "",
                        local=host.local):
                continue
            self._snap_now(host, vm)

    def _snap_now(self, host, vm):
        self._snapping, self._snap_after[vm.key] = True, time.monotonic() + autosnap.HOUR

        def work(*_):
            try:
                return autosnap.take(host, self.plans, vm.uuid)
            finally:
                self._snapping = False

        def done(problem):
            self._snap_after.pop(vm.key, None)
            if problem:
                self.banner.tell(tr("Old automatic snapshots of “{name}” could not be deleted", name=vm.name), problem)
        title = tr("Automatic snapshot of “{name}”: it stops responding until it finishes", name=vm.name) if vm.active \
            else tr("Automatic snapshot of “{name}”", name=vm.name)
        self._run_task(title, work, done, vm.key, can_cancel=False)

    def _long(self, title, vm, method, *args):
        """Tarda, pero libvirt no dice cuánto falta ni deja cancelarlo."""
        host = self.hosts[vm.uri]
        self._run_task(title, lambda *_: getattr(host, method)(vm.uuid, *args), key=vm.key, can_cancel=False)

    def _simple(self, title, method, *args, vm=None, on_done=None):
        """vm: sobre cuál, si se preguntó antes: la selección pudo cambiar mientras tanto."""
        vm = vm or self.current_vm()
        host = self.hosts[vm.uri]
        self._run(title, lambda: getattr(host, method)(vm.uuid, *args), vm.key, on_done)

    def _warn(self, warnings):
        if warnings:
            self.statusBar().showMessage(" ".join(warnings), 15000)

    def _confirm(self, title, text, detail="", action="", parent=None):
        return confirm(parent or self, title, text, detail, action)

    def _confirm_stop(self, vms, restart=False):
        """Pregunta antes de apagar o reiniciar, con los nombres de lo que se verá afectado."""
        title = tr("Restart") if restart else tr("Shut down")
        boxes = all(v.is_container for v in vms)
        detail = tr("Whatever uses them will stop responding in the meantime.") if boxes else \
            tr("Save your work in them first.")
        if len(vms) == 1:
            text = tr("Shut down the container “{name}”?", name=vms[0].name) if boxes else \
                tr("Shut down the machine “{name}”?", name=vms[0].name)
            if restart:
                text = tr("Restart “{name}”?", name=vms[0].name)
            detail = tr("Whatever uses it will stop responding in the meantime.") if boxes else \
                tr("Save your work in it first.")
        elif restart:
            text = trn("Restart {count} item?", "Restart {count} items?", len(vms))
        else:
            text = trn("Shut down {count} item?", "Shut down {count} items?", len(vms))
        return self._confirm(title, text, self._names_of(vms) + detail)

    @staticmethod
    def _names_of(vms):
        """Los nombres, uno por línea, cuando la pregunta es sobre varios."""
        if len(vms) < 2:
            return ""
        more = tr("\n… and {value} more", value=len(vms) - 12) if len(vms) > 12 else ""
        return "\n".join(v.name for v in vms[:12]) + more + "\n\n"

    # --- Acciones --------------------------------------------------------------------
    def new_item(self):
        """«Nueva» crea lo mismo que lo seleccionado: máquina o contenedor."""
        item = self.tree.only()
        while item and item.parent():
            item = item.parent()
        uri = item.data(0, HOST_ROLE) if item else None
        if uri == INCUS:
            return self.new_incus()
        if uri and proxmox.is_proxmox(uri):
            return self.new_proxmox(uri)
        if not QEMU and not (uri and is_container_uri(uri)):
            return self.new_proxmox() if any(map(proxmox.is_proxmox, self.hosts)) else self.new_container()
        return self.new_container(uri) if uri and is_container_uri(uri) else self.new_vm()

    def manage_media(self):
        dialog = MediaDialog(self, list(self.hosts.values()), self.label)
        dialog.create_vm.connect(self.new_vm)
        dialog.create_container.connect(lambda image: self.new_container(image=image))
        dialog.browse.connect(lambda m: FilesDialog(
            dialog, Files(self.hosts[m.uri], volume=m.id), tr("Files of the volume “{name}”", name=m.name)).open())
        dialog.backup.connect(self._backup_volume)
        dialog.create_vm_disk.connect(lambda path: self.new_vm(disk=path))
        dialog.task.connect(lambda title, work, text, can_cancel: self._run_task(title, work, lambda result: (
            self.toast.tell(text(result) if callable(text) else text), self.refresh()), can_cancel=can_cancel))
        dialog.switch.connect(self._switch_volume)
        dialog.add_iso.connect(self._add_iso)
        dialog.move.connect(lambda host, spec, key, name: self._run_task(
            tr("Changing “{name}”", name=name), lambda *report: host.edit_disk(**spec, progress=report[0], cancelled=report[1]),
            lambda result: (self.toast.tell(result[1] or tr("“{name}” was changed.", name=name)), self.refresh()), key,
            cancelled=tr("It was cancelled. The disk stays as it was.")))
        dialog.build.connect(self.build_image)
        dialog.upload.connect(lambda m, name: self._run_task(
            tr("Uploading “{name}”", name=name), lambda *report: self.hosts[m.uri].upload(m.id, name, *report),
            lambda _: self.toast.tell(tr("“{name}” was uploaded.", name=name)), cancelled=tr(
                "It was interrupted. What was already done stays as it is.")))
        dialog.restore.connect(lambda host, path, name: self._run_task(
            tr("Restoring “{name}”", name=name), lambda *report: container_files.restore(host, path, name, *report),
            lambda _: self.toast.tell(tr("The volume “{name}” is ready.", name=name))))
        dialog.open()

    def _backup_volume(self, volume, path):
        """Con algo escribiendo en él, la copia de una base de datos puede no servir."""
        host = self.hosts[volume.uri]
        running = [v.name for v in self._vms() if v.uri == volume.uri and v.active and v.name in volume.used_by]
        if running and not self._confirm(tr("Back up"), tr("“{name}” is in use. Copy it anyway?", name=volume.name), tr(
                "Shut these containers down first for the copy to be reliable, above all if it is a database: {names}",
                names=", ".join(running)), tr("Copy anyway")):
            return
        self._run_task(tr("Copying the volume “{name}”", name=volume.name), lambda *report: container_files.backup(
            host, volume.id, path, *report, size=max(0, volume.size)), lambda _: self.toast.tell(tr("The backup was saved in {path}", path=path)))

    def browse_files(self):
        vm = self.current_vm()
        FilesDialog(self, Files(self.hosts[vm.uri], vm.uuid), tr("Files of “{name}”", name=vm.name)).show()

    def manage_networks(self):
        NetworkDialog(self, list(self.hosts.values()), self.label).open()

    def search_hub(self):
        host = next((h for u, h in self.hosts.items() if is_container_uri(u)), None)
        if not host:
            return self.new_container()  # explica qué falta
        dialog = HubDialog(self, host)
        dialog.finished.connect(lambda _: dialog.choice and (
            self.new_container(host.uri, dialog.choice) if dialog.create else
            self.statusBar().showMessage(tr("{image} was downloaded", image=dialog.choice), 15000)))
        dialog.open()

    def new_incus(self):
        host = self.hosts.get(INCUS)
        if not host:
            if self._confirm(tr("New LXC container"), tr("LXC containers need Incus, which is not among your connections."),
                             tr("The computer check says how to install it. If it is already installed, add it in File → Add "
                                "connection."), tr("Check computer")):
                self.show_check()
            return

        def show(data):
            if self._dialog_open():
                return
            found, blocked = data
            dialog = NewIncusDialog(self, {c.name for c in found}, self._ports_of(found), blocked)

            def create():
                spec, image = dialog.settings(), dialog.image

                def created(uuid):
                    self._want = (host.uri, uuid)
                    self.toast.tell(tr("“{name}” is ready.", name=spec.name))
                    self.refresh()
                self._run_task(tr("Creating “{name}” with {image}", name=spec.name, image=image.name),
                               lambda *report: host.create(spec, image, *report), created)
            dialog.accepted.connect(create)
            dialog.open()
        self._run(tr("Querying connections"), lambda: (host.list_vms(), host.docker_blocks()), on_done=show)

    def new_proxmox(self, uri=None):
        title = tr("New in Proxmox")
        hosts = {self.label(u): h for u, h in self.hosts.items() if proxmox.is_proxmox(u) and uri in (None, u)}
        if not hosts:
            return QMessageBox.information(self, title, tr("First add the server in File → Add connection → Proxmox VE."))
        able = {name: h for name, h in hosts.items() if h.can_make}
        if not able:
            return QMessageBox.information(self, title, tr(
                "The token cannot create machines: it lacks VM.Allocate or Datastore.AllocateSpace. The README explains how to give it more "
                "permissions."))
        name = next(iter(able))
        if len(able) > 1:
            name, ok = QInputDialog.getItem(self, title, tr("Server:"), list(able), 0, False)
            if not ok:
                return
        host = able[name]

        def show(nodes):
            if self._dialog_open():
                return
            dialog = NewGuestDialog(self, nodes, host.place)

            def create():
                new = dialog.guest()

                def created(uuid):
                    self._want = (host.uri, uuid)
                    self.toast.tell(tr("“{name}” is ready.", name=new.name))
                    self.refresh()
                self._run_task(tr("Creating “{name}”", name=new.name), lambda *report: host.create(new, *report), created)
            dialog.accepted.connect(create)
            dialog.open()
        self._run(tr("Querying connections"), host.nodes, on_done=show)

    def _edit_proxmox(self, vm, host, page):
        def show(found):
            if self._dialog_open():
                return
            config, place = found
            old = read_setup(config, vm.is_container)
            dialog = GuestSettingsDialog(self, vm.name, old, place, vm.is_container, vm.active, page)
            if dialog.exec() and (new := dialog.setup()) != old:
                self._run_task(tr("Save settings"), lambda *_: host.reconfigure(vm.uuid, config, new), lambda waiting: self.toast.tell(
                    tr("Saved. Some changes to “{name}” will apply when you shut it down and start it again.", name=new.name) if waiting else
                    tr("The settings of “{name}” were saved.", name=new.name)), vm.key, can_cancel=False)
        self._run(tr("Open settings"), lambda: host.configuration(vm.uuid), vm.key, show)

    def show_backups(self):
        vm, host = self.current_vm(), self.current_host()
        dialog = BackupsDialog(self, vm, lambda: host.backups(vm.uuid), lambda volume: host.delete_backup(vm.uuid, volume))

        def restored(uuid):
            self._want = (vm.uri, uuid)
            self.toast.tell(tr("“{name}” was restored.", name=vm.name))
        dialog.make.connect(lambda storage, notes, stop: self._run_task(
            tr("Backing up “{name}”", name=vm.name), lambda *report: host.back_up(vm.uuid, storage, notes, stop, *report),
            lambda _: self.toast.tell(tr("The backup of “{name}” is ready.", name=vm.name)), vm.key))
        dialog.restore.connect(lambda backup, fresh: self._run_task(
            tr("Restoring “{name}”", name=vm.name), lambda *report: host.restore_backup(vm.uuid, backup.volume, fresh, *report), restored,
            None if fresh else vm.key, can_cancel=fresh))  # a medias, la de siempre quedaría sin discos
        dialog.open()

    @staticmethod
    def _ports_of(containers) -> set[int]:
        return {int(p.split(" ")[0]) for c in containers for p in c.ports if re.match(r"\d+ →", p)}

    def _edit_incus(self, vm, host, page):
        def show(data):
            if self._dialog_open():
                return
            current, others = data
            dialog = IncusSettingsDialog(self, current, vm.active, {c.name for c in others}, self._ports_of(others), page)
            if dialog.exec() and (new := dialog.settings()) != current:
                self._run(tr("Save settings"), lambda: host.reconfigure(vm.uuid, new), vm.key, lambda _: self.toast.tell(
                    tr("The settings of “{name}” were saved.", name=new.name)))
        self._run(tr("Open settings"), lambda: (host.configuration(vm.uuid), [
            c for c in host.list_vms() if c.uuid != vm.uuid]), vm.key, show)

    def _engine(self, title):
        """El motor de este equipo para lo que usa sus archivos o su configuración; avisa si no hay."""
        host = next((self.hosts[u] for u in (DOCKER, PODMAN) if u in self.hosts), None)
        if not host:
            QMessageBox.information(self, title, tr("First add Docker or Podman in File → Add connection."))
        return host

    def build_image(self):
        if host := self._engine(tr("Build an image")):
            dialog = BuildDialog(self, host.cli())
            dialog.built.connect(lambda image: self.new_container(host.uri, image))
            dialog.show()

    def manage_registries(self):
        if host := self._engine(tr("Private registries")):
            RegistryDialog(self, host).open()

    def free_space(self):
        hosts = [(h, self.label(u)) for u, h in self.hosts.items() if is_container_uri(u)]
        if not hosts:
            return QMessageBox.information(self, tr("Free up space"), tr("First add Docker or Podman in File → Add connection."))
        dialog = CleanupDialog(self, hosts)
        dialog.finished.connect(lambda _: self.refresh())
        dialog.open()

    def update_images(self):
        hosts = [h for u, h in self.hosts.items() if is_container_uri(u)]
        if not hosts:
            return QMessageBox.information(self, tr("Update images"), tr("First add Docker or Podman in File → Add connection."))
        hidden = set(self.trash.items)
        dialog = ImageUpdatesDialog(self, hosts, lambda uri, vms: [v for v in vms if v.key not in hidden])
        dialog.chosen.connect(self._update_images)
        dialog.open()

    def _update_images(self, chosen):
        projects: dict = {}
        for status in chosen:
            vm, host = status.vm, self.hosts[status.vm.uri]
            if vm.group:
                projects.setdefault((vm.uri, vm.group), set()).add(vm.service)
            else:
                self._run_task(tr("Updating “{name}”", name=vm.name), self._work_update(host, vm),
                               partial(self._reconfigured, vm.uri, vm.name), vm.key)
        for key, services in projects.items():
            project = self.projects.of(key, self.group_vms(key))
            self._compose(tr("Updating “{name}”", name=project.name), project, *compose.update_orders(sorted(services)))

    @staticmethod
    def _work_update(host, vm):
        def work(progress, cancelled):
            fresh, old = host.update_image(vm.uuid, progress, cancelled)
            return fresh, old and host.get(old)
        return work

    # --- Compose ---------------------------------------------------------------------
    def new_project(self):
        if not (host := self._engine(tr("New Compose project"))):
            return

        def show(_):
            if self._dialog_open():
                return
            names = {name for uri, name in self.folders if uri == host.uri}
            dialog = NewProjectDialog(self, host.uri, host.cli(), names)

            def created():
                self.projects.keep(dialog.project)
                self._trash_changed()
                self._compose(tr("Creating “{name}”", name=dialog.project.name), dialog.project, compose.UP)
            dialog.accepted.connect(created)
            dialog.open()
        self._run(tr("Querying the containers"), lambda: compose.check(host.cli()), on_done=show)

    def _compose(self, title, project, *orders):
        host = self.hosts[project.uri]
        self._run_task(title, lambda progress, cancelled: compose.run(host.cli(), project, *orders, cancelled=cancelled),
                       lambda _: self.toast.tell(tr("{title}: done.", title=title)),
                       cancelled=tr("It was interrupted. What was already done stays as it is."))

    def _compose_down(self, project, vms):
        """Compose solo borra los que siguen en su archivo."""
        if not self._confirm(tr("Delete containers"), tr("Delete the containers and networks of “{name}”?", name=project.name),
                             "\n".join(v.name for v in vms) + "\n\n" + tr(
                "Its files, images and named volumes are kept, so it can be created again. Whatever the containers saved outside "
                "their volumes is lost. Containers that are no longer in its file stay."), tr("Delete")):
            return
        self.projects.keep(project)
        self._compose(tr("Deleting the containers of “{name}”", name=project.name), project, compose.DOWN)

    def _drop_services(self, project, names):
        """Los contenedores de servicios que ya no están en el archivo: se apagan y van a la papelera."""
        vms = [v for v in self._vms() if v.key[0] == project.uri and v.group == project.name and v.service in names
               and compose.belongs(project, v)]
        if not vms or not self._confirm(tr("Move to trash"), tr("Shut down these containers and move them to the trash?"),
                                        "\n".join(v.name for v in vms) + "\n\n" + tr(
                                            "Nothing is erased: it can be recovered from the trash."), tr("Move to trash")):
            return
        host = self.hosts[project.uri]

        def stop():
            for v in vms:
                if v.active:
                    host.shutdown(v.uuid)  # no espera a que termine
            keys, end = {v.key for v in vms}, time.monotonic() + 30
            while True:
                found = host.list_vms()
                if not any(v.active and v.key in keys for v in found):
                    return found
                if time.monotonic() > end:
                    raise BackendError(tr("It did not shut down in time. Nothing was moved to the trash."))
                time.sleep(0.5)

        def done(found):
            self._found[project.uri] = found  # con los datos viejos seguirían encendidos, y la papelera los devolvería
            self._to_trash(vms)
        self._run(tr("Shutting down"), stop, on_done=done)

    def _project_window(self, project, vms, page="log"):
        window = ComposeWindow(self, self.hosts[project.uri].cli(), project, compose.mine(project, vms), page)
        window.leftovers.connect(lambda names: self._drop_services(project, names))
        window.apply.connect(lambda p: self._compose(tr("Applying the file of “{name}”", name=p.name), p, compose.UP))
        window.show()

    def new_container(self, prefer=None, image=""):
        hosts = sorted((h for u, h in self.hosts.items() if is_container_uri(u)),
                       key=lambda h: h.uri != prefer)
        if not hosts:
            QMessageBox.information(self, tr("New container"),
                                    tr("First add Docker or Podman in File → Add connection."))
            return

        def probe():
            ready, problem = [], None
            for h in hosts:
                try:
                    ready.append((h, self.label(h.uri), h.images(), h.list_vms(), h.volumes(), _network_names(h)))
                except Exception as exc:  # el otro motor puede servir
                    problem = exc
            if not ready:
                raise problem
            return ready

        def show(ready):
            if self._dialog_open():
                return
            dialog = ContainerDialog(self, ready, image, any(h.can_create for h in self.hosts.values()))
            dialog.switched.connect(self.new_vm)

            def finished(_):
                if dialog.uuid:
                    self._want = (dialog.spec_host.uri, dialog.uuid)
                self.refresh()
            dialog.finished.connect(finished)
            dialog.open()
        self._run(tr("Querying the containers"), probe, on_done=show)

    def new_vm(self, iso="", disk=""):
        hosts = [h for h in self.hosts.values() if h.can_create]

        def probe():
            ready, failed = [], []
            for h in hosts:
                try:
                    guests = h.guests()
                    if guests:
                        ready.append((h, self.label(h.uri), guests, h.pool_space(), h.machine()))
                except Exception:  # sin conexión: no se ofrece en el asistente
                    failed.append(self.label(h.uri))
            return ready, failed

        def show(result):
            if self._dialog_open():
                return
            ready, failed = result
            if failed:
                self.statusBar().showMessage(tr("Not available: {names}", names=", ".join(failed)), 15000)
            if not ready:
                QMessageBox.warning(self, tr("New machine"), tr("There is no QEMU connection available."))
                return
            names = {uri: {v.name: v.key in self.trash.items for v in vms} for uri, vms in self._found.items()}
            dialog = NewVMDialog(self, ready, names, any(is_container_uri(u) for u in self.hosts))
            dialog.switched.connect(self.new_container)
            dialog.iso.only_download.connect(self._download_iso)
            if iso:
                dialog.iso.edit.setText(iso)
            if disk:
                dialog.use_disk(disk)

            def create():
                host, spec = dialog.result_spec()

                def created(vm):
                    self._want = vm.key
                    self.refresh()
                    if dialog.start_now:
                        self._guard([vm], lambda: self._start_vm(vm, True, False))
                if image := dialog.chosen_image():
                    self._run_task(tr("Creating “{name}” with {image}", name=spec.name, image=image.name),
                                   lambda *report: host.get(host.create_from_image(spec, image, downloads(), *report)), created)
                elif chosen := dialog.chosen_iso():
                    self._run_task(tr("Creating “{name}” with {image}", name=spec.name, image=chosen.name),
                                   lambda *report: host.get(host.create_from_iso(spec, chosen, downloads(), *report)), created)
                elif spec.own_disk and spec.copy_disk:
                    self._run_task(tr("Copying the disk of “{name}”", name=spec.name),
                                   lambda *report: host.get(host.create(spec, *report)), created)
                else:
                    self._run(tr("Create machine"), lambda: host.get(host.create(spec)), on_done=created)
            dialog.accepted.connect(create)
            dialog.open()
        self._run(tr("Querying connections"), probe, on_done=show)

    def _switch_volume(self, host, volume, name, size):
        def done(result):
            pairs, problems = result
            self.trash.put([old for _, old in pairs])
            self._trash_changed()
            self.refresh()
            if problems:
                QMessageBox.warning(self, tr("Volumes"), tr("The copy is ready, but these containers still use the original:") + "\n\n" + problems)
            else:
                self.toast.tell(tr("The containers now use “{name}”. The previous ones are in the trash.", name=name))

        def work(*report):
            pairs, problems = container_files.switch_volume(host, volume, name, *report, size=size)
            return [(fresh, host.get(old)) for fresh, old in pairs], problems
        self._run_task(tr("Copying the volume “{name}”", name=volume), work, done, cancelled=tr(
            "It was cancelled. The containers stay as they were."))

    def _add_iso(self, host, iso, spec):
        def work(progress, cancelled):
            part = lambda base, share: lambda percent: progress(base + percent * share)
            source = isos.fetch(iso, downloads(), part(0, .8), cancelled) if iso else spec["source"]
            return host.add_iso(**{**spec, "source": source}, progress=part(80, .2) if iso else progress, cancelled=cancelled)
        self._run_task(tr("Adding “{name}”", name=spec["name"]), work, lambda _: self.toast.tell(
            tr("“{name}” is in Disks and images.", name=spec["name"])))

    def _download_iso(self, iso):
        self._run_task(tr("Downloading {image}…", image=iso.name), lambda *report: isos.fetch(iso, downloads(), *report),
                       lambda path: self.toast.tell(tr("{name} is ready in your downloads folder.", name=iso.name)))

    def import_vm(self):
        host = next((h for h in self.hosts.values() if h.can_import), None)
        if not host:
            QMessageBox.information(self, tr("Import machine"), tr("To import, add this computer's “QEMU/KVM — user” "
                                                                   "connection."))
            return

        def show(limits):
            if self._dialog_open():
                return
            dialog = ImportDialog(self, host, limits)
            dialog.finished.connect(lambda _: self.refresh())
            dialog.open()
        self._run(tr("Querying the computer"), host.host_limits, on_done=show)

    @staticmethod
    def _dialog_open() -> bool:
        """Mientras se consultaban los datos pudo abrirse otro: dos a la vez bloquearían la ventana."""
        return QApplication.activeModalWidget() is not None

    def edit_vm(self, page="general"):
        if not self.actions_["settings"].isEnabled():
            return
        vm, host = self.current_vm(), self.current_host()
        if vm.kind == "incus":
            return self._edit_incus(vm, host, page)
        if vm.kind == proxmox.SCHEME:
            return self._edit_proxmox(vm, host, page)
        if vm.is_container:
            return self._edit_container(vm, host, page)

        def show(data):
            if self._dialog_open():
                return
            cfg, networks, limits, shares_limit, accel3d_problem = data
            dialog = SettingsDialog(self, cfg, networks, limits, session=host.session,
                                    active=vm.active, page=page, shares_limit=shares_limit,
                                    accel3d_problem=accel3d_problem, host=host, vm=vm)
            if dialog.exec():
                def save():
                    if cfg.is_qemu:
                        host.update_shares(cfg, dialog.shares)
                    for path in dialog.unplug:
                        host.unplug(vm.uuid, path)
                    return host.apply_config(vm.uuid, cfg, dialog.new_disks)
                self._run(tr("Save settings"), save, vm.key,
                          self._warn)

        def load():
            try:
                networks = host.networks()
            except Exception:  # controlador sin soporte de redes
                networks = []
            return (host.editable_config(vm.uuid), networks, host.host_limits(), host.shares_limit(),
                    host.accel3d_problem())
        self._run(tr("Open settings"), load, vm.key, show)

    def _edit_container(self, vm, host, page):
        def show(data):
            if self._dialog_open():
                return
            current, others, networks = data
            taken = {int(p.split(" ")[0]) for c in others for p in c.ports if "→" in p}
            dialog = ContainerSettingsDialog(self, current, taken, {c.name for c in others}, page, host.local, networks)
            if dialog.exec():
                new = dialog.settings()
                title = tr("Recreate") if new.rebuilds(current.settings) else tr("Save settings")
                if new.image != current.settings.image:  # puede tener que descargarla
                    self._run_task(title, save(new), partial(self._reconfigured, vm.uri, new.name), vm.key)
                else:
                    self._run(title, save(new), vm.key, partial(self._reconfigured, vm.uri, new.name))

        def save(new):
            def work(*report):
                fresh, old = host.reconfigure(vm.uuid, new, *report)
                return fresh, old and host.get(old)
            return work
        self._run(tr("Open settings"), lambda: (host.configuration(vm.uuid), [
            c for c in host.list_vms() if c.uuid != vm.uuid], _network_names(host)), vm.key, show)

    def _reconfigured(self, uri, name, result):
        fresh, old = result
        if not old:
            return self.toast.tell(tr("The settings of “{name}” were saved.", name=name))
        self.trash.put([old])
        self._want = (uri, fresh)
        self._trash_changed()
        self.toast.tell(tr("“{name}” was recreated. The previous one is in the trash.", name=name))

    def clone_vm(self):
        vm, host = self.current_vm(), self.current_host()

        def show(problem):
            if self._dialog_open():
                return
            dialog = CloneDialog(self, vm.name, problem)
            if vm.kind == proxmox.SCHEME:
                dialog.name.setValidator(name_edit().validator())
                dialog.name.setText(host_name(dialog.name.text()))
            if not dialog.exec():
                return
            name = dialog.name.text().strip()

            def cloned(uuid):
                self._want = (vm.uri, uuid)
                self.toast.tell(tr("“{name}” is ready.", name=name))
            if dialog.linked.isChecked():
                self._run(tr("Clone machine"), lambda: host.linked_clone(vm.uuid, name), vm.key, cloned)
            else:
                self._run_task(tr("Cloning “{name}”", name=vm.name),
                               lambda *report: host.clone(vm.uuid, name, *report), cloned)
        self._run(tr("Querying the machine"), lambda: host.linked_clone_problem(vm.uuid), on_done=show)

    def export_vm(self):
        vm, host = self.current_vm(), self.current_host()
        path = QFileDialog.getSaveFileName(self, tr("Export machine"), str(Path.home() / f"{exporter.file_name(vm.name)}.ova"),
                                           exporter.FILTER)[0]
        if not path:
            return
        path = path if path.lower().endswith(".ova") else path + ".ova"

        def done(notes):
            text = tr("“{name}” was exported to {path}.", name=vm.name, path=path)
            if notes:
                box = QMessageBox(QMessageBox.Information, tr("Export machine"), text, QMessageBox.Ok, self)
                box.setInformativeText("\n\n".join(notes))
                box.setAttribute(Qt.WA_DeleteOnClose)
                box.open()
            else:
                self.toast.tell(text)
        self._run_task(tr("Exporting “{name}”", name=vm.name), lambda *report: host.export(vm.uuid, path, *report), done,
                       vm.key)

    def delete_vm(self):
        self._ask_trash([self.current_vm()])

    def _ask_trash(self, vms):
        if not vms:
            return False
        if len(vms) > 1:
            text = trn("Move {count} item to the trash?", "Move {count} items to the trash?", len(vms))
        elif vms[0].is_container:
            text = tr("Move the container “{name}” to the trash?", name=vms[0].name)
        else:
            text = tr("Move the machine “{name}” to the trash?", name=vms[0].name)
        ok = self._confirm(tr("Move to trash"), text, self._names_of(vms) + tr(
            "Nothing is erased: it can be recovered from the trash."))
        if ok:
            self._to_trash(vms)
        return ok

    def _to_trash(self, vms):
        """Se oculta y queda intacta: se recupera al instante desde el aviso o la papelera."""
        self.trash.put(vms)
        self._trash_changed()
        keys = [v.key for v in vms]

        def undo():
            self.trash.restore(keys)
            self._trash_changed()
            self.go_to(keys[0])
        self.toast.tell(tr("“{name}” is in the trash", name=vms[0].name) if len(vms) == 1 else
                        trn("{count} item is in the trash", "{count} items are in the trash", len(vms)), tr("Undo"),
                        undo)

    def _trash_changed(self):
        for uri in self.groups:
            if uri in self._found:
                self._update_group(uri, self.trash.visible(uri, self._found[uri]))
        self._refreshed()

    def show_trash(self):
        dialog = TrashDialog(self, self.trash, self.hosts, self.label)
        dialog.changed.connect(lambda: (self._trash_changed(), self.refresh()))
        dialog.open()

    def _vms(self) -> list:
        return [v for i in self.items.values() if (v := i.data(0, VM_ROLE))]

    def _guard(self, starting, start):
        """Ejecuta start(), repartiendo antes los núcleos si VirtualBox y KVM van a coincidir."""
        vms, hosts = self._vms(), dict(self.hosts)
        self.coexist.prepare(hosts, vms)
        if not self.coexist.clash(hosts, vms, starting):
            return start()

        def ready(problems):
            if not problems:
                self._say_split([*(v for v in vms if v.active), *starting])
            if not problems or self._explain_clash(problems, self._rivals(vms), ask=True):
                start()
        self._run(tr("Sharing out processors"), lambda: self.coexist.protect(hosts, vms), on_done=ready)

    def _say_split(self, running):
        if RIVALS.keys() <= {v.kind for v in running}:  # si solo está abierta la ventana de VirtualBox, aún no es cierto
            self.statusBar().showMessage(SPLIT_TEXT, 15000)

    def _rivals(self, vms) -> list[str]:
        """Las encendidas que pueden chocar, con el programa al que pertenece cada una."""
        return [f"{v.name} ({self.label(v.uri)})" for v in vms if v.active and v.kind in RIVALS]

    def _explain_clash(self, problems, running, ask=False) -> bool:
        """Cuando no hay forma de separarlos: qué pasa, por qué y qué se puede hacer."""
        box = QMessageBox(QMessageBox.Warning, tr("VirtualBox and KVM at the same time"),
                          tr("VirtualBox and KVM may clash, and BoxEmu could not prevent it."), parent=self)
        box.setInformativeText(
            tr("Both use the same processor feature. If they meet on a core, a machine may freeze and lose whatever "
               "was not saved.\n\nBoxEmu assigns them different cores, but this time it was not possible:\n• ")
               + "\n• ".join(problems)
               + tr("\n\nWhat you can do:\n• First shut down the machines of one of the two programs. Running now:"
                     "\n    – ") + "\n    – ".join(running)
                + tr("\n• Use only one: File → Import machine copies the VirtualBox ones to KVM."))
        if not ask:
            box.addButton(tr("Got it"), QMessageBox.AcceptRole)
            box.setAttribute(Qt.WA_DeleteOnClose)
            box.open()
            return False
        anyway = box.addButton(tr("Start anyway"), QMessageBox.DestructiveRole)
        box.setDefaultButton(box.addButton(tr("Cancel"), QMessageBox.RejectRole))
        box.exec()
        return box.clickedButton() is anyway

    def _check_coexist(self):
        vms = self._vms()
        self.coexist.prepare(self.hosts, vms)
        if self._guarding or any(v.key in self._busy for v in vms) or \
                not (self.coexist.active or self.coexist.clash(self.hosts, vms)):
            return
        self._guarding, hosts = True, dict(self.hosts)

        def done(problems):
            self._guarding = False
            if problems == []:
                self._say_split([v for v in vms if v.active])
            elif problems and problems != self._clash_told:  # se explica una vez, no en cada sondeo
                self._explain_clash(problems, self._rivals(vms))
            if problems is not None:
                self._clash_told = problems
        run_async(lambda: self.coexist.check(hosts, vms), done, lambda exc: done([str(exc)]))

    def start_vm(self, console=True):
        if self.current_group():
            return self.start_group(self.current_group())
        paused = self.current_vm().state == PAUSED
        vm = self.current_vm()
        self._guard([] if paused else [vm], lambda: self._start_vm(vm, console, paused))

    def _start_vm(self, vm, console, paused):
        host = self.hosts[vm.uri]
        if vm.can is not None and not vm.is_container:  # abre la ventana de su propio programa
            return self._run(tr("Start"), lambda: host.start(vm.uuid, console), vm.key)

        def started(warnings):
            self._warn(warnings)
            if console and not paused and not vm.is_container:
                self.open_console(vm)
        self._run(tr("Start"), lambda: host.start(vm.uuid), vm.key, started)

    # --- Grupos ---------------------------------------------------------------------
    def move_to_group(self):
        self._ask_group([self.current_vm()])

    def _ask_group(self, vms):
        names = sorted((name for scope, name in self.folders if not scope), key=str.lower)
        now = self.sets.of(vms[0])[1]
        name, ok = QInputDialog.getItem(self, tr("Move to a group"), tr("Choose a group or type a new one:"), names,
                                        names.index(now) if now in names else 0, True)
        if ok and name.strip():
            self._drop(vms, name.strip())
            self.table.clear_checks()

    def new_group(self, vms=()):
        """Vacío, o con esas máquinas."""
        text = tr("Name of the group with {names}:", names=", ".join(v.name for v in vms)) if vms else tr("Name:")
        name, ok = QInputDialog.getText(self, tr("New group"), text)
        if not ok or not name.strip():
            return
        name = name.strip()
        if vms:
            self._drop(vms, name)
        else:
            self.sets.add(name)
            self._regrouped()
        self.set_view(LIST)
        if not vms:
            self._filter(Filter())  # con un filtro puesto, los grupos vacíos no se ven
            self.tree.select(self.folders["", name])

    def leave_group(self):
        self._drop([self.current_vm()], "")

    def rename_group(self, group):
        name, ok = QInputDialog.getText(self, tr("Rename group"), tr("Name:"), text=group[1])
        name = name.strip()
        if ok and name and name != group[1]:
            self.sets.rename(group[1], name, self.group_vms(group))
            self._regrouped()
            self.tree.select(self.folders["", name])

    def dissolve_group(self, group):
        self.sets.remove(group[1], self.group_vms(group))
        self._regrouped()

    def _regrouped(self):
        self._arrange()
        self._apply_filter()
        self._update_table()
        self._sync()

    def _drop(self, vms, name):
        """Cambia de grupo sin preguntar, y ofrece deshacerlo."""
        if why := self.sets.why_not(vms):
            return self.toast.tell(why)
        vms = [v for v in vms if self.sets.of(v)[1] != name]
        if not vms:
            return
        before = self.sets.move(vms, name)
        self._regrouped()

        def undo():
            self.sets.put_back(before)
            self._regrouped()
        what = vms[0].name if len(vms) == 1 else trn("{count} machine", "{count} machines", len(vms))
        self.toast.tell(tr("{what}: moved to “{group}”", what=what, group=name) if name else
                        tr("{what}: out of the group", what=what), tr("Undo"), undo)

    def _each_in_group(self, title, group, states, method, on_done=None):
        """Aplica una operación a las máquinas del grupo; un fallo no detiene al resto."""
        what = {"save_state": "save"}.get(method, method)
        vms = [v for v in self.group_vms(group) if v.state in states and self._can(v, what)]
        if method in ("shutdown", "reset") and vms and not self._confirm_stop(vms, method == "reset"):
            return
        self._each(title, vms, states, method, on_done)

    def _each(self, title, vms, states, method, on_done=None):
        vms, hosts = [v for v in vms if v.state in states and v.key not in self._busy], dict(self.hosts)

        def work():
            done, problems = [], []
            for vm in vms:
                try:
                    problems += [f"{vm.name}: {w}" for w in getattr(hosts[vm.uri], method)(vm.uuid) or []]
                    done.append(vm)
                except Exception as exc:  # se informa al final, junto con los demás
                    problems.append(f"{vm.name}: {explain(exc)}")
            return done, problems

        def finished(result):
            done, problems = result
            for vm in done if on_done else []:
                on_done(vm)
            if problems:
                self.banner.tell(tr("{title}: there were problems", title=title), "\n".join(problems))
        self._run(title, work, on_done=finished)

    def _several_entries(self, vms):
        """Lo que se puede hacer con todas. Se consulta otra vez al pulsar: pudieron cambiar."""
        each = lambda what: lambda: self._bulk(what, self._several())
        allowed = [self._allowed(v) for v in vms]
        found = []
        if any(v.state in (OFF, SAVED, CRASHED) and a["start"] for v, a in zip(vms, allowed)):
            found.append((tr("Start"), each("start")))
        if any(a["shutdown"] for a in allowed):
            found.append((tr("Shut down"), each("shutdown")))
        if not self.sets.why_not(vms):
            found.append((tr("Move to a group"), each("group")))
            if any(self.sets.of(v)[1] for v in vms):
                found.append((tr("Remove from group"), lambda: self._drop(self._several(), "")))
        if all(a["delete"] for a in allowed):
            found.append((tr("Move to trash"), each("trash")))
        return found

    def _bulk(self, what, vms):
        """Acción sobre varias: las marcadas en la tabla o las elegidas en la lista."""
        if what == "start":
            vms = [v for v in vms if self._can(v, "start")]
            self._guard([v for v in vms if not v.active],
                        lambda: self._each(tr("Start"), vms, (OFF, SAVED, CRASHED), "start"))
        elif what == "shutdown":
            vms = [v for v in vms if v.state == RUNNING and (v.can is None or "shutdown" in v.can)]
            if vms and self._confirm_stop(vms):
                self._each(tr("Shut down"), vms, (RUNNING,), "shutdown")
        elif what == "trash":
            if self._ask_trash([v for v in vms if self._allowed(v)["delete"]]):
                self.table.clear_checks()
        else:
            self._ask_group(vms)

    def start_group(self, group):
        self._guard([v for v in self.group_vms(group) if not v.active], lambda: self._start_group(group))

    def _start_group(self, group):
        self._each_in_group(tr("Start group"), group, (OFF, SAVED, CRASHED), "start",
                            lambda vm: self.open_console(vm) if vm.can is None else None)

    def open_console(self, vm=None):
        vm = vm or self.current_vm()
        folder = ""
        if vm.is_container and hasattr(self.hosts[vm.uri], "terminal_command"):
            try:
                command = self.hosts[vm.uri].terminal_command(vm.uuid)
                program, *args = command if WINDOWS else macos.terminal(command) if MACOS else ["x-terminal-emulator", "-e", *command]
            except Exception as exc:
                return QMessageBox.warning(self, tr("Terminal"), explain(exc))
        elif vm.can is not None:
            command = lambda: self.hosts[vm.uri].window_command(vm.uuid)
            return self._run(tr("View display"), command, vm.key, lambda c: c and QProcess.startDetached(c[0], c[1:], str(launcher.ROOT)))
        elif display.reachable(vm.uri) and (vm.config.graphics == "vnc" or vm.config.graphics == "spice" and own_viewer_available()):
            own = self.new_viewer.isChecked() or vm.config.graphics == "vnc" or not self.hosts[vm.uri].local  # la de GTK es solo para SPICE de aquí
            program, *args = launcher.command("qtviewer" if own else "viewer",
                                              "-c", vm.uri, vm.uuid, detached=True)
            folder = str(launcher.ROOT)
        elif vm.config.graphics:  # servidores remotos sin SSH, o sin spice-gtk
            if vm.config.graphics == "spice" and not own_viewer_available():
                self.statusBar().showMessage(tr("virt-viewer is used. For BoxEmu's own window install "
                                                "gir1.2-spiceclientgtk-3.0."), 15000)
            program, args = "virt-viewer", ["-c", vm.uri, "--uuid", vm.uuid]
            if self.hosts[vm.uri].local:
                args.insert(0, "--attach")
        else:  # contenedores y servidores sin gráficos: consola serie
            program = "x-terminal-emulator"
            args = ["-e", "virsh", "-c", vm.uri, "console", vm.uuid]
        if not shutil.which(program) or not QProcess.startDetached(program, args, folder)[0]:
            QMessageBox.warning(self, tr("View display"), tr("Could not open “{program}”. Is it installed?",
                                                             program=program))

    def _double_click(self, item, _column):
        if not item.data(0, VM_ROLE):
            return
        for key in ("show", "start"):
            if self.actions_[key].isEnabled():
                self.actions_[key].trigger()
                return

    def reset_vm(self):
        vm = self.current_vm()
        text = tr("Restart the container “{name}”?", name=vm.name) if vm.is_container else \
            tr("Force a restart of “{name}”?", name=vm.name)
        if self._confirm(tr("Restart"), text, "" if vm.is_container else tr("Unsaved data will be lost.")):
            self._simple(tr("Restart"), "reset", vm=vm)

    def shut_down_vm(self):
        vm = self.current_vm()
        if self._confirm_stop([vm]):
            self._simple(tr("Shut down"), "shutdown", vm=vm)

    def power_off_vm(self):
        vm = self.current_vm()
        text = tr("Force the container “{name}” to stop?", name=vm.name) if vm.is_container else \
            tr("Cut the power of “{name}”?", name=vm.name)
        if self._confirm(tr("Force shutdown"), text, tr("Unsaved data will be lost.")):
            self._simple(tr("Force shutdown"), "power_off", vm=vm)

    def discard_state(self):
        vm = self.current_vm()
        if self._confirm(tr("Discard"), tr("Discard the saved state of “{name}”?", name=vm.name),
                         tr("It is like cutting the power: unsaved data will be lost.")):
            self._simple(tr("Discard"), "discard_state", vm=vm)

    def change_media(self):
        vm = self.current_vm()
        drives = [d for d in vm.config.disks if d.removable]
        if not drives:
            QMessageBox.information(self, tr("Optical disc"), tr("This machine has no optical drive. Add one in "
                                                                 "Settings → Storage."))
            return
        drive = next((d for d in drives if d.device == "cdrom"), drives[0])
        if any(d.device == "floppy" for d in drives) and len(drives) > 1:
            texts = [drive_text(d) for d in drives]
            text, ok = QInputDialog.getItem(self, tr("Choose disk image"), tr("Drive:"), texts, 0, False)
            if not ok:
                return
            drive = drives[texts.index(text)]
        if drive.source:
            box = QMessageBox(QMessageBox.Question, tr("Optical disc"), tr("Inserted: {source}", source=drive.source),
                              parent=self)
            eject = box.addButton(tr("Eject"), QMessageBox.ActionRole)
            change = box.addButton(tr("Choose another…"), QMessageBox.ActionRole)
            box.addButton(tr("Cancel"), QMessageBox.RejectRole)
            box.exec()
            if box.clickedButton() is eject:
                self._simple(tr("Eject disc"), "change_media", drive.target, "", vm=vm)
            if box.clickedButton() is not change:
                return
        title, pattern = ((tr("Choose disk image"), FLOPPY_FILTER) if drive.device == "floppy" else
                          (tr("Choose ISO image"), ISO_FILTER))
        path = QFileDialog.getOpenFileName(self, title, "", pattern)[0]
        if path:
            self._simple(tr("Insert disc"), "change_media", drive.target, path, vm=vm)

    @staticmethod
    def _is_pod(vms) -> bool:
        return bool(vms) and all(v.is_container and getattr(v, "pod", "") and v.pod == v.group for v in vms)

    def _pod_entries(self, group):
        """Se le pide al pod entero: su contenedor interno, que no se enseña, guarda la red y los puertos."""
        host, name = self.hosts[group[0]], group[1]
        do = lambda title, action: lambda: self._run(title, lambda: host.pod_action(name, action), on_done=lambda _: self.refresh())

        def delete():
            if self._confirm(tr("Delete pod"), tr("Delete the pod “{name}” and its containers?", name=name),
                             "\n".join(v.name for v in self.group_vms(group)) + "\n\n" + tr(
                                 "Named volumes are kept. Whatever the containers saved outside their volumes is lost."), tr("Delete")):
                do(tr("Delete pod"), "delete")()
        return ((trc("containers", "Start all"), do(tr("Start group"), "start")),
                (trc("containers", "Shut down all"), do(tr("Shut down group"), "stop")),
                (tr("Restart all"), do(tr("Restart group"), "restart")), (None, None), (tr("Delete pod…"), delete))

    def _group_entries(self, group):
        each = lambda title, states, method: partial(self._each_in_group, title, group, states, method)
        vms = self.group_vms(group)
        if self._is_pod(vms):
            return self._pod_entries(group)
        if group[0]:  # lo define Compose
            project = self.projects.of(group, vms)
            entries = [(trc("containers", "Start all"), lambda: self.start_group(group)),
                       (trc("containers", "Shut down all"), each(tr("Shut down group"), (RUNNING, PAUSED), "shutdown")),
                       (tr("Restart all"), each(tr("Restart group"), (RUNNING,), "reset"))] if vms else []
            if not project.problem():
                do = lambda title, *orders: lambda: self._compose(title, project, *orders)
                if vms:
                    entries += [(None, None), (tr("Apply its file"), do(tr("Applying the file of “{name}”", name=project.name), compose.UP)),
                                (tr("Update images"), do(tr("Updating “{name}”", name=project.name), *compose.update_orders())),
                                (tr("Rebuild"), do(tr("Rebuilding “{name}”", name=project.name), compose.REBUILD)),
                                (tr("Delete containers…"), lambda: self._compose_down(project, vms))]
                else:
                    entries = [(tr("Create and start"), do(tr("Creating “{name}”", name=project.name), compose.UP))]
                entries += [(None, None), (tr("Edit files…"), lambda: self._project_window(project, vms, "files"))]
            if vms:
                entries += [] if not project.problem() else [(None, None)]
                entries += [(tr("View log…"), lambda: self._project_window(project, vms))]
            elif group in self.projects.known:
                entries += [(tr("Remove from the list"), lambda: (self.projects.forget(group), self._trash_changed()))]
            return tuple(entries)
        entries = [(tr("Start all"), lambda: self.start_group(group)),
                   (tr("Shut down all"), each(tr("Shut down group"), (RUNNING,), "shutdown"))] if vms else []
        if any(self._can(v, "save") for v in vms):
            entries.insert(1, (tr("Save state of all"), each(tr("Save group"), (RUNNING, PAUSED), "save_state")))
        return *entries, *([(None, None)] if entries else []), (tr("Rename group…"), lambda: self.rename_group(group)), \
            (tr("Ungroup"), lambda: self.dissolve_group(group))

    @staticmethod
    def _can(vm, what) -> bool:
        """Si su programa lo admite, en el estado que lo permita."""
        return vm.can is None or what in vm.can

    def _context_menu(self, pos):
        """pos: posición en la pantalla."""
        menu, item = QMenu(self), self.tree.only()
        if group := self.current_group():
            for text, slot in self._group_entries(group):
                menu.addAction(text, slot) if text else menu.addSeparator()
        elif several := self._several():
            for text, slot in self._several_entries(several):
                menu.addAction(text, slot)
        elif self.current_vm():
            menu = self.vm_menu
        else:
            menu.addAction(self.actions_["new_group"])
            if item and item.data(0, HOST_ROLE):
                if self.actions_["edit_connection"].isEnabled():
                    menu.addAction(self.actions_["edit_connection"])
                menu.addAction(self.actions_["rename_connection"])
                menu.addAction(self.actions_["disconnect"])
        menu.exec(pos)

    def _tree_menu(self, pos):
        if not self.tree.itemAt(pos):  # en el espacio libre, para crear un grupo
            self.tree.select(self.tree.topLevelItem(0))
        self._context_menu(self.tree.viewport().mapToGlobal(pos))

    def show_check(self):
        CheckDialog(self).open()

    def about(self):
        AboutDialog(self).open()
