"""Controles compartidos por las vistas de la ventana principal."""
import sys
from typing import NamedTuple

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QTextLayout
from PySide6.QtWidgets import (QApplication, QButtonGroup, QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu, QProgressBar,
                               QMessageBox, QPushButton, QSizePolicy, QToolButton, QVBoxLayout, QWidget)

from ..i18n import tr, trc
from ..backend import OFF, PAUSED, RUNNING, SAVED, STATE_TEXT
from .icons import icon, kind_label

ALL, ON, MACHINES, CONTAINERS = "all", "on", "machines", "containers"
ATTENTION = "attention"


class Filter(NamedTuple):
    text: str = ""
    chip: str = ALL
    states: frozenset = frozenset()  # vacío: cualquiera
    kinds: frozenset = frozenset()


class CheckMenu(QMenu):
    """Sigue abierto al marcar, para elegir varias cosas de una vez."""

    def mouseReleaseEvent(self, event):
        action = self.actionAt(event.position().toPoint())
        if action and action.isCheckable():
            action.trigger()
        else:
            super().mouseReleaseEvent(event)


def keys(shortcut) -> str:
    """Como se escribe ese atajo en este equipo: en un Mac, «Ctrl+K» es ⌘K."""
    return QKeySequence(shortcut).toString(QKeySequence.NativeText) if sys.platform == "darwin" else shortcut


def tool(text="", icon_name=None, slot=None, primary=False, tip="") -> QToolButton:
    button = QToolButton(text=text, toolTip=tip, focusPolicy=Qt.StrongFocus)
    button.setProperty("button", True)
    button.setProperty("primary", primary)
    button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon if icon_name else Qt.ToolButtonTextOnly)
    if icon_name:
        button.setIcon(icon(icon_name))
        button.setIconSize(QSize(16, 16))
    if slot:
        button.clicked.connect(lambda *_: slot())
    return button


class ShortButton(QToolButton):
    """Cambia a un texto corto cuando no cabe el completo."""

    def __init__(self, text, short, slot):
        super().__init__(text=text, toolTip=text, focusPolicy=Qt.StrongFocus)
        self.setProperty("button", True)
        self.setAccessibleName(text)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.long, self.short = text, short
        self.clicked.connect(lambda *_: slot())

    def _size(self, text):
        size = super().sizeHint()
        width = self.fontMetrics().horizontalAdvance
        return QSize(size.width() - width(self.text()) + width(text), size.height())

    def sizeHint(self):
        return self._size(self.long)

    def minimumSizeHint(self):
        return self._size(self.short)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(self.long if self.width() >= self.sizeHint().width() else self.short)


def can_draw(text) -> bool:
    """Si alguna tipografía instalada tiene esos caracteres."""
    layout = QTextLayout(text, QApplication.font())
    layout.beginLayout()
    layout.createLine()
    layout.endLayout()
    return all(all(run.glyphIndexes()) for run in layout.glyphRuns())


def restyle(widget, name, value):
    if widget.property(name) != value:
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)


class Gauge(QWidget):
    """Nombre, valor y barra."""

    def __init__(self, name):
        super().__init__()
        self.name, self.value = QLabel(name, objectName="dim"), QLabel()
        self.bar = QProgressBar(textVisible=False, maximum=1000, objectName="gauge")
        self.bar.setAccessibleName(name)
        top = QHBoxLayout()
        top.addWidget(self.name)
        top.addStretch()
        top.addWidget(self.value)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addLayout(top)
        layout.addWidget(self.bar)

    def show_value(self, percent, text):
        self.value.setText(text)
        self.bar.setValue(round(10 * max(0, min(100, percent or 0))))


