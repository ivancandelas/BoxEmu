"""Ventana «Descargar una imagen de instalación»: el catálogo de `isos.py`."""
import threading
from pathlib import Path

from PySide6.QtCore import QStandardPaths, Qt
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QProgressBar, QPushButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout)

from .. import isos
from ..advice import size
from ..backend import explain
from ..i18n import tr
from ..importer import Cancelled
from .icons import icon, os_icon
from .tasks import on_ui, run_async

WINDOWS = "https://www.microsoft.com/software-download/windows11"


class IsoDialog(QDialog):
    """Al aceptar, `path` es la ISO descargada y comprobada."""

    def __init__(self, parent):
        super().__init__(parent, windowTitle=tr("Download an installation image"))
        self.resize(720, 540)
        self.path = ""
        self.folder = Path(QStandardPaths.writableLocation(QStandardPaths.DownloadLocation))
        self._cancel, self._working = threading.Event(), False
        self.term = QLineEdit(placeholderText=tr("Search: Debian, desktop, server…"), clearButtonEnabled=True)
        self.list = QTreeWidget(alternatingRowColors=True, expandsOnDoubleClick=False, objectName="flat")
        self.list.setHeaderLabels([tr("System"), tr("Contents"), tr("Size"), tr("Without questions")])
        self.list.headerItem().setToolTip(3, tr("BoxEmu can answer the installer for you."))
        for column in (0, 2, 3):
            self.list.header().setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.list.header().setSectionResizeMode(1, QHeaderView.Stretch)
        self.list.header().setStretchLastSection(False)
        page = tr("its page")
        note = QLabel(tr("Official images, for 64-bit PCs. BoxEmu checks each one and keeps it in your downloads folder. Windows "
                         "is not here because Microsoft only offers it on {link}.",
                         link=f'<a href="{WINDOWS}">{page}</a>'),
                      wordWrap=True, textFormat=Qt.RichText, openExternalLinks=True, objectName="dim")
        self.status, self.bar = QLabel(wordWrap=True, textFormat=Qt.PlainText), QProgressBar(visible=False)
        self.retry = QPushButton(tr("Try again"), visible=False, autoDefault=False)
        self.get = QPushButton(icon("storage"), tr("Download and use"), enabled=False, default=True)
        self.get.setProperty("primary", True)
        cancel = QPushButton(tr("Cancel"), autoDefault=False)
        state, foot = QHBoxLayout(), QHBoxLayout()
        state.addWidget(self.status, 1)
        state.addWidget(self.retry)
        foot.addStretch()
        foot.addWidget(cancel)
        foot.addWidget(self.get)
        layout = QVBoxLayout(self)
        layout.addWidget(self.term)
        layout.addWidget(self.list, 1)
        layout.addWidget(note)
        layout.addLayout(state)
        layout.addWidget(self.bar)
        layout.addLayout(foot)
        self.term.textChanged.connect(self._filter)
        self.list.currentItemChanged.connect(self._selected)
        self.list.itemClicked.connect(lambda item, _: item.childCount() and item.setExpanded(not item.isExpanded()))
        self.list.itemActivated.connect(lambda item, _: item.data(0, Qt.UserRole) and self._download())
        self.retry.clicked.connect(self._load)
        self.get.clicked.connect(self._download)
        cancel.clicked.connect(self.reject)
        self._load()

    def _load(self):
        self.retry.hide()
        self.list.clear()
        self.status.setText(tr("Reading the list of images…"))

        def show(result):
            found, missing = result
            groups = {}
            for iso in found:
                if iso.system not in groups:
                    groups[iso.system] = group = QTreeWidgetItem([iso.system])
                    group.setIcon(0, os_icon(iso.os_id))
                    self.list.addTopLevelItem(group)
                item = QTreeWidgetItem([iso.name, iso.detail, self._size(iso), tr("Yes") if iso.auto else ""])
                item.setData(0, Qt.UserRole, iso)
                groups[iso.system].addChild(item)
            self.status.setText(tr("No answer from: {names}", names=", ".join(missing)) if missing else "")
            self.retry.setVisible(bool(missing))
            self._filter()
        run_async(isos.catalog, show, lambda exc: (self.status.setText(explain(exc)), self.retry.show()))

    def _size(self, iso) -> str:
        """El tamaño, o que ya está: al usarla se comprueba, sin descargarla otra vez."""
        try:
            if (self.folder / iso.result.file).stat().st_size == iso.result.size:
                return tr("Already downloaded")
        except OSError:
            pass
        return size(iso.size // 2**20)

    def _filter(self, *_):
        words = self.term.text().casefold().split()
        for i in range(self.list.topLevelItemCount()):
            group, shown = self.list.topLevelItem(i), 0
            for n in range(group.childCount()):
                item = group.child(n)
                text = " ".join((group.text(0), item.text(0), item.text(1))).casefold()
                item.setHidden(not all(w in text for w in words))
                shown += not item.isHidden()
            group.setHidden(not shown)
            group.setExpanded(bool(words))
        if (item := self.list.currentItem()) and (item.isHidden() or item.parent() and item.parent().isHidden()):
            self.list.setCurrentItem(None)  # no descargar algo que ya no se ve
        self._selected()

    def _current(self) -> isos.Iso | None:
        item = self.list.currentItem()
        return item.data(0, Qt.UserRole) if item else None

    def _selected(self, *_):
        self.get.setEnabled(bool(self._current()) and not self._working)

    def _download(self):
        iso = self._current()
        if not iso or self._working:
            return
        self._busy(True)
        self.status.setText(tr("Downloading {image}…", image=iso.name))
        shown = -1

        def progress(value):  # llega cientos de veces por segundo
            nonlocal shown
            if int(value) != shown:
                shown = int(value)
                on_ui(lambda n=shown: self.bar.setValue(n))
        run_async(lambda: isos.fetch(iso, self.folder, progress, self._cancel.is_set), self._done, self._failed)

    def _done(self, path):
        self._busy(False)
        self.path = str(path)
        self.accept()

    def _failed(self, exc):
        self._busy(False)
        self.status.setText(tr("Download cancelled.") if isinstance(exc, Cancelled) else explain(exc))

    def _busy(self, on):
        self._working = on
        self._cancel.clear()
        self.bar.setValue(0)
        self.bar.setVisible(on)
        for widget in (self.term, self.list, self.retry):
            widget.setEnabled(not on)
        self._selected()

    def reject(self):
        if self._working:
            self.status.setText(tr("Cancelling…"))
            self._cancel.set()
        else:
            super().reject()
