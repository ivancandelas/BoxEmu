"""Iconos SVG propios, dibujados en código."""
from functools import lru_cache

from PySide6.QtCore import QByteArray, QRect, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from ..i18n import trc
from ..launcher import ICON as APP_SVG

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
    "usb": _line("#7a5cc9", '<path d="M16 4h16v12H16zM12 16h24v18a10 10 0 0 1-10 10h-4a10 10 0 0 1-10-10zM21 10h1M27 10h1"/>'),
    "preview": _line(BLUE, '<path d="M3 24q21-28 42 0-21 28-42 0z"/><circle cx="24" cy="24" r="6"/>'),
    "notes": _line(ORANGE, '<path d="M10 5h20l8 8v30H10zM17 20h14M17 28h14M17 36h8"/>'),
    "cd": f'<circle cx="24" cy="24" r="19" fill="{GRAY}"/><circle cx="24" cy="24" r="6" fill="#fff"/>',
    "tip": _line(ORANGE, '<path d="M17 34c0-6-7-8-7-17a14 14 0 0 1 28 0c0 9-7 11-7 17zM18 40h12M21 45h6"/>'),
    "clone": _line(BLUE, '<rect x="5" y="5" width="26" height="26" rx="3"/><rect x="17" y="17" width="26" height="26" rx="3"/>'),
    "export": _line(BLUE, '<path d="M24 30V5M14 14L24 5l10 9M7 26v17h34V26"/>'),
    "home": f'<path d="M4 25L24 6l20 19" fill="none" stroke="{BLUE}" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/><path d="M10 25v17h10V30h8v12h10V25L24 12z" fill="{BLUE}"/>',
    "usage": _line(GREEN, '<path d="M5 5v38h38M11 33l8-12 8 7 13-18"/>'),
    "up": f'<path d="M24 42V8M10 22L24 8l14 14" fill="none" stroke="{BLUE}" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/>',
    "down": f'<path d="M24 6v34M10 26l14 14 14-14" fill="none" stroke="{BLUE}" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/>',
    "current": f'<circle cx="24" cy="24" r="12" fill="{GREEN}"/>',
}
_OS = {"linux": ("#d9a514", "L"), "win11": ("#0a78d4", "11"), "win10": ("#1f8fe0", "10"),
       "win7": ("#2f9e6e", "7"), "winxp": ("#3f8f2f", "XP"), "win9x": ("#0f8a8a", "98"),
       "bsd": ("#b5302a", "B"), "dos": ("#2f3b4c", "C:"), "other": ("#69758a", "?")}
STATE_COLORS = {"running": GREEN, "paused": ORANGE, "saved": BLUE, "stopping": ORANGE,
                "crashed": RED, "off": GRAY}


# Tipo -> (etiqueta, color). Colores bien separados y con contraste sobre texto blanco.
KINDS = {"kvm": ("KVM", "#c2540a"), "qemu": ("QEMU", "#8a5a00"), "docker": ("Docker", "#1766c2"),
         "podman": ("Podman", "#7d3aa8"), "lxc": ("LXC", "#1f7a43"), "incus": ("Incus", "#a8430f"), "xen": ("Xen", "#0f7680"),
         "bhyve": ("bhyve", "#b02a37"), "vbox": ("VirtualBox", "#34499e"),
         "proxmox": ("Proxmox", "#6b4a2f")}


def kind_label(kind) -> tuple[str, str]:
    return KINDS.get(kind, (kind.upper() or trc("kind", "Other"), "#5c6773"))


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
def app_icon() -> QIcon:
    return QIcon(str(APP_SVG))


@lru_cache(None)
def state_icon(state) -> QIcon:
    """Lleno si está encendida, hueco si no: no depende solo del color."""
    color = STATE_COLORS[state]
    fill = "none" if state in ("off", "saved") else color
    return QIcon(_render(f'<circle cx="24" cy="24" r="13" fill="{fill}" stroke="{color}" stroke-width="6"/>', 96))


@lru_cache(None)
def os_icon(os_id) -> QIcon:
    color, text = _OS.get(os_id, _OS["other"])
    return QIcon(_render(
        f'<rect x="3" y="3" width="42" height="42" rx="9" fill="{color}"/>'
        f'<text x="24" y="33" font-family="sans-serif" font-weight="bold" font-size="25" '
        f'fill="#fff" text-anchor="middle">{text}</text>', 96))


@lru_cache(None)
def container_icon(kind) -> QIcon:
    """Contenedor de carga: se distingue por la forma, no solo por el color."""
    color = kind_label(kind)[1]
    ribs = "".join(f'<path d="M{x} 16v19" stroke="#fff" stroke-opacity=".75" stroke-width="2.500"/>'
                   for x in (12, 18, 24, 30, 36))
    return QIcon(_render(f'<rect x="3" y="10" width="42" height="31" rx="3" fill="{color}"/>{ribs}'
                         f'<path d="M14 10l10-7 10 7" fill="none" stroke="{color}" stroke-width="3"/>', 96))


def item_icon(vm) -> QIcon:
    # LXC también son contenedores, aunque los administre libvirt.
    if vm.is_container or vm.kind == "lxc":
        return container_icon(vm.kind)
    return os_icon(vm.os_id)


@lru_cache(None)
def engine_icon(uri) -> QIcon:
    """Icono de una conexión en la lista."""
    scheme = uri.partition(":")[0].partition("+")[0]
    if scheme in ("docker", "podman", "lxc", "incus"):
        return container_icon(scheme)
    color = kind_label("kvm" if scheme in ("qemu", "process") else scheme)[1]
    return QIcon(_render(_line(color, '<rect x="5" y="8" width="38" height="27" rx="3"/>'
                                      '<path d="M16 42h16M24 35v7"/>'), 96))


def draw_kind(painter: QPainter, kind, right, bottom) -> int:
    """Etiqueta de tipo alineada abajo a la derecha; devuelve su borde izquierdo."""
    label, color = kind_label(kind)
    painter.save()
    font = painter.font()
    font.setBold(True)
    font.setPointSizeF(max(6.5, font.pointSizeF() * 0.8))
    painter.setFont(font)
    metrics = painter.fontMetrics()
    width, height = metrics.horizontalAdvance(label) + 14, metrics.height() + 2
    box = QRect(right - width, bottom - height + 1, width, height)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(color))
    painter.drawRoundedRect(box, height / 2, height / 2)
    painter.setPen(QColor("#fff"))
    painter.drawText(box, Qt.AlignCenter, label)
    painter.restore()
    return box.left()