class Banner(QFrame):
    """Aviso dentro de la ventana: qué pasó y, si se puede, un botón que lo resuelve."""

    def __init__(self):
        super().__init__(objectName="banner")
        self.title = QLabel(objectName="bannerTitle", textFormat=Qt.PlainText, wordWrap=True)
        self.text = QLabel(textFormat=Qt.PlainText, wordWrap=True)
        self.text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        texts, self.row = QVBoxLayout(), QHBoxLayout(self)
        texts.setSpacing(2)
        texts.addWidget(self.title)
        texts.addWidget(self.text)
        self.row.setContentsMargins(14, 8, 14, 8)
        self.row.addLayout(texts, 1)
        self.buttons: list[QPushButton] = []
        self.hide()

    def tell(self, title, text, *actions):
        """actions: (texto, función). Siempre se añade «Cerrar»."""
        for button in self.buttons:
            self.row.removeWidget(button)
            button.deleteLater()
        self.buttons = []
        for label, slot in (*actions, (tr("Close"), None)):
            button = QPushButton(label)
            button.clicked.connect(lambda _=False, s=slot: (self.hide(), s and s()))
            self.row.addWidget(button, 0, Qt.AlignTop)
            self.buttons.append(button)
        self.title.setText(title)
        self.text.setText(text)
        self.text.setVisible(bool(text))
        self.show()


class Toast(QFrame):
    """Mensaje breve abajo, con una acción opcional como «Deshacer»."""

    def __init__(self, parent):
        super().__init__(parent, objectName="toast")
        self.text, self.button = QLabel(textFormat=Qt.PlainText), QPushButton()
        row = QHBoxLayout(self)
        row.setContentsMargins(16, 8, 10, 8)
        row.setSpacing(16)
        row.addWidget(self.text)
        row.addWidget(self.button)
        self._slot = None
        self.button.clicked.connect(lambda: (self.hide(), self._slot()))
        self.timer = QTimer(self, singleShot=True, interval=10000)
        self.timer.timeout.connect(self.hide)
        parent.installEventFilter(self)
        self.hide()

    def tell(self, text, action="", slot=None):
        self.text.setText(text)
        self.button.setText(action)
        self.button.setVisible(bool(action))
        self._slot = slot
        self._place()
        self.show()
        self.raise_()
        self.timer.start()

    def _place(self):
        self.adjustSize()
        self.move((self.parent().width() - self.width()) // 2, self.parent().height() - self.height() - 16)

    def eventFilter(self, _, event):
        if event.type() == QEvent.Resize:
            self._place()
        return False


class TaskRow(QFrame):
    """Trabajo largo en curso: no bloquea la ventana. Sin on_cancel, no se puede interrumpir."""

    def __init__(self, title, on_cancel=None):
        super().__init__(objectName="tasks")
        self.title, self.bar = QLabel(title, textFormat=Qt.PlainText), QProgressBar(maximum=0)
        self.cancel = QPushButton(tr("Cancel"))
        self.can_cancel = on_cancel is not None
        self.cancel.setVisible(self.can_cancel)
        if on_cancel:
            self.cancel.clicked.connect(on_cancel)
        self.bar.setFixedWidth(260)
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 6, 14, 6)
        row.addWidget(self.title, 1)
        row.addWidget(self.bar)
        row.addWidget(self.cancel)

    def show_progress(self, percent):
        self.bar.setMaximum(100)
        self.bar.setValue(int(percent))

    def stopping(self, text=""):
        self.title.setText(text or tr("Cancelling and deleting the unfinished work…"))
        self.cancel.setEnabled(False)


def grow_to_fit(dialog):
    """Con textos que se parten en líneas, Qt no agranda la ventana solo: los aplasta."""
    dialog.layout().activate()
    need = max(dialog.layout().totalHeightForWidth(dialog.width()), dialog.layout().totalMinimumSize().height())
    dialog.setMinimumHeight(need)
    if dialog.height() < need:
        dialog.resize(dialog.width(), need)


