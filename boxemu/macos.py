"""Lo propio de macOS: programas, Docker y Podman, llavero, consumo, ventanas y teclado. Sin Qt."""
from __future__ import annotations

import ctypes
import os
import re
import shlex
import subprocess
import tempfile
from ctypes import POINTER, byref, c_char_p, c_int32, c_uint32, c_uint64, c_void_p
from pathlib import Path
from typing import NamedTuple

FRAMEWORKS = "/System/Library/Frameworks/{0}.framework/{0}"
PROGRAMS = "/opt/homebrew/bin", "/usr/local/bin", "/opt/podman/bin", "/Applications/Docker.app/Contents/Resources/bin"


def setup():
    """Al cargar BoxEmu: una app abierta desde el Finder no recibe el PATH de la terminal."""
    path = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join([*filter(None, path), *(p for p in PROGRAMS if p not in path)])


def docker_socket() -> str:
    """Docker Desktop, OrbStack, Colima y Rancher Desktop no siempre dejan el de siempre."""
    usual, home = "/var/run/docker.sock", Path.home()
    return next((str(p) for p in (Path(usual), home / ".docker/run/docker.sock", home / ".orbstack/run/docker.sock",
                                  home / ".colima/default/docker.sock", home / ".rd/docker.sock") if p.exists()), usual)


def podman_socket() -> str:
    return os.path.join(tempfile.gettempdir(), "podman/podman-machine-default-api.sock")


# --- Llavero ------------------------------------------------------------------------------
NOT_FOUND = -25300


def _keychain():
    library = ctypes.CDLL(FRAMEWORKS.format("Security"))
    text = [c_uint32, c_char_p]
    library.SecKeychainAddGenericPassword.argtypes = [c_void_p, *text, *text, *text, c_void_p]
    library.SecKeychainFindGenericPassword.argtypes = [c_void_p, *text, *text, POINTER(c_uint32), POINTER(c_void_p), POINTER(c_void_p)]
    library.SecKeychainItemModifyAttributesAndData.argtypes = [c_void_p, c_void_p, *text]
    library.SecKeychainItemFreeContent.argtypes = [c_void_p, c_void_p]
    library.SecKeychainItemDelete.argtypes = [c_void_p]
    return library


def _sized(text) -> tuple[int, bytes]:
    raw = text.encode()
    return len(raw), raw


def _find(library, name) -> tuple[c_void_p | None, str]:
    size, data, item = c_uint32(), c_void_p(), c_void_p()
    status = library.SecKeychainFindGenericPassword(None, *_sized("BoxEmu"), *_sized(name), byref(size), byref(data), byref(item))
    if status == NOT_FOUND:
        return None, ""
    if status:
        raise OSError(status, "SecKeychainFindGenericPassword")
    try:
        return item, ctypes.string_at(data, size.value).decode()
    finally:
        library.SecKeychainItemFreeContent(None, data)


def _release(item):
    core = ctypes.CDLL(FRAMEWORKS.format("CoreFoundation"))
    core.CFRelease.argtypes = [c_void_p]
    core.CFRelease(item)


def save_secret(name, secret) -> bool:
    library = _keychain()
    item, _ = _find(library, name)
    if not item:
        return not library.SecKeychainAddGenericPassword(None, *_sized("BoxEmu"), *_sized(name), *_sized(secret), None)
    try:
        return not library.SecKeychainItemModifyAttributesAndData(item, None, *_sized(secret))
    finally:
        _release(item)


def read_secret(name) -> str:
    item, secret = _find(_keychain(), name)
    if item:
        _release(item)
    return secret


def forget_secret(name):
    library = _keychain()
    item, _ = _find(library, name)
    if item:
        library.SecKeychainItemDelete(item)
        _release(item)


# --- Consumo ------------------------------------------------------------------------------
CPU_LOAD, VM_INFO64 = 3, 4  # HOST_CPU_LOAD_INFO, HOST_VM_INFO64
IDLE = 2


