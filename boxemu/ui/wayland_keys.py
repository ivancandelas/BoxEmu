"""Pide a Wayland que Super, Alt+Tab y demás atajos del escritorio lleguen a la ventana.

Qt no lo hace: se usa el protocolo keyboard-shortcuts-inhibit, el mismo que GTK. El
escritorio puede preguntar al usuario la primera vez, y siempre conserva una forma de salir.
"""
from __future__ import annotations

import ctypes as C

from PySide6.QtGui import QGuiApplication, QNativeInterface

MANAGER = b"zwp_keyboard_shortcuts_inhibit_manager_v1"
P = C.c_void_p
DESTROY = 1  # WL_MARSHAL_FLAG_DESTROY


class _Message(C.Structure):
    _fields_ = [("name", C.c_char_p), ("signature", C.c_char_p), ("types", C.POINTER(P))]


class _Interface(C.Structure):
    _fields_ = [("name", C.c_char_p), ("version", C.c_int), ("method_count", C.c_int),
                ("methods", C.POINTER(_Message)), ("event_count", C.c_int), ("events", C.POINTER(_Message))]


_GLOBAL = C.CFUNCTYPE(None, P, P, C.c_uint32, C.c_char_p, C.c_uint32)
_REMOVE = C.CFUNCTYPE(None, P, P, C.c_uint32)


class ShortcutInhibitor:
    """Sin Wayland, o si el escritorio no ofrece el protocolo, no hace nada."""

    def __init__(self):
        self._manager = self._active = None
        native = getattr(QNativeInterface, "QWaylandApplication", None)
        app = QGuiApplication.instance()
        if native is None or not QGuiApplication.platformName().startswith("wayland"):
            return
        self._native = app.nativeInterface()
        try:
            self._lib = C.CDLL("libwayland-client.so.0")
            self._bind(int(self._native.display()))
        except (OSError, AttributeError, TypeError, ValueError):
            self._manager = None

    def _bind(self, display):
        lib = self._lib
        lib.wl_display_create_queue.restype = lib.wl_proxy_create_wrapper.restype = P
        lib.wl_proxy_marshal_flags.restype = P
        lib.wl_display_create_queue.argtypes = lib.wl_proxy_create_wrapper.argtypes = [P]
        lib.wl_proxy_set_queue.argtypes = lib.wl_display_roundtrip_queue.argtypes = [P, P]
        lib.wl_proxy_wrapper_destroy.argtypes = lib.wl_display_flush.argtypes = [P]
        lib.wl_proxy_add_listener.argtypes = [P, P, P]
        address = lambda name: C.addressof(C.c_char.in_dll(lib, name))
        none = (P * 1)(None)
        events = (_Message * 2)(_Message(b"active", b"", none), _Message(b"inactive", b"", none))
        methods = (_Message * 1)(_Message(b"destroy", b"", none))
        self._inhibitor = _Interface(b"zwp_keyboard_shortcuts_inhibitor_v1", 1, 1, methods, 2, events)
        types = (P * 3)(C.addressof(self._inhibitor), address("wl_surface_interface"), address("wl_seat_interface"))
        calls = (_Message * 2)(_Message(b"destroy", b"", none), _Message(b"inhibit_shortcuts", b"noo", types))
        self._interface = _Interface(MANAGER, 1, 2, calls, 0, None)
        found = []
        added = _GLOBAL(lambda _d, _r, name, kind, _v: found.append(name) if kind == MANAGER else None)
        removed = _REMOVE(lambda *_: None)
        listener = (P * 2)(C.cast(added, P), C.cast(removed, P))
        self._keep = (added, removed, listener, types, calls, methods, events, none)
        # Cola propia: así no se atienden aquí los eventos de Qt.
        self._display, self._queue = display, lib.wl_display_create_queue(display)
        wrapper = lib.wl_proxy_create_wrapper(display)
        lib.wl_proxy_set_queue(wrapper, self._queue)
        registry = lib.wl_proxy_marshal_flags(P(wrapper), C.c_uint32(1), P(address("wl_registry_interface")),
                                              C.c_uint32(1), C.c_uint32(0), P(None))
        lib.wl_proxy_wrapper_destroy(wrapper)
        lib.wl_proxy_add_listener(registry, C.addressof(listener), None)
        lib.wl_display_roundtrip_queue(display, self._queue)
        if found:
            self._manager = lib.wl_proxy_marshal_flags(
                P(registry), C.c_uint32(0), P(C.addressof(self._interface)), C.c_uint32(1), C.c_uint32(0),
                C.c_uint32(found[0]), C.c_char_p(MANAGER), C.c_uint32(1), P(None))

    def grab(self, window):
        surface = int(window.winId())
        # Desde Qt 6.10 es el puntero de la superficie; antes, un número de orden.
        if self._manager and not self._active and surface > 1 << 20:
            self._active = self._lib.wl_proxy_marshal_flags(
                P(self._manager), C.c_uint32(1), P(C.addressof(self._inhibitor)), C.c_uint32(1), C.c_uint32(0),
                P(None), P(surface), P(int(self._native.seat())))
            self._lib.wl_display_flush(self._display)

    def release(self):
        if self._active:
            self._lib.wl_proxy_marshal_flags(P(self._active), C.c_uint32(0), P(None), C.c_uint32(1),
                                             C.c_uint32(DESTROY))
            self._lib.wl_display_flush(self._display)
            self._active = None
