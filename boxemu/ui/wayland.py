"""Lo que el visor necesita de Wayland y Qt no ofrece.

- Que Super, Alt+Tab y demás atajos del escritorio lleguen a la ventana (keyboard-shortcuts-inhibit).
- Fijar el puntero y recibir solo su movimiento, para máquinas sin tableta (pointer-constraints y
  relative-pointer).

Son los mismos protocolos que usa GTK. El escritorio siempre conserva una forma de salir.
"""
from __future__ import annotations

import ctypes as C

from PySide6.QtGui import QGuiApplication, QNativeInterface

P = C.c_void_p
DESTROY = 1  # WL_MARSHAL_FLAG_DESTROY
PERSISTENT = 2


class _Message(C.Structure):
    _fields_ = [("name", C.c_char_p), ("signature", C.c_char_p), ("types", C.POINTER(P))]


class _Interface(C.Structure):
    _fields_ = [("name", C.c_char_p), ("version", C.c_int), ("method_count", C.c_int),
                ("methods", C.POINTER(_Message)), ("event_count", C.c_int), ("events", C.POINTER(_Message))]


_GLOBAL = C.CFUNCTYPE(None, P, P, C.c_uint32, C.c_char_p, C.c_uint32)
_REMOVE = C.CFUNCTYPE(None, P, P, C.c_uint32)
_EVENT = C.CFUNCTYPE(None, P, P)
_MOTION = C.CFUNCTYPE(None, P, P, C.c_uint32, C.c_uint32, *[C.c_int32] * 4)


def _messages(items):
    """(nombre, firma, interfaces de sus objetos) → arreglo de mensajes."""
    out = (_Message * max(1, len(items)))()
    for i, (name, signature, types) in enumerate(items):
        values = [C.addressof(t) if isinstance(t, C.Structure) else t for t in types] or [None] * len(signature)
        out[i] = _Message(name, signature, (P * max(1, len(values)))(*values))
    return out


def _interface(name, methods, events=()):
    return _Interface(name, 1, len(methods), _messages(methods), len(events), _messages(events))


class _Protocol:
    """Conexión con el escritorio. Sin Wayland, o si no ofrece el protocolo, no hace nada."""

    def __init__(self):
        self._managers = {}
        if getattr(QNativeInterface, "QWaylandApplication", None) is None or \
                not QGuiApplication.platformName().startswith("wayland"):
            return
        self._native = QGuiApplication.instance().nativeInterface()
        try:
            self._lib = C.CDLL("libwayland-client.so.0")
            self._bind(int(self._native.display()))
        except (OSError, AttributeError, TypeError, ValueError):
            self._managers = {}

    def _interfaces(self) -> dict:
        raise NotImplementedError

    def _known(self, name):
        return C.addressof(C.c_char.in_dll(self._lib, name))

    def _bind(self, display):
        lib = self._lib
        lib.wl_display_create_queue.restype = lib.wl_proxy_create_wrapper.restype = P
        lib.wl_proxy_marshal_flags.restype = P
        lib.wl_display_create_queue.argtypes = lib.wl_proxy_create_wrapper.argtypes = [P]
        lib.wl_proxy_set_queue.argtypes = lib.wl_display_roundtrip_queue.argtypes = [P, P]
        lib.wl_proxy_wrapper_destroy.argtypes = lib.wl_display_flush.argtypes = [P]
        lib.wl_proxy_add_listener.argtypes = [P, P, P]
        interfaces, found = self._interfaces(), {}
        added = _GLOBAL(lambda _d, _r, name, kind, _v: found.setdefault(kind, name) and None)
        removed = _REMOVE(lambda *_: None)
        listener = (P * 2)(C.cast(added, P), C.cast(removed, P))
        self._keep = (interfaces, added, removed, listener)
        # Cola propia: así no se atienden aquí los eventos de Qt.
        self._display, queue = display, lib.wl_display_create_queue(display)
        wrapper = lib.wl_proxy_create_wrapper(display)
        lib.wl_proxy_set_queue(wrapper, queue)
        registry = lib.wl_proxy_marshal_flags(P(wrapper), C.c_uint32(1), P(self._known("wl_registry_interface")),
                                              C.c_uint32(1), C.c_uint32(0), P(None))
        lib.wl_proxy_wrapper_destroy(wrapper)
        lib.wl_proxy_add_listener(registry, C.addressof(listener), None)
        lib.wl_display_roundtrip_queue(display, queue)
        if not all(name in found for name in interfaces):
            return
        for name, interface in interfaces.items():
            manager = lib.wl_proxy_marshal_flags(
                P(registry), C.c_uint32(0), P(C.addressof(interface)), C.c_uint32(1), C.c_uint32(0),
                C.c_uint32(found[name]), C.c_char_p(name), C.c_uint32(1), P(None))
            lib.wl_proxy_set_queue(manager, None)  # lo que se cree después lo atiende Qt, en el hilo de la ventana
            self._managers[name] = manager

    def _create(self, manager, opcode, interface, *args):
        return self._lib.wl_proxy_marshal_flags(P(self._managers[manager]), C.c_uint32(opcode),
                                                P(C.addressof(interface)), C.c_uint32(1), C.c_uint32(0), P(None), *args)

    def _destroy(self, proxy):
        self._lib.wl_proxy_marshal_flags(P(proxy), C.c_uint32(0), P(None), C.c_uint32(1), C.c_uint32(DESTROY))

    @staticmethod
    def _surface(window) -> int:
        """Desde Qt 6.10 es el puntero de la superficie; antes, un número de orden que no sirve."""
        surface = int(window.winId()) if window else 0
        return surface if surface > 1 << 20 else 0