def _system():
    library = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    library.mach_host_self.restype = c_uint32
    library.host_statistics64.argtypes = [c_uint32, c_int32, c_void_p, POINTER(c_uint32)]
    return library


_port = 0


def equipment() -> tuple[float, int, int]:
    """(segundos de procesador usados, memoria usada, memoria total)"""
    global _port
    library = _system()
    _port = _port or library.mach_host_self()  # pedirlo cada vez dejaría uno abierto
    ticks, count = (c_uint32 * 4)(), c_uint32(4)
    if status := library.host_statistics64(_port, CPU_LOAD, ticks, byref(count)):
        raise OSError(status, "host_statistics64")
    pages, count = (c_uint32 * 64)(), c_uint32(64)
    if status := library.host_statistics64(_port, VM_INFO64, pages, byref(count)):
        raise OSError(status, "host_statistics64")
    # vm_statistics64: free, active, inactive, wire (32 bits); 9 contadores de 64; purgeable, speculative; 4 de 64;
    # compressor, throttled, external, internal. Como el Monitor de Actividad: app + fija + comprimida.
    wired, purgeable, compressed, internal = pages[3], pages[22], pages[32], pages[35]
    total, size = c_uint64(), ctypes.c_size_t(8)
    library.sysctlbyname(b"hw.memsize", byref(total), byref(size), None, ctypes.c_size_t(0))
    used = (internal - purgeable + wired + compressed) * os.sysconf("SC_PAGE_SIZE")
    return (sum(ticks) - ticks[IDLE]) / os.sysconf("SC_CLK_TCK"), used, total.value


class Process(NamedTuple):
    pid: int
    seconds: float
    memory: int
    line: str


def _seconds(text) -> float:
    """De «1-02:03:04» o «3:04.05»."""
    days, _, rest = text.rpartition("-")
    total = 0.0
    for part in rest.split(":"):
        total = total * 60 + float(part)
    return total + int(days or 0) * 86400


def processes(*names) -> list[Process]:
    """Los de este usuario con ese nombre de programa."""
    said = subprocess.run(["ps", "-xww", "-o", "pid=,time=,rss=,command="], capture_output=True, text=True, errors="replace",
                          env={**os.environ, "LC_ALL": "C"}).stdout
    program, found = re.compile(rf"(?:^|/)(?:{'|'.join(map(re.escape, names))})(?: |$)"), []
    for line in said.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and program.search(parts[3]):
            found.append(Process(int(parts[0]), _seconds(parts[1]), int(parts[2]) * 1024, parts[3]))
    return found


# --- Ventanas -----------------------------------------------------------------------------
def present(pids) -> bool:
    """Pone delante uno de esos programas."""
    ctypes.CDLL(FRAMEWORKS.format("AppKit"))
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    objc.objc_getClass.argtypes, objc.objc_getClass.restype = [c_char_p], c_void_p
    objc.sel_registerName.argtypes, objc.sel_registerName.restype = [c_char_p], c_void_p
    send = ctypes.cast(objc.objc_msgSend, c_void_p).value
    find = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p, c_int32)(send)
    activate = ctypes.CFUNCTYPE(ctypes.c_bool, c_void_p, c_void_p, ctypes.c_ulong)(send)
    for pid in pids:
        app = find(objc.objc_getClass(b"NSRunningApplication"), objc.sel_registerName(b"runningApplicationWithProcessIdentifier:"), pid)
        if app and activate(app, objc.sel_registerName(b"activateWithOptions:"), 3):  # todas sus ventanas, sobre las demás
            return True
    return False


def terminal(command) -> list[str]:
    """Con qué abrir esa orden en Terminal: un guion que se borra al empezar."""
    handle, path = tempfile.mkstemp(prefix="boxemu-", suffix=".command")
    with os.fdopen(handle, "w") as file:
        file.write(f'#!/bin/sh\nrm -f "$0"\nexport PATH={shlex.quote(os.environ.get("PATH", ""))}\nexec {shlex.join(command)}\n')
    os.chmod(path, 0o700)
    return ["open", path]


