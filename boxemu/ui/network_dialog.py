"""Gestor de redes de libvirt y de Docker/Podman."""
import ipaddress
from dataclasses import replace
from functools import partial

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
                               QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import networks
from ..backend import explain
from ..containers import PODMAN, is_container_uri
from ..i18n import tr, trc
from ..networks import BRIDGE, HELP, HOST_ONLY, INTERNAL, KINDS, NAT, ROUTED, NetworkSpec
from .icons import engine_icon, icon
from .tasks import run_async
from .widgets import Expander, grow_to_fit
from .wizard import warning_label


class NetworkForm(QDialog):
    """Crear una red, o editarla. hosts: [(host, etiqueta)]."""

    def __init__(self, parent, hosts, known, edit=None):
        super().__init__(parent, windowTitle=tr("Edit network “{name}”", name=edit.name) if edit else tr("New network"))
        self.setMinimumWidth(580)
        self.hosts, self.edit, self._subnet_touched = hosts, edit, bool(edit)
        self.taken = networks.taken_subnets(known, edit.key if edit else None)
        self.near = [("", n.subnet) for n in known if n.subnet and networks.inside_vbox(n)]  # se pueden repetir, pero mejor no proponerlas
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
        self.gateway, self.first, self.last, self.pool, self.domain, self.ipv6 = (QLineEdit() for _ in range(6))
        self.gateway.setToolTip(tr("The address of this computer on that network: the machines go out through it."))
        self.pool.setToolTip(tr("Docker only hands out addresses from this part. The rest stays free to set them by hand."))
        self.domain.setPlaceholderText(tr("None; for example home.lan"))
        self.domain.setToolTip(tr("The machines find each other by name, for example web.home.lan."))
        self.with_ipv6 = QCheckBox("IPv6")
        self.with_ipv6.toggled.connect(self._toggle_ipv6)
        self.dhcp_range = QWidget()
        both = QHBoxLayout(self.dhcp_range)
        both.setContentsMargins(0, 0, 0, 0)
        for widget in (self.first, QLabel("–"), self.last):
            both.addWidget(widget)
        extra = QWidget()
        self.extra = QFormLayout(extra)
        self.extra.setContentsMargins(18, 0, 0, 0)
        for label, widget in ((tr("Gateway:"), self.gateway), (tr("DHCP range:"), self.dhcp_range), (tr("Range to hand out:"), self.pool),
                              (tr("Domain:"), self.domain), (self.with_ipv6, self.ipv6)):
            self.extra.addRow(label, widget)
        self.more = Expander(tr("Gateway, range, IPv6 and more"), extra)
        self.more.toggled.connect(lambda _: self._fit())
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = box.button(QDialogButtonBox.Ok)
        self.ok.setText(tr("Save") if edit else tr("Create"))
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(self.form)
        layout.addWidget(self.more)
        layout.addWidget(extra)
        layout.addWidget(self.warning)
        layout.addStretch()
        layout.addWidget(box)
        self._toggle_ipv6(False)
        self._host_changed()
        if edit:
            self.host.setEnabled(False)
            self.name.setText(edit.name)
            docker = is_container_uri(edit.uri)
            self.name.setEnabled(not self._only() and not (edit.used_by if docker else edit.running))
            self.name.setToolTip("" if self.name.isEnabled() or self._only() else tr(
                "Docker does not allow renaming a network that containers use. Disconnect them first.") if docker else tr("To change the name, shut down first: {names}", names=", ".join(edit.running)))
            self.kind.setCurrentIndex(self.kind.findData(edit.kind))
            self.subnet.setText(edit.subnet)
            self.gateway.setText(edit.gateway)
            self.pool.setText(edit.pool)
            self.domain.setText(edit.domain)
            for field, text in zip((self.first, self.last), edit.dhcp or ("", "")):
                field.setText(text)
            self.with_ipv6.setChecked(bool(edit.ipv6))
            self.ipv6.setText(edit.ipv6)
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
        self.subnet.textChanged.connect(self._drop_strangers)
        for signal in (self.subnet.textChanged, self.gateway.textChanged, self.first.textChanged, self.last.textChanged, self.pool.textChanged,
                       self.domain.textChanged, self.ipv6.textChanged, self.dhcp.toggled):
            signal.connect(self._sync)
        self._sync()

    def _fit(self):
        QTimer.singleShot(0, self, partial(grow_to_fit, self))

    def _toggle_ipv6(self, on):
        self.ipv6.setEnabled(on)
        self.ipv6.setText(networks.suggest_ipv6() if on else "")

    def _drop_strangers(self, text):
        """Al cambiar de subred, lo que era de la anterior vuelve a ser automático."""
        try:
            net = ipaddress.ip_network(text.strip())
        except ValueError:
            return  # se está escribiendo
        for field in (self.gateway, self.first, self.last, self.pool):
            try:
                stays = not field.text() or ipaddress.ip_network(field.text().strip()).subnet_of(net)
            except (ValueError, TypeError):
                stays = False
            if not stays:
                field.clear()

    def _hints(self, docker):
        """Lo que se usará donde no se escriba nada."""
        try:
            net = ipaddress.ip_network(self.subnet.text().strip())
            gateway = self.gateway.text().strip() or str(net[1])
            first, last = networks.automatic_range(str(net), gateway)
        except (ValueError, IndexError):
            net, first, last = None, "", ""
        automatic = tr("Automatic")
        self.gateway.setPlaceholderText(str(net[1]) if net else automatic)
        self.first.setPlaceholderText(first or automatic)
        self.last.setPlaceholderText(last or automatic)
        self.pool.setPlaceholderText(tr("The whole subnet"))
        return first, last

    def _docker(self):
        return is_container_uri(self.hosts[self.host.currentIndex()][0].uri)

    def _only(self):
        """Los tipos que sabe crear, si son menos: VirtualBox, que además elige solo la puerta de enlace y el rango."""
        return getattr(self.hosts[self.host.currentIndex()][0], "network_kinds", ())

    def _host_changed(self, *_):
        kinds = self._only() or ([NAT, INTERNAL] if self._docker() else [NAT, HOST_ONLY, INTERNAL, BRIDGE, ROUTED])
        self.kind.clear()
        for kind in kinds:
            self.kind.addItem(KINDS[kind], kind)
        self._sync()

    def _sync(self, *_):
        kind, docker, simple = self.kind.currentData(), self._docker(), bool(self._only())
        if kind is None:
            return  # se está rellenando la lista
        self.help.setText(tr("They only talk to each other, without internet.") if docker and kind == INTERNAL
                          else HELP.get(kind, ""))
        ranged = kind != BRIDGE and (docker or kind != INTERNAL)
        self.form.setRowVisible(self.subnet, ranged)
        self.form.setRowVisible(self.dhcp, ranged and not docker)
        self.form.setRowVisible(self.device, kind == BRIDGE)
        self.form.setRowVisible(self.autostart, not docker and not simple)
        self.more.setVisible(ranged and not simple)
        self.more.content.setVisible(ranged and not simple and self.more.isChecked())
        self.extra.setRowVisible(self.dhcp_range, not docker and self.dhcp.isChecked())
        self.extra.setRowVisible(self.pool, docker)
        self.extra.setRowVisible(self.domain, not docker)
        self.subnet.setPlaceholderText(tr("Docker chooses it") if docker else "192.168.150.0/24")
        if ranged and not self._subnet_touched:
            self.subnet.setText("" if docker else networks.suggest_subnet(self.taken + self.near))
        self._hints(docker)
        spec = self.spec()
        problem = spec.problem(self.taken)
        if not problem and ranged and not docker and not spec.subnet:
            problem = tr("Write the subnet.")
        if kind == BRIDGE and not self.device.count():
            problem = tr("This computer has no bridge. It must be created first in the system's network settings.")
        self.ok.setEnabled(not problem)
        self.warning.setText(problem)
        self.warning.setVisible(bool(problem and spec.name))
        self._fit()

    def spec(self) -> NetworkSpec:
        base = NetworkSpec(self.name.text().strip(), self.kind.currentData(), "", self.dhcp.isChecked(), self.device.currentText(),
                           self.autostart.isChecked())
        if not self.form.isRowVisible(self.subnet):
            return base
        docker, text = self._docker(), lambda field: field.text().strip()
        if self._only():
            return replace(base, subnet=text(self.subnet))
        ranged = tuple(text(field) or hint for field, hint in zip((self.first, self.last), self._hints(docker)))
        # Al editar, vacío es «automático», no «como estaba»
        gateway = text(self.gateway) or (self.gateway.placeholderText() if self.edit and text(self.subnet) else "")
        return replace(base, subnet=text(self.subnet), gateway=gateway, dhcp_range=ranged if not docker and all(ranged) else None,
                       domain=None if docker else text(self.domain), ipv6=text(self.ipv6), pool=text(self.pool) if docker else "")


