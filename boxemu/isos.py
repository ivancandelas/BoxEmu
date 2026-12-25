"""Catálogo de ISO de instalación oficiales: qué hay ahora y descargarlas comprobadas. Sin Qt ni libvirt.

Direcciones, tamaños y sumas salen de lo que publica cada proyecto. Solo se consulta cuando la persona lo pide.
"""
from __future__ import annotations

import http.client
import json
import re
import shutil
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import cloudimages
from .backend import BackendError
from .cloudimages import FEDORA, FEDORA_FILES, CloudImage, fetching, is_valid, place, same
from .download import open_url
from .i18n import tr
from .importer import require_space

DEBIAN = "https://cdimage.debian.org/debian-cd/current/amd64/iso-cd/"
UBUNTU = "https://releases.ubuntu.com/"
MINT = "https://mirrors.edge.kernel.org/linuxmint/stable/"
LEAP_VERSIONS = "https://get.opensuse.org/api/v0/distributions.json"
SUSE = "https://download.opensuse.org/"
ROCKY = "https://download.rockylinux.org/pub/rocky/"
ALMA = "https://repo.almalinux.org/almalinux/"
ARCH = "https://geo.mirror.pkgbuild.com/iso/latest/"
ALPINE = "https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/x86_64/"
FREEBSD = "https://download.freebsd.org/releases/ISO-IMAGES/"
OPENBSD = "https://cdn.openbsd.org/pub/OpenBSD/"
# FreeDOS solo la ofrece dentro de un ZIP y saca una versión cada varios años.
FREEDOS = "https://www.ibiblio.org/pub/micro/pc-stuff/freedos/files/distributions/1.4/"
HOW_MANY = 2  # versiones de cada una, si mantiene varias


@dataclass(frozen=True)
class Iso(CloudImage):
    system: str = ""  # Debian, Ubuntu…: agrupa la lista
    detail: str = ""
    os_id: str = "linux"
    auto: bool = False  # BoxEmu sabe instalarla sin preguntas
    inside: CloudImage | None = None  # la ISO, si se descarga dentro de un ZIP

    @property
    def result(self) -> CloudImage:
        return self.inside or self


def _read(url) -> str:
    """Un índice. Si otro servidor contesta por él, sus sumas no prueban nada."""
    with open_url(url) as answer:
        final = urlsplit(answer.geturl())
        if (final.scheme, final.netloc) != ("https", urlsplit(url).netloc):
            raise ValueError(answer.geturl())
        return answer.read(2**24).decode()


def _sums(url) -> dict[str, str]:
    """{archivo: suma}, en los dos formatos usuales."""
    text = _read(url)
    found = {name: digest for digest, name in re.findall(r"^([0-9a-f]{64,128})\s+\*?(\S+)\s*$", text, re.M)}
    return found | dict(re.findall(r"^SHA\d+ \((\S+)\) = ([0-9a-f]{64,128})\s*$", text, re.M))


def _numbers(text) -> tuple[int, ...]:
    return tuple(map(int, text.split(".")))


def _folders(url, pattern) -> list[str]:
    """Las carpetas de un índice que son versiones, la más nueva primero."""
    return sorted(set(re.findall(rf'href="({pattern})/"', _read(url))), key=_numbers, reverse=True)


def _newest(sums, pattern) -> str:
    """El archivo de la versión más nueva; el patrón captura la versión."""
    found = [(_numbers(m[1]), name) for name in sums if (m := re.fullmatch(pattern, name))]
    return max(found)[1]


def _iso(system, name, detail, folder, file, digest, osinfo, size=0, **extra) -> Iso:
    """osinfo: su identificador en osinfo-db, o el que tendría."""
    if not size:
        with open_url(folder + file, "HEAD") as answer:
            size = int(answer.headers["Content-Length"])
    return Iso(name, folder + file, size, digest, "sha512" if len(digest) == 128 else "sha256", osinfo,
               system=system, detail=detail, **extra)


def _together(work, items) -> list[Iso]:
    """work(elemento) -> lista de Iso, a la vez y en orden."""
    with ThreadPoolExecutor(4) as pool:
        return [iso for isos in pool.map(work, items) for iso in isos]


def _debian():
    sums = _sums(DEBIAN + "SHA512SUMS")
    file = _newest(sums, r"debian-([\d.]+)-amd64-netinst\.iso")
    version = file.split("-")[1]
    return [_iso("Debian", f"Debian {version}", tr("Network installer"), DEBIAN, file, sums[file],
                 f"http://debian.org/debian/{version.split('.')[0]}", auto=True)]


