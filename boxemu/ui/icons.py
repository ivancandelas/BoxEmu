"""Iconos SVG propios, dibujados en código."""
from functools import lru_cache

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

_S = 'fill="none" stroke="{}" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"'


def _line(color, body):
    return f'<g {_S.format(color)}>{body}</g>'


BLUE, GREEN, ORANGE, RED, GRAY = "#2f7fd6", "#3aa655", "#e08a1e", "#d64545", "#7b8794"
_SVG = {
    "new": f'<path d="M24 3l5 7 8-3 1 9 8 3-4 7 4 7-8 3-1 8-8-2-5 6-5-6-8 2-1-8-8-3 4-7-4-7 8-3 1-9 8 3z" fill="{BLUE}"/><path d="M24 16v17M15.500 24.500h17" stroke="#fff" stroke-width="4" stroke-linecap="round"/>',
    "add": f'<circle cx="24" cy="24" r="19" fill="{GREEN}"/><path d="M24 14v20M14 24h20" stroke="#fff" stroke-width="4" stroke-linecap="round"/>',
    "settings": f'<g fill="{ORANGE}">' + "".join(
        f'<rect x="20" y="3" width="8" height="42" rx="2" transform="rotate({a} 24 24)"/>' for a in (0, 45, 90, 135))
        + '<circle cx="24" cy="24" r="15"/></g><circle cx="24" cy="24" r="6.500" fill="#fff"/>',
    "start": f'<path d="M6 17h18V6l19 18-19 18V31H6z" fill="{GREEN}" stroke="{GREEN}" stroke-width="2" stroke-linejoin="round"/>',
    "show": f'<path d="M6 17h18V6l19 18-19 18V31H6z" fill="{BLUE}" stroke="{BLUE}" stroke-width="2" stroke-linejoin="round"/>',
    "discard": f'<path d="M17 5h14v17h10L24 43 7 22h10z" fill="{ORANGE}"/>',
    "pause": f'<rect x="10" y="7" width="10" height="34" rx="2" fill="{BLUE}"/><rect x="28" y="7" width="10" height="34" rx="2" fill="{BLUE}"/>',
    "stop": f'<path d="M15 11a18 18 0 1 0 18 0M24 5v19" fill="none" stroke="{RED}" stroke-width="5" stroke-linecap="round"/>',
    "restore": f'<path d="M10 24a15 15 0 1 1 5 11M4 17l6 8 8-6" fill="none" stroke="{GREEN}" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/>',
    "snapshot": f'<rect x="4" y="13" width="40" height="28" rx="4" fill="{BLUE}"/><path d="M16 13l3-6h10l3 6z" fill="{BLUE}"/><circle cx="24" cy="27" r="9" fill="#fff"/><circle cx="24" cy="27" r="5" fill="{BLUE}"/>',
    "delete": f'<path d="M12 12l24 24M36 12L12 36" stroke="{RED}" stroke-width="7" stroke-linecap="round"/>',
    "general": _line(BLUE, '<rect x="5" y="8" width="38" height="27" rx="3"/><path d="M16 42h16M24 35v7"/>'),
    "system": _line(GREEN, '<rect x="12" y="12" width="24" height="24" rx="3"/><path d="M18 4v8M30 4v8M18 36v8M30 36v8M4 18h8M4 30h8M36 18h8M36 30h8"/>'),
    "display": _line("#7a5cc9", '<rect x="5" y="8" width="38" height="27" rx="3"/><path d="M12 28l8-9 7 7 5-4 5 6M16 42h16"/>'),
    "storage": _line(GRAY, '<rect x="5" y="9" width="38" height="13" rx="3"/><rect x="5" y="26" width="38" height="13" rx="3"/><path d="M34 15.500h2M34 32.500h2"/>'),
    "audio": _line(ORANGE, '<path d="M6 18v12h8l11 9V9l-11 9zM32 17q5 7 0 14M37 11q10 13 0 26"/>'),
    "network": _line(GREEN, '<rect x="17" y="5" width="14" height="11" rx="2"/><rect x="4" y="32" width="14" height="11" rx="2"/><rect x="30" y="32" width="14" height="11" rx="2"/><path d="M24 16v8M11 32v-8h26v8"/>'),
    "shares": f'<path d="M4 12h15l4 5h21v22H4z" fill="{ORANGE}"/><path d="M4 21h40v18H4z" fill="#f2b04c"/>',
    "preview": _line(BLUE, '<path d="M3 24q21-28 42 0-21 28-42 0z"/><circle cx="24" cy="24" r="6"/>'),
    "notes": _line(ORANGE, '<path d="M10 5h20l8 8v30H10zM17 20h14M17 28h14M17 36h8"/>'),
    "cd": f'<circle cx="24" cy="24" r="19" fill="{GRAY}"/><circle cx="24" cy="24" r="6" fill="#fff"/>',
    "clone": _line(BLUE, '<rect x="5" y="5" width="26" height="26" rx="3"/><rect x="17" y="17" width="26" height="26" rx="3"/>'),
    "home": f'<path d="M4 25L24 6l20 19" fill="none" stroke="{BLUE}" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/><path d="M10 25v17h10V30h8v12h10V25L24 12z" fill="{BLUE}"/>',
    "current": f'<circle cx="24" cy="24" r="12" fill="{GREEN}"/>',
}
_OS = {"linux": ("#d9a514", "L"), "win11": ("#0a78d4", "11"), "win10": ("#1f8fe0", "10"),
       "bsd": ("#b5302a", "B"), "other": ("#69758a", "?")}
STATE_COLORS = {"running": GREEN, "paused": ORANGE, "saved": BLUE, "stopping": ORANGE,
                "crashed": RED, "off": GRAY}


def _render(body, size) -> QPixmap:
    pix = QPixmap(size, size)
    pix.fill(Qt.transparent)
    painter = QPainter(pix)
    QSvgRenderer(QByteArray(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48">{body}</svg>'.encode()
    )).render(painter)
    painter.end()
    return pix


@lru_cache(None)
def icon(name) -> QIcon:
    result, pix = QIcon(), _render(_SVG[name], 96)
    for mode in (QIcon.Normal, QIcon.Selected):  # sin tinte al seleccionar
        result.addPixmap(pix, mode)
    return result


@lru_cache(None)
def os_icon(os_id) -> QIcon:
    color, text = _OS.get(os_id, _OS["other"])
    return QIcon(_render(
        f'<rect x="3" y="3" width="42" height="42" rx="9" fill="{color}"/>'
        f'<text x="24" y="33" font-family="sans-serif" font-weight="bold" font-size="25" '
        f'fill="#fff" text-anchor="middle">{text}</text>', 96))
