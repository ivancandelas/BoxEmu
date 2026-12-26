"""Archivos de un contenedor encendido o de un volumen: verlos y copiarlos. Copias de seguridad de volúmenes. Sin Qt.

Docker solo da acceso a un volumen por medio de un contenedor: se crea uno mínimo, que se borra al terminar.
"""
from __future__ import annotations

import gzip
import json
import os
import re
import tarfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from .backend import RUNNING, BackendError
from .containers import HELPER, NotFound
from .i18n import tr
from .importer import Cancelled

BUSYBOX = "busybox:stable"
PLACE = "/boxemu"  # donde se conecta el volumen en el contenedor mínimo
LAST = 6 * 3600  # si BoxEmu se cierra de golpe, el contenedor mínimo termina solo
BLOCK = 2**20
# Sirve con las órdenes de GNU y con las de BusyBox. El nombre va al final porque puede llevar cualquier signo.
LISTING = ('cd -- "$1" || exit 1; for f in * .[!.]* ..?*; do if [ -e "$f" ] || [ -L "$f" ]; then '
           'LC_ALL=C stat -c "%F|%s|%Y|%n" -- "$f"; fi; done')


@dataclass(frozen=True)
class Entry:
    name: str
    kind: str  # dir | file | link | other
    size: int
    changed: int


def parse_listing(text: str) -> list[Entry]:
    found = []
    for line in text.splitlines():
        parts = line.split("|", 3)
        if len(parts) == 4 and parts[1].isdigit():
            kind = {"directory": "dir", "symbolic link": "link"}.get(parts[0], "file" if parts[0].startswith("regular") else "other")
            found.append(Entry(parts[3], kind, int(parts[1]), int(parts[2]) if parts[2].isdigit() else 0))
    return sorted(found, key=lambda e: (e.kind != "dir", e.name.lower()))


def free_name(folder: Path, name: str) -> str:
    """Sin pisar lo que ya hay: «datos», «datos (2)»…"""
    stem, dot, end = name.partition(".") if not name.startswith(".") else (name, "", "")
    n, now = 2, name
    while os.path.lexists(folder / now):
        now, n = f"{stem} ({n}){dot}{end}", n + 1
    return now


class _Counted:
    """Archivo que cuenta lo leído y se detiene si se cancela."""

    def __init__(self, source, progress=None, cancelled=None, total=0):
        self.source, self.progress, self.cancelled, self.total, self.done = source, progress, cancelled, total, 0

    def read(self, size=-1):
        if self.cancelled and self.cancelled():
            raise Cancelled
        data = self.source.read(BLOCK if size is None or size < 0 else size)
        self.done += len(data)
        if self.progress and self.total:
            self.progress(min(100, 100 * self.done / self.total))
        return data


class Files:
    """with Files(host, volume="datos") as files: …"""

    def __init__(self, host, container="", volume=""):
        self.host, self.container, self.volume, self._helper = host, container, volume, ""
        self.root = PLACE if volume else "/"

    def __enter__(self):
        if self.volume:
            self._helper = self.container = _helper(self.host, self.volume, ["sleep", str(LAST)])
            self.host._post(self.container, "start")
        elif self.host.get(self.container).state != RUNNING:
            raise BackendError(tr("Start the container to see its files."))
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self._helper:
            _drop(self.host, self._helper)
            self._helper = ""

    def real(self, path) -> str:
        """path: como se enseña; en un volumen, «/» es su contenido."""
        clean = PurePosixPath("/", *[p for p in PurePosixPath(path).parts if p not in ("/", "..")])
        return str(PurePosixPath(self.root, *clean.parts[1:]))

    def list(self, path) -> list[Entry]:
        try:
            return parse_listing(self.host.execute(self.container, ["sh", "-c", LISTING, "sh", self.real(path)]))
        except BackendError as exc:
            if re.search(r"executable file not found|no such file or directory.*sh", str(exc)):
                raise BackendError(tr("This image has no command interpreter, so its files cannot be listed.")) from None
            raise

    def download(self, path, folder, progress=None, cancelled=None) -> tuple[Path, list[str]]:
        """Copia un archivo o carpeta. Devuelve (dónde quedó, lo que no se pudo copiar)."""
        if not hasattr(tarfile, "data_filter"):
            raise BackendError(tr("Copying files needs a newer Python: 3.10.12, 3.11.4 or 3.12."))
        folder, skipped, name = Path(folder), [], ""
        with self.host._open("GET", f"/containers/{self.container}/archive", 600, path=self.real(path)) as answer:
            with tarfile.open(fileobj=_Counted(answer, None, cancelled), mode="r|") as tar:
                for member in tar:
                    first, _, rest = member.name.strip("/").partition("/")
                    name = name or free_name(folder, PurePosixPath(path).name or self.volume or first)
                    member.name = f"{name}/{rest}" if rest else name
                    if member.islnk():
                        member.linkname = "/".join([name, *member.linkname.strip("/").split("/")[1:]])
                    try:
                        # Descarta rutas y enlaces que salgan de la carpeta, dispositivos, dueños y permisos especiales.
                        tar.extract(member, folder, filter="data")
                    except tarfile.FilterError:
                        skipped.append(member.name)
        return folder / name, skipped

    def upload(self, paths, folder, progress=None, cancelled=None):
        """Copia archivos y carpetas de este equipo, a nombre del dueño de la carpeta de destino."""
        where = self.real(folder)
        owner = self.host.execute(self.container, ["stat", "-c", "%u %g", where]).split()
        send_tar(self.host, self.container, where, [Path(p) for p in paths], int(owner[0]), int(owner[1]), progress, cancelled)


