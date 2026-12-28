"""Proyectos de Compose: sus archivos y las órdenes que los levantan. Sin Qt.

Lo que hay en marcha se sabe por las etiquetas de los contenedores; las órdenes las da el programa `docker compose`, para
que el resultado sea el mismo que en una terminal.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import threading
from collections import Counter
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .backend import BackendError
from .i18n import tr
from .importer import Cancelled

NAMES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
UP, STOP = ("up", "-d"), ("stop",)
REBUILD, DOWN = ("up", "-d", "--build"), ("down",)
TAIL = 12  # líneas de un error
STARTER = """services:
  web:
    image: nginx:alpine
    ports:
      - "127.0.0.1:8080:80"
    volumes:
      - web:/usr/share/nginx/html
    restart: unless-stopped

volumes:
  web:
"""


@dataclass(frozen=True)
class Project:
    uri: str
    name: str
    folder: str
    files: tuple[str, ...]
    env_files: tuple[str, ...] = ()

    def paths(self) -> list[Path]:
        return [Path(self.folder) / f for f in self.files]  # si f es absoluta, queda tal cual

    def problem(self) -> str:
        """Por qué solo se puede encender y apagar, o vacío."""
        if "+ssh:" in self.uri:
            return tr("Its files are on another computer, so it can only be started and stopped.")
        if not self.files:
            return tr("Its containers do not say which file they come from, so they can only be started and stopped.")
        lost = [str(p) for p in self.paths() if not p.is_file()]
        return tr("Its file is not on this computer: {path}. It can only be started and stopped.", path=", ".join(lost)) if lost else ""

    def env_path(self) -> Path:
        """El de las variables: el que se indicó al levantarlo o el que Compose busca solo."""
        return Path(self.folder) / (self.env_files[0] if self.env_files else ".env")

    def arguments(self, replaced: dict[Path, str] | None = None) -> list[str]:
        """replaced: {archivo: otro que se lee en su lugar}"""
        replaced, found = replaced or {}, ["-p", self.name, "--project-directory", self.folder]
        for path in self.paths():
            found += ["-f", replaced.get(path, str(path))]
        for path in [Path(self.folder) / f for f in self.env_files] or ([self.env_path()] if self.env_path() in replaced else []):
            found += ["--env-file", replaced.get(path, str(path))]
        return found


def clean_name(text: str) -> str:
    """El nombre que Compose daría a una carpeta."""
    return re.sub(r"^[^a-z0-9]+|[^a-z0-9_-]", "", text.lower())


def find_file(folder) -> Path | None:
    return next((p for p in (Path(folder) / n for n in NAMES) if p.is_file()), None)


def from_containers(vms) -> Project | None:
    """El proyecto de estos contenedores. Al levantarlo con más archivos, los que no cambiaron conservan la lista corta."""
    seen = [vm for vm in vms if vm.compose and vm.compose[1]]
    if not seen:
        return Project(vms[0].uri, vms[0].group, "", ()) if vms else None
    folder = Counter(vm.compose[0] for vm in seen).most_common(1)[0][0]
    data = max((vm.compose for vm in seen if vm.compose[0] == folder), key=lambda c: c[1].count(","))
    split = lambda text: tuple(p for p in text.split(",") if p)
    return Project(vms[0].uri, vms[0].group, folder, split(data[1]), split(data[2]))


class Projects:
    """Los que se bajaron o se crearon con BoxEmu: sin contenedores, nadie más sabe que existen."""

    def __init__(self, path: Path | None = None):
        self.path, self.known = path, {}
        try:
            for p in json.loads(path.read_text()) if path else []:
                project = Project(str(p["uri"]), str(p["name"]), str(p["folder"]), tuple(p["files"]), tuple(p["env_files"]))
                self.known[project.uri, project.name] = project
        except (OSError, ValueError, TypeError, KeyError):
            pass  # no existe o está dañado: solo se ven los que tienen contenedores

    def _save(self):
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps([asdict(p) for p in self.known.values()], ensure_ascii=False))
            temporary.replace(self.path)

    def keep(self, project: Project):
        if self.known.get((project.uri, project.name)) != project:
            self.known[project.uri, project.name] = project
            self._save()

    def change_address(self, old, new):
        self.known = {(p.uri, p.name): p for p in (replace(p, uri=new) if p.uri == old else p for p in self.known.values())}
        self._save()

    def forget(self, key):
        if self.known.pop(key, None):
            self._save()

    def of(self, key, vms) -> Project | None:
        return (from_containers(vms) if any(vm.compose for vm in vms) else None) or self.known.get(key) or from_containers(vms)


def _plain() -> dict:
    """Sin colores ni líneas que se reescriben. Una versión que no conozca estas variables las pasa por alto."""
    return {**os.environ, "COMPOSE_ANSI": "never", "COMPOSE_PROGRESS": "plain", "COMPOSE_MENU": "false", "BUILDKIT_PROGRESS": "plain"}


def check(engine: list[str]):
    """engine: orden del motor, como la da ContainerHost.cli()."""
    try:
        done = subprocess.run([*engine, "compose", "version", "--short"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        done = None
    if not done or done.returncode:
        raise BackendError(tr("Docker Compose is missing. Its package is usually called docker-compose-v2, docker-compose or "
                              "docker-compose-plugin."))


def run(engine: list[str], project: Project, *orders, progress=None, cancelled=None):
    """Da las órdenes una tras otra; se detiene en la primera que falle."""
    check(engine)
    if problem := project.problem():
        raise BackendError(problem)
    for order in orders:
        follow([*engine, "compose", *project.arguments(), *order], cancelled)


def follow(command, cancelled=None, on_line=None):
    """Ejecuta un programa largo. on_line recibe cada línea según sale. Si falla, el error son sus últimas líneas."""
    lines: list[str] = []
    try:
        # En su propia sesión: al cancelar se avisa a Compose y a los procesos que lanzó.
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   errors="replace", start_new_session=True, env=_plain())
    except OSError as exc:
        raise BackendError(str(exc)) from None

    def read():
        for line in process.stdout:
            lines.append(line.rstrip())
            if on_line:
                on_line(lines[-1])
            del lines[:-200]
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    stopped = False
    while True:
        try:
            process.wait(0.2)
            break
        except subprocess.TimeoutExpired:
            if cancelled and cancelled() and not stopped:
                stopped = True
                os.killpg(process.pid, signal.SIGINT)
    reader.join(5)
    process.stdout.close()
    if stopped:
        raise Cancelled
    if process.returncode:
        raise BackendError(why(lines))


def why(lines) -> str:
    """Lo útil de la salida de Compose cuando falla."""
    lines = [line for line in lines if line.strip() and not re.search(r'level=warning|^ ?(?:Container|Network|Volume|Image) \S+ +\w+$', line)]
    return "\n".join(lines[-TAIL:]) or tr("Compose failed without saying why.")


def update_orders(services=()) -> tuple:
    """Descarga lo nuevo antes de tocar nada; lo que se compila en el equipo no se descarga. Sin servicios, todos."""
    return ("pull", "--ignore-buildable", *services), (*UP, *services)


def logs(engine: list[str], project: Project, service="", lines=500) -> str:
    # Con el nombre basta: no hace falta que el archivo siga ahí.
    order = [*engine, "compose", "-p", project.name, "logs", "--no-color", "--timestamps", "--tail", str(lines)]
    try:
        done = subprocess.run(order + ([service] if service else []), capture_output=True, text=True, errors="replace", timeout=30,
                              cwd="/", env=_plain())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackendError(str(exc)) from None
    if done.returncode:
        raise BackendError(why(done.stderr.splitlines()))
    return _by_time(done.stdout)


def _by_time(text: str) -> str:
    """Compose da cada servicio por separado: se mezclan por la hora. «web-1  | 2026-…Z texto»"""
    found, last = [], ""
    for line in text.splitlines():
        parts = re.match(r"(\S+ +\| )(\d{4}-\d\d-\d\dT[\d:.]+Z) ?(.*)", line)
        last = parts[2] if parts else last
        found.append((last, f"{parts[1]}{parts[2][11:19]}  {parts[3]}" if parts else line))
    return "\n".join(line for _, line in sorted(found, key=lambda f: f[0]))


def validate(engine: list[str], project: Project, texts: dict[Path, str]) -> str:
    """Comprueba el contenido sin guardarlo. Devuelve las advertencias; si no vale, falla."""
    check(engine)
    with tempfile.TemporaryDirectory(prefix="boxemu-") as folder:  # solo lo lee esta persona
        replaced = {}
        for n, (path, text) in enumerate(texts.items()):
            replaced[path] = os.path.join(folder, f"{n}{path.suffix or '.env'}")
            Path(replaced[path]).write_text(text)
        try:
            done = subprocess.run([*engine, "compose", *project.arguments(replaced), "config", "--quiet"],
                                  capture_output=True, text=True, errors="replace", timeout=60, stdin=subprocess.DEVNULL, env=_plain())
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BackendError(str(exc)) from None
        said = done.stderr
        for path, other in replaced.items():
            said = said.replace(other, path.name)
    if done.returncode:
        raise BackendError(why(said.splitlines()))
    return "\n".join(m[1].replace('\\"', '"') for m in re.finditer(r'level=warning msg="((?:[^"\\]|\\.)*)"', said))


def belongs(project: Project, vm) -> bool:
    """Si salió de los mismos archivos: dos carpetas pueden usar el mismo nombre de proyecto."""
    made = from_containers([vm])
    return bool(made) and bool(made.files) and set(made.paths()) <= set(project.paths())  # los que no cambiaron tienen la lista corta


def mine(project: Project, vms) -> list[str]:
    return sorted({v.service for v in vms if v.service and belongs(project, v)})


def services(engine: list[str], project: Project) -> set[str] | None:
    """Los que describen sus archivos, también los opcionales. None si no se pudo saber."""
    try:
        done = subprocess.run([*engine, "compose", *project.arguments(), "--profile", "*", "config", "--services"],
                              capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, env=_plain())
    except (OSError, subprocess.TimeoutExpired):
        return None
    return set(done.stdout.split()) if done.returncode == 0 else None


def save(texts: dict[Path, str], before: dict[Path, str | None]):
    """Guarda lo que cambió, sin pisar lo que otro programa haya escrito mientras tanto."""
    changed = {p: t for p, t in texts.items() if t != (before.get(p) or "")}
    for path in changed:
        if read(path) != before.get(path):
            raise BackendError(tr("“{path}” was changed by another program while you were editing it. Copy your changes, close this "
                                  "window and open it again.", path=str(path)))
    for path, text in changed.items():
        try:
            if before.get(path) is None and path.name.startswith(".env"):
                path.touch(0o600)  # suele tener contraseñas
            path.write_text(text)  # en el mismo archivo: conserva dueño, permisos y enlaces
        except OSError as exc:
            raise BackendError(tr("“{path}” could not be saved: {exc}", path=str(path), exc=exc.strerror)) from None


def read(path: Path) -> str | None:
    """None si no existe."""
    try:
        return path.read_text()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise BackendError(tr("“{path}” could not be read: {exc}", path=str(path), exc=exc)) from None
