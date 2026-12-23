"""Ventana principal: lista de máquinas a la izquierda, detalles a la derecha."""
import shutil
import sys
from functools import partial
from pathlib import Path

from PySide6.QtCore import QProcess, QSettings, QSize, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QFontDatabase, QIcon, QPainter
from PySide6.QtWidgets import (QCheckBox, QCommandLinkButton, QFileDialog, QInputDialog, QLabel, QMainWindow, QMenu,
                               QMessageBox, QPlainTextEdit, QSplitter, QStackedWidget, QStyle,
                               QStyledItemDelegate, QTabWidget, QToolBar, QToolButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from ..backend import (CRASHED, OFF, PAUSED, RUNNING, SAVED, SESSION, STOPPING, SYSTEM, VM, Host,
                       explain)
from ..containers import DOCKER, PODMAN, available_engines
from ..hosts import open_host
from ..system_check import own_viewer_available
from .check_dialog import CheckDialog
from .details import DetailsView
from .icons import STATE_COLORS, draw_kind, engine_icon, icon, item_icon
from .import_dialog import ImportDialog
from .settings import SettingsDialog
from .snapshots import SnapshotsView
from .tasks import run_async
from .wizard import ISO_FILTER, ConnectionDialog, NewVMWizard

HOST_LABELS = {SESSION: "QEMU/KVM — usuario", SYSTEM: "QEMU/KVM — sistema",
               DOCKER: "Docker", PODMAN: "Podman — usuario"}
VM_ROLE, HOST_ROLE, GROUP_ROLE = Qt.UserRole, Qt.UserRole + 1, Qt.UserRole + 2
POLL_MS = 2000

STYLE = """
#section { border: 1px solid palette(mid); border-radius: 6px; background: palette(base); }
#sectionTitle { font-weight: bold; border: none; }
#homeTitle { font-size: 20pt; }
#tile { font-size: 12pt; padding: 12px; }
#preview { background: #101418; color: #c8d0d8; border-radius: 4px; font-weight: bold; }
"""


def host_label(uri):
    return HOST_LABELS.get(uri, uri.partition("?")[0])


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
        if selected:
            painter.fillRect(option.rect, palette.highlight())
        r = option.rect.adjusted(6, 6, -6, -6)
        index.data(Qt.DecorationRole).paint(painter, r.x(), r.y(), 40, 40)
        text = r.adjusted(50, 0, 0, 0)
        painter.setPen(palette.highlightedText().color() if selected else palette.text().color())
        font = painter.font()
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(text, Qt.AlignTop, painter.fontMetrics().elidedText(
            vm.name, Qt.ElideRight, text.width()))
        font.setBold(False)
        painter.setFont(font)
        limit = draw_kind(painter, vm.kind, text.right(), text.bottom()) - text.x() - 22
        painter.drawText(text.adjusted(16, 0, 0, 0), Qt.AlignBottom,
                         painter.fontMetrics().elidedText(vm.text, Qt.ElideRight, limit))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(STATE_COLORS[vm.state]))
        painter.drawEllipse(text.x(), text.bottom() - 13, 10, 10)
        painter.restore()