def send_tar(host, container, where, paths, uid, gid, progress=None, cancelled=None):
    total = sum(f.stat().st_size for p in paths for f in (p.rglob("*") if p.is_dir() else [p]) if f.is_file() and not f.is_symlink())
    out, into = os.pipe()
    trouble: list[Exception] = []

    def mine(info):
        info.uid, info.gid, info.uname, info.gname = uid, gid, "", ""
        return info if info.isreg() or info.isdir() or info.issym() or info.islnk() else None  # ni zócalos ni dispositivos

    def write():
        try:
            with os.fdopen(into, "wb") as pipe, tarfile.open(fileobj=pipe, mode="w|") as tar:
                for path in paths:
                    tar.add(path, path.name, filter=mine)
        except Exception as exc:  # también si Docker cerró antes
            trouble.append(exc)
    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    try:
        with os.fdopen(out, "rb") as pipe:
            with host._open("PUT", f"/containers/{container}/archive", 600, _Counted(pipe, progress, cancelled, total),
                            {"Content-Type": "application/x-tar"}, path=where) as answer:
                answer.read()
    finally:
        writer.join(5)
    if trouble and not isinstance(trouble[0], BrokenPipeError):
        raise BackendError(str(trouble[0]))


# --- Volúmenes ------------------------------------------------------------------------------
def _helper(host, volume, command, read_only=False, shell=True) -> str:
    """Crea, sin encenderlo, un contenedor con el volumen conectado. shell: si va a tener que ejecutar algo."""
    image = BUSYBOX
    if not shell:  # nunca se enciende: sirve cualquier imagen que ya esté aquí
        local = json.loads(host._call("GET", "/images/json"))
        image = min(local, key=lambda i: i.get("Size", 0))["Id"] if local else BUSYBOX
    if host.image_details(image) is None:
        host.pull(image)
    body = {"Image": image, "Entrypoint": command, "Cmd": [], "Labels": {HELPER: volume}, "NetworkDisabled": True, "User": "0",
            "HostConfig": {"NetworkMode": "none", "AutoRemove": shell, "Init": shell, "Mounts": [
                {"Type": "volume", "Source": volume, "Target": PLACE, "ReadOnly": read_only}]}}
    return json.loads(host._call("POST", "/containers/create", 60, body, name=f"boxemu-{uuid.uuid4().hex[:10]}"))["Id"]


def _drop(host, container):
    try:
        host._call("DELETE", f"/containers/{container}", 60, force=1)
    except NotFound:
        pass


def backup(host, volume, path, progress=None, cancelled=None, size=0):
    """Guarda el volumen en un .tar.gz, con dueños y permisos. size: lo que ocupa, para el avance."""
    path = Path(path)
    if volume not in host.volumes():
        raise BackendError(tr("The volume “{name}” no longer exists.", name=volume))
    part, container = path.with_name(path.name + ".part"), _helper(host, volume, ["true"], True, False)
    try:
        with host._open("GET", f"/containers/{container}/archive", 600, path=PLACE) as answer:  # con la propia carpeta: también importa su dueño
            source = _Counted(answer, progress, cancelled, size)
            # Puede llevar datos privados: solo lo lee esta persona.
            with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as raw, \
                    gzip.GzipFile("", "wb", 6, raw) as out:
                while data := source.read(BLOCK):
                    out.write(data)
        check(part)
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)
        _drop(host, container)


def check(path) -> str:
    """Falla si no es una copia completa que se pueda restaurar. Devuelve dónde hay que abrirla."""
    try:
        with tarfile.open(path, "r|*") as tar:
            names = {member.name.strip("/").partition("/")[0] for member in tar}
        return "/" if names == {PLACE.strip("/")} else PLACE  # la hizo otro programa, sin la carpeta
    except (tarfile.TarError, EOFError, gzip.BadGzipFile, OSError) as exc:
        raise BackendError(tr("“{path}” is not a complete backup: {exc}", path=str(path), exc=exc)) from None


def restore(host, path, volume, progress=None, cancelled=None):
    """Crea un volumen nuevo con el contenido de la copia. Nunca escribe en uno que ya existe."""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+", volume):
        raise BackendError(tr("The name only allows unaccented letters, numbers, dots and hyphens (at least two)."))
    if volume in host.volumes():
        raise BackendError(tr("A volume named “{name}” already exists. Choose another name: BoxEmu does not overwrite it.", name=volume))
    where = check(path)
    host._call("POST", "/volumes/create", 60, {"Name": volume})
    container = ""
    try:
        container = _helper(host, volume, ["true"], False, False)
        with open(path, "rb") as source, host._open(
                "PUT", f"/containers/{container}/archive", 600, _Counted(source, progress, cancelled, os.path.getsize(path)),
                {"Content-Type": "application/x-tar"}, path=where) as answer:
            answer.read()
    except BaseException:
        if container:
            _drop(host, container)
            container = ""
        host._call("DELETE", f"/volumes/{quote(volume)}", 60)
        raise
    finally:
        if container:
            _drop(host, container)
