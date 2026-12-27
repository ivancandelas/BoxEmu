"""VNC por websocket contra un servidor simulado que habla el protocolo de verdad."""
import base64
import hashlib
import socket
import struct
import threading
import time
import unittest
import zlib

from boxemu import vnc
from boxemu.vnc import Vnc, VncError

PASSWORD = "PVEVNC:6789"


def pixels(color, count):
    return bytes([*color, 0]) * count


class Server:
    """Un servidor VNC como el de QEMU; `heard` guarda los mensajes del cliente."""

    def __init__(self, sock, size=(64, 48), extended=True, kinds=b"\2", paint=None):
        self.sock, self.size, self.extended, self.kinds = sock, size, extended, kinds
        self.data, self.heard, self.zlib = b"", [], zlib.compressobj()
        self.error, self.paint = None, paint  # paint(servidor): qué dibujar cuando piden la imagen entera
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def send(self, data, cut=None):
        """cut: en cuántos trozos llega, para que ningún mensaje caiga entero en un marco."""
        for n in range(0, len(data), cut or max(1, len(data))):
            part = data[n:n + (cut or len(data))]
            head = bytes([0x82, len(part)]) if len(part) < 126 else struct.pack(">BBH", 0x82, 126, len(part)) if len(part) < 65536 else \
                struct.pack(">BBQ", 0x82, 127, len(part))
            self.sock.sendall(head + part)

    def _bytes(self, size):
        data = b""
        while len(data) < size:
            more = self.sock.recv(size - len(data))
            if not more:
                raise EOFError
            data += more
        return data

    def read(self, size):
        while len(self.data) < size:
            kind, length = self._bytes(2)
            assert length & 128, "el cliente debe enmascarar"
            length &= 127
            if length > 125:
                length = int.from_bytes(self._bytes(2 if length == 126 else 8), "big")
            mask = self._bytes(4)
            content = bytes(b ^ mask[n % 4] for n, b in enumerate(self._bytes(length)))
            if kind & 15 == 10:
                self.heard.append(("pong", content))
            else:
                self.data += content
        found, self.data = self.data[:size], self.data[size:]
        return found

    def unpack(self, form):
        return struct.unpack(">" + form, self.read(struct.calcsize(">" + form)))

    def _run(self):
        try:
            self.send(b"RFB 003.008\n", 5)
            assert self.read(12) == b"RFB 003.008\n"
            self.send(bytes([len(self.kinds)]) + self.kinds)
            if self.kinds == b"\2":
                assert self.read(1) == b"\2"
                challenge = bytes(range(16))
                self.send(challenge)
                if self.read(16) != vnc.answer(PASSWORD, challenge):
                    return self.send(struct.pack(">II", 1, 5) + b"clave")
            else:
                self.read(1)
            self.send(struct.pack(">I", 0))
            self.read(1)
            self.send(struct.pack(">HH16xI", *self.size, 4) + b"QEMU")
            while True:
                kind = self.read(1)[0]
                if kind == 0:
                    self.heard.append(("format", *self.unpack("3xBBBBHHHBBB3x")))
                elif kind == 2:
                    self.heard.append(("encodings", self.unpack(f"{self.unpack('xH')[0]}i")))
                    if self.extended:
                        self.update((0, 0, *self.size, vnc.KEYCODES, b""), (0, 0, *self.size, vnc.SCREENS, struct.pack(
                            ">B3xIHHHHI", 1, 7, 0, 0, *self.size, 0)), (0, 0, 1, 1, vnc.LEDS, b"\2"))
                elif kind == 3:
                    self.heard.append(("more", *self.unpack("BHHHH")))
                    if self.paint and not self.heard[-1][1]:
                        self.paint(self)
                elif kind == 4:
                    self.heard.append(("keysym", *self.unpack("BxxI")))
                elif kind == 5:
                    self.heard.append(("pointer", *self.unpack("BHH")))
                elif kind == 251:
                    self.heard.append(("resize", *self.unpack("xHHBxIHHHHI")))
                elif kind == 255:
                    self.heard.append(("key", *self.unpack("xHII")))
                else:
                    raise AssertionError(f"mensaje {kind}")
        except (EOFError, OSError):
            pass
        except AssertionError as exc:
            self.error = exc

    def update(self, *rects, cut=None):
        self.send(struct.pack(">BxH", 0, len(rects)) + b"".join(struct.pack(">HHHHi", *r[:5]) + r[5] for r in rects), cut)

    def packed(self, data):
        done = self.zlib.compress(data) + self.zlib.flush(zlib.Z_SYNC_FLUSH)
        return struct.pack(">I", len(done)) + done

    def of(self, kind):
        return [h[1:] for h in list(self.heard) if h[0] == kind]


