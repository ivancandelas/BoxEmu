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
from copy import copy
from dataclasses import dataclass, replace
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
    init = shell and host.scheme != "podman"
    if shell and not init:  # el de Podman es un paquete aparte que puede faltar; sin él, borrar el contenedor tardaría 10 segundos
        command = ["sh", "-c", 'trap "exit 0" TERM; "$@" & wait', "sh", *command]
    body = {"Image": image, "Entrypoint": command, "Cmd": [], "Labels": {HELPER: volume}, "NetworkDisabled": True, "User": "0",
            "HostConfig": {"NetworkMode": "none", "AutoRemove": shell, "Init": init, "Mounts": [
                {"Type": "volume", "Source": volume, "Target": PLACE, "ReadOnly": read_only}]}}
    return json.loads(host._call("POST", "/containers/create", 60, body, name=f"boxemu-{uuid.uuid4().hex[:10]}"))["Id"]


def _mounted(host, volume, read_only) -> str:
    """Contenedor para leer o llenar el volumen. En Podman, encendido: apagado se ven vacíos los que son una carpeta o están en la red,
    y lo que se escribe no llega al volumen."""
    if host.scheme != "podman":
        return _helper(host, volume, ["true"], read_only, False)
    container = _helper(host, volume, ["sleep", str(LAST)], read_only)
    try:
        host._post(container, "start")
    except BaseException:
        _drop(host, container)
        raise
    return container


def _drop(host, container):
    try:
        host._call("DELETE", f"/containers/{container}", 60, force=1)
    except NotFound:
        pass


PLAIN, FOLDER, NFS, CIFS = "plain", "folder", "nfs", "cifs"


@dataclass(frozen=True)
class NewVolume:
    name: str
    kind: str = PLAIN
    server: str = ""
    path: str = ""  # carpeta de este equipo, o la compartida
    user: str = ""
    password: str = ""

    def problem(self) -> str:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+", self.name):
            return tr("The name only allows unaccented letters, numbers, dots and hyphens (at least two).")
        if self.kind == FOLDER and not self.path.startswith("/"):
            return tr("Choose the folder.")
        if self.kind in (NFS, CIFS) and not (re.fullmatch(r"[\w.:-]+", self.server) and self.path.strip("/")):
            return tr("Write the server and the shared folder.")
        if "," in self.user + self.password:
            return tr("Docker does not allow commas in the user or the password.")
        return ""

    def body(self) -> dict:
        options = {FOLDER: {"type": "none", "o": "bind", "device": self.path},
                   NFS: {"type": "nfs", "o": f"addr={self.server},rw", "device": ":/" + self.path.lstrip("/")},
                   CIFS: {"type": "cifs", "device": f"//{self.server}/{self.path.strip('/')}",
                          "o": f"username={self.user},password={self.password}" if self.user else "guest"}}.get(self.kind)
        return {"Name": self.name, "Driver": "local"} | ({"DriverOpts": options} if options else {})


def create_volume(host, spec: NewVolume):
    """Docker no comprueba nada hasta que se usa: se abre una vez para saber ahora si la carpeta o el servidor responden."""
    if problem := spec.problem():
        raise BackendError(problem)
    if spec.name in host.volumes():
        raise BackendError(tr("There is already a volume with that name."))
    host._call("POST", "/volumes/create", 60, spec.body())
    if spec.kind == PLAIN:
        return
    container = ""
    try:
        container = _mounted(host, spec.name, True)
        with host._open("GET", f"/containers/{container}/archive", 120, path=PLACE):
            pass
    except BaseException:
        if container:
            _drop(host, container)
            container = ""
        host._call("DELETE", f"/volumes/{quote(spec.name)}", 60)
        raise
    finally:
        if container:
            _drop(host, container)


def _repack(source, out, root, prefix) -> tarfile.TarInfo | None:
    """Pasa un tar a otro cambiando la carpeta de la que cuelga todo; root None: la que venga primero. Devuelve esa carpeta."""
    top = None
    with tarfile.open(fileobj=source, mode="r|*") as old, tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as new:
        for member in old:
            if root is None:
                root = member.name.strip("/")

            def moved(name):
                name = name.strip("/")
                rest = name[len(root):] if root and (name == root or name.startswith(root + "/")) else name
                return "/".join(filter(None, (prefix, *(p for p in rest.split("/") if p != "."))))
            data = old.extractfile(member) if member.isreg() else None
            at_top = moved(member.name) == prefix
            member.name = moved(member.name) or "."
            if member.islnk():
                member.linkname = moved(member.linkname)
            member.pax_headers = {k: v for k, v in member.pax_headers.items() if k not in ("path", "linkpath", "size")}
            if at_top and member.isdir():
                top = copy(member)
            new.addfile(member, data)
    return top