# --- Teclado ------------------------------------------------------------------------------
# De la tecla de macOS (kVK_…) al código de PC, según su sitio en el teclado
CODES = {
    0x00: 0x1E, 0x01: 0x1F, 0x02: 0x20, 0x03: 0x21, 0x04: 0x23, 0x05: 0x22, 0x06: 0x2C, 0x07: 0x2D, 0x08: 0x2E, 0x09: 0x2F, 0x0A: 0x56,
    0x0B: 0x30, 0x0C: 0x10, 0x0D: 0x11, 0x0E: 0x12, 0x0F: 0x13, 0x10: 0x15, 0x11: 0x14, 0x12: 0x02, 0x13: 0x03, 0x14: 0x04, 0x15: 0x05,
    0x16: 0x07, 0x17: 0x06, 0x18: 0x0D, 0x19: 0x0A, 0x1A: 0x08, 0x1B: 0x0C, 0x1C: 0x09, 0x1D: 0x0B, 0x1E: 0x1B, 0x1F: 0x18, 0x20: 0x16,
    0x21: 0x1A, 0x22: 0x17, 0x23: 0x19, 0x24: 0x1C, 0x25: 0x26, 0x26: 0x24, 0x27: 0x28, 0x28: 0x25, 0x29: 0x27, 0x2A: 0x2B, 0x2B: 0x33,
    0x2C: 0x35, 0x2D: 0x31, 0x2E: 0x32, 0x2F: 0x34, 0x30: 0x0F, 0x31: 0x39, 0x32: 0x29, 0x33: 0x0E, 0x35: 0x01, 0x36: 0x15C, 0x37: 0x15B,
    0x38: 0x2A, 0x39: 0x3A, 0x3A: 0x38, 0x3B: 0x1D, 0x3C: 0x36, 0x3D: 0x138, 0x3E: 0x11D, 0x41: 0x53, 0x43: 0x37, 0x45: 0x4E, 0x47: 0x45,
    0x4B: 0x135, 0x4C: 0x11C, 0x4E: 0x4A, 0x52: 0x52, 0x53: 0x4F, 0x54: 0x50, 0x55: 0x51, 0x56: 0x4B, 0x57: 0x4C, 0x58: 0x4D, 0x59: 0x47,
    0x5B: 0x48, 0x5C: 0x49, 0x5D: 0x7D, 0x5E: 0x73, 0x5F: 0x7E, 0x60: 0x3F, 0x61: 0x40, 0x62: 0x41, 0x63: 0x3D, 0x64: 0x42, 0x65: 0x43,
    0x66: 0x7B, 0x67: 0x57, 0x68: 0x70, 0x69: 0x137, 0x6B: 0x46, 0x6D: 0x44, 0x6E: 0x15D, 0x6F: 0x58, 0x71: 0x146, 0x72: 0x152,
    0x73: 0x147, 0x74: 0x149, 0x75: 0x153, 0x76: 0x3E, 0x77: 0x14F, 0x78: 0x3C, 0x79: 0x151, 0x7A: 0x3B, 0x7B: 0x14B, 0x7C: 0x14D,
    0x7D: 0x150, 0x7E: 0x148,
}
ISO = int.from_bytes(b"ISO ", "big")


def _iso() -> bool:
    try:
        carbon = ctypes.CDLL(FRAMEWORKS.format("Carbon"))
        carbon.KBGetLayoutType.argtypes, carbon.KBGetLayoutType.restype = [ctypes.c_int16], c_uint32
        return carbon.KBGetLayoutType(carbon.LMGetKbdType()) == ISO
    except (OSError, AttributeError):
        return False


def pc_code(key: int) -> int:
    if key in (0x0A, 0x32) and _iso():  # en los teclados europeos, macOS da estas dos al revés
        key = 0x3C - key
    return CODES.get(key, 0)
