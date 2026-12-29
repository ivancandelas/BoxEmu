"""Cliente VNC (RFB 3.8) por websocket, como lo ofrece Proxmox. Sin Qt.

Todo el tráfico va por un solo hilo: OpenSSL no admite leer y escribir a la vez desde dos.
"""
from __future__ import annotations

import base64
import hashlib
import os
import select
import socket
import ssl
import struct
import threading
import zlib

from .i18n import tr

KEEPIDLE = socket.TCP_KEEPIDLE if hasattr(socket, "TCP_KEEPIDLE") else socket.TCP_KEEPALIVE  # así la llama macOS

RAW, COPY, ZLIB = 0, 1, 6
CURSOR, SIZE, POINTER_MODE, KEYCODES, LEDS, SCREENS = -239, -223, -257, -258, -261, -308
FASTER = -253  # nivel de compresión 3: lo que se ahorra con más no compensa la espera
ENCODINGS = (ZLIB, COPY, RAW, CURSOR, SIZE, SCREENS, POINTER_MODE, KEYCODES, LEDS, FASTER)
STILL = 0x7FFF  # en modo relativo, el centro: no se mueve
LIMIT = 1 << 28  # nada legítimo pesa más: una imagen de 8192 × 8192


class VncError(Exception):
    pass


# --- DES, solo para responder al desafío de la contraseña -----------------------------------
# Python no lo trae y las bibliotecas del sistema lo están retirando. Aquí no protege nada: de eso se encarga TLS.
def _table(text):
    return [int(n) - 1 for n in text.split()]


_IP = [n - 1 for first in (58, 60, 62, 64, 57, 59, 61, 63) for n in range(first, 0, -8)]
_FP = [_IP.index(n) for n in range(64)]
_E = [(4 * block + n - 1) % 32 for block in range(8) for n in range(6)]
_P = _table("16 7 20 21 29 12 28 17 1 15 23 26 5 18 31 10 2 8 24 14 32 27 3 9 19 13 30 6 22 11 4 25")
_PC1 = _table("57 49 41 33 25 17 9 1 58 50 42 34 26 18 10 2 59 51 43 35 27 19 11 3 60 52 44 36 "
              "63 55 47 39 31 23 15 7 62 54 46 38 30 22 14 6 61 53 45 37 29 21 13 5 28 20 12 4")
_PC2 = _table("14 17 11 24 1 5 3 28 15 6 21 10 23 19 12 4 26 8 16 7 27 20 13 2 "
              "41 52 31 37 47 55 30 40 51 45 33 48 44 49 39 56 34 53 46 42 50 36 29 32")
_SHIFTS = (1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1)
_S = [[int(c, 16) for c in box] for box in (
    "e4d12fb83a6c5907" "0f74e2d1a6cb9538" "41e8d62bfc973a50" "fc8249175b3ea06d",
    "f18e6b34972dc05a" "3d47f28ec01a69b5" "0e7ba4d158c6932f" "d8a13f42b67c05e9",
    "a09e63f51dc7b428" "d709346a285ecbf1" "d6498f30b12c5ae7" "1ad069874fe3b52c",
    "7de3069a1285bc4f" "d8b56f03472c1ae9" "a690cb7df13e5284" "3f06a1d8945bc72e",
    "2c417ab6853fd0e9" "eb2c47d150fa3986" "421bad78f9c5630e" "b8c71e2d6f09a453",
    "c1af92680d34e75b" "af427c9561de0b38" "9ef528c3704a1db6" "432c95fabe17608d",
    "4b2ef08d3c975a61" "d0b7491ae35c2f86" "14bdc37eaf680592" "6bd814a7950fe23c",
    "d2846fb1a93e50c7" "1fd8a374c56b0e92" "7b419ce206adf358" "21e74a8dfc90356b")]


def _bits(data: bytes) -> list[int]:
    return [byte >> n & 1 for byte in data for n in range(7, -1, -1)]


