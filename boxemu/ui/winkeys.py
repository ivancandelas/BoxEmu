"""Que la tecla Windows, Alt+Tab y demás atajos de Windows lleguen a la máquina."""
from __future__ import annotations

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from .. import windows

KEYS = {windows.LEFT_WIN: Qt.Key_Meta, windows.RIGHT_WIN: Qt.Key_Meta, windows.TAB: Qt.Key_Tab, windows.ESCAPE: Qt.Key_Escape,
        windows.SPACE: Qt.Key_Space, windows.F4: Qt.Key_F4}


class ShortcutGrabber:
    """Como ShortcutInhibitor en Wayland, para la pantalla de una máquina."""

    def __init__(self, screen):
        self._screen = screen
        self._keys = windows.KeyGrab(self._deliver, lambda: screen.hasFocus() and not QApplication.activePopupWidget())

    def grab(self, _window):
        self._keys.grab()

    def release(self):
        self._keys.release()

    def _deliver(self, vk, down, again):
        """Al momento, no en la cola: la tecla siguiente podría adelantarse."""
        event = QKeyEvent(QEvent.KeyPress if down else QEvent.KeyRelease, KEYS[vk], Qt.NoModifier, windows.CODES[vk], vk, 0,
                          " " if vk == windows.SPACE else "", again)
        QApplication.sendEvent(self._screen, event)
