"""Tema claro y oscuro de toda la aplicación."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFontDatabase, QPalette
from PySide6.QtWidgets import QApplication

SYSTEM, LIGHT, DARK = "system", "light", "dark"
_COLORS = {
    LIGHT: dict(window="#f8f9f7", base="#ffffff", line="#dcdfd9", ink="#1d2422", dim="#5d6863", accent="#0d6b5f",
                soft="#dff0ec", on="#ffffff", warn="#fff3d6", hover="#eef2ef", bad="#b3261e", series1="#0f8f80", series2="#d95f0e"),
    DARK: dict(window="#1a1f1e", base="#1f2423", line="#3b4340", ink="#e9edeb", dim="#a3aeaa", accent="#5cc9b6",
               soft="#1f3f3a", on="#0c1f1b", warn="#3a3017", hover="#29302e", bad="#ff8a80", series1="#1f9e8c", series2="#d9691a"),
}
_STYLE = """
QToolTip {{ color: {ink}; background: {base}; border: 1px solid {line}; }}
QPushButton, QToolButton[button="true"] {{ background: {base}; border: 1px solid {line}; border-radius: 6px;
    padding: 5px 12px; min-height: 18px; }}
QPushButton:hover, QToolButton[button="true"]:hover {{ border-color: {accent}; background: {hover}; }}
QPushButton:focus, QToolButton[button="true"]:focus {{ border: 2px solid {accent}; padding: 4px 11px; }}
QPushButton:disabled, QToolButton[button="true"]:disabled {{ color: {dim}; background: {window}; }}
QToolButton[button="true"]:checked {{ background: {soft}; border-color: {accent}; font-weight: bold; }}
QToolButton[chip="true"] {{ padding: 2px 7px; }}
QToolButton[button="true"][popupMode="1"] {{ padding-right: 24px; }}
QToolButton[button="true"][popupMode="2"] {{ padding-right: 20px; }}
QToolButton::menu-button {{ border: none; width: 18px; }}
QToolButton[primary="true"], QPushButton[primary="true"] {{ background: {accent}; border-color: {accent}; color: {on};
    font-weight: bold; }}
QToolButton[primary="true"]:hover, QPushButton[primary="true"]:hover {{ background: {accent}; border-color: {ink}; }}
QToolButton[primary="true"]:disabled, QPushButton[primary="true"]:disabled {{ background: {line}; border-color: {line};
    color: {dim}; }}
QLineEdit {{ background: {base}; border: 1px solid {line}; border-radius: 6px; padding: 5px 8px; }}
QLineEdit:focus {{ border-color: {accent}; }}
#topBar, #strip {{ background: {window}; border-bottom: 1px solid {line}; }}
#barTitle {{ font-weight: bold; }}
QToolButton[bare="true"]::menu-indicator {{ image: none; }}
#banner {{ background: {warn}; border-bottom: 1px solid {line}; }}
#bannerTitle, #sectionTitle, #tableName {{ font-weight: bold; }}
#title {{ font-size: 16pt; font-weight: bold; }}
#dim {{ color: {dim}; }}
#section {{ border: 1px solid {line}; border-radius: 8px; background: {base}; }}
#sectionTitle {{ border: none; }}
#preview {{ background: #22302d; color: #cfe3dc; border-radius: 7px; padding: 6px; }}
#preview[mono="true"] {{ font-family: "{mono}"; font-size: 8pt; }}
#toast {{ background: {ink}; border-radius: 8px; }}
#toast QLabel {{ color: {base}; }}
#toast QPushButton {{ background: transparent; color: {base}; border-color: {base}; }}
#tabs::pane {{ border: none; border-top: 1px solid {line}; }}
#tabs QTabBar::tab {{ color: {dim}; padding: 7px 14px; border: none; border-bottom: 3px solid transparent; }}
#tabs QTabBar::tab:hover {{ color: {ink}; background: {hover}; }}
#tabs QTabBar::tab:selected {{ color: {ink}; border-bottom-color: {accent}; }}
#tabs QTabBar::tab:focus {{ color: {accent}; }}
#tasks {{ background: {soft}; border-top: 1px solid {line}; }}
#inspector {{ background: {window}; border-top: 1px solid {line}; }}
#side {{ background: {window}; }}
#side QTreeWidget {{ background: {window}; border: none; }}
QCheckBox::indicator:unchecked, QAbstractItemView::indicator:unchecked {{ width: 12px; height: 12px;
    border: 1px solid {dim}; border-radius: 3px; background: {base}; }}
QAbstractItemView {{ selection-background-color: {soft}; selection-color: {ink}; }}
QTreeWidget#flat::item {{ padding: 4px 2px; }}
QToolButton::menu-indicator {{ subcontrol-origin: padding; subcontrol-position: right center; right: 5px; }}
QScrollArea, #flat {{ border: none; }}
#gauge {{ background: {line}; border: none; border-radius: 3px; max-height: 7px; min-height: 7px; }}
#gauge::chunk {{ background: {accent}; border-radius: 3px; }}
"""
_current = LIGHT
_mode = None


def color(name) -> str:
    return _COLORS[_current][name]


def is_dark() -> bool:
    return _current == DARK


def _apply():
    global _current
    app = QApplication.instance()
    if _mode == SYSTEM:
        _current = DARK if app.styleHints().colorScheme() == Qt.ColorScheme.Dark else LIGHT
    else:
        _current = _mode
    c, p = _COLORS[_current], QPalette()
    for role, name in ((QPalette.Window, "window"), (QPalette.Button, "window"), (QPalette.Base, "base"),
                       (QPalette.AlternateBase, "window"), (QPalette.ToolTipBase, "base"), (QPalette.Mid, "line"),
                       (QPalette.WindowText, "ink"), (QPalette.Text, "ink"), (QPalette.ButtonText, "ink"),
                       (QPalette.ToolTipText, "ink"), (QPalette.Highlight, "accent"), (QPalette.Accent, "accent"),
                       (QPalette.HighlightedText, "on"), (QPalette.Link, "accent"), (QPalette.PlaceholderText, "dim")):
        p.setColor(role, QColor(c[name]))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        p.setColor(QPalette.Disabled, role, QColor(c["dim"]))
    app.setPalette(p)
    app.font()  # antes que la fija: si no, Qt deja la monoespaciada como letra de toda la aplicación
    app.setStyleSheet(_STYLE.format(**c, mono=QFontDatabase.systemFont(QFontDatabase.FixedFont).family()))


def setup(mode=SYSTEM):
    """Aplica el tema; con «system» sigue los cambios del escritorio."""
    global _mode
    app, first = QApplication.instance(), _mode is None
    mode = mode if mode in (SYSTEM, LIGHT, DARK) else SYSTEM
    if mode == _mode:
        return
    _mode = mode
    if first:
        from .shade import Shade
        app.shade = Shade(app)
        app.setStyle("Fusion")
        app.styleHints().colorSchemeChanged.connect(lambda *_: _mode == SYSTEM and _apply())
    app.styleHints().setColorScheme({LIGHT: Qt.ColorScheme.Light, DARK: Qt.ColorScheme.Dark,
                                     SYSTEM: Qt.ColorScheme.Unknown}[mode])
    _apply()
