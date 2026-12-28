"""Ventana «Conexiones»: verlas con su estado, añadir, editar, volver a comprobar y quitar."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QPushButton, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout)

from .. import proxmox
from ..i18n import tr, trc
from .icons import engine_icon, icon


def where(uri) -> str:
    """Lo que se escribió al añadirla, sin adornos."""
    if proxmox.is_proxmox(uri):
        host, port = proxmox.address(uri)
        return f"{proxmox.ProxmoxHost(uri).token} — {host}:{port}"
    return uri


class ConnectionsDialog(QDialog):
    add, edit, check, remove = Signal(), Signal(str), Signal(str), Signal(str)

    def __init__(self, parent, label, editable):
        super().__init__(parent, windowTitle=tr("Connections"))
        self.resize(760, 420)
        self.label, self.editable, self.states = label, editable, {}
        self.tree = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True)
        self.tree.setHeaderLabels([tr("Name"), tr("Status"), tr("Address")])
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        for column, width in enumerate((230, 200)):
            self.tree.setColumnWidth(column, width)
        self.tree.itemSelectionChanged.connect(self._sync)
        self.tree.itemDoubleClicked.connect(lambda *_: self.buttons["edit"].isEnabled() and self.edit.emit(self.current()))
        bar, self.buttons = QHBoxLayout(), {}
        for key, image, text, slot in (("add", "add", tr("Add…"), self.add.emit), ("edit", "settings", tr("Edit…"), lambda: self.edit.emit(self.current())),
                                       ("check", "restore", trc("connection", "Check again"), lambda: self.check.emit(self.current())),
                                       ("remove", "delete", tr("Remove…"), lambda: self.remove.emit(self.current()))):
            self.buttons[key] = button = QPushButton(icon(image), text, autoDefault=False)
            button.clicked.connect(lambda _=False, s=slot: s())
            bar.addWidget(button)
        bar.addStretch()
        self.detail = QLabel(wordWrap=True, textFormat=Qt.PlainText, textInteractionFlags=Qt.TextSelectableByMouse)
        box = QDialogButtonBox(QDialogButtonBox.Close)
        box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(bar)
        layout.addWidget(self.tree, 1)
        layout.addWidget(self.detail)
        layout.addWidget(box)

    def current(self) -> str:
        chosen = self.tree.selectedItems()
        return chosen[0].data(0, Qt.UserRole) if chosen else ""

    def show_states(self, states: dict, select=""):
        """states: {conexión: cuántas máquinas tiene, por qué no responde, o None si aún no se sabe}, en su orden."""
        if states == self.states and not select:
            return
        select = select or self.current()
        if list(states) != list(self.states):
            self.tree.clear()
            for uri in states:
                row = QTreeWidgetItem([self.label(uri), "", where(uri)])
                row.setIcon(0, engine_icon(uri))
                row.setData(0, Qt.UserRole, uri)
                row.setToolTip(2, where(uri))
                self.tree.addTopLevelItem(row)
        self.states = dict(states)
        for i, state in enumerate(states.values()):
            self.tree.topLevelItem(i).setText(1, tr("Checking…") if state is None else tr("Not connected") if isinstance(state, str) else
                                              tr("Connected ({count})", count=state))
        uris = list(states)
        if uris:
            self.tree.setCurrentItem(self.tree.topLevelItem(uris.index(select) if select in uris else 0))
        self._sync()

    def _sync(self):
        uri = self.current()
        state, own = self.states.get(uri), bool(uri) and self.editable(uri)
        self.buttons["edit"].setEnabled(own)
        self.buttons["edit"].setToolTip("" if own or not uri else tr("It is a program of this computer: there is nothing to edit."))
        self.buttons["check"].setEnabled(bool(uri) and state is not None)
        self.buttons["remove"].setEnabled(bool(uri))
        self.detail.setText(state if isinstance(state, str) else "")
