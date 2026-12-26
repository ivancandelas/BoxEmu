"""Archivos de un contenedor o de un volumen: recorrerlos y copiarlos."""
import threading
from datetime import datetime
from pathlib import PurePosixPath

from PySide6.QtCore import QStandardPaths, Qt
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu, QProgressBar,
                               QPushButton, QStyle, QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from ..backend import explain
from ..container_files import Files
from ..i18n import tr
from ..importer import Cancelled
from .hub_dialog import bytes_text
from .icons import icon
from .tasks import on_ui, run_async
from .widgets import confirm


class FilesDialog(QDialog):
    """No impide usar la ventana principal. files: un `Files` sin abrir; esta ventana lo abre y lo cierra."""

    def __init__(self, parent, files: Files, title):
        super().__init__(parent, windowTitle=title)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setAcceptDrops(True)
        self.resize(760, 540)
        self.files, self._busy, self._closed, self._stop = files, False, False, threading.Event()
        self.path = QLineEdit("/")
        up = QPushButton(self.style().standardIcon(QStyle.SP_FileDialogToParent), "", autoDefault=False, clicked=self.up)
        up.setToolTip(tr("Up one folder"))
        self.list = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True, objectName="flat")
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.setHeaderLabels([tr("Name"), tr("Size"), tr("Changed")])
        self.list.header().setStretchLastSection(False)
        self.list.header().setSectionResizeMode(0, QHeaderView.Stretch)
        for column in (1, 2):
            self.list.header().setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.status, self.bar = QLabel(wordWrap=True, textFormat=Qt.PlainText), QProgressBar(visible=False)
        self.get = QPushButton(icon("storage"), tr("Copy to this computer…"), autoDefault=False, clicked=self._download)
        self.put = QPushButton(icon("add"), tr("Bring here"), autoDefault=False)
        menu = QMenu(self.put)
        menu.addAction(tr("Files…"), lambda: self._send(QFileDialog.getOpenFileNames(self, self.put.text())[0]))
        menu.addAction(tr("A folder…"), lambda: self._send([p for p in [QFileDialog.getExistingDirectory(self, self.put.text())] if p]))
        self.put.setMenu(menu)
        self.close_button = QPushButton(tr("Close"), autoDefault=False, clicked=self.reject)
        top, bottom, layout = QHBoxLayout(), QHBoxLayout(), QVBoxLayout(self)
        top.addWidget(up)
        top.addWidget(self.path, 1)
        for widget in (self.get, self.put, None, self.close_button):
            bottom.addWidget(widget) if widget else bottom.addStretch()
        layout.addLayout(top)
        layout.addWidget(self.list, 1)
        layout.addWidget(QLabel(tr("You can also drop files here."), objectName="dim"))
        layout.addWidget(self.status)
        layout.addWidget(self.bar)
        layout.addLayout(bottom)
        self.now = "/"
        self.path.returnPressed.connect(lambda: self.go(self.path.text()))
        self.list.itemDoubleClicked.connect(lambda item, _: self._enter(item))
        self.list.itemSelectionChanged.connect(self._sync)
        self._work(tr("Opening…"), lambda *_: self.files.__enter__(), lambda _: self.go("/"))

    def _sync(self):
        self.get.setEnabled(not self._busy and bool(self.list.selectedItems()))
        self.put.setEnabled(not self._busy)
        self.path.setEnabled(not self._busy)
        self.list.setEnabled(not self._busy)

    def _work(self, text, work, on_done, progress=False):
        self._busy = True
        self._stop.clear()
        self.status.setText(text)
        self.bar.setMaximum(0)
        self.bar.setVisible(progress)
        self._sync()

        def finish(message=""):
            self._busy = False
            if self._closed:  # se cerró mientras trabajaba
                run_async(self.files.close)
                return False
            self.bar.hide()
            self.status.setText(message)
            self._sync()
            return True

        def show(percent):
            if self._busy and not self._closed:
                self.bar.setMaximum(100)
                self.bar.setValue(int(percent))
        run_async(lambda: work(lambda value: on_ui(lambda: show(value)), self._stop.is_set), lambda result: finish() and on_done(result),
                  lambda exc: finish(tr("Cancelled.") if isinstance(exc, Cancelled) else explain(exc)))

    # --- Recorrer ----------------------------------------------------------------------
    def go(self, path):
        path = str(PurePosixPath("/") / path)

        def show(entries):
            self.now = path
            self.path.setText(path)
            self.list.clear()
            for e in entries:
                item = QTreeWidgetItem([e.name, "" if e.kind == "dir" else bytes_text(e.size),
                                        datetime.fromtimestamp(e.changed).strftime("%Y-%m-%d %H:%M") if e.changed else ""])
                item.setIcon(0, self.style().standardIcon({"dir": QStyle.SP_DirIcon, "link": QStyle.SP_FileLinkIcon}.get(e.kind, QStyle.SP_FileIcon)))
                item.setData(0, Qt.UserRole, e)
                self.list.addTopLevelItem(item)
            if not entries:
                self.status.setText(tr("It is empty."))
        self._work(tr("Reading…"), lambda *_: self.files.list(path), show)

    def up(self):
        if not self._busy:
            self.go(str(PurePosixPath(self.now).parent))

    def _enter(self, item):
        if item.data(0, Qt.UserRole).kind in ("dir", "link"):
            self.go(str(PurePosixPath(self.now) / item.text(0)))

    # --- Copiar ------------------------------------------------------------------------
    def _download(self):
        names = [i.text(0) for i in self.list.selectedItems()]
        start = QStandardPaths.writableLocation(QStandardPaths.DownloadLocation)
        folder = QFileDialog.getExistingDirectory(self, tr("Copy to this computer"), start)
        if not folder or not names:
            return
        paths = [str(PurePosixPath(self.now) / n) for n in names]

        def work(progress, cancelled):
            done = [self.files.download(p, folder, progress, cancelled) for p in paths]
            return [d[0].name for d in done], [s for d in done for s in d[1]]

        def told(result):
            text = tr("Copied to {folder}: {names}", folder=folder, names=", ".join(result[0][:6]) + ("…" if len(result[0]) > 6 else ""))
            if result[1]:
                text += "\n" + tr("These could not be copied, because they are special files or point outside: {names}",
                                  names=", ".join(result[1][:6]) + ("…" if len(result[1]) > 6 else ""))
            self.status.setText(text)
        self._work(tr("Copying…"), work, told, True)

    def _send(self, paths):
        if not paths or self._busy:
            return
        names = {p.rstrip("/").rpartition("/")[2] for p in paths}
        here = {self.list.topLevelItem(i).text(0) for i in range(self.list.topLevelItemCount())}
        if (same := sorted(names & here)) and not confirm(self, tr("Replace"), tr("Replace what is already here?"), "\n".join(same[:12])):
            return
        where = self.now
        self._work(tr("Copying…"), lambda *report: self.files.upload(paths, where, *report), lambda _: self.go(where), True)

    def dragEnterEvent(self, event):
        if not self._busy and any(u.isLocalFile() for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        event.acceptProposedAction()
        self._send(paths)

    def reject(self):
        """También al cerrar la ventana: QDialog pasa por aquí. Llamar a close() desde aquí impediría que se cierre."""
        self._closed = True
        self._stop.set()
        if not self._busy:
            run_async(self.files.close)
        super().reject()
