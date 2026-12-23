"""Ventana «Acerca de», la misma en todo BoxEmu."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QVBoxLayout

from .. import AUTHOR, SPONSOR, __version__
from ..i18n import tr
from .icons import app_icon

URL = "https://github.com/ivancandelas/BoxEmu"


class AboutDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent, windowTitle=tr("About BoxEmu"))
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setMinimumWidth(400)
        column = QVBoxLayout(self, spacing=8)
        column.setContentsMargins(28, 24, 28, 16)
        logo = QLabel(alignment=Qt.AlignCenter)
        logo.setPixmap(app_icon().pixmap(88, 88))
        column.addWidget(logo)
        self.text = QLabel(
            tr("<h2>BoxEmu</h2><p>Version {version}</p><p>Virtual machines and containers in a single "
               "window.</p><p>Author: <b>{author}</b><br>Sponsored by <b>{sponsor}</b></p><p><a href=\"{url}\">Source "
               "code</a> · GPL-3.0 license</p><p><small>Not affiliated with Oracle, VMware or Docker.</small></p>",
               version=__version__, author=AUTHOR, sponsor=SPONSOR, url=URL),
            alignment=Qt.AlignCenter, wordWrap=True, openExternalLinks=True)
        column.addWidget(self.text)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        column.addWidget(buttons)
        buttons.button(QDialogButtonBox.Close).setFocus()
