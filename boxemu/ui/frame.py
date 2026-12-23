"""Barra integrada: los controles y los botones de la ventana en una sola franja, sin barra de título."""
import subprocess

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, QSettings, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QShortcut
from PySide6.QtWidgets import QAbstractButton, QApplication, QLabel, QMenu, QToolButton, QWidget

from ..i18n import tr
from . import theme

RADIUS, GRIP, CORNER = 12, 5, 14
CLOSE, MINIMIZE, MAXIMIZE = "close", "minimize", "maximize"
NAMES = {CLOSE: tr("Close"), MINIMIZE: tr("Minimize"), MAXIMIZE: tr("Maximize")}
STANDARD = ([], [MINIMIZE, MAXIMIZE, CLOSE])


def wanted() -> bool:
    return QSettings("boxemu", "boxemu").value("integrated_bar", False, bool)


def remember(on):
    QSettings("boxemu", "boxemu").setValue("integrated_bar", on)


def parse_layout(text):
    """«close,minimize:maximize» → botones de la izquierda y de la derecha."""
    if ":" not in text:
        return STANDARD
    sides = [[b for b in side.split(",") if b in NAMES] for side in text.strip().strip("'").split(":", 1)]
    return tuple(sides) if CLOSE in sides[0] + sides[1] else STANDARD


def _desktop_setting(key):
    try:
        return subprocess.run(["gsettings", "get", "org.gnome.desktop.wm.preferences", key], capture_output=True,
                              text=True, timeout=1).stdout.strip().strip("'")
    except (OSError, subprocess.SubprocessError):
        return ""


class WindowButton(QAbstractButton):
    def __init__(self, kind, slot):
        super().__init__(toolTip=NAMES[kind], accessibleName=NAMES[kind], focusPolicy=Qt.NoFocus)
        self.kind = kind
        self.setAttribute(Qt.WA_Hover)
        self.clicked.connect(lambda *_: slot())

    def sizeHint(self):
        return QSize(30, 30)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        center = QRectF(self.rect()).center()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.color("line" if self.underMouse() or self.isDown() else "hover")))
        p.drawEllipse(center, 12, 12)
        p.setPen(QPen(QColor(theme.color("ink")), 1.5, Qt.SolidLine, Qt.RoundCap))
        p.setBrush(Qt.NoBrush)
        p.translate(center)
        if self.kind == MINIMIZE:
            p.drawLine(QPointF(-4, 3.5), QPointF(4, 3.5))
        elif self.kind == CLOSE:
            p.drawLine(QPointF(-3.5, -3.5), QPointF(3.5, 3.5))
            p.drawLine(QPointF(-3.5, 3.5), QPointF(3.5, -3.5))
        elif self.window().isMaximized():
            p.drawRect(QRectF(-4, -1.5, 5.5, 5.5))
            p.drawPolyline([QPointF(-1.5, -4), QPointF(4, -4), QPointF(4, 1.5)])
        else:
            p.drawRect(QRectF(-4, -4, 8, 8))


class _Rim(QWidget):
    """Recorta las esquinas y dibuja el borde encima de todo."""

    def __init__(self, window):
        super().__init__(window)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        whole, inside = QPainterPath(), QPainterPath()
        whole.addRect(QRectF(self.rect()))
        inside.addRoundedRect(QRectF(self.rect()), RADIUS, RADIUS)
        p.setCompositionMode(QPainter.CompositionMode_Clear)
        p.fillPath(whole - inside, Qt.black)
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        p.setPen(QColor(theme.color("dim" if theme.is_dark() else "line")))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), RADIUS - .5, RADIUS - .5)


class _Grip(QWidget):
    """Franja del borde que cambia el tamaño; el movimiento lo hace el escritorio."""

    def __init__(self, window, edges):
        super().__init__(window)
        self.edges = edges
        across, down = edges & (Qt.LeftEdge | Qt.RightEdge), edges & (Qt.TopEdge | Qt.BottomEdge)
        if across and down:
            same = edges in (Qt.LeftEdge | Qt.TopEdge, Qt.RightEdge | Qt.BottomEdge)
            self.setCursor(Qt.SizeFDiagCursor if same else Qt.SizeBDiagCursor)
        else:
            self.setCursor(Qt.SizeHorCursor if across else Qt.SizeVerCursor)

    def place(self, w, h):
        e = self.edges
        across, down = e & (Qt.LeftEdge | Qt.RightEdge), e & (Qt.TopEdge | Qt.BottomEdge)
        if across and down:
            self.setGeometry(0 if e & Qt.LeftEdge else w - CORNER, 0 if e & Qt.TopEdge else h - CORNER, CORNER, CORNER)
        elif across:
            self.setGeometry(0 if e & Qt.LeftEdge else w - GRIP, CORNER, GRIP, h - 2 * CORNER)
        else:
            self.setGeometry(CORNER, 0 if e & Qt.TopEdge else h - GRIP, w - 2 * CORNER, GRIP)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.window().windowHandle().startSystemResize(self.edges)


