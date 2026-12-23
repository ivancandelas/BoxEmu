"""Oscurece la ventana de atrás mientras hay un diálogo abierto, para que se distingan."""
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QApplication, QDialog, QWidget

from . import theme


class _Cover(QWidget):
    """Capa sobre toda la ventana; no estorba al ratón ni al teclado."""

    def __init__(self, window):
        super().__init__(window)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setGeometry(window.rect())
        window.installEventFilter(self)
        self.show()
        self.raise_()

    def eventFilter(self, window, event):
        if event.type() == QEvent.Resize:
            self.setGeometry(window.rect())
        return False

    def paintEvent(self, _):
        QPainter(self).fillRect(self.rect(), QColor(0, 0, 0, 150 if theme.is_dark() else 95))


class Shade(QObject):
    def __init__(self, app: QApplication):
        super().__init__(app)
        self.covers: dict[QDialog, _Cover] = {}
        app.focusWindowChanged.connect(lambda *_: self.cover(app.activeModalWidget()))

    def cover(self, dialog):
        """Oscurece la ventana a la que pertenece el diálogo hasta que se cierre."""
        if not isinstance(dialog, QDialog) or dialog in self.covers or not dialog.isVisible():
            return
        parent = dialog.parentWidget() and dialog.parentWidget().window()
        if parent and parent.isVisible():
            self.covers[dialog] = _Cover(parent)
            if frame := getattr(parent, "frame", None):
                frame.raise_rim()  # las esquinas siguen recortadas
            dialog.installEventFilter(self)

    def eventFilter(self, dialog, event):
        if event.type() == QEvent.Hide and dialog in self.covers:
            dialog.removeEventFilter(self)
            cover = self.covers.pop(dialog)
            cover.hide()
            cover.deleteLater()
        return False