class Expander(QToolButton):
    """Muestra u oculta las opciones que casi nadie necesita."""

    def __init__(self, text, content):
        super().__init__(text=text, checkable=True, autoRaise=True, arrowType=Qt.RightArrow,
                         focusPolicy=Qt.StrongFocus)
        self.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.content = content
        content.hide()
        self.toggled.connect(self._toggle)

    def _toggle(self, on):
        self.setArrowType(Qt.DownArrow if on else Qt.RightArrow)
        self.content.setVisible(on)


class FilterBar(QWidget):
    changed = Signal(object)  # Filter

    def __init__(self, vertical):
        super().__init__()
        self.text = QLineEdit(placeholderText=tr("Search"), clearButtonEnabled=True)
        self.text.setAccessibleName(tr("Search machines and containers"))
        self.chips, group, row = {}, QButtonGroup(self), QHBoxLayout()
        row.setSpacing(5)
        for key, label in ((ALL, tr("All")), (ON, trc("filter", "Running")), (MACHINES, tr("Machines")), (CONTAINERS,
            tr("Containers"))):
            chip = tool(label)
            chip.setProperty("chip", True)
            chip.setCheckable(True)
            chip.setChecked(key == ALL)
            chip.clicked.connect(self._emit)
            group.addButton(chip)
            row.addWidget(chip)
            self.chips[key] = chip
        if vertical:
            row.addStretch()
        layout = QVBoxLayout(self) if vertical else QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.menu, self.checks = CheckMenu(self), {}
        self.more = tool(trc("search", "Filter"))
        self.more.setPopupMode(QToolButton.InstantPopup)
        self.more.setMenu(self.menu)
        self._kinds, self._states = frozenset(), frozenset()
        self.set_kinds(())
        search = QHBoxLayout()
        search.addWidget(self.text, 1)
        search.addWidget(self.more)
        layout.addLayout(search)
        layout.addLayout(row)
        if not vertical:
            self.text.setFixedWidth(260)
            layout.addStretch()
        self.text.textChanged.connect(self._emit)

    def set_kinds(self, kinds):
        """Los tipos que hay ahora mismo; lo elegido se conserva."""
        wanted = [*sorted({*kinds, *self._kinds}, key=lambda k: kind_label(k)[0].lower())]
        if self.checks and wanted == [key for group, key in self.checks if group == "kind"]:
            return
        self.menu.clear()
        self.checks = {}
        self.clear = self.menu.addAction(tr("Clear filters"), lambda: self.changed.emit(Filter()))
        for group, title, entries in (
                ("state", tr("Status"), [(s, STATE_TEXT[s]) for s in (RUNNING, PAUSED, SAVED, OFF)]
                 + [(ATTENTION, tr("Need attention"))]),
                ("kind", tr("Type"), [(k, kind_label(k)[0]) for k in wanted])):
            if entries:
                self.menu.addSection(title)
            for key, label in entries:
                action = self.checks[group, key] = self.menu.addAction(label)
                action.setCheckable(True)
                action.triggered.connect(self._checked)
        self._show_checks()

    def _checked(self, *_):
        self._states, self._kinds = (frozenset(k for (g, k), a in self.checks.items() if g == group and a.isChecked())
                                     for group in ("state", "kind"))
        self._emit()

    def _show_checks(self):
        for (group, key), action in self.checks.items():
            action.setChecked(key in (self._states if group == "state" else self._kinds))
        count = len(self._states) + len(self._kinds)
        self.more.setText(trc("search", "Filter") + (f" ({count})" if count else ""))
        self.clear.setEnabled(self.value() != Filter())

    def value(self) -> Filter:
        return Filter(self.text.text(), next(k for k, chip in self.chips.items() if chip.isChecked()), self._states,
                      self._kinds)

    def _emit(self, *_):
        self.changed.emit(self.value())

    def set_value(self, wanted: Filter):
        """Sin avisar: lo usa la otra vista para quedar igual."""
        self.blockSignals(True)
        if self.text.text() != wanted.text:
            self.text.setText(wanted.text)
        self.chips[wanted.chip].setChecked(True)
        self._states, self._kinds = wanted.states, wanted.kinds
        self._show_checks()
        self.blockSignals(False)


