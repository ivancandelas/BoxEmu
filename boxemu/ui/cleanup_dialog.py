"""Recuperar espacio: qué se puede borrar, cuánto ocupa y nada marcado de antemano."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout

from .. import cleanup
from ..backend import explain
from ..cleanup import ALL, CACHE, IMAGE, NETWORK, OLD, UNTAGGED, VOLUME
from ..i18n import tr
from .hub_dialog import bytes_text
from .icons import icon
from .tasks import run_async
from .widgets import confirm
from .wizard import warning_label

GROUPS = {
    CACHE: (tr("Build cache"), tr("It is created again when needed; the next build takes longer.")),
    UNTAGGED: (tr("Untagged images"), tr("They are usually left over from building or updating.")),
    IMAGE: (tr("Images no container uses"), tr("They are downloaded again when needed, unless they were built on this computer.")),
    VOLUME: (tr("Volumes no container uses"), tr("They may hold data you want: once deleted, it cannot be recovered.")),
    NETWORK: (tr("Networks no container uses"), "")}


class CleanupDialog(QDialog):
    def __init__(self, parent, hosts):
        """hosts: [(conexión, etiqueta)]"""
        super().__init__(parent, windowTitle=tr("Free up space"))
        self.resize(760, 560)
        self.hosts, self._working = hosts, False
        self.host = QComboBox(visible=len(hosts) > 1)
        for _, label in hosts:
            self.host.addItem(label)
        about = QLabel(tr("Things no container uses, not even a stopped one. Nothing is selected for you."), wordWrap=True, objectName="dim")
        self.list = QTreeWidget(alternatingRowColors=True, objectName="flat")
        self.list.setHeaderLabels([tr("Name"), tr("Size"), tr("Details")])
        self.list.header().setStretchLastSection(True)
        self.list.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.list.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.status, self.warning = QLabel(wordWrap=True, textFormat=Qt.PlainText), warning_label()
        self.warning.hide()
        self.ok = QPushButton(tr("Delete selected…"), enabled=False, autoDefault=False, clicked=self._delete)
        self.close_button = QPushButton(tr("Close"), autoDefault=False, clicked=self.reject)
        row, layout = QHBoxLayout(), QVBoxLayout(self)
        row.addWidget(self.status, 1)
        row.addWidget(self.close_button)
        row.addWidget(self.ok)
        for widget in (about, self.host):
            layout.addWidget(widget)
        layout.addWidget(self.list, 1)
        layout.addWidget(self.warning)
        layout.addLayout(row)
        self.list.itemChanged.connect(self._sync)
        self.host.currentIndexChanged.connect(self.reload)
        self.reload()

    def current(self):
        return self.hosts[self.host.currentIndex()][0]

    def _busy(self, on, text=""):
        self._working = on
        self.status.setText(text)
        for widget in (self.host, self.list):
            widget.setEnabled(not on)
        self.ok.setEnabled(not on and bool(self.picked()))

    def reload(self, *_):
        host = self.current()
        self.list.clear()
        self._busy(True, tr("Measuring… It may take a while if there are large volumes."))

        def failed(exc):
            self._busy(False, explain(exc))
        run_async(lambda: cleanup.find(host), self._show, failed)

    def _show(self, found):
        self.list.blockSignals(True)
        for kind, (title, note) in GROUPS.items():
            items = sorted((i for i in found if i.kind == kind), key=lambda i: (-i.size, i.name))
            if not items:
                continue
            total = max(i.size for i in items) if kind == CACHE else sum(max(0, i.size) for i in items)
            top = QTreeWidgetItem([title, bytes_text(total) if total else "", note])
            top.setIcon(0, icon("network" if kind == NETWORK else "storage"))
            top.setToolTip(2, note)
            if kind != CACHE:  # sus dos filas se contienen: se elige una
                top.setFlags(top.flags() | Qt.ItemIsAutoTristate | Qt.ItemIsUserCheckable)
                top.setCheckState(0, Qt.Unchecked)
            self.list.addTopLevelItem(top)
            for i in items:
                row = QTreeWidgetItem([i.name, bytes_text(i.size) if i.size >= 0 else "", i.detail])
                row.setToolTip(0, i.name)
                row.setData(0, Qt.UserRole, i)
                row.setCheckState(0, Qt.Unchecked)
                top.addChild(row)
            top.setExpanded(len(items) <= 12)
        self.list.blockSignals(False)
        self._busy(False, "" if found else tr("There is nothing to delete."))

    def picked(self) -> list:
        tops = [self.list.topLevelItem(n) for n in range(self.list.topLevelItemCount())]
        rows = [top.child(n) for top in tops for n in range(top.childCount())]
        return [r.data(0, Qt.UserRole) for r in rows if r.checkState(0) == Qt.Checked]

    def _sync(self, *_):
        chosen = self.picked()
        whole = any(i.kind == CACHE and i.id == ALL for i in chosen)
        total = sum(max(0, i.size) for i in chosen if not (whole and i.kind == CACHE and i.id == OLD))
        self.status.setText(tr("Selected: {size}", size=bytes_text(total)) if chosen else "")
        self.ok.setEnabled(bool(chosen) and not self._working)

    def _delete(self):
        chosen, host = self.picked(), self.current()
        volumes = [i.name for i in chosen if i.kind == VOLUME]
        names = [f"{GROUPS[CACHE][0]}: {i.name}" if i.kind == CACHE else i.name for i in chosen]
        text = "\n".join(names[:12]) + (tr("\n… and {value} more", value=len(names) - 12) if len(names) > 12 else "")
        if volumes:
            text += "\n\n" + tr("The data in these volumes is lost forever:") + "\n" + "\n".join(volumes)
        if not confirm(self, tr("Delete"), tr("Delete what you selected?"), text + "\n\n" + tr("This cannot be undone."), tr("Delete")):
            return
        self._busy(True, tr("Deleting…"))

        def done(result):
            deleted, problems = result
            self.warning.setText("\n".join(problems))
            self.warning.setVisible(bool(problems))
            self.reload()

        def failed(exc):
            self._busy(False, explain(exc))
        run_async(lambda: cleanup.delete(host, chosen), done, failed)
