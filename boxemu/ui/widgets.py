"""Controles compartidos por las vistas de la ventana principal."""
from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (QButtonGroup, QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu, QProgressBar,
                               QMessageBox, QPushButton, QSizePolicy, QToolButton, QVBoxLayout, QWidget)

from ..i18n import tr, trc
from .icons import icon

ALL, ON, MACHINES, CONTAINERS = "all", "on", "machines", "containers"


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
    """Trabajo largo en curso: no bloquea la ventana y se puede cancelar."""

    def __init__(self, title, on_cancel):
        super().__init__(objectName="tasks")
        self.title, self.bar = QLabel(title, textFormat=Qt.PlainText), QProgressBar(maximum=0)
        self.cancel = QPushButton(tr("Cancel"))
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

    def stopping(self):
        self.title.setText(tr("Cancelling and deleting the unfinished work…"))
        self.cancel.setEnabled(False)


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
    changed = Signal(str, str)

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
        layout.addWidget(self.text)
        layout.addLayout(row)
        if not vertical:
            self.text.setFixedWidth(260)
            layout.addStretch()
        self.text.textChanged.connect(self._emit)

    def value(self):
        return self.text.text(), next(k for k, chip in self.chips.items() if chip.isChecked())

    def _emit(self, *_):
        self.changed.emit(*self.value())

    def set_value(self, text, kind):
        """Sin avisar: lo usa la otra vista para quedar igual."""
        self.blockSignals(True)
        if self.text.text() != text:
            self.text.setText(text)
        self.chips[kind].setChecked(True)
        self.blockSignals(False)


class ActionBar(QWidget):
    """Solo los botones que sirven para lo seleccionado; el resto, en «Más»."""
    MAIN = ("start", "show", "browse", "pause")
    STOP = ("shutdown", "save", "poweroff")
    MORE = ("headless", "media", "reset", "clone", None, "group", "ungroup", None, "discard", "delete")

    def __init__(self, actions):
        super().__init__()
        self.actions_map = actions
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
        for key in (*self.MAIN, "settings"):
            self.buttons[key].setVisible(get(key).isEnabled())
        stop, more = self.buttons["stop"], self.buttons["more"]
        stop.setVisible(any(get(k).isEnabled() for k in self.STOP))
        self._fill(stop.menu(), [get(k) for k in self.STOP])
        self._fill(more.menu(), [k and get(k) for k in self.MORE])
        more.setVisible(any(k and get(k).isEnabled() for k in self.MORE))
        first = next((k for k in self.MAIN if get(k).isEnabled()), None)
        for key in self.MAIN:
            restyle(self.buttons[key], "primary", key == first)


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