class ShortcutInhibitor(_Protocol):
    MANAGER = b"zwp_keyboard_shortcuts_inhibit_manager_v1"
    _active = None

    def _interfaces(self):
        self._inhibitor = _interface(b"zwp_keyboard_shortcuts_inhibitor_v1", [(b"destroy", b"", ())],
                                     [(b"active", b"", ()), (b"inactive", b"", ())])
        return {self.MANAGER: _interface(self.MANAGER, [
            (b"destroy", b"", ()),
            (b"inhibit_shortcuts", b"noo", (self._inhibitor, self._known("wl_surface_interface"),
                                            self._known("wl_seat_interface")))])}

    def grab(self, window):
        surface = self._surface(window)
        if self._managers and not self._active and surface:
            self._active = self._create(self.MANAGER, 1, self._inhibitor, P(surface), P(int(self._native.seat())))
            self._lib.wl_display_flush(self._display)

    def release(self):
        if self._active:
            self._destroy(self._active)
            self._lib.wl_display_flush(self._display)
            self._active = None


class PointerLock(_Protocol):
    """Deja el puntero quieto y avisa de cuánto se movió el ratón: moved(dx, dy)."""
    CONSTRAINTS, RELATIVE = b"zwp_pointer_constraints_v1", b"zwp_relative_pointer_manager_v1"

    def __init__(self, moved):
        self._active = ()
        idle = _EVENT(lambda *_: None)
        motion = _MOTION(lambda _d, _p, _hi, _lo, _dx, _dy, dx, dy: moved(dx / 256, dy / 256))
        self._listeners = ((P * 2)(C.cast(idle, P), C.cast(idle, P)), (P * 1)(C.cast(motion, P)), idle, motion)
        super().__init__()

    def _interfaces(self):
        surface, pointer = self._known("wl_surface_interface"), self._known("wl_pointer_interface")
        region = self._known("wl_region_interface")
        self._locked = _interface(b"zwp_locked_pointer_v1", [
            (b"destroy", b"", ()), (b"set_cursor_position_hint", b"ff", ()), (b"set_region", b"?o", (region,))],
            [(b"locked", b"", ()), (b"unlocked", b"", ())])
        self._motion = _interface(b"zwp_relative_pointer_v1", [(b"destroy", b"", ())],
                                  [(b"relative_motion", b"uuffff", ())])
        return {
            self.CONSTRAINTS: _interface(self.CONSTRAINTS, [
                (b"destroy", b"", ()), (b"lock_pointer", b"noo?ou", (self._locked, surface, pointer, region, None))]),
            self.RELATIVE: _interface(self.RELATIVE, [
                (b"destroy", b"", ()), (b"get_relative_pointer", b"no", (self._motion, pointer))])}

    def grab(self, window) -> bool:
        surface = self._surface(window)
        pointer = int(self._native.pointer() or 0) if self._managers else 0
        if self._active or not surface or not pointer:
            return bool(self._active)
        lock = self._create(self.CONSTRAINTS, 1, self._locked, P(surface), P(pointer), P(None), C.c_uint32(PERSISTENT))
        motion = self._create(self.RELATIVE, 1, self._motion, P(pointer))
        self._active = (motion, lock)
        for proxy, listener in ((lock, self._listeners[0]), (motion, self._listeners[1])):
            self._lib.wl_proxy_add_listener(proxy, C.addressof(listener), None)
        self._lib.wl_display_flush(self._display)
        return True

    def release(self):
        for proxy in self._active:
            self._destroy(proxy)
        if self._active:
            self._lib.wl_display_flush(self._display)
        self._active = ()