class AddressesDialog(QDialog):
    """La dirección que tendrá siempre cada máquina de una red. found: [networks.Address]."""

    def __init__(self, parent, network, found):
        super().__init__(parent, windowTitle=tr("Fixed addresses of “{name}”", name=network.name))
        self.resize(680, 380)
        self.network, self.found = network, found
        self.table = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True)
        self.table.setHeaderLabels([tr("Machine"), "MAC", tr("Address now"), tr("Fixed address")])
        for column, width in enumerate((190, 150, 130)):
            self.table.setColumnWidth(column, width)
        self.fields = []
        for a in found:
            row = QTreeWidgetItem([a.machine or tr("Another device"), a.mac, a.now or "—"])
            self.table.addTopLevelItem(row)
            field = QLineEdit(a.fixed, placeholderText=tr("Automatic"), clearButtonEnabled=True)
            field.textChanged.connect(self._sync)
            self.table.setItemWidget(row, 3, field)
            self.fields.append(field)
        self.keep = QPushButton(tr("Keep the ones they have now"), autoDefault=False, clicked=self._keep)
        self.keep.setEnabled(any(a.now and not a.fixed for a in found))
        self.warning = warning_label()
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = box.button(QDialogButtonBox.Ok)
        self.ok.setText(tr("Save"))
        self.ok.setProperty("primary", True)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout, bar = QVBoxLayout(self), QHBoxLayout()
        layout.addWidget(QLabel(tr("The network always gives each machine the address you write here. Empty, it gives any free one.") if found else
                                tr("No machine is on this network yet."), wordWrap=True, textFormat=Qt.PlainText))
        layout.addWidget(self.table, 1)
        bar.addWidget(self.keep)
        bar.addStretch()
        layout.addLayout(bar)
        layout.addWidget(self.warning)
        layout.addWidget(box)
        self._sync()

    def _keep(self):
        for a, field in zip(self.found, self.fields):
            if a.now and not field.text().strip():
                field.setText(a.now)

    def changes(self) -> dict[str, str]:
        return {a.mac: f.text().strip() for a, f in zip(self.found, self.fields) if f.text().strip() != a.fixed}

    def _sync(self, *_):
        problem = networks.reservation_problem(self.network, {a.mac: f.text().strip() for a, f in zip(self.found, self.fields)})
        self.warning.setText(problem)
        self.warning.setVisible(bool(problem))
        self.ok.setEnabled(not problem and bool(self.changes()))


