"""Contenedores con una imagen más nueva: verlos y elegir cuáles actualizar."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout

from .. import image_updates
from ..backend import explain
from ..i18n import tr, trn
from ..image_updates import NEW, UNKNOWN
from .icons import container_icon
from .tasks import run_async


class ImageUpdatesDialog(QDialog):
    """`chosen` da los Status que hay que actualizar; aquí no se cambia nada."""
    chosen = Signal(list)

    def __init__(self, parent, hosts, visible):
        super().__init__(parent, windowTitle=tr("Update images"))
        self.resize(820, 520)
        self.hosts = hosts
        about = QLabel(tr("BoxEmu asks each registry whether the same tag has a newer image. Updating downloads it and creates the container "
                          "again with its volumes and options; for Compose, with its file."), wordWrap=True, objectName="dim")
        self.list = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True, objectName="flat")
        self.list.setHeaderLabels([tr("Container"), tr("Image"), tr("Status")])
        self.list.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.status = QLabel(tr("Asking the registries…"), wordWrap=True, textFormat=Qt.PlainText)
        self.ok = QPushButton(tr("Update selected"), enabled=False, autoDefault=False, clicked=self._accept)
        self.ok.setProperty("primary", True)
        row, layout = QHBoxLayout(), QVBoxLayout(self)
        row.addWidget(self.status, 1)
        row.addWidget(QPushButton(tr("Close"), autoDefault=False, clicked=self.reject))
        row.addWidget(self.ok)
        layout.addWidget(about)
        layout.addWidget(self.list, 1)
        layout.addLayout(row)
        self.list.itemChanged.connect(self._sync)
        run_async(lambda: image_updates.check(hosts, visible), self._show, lambda exc: self.status.setText(explain(exc)))

    def _show(self, found):
        self.list.blockSignals(True)
        for s in found:
            item = QTreeWidgetItem([s.vm.name, s.image, s.text])
            item.setIcon(0, container_icon(s.vm.kind))
            item.setToolTip(2, s.text)
            item.setData(0, Qt.UserRole, s)
            if s.state in (NEW, UNKNOWN):  # sin poder comprobarlo también se puede intentar
                item.setCheckState(0, Qt.Unchecked)
            self.list.addTopLevelItem(item)
        self.list.blockSignals(False)
        count = sum(s.state == NEW for s in found)
        self.status.setText(trn("{count} container can be updated.", "{count} containers can be updated.", count) if count else
                            tr("There is nothing to update."))
        self._sync()

    def picked(self) -> list:
        items = (self.list.topLevelItem(i) for i in range(self.list.topLevelItemCount()))
        return [i.data(0, Qt.UserRole) for i in items if i.checkState(0) == Qt.Checked]

    def _sync(self, *_):
        self.ok.setEnabled(bool(self.picked()))

    def _accept(self):
        self.chosen.emit(self.picked())
        self.accept()