def _pour(host, container, source, root):
    """Llena el volumen conectado en container con un tar, con dueños y permisos."""
    podman = host.scheme == "podman"
    out, into = os.pipe()
    trouble, top = [], []

    def pack():
        try:
            with os.fdopen(into, "wb") as end:
                top.append(_repack(source, end, root, "" if podman else PLACE.strip("/")))
        except BaseException as exc:  # noqa: BLE001 — se vuelve a lanzar en el hilo que espera
            trouble.append(exc)
    thread = threading.Thread(target=pack, daemon=True)
    thread.start()
    try:
        with os.fdopen(out, "rb") as end, host._open("PUT", f"/containers/{container}/archive", 600, _Counted(end), {
                "Content-Type": "application/x-tar"}, path=PLACE if podman else "/", **({"copyUIDGID": "true"} if podman else {})) as answer:
            answer.read()
    except Exception:
        thread.join(30)
        if trouble and not isinstance(trouble[0], BrokenPipeError):
            raise trouble[0] from None
        raise
    thread.join()
    if trouble:
        raise trouble[0]
    if podman and top[0]:  # la propia carpeta también tiene dueño
        host.execute(container, ["chown", f"{top[0].uid}:{top[0].gid}", PLACE])
        host.execute(container, ["chmod", f"{top[0].mode & 0o7777:o}", PLACE])


def _count(host, container) -> tuple[int, int]:
    """(cuántos archivos y carpetas, bytes)."""
    with host._open("GET", f"/containers/{container}/archive", 600, path=PLACE) as answer, tarfile.open(fileobj=answer, mode="r|") as tar:
        found = [m.size for m in tar]
    return len(found), sum(found)


def copy_volume(host, volume, target_host, name, keep=True, progress=None, cancelled=None, size=0):
    """Docker no deja renombrar un volumen: su contenido pasa a otro nuevo, con dueños y permisos. keep: conserva el original."""
    if problem := NewVolume(name).problem():
        raise BackendError(problem)
    if name in target_host.volumes():
        raise BackendError(tr("There is already a volume with that name."))
    users = next((m.used_by for m in host.media() if m.kind == "volume" and m.id == volume), None)
    if users is None:
        raise BackendError(tr("The volume “{name}” no longer exists.", name=volume))
    if users and not keep:
        raise BackendError(tr("It is used by {names}. Without them it would be lost: keep the original.", names=", ".join(users)))
    target_host._call("POST", "/volumes/create", 60, {"Name": name})
    ours = theirs = ""
    try:
        ours = _mounted(host, volume, True)
        theirs = _mounted(target_host, name, False)
        with host._open("GET", f"/containers/{ours}/archive", 600, path=PLACE) as source:
            _pour(target_host, theirs, _Counted(source, progress, cancelled, size), None)
        if _count(host, ours) != _count(target_host, theirs):  # nunca se borra el original sin comprobarlo
            raise BackendError(tr("The copy came out incomplete, so it was deleted. The original was not touched."))
    except BaseException:
        if theirs:
            _drop(target_host, theirs)
            theirs = ""
        target_host._call("DELETE", f"/volumes/{quote(name)}", 60)
        raise
    finally:
        for where, container in ((host, ours), (target_host, theirs)):
            if container:
                _drop(where, container)
    if not keep:
        host._call("DELETE", f"/volumes/{quote(volume)}", 60)


def outside(host, volume) -> str:
    """Dónde están de verdad los archivos si no los guarda el motor: una carpeta o un servidor. Vacío si es normal."""
    return (json.loads(host._call("GET", f"/volumes/{quote(volume)}")).get("Options") or {}).get("device", "")


def _users(host, volume) -> list[str]:
    """Identificadores de los contenedores que lo usan."""
    return [c["Id"] for c in json.loads(host._call("GET", "/containers/json", all=1))
            if any(m.get("Type") == "volume" and m.get("Name") == volume for m in c.get("Mounts") or []) and HELPER not in (c.get("Labels") or {})]


