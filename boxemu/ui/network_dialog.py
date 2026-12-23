"""Gestor de redes de libvirt y de Docker/Podman."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
                               QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout)

from .. import networks
from ..backend import explain
from ..containers import is_container_uri
from ..i18n import tr, trc
from ..networks import BRIDGE, HELP, HOST_ONLY, INTERNAL, KINDS, NAT, ROUTED, NetworkSpec
from .icons import engine_icon, icon
from .tasks import run_async
from .wizard import warning_label


class NetworkForm(QDialog):
    """Crear una red, o editar una de libvirt. hosts: [(host, etiqueta)]."""

    def __init__(self, parent, hosts, known, edit=None):
        super().__init__(parent, windowTitle=tr("Edit network “{name}”", name=edit.name) if edit else tr("New network"))
        self.setMinimumWidth(520)
        self.hosts, self.edit, self._subnet_touched = hosts, edit, bool(edit)
        self.taken = networks.taken_subnets(known, edit.key if edit else None)
        self.host, self.name, self.kind = QComboBox(), QLineEdit(), QComboBox()
        for host, label in hosts:
            self.host.addItem(engine_icon(host.uri), label)
        self.help = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.subnet, self.device = QLineEdit(), QComboBox()
        self.dhcp = QCheckBox(tr("Assign addresses automatically (DHCP)"), checked=True)
        self.autostart = QCheckBox(tr("Start with the computer"), checked=True)
        self.device.addItems(networks.host_bridges())
        self.warning = warning_label()
        self.form = QFormLayout()
        for label, widget in ((tr("Connection:"), self.host), (tr("Name:"), self.name), (tr("Type:"), self.kind),
                              ("", self.help), (tr("Subnet:"), self.subnet), (tr("Bridge:"), self.device),
                              ("", self.dhcp), ("", self.autostart)):
            self.form.addRow(label, widget)
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = box.button(QDialogButtonBox.Ok)
        self.ok.setText(tr("Save") if edit else tr("Create"))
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
        self.help.setText(tr("They only talk to each other, without internet.") if docker and kind == INTERNAL
                          else HELP.get(kind, ""))
        ranged = kind != BRIDGE and (docker or kind != INTERNAL)
        self.form.setRowVisible(self.subnet, ranged)
        self.form.setRowVisible(self.dhcp, ranged and not docker)
        self.form.setRowVisible(self.device, kind == BRIDGE)
        self.form.setRowVisible(self.autostart, not docker)
        self.subnet.setPlaceholderText(tr("Docker chooses it") if docker else "192.168.150.0/24")
        if ranged and not self._subnet_touched:
            self.subnet.setText("" if docker else networks.suggest_subnet(self.taken))
        spec = self.spec()
        problem = spec.problem(self.taken)
        if not problem and ranged and not docker and not spec.subnet:
            problem = tr("Write the subnet.")
        if kind == BRIDGE and not self.device.count():
            problem = tr("This computer has no bridge. It must be created first in the system's network settings.")
        self.ok.setEnabled(not problem)
        self.warning.setText(problem)
        self.warning.setVisible(bool(problem and spec.name))

    def spec(self) -> NetworkSpec:
        return NetworkSpec(self.name.text().strip(), self.kind.currentData(), self.subnet.text().strip()
                           if self.form.isRowVisible(self.subnet) else "", self.dhcp.isChecked(),
                           self.device.currentText(), self.autostart.isChecked())


class NetworkDialog(QDialog):
    def __init__(self, parent, hosts, label):
        super().__init__(parent, windowTitle=tr("Networks"))
        self.resize(960, 560)
        self.hosts, self.label = [h for h in hosts if hasattr(h, "network_list")], label
        self.items, self.busy = [], False
        self.filter = QLineEdit(placeholderText=tr("Filter by name, subnet or who uses it"), clearButtonEnabled=True)
        self.filter.textChanged.connect(self._filter)
        self.tree = QTreeWidget(rootIsDecorated=False, sortingEnabled=True, alternatingRowColors=True)
        self.tree.setHeaderLabels([tr("Name"), tr("Type"), tr("Subnet"), tr("Status"), trc("network", "Used by"),
                                   tr("Connection")])
        for column, width in enumerate((210, 110, 140, 90, 220)):
            self.tree.setColumnWidth(column, width)
        self.tree.sortByColumn(5, Qt.AscendingOrder)
        self.tree.itemSelectionChanged.connect(self._sync)
        self.buttons, bar = {}, QHBoxLayout()
        for key, image, text, slot in (
                ("new", "add", tr("New…"), self._new), ("edit", "settings", tr("Edit…"), self._edit),
                ("toggle", "start", tr("Start"), self._toggle), ("join", "network", tr("Connect container…"),
                                                                 self._join),
                ("leave", "discard", tr("Disconnect…"), self._leave), ("delete", "delete", tr("Delete…"),
                                                                       self._delete)):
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
        self._work(tr("Querying…"), lambda: networks.collect(self.hosts), self._show)

    def _show(self, result):
        self.items, problems = result
        chosen = self.current()
        self.tree.setSortingEnabled(False)
        self.tree.clear()
        for n in self.items:
            row = QTreeWidgetItem([n.name, KINDS[n.kind], n.subnet, tr("Active") if n.active else trc("network",
                                                                                                      "Stopped"),
                                   ", ".join(n.used_by) or tr("Nobody"), self.label(n.uri)])
            row.setData(0, Qt.UserRole, n)
            row.setIcon(0, engine_icon(n.uri))
            row.setToolTip(4, ", ".join(n.used_by))
            self.tree.addTopLevelItem(row)
            if chosen and n.key == chosen.key:
                self.tree.setCurrentItem(row)
        self.tree.setSortingEnabled(True)
        self._filter()
        self.status.setText(tr("Could not be queried:\n") + "\n".join(problems) if problems else "")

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
        self.buttons["toggle"].setText(tr("Stop") if n and n.active and not docker else tr("Start"))
        self.buttons["edit"].setToolTip(tr("Docker does not allow changing a network: create another one and connect "
                                           "the containers.")
                                        if docker else "")
        self.buttons["delete"].setToolTip("" if not n else tr("Docker creates it and needs it.") if n.builtin else
                                          trc("network", "A machine or container is using it.") if n.used_by else "")
        if not n:
            self.details.setText("")
            return
        parts = [tr("This computer: {gateway}", gateway=n.gateway) if n.gateway else "", tr("Interface: {device}",
            device=n.device) if n.device else "",
                 f"DHCP: {n.dhcp[0]} – {n.dhcp[1]}" if n.dhcp else "", tr("Project: {group}",
                                                                          group=n.group) if n.group else "",
                 "" if docker else tr("When the computer starts: {value}",
                                      value=tr("it starts") if n.autostart else tr("it does not start"))]
        self.details.setText("  ·  ".join(p for p in parts if p) + (tr("\nUsed by: ") + ", ".join(n.used_by)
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
            QMessageBox.critical(self, tr("Networks"), explain(exc))
        run_async(work, done, failed)

    # --- Acciones ------------------------------------------------------------------------------
    def _new(self):
        hosts = [(h, self.label(h.uri)) for h in self.hosts if h.can_network]
        n = self.current()
        hosts.sort(key=lambda h: not (n and h[0].uri == n.uri))
        form = NetworkForm(self, hosts, self.items)
        if form.exec():
            host, spec = hosts[form.host.currentIndex()][0], form.spec()
            self._work(tr("Creating…"), lambda: host.create_network(spec))

    def _edit(self):
        n = self.current()
        host = self._host(n)
        form = NetworkForm(self, [(host, self.label(n.uri))], self.items, n)
        if not form.exec():
            return
        spec = form.spec()

        def done(note):
            if note:
                QMessageBox.information(self, tr("Edit network"), note)
            self.reload()
        self._work(tr("Saving…"), lambda: host.edit_network(n.id, spec), done)

    def _confirm(self, title, text, detail, action):
        box = QMessageBox(QMessageBox.Warning, title, text, parent=self)
        box.setInformativeText(detail)
        yes = box.addButton(action, QMessageBox.DestructiveRole)
        box.setDefaultButton(box.addButton(tr("Cancel"), QMessageBox.RejectRole))
        box.exec()
        return box.clickedButton() is yes

    def _toggle(self):
        n = self.current()
        host = self._host(n)
        if not n.active:
            return self._work(tr("Starting…"), lambda: host.start_network(n.id))
        if n.running and not self._confirm(
                tr("Stop network"), tr("Stop “{name}”?", name=n.name), tr("These lose their network: {names}. To get "
                                                                          "it back you will have to start the network "
                                                                          "and restart those machines.",
                                                                          names=", ".join(n.running)), tr("Stop")):
            return
        self._work(tr("Stopping…"), lambda: host.stop_network(n.id))

    def _delete(self):
        n = self.current()
        if self._confirm(tr("Delete network"), tr("Delete the network “{name}”?", name=n.name),
                         tr("Nobody is using it now.") + (
                tr(" It belongs to the project “{group}”: Compose will create it again if it needs it.",
                   group=n.group) if n.group else ""), tr("Delete")):
            self._work(tr("Deleting…"), lambda: self._host(n).delete_network(n.id))

    def _join(self):
        n = self.current()
        host = self._host(n)

        def ask(containers):
            free = {c.name: c.uuid for c in containers if c.name not in n.used_by}
            if not free:
                return QMessageBox.information(self, tr("Networks"), tr("All the containers are already on this "
                                                                        "network."))
            name, ok = QInputDialog.getItem(self, tr("Connect container"), tr("Container that will join “{name}”:",
                                                                              name=n.name),
                                            list(free), 0, False)
            if ok:
                self._work(tr("Connecting…"), lambda: host.connect_network(n.id, free[name]))
        self._work(tr("Querying containers…"), host.list_vms, ask)

    def _leave(self):
        n = self.current()
        name, ok = QInputDialog.getItem(self, tr("Disconnect container"), tr("Container that will leave “{name}”.\nIt "
                                                                             "will lose contact with the others on "
                                                                             "this network:", name=n.name),
                                                                             list(n.used_by), 0, False)
        if ok:
            self._work(tr("Disconnecting…"), lambda: self._host(n).connect_network(n.id, name, False))