def des(key: bytes, block: bytes) -> bytes:
    k = [_bits(key)[n] for n in _PC1]
    text = [_bits(block)[n] for n in _IP]
    left, right = text[:32], text[32:]
    for shift in _SHIFTS:
        k = k[shift:28] + k[:shift] + k[28 + shift:] + k[28:28 + shift]
        mixed = [right[n] ^ k[m] for n, m in zip(_E, _PC2)]
        out = []
        for n, box in enumerate(_S):
            a, b, c, d, e, f = mixed[6 * n:6 * n + 6]
            value = box[(a << 1 | f) * 16 + (b << 3 | c << 2 | d << 1 | e)]
            out += [value >> 3 & 1, value >> 2 & 1, value >> 1 & 1, value & 1]
        left, right = right, [x ^ out[n] for x, n in zip(left, _P)]
    joined = [(right + left)[n] for n in _FP]
    return bytes(int("".join(map(str, joined[n:n + 8])), 2) for n in range(0, 64, 8))


def answer(password: str, challenge: bytes) -> bytes:
    """Solo cuentan los ocho primeros caracteres, y VNC da la vuelta a los bits de cada uno."""
    key = bytes(int(f"{byte:08b}"[::-1], 2) for byte in password.encode()[:8].ljust(8, b"\0"))
    return des(key, challenge[:8]) + des(key, challenge[8:])