def empty(host, volume):
    """Borra todo lo que contiene. Con algo escribiendo en él, quedaría a medias."""
    if volume not in host.volumes():
        raise BackendError(tr("The volume “{name}” no longer exists.", name=volume))
    if running := [host.get(c).name for c in _users(host, volume) if host.get(c).active]:
        raise BackendError(tr("It is used by {names}. Shut them down first.", names=", ".join(running)))
    container = _helper(host, volume, ["sleep", str(LAST)])
    try:
        host._post(container, "start")
        host.execute(container, ["find", PLACE, "-mindepth", "1", "-xdev", "-delete"], 600)
        if left := host.execute(container, ["find", PLACE, "-mindepth", "1", "-maxdepth", "1"], 60).strip():
            raise BackendError(tr("Some files could not be deleted: {names}", names=", ".join(PurePosixPath(p).name for p in left.splitlines()[:6])))
    finally:
        _drop(host, container)


def switch_volume(host, volume, name, progress=None, cancelled=None, size=0) -> tuple[list, str]:
    """Copia el volumen y pone la copia a sus contenedores, que se detienen mientras tanto. El original se conserva.

    Devuelve ([(contenedor nuevo, el anterior)], problemas).
    """
    ready, failed = [], []
    for container in _users(host, volume):
        now = host.configuration(container)
        reason = now.fixed_reason()
        failed.append(f"{now.settings.name}: {reason}") if reason else ready.append((container, now.settings.name, host.get(container).active))
    if not ready:
        raise BackendError("\n\n".join(failed) or tr("No container uses it."))
    waiting = [c for c, _, on in ready if on]
    try:
        for container in waiting:
            host._post(container, "stop")
        copy_volume(host, volume, host, name, True, progress, cancelled, size)
    except BaseException:
        for container in waiting:
            host._start_again(container)
        raise
    done = []
    for container, title, on in ready:
        fresh = container
        try:
            settings = host.configuration(container).settings
            fresh, old = host.reconfigure(container, replace(settings, mounts=tuple(
                replace(m, source=name) if m.source == volume else m for m in settings.mounts)))
            if on:
                try:
                    host._start_again(fresh)
                    host._settle(fresh)
                except BackendError:
                    host._call("DELETE", f"/containers/{fresh}", 60, force=1)
                    host._post(old, "rename", name=title)
                    fresh = container
                    raise
            done.append((fresh, old))
        except BackendError as exc:
            failed.append(f"{title}: {exc}")
            if on:
                host._start_again(container)
    return done, "\n\n".join(failed)


# --- Imágenes en un archivo ------------------------------------------------------------------
def save_image(host, image, path, progress=None, cancelled=None, size=0):
    """Como `docker save`: se puede cargar en otro equipo."""
    path = Path(path)
    part = path.with_name(path.name + ".part")
    try:
        with host._open("GET", f"/images/{quote(image)}/get", 600) as answer, open(part, "wb") as out:
            source = _Counted(answer, progress, cancelled, size)
            while data := source.read(BLOCK):
                out.write(data)
        with tarfile.open(part) as tar:  # si se cortó a la mitad, falla aquí
            if not {"manifest.json", "index.json"} & set(tar.getnames()):
                raise tarfile.TarError("manifest.json")
        part.replace(path)
    except (tarfile.TarError, EOFError) as exc:
        raise BackendError(tr("“{path}” is not a complete backup: {exc}", path=str(path), exc=exc)) from None
    finally:
        part.unlink(missing_ok=True)


def load_image(host, path, progress=None, cancelled=None) -> str:
    """Como `docker load`. Devuelve los nombres que trae."""
    names = []
    with open(path, "rb") as source, host._open("POST", "/images/load", 600, _Counted(source, progress, cancelled, os.path.getsize(path)),
                                                {"Content-Type": "application/x-tar"}) as answer:
        for line in answer.read().splitlines():
            event = json.loads(line) if line.strip() else {}
            if event.get("error"):
                raise BackendError(event["error"])
            names += re.findall(r"Loaded image(?: ID)?: (\S+)", event.get("stream") or "")
    return ", ".join(names)


def backup(host, volume, path, progress=None, cancelled=None, size=0):
    """Guarda el volumen en un .tar.gz, con dueños y permisos. size: lo que ocupa, para el avance."""
    path = Path(path)
    if volume not in host.volumes():
        raise BackendError(tr("The volume “{name}” no longer exists.", name=volume))
    part, container = path.with_name(path.name + ".part"), _mounted(host, volume, True)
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
        container = _mounted(host, volume, False)
        with open(path, "rb") as source:
            _pour(host, container, _Counted(source, progress, cancelled, os.path.getsize(path)), PLACE.strip("/") if where == "/" else "")
    except BaseException:
        if container:
            _drop(host, container)
            container = ""
        host._call("DELETE", f"/volumes/{quote(volume)}", 60)
        raise
    finally:
        if container:
            _drop(host, container)
