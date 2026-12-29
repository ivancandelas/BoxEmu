"""Ventana «Conexiones»: verlas con su estado, añadir, editar, ponerles nombre, ordenarlas, volver a comprobar y quitar."""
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
    add, edit, rename, check, remove = Signal(), Signal(str), Signal(str), Signal(str), Signal(str)
    move_by = Signal(str, int)  # -1, un lugar más arriba; 1, más abajo

    def __init__(self, parent, label, editable):
        super().__init__(parent, windowTitle=tr("Connections"))
        self.resize(760, 420)
        self.label, self.editable, self.states, self.names = label, editable, {}, []
        self.tree = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True)
        self.tree.setHeaderLabels([tr("Name"), tr("Status"), tr("Address")])
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        for column, width in enumerate((230, 200)):
            self.tree.setColumnWidth(column, width)
        self.tree.itemSelectionChanged.connect(self._sync)
        self.tree.itemDoubleClicked.connect(lambda *_: self.buttons["edit"].isEnabled() and self.edit.emit(self.current()))
        bar, self.buttons = QHBoxLayout(), {}
        for key, image, text, slot in (("add", "add", tr("Add…"), self.add.emit), ("edit", "settings", tr("Edit…"), lambda: self.edit.emit(self.current())),
                                       ("rename", "notes", tr("Rename…"), lambda: self.rename.emit(self.current())),
                                       ("check", "restore", trc("connection", "Check again"), lambda: self.check.emit(self.current())),
                                       ("remove", "delete", tr("Remove…"), lambda: self.remove.emit(self.current()))):
            self.buttons[key] = button = QPushButton(icon(image), text, autoDefault=False)
            button.clicked.connect(lambda _=False, s=slot: s())
            bar.addWidget(button)
        self.buttons["rename"].setShortcut("F2")
        bar.addStretch()
        for key, text, step in (("up", tr("Move up"), -1), ("down", tr("Move down"), 1)):
            self.buttons[key] = button = QPushButton(icon(key), "", autoDefault=False, toolTip=text, accessibleName=text)
            button.clicked.connect(lambda _=False, s=step: self.move_by.emit(self.current(), s))
            bar.addWidget(button)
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
        names = [self.label(uri) for uri in states]
        if states == self.states and names == self.names and not select:
            return
        select = select or self.current()
        if list(states) != list(self.states) or names != self.names:
            self.tree.clear()
            for uri in states:
                row = QTreeWidgetItem([self.label(uri), "", where(uri)])
                row.setIcon(0, engine_icon(uri))
                row.setData(0, Qt.UserRole, uri)
                row.setToolTip(2, where(uri))
                self.tree.addTopLevelItem(row)
        self.states, self.names = dict(states), names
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
        for key in ("rename", "remove"):
            self.buttons[key].setEnabled(bool(uri))
        order = list(self.states)
        self.buttons["up"].setEnabled(bool(uri) and uri != order[0])
        self.buttons["down"].setEnabled(bool(uri) and uri != order[-1])
        self.detail.setText(state if isinstance(state, str) else "")