def _ubuntu():
    """Las dos últimas de soporte largo y, si es más nueva, la última."""
    versions = _folders(UBUNTU, r"\d\d\.\d\d")
    long = [v for v in versions if v.endswith(".04") and int(v[:2]) % 2 == 0][:HOW_MANY]

    def read(version):
        folder = f"{UBUNTU}{version}/"
        sums = _sums(folder + "SHA256SUMS")
        for kind, detail in (("desktop", tr("Desktop")), ("live-server", tr("Server"))):
            file = _newest(sums, rf"ubuntu-([\d.]+)-{kind}-amd64\.iso")
            yield _iso("Ubuntu", f"Ubuntu {version}{' LTS' if version in long else ''}", detail, folder, file, sums[file],
                       f"http://ubuntu.com/ubuntu/{version}", auto=True)
    return _together(lambda v: list(read(v)), ([versions[0]] if versions[0] not in long else []) + long)


def _desktop(name) -> str:
    desktop = tr("Desktop")
    return f"{desktop} ({name})"


def _fedora():
    kinds = {("Workstation", "Workstation", "Live"): (0, _desktop("GNOME"), False), ("KDE", "KDE", "Live"): (1, _desktop("KDE Plasma"), False),
             ("Everything", "Everything", "netinst"): (2, tr("Network installer"), True)}
    found = []
    for r in json.loads(_read(FEDORA)):
        file = r["link"].rsplit("/", 1)[-1]
        kind = next((v for (variant, sub, word), v in kinds.items()
                     if (r["variant"], r["subvariant"]) == (variant, sub) and f"-{word}-" in file), None)
        if kind and r["arch"] == "x86_64" and r["version"].isdigit() and file.endswith(".iso") \
                and r["link"].startswith(FEDORA_FILES):
            found.append((-int(r["version"]), kind[0], r, file, kind))
    newest = sorted({f[0] for f in found})[:HOW_MANY]
    return [_iso("Fedora", f"Fedora {r['version']}", detail, r["link"][:-len(file)], file, r["sha256"],
                 f"http://fedoraproject.org/fedora/{r['version']}", int(r["size"]), auto=auto)
            for version, _, r, file, (_, detail, auto) in sorted(found, key=lambda f: f[:2]) if version in newest]


def _mint():
    version = _folders(MINT, r"\d+(?:\.\d+)?")[0]
    folder = f"{MINT}{version}/"
    sums = _sums(folder + "sha256sum.txt")
    return [_iso("Linux Mint", f"Linux Mint {version}", _desktop(desktop), folder, file, sums[file],
                 f"http://linuxmint.com/linuxmint/{version}") for desktop, file in
            ((d, f"linuxmint-{version}-{d.lower()}-64bit.iso") for d in ("Cinnamon", "MATE", "Xfce")) if file in sums]


def _suse():
    leap = max((v["version"] for v in json.loads(_read(LEAP_VERSIONS))["Leap"] if v["state"] == "Stable"), key=_numbers)
    names = (f"openSUSE Leap {leap}", f"distribution/leap/{leap}/offline/", f"Leap-{leap}-{{}}-installer-x86_64.install.iso.sha512")
    rolling = ("openSUSE Tumbleweed", "tumbleweed/iso/", "openSUSE-Tumbleweed-{}-x86_64-Current.iso.sha256")

    def read(choice):
        (name, folder, file), kind, detail = choice
        # «Current» dice a qué edición apunta: esa no cambia de contenido
        real, digest = next(iter(_sums(SUSE + folder + file.format(kind)).items()))
        return [_iso("openSUSE", name, detail, SUSE + folder, real, digest, f"http://opensuse.org/opensuse/{name.split()[-1].lower()}")]
    return _together(read, ((names, "online", tr("Network installer")), (names, "offline", tr("Full installer")),
                            (rolling, "NET", tr("Network installer")), (rolling, "DVD", tr("Full installer"))))


def _rebuild(system, base, prefix, osinfo):
    """Rocky y Alma publican igual."""
    def read(major):
        folder = f"{base}{major}/isos/x86_64/"
        sums = _sums(folder + "CHECKSUM")
        for kind, detail in (("boot", tr("Network installer")), ("minimal", tr("Minimal, text only"))):
            file = _newest(sums, rf"{prefix}-([\d.]+)-x86_64-{kind}\.iso")
            yield _iso(system, f"{system} {file.split('-')[1]}", detail, folder, file, sums[file], osinfo + major)
    return _together(lambda m: list(read(m)), _folders(base, r"\d+")[:HOW_MANY])


def _rocky():
    return _rebuild("Rocky Linux", ROCKY, "Rocky", "http://rockylinux.org/rocky/")


def _alma():
    return _rebuild("AlmaLinux", ALMA, "AlmaLinux", "http://almalinux.org/almalinux/")


def _arch():
    sums = _sums(ARCH + "sha256sums.txt")
    file = _newest(sums, r"archlinux-([\d.]+)-x86_64\.iso")
    return [_iso("Arch Linux", "Arch Linux " + file.split("-")[1], tr("Installed by typing commands"), ARCH, file, sums[file],
                 "http://archlinux.org/archlinux/rolling")]