class ActionBar(QWidget):
    """Solo los botones que sirven para lo seleccionado; el resto, y los que no caben, en «Más»."""
    MAIN = ("start", "show", "browse", "pause")
    STOP = ("shutdown", "save", "poweroff")
    MORE = ("files", "headless", "media", "reset", "clone", "export", "backups", None, "group", "ungroup", None, "discard", "delete")

    def __init__(self, actions):
        super().__init__()
        self.actions_map = actions
        self._wanted = []
        self.buttons = {}
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        for key in (*self.MAIN, "stop", "settings", "more"):
            if key in actions:
                button = tool()
                button.setDefaultAction(actions[key])
                button.setToolButtonStyle(Qt.ToolButtonTextOnly)
            elif key == "stop":
                button = tool(tr("Shut down"), slot=self._stop)
                button.setPopupMode(QToolButton.MenuButtonPopup)
                button.setMenu(QMenu(button))
            else:
                button = tool(tr("More"))
                button.setPopupMode(QToolButton.InstantPopup)
                button.setMenu(QMenu(button))
            button.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
            layout.addWidget(button)
            self.buttons[key] = button
        layout.addStretch()

    def _stop(self):
        action = self.actions_map["shutdown"]
        action.trigger() if action.isEnabled() else self.buttons["stop"].showMenu()

    @staticmethod
    def _fill(menu, actions):
        menu.clear()
        for action in actions:
            if action is None:
                menu.addSeparator()
            elif action.isEnabled():
                menu.addAction(action)

    def sync(self, busy):
        self.setEnabled(not busy)
        if busy:
            return  # se conservan los botones para que no salten
        get = self.actions_map.get
        some = {"stop": self.STOP, "more": [k for k in self.MORE if k]}
        self._wanted = [k for k in self.buttons if any(get(x).isEnabled() for x in some.get(k, (k,)))]
        self._fill(self.buttons["stop"].menu(), [get(k) for k in self.STOP])
        first = next((k for k in self.MAIN if get(k).isEnabled()), None)
        for key in self.MAIN:
            restyle(self.buttons[key], "primary", key == first)
        self._fit()
        self.updateGeometry()

    def _width(self, keys):
        return sum(self.buttons[k].sizeHint().width() for k in keys) + self.layout().spacing() * max(0, len(keys) - 1)

    def _essential(self):
        """El primero, apagar y «Más»: siempre a la vista."""
        return [k for k in self.buttons if k in ("stop", "more") or k == next(iter(self._wanted), None)]

    def _fit(self):
        shown, moved = list(self._wanted), []
        for key in reversed([k for k in self._wanted if k not in self._essential()]):
            if self._width(shown) <= self.width():
                break
            shown.remove(key)
            moved.insert(0, key)
            if "more" not in shown:
                shown.append("more")
        for key, button in self.buttons.items():
            button.setVisible(key in shown)
        extra = [*moved, None] if moved else []
        self._fill(self.buttons["more"].menu(), [k and self.actions_map.get(k) for k in (*extra, *self.MORE)])

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def sizeHint(self):
        return QSize(self._width(self._wanted), super().sizeHint().height())

    def minimumSizeHint(self):
        return QSize(min(self._width(self._essential()), self._width(self._wanted) or 0), super().minimumSizeHint().height())


def confirm(parent, title, text, detail="", action="") -> bool:
    """Pregunta antes de algo que puede perderse. El botón dice lo que hará; Intro y Escape cancelan."""
    box = QMessageBox(QMessageBox.Warning, title, text, parent=parent)
    box.setInformativeText(detail)
    accept = box.addButton(action or title, QMessageBox.DestructiveRole)
    cancel = box.addButton(tr("Cancel"), QMessageBox.RejectRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    return box.clickedButton() is accept
