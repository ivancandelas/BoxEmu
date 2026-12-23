"""Gestor de redes de libvirt y de Docker/Podman."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
                               QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout)

from .. import networks
from ..backend import explain
from ..containers import is_container_uri
from ..networks import BRIDGE, HELP, HOST_ONLY, INTERNAL, KINDS, NAT, ROUTED, NetworkSpec
from .icons import engine_icon, icon
from .tasks import run_async
from .wizard import warning_label


class NetworkForm(QDialog):
    """Crear una red, o editar una de libvirt. hosts: [(host, etiqueta)]."""

    def __init__(self, parent, hosts, known, edit=None):
        super().__init__(parent, windowTitle=f"Editar la red «{edit.name}»" if edit else "Nueva red")
        self.setMinimumWidth(520)
        self.hosts, self.edit, self._subnet_touched = hosts, edit, bool(edit)
        self.taken = networks.taken_subnets(known, edit.key if edit else None)
        self.host, self.name, self.kind = QComboBox(), QLineEdit(), QComboBox()
        for host, label in hosts:
            self.host.addItem(engine_icon(host.uri), label)
        self.help = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.subnet, self.device = QLineEdit(), QComboBox()
        self.dhcp = QCheckBox("Asignar direcciones automáticamente (DHCP)", checked=True)
        self.autostart = QCheckBox("Iniciar con el equipo", checked=True)
        self.device.addItems(networks.host_bridges())
        self.warning = warning_label()
        self.form = QFormLayout()
        for label, widget in (("Conexión:", self.host), ("Nombre:", self.name), ("Tipo:", self.kind),
                              ("", self.help), ("Subred:", self.subnet), ("Puente:", self.device),
                              ("", self.dhcp), ("", self.autostart)):
            self.form.addRow(label, widget)
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = box.button(QDialogButtonBox.Ok)
        self.ok.setText("Guardar" if edit else "Crear")
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(self.form)
        layout.addWidget(self.warning)
        layout.addStretch()
        layout.addWidget(box)
        self._host_changed()
        if edit:
            self.host.setEnabled(False)
            self.name.setText(edit.name)
            self.name.setEnabled(False)
            self.kind.setCurrentIndex(self.kind.findData(edit.kind))
            self.subnet.setText(edit.subnet)
            self.dhcp.setChecked(bool(edit.dhcp))
            self.autostart.setChecked(edit.autostart)
            if edit.kind == BRIDGE:
                if self.device.findText(edit.device) < 0:
                    self.device.addItem(edit.device)
                self.device.setCurrentText(edit.device)
        self.host.currentIndexChanged.connect(self._host_changed)
        self.kind.currentIndexChanged.connect(self._sync)
        self.name.textChanged.connect(self._sync)
        self.subnet.textEdited.connect(lambda: setattr(self, "_subnet_touched", True))
        self.subnet.textChanged.connect(self._sync)
        self._sync()

    def _docker(self):
        return is_container_uri(self.hosts[self.host.currentIndex()][0].uri)

    def _host_changed(self, *_):
        kinds = [NAT, INTERNAL] if self._docker() else [NAT, HOST_ONLY, INTERNAL, BRIDGE]
        if self.edit and self.edit.kind == ROUTED:
            kinds.append(ROUTED)
        self.kind.clear()
        for kind in kinds:
            self.kind.addItem(KINDS[kind], kind)
        self._sync()

    def _sync(self, *_):
        kind, docker = self.kind.currentData(), self._docker()
        if kind is None:
            return  # se está rellenando la lista
        self.help.setText("Solo se comunican entre sí, sin internet." if docker and kind == INTERNAL
                          else HELP.get(kind, ""))
        ranged = kind != BRIDGE and (docker or kind != INTERNAL)
        self.form.setRowVisible(self.subnet, ranged)
        self.form.setRowVisible(self.dhcp, ranged and not docker)
        self.form.setRowVisible(self.device, kind == BRIDGE)
        self.form.setRowVisible(self.autostart, not docker)
        self.subnet.setPlaceholderText("La elige Docker" if docker else "192.168.150.0/24")
        if ranged and not self._subnet_touched:
            self.subnet.setText("" if docker else networks.suggest_subnet(self.taken))
        spec = self.spec()
        problem = spec.problem(self.taken)
        if not problem and ranged and not docker and not spec.subnet:
            problem = "Escribe la subred."
        if kind == BRIDGE and not self.device.count():
            problem = "Este equipo no tiene ningún puente. Hay que crearlo antes en la configuración de red del sistema."
        self.ok.setEnabled(not problem)
        self.warning.setText(problem)
        self.warning.setVisible(bool(problem and spec.name))

    def spec(self) -> NetworkSpec:
        return NetworkSpec(self.name.text().strip(), self.kind.currentData(), self.subnet.text().strip()
                           if self.form.isRowVisible(self.subnet) else "", self.dhcp.isChecked(),
                           self.device.currentText(), self.autostart.isChecked())


class NetworkDialog(QDialog):
    def __init__(self, parent, hosts, label):
        super().__init__(parent, windowTitle="Redes")
        self.resize(960, 560)
        self.hosts, self.label = [h for h in hosts if hasattr(h, "network_list")], label
        self.items, self.busy = [], False
        self.filter = QLineEdit(placeholderText="Filtrar por nombre, subred o quien la usa", clearButtonEnabled=True)
        self.filter.textChanged.connect(self._filter)
        self.tree = QTreeWidget(rootIsDecorated=False, sortingEnabled=True, alternatingRowColors=True)
        self.tree.setHeaderLabels(["Nombre", "Tipo", "Subred", "Estado", "Usada por", "Conexión"])
        for column, width in enumerate((210, 110, 140, 90, 220)):
            self.tree.setColumnWidth(column, width)
        self.tree.sortByColumn(5, Qt.AscendingOrder)
        self.tree.itemSelectionChanged.connect(self._sync)
        self.buttons, bar = {}, QHBoxLayout()
        for key, image, text, slot in (
                ("new", "add", "Nueva…", self._new), ("edit", "settings", "Editar…", self._edit),
                ("toggle", "start", "Iniciar", self._toggle), ("join", "network", "Conectar contenedor…", self._join),
                ("leave", "discard", "Desconectar…", self._leave), ("delete", "delete", "Eliminar…", self._delete)):
            button = QPushButton(icon(image), text, autoDefault=False)
            button.clicked.connect(lambda _=False, s=slot: s())
            self.buttons[key] = button
            bar.addWidget(button)
        bar.addStretch()
        self.details = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.status = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        box = QDialogButtonBox(QDialogButtonBox.Close)
        box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(self.filter)
        layout.addLayout(bar)
        layout.addWidget(self.tree, 1)
        for widget in (self.details, self.status, box):
            layout.addWidget(widget)
        self.reload()

    # --- Lista -----------------------------------------------------------------------------
    def reload(self):
        self._work("Consultando…", lambda: networks.collect(self.hosts), self._show)

    def _show(self, result):
        self.items, problems = result
        chosen = self.current()
        self.tree.setSortingEnabled(False)
        self.tree.clear()
        for n in self.items:
            row = QTreeWidgetItem([n.name, KINDS[n.kind], n.subnet, "Activa" if n.active else "Detenida",
                                   ", ".join(n.used_by) or "Nadie", self.label(n.uri)])
            row.setData(0, Qt.UserRole, n)
            row.setIcon(0, engine_icon(n.uri))
            row.setToolTip(4, ", ".join(n.used_by))
            self.tree.addTopLevelItem(row)
            if chosen and n.key == chosen.key:
                self.tree.setCurrentItem(row)
        self.tree.setSortingEnabled(True)
        self._filter()
        self.status.setText("No se pudo consultar:\n" + "\n".join(problems) if problems else "")

    def _filter(self, *_):
        text = self.filter.text().lower()
        for i in range(self.tree.topLevelItemCount()):
            row = self.tree.topLevelItem(i)
            hidden = text not in " ".join(row.text(c) for c in range(6)).lower()
            row.setHidden(hidden)
            if hidden:
                row.setSelected(False)

    def current(self):
        rows = self.tree.selectedItems()
        return rows[0].data(0, Qt.UserRole) if rows else None

    def _host(self, n):
        return next(h for h in self.hosts if h.uri == n.uri)

    def _sync(self):
        n = self.current()
        docker = bool(n) and is_container_uri(n.uri)
        managed = bool(n) and self._host(n).can_network
        for key, on in {"new": any(h.can_network for h in self.hosts), "edit": managed and n.editable,
                        "toggle": managed and not docker, "join": docker and n.name not in ("host", "none"),
                        "leave": docker and bool(n.used_by) and n.name not in ("host", "none"),
                        "delete": managed and not n.builtin and not n.used_by}.items():
            self.buttons[key].setEnabled(bool(on) and not self.busy)
        self.buttons["toggle"].setText("Detener" if n and n.active and not docker else "Iniciar")
        self.buttons["edit"].setToolTip("Docker no permite cambiar una red: crea otra y conecta los contenedores."
                                        if docker else "")
        self.buttons["delete"].setToolTip("" if not n else "La crea Docker y la necesita." if n.builtin else
                                          "La usa alguna máquina o contenedor." if n.used_by else "")
        if not n:
            self.details.setText("")
            return
        parts = [f"Este equipo: {n.gateway}" if n.gateway else "", f"Interfaz: {n.device}" if n.device else "",
                 f"DHCP: {n.dhcp[0]} – {n.dhcp[1]}" if n.dhcp else "", f"Proyecto: {n.group}" if n.group else "",
                 "" if docker else f"Al encender el equipo: {'se inicia' if n.autostart else 'no se inicia'}"]
        self.details.setText("  ·  ".join(p for p in parts if p) + ("\nLa usan: " + ", ".join(n.used_by)
                                                                 if n.used_by else ""))

    def _work(self, text, work, on_done=None):
        self.busy = True
        self.status.setText(text)
        self._sync()

        def done(result):
            self.busy = False
            self.status.setText("")
            on_done(result) if on_done else self.reload()
            self._sync()

        def failed(exc):
            self.busy = False
            self.status.setText("")
            self._sync()
            QMessageBox.critical(self, "Redes", explain(exc))
        run_async(work, done, failed)

    # --- Acciones ------------------------------------------------------------------------------
    def _new(self):
        hosts = [(h, self.label(h.uri)) for h in self.hosts if h.can_network]
        n = self.current()
        hosts.sort(key=lambda h: not (n and h[0].uri == n.uri))
        form = NetworkForm(self, hosts, self.items)
        if form.exec():
            host, spec = hosts[form.host.currentIndex()][0], form.spec()
            self._work("Creando…", lambda: host.create_network(spec))

    def _edit(self):
        n = self.current()
        host = self._host(n)
        form = NetworkForm(self, [(host, self.label(n.uri))], self.items, n)
        if not form.exec():
            return
        spec = form.spec()

        def done(note):
            if note:
                QMessageBox.information(self, "Editar red", note)
            self.reload()
        self._work("Guardando…", lambda: host.edit_network(n.id, spec), done)

    def _confirm(self, title, text, detail, action):
        box = QMessageBox(QMessageBox.Warning, title, text, parent=self)
        box.setInformativeText(detail)
        yes = box.addButton(action, QMessageBox.DestructiveRole)
        box.setDefaultButton(box.addButton("Cancelar", QMessageBox.RejectRole))
        box.exec()
        return box.clickedButton() is yes

    def _toggle(self):
        n = self.current()
        host = self._host(n)
        if not n.active:
            return self._work("Iniciando…", lambda: host.start_network(n.id))
        if n.running and not self._confirm(
                "Detener red", f"¿Detener «{n.name}»?", f"Se quedan sin red: {', '.join(n.running)}. Para recuperarla "
                "tendrás que iniciar la red y reiniciar esas máquinas.", "Detener"):
            return
        self._work("Deteniendo…", lambda: host.stop_network(n.id))

    def _delete(self):
        n = self.current()
        if self._confirm("Eliminar red", f"¿Eliminar la red «{n.name}»?", "Nadie la usa ahora." + (
                f" Es del proyecto «{n.group}»: Compose la volverá a crear si la necesita." if n.group else ""), "Eliminar"):
            self._work("Eliminando…", lambda: self._host(n).delete_network(n.id))

    def _join(self):
        n = self.current()
        host = self._host(n)

        def ask(containers):
            free = {c.name: c.uuid for c in containers if c.name not in n.used_by}
            if not free:
                return QMessageBox.information(self, "Redes", "Todos los contenedores ya están en esta red.")
            name, ok = QInputDialog.getItem(self, "Conectar contenedor", f"Contenedor que entrará a «{n.name}»:",
                                            list(free), 0, False)
            if ok:
                self._work("Conectando…", lambda: host.connect_network(n.id, free[name]))
        self._work("Consultando contenedores…", host.list_vms, ask)

    def _leave(self):
        n = self.current()
        name, ok = QInputDialog.getItem(self, "Desconectar contenedor", f"Contenedor que saldrá de «{n.name}».\n"
                                        "Perderá la comunicación con los demás de esta red:", list(n.used_by), 0, False)
        if ok:
            self._work("Desconectando…", lambda: self._host(n).connect_network(n.id, name, False))
