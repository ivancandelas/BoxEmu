"""Poner delante la ventana de otro programa, como al pulsarla en la barra de tareas."""
from __future__ import annotations

import ctypes
import sys
import time
from ctypes import POINTER, byref, c_char_p, c_int, c_long, c_ulong, c_void_p


def present(pids) -> bool:
    """La primera ventana de esos procesos. False si no se encuentra: por ejemplo, una de Wayland, que nadie más puede tocar."""
    pids = set(pids)
    if sys.platform == "darwin":
        from .macos import present as _macos
        return _macos(pids)
    return bool(pids) and (_windows if sys.platform == "win32" else _x11)(pids)


class _Message(ctypes.Structure):
    _fields_ = [("type", c_int), ("serial", c_ulong), ("send_event", c_int), ("display", c_void_p), ("window", c_ulong),
                ("message_type", c_ulong), ("format", c_int), ("data", c_long * 5)]


class _Event(ctypes.Union):
    _fields_ = [("message", _Message), ("pad", c_long * 24)]


def _x11(pids) -> bool:
    try:
        x = ctypes.CDLL("libX11.so.6")
    except OSError:
        return False
    x.XOpenDisplay.argtypes, x.XOpenDisplay.restype = [c_char_p], c_void_p
    x.XDefaultRootWindow.argtypes, x.XDefaultRootWindow.restype = [c_void_p], c_ulong
    x.XInternAtom.argtypes, x.XInternAtom.restype = [c_void_p, c_char_p, c_int], c_ulong
    x.XGetWindowProperty.argtypes = [c_void_p, c_ulong, c_ulong, c_long, c_long, c_int, c_ulong, POINTER(c_ulong), POINTER(c_int),
                                     POINTER(c_ulong), POINTER(c_ulong), POINTER(c_void_p)]
    x.XSendEvent.argtypes = [c_void_p, c_ulong, c_int, c_long, POINTER(_Event)]
    x.XFree.argtypes = x.XCloseDisplay.argtypes = [c_void_p]
    x.XSync.argtypes = [c_void_p, c_int]
    x.XSetErrorHandler.argtypes, x.XSetErrorHandler.restype = [c_void_p], c_void_p
    display = x.XOpenDisplay(None)
    if not display:
        return False
    ignore = ctypes.CFUNCTYPE(c_int, c_void_p, c_void_p)(lambda *_: 0)
    before = x.XSetErrorHandler(ctypes.cast(ignore, c_void_p))  # sin esto, una ventana que se cierra a la vez cerraría BoxEmu
    atom = lambda name: x.XInternAtom(display, name, 0)

    def numbers(window, name) -> list[int]:
        kind, size, count, left, data = c_ulong(), c_int(), c_ulong(), c_ulong(), c_void_p()
        x.XGetWindowProperty(display, window, atom(name), 0, 4096, 0, 0, byref(kind), byref(size), byref(count), byref(left), byref(data))
        if not data:
            return []
        found = list(ctypes.cast(data, POINTER(c_ulong))[:count.value]) if size.value == 32 else []
        x.XFree(data)
        return found
    try:
        root = x.XDefaultRootWindow(display)
        window = next((w for w in numbers(root, b"_NET_CLIENT_LIST") if pids & set(numbers(w, b"_NET_WM_PID"))), None)
        if not window:
            return False
        event = _Event()
        m = event.message
        m.type, m.window, m.message_type, m.format = 33, window, atom(b"_NET_ACTIVE_WINDOW"), 32  # ClientMessage
        m.data[0] = 2  # lo pide el usuario, como desde una barra de tareas: también cambia de escritorio y la restaura
        m.data[1] = int(time.monotonic() * 1000) & 0xFFFFFFFF  # el reloj de X; sin la hora, GNOME no cambia de escritorio
        x.XSendEvent(display, root, 0, 0x180000, byref(event))
        x.XSync(display, 0)
        return True
    finally:
        x.XSetErrorHandler(before)
        x.XCloseDisplay(display)


def _windows(pids) -> bool:
    from ctypes import wintypes
    user, found = ctypes.WinDLL("user32"), []
    kind = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [kind, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, POINTER(wintypes.DWORD)]
    for name in ("IsWindowVisible", "IsIconic", "GetWindowTextLengthW", "SetForegroundWindow"):
        getattr(user, name).argtypes = [wintypes.HWND]
    user.ShowWindow.argtypes = [wintypes.HWND, c_int]

    def look(window, _):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(window, byref(pid))
        if pid.value in pids and user.IsWindowVisible(window) and user.GetWindowTextLengthW(window):
            found.append(window)
        return True
    user.EnumWindows(kind(look), 0)
    if not found:
        return False
    if user.IsIconic(found[0]):
        user.ShowWindow(found[0], 9)  # SW_RESTORE
    return bool(user.SetForegroundWindow(found[0]))
