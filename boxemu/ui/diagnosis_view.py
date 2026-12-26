"""Pestaña «Diagnóstico» de un contenedor."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QHeaderView, QLabel, QPlainTextEdit, QPushButton,
                               QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from ..diagnosis import ADDED, CHANGED, DELETED, Diagnosis
from ..i18n import tr
from .icons import icon
from .widgets import tool
from .wizard import warning_label

KINDS = {ADDED: tr("New"), CHANGED: tr("Changed"), DELETED: tr("Deleted")}


def _table(titles) -> QTreeWidget:
    table = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True, objectName="flat")
    table.setHeaderLabels(titles)
    table.header().setSectionResizeMode(QHeaderView.ResizeToContents)
    return table


class DiagnosisView(QWidget):
    refresh_requested, inspection_requested = Signal(), Signal()

    def __init__(self):
        super().__init__()
        self.warning, self.form = warning_label(), QFormLayout()
        self.warning.hide()
        self.processes, self.files, self.note = _table([]), _table([tr("Change"), tr("File")]), QLabel(wordWrap=True, objectName="dim")
        lost = QWidget()
        column = QVBoxLayout(lost)
        column.setContentsMargins(0, 6, 0, 0)
        column.addWidget(self.note)
        column.addWidget(self.files, 1)
        self.tabs = QTabWidget()
        self.tabs.addTab(self.processes, icon("system"), tr("Processes"))
        self.tabs.addTab(lost, icon("storage"), tr("Files outside its volumes"))
        row, layout = QHBoxLayout(), QVBoxLayout(self)
        row.addWidget(tool(tr("Check again"), slot=self.refresh_requested.emit))
        row.addWidget(tool(tr("View everything Docker knows…"), slot=self.inspection_requested.emit))
        row.addStretch()
        layout.addWidget(self.warning)
        layout.addLayout(self.form)
        layout.addWidget(self.tabs, 1)
        layout.addLayout(row)

    def show_diagnosis(self, d: Diagnosis):
        self.warning.setText("\n".join(d.problems))
        self.warning.setVisible(bool(d.problems))
        while self.form.rowCount():
            self.form.removeRow(0)
        for title, text in d.lines:
            self.form.addRow(f"{title}:", QLabel(text, wordWrap=True, textFormat=Qt.PlainText, textInteractionFlags=Qt.TextSelectableByMouse))
        self.processes.clear()
        self.processes.setHeaderLabels(d.processes[0] if d.processes else [tr("It is stopped: it has no processes.")])
        self.processes.setColumnCount(len(d.processes[0]) if d.processes else 1)
        self.processes.addTopLevelItems([QTreeWidgetItem(list(row)) for row in d.processes[1:]])
        self.files.clear()
        self.files.addTopLevelItems([QTreeWidgetItem([KINDS.get(kind, ""), path]) for kind, path in d.files])
        text = tr("They are lost when the container is deleted or recreated.") if d.files else tr("It has not saved anything outside its volumes.")
        self.note.setText(text + (" " + tr("There are {count} more.", count=d.more_files) if d.more_files else ""))


class InspectionDialog(QDialog):
    def __init__(self, parent, name, text):
        super().__init__(parent, windowTitle=name)
        self.resize(760, 600)
        view = QPlainTextEdit(text, readOnly=True, lineWrapMode=QPlainTextEdit.NoWrap)
        view.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        box = QDialogButtonBox(QDialogButtonBox.Close)
        copy = QPushButton(tr("Copy"), autoDefault=False, clicked=lambda: (view.selectAll(), view.copy()))
        box.addButton(copy, QDialogButtonBox.ActionRole)
        box.button(QDialogButtonBox.Close).setText(tr("Close"))
        box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("Values that look like passwords are hidden."), objectName="dim"))
        layout.addWidget(view, 1)
        layout.addWidget(box)
