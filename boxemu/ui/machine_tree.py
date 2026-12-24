"""Lista de máquinas: selección múltiple y arrastrar máquinas a un grupo."""
from PySide6.QtCore import QItemSelectionModel, QMimeData, Qt, Signal
from PySide6.QtGui import QColor, QDrag, QPainter, QPen
from PySide6.QtWidgets import QLabel, QTreeWidget

from ..i18n import trn
from . import theme

VM_ROLE, HOST_ROLE, GROUP_ROLE = Qt.UserRole, Qt.UserRole + 1, Qt.UserRole + 2
MIME = "application/x-boxemu-machines"


class MachineTree(QTreeWidget):
    dropped = Signal(object, str)  # máquinas y grupo; vacío = fuera de los grupos

    def __init__(self, movable):
        """movable(máquinas): si se pueden cambiar de grupo ahora."""
        super().__init__(headerHidden=True, indentation=8, mouseTracking=True)
        self._movable, self._dragged, self._target = movable, [], None
        self.setSelectionMode(QTreeWidget.ExtendedSelection)
        self.setDragDropMode(QTreeWidget.DragDrop)
        self.setDropIndicatorShown(False)  # la que trae Qt ofrece «entre dos filas», y aquí no hay orden que cambiar
        self.setAutoExpandDelay(600)

    def select(self, item):
        """Solo ese, aunque haya una tecla pulsada."""
        self.setCurrentItem(item, 0, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)

    def only(self):
        """El elemento elegido, si es uno solo."""
        chosen = self.selectedItems()
        return chosen[0] if len(chosen) == 1 else None

    def picked(self) -> list:
        """Las máquinas elegidas, y las de los grupos elegidos; nunca lo que oculta el filtro."""
        found = {}
        for item in self.selectedItems():
            group = item.data(0, GROUP_ROLE)
            for leaf in [item.child(n) for n in range(item.childCount())] if group else [item]:
                vm = leaf.data(0, VM_ROLE)
                if vm and not leaf.isHidden():
                    found[vm.key] = vm
        return list(found.values())

    # --- Arrastrar -------------------------------------------------------------------
    def startDrag(self, _actions):
        vms = self.picked()
        if not vms or not self._movable(vms):
            return
        mime, drag = QMimeData(), QDrag(self)
        mime.setData(MIME, b"1")
        drag.setMimeData(mime)
        drag.setPixmap(self._label(vms[0].name if len(vms) == 1 else trn("{count} selected", "{count} selected",
                                                                         len(vms))))
        self._dragged = vms
        try:
            drag.exec(Qt.MoveAction)
        finally:
            self._dragged = []
            self.aim(None)

    def _label(self, text):
        label = QLabel(text, textFormat=Qt.PlainText)
        label.setStyleSheet(f"background: {theme.color('soft')}; color: {theme.color('ink')}; padding: 6px 12px;")
        label.adjustSize()
        return label.grab()

    def _place(self, pos):
        """(elemento que se resalta, grupo) bajo el ratón, o None si ahí no se puede soltar."""
        item = self.itemAt(pos)
        if item and item.data(0, VM_ROLE):
            item = item.parent()
        if not item or not self._dragged:
            return None
        group, uri = item.data(0, GROUP_ROLE), item.data(0, HOST_ROLE)
        if group:
            uri, name = group
        else:
            name = ""
        if any(vm.uri != uri for vm in self._dragged) or all(vm.group == name for vm in self._dragged):
            return None
        return item, name

    def aim(self, item):
        """Resalta dónde caería. Al rehacer la lista hay que soltarlo: ese elemento deja de existir."""
        if item is not self._target:
            self._target = item
            self.viewport().update()

    def dragEnterEvent(self, event):
        event.setAccepted(event.source() is self and event.mimeData().hasFormat(MIME))

    def dragMoveEvent(self, event):
        super().dragMoveEvent(event)  # desplaza la lista cerca de los bordes y abre los grupos cerrados
        place = self._place(event.position().toPoint()) if event.source() is self else None
        self.aim(place[0] if place else None)
        event.accept() if place else event.ignore()

    def dragLeaveEvent(self, event):
        self.aim(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        place = self._place(event.position().toPoint()) if event.source() is self else None
        self.aim(None)
        if not place:
            return event.ignore()
        event.accept()
        self.stopAutoScroll()
        self.setState(QTreeWidget.NoState)
        self.dropped.emit(list(self._dragged), place[1])

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._target:
            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QPen(QColor(theme.color("accent")), 2))
            painter.drawRoundedRect(self.visualItemRect(self._target).adjusted(1, 1, -3, -1), 6, 6)
