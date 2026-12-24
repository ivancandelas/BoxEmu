"""Imágenes de nube: leer los índices y descargar comprobando. Sin red."""
import hashlib
import io
import json
import socket
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from boxemu import cloudimages, download
from boxemu.backend import BackendError
from boxemu.cloudimages import CloudImage, catalog, fetch
from boxemu.importer import Cancelled

FEDORA = [{"version": v, "arch": a, "variant": "Cloud", "subvariant": s, "sha256": "f" * 64, "size": "5", "link": link}
          for v, a, s, link in (
              ("45 Beta", "x86_64", "Cloud_Base", cloudimages.FEDORA_FILES + "Fedora-Cloud-Base-Generic-45-0.1.x86_64.qcow2"),
              ("9", "x86_64", "Cloud_Base", cloudimages.FEDORA_FILES + "Fedora-Cloud-Base-Generic-9-1.x86_64.qcow2"),
              ("45", "x86_64", "Cloud_Base", cloudimages.FEDORA_FILES + "Fedora-Cloud-Base-Generic-45-1.4.x86_64.qcow2"),
              ("45", "x86_64", "Cloud_Base", cloudimages.FEDORA_FILES + "Fedora-Cloud-Base-Azure-45-1.4.x86_64.vhdfixed.xz"),
              ("44", "aarch64", "Cloud_Base", cloudimages.FEDORA_FILES + "Fedora-Cloud-Base-Generic-44-1.7.aarch64.qcow2"),
              ("46", "x86_64", "Cloud_Base", "https://example.com/Fedora-Cloud-Base-Generic-46-1.x86_64.qcow2"))]


class Answer(io.BytesIO):
    headers = {"Content-Length": "7"}


def network(fail=""):
    def answer(request, timeout):
        url = request.full_url
        if fail and fail in url:
            raise urllib.error.URLError("sin red")
        if url == cloudimages.FEDORA:
            return Answer(json.dumps(FEDORA).encode())
        if url == cloudimages.UBUNTU:
            return Answer(b'"'.join(b'<a href="%s/"' % n for n in (b"22.04", b"25.04", b"24.04", b"26.10", b"26.04", b"8.04")))
        if url.endswith("SHA512SUMS"):
            return Answer("".join(f"{str(n % 10) * 128}  debian-{n}-{kind}-amd64.qcow2\n" for n in (12, 13)
                                  for kind in ("generic", "genericcloud")).encode())
        if url.endswith("SHA256SUMS"):
            return Answer("".join(f"{'a' * 64} *ubuntu-{n}.04-server-cloudimg-amd64.img\n" for n in (24, 26)).encode())
        return Answer()
    return mock.patch("boxemu.download._opener.open", answer)


class CloudImagesTest(unittest.TestCase):
    def test_catalog(self):
        with network():
            found = catalog()
        self.assertEqual([i.name for i in found], ["Debian 13", "Debian 12", "Ubuntu 26.04", "Ubuntu 24.04", "Fedora 45",
                                                   "Fedora 9"])
        self.assertEqual((found[0].digest, found[0].size), ("3" * 128, 7))
        with network(fail="debian"):
            self.assertEqual(len(catalog()), 4)  # las demás sí salen
        with network(fail="://"), self.assertRaisesRegex(BackendError, "sin red"):
            catalog()

    def test_fetch(self):
        body, seen = b"imagen" * 10, []

        def image(data=body, **kw):
            return CloudImage(**{"name": "X", "url": "https://example.com/x.qcow2", "size": len(data), "osinfo": "",
                                 "digest": hashlib.sha512(data).hexdigest(), "algorithm": "sha512", **kw})

        def names():
            return sorted(p.name for p in folder.iterdir())
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("boxemu.download._opener.open", side_effect=lambda *a, **k: io.BytesIO(body)) as opened:
            folder = Path(tmp, "Descargas")
            for wrong in ({"digest": "0" * 128}, {"size": 3}, {"size": 999}):
                with self.assertRaises(BackendError):
                    fetch(image(**wrong), folder)
            with self.assertRaises(Cancelled):
                fetch(image(), folder, cancelled=lambda: True)
            self.assertEqual(names(), [])
            path = fetch(image(), folder, seen.append)
            self.assertEqual((path.read_bytes(), seen[-1], names()), (body, 100, ["x.qcow2"]))
            opened.reset_mock()
            self.assertEqual(fetch(image(), folder), path)
            opened.assert_not_called()  # ya estaba
            path.write_bytes(b"otra")
            second = fetch(image(), folder)
            self.assertEqual((path.read_bytes(), second.read_bytes()), (b"otra", body))
            opened.reset_mock()
            self.assertEqual(fetch(image(), folder), second)
            opened.assert_not_called()

    def test_ipv4_first(self):
        tried = []

        class Socket:
            def __init__(self, family, *_):
                self.family = family

            def connect(self, where):
                tried.append(where)
                if where == "4a":
                    raise TimeoutError

            def settimeout(self, _):
                pass

            def close(self):
                pass
        found = [(f, socket.SOCK_STREAM, 6, "", w) for f, w in (
            (socket.AF_INET6, "6"), (socket.AF_INET, "4a"), (socket.AF_INET, "4b"))]
        with mock.patch("socket.getaddrinfo", return_value=found), mock.patch("socket.socket", Socket):
            download._connect(("x", 443))
        self.assertEqual(tried, ["4a", "4b"])


if __name__ == "__main__":
    unittest.main()