class PickContainers(QDialog):
    """Elegir uno o varios contenedores. containers: {identificador: (nombre, si está encendido)}."""

    def __init__(self, parent, title, text, containers, action, network=None):
        """network: la red a la que se conectan, para ofrecer alias y dirección fija."""
        super().__init__(parent, windowTitle=title)
        self.setMinimumWidth(460)
        self.network, self.list, self.alias, self.ip = network, QListWidget(), QLineEdit(), QLineEdit(placeholderText=tr("Automatic"))
        for key, (name, running) in containers.items():
            row = QListWidgetItem(icon("start" if running else "stop"), name)
            row.setData(Qt.UserRole, key)
            row.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
            row.setCheckState(Qt.Checked if len(containers) == 1 else Qt.Unchecked)
            self.list.addItem(row)
        self.alias.setPlaceholderText(tr("None; for example db"))
        self.alias.setToolTip(tr("Another name by which the others on this network can find it."))
        self.warning = warning_label()
        self.form = QFormLayout()
        self.form.addRow(tr("Also call it:"), self.alias)
        self.form.addRow(tr("Fixed address:"), self.ip)
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = box.button(QDialogButtonBox.Ok)
        self.ok.setText(action)
        self.ok.setProperty("primary", True)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(text, wordWrap=True, textFormat=Qt.PlainText))
        layout.addWidget(self.list, 1)
        layout.addLayout(self.form)
        layout.addWidget(self.warning)
        layout.addWidget(box)
        self.list.itemChanged.connect(self._sync)
        self.list.itemDoubleClicked.connect(lambda i: i.setCheckState(Qt.Unchecked if i.checkState() == Qt.Checked else Qt.Checked))
        self.ip.textChanged.connect(self._sync)
        self._sync()

    def chosen(self) -> dict[str, str]:
        rows = (self.list.item(i) for i in range(self.list.count()))
        return {r.data(Qt.UserRole): r.text() for r in rows if r.checkState() == Qt.Checked}

    def _extra(self) -> bool:
        """La red «bridge» no los admite, y un alias o una dirección son de uno solo."""
        return bool(self.network) and not self.network.builtin and len(self.chosen()) == 1

    def values(self) -> dict:
        return {"alias": self.alias.text().strip(), "ip": self.ip.text().strip()} if self._extra() else {}

    def _sync(self, *_):
        extra, problem = self._extra(), ""
        for field in (self.alias, self.ip):
            field.setEnabled(extra)
            self.form.setRowVisible(field, bool(self.network) and not self.network.builtin)
        if extra and self.ip.text().strip():
            try:
                fits = ipaddress.IPv4Address(self.ip.text().strip()) in ipaddress.ip_network(self.network.subnet)
            except ValueError:
                fits = False
            problem = "" if fits else tr("The address must be in the subnet {subnet}.", subnet=self.network.subnet)
        self.warning.setText(problem)
        self.warning.setVisible(bool(problem))
        self.ok.setEnabled(bool(self.chosen()) and not problem)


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
        self.tree.itemDoubleClicked.connect(lambda *_: self.buttons["edit"].isEnabled() and self._edit())
        self.buttons, bar = {}, QHBoxLayout()
        for key, image, text, slot in (
                ("new", "add", tr("New…"), self._new), ("edit", "settings", tr("Edit…"), self._edit),
                ("addresses", "general", tr("Fixed addresses…"), self._addresses), ("toggle", "start", tr("Start"), self._toggle), ("join", "network", tr("Connect container…"),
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
        managed = bool(n) and self._host(n).can_network and not n.fixed
        starts = managed and not docker and not getattr(self._host(n), "network_kinds", ())  # las de VirtualBox no se apagan ni reservan direcciones
        for key, on in {"new": any(h.can_network for h in self.hosts), "edit": managed and n.editable,
                        "addresses": starts and bool(n.dhcp), "toggle": starts, "join": docker and n.name not in ("host", "none"),
                        "leave": docker and bool(n.used_by) and n.name not in ("host", "none"),
                        "delete": managed and not n.builtin and not n.used_by}.items():
            self.buttons[key].setEnabled(bool(on) and not self.busy)
        self.buttons["toggle"].setText(tr("Stop") if n and n.active and not docker else tr("Start"))
        self.buttons["edit"].setToolTip("" if not docker or n.editable else tr("Docker creates it and needs it.") if n.builtin else
                                        tr("It belongs to a Compose project: change it in its file.") if n.group else
                                        tr("BoxEmu can only change bridge networks."))
        self.buttons["delete"].setToolTip("" if not n else tr("Docker creates it and needs it.") if n.builtin else
                                          trc("network", "A machine or container is using it.") if n.used_by else "")
        if not n:
            self.details.setText("")
            return
        parts = [tr("This computer: {gateway}", gateway=n.gateway) if n.gateway else "", f"IPv6: {n.ipv6}" if n.ipv6 else "",
                 tr("Domain: {domain}", domain=n.domain) if n.domain else "", tr("It hands out: {pool}", pool=n.pool) if n.pool else "", tr("Interface: {device}",
            device=n.device) if n.device else "",
                 f"DHCP: {n.dhcp[0]} – {n.dhcp[1]}" if n.dhcp else "", tr("Project: {group}",
                                                                          group=n.group) if n.group else "",
                 "" if docker or not hasattr(self._host(n), "start_network") else tr("When the computer starts: {value}",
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
        if is_container_uri(n.uri) and (spec.name, spec.kind, spec.subnet, spec.gateway or n.gateway, spec.ipv6, spec.pool) == (
                n.name, n.kind, n.subnet, n.gateway, n.ipv6, n.pool):
            return
        if is_container_uri(n.uri) and n.used_by and not self._confirm(
                tr("Edit network"), tr("Recreate “{name}” with the changes?", name=n.name),
                tr("A network cannot be changed: it is created again and its containers are reconnected. The ones that are "
                   "running lose their connections for a moment and change address: {names}", names=", ".join(n.used_by))
                + ("\n\n" + tr("Podman does not say which addresses were fixed by hand: if any was, it becomes automatic.")
                   if n.uri == PODMAN else ""), tr("Recreate")):
            return

        def done(note):
            if note:
                QMessageBox.information(self, tr("Edit network"), note)
            self.reload()

        def work():
            notes = [host.rename_network(n.id, spec.name)] if spec.name != n.name and hasattr(host, "rename_network") else []
            return "\n\n".join(filter(None, [*notes, host.edit_network(n.id, spec)]))
        self._work(tr("Saving…"), work, done)

    def _addresses(self):
        n = self.current()
        host = self._host(n)

        def show(found):
            form = AddressesDialog(self, n, found)
            if form.exec() and (changes := form.changes()):
                self._work(tr("Saving…"), lambda: host.reserve(n.id, changes), lambda _: (self.reload(), QMessageBox.information(
                    self, tr("Fixed addresses"), tr("Saved. Each machine takes its address the next time it asks for one: restart it if you need it now."))))
        self._work(tr("Querying…"), lambda: host.addresses(n.id), show)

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
            free = {c.uuid: (c.name, c.active) for c in containers if c.name not in n.used_by and not c.pod}  # los de un pod usan la del pod
            if not free:
                return QMessageBox.information(self, tr("Networks"), tr("All the containers are already on this "
                                                                        "network."))
            form = PickContainers(self, tr("Connect container"), tr("Containers that will join “{name}”:", name=n.name), free, tr("Connect"), n)
            if form.exec():
                self._work(tr("Connecting…"), lambda: host.connect_networks(n.id, form.chosen(), **form.values()), self._changed)
        self._work(tr("Querying containers…"), host.list_vms, ask)

    def _leave(self):
        n = self.current()
        form = PickContainers(self, tr("Disconnect container"), tr(
            "Containers that will leave “{name}”. They will lose contact with the others on this network:", name=n.name),
            {name: (name, name in n.running) for name in n.used_by}, tr("Disconnect"))
        if form.exec():
            self._work(tr("Disconnecting…"), lambda: self._host(n).connect_networks(n.id, form.chosen(), False), self._changed)

    def _changed(self, failed):
        if failed:
            QMessageBox.warning(self, tr("Networks"), failed)
        self.reload()
