"""Ventana principal: lista con detalle o tabla, e inicio con el resumen del equipo."""
import re
import shutil
import sys
import threading
from functools import partial
from pathlib import Path

from PySide6.QtCore import QProcess, QSettings, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QActionGroup, QColor, QDesktopServices, QFontDatabase, QIcon, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QFileDialog, QFrame, QHBoxLayout, QInputDialog, QLabel, QMainWindow,
                               QMenu, QMessageBox, QPlainTextEdit, QSplitter, QStackedWidget, QStyle,
                               QStyledItemDelegate, QTabWidget, QToolButton, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from ..backend import (CRASHED, OFF, PAUSED, RUNNING, SAVED, SESSION, STOPPING, SYSTEM, VM, Host,
                       explain)
from ..coexist import RIVALS, Coexist
from ..containers import DOCKER, PODMAN, is_container_uri, web_url
from ..external import LOOSE, VBOX
from ..hosts import detected, open_host
from ..importer import Cancelled
from ..system_check import own_viewer_available
from ..trash import Trash, default_path
from ..usage import Meter
from . import frame, theme
from .about import AboutDialog
from .check_dialog import CheckDialog
from .command_dialog import CommandDialog, plain
from .container_dialog import ContainerDialog
from .container_settings import ContainerSettingsDialog
from .details import DetailsView
from .icons import STATE_COLORS, draw_kind, engine_icon, icon, item_icon, kind_label
from .home import HomeView
from .hub_dialog import HubDialog
from .import_dialog import ImportDialog
from .media_dialog import MediaDialog
from .network_dialog import NetworkDialog
from .settings import SettingsDialog
from .snapshots import SnapshotsView
from .table_view import TableView, public_ports, show_load
from .tasks import on_ui, run_async
from .trash_dialog import TrashDialog
from .widgets import (ALL, CONTAINERS, MACHINES, ON, ActionBar, Banner, FilterBar, Gauge, TaskRow, Toast,
                      tool)
from .wizard import ISO_FILTER, ConnectionDialog, NewVMDialog

HOST_LABELS = {SESSION: "QEMU/KVM — usuario", SYSTEM: "QEMU/KVM — sistema",
               DOCKER: "Docker", PODMAN: "Podman — usuario",
               VBOX: "VirtualBox", LOOSE: "QEMU fuera de BoxEmu"}
VM_ROLE, HOST_ROLE, GROUP_ROLE = Qt.UserRole, Qt.UserRole + 1, Qt.UserRole + 2
POLL_MS = 2000

PREVIEW_LINES = 20
LIST, TABLE = 0, 1


def host_label(uri):
    return HOST_LABELS.get(uri, uri.partition("?")[0])


