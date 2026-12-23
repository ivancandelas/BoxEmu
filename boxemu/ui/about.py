"""Ventana «Acerca de», la misma en todo BoxEmu."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QVBoxLayout

from .. import AUTHOR, SPONSOR, __version__
from .icons import icon

URL = "https://github.com/ivancandelas/BoxEmu"


class AboutDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent, windowTitle="Acerca de BoxEmu")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setMinimumWidth(400)
        column = QVBoxLayout(self, spacing=8)
        column.setContentsMargins(28, 24, 28, 16)
        logo = QLabel(alignment=Qt.AlignCenter)
        logo.setPixmap(icon("general").pixmap(72, 72))
        column.addWidget(logo)
        self.text = QLabel(
            f"<h2>BoxEmu</h2><p>Versión {__version__}</p>"
            "<p>Máquinas virtuales y contenedores en una sola ventana.</p>"
            f"<p>Autor: <b>{AUTHOR}</b><br>Sponsored by <b>{SPONSOR}</b></p>"
            f'<p><a href="{URL}">Código fuente</a> · Licencia GPL-3.0</p>'
            "<p><small>No está afiliado a Oracle, VMware ni Docker.</small></p>",
            alignment=Qt.AlignCenter, wordWrap=True, openExternalLinks=True)
        column.addWidget(self.text)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        column.addWidget(buttons)
        buttons.button(QDialogButtonBox.Close).setFocus()
