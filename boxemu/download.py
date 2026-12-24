"""Descargar un archivo y comprobar que llegó entero. Sin Qt."""
from __future__ import annotations

import hashlib
import http.client
import socket
import urllib.request

from .importer import Cancelled


class Damaged(Exception):
    """Lo descargado no es lo que se anunció."""


def _connect(address, timeout=15, source_address=None):
    """Primero IPv4: en muchas redes IPv6 parece estar pero no contesta, y Python espera a cada dirección en orden."""
    found = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
    error = OSError(address[0])
    for family, kind, proto, _, where in sorted(found, key=lambda a: a[0] != socket.AF_INET):
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(5)
            sock.connect(where)
            sock.settimeout(timeout)
            return sock
        except OSError as exc:
            sock.close()
            error = exc
    raise error


class _Connection(http.client.HTTPSConnection):
    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self._create_connection = _connect


class _Handler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_Connection, req)


_opener = urllib.request.build_opener(_Handler)


def open_url(url, method="GET", **headers):
    return _opener.open(urllib.request.Request(url, headers={"User-Agent": "BoxEmu", **headers}, method=method), timeout=15)


def to_file(url, path, size, digest, algorithm="sha256", progress=None, cancelled=None):
    """Escribe en path, que borra si algo falla. Lanza OSError, Damaged o Cancelled."""
    found, done = hashlib.new(algorithm), 0
    try:
        with open_url(url) as answer, open(path, "wb") as file:
            while block := answer.read(2**18):
                if cancelled and cancelled():
                    raise Cancelled
                file.write(block)
                found.update(block)
                done += len(block)
                if done > size:
                    break
                if progress:
                    progress(100 * done / size)
        if done != size or found.hexdigest() != digest:
            raise Damaged
    except BaseException:
        path.unlink(missing_ok=True)
        raise
