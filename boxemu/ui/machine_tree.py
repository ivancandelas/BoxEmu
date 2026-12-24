"""Listas de máquinas: selección múltiple y arrastrar máquinas a un grupo."""
from PySide6.QtCore import QItemSelectionModel, QMimeData, Qt, Signal
from PySide6.QtGui import QColor, QDrag, QPainter, QPen
from PySide6.QtWidgets import QLabel, QTreeWidget

from ..i18n import trn
from . import theme

VM_ROLE, HOST_ROLE, GROUP_ROLE = Qt.UserRole, Qt.UserRole + 1, Qt.UserRole + 2
MIME = "application/x-boxemu-machines"


class DragTree(QTreeWidget):
    """Arrastrar máquinas dentro de la lista. Quien hereda dice cuáles se arrastran y dónde caen."""
    moved = Signal(object, str)  # máquinas y grupo; vacío = fuera de los grupos
    joined = Signal(object)  # se soltaron sobre otra sin grupo: hacen uno nuevo con ella
    refused = Signal(str)  # por qué no se puede

    def __init__(self, groups, **options):
        super().__init__(**options)
        self.groups_, self._dragged, self._target, self._why = groups, [], None, ""
        self._landed = None  # (máquinas que ya estaban ahí, grupo)
        self.setDragDropMode(QTreeWidget.DragDrop)
        self.setDropIndicatorShown(False)  # la que trae Qt ofrece «entre dos filas», y aquí no hay orden que cambiar
        self.setAutoExpandDelay(600)

    def picked(self) -> list:
        raise NotImplementedError

    def machine_at(self, item):
        raise NotImplementedError

    def startDrag(self, _actions):
        vms = self.picked()
        if not vms:
            return
        if why := self.groups_.why_not(vms):
            return self.refused.emit(why)
        mime, drag = QMimeData(), QDrag(self)
        mime.setData(MIME, b"1")
        drag.setMimeData(mime)
        drag.setPixmap(self._label(vms[0].name if len(vms) == 1 else trn("{count} selected", "{count} selected",
                                                                         len(vms))))
        self._dragged, self._why, self._landed = vms, "", None
        try:
            done = drag.exec(Qt.MoveAction)
        finally:
            self._dragged = []
            self.aim(None)
        # Al final y no en dropEvent: ahí el escritorio sigue a medio arrastre y no se debe abrir una pregunta.
        if self._landed:
            others, name = self._landed
            self.joined.emit([*vms, *others]) if name is None else self.moved.emit(vms, name)
        elif done == Qt.IgnoreAction and self._why:
            self.refused.emit(self._why)

    def _label(self, text):
        label = QLabel(text, textFormat=Qt.PlainText)
        label.setStyleSheet(f"background: {theme.color('soft')}; color: {theme.color('ink')}; padding: 6px 12px;")
        label.adjustSize()
        return label.grab()

    def _place(self, pos):
        """(elemento que se resalta, grupo) bajo el ratón; None como grupo es uno nuevo. O None si ahí no se puede."""
        self._why = ""
        item = self.itemAt(pos)
        if not item or not self._dragged:
            return None
        inside = [self.groups_.of(vm)[1] for vm in self._dragged]
        vm, group = self.machine_at(item), item.data(0, GROUP_ROLE)
        if vm:
            if self._why_not_with(vm) or vm.key in {v.key for v in self._dragged}:
                return None
            group = self.groups_.of(vm)
            if not group[1]:
                return item, None
            item = item.parent() or item
        if group and group[0]:
            self._why = self.groups_.why_not([self._any_of(item)] if self._any_of(item) else [])
            return None
        if not group and not item.data(0, HOST_ROLE):
            return None
        name = group[1] if group else ""
        return None if all(one == name for one in inside) else (item, name)

    def _why_not_with(self, vm):
        self._why = self.groups_.why_not([vm])
        return self._why

    def _any_of(self, item):
        return next((vm for n in range(item.childCount()) if (vm := self.machine_at(item.child(n)))), None)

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
        self._why = ""
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        place = self._place(event.position().toPoint()) if event.source() is self else None
        self.stopAutoScroll()
        self.setState(QTreeWidget.NoState)
        if not place:
            self.aim(None)
            return event.ignore()
        event.accept()
        item, name = place
        self._landed = [self.machine_at(item)] if name is None else [], name
        self.aim(None)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._target:
            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QPen(QColor(theme.color("accent")), 2))
            painter.drawRoundedRect(self.visualItemRect(self._target).adjusted(1, 1, -3, -1), 6, 6)


class MachineTree(DragTree):
    def __init__(self, groups):
        super().__init__(groups, headerHidden=True, indentation=8, mouseTracking=True)
        self.setSelectionMode(QTreeWidget.ExtendedSelection)

    def machine_at(self, item):
        return item.data(0, VM_ROLE)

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
