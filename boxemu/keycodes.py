"""De la tecla física que entrega Linux (evdev) al código de PC que espera SPICE."""
from __future__ import annotations

import sys

# Del 1 al 88 coinciden, salvo huecos. El resto lleva el prefijo 0xE0, que SPICE
# representa sumando 0x100.
_EXTENDED = {
    89: 0x73, 90: 0x178, 91: 0x177, 92: 0x79, 93: 0x70, 94: 0x7B, 95: 0x5C,  # teclas japonesas
    96: 0x11C, 97: 0x11D, 98: 0x135, 99: 0x137, 100: 0x138, 102: 0x147, 103: 0x148, 104: 0x149,
    105: 0x14B, 106: 0x14D, 107: 0x14F, 108: 0x150, 109: 0x151, 110: 0x152, 111: 0x153,
    113: 0x120, 114: 0x12E, 115: 0x130, 116: 0x15E, 117: 0x59, 119: 0x146, 121: 0x7E,
    124: 0x7D, 125: 0x15B, 126: 0x15C, 127: 0x15D, 140: 0x121, 142: 0x15F, 143: 0x163,
    155: 0x16C, 156: 0x166, 158: 0x16A, 159: 0x169, 163: 0x119, 164: 0x122, 165: 0x110,
    166: 0x124, 172: 0x132, 173: 0x167, 217: 0x165,
}

ESC, BACKSPACE, CTRL, ALT, F1 = 0x01, 0x0E, 0x1D, 0x38, 0x3B
CTRL_RIGHT, DELETE = 0x11D, 0x153
COMMANDS = 0x15B, 0x15C  # las de Windows, o ⌘
HOST = 0x15C if sys.platform == "darwin" else CTRL_RIGHT  # la anfitriona; los Mac portátiles no tienen Ctrl derecho


def from_evdev(code: int) -> int:
    """Código de PC, o 0 si la tecla no existe en un teclado de PC."""
    if 1 <= code <= 88 and code not in (84,):
        return code
    return _EXTENDED.get(code, 0)


def from_native(scan: int) -> int:
    """De lo que da Qt: en Linux, el de evdev más 8."""
    if sys.platform == "win32":
        from .windows import pc_code
        return pc_code(scan)
    return from_evdev(scan - 8)


def of_event(event) -> int:
    """El código de PC de una tecla de Qt. macOS no da el de la tecla física, sino el suyo propio."""
    if sys.platform == "darwin":
        from .macos import pc_code
        return pc_code(event.nativeVirtualKey())
    return from_native(event.nativeScanCode())
