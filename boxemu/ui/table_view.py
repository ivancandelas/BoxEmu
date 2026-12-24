"""Vista de tabla: todo en una lista densa, con selección múltiple y un resumen abajo."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QFormLayout, QFrame, QHBoxLayout, QHeaderView, QLabel, QStackedWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from ..i18n import decimal, tr, trn
from .details import Preview, network_text
from .hub_dialog import bytes_text
from .icons import item_icon, kind_label, state_icon
from .machine_tree import DragTree
from .widgets import ActionBar, Gauge, tool

NAME, STATE, KIND, GROUP, CPU, MEMORY, NETWORK, PORT = range(8)
TITLES = (tr("Name"), tr("Status"), tr("Type"), tr("Group"), "CPU", tr("Memory"), tr("Network"), tr("Port"))
KEY, ORDER = Qt.UserRole, Qt.UserRole + 1


def cpu_text(load) -> str:
    return "" if load is None or load.cpu is None else decimal(f"{load.cpu:.1f} %")


def public_ports(vm) -> str:
    if vm.is_container:
        return ", ".join(p.partition(" → ")[0] for p in vm.ports if "→" in p)
    return ", ".join(str(f.host_port) for n in vm.config.nics for f in n.forwards) if vm.has_forwards else ""


class _Row(QTreeWidgetItem):
    def __lt__(self, other):
        column = self.treeWidget().sortColumn()
        a, b = self.data(column, ORDER), other.data(column, ORDER)
        if a is not None and b is not None:
            return a < b
        return self.text(column).lower() < other.text(column).lower()


class _Table(DragTree):
    """Se arrastran las filas marcadas, o la fila pulsada si no es una de ellas."""

    def __init__(self, groups, view):
        super().__init__(groups, rootIsDecorated=False, uniformRowHeights=True, objectName="flat")
        self._view = view

    def machine_at(self, item):
        return self._view._vms.get(item.data(NAME, KEY))

    def picked(self):
        row, keys = self.currentItem(), self._view.checked()
        if row and row.data(NAME, KEY) not in keys:
            keys = [row.data(NAME, KEY)]
        return [self._view._vms[k] for k in keys if k in self._view._vms]


class TableView(QWidget):
    chosen = Signal(object)  # clave de la fila elegida
    opened = Signal()
    menu_requested = Signal(object)
    bulk = Signal(str)

    def __init__(self, actions, groups):
        super().__init__()
        self.groups = groups
        self.rows: dict[tuple, _Row] = {}
        self._vms: dict[tuple, object] = {}
        self.name = QLabel(objectName="tableName", textFormat=Qt.PlainText)
        self.actions_bar = ActionBar(actions)
        one, many = QWidget(), QWidget()
        for page, widgets in ((one, (self.name, self.actions_bar)), (many, self._bulk_widgets())):
            row = QHBoxLayout(page)
            row.setContentsMargins(12, 7, 12, 7)
            for widget in widgets:
                row.addWidget(widget)
            row.addStretch()
        self.strip = QStackedWidget(objectName="strip")
        self.strip.addWidget(one)
        self.strip.addWidget(many)
        self.strip.setFixedHeight(48)

        self.tree = _Table(groups, self)
        self.tree.setHeaderLabels(TITLES)
        self.tree.headerItem().setToolTip(CPU, tr("Share of all the computer's processors"))
        for column in (CPU, MEMORY):
            self.tree.headerItem().setTextAlignment(column, Qt.AlignRight | Qt.AlignVCenter)
        for column, width in enumerate((260, 200, 100, 150, 70, 90, 170, 90)):
            self.tree.setColumnWidth(column, width)
        self.tree.header().setSectionResizeMode(NAME, QHeaderView.Interactive)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(NAME, Qt.AscendingOrder)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(
            lambda pos: self.tree.itemAt(pos) and self.menu_requested.emit(self.tree.viewport().mapToGlobal(pos)))
        self.tree.currentItemChanged.connect(lambda item, _: item and self.chosen.emit(item.data(NAME, KEY)))
        self.tree.itemDoubleClicked.connect(lambda *_: self.opened.emit())
        self.tree.itemChanged.connect(lambda _, column: column == NAME and self._sync_strip())
        self.empty = QLabel(tr("Nothing matches the search."), objectName="dim", alignment=Qt.AlignCenter)

        self.inspector = QFrame(objectName="inspector")
        self.inspector.setFixedHeight(230)
        self.preview = Preview()
        self.form = QFormLayout()
        self.form.setHorizontalSpacing(18)
        self.facts = {}
        for key in (tr("Type"), tr("Status"), tr("Network"), tr("Port"), tr("Group")):
            label = QLabel(textFormat=Qt.PlainText, wordWrap=True)
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            self.form.addRow(QLabel(key, objectName="dim"), label)
            self.facts[key] = label
        self.cpu, self.memory = Gauge(tr("Processor")), Gauge(tr("Memory"))
        gauges = QVBoxLayout()
        for widget in (self.cpu, self.memory):
            gauges.addWidget(widget)
        gauges.addStretch()
        bottom = QHBoxLayout(self.inspector)
        bottom.setContentsMargins(14, 12, 14, 12)
        bottom.setSpacing(22)
        bottom.addWidget(self.preview)
        bottom.addLayout(self.form, 1)
        bottom.addLayout(gauges, 1)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.strip)
        layout.addWidget(self.empty)
        layout.addWidget(self.tree, 1)
        layout.addWidget(self.inspector)
        self.show_current(None, False)

    def _bulk_widgets(self):
        self.count = QLabel(objectName="tableName")
        self.bulk_buttons = {k: tool(text, slot=lambda key=k: self.bulk.emit(key), primary=k == "start")
                             for k, text in (("start", tr("Start")), ("shutdown", tr("Shut down")), ("group",
                                 tr("Move to a group")),
                                             ("trash", tr("Move to trash")))}
        return self.count, *self.bulk_buttons.values(), tool(tr("Clear selection"), slot=self.clear_checks)

    # --- Filas --------------------------------------------------------------------------------
    def update_rows(self, vms, loads, visible):
        """vms: {clave: máquina}. visible(vm) aplica la búsqueda."""
        tree = self.tree
        tree.blockSignals(True)
        tree.setSortingEnabled(False)
        for key in [k for k in self.rows if k not in vms]:
            tree.takeTopLevelItem(tree.indexOfTopLevelItem(self.rows.pop(key)))
        for key, vm in vms.items():
            row = self.rows.get(key)
            if row is None:
                row = self.rows[key] = _Row()
                row.setData(NAME, KEY, key)
                row.setCheckState(NAME, Qt.Unchecked)
                for column in (CPU, MEMORY):
                    row.setTextAlignment(column, Qt.AlignRight | Qt.AlignVCenter)
                tree.addTopLevelItem(row)
            if self._vms.get(key) != vm:
                for column, text in ((NAME, vm.name), (STATE, vm.text), (KIND, kind_label(vm.kind)[0]),
                                     (NETWORK, network_text(vm)), (PORT, public_ports(vm))):
                    row.setText(column, text)
                    row.setToolTip(column, text)
                row.setIcon(NAME, item_icon(vm))
                row.setIcon(STATE, state_icon(vm.state))
            row.setText(GROUP, self.groups.of(vm)[1])  # cambia sin que cambie la máquina
            load = loads.get(key) if vm.active else None
            row.setText(CPU, cpu_text(load))
            row.setData(CPU, ORDER, load.cpu if load and load.cpu is not None else -1.0)
            row.setText(MEMORY, bytes_text(load.memory) if load else "")
            row.setData(MEMORY, ORDER, float(load.memory) if load else -1.0)
            hidden = not visible(vm)
            row.setHidden(hidden)
            if hidden and row.checkState(NAME) == Qt.Checked:  # no actuar sobre lo que no se ve
                row.setCheckState(NAME, Qt.Unchecked)
        self._vms = dict(vms)
        tree.setSortingEnabled(True)
        tree.blockSignals(False)
        none = bool(vms) and all(r.isHidden() for r in self.rows.values())
        self.empty.setVisible(none)
        self._sync_strip()

    def select(self, key):
        row = self.rows.get(key)
        if row is not self.tree.currentItem():
            self.tree.blockSignals(True)
            self.tree.setCurrentItem(row)
            self.tree.blockSignals(False)

    def checked(self) -> list[tuple]:
        return [k for k, r in self.rows.items() if r.checkState(NAME) == Qt.Checked]

    def check(self, keys):
        for key in keys:
            if key in self.rows and not self.rows[key].isHidden():
                self.rows[key].setCheckState(NAME, Qt.Checked)

    def clear_checks(self):
        for key in self.checked():
            self.rows[key].setCheckState(NAME, Qt.Unchecked)

    def _sync_strip(self):
        vms = [self._vms[k] for k in self.checked() if k in self._vms]
        self.strip.setCurrentIndex(bool(vms))
        if vms:
            self.count.setText(trn("{count} selected", "{count} selected", len(vms)))
            self.bulk_buttons["start"].setEnabled(any(not v.active for v in vms))
            self.bulk_buttons["shutdown"].setEnabled(any(v.state == "running" for v in vms))
            self.bulk_buttons["group"].setEnabled(not self.groups.why_not(vms))
            self.bulk_buttons["trash"].setEnabled(
                all(not v.active and (v.can is None or "delete" in v.can) for v in vms))
            self.bulk_buttons["trash"].setToolTip(tr("Only what is powered off"))
            self.bulk_buttons["group"].setToolTip(self.groups.why_not(vms))

    # --- Resumen ---------------------------------------------------------------------------------
    def show_current(self, vm, busy):
        self.name.setText(vm.name if vm else tr("Choose a row to see its actions"))
        self.actions_bar.setVisible(vm is not None)
        self.inspector.setVisible(vm is not None)
        self.preview.show_vm(vm)
        if vm:
            self.actions_bar.sync(busy)
            for key, text in ((tr("Type"), kind_label(vm.kind)[0]), (tr("Status"), vm.text), (tr("Network"),
                                                                                              network_text(vm)),
                              (tr("Port"), public_ports(vm)), (tr("Group"), self.groups.of(vm)[1])):
                self.facts[key].setText(text)
                self.form.setRowVisible(self.facts[key], bool(text))

    def show_load(self, vm, load, total):
        show_load(self.cpu, self.memory, vm, load, total)


def show_load(cpu, memory, vm, load, total):
    """Pone el consumo en dos medidores, o los oculta si no se conoce."""
    for gauge in (cpu, memory):
        gauge.setVisible(bool(vm and vm.active and load))
    if load:
        cpu.show_value(load.cpu, cpu_text(load) or tr("Measuring…"))
        memory.show_value(100 * load.memory / total if total else 0, bytes_text(load.memory))