SPLIT_TEXT = ("VirtualBox y KVM están encendidos a la vez: se repartieron los procesadores para que no "
              "choquen.")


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
        super().__init__(windowTitle="BoxEmu — Administrador de máquinas virtuales")
        self.resize(1180, 740)
        self.settings = QSettings("boxemu", "boxemu")
        theme.setup(self.settings.value("theme", theme.SYSTEM))
        self._persist = uris is None
        saved = self.settings.value("connections") or [SESSION, SYSTEM]
        self.hosts: dict[str, Host] = {}
        self.groups: dict[str, QTreeWidgetItem] = {}
        self.items: dict[tuple, QTreeWidgetItem] = {}
        self._layouts: dict[str, list] = {}  # orden mostrado en cada conexión
        self._polling, self._busy = set(), set()
        self._shot_busy = self._log_busy = False
        self._snap_token = None
        self._ticks, self._guarding, self._clash_told = 0, False, []
        self.coexist = Coexist()
        self.meter, self.loads, self._measuring, self._equipment = Meter(), {}, set(), None

        self.trash = Trash(default_path() if self._persist else None)
        self._found: dict[str, list] = {}  # lo último consultado, con lo que está en la papelera
        self._tasks, self._closing, self._want = {}, False, None

        self._build_actions()
        self._build_ui()
        if uris is None:
            uris = [saved] if isinstance(saved, str) else saved
        for uri in uris:
            self._add_host(uri)
        if self._persist:
            self._offer_engines()
            self.set_view(self.settings.value("view", LIST, int))
            if geometry := self.settings.value("geometry"):
                self.restoreGeometry(geometry)
        self._sync()
        self.timer = QTimer(self, interval=POLL_MS)
        self.timer.timeout.connect(lambda: self.refresh(False))
        self.timer.start()
        self.refresh()

    # --- Construcción ----------------------------------------------------------
    def _action(self, key, text, slot, icon_name=None, shortcut=None):
        action = QAction(icon(icon_name) if icon_name else QIcon(), text, self)
        action.triggered.connect(lambda _=False: slot())
        if shortcut:
            action.setShortcut(shortcut)
        self.actions_[key] = action
        return action

    def _build_actions(self):
        self.actions_: dict[str, QAction] = {}
        a = self._action
        a("new", "Nueva", self.new_item, "new", "Ctrl+N")
        a("new_container", "Nuevo contenedor…", self.new_container, "new", "Ctrl+Shift+N")
        a("media_manager", "Discos e imágenes…", self.manage_media, "storage", "Ctrl+D")
        a("commands", "Buscar acción…", self.search_command, "preview", "Ctrl+K")
        a("networks", "Redes…", self.manage_networks, "network", "Ctrl+Shift+R")
        a("hub", "Buscar en Docker Hub…", self.search_hub, "show")
        a("import", "Importar máquina…", self.import_vm, "storage", "Ctrl+I")
        a("settings", "Configuración", self.edit_vm, "settings", "Ctrl+S")
        a("clone", "Clonar…", self.clone_vm, "clone", "Ctrl+O")
        a("delete", "Mover a la papelera", self.delete_vm, "delete", "Ctrl+R")
        a("trash", "Papelera…", self.show_trash, "delete")
        a("start", "Iniciar", self.start_vm, "start")
        a("headless", "Iniciar sin pantalla", partial(self.start_vm, False), "start")
        a("show", "Ver pantalla", self.open_console, "show")
        a("browse", "Abrir en el navegador", self.open_web, "show")
        a("pause", "Pausar", lambda: self._simple("Pausar", "pause"), "pause", "Ctrl+P")
        a("reset", "Reiniciar", self.reset_vm, "restore", "Ctrl+T")
        a("save", "Guardar estado", lambda: self._simple("Guardar estado", "save_state"), "storage")
        a("shutdown", "Apagar", lambda: self._simple("Apagar", "shutdown"), "stop", "Ctrl+H")
        a("poweroff", "Forzar apagado", self.power_off_vm, "delete", "Ctrl+F")
        a("discard", "Descartar estado guardado", self.discard_state, "discard", "Ctrl+J")
        a("media", "Cambiar disco óptico…", self.change_media, "cd")
        a("group", "Mover a un grupo…", self.move_to_group, "shares")
        a("ungroup", "Sacar del grupo", self.leave_group)
        a("connect", "Añadir conexión…", self.add_connection, "add")
        a("disconnect", "Quitar conexión", self.remove_connection)
        a("quit", "Salir", self.close, None, "Ctrl+Q")
        a("check", "Verificar equipo…", self.show_check, "system")
        a("about", "Acerca de BoxEmu", self.about)

        def menu(title, keys):
            m = self.menuBar().addMenu(title)
            for key in keys:
                m.addSeparator() if key is None else m.addAction(self.actions_[key])
            return m
        menu("&Archivo", ["commands", None, "import", "media_manager", "networks", "hub", "trash", None, "connect", "disconnect", None, "quit"])
        self.vm_menu = menu("&Máquina", [
            "new", "new_container", "settings", "clone", "delete", "group", "ungroup", None, "start", "headless", "show", "browse", None,
            "pause", "reset", "media", None, "save", "shutdown", "poweroff", "discard"])
        self._build_view_menu()
        menu("A&yuda", ["check", None, "about"])

    def _build_view_menu(self):
        menu = self.menuBar().addMenu("&Ver")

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
        self.view_actions = choices(((LIST, "Lista y detalle", "Ctrl+1"), (TABLE, "Tabla", "Ctrl+2")), LIST,
                                    self.set_view)
        menu.addSeparator()
        choices(((theme.SYSTEM, "Tema del sistema", None), (theme.LIGHT, "Tema claro", None),
                 (theme.DARK, "Tema oscuro", None)), self.settings.value("theme", theme.SYSTEM), self.set_theme)
        menu.addSeparator()
        self.integrated = QAction("Barra integrada", self, checkable=True)
        self.integrated.toggled.connect(self.set_integrated)
        menu.addAction(self.integrated)
        self.new_viewer = QAction("Usar el visor nuevo (en pruebas)", self, checkable=True)
        self.new_viewer.setChecked(self.settings.value("new_viewer", False, bool))
        self.new_viewer.setToolTip("Se aplica a las ventanas que abras a partir de ahora")
        self.new_viewer.toggled.connect(lambda on: self.settings.setValue("new_viewer", on))
        menu.addAction(self.new_viewer)

    def set_theme(self, mode):
        self.settings.setValue("theme", mode)
        theme.setup(mode)

    def set_integrated(self, on):
        self.frame.set_on(on)
        if self._persist:
            frame.remember(on)

    def set_view(self, view):
        view = TABLE if view == TABLE else LIST
        self.pages.setCurrentIndex(view)
        self.view_actions[view].setChecked(True)
        self.view_buttons[view].setChecked(True)
        if self._persist:
            self.settings.setValue("view", view)
        self._sync()

    def closeEvent(self, event):
        if self._tasks:  # cerrar ahora dejaría archivos a medias
            event.ignore()
            if not self._closing and self._confirm("Salir", "Hay copias en curso. ¿Cancelarlas y salir?"):
                self._closing = True
                for row, stop in list(self._tasks.values()):
                    stop.set()
                    row.stopping()
            return
        if self._persist:
            self.settings.setValue("geometry", self.saveGeometry())
        super().closeEvent(event)

    def _build_top(self):
        top = QFrame(objectName="topBar")
        row = QHBoxLayout(top)
        row.setContentsMargins(12, 8, 12, 8)
        new = tool("Nueva", slot=lambda: self.new_item(), primary=True, tip="Ctrl+N")
        kinds = QMenu(self)
        kinds.addAction("Máquina virtual…", lambda: self.new_vm())
        for key in ("new_container", "import"):
            kinds.addAction(self.actions_[key])
        new.setMenu(kinds)
        new.setPopupMode(QToolButton.MenuButtonPopup)
        for button in (new, tool("Redes", slot=self.manage_networks), tool("Discos e imágenes", slot=self.manage_media)):
            row.addWidget(button)
        row.addStretch()
        self.view_buttons = {}
        for view, text in ((LIST, "Lista"), (TABLE, "Tabla")):
            button = tool(text, slot=lambda v=view: self.set_view(v), tip=f"Ctrl+{view + 1}")
            button.setCheckable(True)
            button.setAutoExclusive(True)
            row.addWidget(button)
            self.view_buttons[view] = button
        self.view_buttons[LIST].setChecked(True)
        row.addSpacing(10)
        row.addWidget(tool("Buscar acción  Ctrl+K", slot=self.search_command))
        self.top_bar, self.top_row = top, row
        return top

    def _build_ui(self):
        self.tree = QTreeWidget(headerHidden=True, indentation=8, mouseTracking=True)
        self.tree.setItemDelegate(VMDelegate(self.tree))
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(
            lambda pos: self.tree.itemAt(pos) and self._context_menu(self.tree.viewport().mapToGlobal(pos)))
        home = QTreeWidgetItem(["Inicio"])
        home.setIcon(0, icon("home"))
        self.tree.addTopLevelItem(home)
        self.tree.setCurrentItem(home)
        self.tree.itemDoubleClicked.connect(self._double_click)

        self.details = DetailsView()
        self.details.edit_requested.connect(self.edit_vm)
        self.snaps = SnapshotsView()
        self.snaps.take.connect(lambda name, desc: self._simple(
            "Tomar instantánea", "take_snapshot", name, desc))
        self.snaps.restore.connect(lambda name: self._simple("Restaurar", "restore_snapshot", name))
        self.snaps.delete.connect(lambda name: self._simple("Eliminar", "delete_snapshot", name))
        self.log = QPlainTextEdit(readOnly=True, lineWrapMode=QPlainTextEdit.NoWrap)
        self.log.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.tabs = QTabWidget(documentMode=True)
        self.tabs.addTab(self.details, icon("notes"), "Detalles")
        self.tabs.addTab(self.snaps, icon("snapshot"), "Instantáneas")
        self.tabs.addTab(self.log, icon("general"), "Registro")
        self.tabs.currentChanged.connect(lambda *_: self._load_tab(force=True))

        self.head_icon, self.head_name = QLabel(), QLabel(objectName="title", textFormat=Qt.PlainText)
        self.head_state = QLabel(objectName="dim", textFormat=Qt.PlainText)
        self.action_bar = ActionBar(self.actions_)
        self.stop_button = self.action_bar.buttons["stop"]
        self.cpu, self.memory = Gauge("Procesador"), Gauge("Memoria")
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
        self.welcome = HomeView([
            ("Crear una máquina virtual", "Elige una ISO y se propone lo demás.", a["new"].icon(), lambda: self.new_vm()),
            ("Crear un contenedor", "Con una imagen de Docker o Podman.", a["new_container"].icon(),
             a["new_container"].trigger),
            ("Importar de VirtualBox o VMware", "Copia una máquina que ya tienes.", a["import"].icon(),
             a["import"].trigger),
            ("Añadir una conexión", "Otro equipo, Podman, LXC, Xen o bhyve.", a["connect"].icon(),
             a["connect"].trigger)])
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
        self.no_match = QLabel("Nada coincide con la búsqueda.", objectName="dim")
        self.no_match.hide()
        column.addWidget(self.no_match)
        column.addWidget(self.tree)
        self.trash_button = tool(slot=self.show_trash)
        column.addWidget(self.trash_button)
        split = QSplitter()
        split.addWidget(side)
        split.addWidget(self.right)
        split.setSizes([330, 850])
        split.setStretchFactor(1, 1)
        split.setCollapsible(0, False)

        self.table = TableView(self.actions_)
        self.table.chosen.connect(lambda key: self.tree.setCurrentItem(self.items[key]))
        self.table.opened.connect(lambda: self._double_click(self.tree.currentItem(), 0))
        self.table.menu_requested.connect(self._context_menu)
        self.table.bulk.connect(self._bulk)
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
        self.tree.currentItemChanged.connect(lambda *_: self._sync())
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
        self.place_row, self._place_entries = QHBoxLayout(), None
        layout.addWidget(self.home_title)
        layout.addWidget(self.home_text)
        layout.addLayout(self.place_row)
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
        while item := self.place_row.takeAt(0):
            if item.widget():
                item.widget().deleteLater()
        for n, (label, slot) in enumerate(e for e in entries if e[0]):
            self.place_row.addWidget(tool(label, slot=slot, primary=n == 0))
        self.place_row.addStretch()

    # --- Búsqueda -------------------------------------------------------------------
    def _matches(self, vm) -> bool:
        text, kind = self.filters[LIST].value()
        if kind == ON and not vm.active or kind == MACHINES and vm.is_container \
                or kind == CONTAINERS and not vm.is_container:
            return False
        where = plain(" ".join((vm.name, kind_label(vm.kind)[0], vm.group, vm.text, public_ports(vm),
                                getattr(vm, "image", ""))))
        return all(word in where for word in plain(text).split())

    def _filter(self, text, kind):
        for bar in self.filters:
            bar.set_value(text, kind)
        self._apply_filter()
        self._update_table()

    def _apply_filter(self):
        filtering, found = self.filters[LIST].value() != ("", ALL), False
        self.tree.topLevelItem(0).setHidden(filtering)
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
            self._filter("", ALL)
        self.tree.setCurrentItem(self.items[key])

    def search_command(self):
        """Todo lo que se puede hacer ahora, con su nombre."""
        commands = []
        for key in ("new_container", "import", "media_manager", "networks", "hub", "trash", "connect", "check", "quit"):
            action = self.actions_[key]
            commands.append((action.text().rstrip("…"), action.icon(), action.trigger))
        commands.insert(0, ("Nueva máquina virtual", self.actions_["new"].icon(), lambda: self.new_vm()))
        commands += [("Ver como lista", icon("notes"), lambda: self.set_view(LIST)),
                     ("Ver como tabla", icon("general"), lambda: self.set_view(TABLE)),
                     ("Usar tema claro", icon("display"), lambda: self.set_theme(theme.LIGHT)),
                     ("Usar tema oscuro", icon("display"), lambda: self.set_theme(theme.DARK))]

        def on(key, action):
            self.go_to(key)
            current = self.current_vm()
            if current and current.key == key and self.actions_[action].isEnabled():
                self.actions_[action].trigger()
        for vm in self._vms():
            allowed = self._allowed(vm)
            for action, text in (("start", "Reanudar" if vm.state == PAUSED else "Iniciar"),
                                 ("show", "Abrir terminal de" if vm.is_container else "Ver pantalla de"),
                                 ("browse", "Abrir en el navegador"), ("pause", "Pausar"), ("shutdown", "Apagar"),
                                 ("reset", "Reiniciar"), ("settings", "Configurar")):
                if allowed[action]:
                    commands.append((f"{text} {vm.name}", item_icon(vm), partial(on, vm.key, action)))
            commands.append((f"Ir a {vm.name}", item_icon(vm), partial(self.go_to, vm.key)))
        CommandDialog(self, commands).open()

    def open_web(self):
        QDesktopServices.openUrl(QUrl(web_url(self.current_vm())))

    # --- Conexiones y sondeo -----------------------------------------------------
    def _add_host(self, uri):
        if uri in self.hosts:
            return
        self.hosts[uri] = open_host(uri)
        group = self.groups[uri] = QTreeWidgetItem([host_label(uri)])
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

    def add_connection(self):
        dialog = ConnectionDialog(self)
        if dialog.exec():
            self._add_host(dialog.uri.text().strip())
            self._save_hosts()
            self.refresh()

    def remove_connection(self):
        item = self.tree.currentItem()
        uri = item.data(0, HOST_ROLE) if item else None
        if not uri:
            return
        del self.hosts[uri]
        self.items = {k: v for k, v in self.items.items() if k[0] != uri}
        self._layouts.pop(uri, None)
        self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(self.groups.pop(uri)))
        self._save_hosts()
        self._sync()

    def refresh(self, now=True):
        # Un sondeo por conexión: un servidor remoto lento no frena a los demás.
        self._ticks += 1
        if self._ticks % 2 == 1 and self.isVisible():
            self._equipment = self.meter.equipment()
        for uri, host in self.hosts.items():
            if uri in self._polling or self._ticks % getattr(host, "interval", 1) and not now:
                continue
            self._polling.add(uri)
            if self._ticks % 2 == 1:
                self._measure(uri, host)
            run_async(host.list_vms, partial(self._polled, uri), partial(self._poll_failed, uri))

    def _measure(self, uri, host):
        if uri in self._measuring or not self.isVisible() or self.isMinimized():
            return
        self._measuring.add(uri)

        def done(found=None):
            self._measuring.discard(uri)
            self.loads = {k: v for k, v in self.loads.items() if k[0] != uri} | (found or {})
            self._show_loads()
        run_async(lambda: self.meter.read(host), done, lambda _: done())  # sin datos no se muestra

    def _show_loads(self):
        vm = self.current_vm()
        load = self.loads.get(vm.key) if vm else None
        limits = self.hosts[vm.uri].limits if vm else None
        total = limits.memory * 2**20 if limits else self._equipment.memory_total if self._equipment else 0
        show_load(self.cpu, self.memory, vm, load, total)
        self.table.show_load(vm, load, total)
        if self.pages.currentIndex() == TABLE:
            self._update_table()
        elif self.right.currentWidget() is self.welcome:
            self._show_home()

    def _show_home(self):
        self.welcome.show_state(self._vms(), self.loads, self._equipment)

    def _poll_failed(self, uri, exc):
        self._polling.discard(uri)
        if uri in self.groups:
            self._update_group(uri, [])
            self.groups[uri].setText(0, f"{host_label(uri)} (sin conexión)")
            self.groups[uri].setToolTip(0, f"{uri}\n{exc}")
            self._refreshed()

    def _polled(self, uri, vms):
        self._polling.discard(uri)
        if uri in self.groups:
            self.groups[uri].setText(0, host_label(uri))
            self.groups[uri].setToolTip(0, uri)
            self._found[uri] = vms
            self._update_group(uri, self.trash.visible(uri, vms))
            self._check_coexist()
            self._refreshed()

    def _refreshed(self):
        if self._want in self.items:
            self._want, key = None, self._want
            self.go_to(key)
        count = len(self.trash.items)
        self.trash_button.setText(f"Papelera ({count})")
        self.trash_button.setVisible(bool(count))
        self._apply_filter()
        self._update_table()
        self._sync()

    def _update_group(self, uri, vms):
        self._arrange(uri, vms)
        for vm in vms:
            item = self.items[vm.key]
            old = item.data(0, VM_ROLE)
            if vm.active and not (old and old.active) and vm.has_forwards:
                # También cubre máquinas iniciadas fuera de BoxEmu.
                run_async(partial(self.hosts[uri].sync_forwards, vm.uuid), self._warn)
            if vm.can is None and vm.config.answers and self._ticks % 5 == 0 and vm.key not in self._busy:
                run_async(partial(self.hosts[uri].finish_unattended, vm.uuid), partial(self._installed, vm.name),
                          lambda exc: self.statusBar().showMessage(str(exc), 8000))
            if old != vm:
                item.setData(0, VM_ROLE, vm)
                item.setIcon(0, item_icon(vm))

    def _installed(self, name, finished):
        if finished:
            self.statusBar().showMessage(f"«{name}» ya está instalada; se borró su disco de respuestas.", 15000)

    def _arrange(self, uri, vms):
        """Coloca las máquinas: primero los grupos y luego las sueltas."""
        layout = sorted(((vm.group, vm.key) for vm in vms),
                        key=lambda e: (not e[0], e[0].lower()))  # estable: respeta el nombre
        if layout == self._layouts.get(uri):
            return
        self._layouts[uri] = layout
        root, current = self.groups[uri], self.tree.currentItem()
        selected = (current.data(0, VM_ROLE).key if current and current.data(0, VM_ROLE)
                    else current.data(0, GROUP_ROLE) if current else None)
        closed = {root.child(i).data(0, GROUP_ROLE) for i in range(root.childCount())
                  if root.child(i).data(0, GROUP_ROLE) and not root.child(i).isExpanded()}
        self.tree.blockSignals(True)
        for item in root.takeChildren():
            item.takeChildren()
        for key in [k for k in self.items if k[0] == uri and k not in {e[1] for e in layout}]:
            del self.items[key]
        folders = {}
        for name, key in layout:
            parent = root
            if name:
                if name not in folders:
                    parent = folders[name] = QTreeWidgetItem([name])
                    parent.setIcon(0, icon("shares"))
                    parent.setData(0, GROUP_ROLE, (uri, name))
                    root.addChild(parent)
                    parent.setExpanded((uri, name) not in closed)
                parent = folders[name]
            parent.addChild(self.items.setdefault(key, QTreeWidgetItem()))
        target = self.items.get(selected) or next(
            (f for f in folders.values() if f.data(0, GROUP_ROLE) == selected), None)
        if target:
            self.tree.setCurrentItem(target)
        self.tree.blockSignals(False)

    def current_group(self) -> tuple[str, str] | None:
        item = self.tree.currentItem()
        return item.data(0, GROUP_ROLE) if item else None

    def group_vms(self, group) -> list[VM]:
        uri, name = group
        vms = [i.data(0, VM_ROLE) for k, i in self.items.items() if k[0] == uri]
        return [vm for vm in vms if vm and vm.group == name]

    def current_vm(self) -> VM | None:
        item = self.tree.currentItem()
        return item.data(0, VM_ROLE) if item else None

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
            "settings": stopped or live, "clone": stopped and qemu, "delete": stopped or state == SAVED,
            "start": stopped or state in (SAVED, PAUSED), "headless": stopped or state == SAVED,
            "show": state == RUNNING if box else live, "pause": state == RUNNING,
            "reset": live,
            "save": state in (RUNNING, PAUSED),
            "shutdown": state == RUNNING, "poweroff": live, "discard": state == SAVED,
            "media": qemu and (live or stopped),
            "group": state is not None, "ungroup": bool(state and vm.group)}
        if vm and vm.can is not None:
            enabled = {key: value and key in vm.can for key, value in enabled.items()}
        elif not qemu:
            enabled |= {"reset": False, "save": False}  # LXC y otros de libvirt no lo admiten
        return {key: bool(value) for key, value in enabled.items()} | {"browse": bool(state and vm and web_url(vm))}

    def _sync(self):
        """Pone acciones y panel derecho de acuerdo con la selección."""
        vm = self.current_vm()
        enabled, busy = self._allowed(vm), bool(vm) and vm.key in self._busy
        state = vm.state if vm and not busy else None
        box = bool(vm) and vm.is_container
        for key, value in enabled.items():
            self.actions_[key].setEnabled(value)
        self.actions_["start"].setText("Reanudar" if state == PAUSED else "Iniciar")
        self.actions_["show"].setText("Abrir terminal" if box else "Ver pantalla")
        group = self.current_group()
        if group:
            self.actions_["start"].setEnabled(
                any(v.state in (OFF, SAVED, CRASHED) for v in self.group_vms(group)))
        item = self.tree.currentItem()
        self.actions_["disconnect"].setEnabled(bool(item and item.data(0, HOST_ROLE)))
        for button in self.snaps.buttons.values():
            button.setEnabled(state is not None)
        self.table.select(vm.key if vm else None)
        self.table.show_current(vm, busy)
        if vm is None:
            if item and item.data(0, HOST_ROLE):
                self._show_place(item.text(0), item.toolTip(0), [
                    ("Volver a consultar", self.refresh), ("Quitar conexión", self.remove_connection)])
            elif group:
                vms = self.group_vms(group)
                states = [v.text for v in vms]
                self._show_place(f"Grupo «{group[1]}»", f"Total: {len(vms)}  ·  " + "  ·  ".join(
                    f"{s}: {states.count(s)}" for s in dict.fromkeys(states)), self._group_entries(group))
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
        self.tabs.setTabVisible(1, vm.is_qemu)
        self.details.show_vm(vm, self.hosts[vm.uri].limits)
        self._show_loads()
        if self.pages.currentIndex() == LIST:
            self._load_tab()
        self._take_preview(vm)

    def _take_preview(self, vm):
        table = self.pages.currentIndex() == TABLE
        if vm.state != RUNNING or self._shot_busy or not (table or self.tabs.currentWidget() is self.details) \
                or not (vm.is_container or (vm.config.video if vm.can is None else "show" in vm.can)):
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
        if self.tabs.currentWidget() is self.snaps:
            token = (vm.key, vm.snapshots, vm.state)
            if force or token != self._snap_token:
                self._snap_token = token
                run_async(lambda: host.snapshots(vm.uuid), partial(self._show_snapshots, vm),
                          lambda exc: self.statusBar().showMessage(str(exc), 8000))
        elif self.tabs.currentWidget() is self.log and not self._log_busy and (
                force or vm.is_container or self.log.property("vm") != vm.key):
            self._log_busy = True

            def show(text):
                self._log_busy = False
                current = self.current_vm()
                if not current or current.key != vm.key:
                    return self._load_tab()  # se eligió otra mientras tanto
                bar, same = self.log.verticalScrollBar(), self.log.property("vm") == vm.key
                self.log.setProperty("vm", vm.key)
                if same and text == self.log.toPlainText():
                    return
                place = bar.value() if same and bar.value() < bar.maximum() else None
                self.log.setPlainText(text)
                bar.setValue(bar.maximum() if place is None else place)
            run_async(lambda: host.log_text(vm), show, lambda exc: show(str(exc)))

    def _show_snapshots(self, vm, snaps):
        current = self.current_vm()
        if current and current.key == vm.key:
            self.snaps.show_snapshots(vm, snaps)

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

    def _run_task(self, title, work, on_done):
        """Trabajo largo: work(progreso, cancelado). No bloquea la ventana ni la máquina."""
        stop, token = threading.Event(), object()
        row = TaskRow(title, lambda: (stop.set(), row.stopping()))
        self.task_box.addWidget(row)
        self._tasks[token] = (row, stop)

        def finish():
            del self._tasks[token]
            row.hide()
            row.deleteLater()
            if self._closing and not self._tasks:
                self.close()
            self.refresh()

        def done(result):
            finish()
            on_done(result)

        def failed(exc):
            finish()
            if isinstance(exc, Cancelled):
                self.toast.tell("Se canceló y se borró lo que estaba a medias.")
            else:
                self.banner.tell(f"{title}: no se pudo", explain(exc))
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
            actions.append((f"Iniciar la red «{network[1]}» y reintentar", lambda: self._run(
                "Iniciar red", fix, key, lambda _: (self.go_to(key), self.start_vm()))))
        elif vm and vm.is_container and "settings" in vm.can and re.search(
                r"port is already allocated|address already in use", str(exc)):
            actions.append(("Cambiar puertos…", lambda: (self.set_view(LIST), self.go_to(key), self.edit_vm("ports"))))
        elif vm:
            actions.append(("Ver registro", lambda: (self.set_view(LIST), self.go_to(key),
                                                     self.tabs.setCurrentWidget(self.log))))
        self.banner.tell(f"{title}: no se pudo" + (f" con «{vm.name}»" if vm else ""), explain(exc), *actions)

    def _simple(self, title, method, *args, on_done=None):
        vm, host = self.current_vm(), self.current_host()
        self._run(title, lambda: getattr(host, method)(vm.uuid, *args), vm.key, on_done)

    def _warn(self, warnings):
        if warnings:
            self.statusBar().showMessage(" ".join(warnings), 15000)

    def _confirm(self, title, text):
        return QMessageBox.question(self, title, text, defaultButton=QMessageBox.No) == QMessageBox.Yes

    # --- Acciones --------------------------------------------------------------------
    def new_item(self):
        """«Nueva» crea lo mismo que lo seleccionado: máquina o contenedor."""
        item = self.tree.currentItem()
        while item and item.parent():
            item = item.parent()
        uri = item.data(0, HOST_ROLE) if item else None
        return self.new_container(uri) if uri and is_container_uri(uri) else self.new_vm()

    def manage_media(self):
        dialog = MediaDialog(self, list(self.hosts.values()), host_label)
        dialog.create_vm.connect(self.new_vm)
        dialog.create_container.connect(lambda image: self.new_container(image=image))
        dialog.open()

    def manage_networks(self):
        NetworkDialog(self, list(self.hosts.values()), host_label).open()

    def search_hub(self):
        host = next((h for u, h in self.hosts.items() if is_container_uri(u)), None)
        if not host:
            return self.new_container()  # explica qué falta
        dialog = HubDialog(self, host)
        dialog.finished.connect(lambda _: dialog.choice and (
            self.new_container(host.uri, dialog.choice) if dialog.create else
            self.statusBar().showMessage(f"Se descargó {dialog.choice}", 15000)))
        dialog.open()

    def new_container(self, prefer=None, image=""):
        hosts = sorted((h for u, h in self.hosts.items() if is_container_uri(u)),
                       key=lambda h: h.uri != prefer)
        if not hosts:
            QMessageBox.information(self, "Nuevo contenedor", "Primero añade Docker o Podman en "
                                    "Archivo → Añadir conexión.")
            return

        def probe():
            ready, problem = [], None
            for h in hosts:
                try:
                    ready.append((h, host_label(h.uri), h.images(), h.list_vms(), h.volumes()))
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
        self._run("Consultando los contenedores", probe, on_done=show)

    def new_vm(self, iso=""):
        hosts = [h for h in self.hosts.values() if h.can_create]

        def probe():
            ready, failed = [], []
            for h in hosts:
                try:
                    guests = h.guests()
                    if guests:
                        ready.append((h, host_label(h.uri), guests, h.pool_space(), h.machine()))
                except Exception:  # sin conexión: no se ofrece en el asistente
                    failed.append(host_label(h.uri))
            return ready, failed

        def show(result):
            if self._dialog_open():
                return
            ready, failed = result
            if failed:
                self.statusBar().showMessage(f"No disponible: {', '.join(failed)}", 15000)
            if not ready:
                QMessageBox.warning(self, "Nueva máquina", "No hay ninguna conexión QEMU disponible.")
                return
            names = {uri: {v.name: v.key in self.trash.items for v in vms} for uri, vms in self._found.items()}
            dialog = NewVMDialog(self, ready, names, any(is_container_uri(u) for u in self.hosts))
            dialog.switched.connect(self.new_container)
            if iso:
                dialog.iso.edit.setText(iso)

            def create():
                host, spec = dialog.result_spec()

                def created(vm):
                    self._want = vm.key
                    self.refresh()
                    if dialog.start_now:
                        self._guard([vm], lambda: self._start_vm(vm, True, False))
                self._run("Crear máquina", lambda: host.get(host.create(spec)), on_done=created)
            dialog.accepted.connect(create)
            dialog.open()
        self._run("Consultando conexiones", probe, on_done=show)

    def import_vm(self):
        host = next((h for h in self.hosts.values() if h.can_import), None)
        if not host:
            QMessageBox.information(self, "Importar máquina", "Para importar, añade la conexión "
                                    "«QEMU/KVM — usuario» de este equipo.")
            return

        def show(limits):
            if self._dialog_open():
                return
            dialog = ImportDialog(self, host, limits)
            dialog.finished.connect(lambda _: self.refresh())
            dialog.open()
        self._run("Consultando el equipo", host.host_limits, on_done=show)

    @staticmethod
    def _dialog_open() -> bool:
        """Mientras se consultaban los datos pudo abrirse otro: dos a la vez bloquearían la ventana."""
        return QApplication.activeModalWidget() is not None

    def edit_vm(self, page="general"):
        if not self.actions_["settings"].isEnabled():
            return
        vm, host = self.current_vm(), self.current_host()
        if vm.is_container:
            return self._edit_container(vm, host, page)

        def show(data):
            if self._dialog_open():
                return
            cfg, networks, limits = data
            dialog = SettingsDialog(self, cfg, networks, limits, session=host.session,
                                    active=vm.active, page=page)
            if dialog.exec():
                def save():
                    if cfg.is_qemu:
                        host.update_shares(cfg, dialog.shares)
                    return host.apply_config(vm.uuid, cfg, dialog.new_disks)
                self._run("Guardar configuración", save, vm.key,
                          self._warn)

        def load():
            try:
                networks = host.networks()
            except Exception:  # controlador sin soporte de redes
                networks = []
            return host.editable_config(vm.uuid), networks, host.host_limits()
        self._run("Abrir configuración", load, vm.key, show)

    def _edit_container(self, vm, host, page):
        def show(data):
            if self._dialog_open():
                return
            current, others = data
            taken = {int(p.split(" ")[0]) for c in others for p in c.ports if "→" in p}
            dialog = ContainerSettingsDialog(self, current, taken, {c.name for c in others}, page)
            if dialog.exec():
                new = dialog.settings()
                title = "Crear de nuevo" if new.rebuilds(current.settings) else "Guardar configuración"
                self._run(title, save(new), vm.key, partial(self._reconfigured, vm.uri, new.name))

        def save(new):
            def work():
                fresh, old = host.reconfigure(vm.uuid, new)
                return fresh, old and host.get(old)
            return work
        self._run("Abrir configuración", lambda: (host.configuration(vm.uuid), [
            c for c in host.list_vms() if c.uuid != vm.uuid]), vm.key, show)

    def _reconfigured(self, uri, name, result):
        fresh, old = result
        if not old:
            return self.toast.tell(f"Se guardó la configuración de «{name}».")
        self.trash.put([old])
        self._want = (uri, fresh)
        self._trash_changed()
        self.toast.tell(f"«{name}» se creó de nuevo. El anterior está en la papelera.")

    def clone_vm(self):
        vm, host = self.current_vm(), self.current_host()
        name, ok = QInputDialog.getText(self, "Clonar máquina", "Nombre del clon completo:",
                                        text=f"{vm.name} clon")
        if ok and name.strip():
            def cloned(uuid):
                self._want = (vm.uri, uuid)
                self.toast.tell(f"«{name.strip()}» está lista.")
            self._run_task(f"Clonando «{vm.name}»", lambda progress, cancelled: host.clone(
                vm.uuid, name.strip(), progress, cancelled), cloned)

    def delete_vm(self):
        self._to_trash([self.current_vm()])

    def _to_trash(self, vms):
        """Se oculta y queda intacta: se recupera al instante desde el aviso o la papelera."""
        self.trash.put(vms)
        self._trash_changed()
        keys = [v.key for v in vms]

        def undo():
            self.trash.restore(keys)
            self._trash_changed()
            self.go_to(keys[0])
        self.toast.tell(f"«{vms[0].name}» está en la papelera" if len(vms) == 1 else
                        f"{len(vms)} elementos están en la papelera", "Deshacer", undo)

    def _trash_changed(self):
        for uri in self.groups:
            if uri in self._found:
                self._update_group(uri, self.trash.visible(uri, self._found[uri]))
        self._refreshed()

    def show_trash(self):
        dialog = TrashDialog(self, self.trash, self.hosts, host_label)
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
                self.statusBar().showMessage(SPLIT_TEXT, 15000)
            if not problems or self._explain_clash(problems, self._rivals(vms), ask=True):
                start()
        self._run("Repartiendo procesadores", lambda: self.coexist.protect(hosts, vms), on_done=ready)

    @staticmethod
    def _rivals(vms) -> list[str]:
        """Las encendidas que pueden chocar, con el programa al que pertenece cada una."""
        return [f"{v.name} ({host_label(v.uri)})" for v in vms if v.active and v.kind in RIVALS]

    def _explain_clash(self, problems, running, ask=False) -> bool:
        """Cuando no hay forma de separarlos: qué pasa, por qué y qué se puede hacer."""
        box = QMessageBox(QMessageBox.Warning, "VirtualBox y KVM a la vez",
                          "VirtualBox y KVM pueden chocar, y BoxEmu no pudo evitarlo.", parent=self)
        box.setInformativeText(
            "Los dos usan la misma función del procesador. Si coinciden en un núcleo, una máquina puede "
            "congelarse y perder lo que no haya guardado.\n\nBoxEmu les asigna núcleos distintos, pero esta "
            "vez no fue posible:\n• " + "\n• ".join(problems) + "\n\nQué puedes hacer:\n"
            "• Apagar antes las máquinas de uno de los dos programas. Encendidas ahora:\n    – " + "\n    – ".join(running) + "\n"
            "• Usar solo uno: Archivo → Importar máquina copia las de VirtualBox a KVM.")
        if not ask:
            box.addButton("Entendido", QMessageBox.AcceptRole)
            box.setAttribute(Qt.WA_DeleteOnClose)
            box.open()
            return False
        anyway = box.addButton("Iniciar de todos modos", QMessageBox.DestructiveRole)
        box.setDefaultButton(box.addButton("Cancelar", QMessageBox.RejectRole))
        box.exec()
        return box.clickedButton() is anyway

    def _check_coexist(self):
        vms = self._vms()
        if self._guarding or any(v.key in self._busy for v in vms) or \
                not (self.coexist.active or self.coexist.clash(self.hosts, vms)):
            return
        self._guarding, hosts = True, dict(self.hosts)

        def done(problems):
            self._guarding = False
            if problems == []:
                self.statusBar().showMessage(SPLIT_TEXT, 15000)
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
            return self._run("Iniciar", lambda: host.start(vm.uuid, console), vm.key)

        def started(warnings):
            self._warn(warnings)
            if console and not paused and not vm.is_container:
                self.open_console(vm)
        self._run("Iniciar", lambda: host.start(vm.uuid), vm.key, started)

    # --- Grupos ---------------------------------------------------------------------
    def move_to_group(self):
        self._ask_group([self.current_vm()])

    def _ask_group(self, vms):
        host, uuids = self.hosts[vms[0].uri], [v.uuid for v in vms]
        names = sorted({name for name, _ in self._layouts.get(host.uri, []) if name}, key=str.lower)
        current = names.index(vms[0].group) if vms[0].group in names else 0
        name, ok = QInputDialog.getItem(self, "Mover a un grupo",
                                        "Elige un grupo o escribe uno nuevo:", names, current, True)
        if ok and name.strip():
            self._run("Mover a un grupo", lambda: host.set_group(uuids, name),
                      vms[0].key if len(vms) == 1 else None, lambda _: self.table.clear_checks())

    def leave_group(self):
        vm, host = self.current_vm(), self.current_host()
        self._run("Sacar del grupo", lambda: host.set_group([vm.uuid], ""), vm.key)

    def rename_group(self, group):
        name, ok = QInputDialog.getText(self, "Renombrar grupo", "Nombre:", text=group[1])
        if ok and name.strip():
            self._regroup(group, name)

    def _regroup(self, group, name):
        host, uuids = self.hosts[group[0]], [v.uuid for v in self.group_vms(group)]
        self._run("Actualizar grupo", lambda: host.set_group(uuids, name))

    def _each_in_group(self, title, group, states, method, on_done=None):
        """Aplica una operación a las máquinas del grupo; un fallo no detiene al resto."""
        self._each(title, self.group_vms(group), states, method, on_done)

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
                self.banner.tell(f"{title}: hubo problemas", "\n".join(problems))
        self._run(title, work, on_done=finished)

    def _bulk(self, what):
        """Acción sobre las filas marcadas en la tabla."""
        keys = set(self.table.checked())
        vms = [v for v in self._vms() if v.key in keys]
        if what == "start":
            self._guard([v for v in vms if not v.active],
                        lambda: self._each("Iniciar", vms, (OFF, SAVED, CRASHED), "start"))
        elif what == "shutdown":
            self._each("Apagar", [v for v in vms if v.can is None or "shutdown" in v.can], (RUNNING,), "shutdown")
        elif what == "trash":
            self.table.clear_checks()
            self._to_trash([v for v in vms if self._allowed(v)["delete"]])
        else:
            self._ask_group(vms)

    def start_group(self, group):
        self._guard([v for v in self.group_vms(group) if not v.active], lambda: self._start_group(group))

    def _start_group(self, group):
        containers = any(v.can is not None for v in self.group_vms(group))
        self._each_in_group("Iniciar grupo", group, (OFF, SAVED, CRASHED), "start",
                            None if containers else self.open_console)

    def open_console(self, vm=None):
        vm = vm or self.current_vm()
        folder = ""
        if vm.is_container:
            try:
                args = ["-e", *self.hosts[vm.uri].terminal_command(vm.uuid)]
            except Exception as exc:
                return QMessageBox.warning(self, "Terminal", explain(exc))
            program = "x-terminal-emulator"
        elif vm.can is not None:
            command = lambda: self.hosts[vm.uri].window_command(vm.uuid)
            return self._run("Ver pantalla", command, vm.key, lambda c: QProcess.startDetached(c[0], c[1:]))
        elif vm.config.graphics == "spice" and self.hosts[vm.uri].local and own_viewer_available():
            program, args = sys.executable, ["-m", "boxemu.qtviewer" if self.new_viewer.isChecked() else "boxemu.viewer", "-c", vm.uri, vm.uuid]
            folder = str(Path(__file__).parents[2])
        elif vm.config.graphics:  # VNC, servidores remotos o sin spice-gtk
            if vm.config.graphics == "spice" and not own_viewer_available():
                self.statusBar().showMessage("Se usa virt-viewer. Para la ventana de BoxEmu "
                                             "instala gir1.2-spiceclientgtk-3.0.", 15000)
            program, args = "virt-viewer", ["-c", vm.uri, "--uuid", vm.uuid]
            if self.hosts[vm.uri].local:
                args.insert(0, "--attach")
        else:  # contenedores y servidores sin gráficos: consola serie
            program = "x-terminal-emulator"
            args = ["-e", "virsh", "-c", vm.uri, "console", vm.uuid]
        if not shutil.which(program) or not QProcess.startDetached(program, args, folder)[0]:
            QMessageBox.warning(self, "Ver pantalla", f"No se pudo abrir «{program}». ¿Está instalado?")

    def _double_click(self, item, _column):
        if not item.data(0, VM_ROLE):
            return
        for key in ("show", "start"):
            if self.actions_[key].isEnabled():
                self.actions_[key].trigger()
                return

    def reset_vm(self):
        question = (f"¿Reiniciar el contenedor «{self.current_vm().name}»?"
                    if self.current_vm().is_container else
                    "¿Reiniciar de golpe? Se perderán los datos no guardados.")
        if self._confirm("Reiniciar", question):
            self._simple("Reiniciar", "reset")

    def power_off_vm(self):
        question = ("¿Detener de golpe el contenedor? Se perderán los datos no guardados."
                    if self.current_vm().is_container else
                    "¿Cortar la energía? Se perderán los datos no guardados.")
        if self._confirm("Apagar", question):
            self._simple("Apagar", "power_off")

    def discard_state(self):
        if self._confirm("Descartar", "¿Descartar el estado guardado? Equivale a cortar la energía."):
            self._simple("Descartar", "discard_state")

    def change_media(self):
        drives = [d for d in self.current_vm().config.disks if d.device == "cdrom"]
        if not drives:
            QMessageBox.information(self, "Disco óptico", "Esta máquina no tiene unidad óptica. "
                                    "Añádela en Configuración → Almacenamiento.")
            return
        drive = drives[0]
        if drive.source:
            box = QMessageBox(QMessageBox.Question, "Disco óptico", f"Insertado: {drive.source}",
                              parent=self)
            eject = box.addButton("Expulsar", QMessageBox.ActionRole)
            change = box.addButton("Elegir otro…", QMessageBox.ActionRole)
            box.addButton("Cancelar", QMessageBox.RejectRole)
            box.exec()
            if box.clickedButton() is eject:
                self._simple("Expulsar disco", "change_media", drive.target, "")
            if box.clickedButton() is not change:
                return
        path = QFileDialog.getOpenFileName(self, "Elegir imagen ISO", "", ISO_FILTER)[0]
        if path:
            self._simple("Insertar disco", "change_media", drive.target, path)

    def _group_entries(self, group):
        each = lambda title, states, method: partial(self._each_in_group, title, group, states, method)
        vms = self.group_vms(group)
        if any(v.is_container for v in vms):  # lo define Compose
            return (("Iniciar todos", lambda: self.start_group(group)),
                    ("Apagar todos", each("Apagar grupo", (RUNNING, PAUSED), "shutdown")),
                    ("Reiniciar todos", each("Reiniciar grupo", (RUNNING,), "reset")))
        entries = (("Iniciar todas", lambda: self.start_group(group)),
                   ("Guardar estado de todas", each("Guardar grupo", (RUNNING, PAUSED), "save_state")),
                   ("Apagar todas", each("Apagar grupo", (RUNNING,), "shutdown")))
        if any(v.can is not None for v in vms):
            return entries
        return *entries, (None, None), ("Renombrar grupo…", lambda: self.rename_group(group)), \
            ("Deshacer grupo", lambda: self._regroup(group, ""))

    def _context_menu(self, pos):
        """pos: posición en la pantalla."""
        menu = QMenu(self)
        if group := self.current_group():
            for text, slot in self._group_entries(group):
                menu.addAction(text, slot) if text else menu.addSeparator()
        elif self.current_vm():
            menu = self.vm_menu
        else:
            menu.addAction(self.actions_["disconnect"])
        menu.exec(pos)

    def show_check(self):
        CheckDialog(self).open()

    def about(self):
        AboutDialog(self).open()
