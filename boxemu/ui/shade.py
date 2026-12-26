"""Oscurece la ventana de atrás mientras hay un diálogo abierto, para que se distingan."""
from PySide6.QtCore import QEvent, QObject, Qt, QTimer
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
        self.watched: set[QWidget] = set()
        app.focusWindowChanged.connect(self._focused)

    def _focused(self, *_):
        for dialog in list(self.covers):  # los que dejan usar la de atrás, solo mientras se está en ellos
            if not dialog.isModal() and dialog.parentWidget().window().isActiveWindow():
                self._uncover(dialog)
        for window in (QApplication.activeWindow(), QApplication.activeModalWidget()):
            self.cover(window)
            self.watch(window)

    def watch(self, window):
        """El foco no basta: el escritorio puede no dárselo al diálogo. Qt avisa a cada ventana cuando otra la bloquea."""
        if window and window not in self.watched:
            self.watched.add(window)
            window.installEventFilter(self)
            window.destroyed.connect(lambda *_: self.watched.discard(window))

    def cover(self, dialog):
        """Oscurece la ventana a la que pertenece el diálogo hasta que se cierre."""
        if not isinstance(dialog, QDialog) or dialog in self.covers or not dialog.isVisible():
            return
        parent = dialog.parentWidget() and dialog.parentWidget().window()
        if parent and parent.isVisible():
            self.covers[dialog] = _Cover(parent)
            if frame := getattr(parent, "frame", None):
                frame.raise_rim()  # las esquinas siguen recortadas
            self.watch(dialog)

    def _uncover(self, dialog):
        cover = self.covers.pop(dialog)
        cover.hide()
        cover.deleteLater()

    def _blocked(self):
        self.cover(QApplication.activeModalWidget())

    @staticmethod
    def _refocus():
        """Al cerrar un diálogo, el que siga abierto recibe el teclado."""
        if (left := QApplication.activeModalWidget()) and not left.isActiveWindow():
            left.raise_()
            left.activateWindow()

    def eventFilter(self, dialog, event):
        if event.type() == QEvent.Hide and dialog in self.covers:
            self._uncover(dialog)
            QTimer.singleShot(0, self._refocus)
        elif event.type() == QEvent.WindowBlocked:  # el diálogo aún no se ve
            QTimer.singleShot(0, self._blocked)
        return False
