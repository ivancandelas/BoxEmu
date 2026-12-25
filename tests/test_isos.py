"""Catálogo de ISO: leer lo que publica cada proyecto y descargar comprobando. Sin red."""
import hashlib
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from boxemu import cloudimages, download, isos
from boxemu.backend import BackendError
from boxemu.cloudimages import CloudImage
from boxemu.importer import Cancelled
from boxemu.isos import Iso, catalog, fetch

A, B = "a" * 64, "b" * 64


def folders(*names):
    return "".join(f'<a href="{n}/">{n}/</a>' for n in names)


def rebuild(name, version):
    return "".join(f"# {name}-{v}-x86_64-{k}.iso: 5 bytes\nSHA256 ({name}-{v}-x86_64-{k}.iso) = {A}\n"
                   for k in ("boot", "minimal", "dvd") for v in (version, version + "-20261112.0"))


FEDORA = [{"version": v, "arch": "x86_64", "variant": k, "subvariant": k, "sha256": A, "size": "5",
           "link": f"{cloudimages.FEDORA_FILES}Fedora-{k}-{w}-{v}.iso"}
          for v in ("43", "45", "44", "46 Beta") for k, w in (
              ("Everything", "netinst-x86_64"), ("KDE", "Desktop-Live"), ("Workstation", "Live"), ("Server", "dvd-x86_64"))]
PAGES = {
    isos.DEBIAN + "SHA512SUMS": f"{'c' * 128}  debian-13.8.0-amd64-netinst.iso\n{'d' * 128}  debian-edu-13.8.0-amd64-netinst.iso\n",
    isos.UBUNTU: folders("22.04", "24.04", "24.04.5", "25.10", "26.04", "26.10"),
    **{f"{isos.UBUNTU}{v}/SHA256SUMS": "".join(f"{d} *ubuntu-{v}{p}-{k}-amd64.iso\n" for k in ("desktop", "live-server")
                                               for p, d in (("", A), (".9", A), (".10", B))) for v in ("24.04", "26.04", "26.10")},
    isos.FEDORA: json.dumps(FEDORA),
    isos.MINT: folders("9", "22.3", "27"),
    isos.MINT + "27/sha256sum.txt": f"{A} *linuxmint-27-cinnamon-64bit.iso\n{A} *linuxmint-27-xfce-64bit.iso\n",
    isos.LEAP_VERSIONS: json.dumps({"Leap": [{"version": v, "state": s} for v, s in (
        ("16.2", "Beta"), ("16.1", "Stable"), ("16.0", "Stable"), ("42.3", "EOL"))]}),
    **{f"{isos.SUSE}distribution/leap/16.1/offline/Leap-16.1-{k}-installer-x86_64.install.iso.sha512":
       f"{'c' * 128}  Leap-16.1-{k}-installer-x86_64.install.iso\n" for k in ("online", "offline")},
    **{f"{isos.SUSE}tumbleweed/iso/openSUSE-Tumbleweed-{k}-x86_64-Current.iso.sha256":
       f"{A}  openSUSE-Tumbleweed-{k}-x86_64-Snapshot20261224-Media.iso\n" for k in ("NET", "DVD")},
    isos.ARCH + "sha256sums.txt": f"{A}  archlinux-2026.12.01-x86_64.iso\n{A}  archlinux-x86_64.iso\n",
    isos.ALPINE + "latest-releases.yaml": "---\n" + "".join(
        f'-\n  title: "X"\n  desc: |\n    Text.\n  version: 3.25.1\n  flavor: alpine-{k}\n  file: alpine-{k}-3.25.1-x86_64.iso\n'
        f"  size: 5\n  sha256: {A}\n  sha512: {'c' * 128}\n" for k in ("standard", "extended", "virt")),
    isos.ROCKY: folders("8", "9", "10"), isos.ALMA: folders("8", "9", "10"),
    **{f"{base}{v}/isos/x86_64/CHECKSUM": rebuild(name, f"{v}.3") for base, name in (
        (isos.ROCKY, "Rocky"), (isos.ALMA, "AlmaLinux")) for v in ("9", "10")},
    isos.FREEBSD: folders("14.4", "14.5", "15.1", "15.2"),
    **{f"{isos.FREEBSD}{v}/CHECKSUM.SHA256-FreeBSD-{v}-RELEASE-amd64":
       f"SHA256 (FreeBSD-{v}-RELEASE-amd64-disc1.iso) = {A}\n" for v in ("14.5", "15.2")},
    isos.OPENBSD: folders("7.9", "8.0"),
    isos.OPENBSD + "8.0/amd64/SHA256": f"SHA256 (cd80.iso) = {B}\nSHA256 (install80.iso) = {A}\n"}