def wait(done, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if done():
            return True
        time.sleep(0.005)
    return False


class VncTest(unittest.TestCase):
    def open(self, password=PASSWORD, **options):
        here, there = socket.socketpair()
        self.addCleanup(there.close)
        server, news = Server(there, **options), []
        client = Vnc(here, password, lambda *n: news.append(n))
        self.addCleanup(client.close)
        client.start()
        return server, client, news

    def test_des(self):
        self.assertEqual(vnc.des(bytes.fromhex("133457799BBCDFF1"), bytes.fromhex("0123456789ABCDEF")).hex(), "85e813540f0ab405")
        self.assertEqual(vnc.answer("12345678X", bytes(16)), vnc.answer("12345678", bytes(16)))

    def test_picture(self):
        server, client, news = self.open()
        self.assertTrue(wait(lambda: server.of("more")))
        self.assertEqual(news[0], ("size", 64, 48))
        self.assertEqual(server.of("format"), [(32, 24, 0, 1, 255, 255, 255, 16, 8, 0)])
        self.assertEqual(server.of("more")[0], (0, 0, 0, 64, 48))  # la primera, entera
        self.assertTrue(wait(lambda: client.keycodes))
        first, second = bytes(range(256)) * 12, pixels((1, 2, 3), 768)
        for data in (first, second, first):  # la compresión sigue de un mensaje al otro
            server.update((0, 0, 32, 24, vnc.ZLIB, server.packed(data)), cut=100)
        server.update((3, 4, 2, 1, vnc.RAW, pixels((9, 9, 9), 2)), (8, 8, 4, 4, vnc.COPY, struct.pack(">HH", 1, 2)))
        rects = lambda: [r for n in news if n[0] == "rects" for r in n[1]]
        self.assertTrue(wait(lambda: len(rects()) == 5))
        self.assertEqual([r[4] for r in rects()], [first, second, first, pixels((9, 9, 9), 2), (1, 2)])
        self.assertIsNone(server.error)

    def test_input(self):
        server, client, _ = self.open()
        self.assertTrue(wait(lambda: client.keycodes and client.screen))
        client.key(0x1E, ord("a"), True)
        client.key(0x153, 0xFFFF, False)
        client.pointer(1, 10, 70000)
        client.resize(64, 48)  # ya la tiene
        client.resize(800, 600)
        self.assertTrue(wait(lambda: server.of("resize")))
        self.assertEqual(server.of("key"), [(1, ord("a"), 0x1E), (0, 0xFFFF, 0x53 | 0x80)])
        self.assertEqual(server.of("pointer"), [(1, 10, 65535)])
        self.assertEqual(server.of("resize"), [(800, 600, 1, 7, 0, 0, 800, 600, 0)])

    def test_plain_server(self):
        """La pantalla por serie de Proxmox no es QEMU: solo entiende letras y no cambia de tamaño."""
        server, client, _ = self.open(extended=False, kinds=b"\1")
        self.assertTrue(wait(lambda: server.of("more")))
        client.key(0x1E, ord("a"), True)
        client.key(0x1F, 0, True)
        client.resize(800, 600)
        client.pointer(0, 1, 1)
        self.assertTrue(wait(lambda: server.of("pointer")))
        self.assertEqual((server.of("keysym"), server.of("key"), server.of("resize")), ([(1, ord("a"))], [], []))

    def test_new_size_asks_for_everything(self):
        server, client, news = self.open()
        self.assertTrue(wait(lambda: client.keycodes))
        server.update((0, 0, 100, 50, vnc.SIZE, b""))
        self.assertTrue(wait(lambda: (0, 0, 0, 100, 50) in server.of("more")))
        self.assertIn(("size", 100, 50), news)

    def test_ping(self):
        server, client, _ = self.open()
        self.assertTrue(wait(lambda: client.keycodes))
        server.sock.sendall(b"\x89\x04hola")
        self.assertTrue(wait(lambda: server.of("pong") == [(b"hola",)] or client.pointer(0, 0, 0)))

    def test_endings(self):
        server, client, news = self.open("otra")
        self.assertTrue(wait(lambda: news))
        self.assertEqual(news, [("closed", "clave")])
        server, client, news = self.open()
        self.assertTrue(wait(lambda: client.keycodes))
        server.sock.shutdown(socket.SHUT_RDWR)
        self.assertTrue(wait(lambda: news[-1][0] == "closed" and news[-1][1]))
        server, client, news = self.open()
        self.assertTrue(wait(lambda: client.keycodes))
        client.close()  # pedido: sin motivo
        self.assertTrue(wait(lambda: news[-1] == ("closed", "")))
        client.key(1, 1, True)  # ya no hace nada

    def test_nonsense_is_refused(self):
        for bad in (b"\x82\x7f" + b"\xff" * 8, b"\x82\x04" + struct.pack(">BxH", 77, 1)):
            server, client, news = self.open()
            self.assertTrue(wait(lambda: client.keycodes))
            server.sock.sendall(bad)
            self.assertTrue(wait(lambda: news[-1][0] == "closed" and news[-1][1]))

    def test_upgrade(self):
        def serve(sock, status, good=True):
            text = sock.recv(4096).decode()
            key = next(line.split(": ")[1] for line in text.split("\r\n") if line.startswith("Sec-WebSocket-Key"))
            mark = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            sock.sendall(f"HTTP/1.1 {status}\r\nSec-WebSocket-Accept: {mark if good else 'x'}\r\n\r\nresto".encode())
        for status, good, wanted in (("101 Switching", True, b"resto"), ("101 Switching", False, None), ("403 Prohibido", True, None)):
            here, there = socket.socketpair()
            with here, there:
                threading.Thread(target=serve, args=(there, status, good), daemon=True).start()
                if wanted:
                    self.assertEqual(vnc.upgrade(here, "pve", "/x", {"A": "b"}), wanted)
                else:
                    with self.assertRaises(VncError):
                        vnc.upgrade(here, "pve", "/x", {})


if __name__ == "__main__":
    unittest.main()