class Frame(QObject):
    """Convierte `bar` (con su fila `row`) en la barra de título de `window` cuando está activa.

    `title_at` es el lugar de la fila donde va el nombre de la ventana."""

    def __init__(self, window, bar, row, title_at, title=None, shortcuts=True):
        super().__init__(window)
        self.window, self.bar, self.on, self._press = window, bar, False, None
        self.rim = _Rim(window)
        L, R, T, B = Qt.LeftEdge, Qt.RightEdge, Qt.TopEdge, Qt.BottomEdge
        self.grips = [_Grip(window, e) for e in (L, R, T, B, L | T, R | T, L | B, R | B)]
        self.title = QLabel(title or window.windowTitle(), objectName="barTitle", textFormat=Qt.PlainText)
        if title is None:
            window.windowTitleChanged.connect(self.title.setText)
        row.insertWidget(title_at, self.title)
        row.insertStretch(title_at + 1)
        self.menu_button = QToolButton(text="☰", toolTip=tr("Menu (F10)") if shortcuts else tr("Menu"),
                                       accessibleName=tr("Menu"),
                                       focusPolicy=Qt.StrongFocus if shortcuts else Qt.NoFocus)
        self.menu_button.setProperty("button", True)
        self.menu_button.setProperty("bare", True)
        self.menu_button.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(self.menu_button)
        self.menu_button.setMenu(menu)
        row.addWidget(self.menu_button)
        actions = {MINIMIZE: window.showMinimized, MAXIMIZE: self.toggle_maximized, CLOSE: window.close}
        self.extras, self.keys = [self.title, self.menu_button], []
        left, right = parse_layout(_desktop_setting("button-layout"))
        for place, kinds in ((0, reversed(left)), (None, right)):
            for kind in kinds:
                button = WindowButton(kind, actions[kind])
                row.insertWidget(0, button) if place == 0 else row.addWidget(button)
                self.extras.append(button)
        self.double_click = _desktop_setting("action-double-click-titlebar")
        for action in window.menuBar().actions():
            menu.addMenu(action.menu())
            if shortcuts:
                window.addActions(list(self._leaves(action.menu())))  # siguen sirviendo con el menú oculto
                letter = action.text().partition("&")[2][:1]
                if letter:
                    self._key(f"Alt+{letter}", lambda m=action.menu(): self._popup(m))
        if shortcuts:
            self._key("F10", self.menu_button.showMenu)
        for widget in self.extras:
            widget.hide()
        self._fit()
        window.installEventFilter(self)
        bar.installEventFilter(self)

    @classmethod
    def _leaves(cls, menu):
        for action in menu.actions():
            if action.menu():
                yield from cls._leaves(action.menu())
            elif not action.isSeparator():
                yield action

    def _key(self, keys, slot):
        shortcut = QShortcut(keys, self.window, activated=slot)
        shortcut.setEnabled(False)
        self.keys.append(shortcut)

    def _popup(self, menu):
        menu.popup(self.menu_button.mapToGlobal(QPoint(0, self.menu_button.height())))

    def set_on(self, on):
        """Cambia de barra; si la ventana ya se ve, se vuelve a crear en el mismo sitio."""
        if on == self.on:
            return
        self.on, w = on, self.window
        visible, state, size = w.isVisible(), w.windowState(), w.size()
        if visible:
            w.hide()
        if w.testAttribute(Qt.WA_WState_Created):
            w.destroy()  # la transparencia de las esquinas solo se puede elegir al crearla
        w.setAttribute(Qt.WA_TranslucentBackground, on)
        w.setAttribute(Qt.WA_NoSystemBackground, on)
        w.setWindowFlag(Qt.FramelessWindowHint, on)
        for widget in self.extras:
            widget.setVisible(on)
        for key in self.keys:
            key.setEnabled(on)
        w.menuBar().setVisible(not on and not state & Qt.WindowFullScreen)
        w.statusBar().setSizeGripEnabled(not on)
        self._fit()
        if visible:
            w.resize(size)
            w.setWindowState(state)
            w.show()

    def raise_rim(self):
        self.rim.raise_()
        for grip in self.grips:
            grip.raise_()

    def _fit(self):
        w = self.window
        loose = self.on and not w.windowState() & (Qt.WindowMaximized | Qt.WindowFullScreen)
        self.rim.setGeometry(w.rect())
        self.rim.setVisible(loose)
        for grip in self.grips:
            grip.place(w.width(), w.height())
            grip.setVisible(loose)
        if loose:
            self.raise_rim()

    def toggle_maximized(self):
        self.window.showNormal() if self.window.isMaximized() else self.window.showMaximized()

    def _window_menu(self, pos):
        menu, w = QMenu(self.window), self.window
        menu.setAttribute(Qt.WA_DeleteOnClose)
        menu.addAction(tr("Minimize"), w.showMinimized)
        menu.addAction(tr("Restore") if w.isMaximized() else tr("Maximize"), self.toggle_maximized)
        menu.addSeparator()
        menu.addAction(tr("Close"), w.close)
        menu.popup(pos)

    def eventFilter(self, watched, event):
        kind = event.type()
        if watched is self.window:
            if kind in (QEvent.Resize, QEvent.WindowStateChange):
                self._fit()
            elif kind == QEvent.Paint and self.on:  # al ser translúcida, Qt no pinta el fondo
                QPainter(self.window).fillRect(event.rect(), self.window.palette().window())
            return False
        if not self.on:
            return False
        if kind == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
            self._press = event.position().toPoint()
            return True
        if kind == QEvent.MouseMove and self._press is not None:
            if (event.position().toPoint() - self._press).manhattanLength() >= QApplication.startDragDistance():
                self._press = None
                self.window.windowHandle().startSystemMove()
            return True
        if kind == QEvent.MouseButtonRelease:
            self._press = None
        elif kind == QEvent.MouseButtonDblClick and event.button() == Qt.LeftButton:
            self._press = None
            if self.double_click == "minimize":
                self.window.showMinimized()
            elif self.double_click != "none":
                self.toggle_maximized()
            return True
        elif kind == QEvent.ContextMenu:
            self._window_menu(event.globalPos())
            return True
        return False