# --- Websocket ------------------------------------------------------------------------------
def upgrade(sock, host: str, path: str, headers: dict) -> bytes:
    """Pide el websocket por una conexión ya abierta. Devuelve lo que el servidor haya mandado de más."""
    key = base64.b64encode(os.urandom(16)).decode()
    lines = [f"GET {path} HTTP/1.1", f"Host: {host}", "Connection: Upgrade", "Upgrade: websocket", "Sec-WebSocket-Version: 13",
             f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Protocol: binary", *(f"{k}: {v}" for k, v in headers.items())]
    sock.sendall("\r\n".join([*lines, "", ""]).encode())
    data = b""
    while b"\r\n\r\n" not in data:
        more = sock.recv(4096)
        if not more or len(data) > 65536:
            raise VncError(tr("The server closed the connection."))
        data += more
    head, _, rest = data.partition(b"\r\n\r\n")
    status, *found = head.decode("latin-1").split("\r\n")
    wanted = base64.b64encode(hashlib.sha1(f"{key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11".encode()).digest()).decode()
    accepted = next((v.strip() for k, _, v in (line.partition(":") for line in found) if k.lower() == "sec-websocket-accept"), "")
    if status.split(" ")[1:2] != ["101"] or accepted != wanted:
        raise VncError(" ".join(status.split(" ")[1:]) or status)
    return rest


def frame(data: bytes, kind=2) -> bytes:
    """Un mensaje del cliente: el protocolo obliga a enmascararlo."""
    mask, size = os.urandom(4), len(data)
    length = bytes([0x80 | size]) if size < 126 else struct.pack(">BH", 0x80 | 126, size) if size < 65536 else \
        struct.pack(">BQ", 0x80 | 127, size)
    return bytes([0x80 | kind]) + length + mask + bytes(b ^ mask[n % 4] for n, b in enumerate(data))


# --- VNC ------------------------------------------------------------------------------------
class Vnc:
    """tell(qué, *datos) se llama desde el hilo de la conexión:

    size ancho alto · rects [(x, y, ancho, alto, puntos o (x, y) de donde se copia)] · cursor ancho alto x y puntos máscara ·
    absolute sí/no · leds estado · closed motivo. Después de pintar unos «rects» hay que llamar a more().
    """

    def __init__(self, sock, password: str, tell, extra=b"", web=True):
        """web: va dentro de un websocket, como en Proxmox; si no, es una conexión directa."""
        self._web = web
        self._sock, self._password, self._tell = sock, password, tell
        self._raw, self._data = bytearray(extra), bytearray()  # del websocket, y ya sin él
        self._out, self._lock = bytearray(), threading.Lock()
        self._wake, self._bell = socket.socketpair()
        self._closed = False
        self._zlib = zlib.decompressobj()
        self.size, self.absolute = (0, 0), True
        self.keycodes = False  # QEMU entiende la tecla física; otros servidores, solo la letra
        self.screen = None  # (id, opciones) del monitor, si el servidor deja cambiar su tamaño
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def close(self):
        self._closed = True
        self._ring()

    # --- Lo que se envía, desde cualquier hilo ------------------------------------------------
    def _ring(self):
        try:
            self._bell.send(b"!")
        except OSError:  # ya se cerró
            pass

    def _send(self, data: bytes):
        with self._lock:
            self._out += frame(data) if self._web else data
        self._ring()

    def more(self, whole=False):
        self._send(struct.pack(">BBHHHH", 3, not whole, 0, 0, *self.size))

    def key(self, code: int, keysym: int, down: bool):
        """code: el de keycodes.py, con 0x100 en las teclas extendidas."""
        if self.keycodes:
            self._send(struct.pack(">BBHII", 255, 0, down, keysym, code & 0x7F | (0x80 if code & 0x100 else 0)))
        elif keysym:
            self._send(struct.pack(">BBHI", 4, down, 0, keysym))

    def pointer(self, mask: int, x: int, y: int):
        self._send(struct.pack(">BBHH", 5, mask & 0xFF, max(0, min(0xFFFF, x)), max(0, min(0xFFFF, y))))

    def resize(self, width: int, height: int):
        if self.screen and (width, height) != self.size:
            number, flags = self.screen
            self._send(struct.pack(">BxHHBxIHHHHI", 251, width, height, 1, number, 0, 0, width, height, flags))

    # --- Lo que se recibe --------------------------------------------------------------------
    def _run(self):
        reason = ""
        try:
            self._sock.setblocking(False)
            for option, value in ((KEEPIDLE, 20), (socket.TCP_KEEPINTVL, 5), (socket.TCP_KEEPCNT, 4)) if \
                    self._sock.family in (socket.AF_INET, socket.AF_INET6) else ():  # para enterarse si se corta la red
                self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                self._sock.setsockopt(socket.IPPROTO_TCP, option, value)
            self._greet()
            while True:
                self._message()
        except (VncError, OSError, ValueError, zlib.error, struct.error) as exc:
            reason = str(exc)
        finally:
            for sock in (self._sock, self._wake, self._bell):
                sock.close()
        self._tell("closed", "" if self._closed else reason)

    def _pump(self):
        """Espera a que haya algo que hacer: envía lo pendiente y recoge lo que llegue."""
        if self._closed:
            raise VncError("")
        with self._lock:
            waiting = bytes(self._out)
        pending = getattr(self._sock, "pending", lambda: 0)()
        ready, writable, _ = select.select([self._sock, self._wake], [self._sock] if waiting else [], [], 0 if pending else None)
        if self._wake in ready:
            self._wake.recv(4096)
        if writable:
            try:
                sent = self._sock.send(waiting)
                with self._lock:
                    del self._out[:sent]
            except BlockingIOError:
                pass
            except OSError as exc:
                if not _busy(exc):
                    raise
        if self._sock in ready or pending:
            try:
                data = self._sock.recv(1 << 18)
            except OSError as exc:
                if not _busy(exc):
                    raise
                return
            if not data:
                raise VncError(tr("The server closed the connection."))
            self._raw += data
            self._unwrap()

    def _unwrap(self):
        if not self._web:
            self._data += self._raw
            self._raw.clear()
            return
        while len(self._raw) >= 2:
            kind, size, start = self._raw[0] & 15, self._raw[1] & 127, 2
            if size > 125:
                start = 4 if size == 126 else 10
                if len(self._raw) < start:
                    return
                size = int.from_bytes(self._raw[2:start], "big")
            if self._raw[1] & 128 or size > LIMIT:
                raise VncError(tr("The answer of the server was not understood."))
            if len(self._raw) < start + size:
                return
            content = bytes(self._raw[start:start + size])
            del self._raw[:start + size]
            if kind == 8:
                raise VncError(tr("The server closed the connection."))
            if kind == 9:
                with self._lock:
                    self._out += frame(content, 10)
            elif kind < 3:
                self._data += content

    def _read(self, size: int) -> bytes:
        if size > LIMIT:
            raise VncError(tr("The answer of the server was not understood."))
        self._unwrap()
        while len(self._data) < size:
            self._pump()
        data = bytes(self._data[:size])
        del self._data[:size]
        return data

    def _unpack(self, form):
        return struct.unpack(">" + form, self._read(struct.calcsize(">" + form)))

    def _greet(self):
        if not self._read(12).startswith(b"RFB 003."):
            raise VncError(tr("The answer of the server was not understood."))
        self._send(b"RFB 003.008\n")
        kinds = self._read(self._read(1)[0])
        if not kinds:
            raise VncError(self._read(self._unpack("I")[0]).decode("utf-8", "replace"))
        if 2 in kinds:
            self._send(b"\2")
            self._send(answer(self._password, self._read(16)))
        elif 1 in kinds:
            self._send(b"\1")
        else:
            raise VncError(tr("The server asks for a kind of access that BoxEmu does not know."))
        if self._unpack("I")[0]:
            raise VncError(self._read(self._unpack("I")[0]).decode("utf-8", "replace"))
        self._send(b"\1")  # sin echar a quien ya la esté viendo
        width, height, _format, name = self._unpack("HH16sI")
        self._read(name)
        self._send(struct.pack(">B3xBBBBHHHBBB3x", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0))
        self._send(struct.pack(f">BxH{len(ENCODINGS)}i", 2, len(ENCODINGS), *ENCODINGS))
        self._resized(width, height)
        self.more(True)

    def _resized(self, width, height):
        self.size = width, height
        self._tell("size", width, height)

    def _message(self):
        kind = self._read(1)[0]
        if kind == 0:
            self._update()
        elif kind == 1:  # colores de una paleta: no se usa
            self._read(self._unpack("xHH")[1] * 6)
        elif kind == 3:  # portapapeles
            self._read(abs(self._unpack("3xi")[0]))
        elif kind != 2:  # el 2 es el timbre
            raise VncError(tr("The answer of the server was not understood."))

    def _update(self):
        rects, whole = [], False
        for _ in range(self._unpack("xH")[0]):
            x, y, width, height, kind = self._unpack("HHHHi")
            if kind == RAW:
                rects.append((x, y, width, height, self._read(width * height * 4)))
            elif kind == ZLIB:
                # Uno de margen: con el tamaño justo, el final del bloque quedaría sin leer y estropearía el siguiente.
                data = self._zlib.decompress(self._read(self._unpack("I")[0]), width * height * 4 + 1)
                if len(data) != width * height * 4:
                    raise VncError(tr("The answer of the server was not understood."))
                rects.append((x, y, width, height, data))
            elif kind == COPY:
                rects.append((x, y, width, height, self._unpack("HH")))
            elif kind == CURSOR:
                self._tell("cursor", width, height, x, y, self._read(width * height * 4), self._read((width + 7) // 8 * height))
            elif kind in (SIZE, SCREENS):
                if kind == SCREENS:
                    screens = [self._unpack("IHHHHI") for _ in range(self._unpack("B3x")[0])]
                    self.screen = (screens[0][0], screens[0][5]) if screens else (0, 0)
                    if x == 1 and y:  # se le pidió un tamaño y no quiso
                        continue
                if (width, height) != self.size:
                    if rects:
                        self._tell("rects", rects)
                        rects = []
                    self._resized(width, height)
                    whole = True
            elif kind == POINTER_MODE:
                self.absolute = bool(x)
                self._tell("absolute", self.absolute)
            elif kind == KEYCODES:
                self.keycodes = True
            elif kind == LEDS:
                self._tell("leds", self._read(1)[0])
            else:
                raise VncError(tr("The answer of the server was not understood."))
        if whole:
            self.more(True)
        self._tell("rects", rects)


def _busy(exc) -> bool:
    return isinstance(exc, (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError))
