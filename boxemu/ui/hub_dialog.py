"""Ventana «Buscar en Docker Hub»: elegir imagen y versión, descargar o crear."""
import threading

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QProgressBar,
                               QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from .. import hub
from ..backend import explain
from ..i18n import decimal, tr
from ..importer import Cancelled
from .icons import icon
from .tasks import on_ui, run_async
from .wizard import warning_label


def bytes_text(n) -> str:
    """Con múltiplos de 1024, como el tamaño que se pide al crear un disco."""
    if n < 0:
        return "—"
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return decimal(f"{n:.1f} GB")


class HubDialog(QDialog):
    """host: motor que busca y descarga. Al terminar, `choice` es la imagen y `create` si se
    quiere un contenedor con ella. Con picking, solo se elige."""

    def __init__(self, parent, host, picking=False):
        super().__init__(parent, windowTitle=tr("Search Docker Hub"))
        self.resize(760, 520)
        self.host, self.choice, self.create = host, "", False
        self._cancel, self._working, self._token = threading.Event(), False, 0
        self.term = QLineEdit(placeholderText=tr("What you are looking for: postgres, nginx, wordpress…"),
                              clearButtonEnabled=True)
        self.go = QPushButton(icon("show"), tr("Search"), default=True)
        self.results = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True)
        self.results.setHeaderLabels([tr("Image"), tr("Source"), tr("Stars"), tr("Description")])
        self.results.header().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.tag = QComboBox(editable=True, enabled=False)
        self.tag.setInsertPolicy(QComboBox.NoInsert)
        self.tag.setMinimumWidth(280)
        self.warning, self.status = warning_label(), QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.bar = QProgressBar(visible=False)
        self.make = QPushButton(icon("new"), tr("Use this image") if picking else tr("Create container…"))
        self.pull = QPushButton(icon("storage"), tr("Download only"), visible=not picking)
        cancel = QPushButton(tr("Cancel"))
        for button in (self.make, self.pull, cancel):
            button.setAutoDefault(False)
        head, version, foot = QHBoxLayout(), QHBoxLayout(), QHBoxLayout()
        head.addWidget(self.term, 1)
        head.addWidget(self.go)
        version.addWidget(QLabel(tr("Version:")))
        version.addWidget(self.tag)
        version.addStretch()
        foot.addStretch()
        for button in (self.make, self.pull, cancel):
            foot.addWidget(button)
        layout = QVBoxLayout(self)
        layout.addLayout(head)
        layout.addWidget(self.results, 1)
        layout.addLayout(version)
        for widget in (self.warning, self.status, self.bar):
            layout.addWidget(widget)
        layout.addLayout(foot)
        self.go.clicked.connect(self.search)
        self.results.currentItemChanged.connect(self._selected)
        self.make.clicked.connect(lambda: self._finish(True))
        self.pull.clicked.connect(self._download)
        cancel.clicked.connect(self.reject)
        self._selected()

    def search(self):
        term = self.term.text().strip()
        if not term:
            return
        self.go.setEnabled(False)
        self.status.setText(tr("Searching…"))

        def show(found):
            self.go.setEnabled(True)
            self.status.setText("" if found else tr("No images were found."))
            self.results.clear()
            for f in found:
                item = QTreeWidgetItem([f.name, tr("Official") if f.official else tr("Community"), str(f.stars),
                                        f.description])
                item.setData(0, Qt.UserRole, f)
                item.setToolTip(3, f.description)
                if f.official:
                    item.setIcon(1, icon("snapshot"))
                self.results.addTopLevelItem(item)
            if found:
                self.results.setCurrentItem(self.results.topLevelItem(0))

        def failed(exc):
            self.go.setEnabled(True)
            self.status.setText(explain(exc))
        run_async(lambda: self.host.search(term), show, failed)

    def _current(self):
        item = self.results.currentItem()
        return item.data(0, Qt.UserRole) if item else None

    def _selected(self, *_):
        found = self._current()
        self._token += 1
        token = self._token
        for widget in (self.tag, self.make, self.pull):
            widget.setEnabled(bool(found))
        self.tag.clear()
        self.warning.setVisible(bool(found and not found.official))
        if not found:
            return
        self.warning.setText(tr("It is published by a third party, not necessarily by Docker or the original project. "
                                "Check who it is before using it."))
        self.tag.setEditText(hub.suggest_tag(found.name, []))

        def show(tags):
            if token != self._token:
                return
            for t in tags:
                self.tag.addItem(f"{t.name}  ({bytes_text(t.size)})", t.name)
            self.tag.setEditText(hub.suggest_tag(found.name, tags))
            if not tags:
                self.status.setText(tr("There are no versions for this computer's architecture."))
        run_async(lambda: hub.tags(found.name), show, lambda exc: token == self._token and
                  self.status.setText(explain(exc)))

    def image(self) -> str:
        text = self.tag.currentText().split("  (")[0].strip()
        return f"{self._current().name}:{text or 'latest'}"

    def _finish(self, create):
        self.choice, self.create = self.image(), create
        self.accept()

    def _download(self):
        image = self.image()
        self._busy(True)
        self.status.setText(tr("Downloading {image}…", image=image))
        progress = lambda value: on_ui(lambda: self.bar.setValue(int(value)))
        run_async(lambda: self.host.pull(image, progress, self._cancel.is_set),
                  lambda _: (self._busy(False), self._finish(False)), self._failed)

    def _busy(self, on):
        self._working = on
        self._cancel.clear()
        self.bar.setValue(0)
        self.bar.setVisible(on)
        for widget in (self.term, self.go, self.results, self.tag, self.make, self.pull):
            widget.setEnabled(not on)

    def _failed(self, exc):
        self._busy(False)
        self.status.setText(tr("Download cancelled.") if isinstance(exc, Cancelled) else explain(exc))

    def reject(self):
        if self._working:
            self.status.setText(tr("Cancelling…"))
            self._cancel.set()
        else:
            super().reject()
