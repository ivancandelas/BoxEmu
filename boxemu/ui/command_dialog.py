"""Buscador de acciones (Ctrl+K)."""
import unicodedata

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout

from ..i18n import tr


def plain(text) -> str:
    """Sin mayúsculas ni acentos, para buscar «maquina» y encontrar «Máquina»."""
    return "".join(c for c in unicodedata.normalize("NFD", text.lower()) if not unicodedata.combining(c))


class CommandDialog(QDialog):
    def __init__(self, parent, commands):
        """commands: [(texto, icono, función)]"""
        super().__init__(parent, windowTitle=tr("Search for an action"))
        self.resize(560, 420)
        self.edit = QLineEdit(placeholderText=tr("Type what you want to do"))
        self.list = QListWidget(objectName="flat")
        self.none = QLabel(tr("No action matches."), objectName="dim")
        for text, image, slot in commands:
            item = QListWidgetItem(image, text, self.list)
            item.setData(Qt.UserRole, slot)
        layout = QVBoxLayout(self)
        for widget in (self.edit, self.none, self.list):
            layout.addWidget(widget)
        self.edit.installEventFilter(self)
        self.edit.textChanged.connect(self._filter)
        self.edit.returnPressed.connect(lambda: self._choose(self.list.currentItem()))
        self.list.itemClicked.connect(self._choose)
        self._filter("")

    def _shown(self):
        return [i for n in range(self.list.count()) if not (i := self.list.item(n)).isHidden()]

    def _filter(self, text):
        words = plain(text).split()
        for n in range(self.list.count()):
            item = self.list.item(n)
            item.setHidden(not all(w in plain(item.text()) for w in words))
        shown = self._shown()
        self.none.setVisible(not shown)
        self.list.setCurrentItem(shown[0] if shown else None)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Up, Qt.Key_Down):
            shown = self._shown()
            if shown:
                step = 1 if event.key() == Qt.Key_Down else -1
                self.list.setCurrentItem(shown[(shown.index(self.list.currentItem()) + step) % len(shown)])
            return True
        return super().eventFilter(watched, event)

    def _choose(self, item):
        if item and not item.isHidden():
            self.accept()
            item.data(Qt.UserRole)()
