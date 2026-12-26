"""Compilar una imagen desde un Dockerfile, viendo su salida."""
import re
import threading
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (QCheckBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QPushButton,
                               QVBoxLayout, QWidget)

from ..backend import explain
from ..compose import clean_name, follow
from ..i18n import tr
from ..importer import Cancelled
from .tasks import on_ui, run_async

MOST_LINES = 5000


class BuildDialog(QDialog):
    """No impide usar la ventana principal. `built` da el nombre de la imagen cuando se pide un contenedor con ella."""
    built = Signal(str)

    def __init__(self, parent, engine):
        super().__init__(parent, windowTitle=tr("Build an image"))
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(760, 560)
        self.engine, self._stop, self._working, self._closed = engine, threading.Event(), False, False
        self.file, self.name = QLineEdit(placeholderText=tr("The file with the steps, usually called Dockerfile")), QLineEdit()
        self.arguments = QLineEdit(placeholderText=tr("Optional. For example: VERSION=3 LANGUAGE=en"))
        self.fresh = QCheckBox(tr("Check for a newer base image and repeat every step"))
        browse = QPushButton(tr("Browse…"), autoDefault=False, clicked=self._browse)
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.file, 1)
        row.addWidget(browse)
        self.form = QWidget()
        form = QFormLayout(self.form)
        form.setContentsMargins(0, 0, 0, 0)
        for label, widget in (("Dockerfile:", holder), (tr("Image name:"), self.name), (tr("Arguments:"), self.arguments), ("", self.fresh)):
            form.addRow(label, widget)
        self.output = QPlainTextEdit(readOnly=True, lineWrapMode=QPlainTextEdit.NoWrap, maximumBlockCount=MOST_LINES)
        self.output.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.status = QLabel(tr("Its steps run on this computer: only build files you trust."), wordWrap=True, textFormat=Qt.PlainText)
        self.start = QPushButton(tr("Build"), autoDefault=False, clicked=self._build)
        self.start.setProperty("primary", True)
        self.use = QPushButton(tr("Create container…"), autoDefault=False, visible=False, clicked=self._use)
        self.close_button = QPushButton(tr("Close"), autoDefault=False, clicked=self.close)
        bottom, layout = QHBoxLayout(), QVBoxLayout(self)
        bottom.addWidget(self.status, 1)
        for widget in (self.use, self.close_button, self.start):
            bottom.addWidget(widget)
        layout.addWidget(self.form)
        layout.addWidget(self.output, 1)
        layout.addLayout(bottom)
        self.file.textChanged.connect(self._look)
        self.name.textChanged.connect(self._sync)
        self._sync()

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "Dockerfile", str(Path(self.file.text() or Path.home())))
        if path:
            self.file.setText(path)

    def _look(self, text):
        if Path(text).is_file() and not self.name.text():
            self.name.setText((clean_name(Path(text).parent.name) or "app") + ":1")
        self._sync()

    def _sync(self, *_):
        good = re.fullmatch(r"[a-z0-9][\w.\-/:]*", self.name.text().strip()) and Path(self.file.text().strip()).is_file()
        self.start.setEnabled(bool(good) or self._working)
        self.start.setText(tr("Cancel") if self._working else tr("Build"))
        self.form.setEnabled(not self._working)

    def command(self) -> list[str]:
        path = Path(self.file.text().strip())
        found = [*self.engine, "build", "-t", self.name.text().strip(), "-f", str(path)]
        for pair in self.arguments.text().split():
            found += ["--build-arg", pair]
        return found + (["--pull", "--no-cache"] if self.fresh.isChecked() else []) + [str(path.parent)]

    def _build(self):
        if self._working:
            return self._stop.set()
        self._working = True
        self._stop.clear()
        self.output.clear()
        self.use.hide()
        self.status.setText(tr("Building…"))
        self._sync()

        def line(text):
            on_ui(lambda: self._closed or self.output.appendPlainText(text))

        def finish(text, good=False):
            self._working = False
            if not self._closed:
                self.status.setText(text)
                self.use.setVisible(good)
                self._sync()
        run_async(lambda: follow(self.command(), self._stop.is_set, line), lambda _: finish(tr("The image is ready."), True),
                  lambda exc: finish(tr("Cancelled.") if isinstance(exc, Cancelled) else explain(exc).splitlines()[-1]))
        return None

    def _use(self):
        self.built.emit(self.name.text().strip())
        self.close()

    def reject(self):
        self.close()

    def closeEvent(self, event):
        self._closed = True
        self._stop.set()  # cerrarla cancela lo que esté en curso
        super().closeEvent(event)
