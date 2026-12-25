"""Imágenes de nube oficiales de Debian, Ubuntu y Fedora: qué hay y descargarlas. Sin Qt ni libvirt.

Dirección, tamaño y suma salen del índice que publica cada distribución. Solo se consulta cuando la persona lo pide.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Condition

from .backend import BackendError
from .download import Damaged, open_url, to_file
from .i18n import tr
from .importer import Cancelled, require_space

DEBIAN = "https://cloud.debian.org/images/cloud/"
UBUNTU = "https://cloud-images.ubuntu.com/releases/"
FEDORA = "https://fedoraproject.org/releases.json"
FEDORA_FILES = "https://download.fedoraproject.org/"
DEBIAN_RELEASES = ((13, "trixie"), (12, "bookworm"))
HOW_MANY = 2  # versiones de cada distribución


@dataclass(frozen=True)
class CloudImage:
    name: str
    url: str
    size: int
    digest: str
    algorithm: str
    osinfo: str

    @property
    def file(self) -> str:
        return self.url.rsplit("/", 1)[1]


def _read(url) -> bytes:
    with open_url(url) as answer:
        return answer.read(2**24)


def _published(name, folder, file, sums, algorithm, osinfo) -> CloudImage:
    """Con su suma en un archivo de la misma carpeta."""
    digest = re.search(rf"^([0-9a-f]+)\s+\*?{re.escape(file)}$", _read(folder + sums).decode(), re.M)[1]
    with open_url(folder + file, "HEAD") as answer:
        return CloudImage(name, folder + file, int(answer.headers["Content-Length"]), digest, algorithm, osinfo)


def _together(images) -> list[CloudImage]:
    with ThreadPoolExecutor(HOW_MANY) as pool:
        return list(pool.map(lambda image: _published(*image), images))


def _debian() -> list[CloudImage]:
    return _together((f"Debian {number}", f"{DEBIAN}{code}/latest/", f"debian-{number}-genericcloud-amd64.qcow2",
                      "SHA512SUMS", "sha512", f"http://debian.org/debian/{number}") for number, code in DEBIAN_RELEASES)


def _ubuntu() -> list[CloudImage]:
    """Solo las de soporte largo: las de abril de los años pares."""
    years = {int(y) for y in re.findall(r'href="(\d\d)\.04/"', _read(UBUNTU).decode()) if int(y) % 2 == 0}
    return _together((f"Ubuntu {y}.04", f"{UBUNTU}{y}.04/release/", f"ubuntu-{y}.04-server-cloudimg-amd64.img",
                      "SHA256SUMS", "sha256", f"http://ubuntu.com/ubuntu/{y}.04")
                     for y in sorted(years, reverse=True)[:HOW_MANY])


def _fedora() -> list[CloudImage]:
    found = []
    for r in json.loads(_read(FEDORA)):
        if (r["arch"], r["variant"], r["subvariant"]) == ("x86_64", "Cloud", "Cloud_Base") and r["version"].isdigit() \
                and r["link"].startswith(FEDORA_FILES) and re.search(r"-Generic-[\w.-]+\.qcow2$", r["link"]):
            found.append(CloudImage(f"Fedora {r['version']}", r["link"], int(r["size"]), r["sha256"], "sha256",
                                    f"http://fedoraproject.org/fedora/{r['version']}"))
    return sorted(found, key=lambda i: int(i.name.split()[1]), reverse=True)[:HOW_MANY]


def is_valid(image) -> bool:
    """Lo publicado tiene la forma esperada: el nombre no sale de la carpeta y la suma está completa."""
    return bool(re.fullmatch(r"[\w.-]+", image.file) and re.fullmatch("[0-9a-f]+", image.digest)
                and len(image.digest) == hashlib.new(image.algorithm).digest_size * 2)


def catalog() -> list[CloudImage]:
    """Lo que hay ahora. Si una distribución no contesta, las demás sí salen."""
    found, errors = [], []

    def ask(source):
        try:
            return [i for i in source() if is_valid(i)]
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError) as exc:
            errors.append(exc)
            return []
    with ThreadPoolExecutor(3) as pool:
        for images in pool.map(ask, (_debian, _ubuntu, _fedora)):
            found += images
    if not found:
        raise BackendError(tr("The list of images could not be read: {exc}", exc=errors[0] if errors else ""))
    return found


def same(path, image, cancelled=None) -> bool:
    if path.stat().st_size != image.size:
        return False
    found = hashlib.new(image.algorithm)
    with path.open("rb") as file:
        while block := file.read(2**22):
            if cancelled and cancelled():
                raise Cancelled
            found.update(block)
    return found.hexdigest() == image.digest


def place(image, folder, cancelled=None) -> tuple[Path, bool]:
    """Dónde va y si ya está ahí. Otra edición con el mismo nombre es de la persona: no se toca."""
    path = folder / image.file
    if not path.exists():
        return path, False
    if path.is_file() and same(path, image, cancelled):
        return path, True
    path = folder / f"{path.stem}-{image.digest[:8]}{path.suffix}"
    return path, path.is_file() and same(path, image, cancelled)


_busy, _changed = set(), Condition()


@contextmanager
def _alone(path, cancelled):
    """Si otra tarea ya descarga ese archivo, la espera: después lo encontrará listo."""
    with _changed:
        while path in _busy:
            _changed.wait(0.2)
            if cancelled and cancelled():
                raise Cancelled
        _busy.add(path)
    try:
        yield
    finally:
        with _changed:
            _busy.discard(path)
            _changed.notify_all()


@contextmanager
def fetching(image, path, cancelled=None):
    """Una descarga a la vez por archivo, y sus fallos con palabras."""
    try:
        with _alone(path, cancelled):
            yield
    except Damaged:
        raise BackendError(tr("The download of {name} is damaged and was deleted. Try again.", name=image.name)) from None
    except (OSError, http.client.HTTPException) as exc:
        raise BackendError(tr("{name} could not be downloaded: {exc}", name=image.name, exc=exc)) from None


def fetch(image: CloudImage, folder: Path, progress=None, cancelled=None) -> Path:
    """Deja la imagen en esa carpeta y devuelve su ruta. Si ya estaba y es la misma, no la vuelve a descargar."""
    with fetching(image, folder / image.file, cancelled):
        folder.mkdir(parents=True, exist_ok=True)
        path, ready = place(image, folder, cancelled)
        if ready:
            return path
        require_space(folder, image.size)
        part = path.with_name(f".{path.name}.part")
        to_file(image.url, part, image.size, image.digest, image.algorithm, progress, cancelled)
        return part.replace(path)