class Answer(io.BytesIO):
    headers = {"Content-Length": "7"}

    def __init__(self, body, url="", status=200):
        super().__init__(body)
        self.url, self.status = url, status

    def geturl(self):
        return self.url


def network(fail="", moved=""):
    def answer(request, timeout):
        url = request.full_url
        if fail and fail in url:
            raise urllib.error.URLError("sin red")
        if request.get_method() == "HEAD":
            return Answer(b"", url)
        return Answer(PAGES[url].encode(), "https://espejo.example/x" if moved and moved in url else url)
    return mock.patch("boxemu.download._opener.open", answer)


class IsosTest(unittest.TestCase):
    def test_catalog(self):
        with network():
            found, missing = catalog()
        self.assertEqual(missing, [])
        names = {}
        for iso in found:
            names.setdefault(iso.system, []).append(iso.name)
        self.assertEqual({k: list(dict.fromkeys(v)) for k, v in names.items()}, {
            "Debian": ["Debian 13.8.0"], "Ubuntu": ["Ubuntu 26.10", "Ubuntu 26.04 LTS", "Ubuntu 24.04 LTS"],
            "Fedora": ["Fedora 45", "Fedora 44"], "Linux Mint": ["Linux Mint 27"],
            "openSUSE": ["openSUSE Leap 16.1", "openSUSE Tumbleweed"], "Arch Linux": ["Arch Linux 2026.12.01"],
            "Alpine": ["Alpine 3.25.1"], "Rocky Linux": ["Rocky Linux 10.3", "Rocky Linux 9.3"],
            "AlmaLinux": ["AlmaLinux 10.3", "AlmaLinux 9.3"], "FreeBSD": ["FreeBSD 15.2", "FreeBSD 14.5"],
            "OpenBSD": ["OpenBSD 8.0"], "FreeDOS": ["FreeDOS 1.4"]})
        files = {i.file: i for i in found}
        self.assertEqual(files["ubuntu-24.04.10-desktop-amd64.iso"].digest, B)  # .10 es más nueva que .9
        self.assertEqual((files["debian-13.8.0-amd64-netinst.iso"].algorithm, files["debian-13.8.0-amd64-netinst.iso"].size),
                         ("sha512", 7))
        self.assertIn("openSUSE-Tumbleweed-NET-x86_64-Snapshot20261224-Media.iso", files)
        self.assertEqual({i.system for i in found if i.auto}, {"Debian", "Ubuntu", "Fedora", "FreeBSD"})
        self.assertEqual([i.detail for i in found if i.name == "Fedora 45"][:2],
                         [isos._desktop("GNOME"), isos._desktop("KDE Plasma")])
        self.assertTrue(all(i.url.startswith("https://") for i in found))
        self.assertEqual({i.osinfo.split("/", 3)[3] for i in found}, {
            "debian/13", "ubuntu/26.10", "ubuntu/26.04", "ubuntu/24.04", "fedora/45", "fedora/44", "linuxmint/27", "opensuse/16.1",
            "opensuse/tumbleweed", "archlinux/rolling", "alpinelinux/3.25", "rocky/10", "rocky/9", "almalinux/10", "almalinux/9",
            "freebsd/15.2", "freebsd/14.5", "openbsd/8.0", "freedos/1.4"})

    def test_missing(self):
        with network(fail="debian"):
            self.assertEqual(catalog()[1], ["Debian"])
        with network(moved="SHA512SUMS"):  # las sumas de otro servidor no prueban nada
            self.assertEqual(catalog()[1], ["Debian"])
        with network(fail="://"):
            found, missing = catalog()
            self.assertEqual(([i.system for i in found], len(missing)), (["FreeDOS"], len(isos.SOURCES) - 1))
        with mock.patch.dict(PAGES, {isos.OPENBSD + "8.0/amd64/SHA256": "<html>", isos.LEAP_VERSIONS: "[]",
                                     isos.ALPINE + "latest-releases.yaml": ""}), network():
            self.assertEqual(catalog()[1], ["openSUSE", "Alpine", "OpenBSD"])

    def test_inside_zip(self):
        disc, packed = b"disco" * 50, io.BytesIO()
        with zipfile.ZipFile(packed, "w") as pack:
            pack.writestr("LIVE.iso", disc)
            pack.writestr("readme.txt", "x")
        packed = packed.getvalue()

        def iso(name="LIVE.iso", content=disc):
            return Iso("X", "https://example.com/x.zip", len(packed), hashlib.sha256(packed).hexdigest(), "sha256", "",
                       inside=CloudImage("X", "https://example.com/" + name, len(content),
                                         hashlib.sha256(content).hexdigest(), "sha256", ""))
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("boxemu.download._opener.open", side_effect=lambda *a, **k: Answer(packed)) as opened:
            folder = Path(tmp)
            for wrong in (iso("otro.iso"), iso(content=b"disco" * 49)):
                with self.assertRaises(BackendError):
                    fetch(wrong, folder)
            with self.assertRaises(Cancelled):
                fetch(iso(), folder, cancelled=lambda: True)
            self.assertEqual(list(folder.iterdir()), [])
            path = fetch(iso(), folder)
            self.assertEqual((path.name, path.read_bytes(), len(list(folder.iterdir()))), ("LIVE.iso", disc, 1))
            opened.reset_mock()
            self.assertEqual(fetch(iso(), folder), path)
            opened.assert_not_called()


    def test_same_file_twice(self):
        """Dos máquinas nuevas con la misma imagen: la segunda espera y aprovecha la descarga."""
        body, calls, both = b"imagen" * 9, [], threading.Barrier(2)

        def opened(request, timeout):
            calls.append(request.full_url)
            time.sleep(0.3)
            return Answer(body)
        iso = Iso("X", "https://example.com/x.iso", len(body), hashlib.sha256(body).hexdigest(), "sha256", "")
        with tempfile.TemporaryDirectory() as tmp, mock.patch("boxemu.download._opener.open", opened), \
                ThreadPoolExecutor(2) as pool:
            paths = list(pool.map(lambda _: (both.wait(), fetch(iso, Path(tmp)))[1], range(2)))
            self.assertEqual((len(calls), paths[0], paths[0].read_bytes()), (1, paths[1], body))