def _alpine():
    found = []
    text = _read(ALPINE + "latest-releases.yaml")
    for flavor, detail in (("virt", tr("Small, for virtual machines")), ("standard", tr("Standard"))):
        block = next(b for b in re.split(r"^-\s*$", text, flags=re.M) if f"flavor: alpine-{flavor}\n" in b)
        about = dict(re.findall(r"^  (file|version|size|sha256): (\S+)$", block, re.M))
        found.append(_iso("Alpine", f"Alpine {about['version']}", detail, ALPINE, about["file"], about["sha256"],
                          f"http://alpinelinux.org/alpinelinux/{about['version'].rsplit('.', 1)[0]}", int(about["size"])))
    return found


def _freebsd():
    """La última de cada serie."""
    series = {}
    for version in _folders(FREEBSD, r"\d+\.\d+"):
        series.setdefault(version.split(".")[0], version)
    found = []
    for version in list(series.values())[:HOW_MANY]:
        folder, file = f"{FREEBSD}{version}/", f"FreeBSD-{version}-RELEASE-amd64-disc1.iso"
        sums = _sums(f"{folder}CHECKSUM.SHA256-FreeBSD-{version}-RELEASE-amd64")
        found.append(_iso("FreeBSD", f"FreeBSD {version}", tr("Full installer"), folder, file, sums[file],
                          f"http://freebsd.org/freebsd/{version}", os_id="bsd", auto=True))
    return found


def _openbsd():
    version = _folders(OPENBSD, r"\d+\.\d")[0]
    folder, file = f"{OPENBSD}{version}/amd64/", f"install{version.replace('.', '')}.iso"
    return [_iso("OpenBSD", f"OpenBSD {version}", tr("Full installer"), folder, file, _sums(folder + "SHA256")[file],
                 f"http://openbsd.org/openbsd/{version}", os_id="bsd")]


def _freedos():
    disc = CloudImage("FreeDOS 1.4", FREEDOS + "FD14LIVE.iso", 316557312,
                      "c48a9dcf4b8e22f44e268a9879745f0bd88c061195ac584e6ef2deb0477f81fb", "sha256", "")
    return [_iso("FreeDOS", "FreeDOS 1.4", tr("Can be tried and installed"), FREEDOS, "FD14-LiveCD.zip",
                 "2020ff6bb681967fd6eff8f51ad2e5cd5ab4421165948cef4246e4f7fcaf6339", "http://freedos.org/freedos/1.4", 293950337, os_id="dos", inside=disc)]


SOURCES = {"Debian": _debian, "Ubuntu": _ubuntu, "Fedora": _fedora, "Linux Mint": _mint, "openSUSE": _suse,
           "Arch Linux": _arch, "Alpine": _alpine, "Rocky Linux": _rocky, "AlmaLinux": _alma, "FreeBSD": _freebsd,
           "OpenBSD": _openbsd, "FreeDOS": _freedos}


def catalog() -> tuple[list[Iso], list[str]]:
    """Lo que hay ahora y los sistemas cuya lista no se pudo leer: los demás sí salen."""
    def ask(source):
        try:
            return [i for i in source() if is_valid(i)]
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError, IndexError,
                StopIteration):
            return []
    with ThreadPoolExecutor(len(SOURCES)) as pool:
        found = dict(zip(SOURCES, pool.map(ask, SOURCES.values())))
    return [i for isos in found.values() for i in isos], [name for name, isos in found.items() if not isos]


def fetch(iso: Iso, folder: Path, progress=None, cancelled=None) -> Path:
    """Como `cloudimages.fetch`; si viene en un ZIP, deja solo la ISO."""
    if not iso.inside:
        return cloudimages.fetch(iso, folder, progress, cancelled)
    with fetching(iso, folder / iso.inside.file, cancelled):
        folder.mkdir(parents=True, exist_ok=True)
        path, ready = place(iso.inside, folder, cancelled)
        if ready:
            return path
        require_space(folder, iso.size + iso.inside.size)
        with tempfile.TemporaryDirectory(dir=folder, prefix=".boxemu-") as tmp:
            packed, disc = cloudimages.fetch(iso, Path(tmp), progress, cancelled), Path(tmp, "disc.iso")
            try:
                with zipfile.ZipFile(packed) as pack, pack.open(iso.inside.file) as source, disc.open("wb") as target:
                    shutil.copyfileobj(source, target, 2**20)
            except (zipfile.BadZipFile, KeyError) as exc:
                raise BackendError(tr("{name} could not be downloaded: {exc}", name=iso.name, exc=exc)) from None
            if not same(disc, iso.inside, cancelled):
                raise BackendError(tr("The download of {name} is damaged and was deleted. Try again.", name=iso.name))
            return disc.replace(path)