class MainWindow(QMainWindow):
    def __init__(self, uris=None):
        super().__init__(windowTitle="BoxEmu — Administrador de máquinas virtuales")
        self.resize(1040, 700)
        self.setStyleSheet(STYLE)
        self.settings = QSettings("boxemu", "boxemu")
        self._persist = uris is None
        saved = self.settings.value("connections") or [SESSION, SYSTEM]
        self.hosts: dict[str, Host] = {}
        self.groups: dict[str, QTreeWidgetItem] = {}
        self.items: dict[tuple, QTreeWidgetItem] = {}
        self._layouts: dict[str, list] = {}  # orden mostrado en cada conexión
        self._polling, self._busy = set(), set()
        self._shot_busy = self._log_busy = False
        self._snap_token = None

        self._build_actions()
        self._build_ui()
        if uris is None:
            uris = [saved] if isinstance(saved, str) else saved
        for uri in uris:
            self._add_host(uri)
        if self._persist:
            self._offer_engines()
        self._sync()
        self.timer = QTimer(self, interval=POLL_MS)
        self.timer.timeout.connect(self.refresh)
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
        a("new", "Nueva", self.new_vm, "new", "Ctrl+N")
        a("import", "Importar máquina…", self.import_vm, "storage", "Ctrl+I")
        a("settings", "Configuración", self.edit_vm, "settings", "Ctrl+S")
        a("clone", "Clonar…", self.clone_vm, "clone", "Ctrl+O")
        a("delete", "Eliminar…", self.delete_vm, "delete", "Ctrl+R")
        a("start", "Iniciar", self.start_vm, "start")
        a("headless", "Iniciar sin pantalla", partial(self.start_vm, False), "start")
        a("show", "Mostrar", self.open_console, "show")
        a("pause", "Pausar", lambda: self._simple("Pausar", "pause"), "pause", "Ctrl+P")
        a("reset", "Reiniciar", self.reset_vm, "restore", "Ctrl+T")
        a("save", "Guardar estado", lambda: self._simple("Guardar estado", "save_state"), "storage")
        a("shutdown", "Apagado ACPI", lambda: self._simple("Apagar", "shutdown"), "stop", "Ctrl+H")
        a("poweroff", "Apagar de golpe", self.power_off_vm, "delete", "Ctrl+F")
        a("discard", "Descartar", self.discard_state, "discard", "Ctrl+J")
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
        menu("&Archivo", ["import", None, "connect", "disconnect", None, "quit"])
        self.vm_menu = menu("&Máquina", [
            "new", "settings", "clone", "delete", "group", "ungroup", None, "start", "headless", "show", None,
            "pause", "reset", "media", None, "save", "shutdown", "poweroff", "discard"])
        menu("A&yuda", ["check", None, "about"])

        bar = QToolBar(movable=False, iconSize=QSize(36, 36))
        bar.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.addToolBar(bar)
        for key in ("new", "settings", "discard", "start", "show"):
            bar.addAction(self.actions_[key])
        start_button = bar.widgetForAction(self.actions_["start"])
        drop = QMenu(self)
        drop.addAction(self.actions_["headless"])
        start_button.setMenu(drop)
        start_button.setPopupMode(QToolButton.MenuButtonPopup)
        self.stop_button = QToolButton(text="Cerrar", icon=icon("stop"))
        self.stop_button.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.stop_button.setPopupMode(QToolButton.InstantPopup)
        stop = QMenu(self)
        for key in ("save", "shutdown", "poweroff"):
            stop.addAction(self.actions_[key])
        self.stop_button.setMenu(stop)
        bar.addWidget(self.stop_button)

    def _build_ui(self):
        self.tree = QTreeWidget(headerHidden=True, indentation=8)
        self.tree.setItemDelegate(VMDelegate(self.tree))
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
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

        self.welcome = self._build_home()
        self.right = QStackedWidget()
        self.right.addWidget(self.welcome)
        self.right.addWidget(self.tabs)
        split = QSplitter()
        split.addWidget(self.tree)
        split.addWidget(self.right)
        split.setSizes([280, 760])
        split.setStretchFactor(1, 1)
        self.setCentralWidget(split)
        self.tree.currentItemChanged.connect(lambda *_: self._sync())
        self.statusBar()

    def _build_home(self):
        """Página de inicio con accesos grandes, como en VMware Player."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(40, 36, 40, 36)
        layout.setSpacing(14)
        self.home_title = QLabel(objectName="homeTitle", textFormat=Qt.PlainText)
        self.home_text = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        layout.addWidget(self.home_title)
        layout.addWidget(self.home_text)
        for key, title, text in (
                ("new", "Crear una máquina virtual",
                 "Elige una ISO y el asistente propone memoria, discos y dispositivos."),
                ("import", "Importar de VirtualBox o VMware",
                 "Copia una máquina que ya tienes (.ova, .ovf, .vbox o .vmx)."),
                ("connect", "Añadir una conexión",
                 "Administra QEMU/KVM, LXC, Xen o bhyve, en este equipo o por SSH.")):
            tile = QCommandLinkButton(title, text, objectName="tile")
            tile.setIcon(self.actions_[key].icon())
            tile.setIconSize(QSize(40, 40))
            tile.clicked.connect(self.actions_[key].trigger)
            layout.addWidget(tile)
        layout.addStretch()
        return page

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
        """Añade Docker y Podman la primera vez que se detectan; si se quitan, no vuelven."""
        offered = self.settings.value("engines") or []
        offered = [offered] if isinstance(offered, str) else list(offered)
        new = [uri for uri in available_engines() if uri not in offered]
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

    def refresh(self):
        # Un sondeo por conexión: un servidor remoto lento no frena a los demás.
        for uri, host in self.hosts.items():
            if uri in self._polling:
                continue
            self._polling.add(uri)
            run_async(host.list_vms, partial(self._polled, uri), partial(self._poll_failed, uri))

    def _poll_failed(self, uri, exc):
        self._polling.discard(uri)
        if uri in self.groups:
            self._update_group(uri, [])
            self.groups[uri].setText(0, f"{host_label(uri)} (sin conexión)")
            self.groups[uri].setToolTip(0, f"{uri}\n{exc}")
            self._sync()

    def _polled(self, uri, vms):
        self._polling.discard(uri)
        if uri in self.groups:
            self.groups[uri].setText(0, host_label(uri))
            self.groups[uri].setToolTip(0, uri)
            self._update_group(uri, vms)
            self._sync()

    def _update_group(self, uri, vms):
        self._arrange(uri, vms)
        for vm in vms:
            item = self.items[vm.key]
            old = item.data(0, VM_ROLE)
            if vm.active and not (old and old.active) and vm.has_forwards:
                # También cubre máquinas iniciadas fuera de BoxEmu.
                run_async(partial(self.hosts[uri].sync_forwards, vm.uuid), self._warn)
            if old != vm:
                item.setData(0, VM_ROLE, vm)
                item.setIcon(0, item_icon(vm))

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

    def _sync(self):
        """Pone acciones y panel derecho de acuerdo con la selección."""
        vm = self.current_vm()
        state = vm.state if vm and vm.key not in self._busy else None
        qemu = bool(vm) and vm.is_qemu
        box = bool(vm) and vm.is_container
        live = state in (RUNNING, PAUSED, STOPPING)
        stopped = state in (OFF, CRASHED)
        enabled = {
            "settings": (stopped or live) and not box, "clone": stopped and qemu, "delete": stopped or state == SAVED,
            "start": stopped or state in (SAVED, PAUSED), "headless": (stopped or state == SAVED) and not box,
            "show": state == RUNNING if box else live, "pause": state == RUNNING,
            "reset": live and (qemu or box),
            "save": qemu and state in (RUNNING, PAUSED),
            "shutdown": state == RUNNING, "poweroff": live, "discard": state == SAVED,
            "media": qemu and (live or stopped),
            "group": state is not None and not box,
            "ungroup": bool(state and vm.group) and not box}
        for key, value in enabled.items():
            self.actions_[key].setEnabled(value)
        self.actions_["start"].setText("Reanudar" if state == PAUSED else "Iniciar")
        for key, machine, container in (("show", "Mostrar", "Terminal"),
                                        ("shutdown", "Apagado ACPI", "Detener"),
                                        ("poweroff", "Apagar de golpe", "Detener de golpe")):
            self.actions_[key].setText(container if box else machine)
        self.stop_button.setEnabled(live)
        group = self.current_group()
        if group:
            self.actions_["start"].setEnabled(
                any(v.state in (OFF, SAVED, CRASHED) for v in self.group_vms(group)))
        item = self.tree.currentItem()
        self.actions_["disconnect"].setEnabled(bool(item and item.data(0, HOST_ROLE)))
        for button in self.snaps.buttons.values():
            button.setEnabled(state is not None)
        if vm is None:
            self.right.setCurrentWidget(self.welcome)
            if item and item.data(0, HOST_ROLE):
                self.home_title.setText(item.text(0))
                self.home_text.setText(item.toolTip(0))
            elif group:
                vms = self.group_vms(group)
                self.home_title.setText(f"Grupo «{group[1]}»")
                states = [v.text for v in vms]
                text = f"Total: {len(vms)}  ·  " + "  ·  ".join(
                    f"{s}: {states.count(s)}" for s in dict.fromkeys(states))
                if self.actions_["start"].isEnabled():
                    text += "\n\nPulsa «Iniciar» para encender las que no lo están."
                self.home_text.setText(text)
            else:
                self.home_title.setText("Te damos la bienvenida a BoxEmu")
                self.home_text.setText("Selecciona una máquina de la lista para ver sus detalles; "
                                       "con doble clic se inicia.")
            return
        self.snaps._update_buttons() if state else None
        self.right.setCurrentWidget(self.tabs)
        self.tabs.setTabVisible(1, qemu)
        self.details.show_vm(vm)
        self._load_tab()
        self._take_preview(vm)

    def _take_preview(self, vm):
        if vm.state != RUNNING or self._shot_busy or self.tabs.currentWidget() is not self.details \
                or not (vm.is_container or vm.config.video):
            return
        self._shot_busy = True

        def done(data=b""):
            self._shot_busy = False
            if data:
                show(vm.key, data)
        host = self.hosts[vm.uri]
        show, work = ((self.details.set_usage, host.usage) if vm.is_container
                      else (self.details.set_preview, host.screenshot))
        run_async(lambda: work(vm.uuid), done, lambda _: done())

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
            QMessageBox.critical(self, title, explain(exc))
        run_async(work, done, failed)

    def _simple(self, title, method, *args, on_done=None):
        vm, host = self.current_vm(), self.current_host()
        self._run(title, lambda: getattr(host, method)(vm.uuid, *args), vm.key, on_done)

    def _warn(self, warnings):
        if warnings:
            self.statusBar().showMessage(" ".join(warnings), 15000)

    def _confirm(self, title, text):
        return QMessageBox.question(self, title, text) == QMessageBox.Yes

    # --- Acciones --------------------------------------------------------------------
    def new_vm(self):
        hosts = [h for h in self.hosts.values() if h.can_create]

        def probe():
            ready, failed = [], []
            for h in hosts:
                try:
                    guests = h.guests()
                    if guests:
                        ready.append((h, host_label(h.uri), guests, h.pools(), h.host_limits()))
                except Exception:  # sin conexión: no se ofrece en el asistente
                    failed.append(host_label(h.uri))
            return ready, failed

        def show(result):
            ready, failed = result
            if failed:
                self.statusBar().showMessage(f"No disponible: {', '.join(failed)}", 15000)
            if not ready:
                QMessageBox.warning(self, "Nueva máquina", "No hay ninguna conexión QEMU disponible.")
                return
            wizard = NewVMWizard(self, ready)
            if wizard.exec():
                host, spec = wizard.result_spec()
                self._run("Crear máquina", lambda: host.create(spec))
        self._run("Consultando conexiones", probe, on_done=show)

    def import_vm(self):
        host = next((h for h in self.hosts.values() if h.can_import), None)
        if not host:
            QMessageBox.information(self, "Importar máquina", "Para importar, añade la conexión "
                                    "«QEMU/KVM — usuario» de este equipo.")
            return

        def show(limits):
            dialog = ImportDialog(self, host, limits)
            dialog.finished.connect(lambda _: self.refresh())
            dialog.open()
        self._run("Consultando el equipo", host.host_limits, on_done=show)

    def edit_vm(self, page="general"):
        if not self.actions_["settings"].isEnabled():
            return
        vm, host = self.current_vm(), self.current_host()

        def show(data):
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

    def clone_vm(self):
        vm = self.current_vm()
        name, ok = QInputDialog.getText(self, "Clonar máquina", "Nombre del clon completo:",
                                        text=f"{vm.name} clon")
        if ok and name.strip():
            self._simple("Clonar", "clone", name.strip())

    def _delete_container(self, vm, host):
        box = QMessageBox(QMessageBox.Warning, "Eliminar contenedor",
                          f"¿Eliminar el contenedor «{vm.name}» de {host_label(vm.uri)}?", parent=self)
        text = "Se pierde lo que haya guardado fuera de sus volúmenes. La imagen no se borra."
        if vm.group:
            text += f"\n\nEs del proyecto «{vm.group}»: Compose puede volver a crearlo."
        box.setInformativeText(text)
        check = QCheckBox("Borrar también sus volúmenes sin nombre (no se puede deshacer)")
        box.setCheckBox(check)
        remove = box.addButton("Eliminar", QMessageBox.DestructiveRole)
        box.setDefaultButton(box.addButton("Cancelar", QMessageBox.RejectRole))
        box.exec()
        if box.clickedButton() is remove:
            volumes = check.isChecked()
            self._run("Eliminar", lambda: host.delete(vm.uuid, volumes), vm.key)

    def delete_vm(self):
        vm, host = self.current_vm(), self.current_host()
        if vm.is_container:
            return self._delete_container(vm, host)

        def ask(disks):
            box = QMessageBox(QMessageBox.Warning, "Eliminar máquina",
                              f"¿Eliminar «{vm.name}» de {host_label(vm.uri)}?", parent=self)
            check = QCheckBox("Borrar también sus discos (no se puede deshacer)")
            if disks:
                box.setInformativeText("Discos:\n" + "\n".join(disks))
                box.setCheckBox(check)
            remove = box.addButton("Eliminar", QMessageBox.DestructiveRole)
            box.setDefaultButton(box.addButton("Cancelar", QMessageBox.RejectRole))
            box.exec()
            if box.clickedButton() is remove:
                with_disks = check.isChecked()
                self._run("Eliminar", lambda: host.delete(vm.uuid, with_disks), vm.key, leftovers)

        def leftovers(paths):
            if paths:
                QMessageBox.warning(self, "Eliminar máquina",
                                    "No se pudieron borrar estos discos:\n" + "\n".join(paths))
        self._run("Consultar discos", lambda: host.removable_disks(vm.uuid), vm.key, ask)

    def start_vm(self, console=True):
        if self.current_group():
            return self.start_group(self.current_group())
        paused = self.current_vm().state == PAUSED
        vm = self.current_vm()

        def started(warnings):
            self._warn(warnings)
            if console and not paused and not vm.is_container:
                self.open_console(vm)
        self._simple("Iniciar", "start", on_done=started)

    # --- Grupos ---------------------------------------------------------------------
    def move_to_group(self):
        vm, host = self.current_vm(), self.current_host()
        names = sorted({name for name, _ in self._layouts.get(vm.uri, []) if name}, key=str.lower)
        current = names.index(vm.group) if vm.group in names else 0
        name, ok = QInputDialog.getItem(self, "Mover a un grupo",
                                        "Elige un grupo o escribe uno nuevo:", names, current, True)
        if ok and name.strip():
            self._run("Mover a un grupo", lambda: host.set_group([vm.uuid], name), vm.key)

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
        host = self.hosts[group[0]]
        vms = [v for v in self.group_vms(group) if v.state in states and v.key not in self._busy]

        def work():
            done, problems = [], []
            for vm in vms:
                try:
                    problems += [f"{vm.name}: {w}" for w in getattr(host, method)(vm.uuid) or []]
                    done.append(vm)
                except Exception as exc:  # se informa al final, junto con los demás
                    problems.append(f"{vm.name}: {explain(exc)}")
            return done, problems

        def finished(result):
            done, problems = result
            for vm in done if on_done else []:
                on_done(vm)
            if problems:
                QMessageBox.warning(self, title, "\n\n".join(problems))
        self._run(title, work, on_done=finished)

    def start_group(self, group):
        containers = any(v.is_container for v in self.group_vms(group))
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
        elif vm.config.graphics == "spice" and self.hosts[vm.uri].local and own_viewer_available():
            program, args = sys.executable, ["-m", "boxemu.viewer", "-c", vm.uri, vm.uuid]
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
            QMessageBox.warning(self, "Mostrar", f"No se pudo abrir «{program}». ¿Está instalado?")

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

    def _context_menu(self, pos):
        if self.tree.itemAt(pos):
            if group := self.current_group():
                each = lambda title, states, method: partial(
                    self._each_in_group, title, group, states, method)
                if any(v.is_container for v in self.group_vms(group)):  # el grupo lo define Compose
                    entries = (("Iniciar todos", lambda: self.start_group(group)),
                               ("Detener todos", each("Detener grupo", (RUNNING, PAUSED), "shutdown")),
                               ("Reiniciar todos", each("Reiniciar grupo", (RUNNING,), "reset")))
                else:
                    entries = (("Iniciar todas", lambda: self.start_group(group)),
                               ("Guardar estado de todas",
                                each("Guardar grupo", (RUNNING, PAUSED), "save_state")),
                               ("Enviar apagado a todas", each("Apagar grupo", (RUNNING,), "shutdown")),
                               (None, None),
                               ("Renombrar grupo…", lambda: self.rename_group(group)),
                               ("Deshacer grupo", lambda: self._regroup(group, "")))
                menu = QMenu(self)
                for text, slot in entries:
                    menu.addAction(text, slot) if text else menu.addSeparator()
                menu.exec(self.tree.viewport().mapToGlobal(pos))
            elif self.current_vm():
                self.vm_menu.exec(self.tree.viewport().mapToGlobal(pos))
            else:
                menu = QMenu(self)
                menu.addAction(self.actions_["disconnect"])
                menu.exec(self.tree.viewport().mapToGlobal(pos))

    def show_check(self):
        CheckDialog(self).open()

    def about(self):
        QMessageBox.about(self, "BoxEmu", "BoxEmu 0.1 — prueba de concepto\n\nInterfaz al estilo "
                          "VirtualBox para los hipervisores de libvirt.\n"
                          "No está afiliado a Oracle ni a VirtualBox.")