class Cut(Answer):
    """Se corta tras unos bytes."""
    def read(self, _=-1):
        block = super().read(4)
        if self.tell() > 4 or not block:
            raise ConnectionResetError("cortada")
        return block


class ResumeTest(unittest.TestCase):
    def run_with(self, answer, body=b"0123456789"):
        self.ranges = []

        def opened(request, timeout):
            asked = request.get_header("Range")
            self.ranges.append(asked)
            return answer(int(asked[6:-1]) if asked else 0)
        with tempfile.TemporaryDirectory() as tmp, mock.patch("boxemu.download._opener.open", opened), \
                mock.patch("boxemu.download.PAUSE", 0):
            path = Path(tmp, "x")
            try:
                download.to_file("https://example.com/x", path, len(body), hashlib.sha256(body).hexdigest())
                return path.read_bytes()
            finally:
                self.left = path.exists()

    def test_resume(self):
        body = b"0123456789"
        self.assertEqual(self.run_with(lambda at: Cut(body[at:], status=206 if at else 200)), body)
        self.assertEqual(self.ranges, [None, "bytes=4-", "bytes=8-"])
        # también si se cierra sin error a medias
        self.assertEqual(self.run_with(lambda at: Answer(body[at:at + 6], status=206 if at else 200)), body)

    def test_gives_up(self):
        with self.assertRaises(download.Damaged):  # no sabe continuar
            self.run_with(lambda at: Cut(b"0123456789"))
        self.assertFalse(self.left)
        with self.assertRaises(ConnectionResetError):
            self.run_with(lambda at: Cut(b"0123" if not at else b"", status=206))
        self.assertEqual((len(self.ranges), self.left), (1 + download.RETRIES, False))

    def test_full_disk(self):
        with mock.patch("boxemu.download.open", create=True) as opened, self.assertRaisesRegex(OSError, "lleno"):
            opened.return_value.__enter__.return_value.write.side_effect = OSError("lleno")
            self.run_with(lambda at: Answer(b"0123456789"))
        self.assertEqual(self.ranges, [None])  # no es un corte: no se reintenta


if __name__ == "__main__":
    unittest.main()
