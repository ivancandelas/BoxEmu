"""Ventana «Verificar equipo»."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from .. import system_check as sc
from .tasks import run_async

COLUMNS = ["Herramienta o permiso", "Estado", "Para qué sirve", "Si no está", "Cómo resolverlo"]
COLORS = {sc.OK: "#2e8b4a", sc.MISSING: "#d64545", sc.WARNING: "#c77812",
          sc.NOT_APPLICABLE: "#7b8794"}
MARKS = {sc.OK: "✔", sc.MISSING: "✘", sc.WARNING: "⚠", sc.NOT_APPLICABLE: "—"}


def copy_button(text, label="Copiar"):
    button = QPushButton(label)

    def copy():
        QGuiApplication.clipboard().setText(text)
        button.setText("Copiado")
    button.clicked.connect(copy)
    return button


class CheckDialog(QDialog):
    def __init__(self, parent=None, system=None, probe=None):
        super().__init__(parent, windowTitle="Verificar equipo — BoxEmu")
        self.resize(1120, 680)
        self.system, self._probe = system or sc.detect_system(), probe
        self.checks: list[sc.Check] = []
        self.summary = QLabel(wordWrap=True)
        font = self.summary.font()
        font.setPointSize(font.pointSize() + 3)
        self.summary.setFont(font)
        note = QLabel(self.system.note, wordWrap=True, visible=bool(self.system.note))
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.NoSelection)
        self.table.setWordWrap(True)
        header = self.table.horizontalHeader()
        for column, width in enumerate((205, 135, 230, 230)):
            self.table.setColumnWidth(column, width)
        header.setSectionResizeMode(len(COLUMNS) - 1, QHeaderView.Stretch)
        header.sectionResized.connect(lambda *_: self.table.resizeRowsToContents())

        self.all_row = QWidget()
        row = QHBoxLayout(self.all_row)
        row.setContentsMargins(0, 0, 0, 0)
        self.all_command = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.all_command.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.all_copy = QPushButton("Copiar orden")
        self.all_copy.clicked.connect(
            lambda: QGuiApplication.clipboard().setText(self.install_command))
        row.addWidget(self.all_command, 1)
        row.addWidget(self.all_copy)
        self.install_command = ""

        self.again = QPushButton("Volver a comprobar")
        self.again.clicked.connect(self.refresh)
        close = QPushButton("Cerrar", default=True)
        close.clicked.connect(self.accept)
        bottom = QHBoxLayout()
        bottom.addWidget(QLabel("BoxEmu no ejecuta estas órdenes: cópialas en una terminal."), 1)
        bottom.addWidget(self.again)
        bottom.addWidget(close)
        layout = QVBoxLayout(self)
        for widget in (self.summary, note, self.table, self.all_row):
            layout.addWidget(widget)
        layout.setStretchFactor(self.table, 1)
        layout.addLayout(bottom)
        self.refresh()

    def refresh(self):
        self.again.setEnabled(False)
        self.all_row.hide()
        self.summary.setText("Comprobando…")
        run_async(lambda: sc.run_checks(self.system, self._probe), self._show, self._failed)

    def _failed(self, exc):
        self.again.setEnabled(True)
        self.summary.setText(f"No se pudo completar la verificación: {exc}")

    def _show(self, checks):
        self.checks = checks
        self.again.setEnabled(True)
        required = sc.missing_required(checks)
        optional = [c for c in checks if c.status in (sc.MISSING, sc.WARNING) and c not in required]
        if required:
            text = f"✘ {self.system.name}: falta lo imprescindible para usar BoxEmu."
        elif optional:
            text = (f"✔ {self.system.name}: BoxEmu puede funcionar. "
                    f"Opcional por revisar: {len(optional)}.")
        elif any(c.status == sc.NOT_APPLICABLE for c in checks):
            text = f"{self.system.name}: compatibilidad limitada."
        else:
            text = f"✔ {self.system.name}: todo está listo."
        self.summary.setText(text)

        self.table.setRowCount(0)
        self.table.setRowCount(len(checks))
        for row, c in enumerate(checks):
            kind = "Obligatorio" if c.required else "Opcional"
            state = f"{MARKS[c.status]} {sc.STATUS_TEXT[c.status]}"
            if c.detail:
                state += f"\n{c.detail}"
            for column, value in enumerate((f"{c.name}\n{kind}", state, c.purpose, c.impact)):
                item = QTableWidgetItem(value)
                item.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
                if column == 1:
                    item.setForeground(QColor(COLORS[c.status]))
                self.table.setItem(row, column, item)
            self.table.setItem(row, 4, QTableWidgetItem("" if c.fix else "Nada que hacer"))
            if c.fix:
                self.table.setCellWidget(row, 4, self._fix_cell(c))
        self.table.resizeRowsToContents()

        self.install_command = sc.install_all(self.system, checks)
        self.all_command.setText(f"Instalar todo lo que falta:\n{self.install_command}")
        self.all_row.setVisible(bool(self.install_command))

    @staticmethod
    def _fix_cell(check):
        cell = QWidget()
        row = QHBoxLayout(cell)
        row.setContentsMargins(6, 4, 6, 4)
        label = QLabel(check.fix, wordWrap=True, textFormat=Qt.PlainText)
        label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row.addWidget(label, 1)
        if check.command:
            row.addWidget(copy_button(check.fix))
        return cell
