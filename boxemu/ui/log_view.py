"""Registro con búsqueda, filtro y guardar."""
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFontDatabase, QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import QCheckBox, QFileDialog, QHBoxLayout, QLineEdit, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget

from ..i18n import tr
from .icons import icon


class LogView(QWidget):
    """show_text() respeta lo que se esté leyendo, copiando o buscando."""

    times_changed = Signal()

    def __init__(self, name="registro"):
        super().__init__()
        self.name, self._text = name, ""
        self.view = QPlainTextEdit(readOnly=True, lineWrapMode=QPlainTextEdit.NoWrap)
        self.view.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.term = QLineEdit(placeholderText=tr("Search in the log"), clearButtonEnabled=True)
        self.only = QCheckBox(tr("Only matching lines"), checked=True)
        self.save = QPushButton(icon("storage"), tr("Save…"), autoDefault=False)
        self.row = QHBoxLayout()
        self.row.addWidget(self.term, 1)
        self.times = QCheckBox(tr("With time"), visible=False, toggled=self.times_changed.emit)
        self.row.addWidget(self.only)
        self.row.addWidget(self.times)
        self.row.addWidget(self.save)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.addLayout(self.row)
        layout.addWidget(self.view, 1)
        self.term.textChanged.connect(lambda: self._render(False))
        self.term.returnPressed.connect(self.next)
        self.only.toggled.connect(lambda: self._render(False))
        self.save.clicked.connect(self._save)
        QShortcut(QKeySequence.Find, self, self.term.setFocus, context=Qt.WidgetWithChildrenShortcut)

    def text(self) -> str:
        return self._text

    def show_text(self, text, same=True):
        """same: es el mismo registro que antes, y no uno de otra máquina."""
        if text == self._text and same:
            return
        self._text = text
        self._render(same)

    def _render(self, same):
        term, text = self.term.text().casefold(), self._text
        if term and self.only.isChecked():
            text = "\n".join(line for line in text.splitlines() if term in line.casefold())
        old, view = self.view.toPlainText(), self.view
        if text == old:
            return
        bar, cursor = view.verticalScrollBar(), view.textCursor()
        place = bar.value() if same and bar.value() < bar.maximum() else None
        if same and old and text.startswith(old):  # solo creció: se añade lo nuevo sin perder la selección
            chosen = cursor.anchor(), cursor.position()
            tail = QTextCursor(view.document())
            tail.movePosition(QTextCursor.End)
            tail.insertText(text[len(old):])
            cursor.setPosition(chosen[0])
            cursor.setPosition(chosen[1], QTextCursor.KeepAnchor)
            view.setTextCursor(cursor)
        elif same and cursor.hasSelection():
            return  # cambió entero; se espera a que terminen de copiar
        else:
            view.setPlainText(text)
        bar.setValue(bar.maximum() if place is None else place)

    def next(self):
        """La siguiente coincidencia; al llegar al final, vuelve a empezar."""
        if self.term.text() and not self.view.find(self.term.text()):
            self.view.moveCursor(QTextCursor.Start)
            self.view.find(self.term.text())

    def _save(self):
        path, _ = QFileDialog.getSaveFileName(self, tr("Save log"), str(Path.home() / f"{self.name}.log"))
        if path:
            try:
                Path(path).write_text(self.view.toPlainText() + "\n")
            except OSError as exc:
                self.view.setPlainText(tr("“{path}” could not be saved: {exc}", path=path, exc=exc.strerror))
