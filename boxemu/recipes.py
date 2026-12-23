"""Crear contenedores: datos del formulario, recetas por imagen y avisos. Sin Qt."""
from __future__ import annotations

import re
import secrets
import shlex
import socket
from dataclasses import dataclass, replace

KEEP_ALIVE = "sleep infinity"
RESTART = {"unless-stopped": "Siempre, salvo que lo detengas", "no": "Nunca",
           "on-failure": "Solo si falla", "always": "Siempre"}


@dataclass(frozen=True)
class Port:
    host: int
    inner: int
    proto: str = "tcp"
    local: bool = True  # solo accesible desde este equipo


@dataclass(frozen=True)
class Mount:
    source: str  # nombre de volumen o carpeta absoluta
    target: str
    read_only: bool = False


@dataclass(frozen=True)
class NewContainer:
    name: str
    image: str
    ports: tuple[Port, ...] = ()
    mounts: tuple[Mount, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    command: str = ""
    restart: str = "no"
    memory: int = 0  # MiB; 0 = sin límite
    start: bool = True

    def problem(self) -> str:
        """Motivo por el que no se puede crear, o vacío."""
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+", self.name):
            return "El nombre solo admite letras sin acento, números, puntos y guiones (mínimo dos)."
        if not re.fullmatch(r"[a-z0-9][\w.\-/:@]*", self.image):
            return "Escribe una imagen válida, por ejemplo «postgres:17»."
        if len({(p.host, p.proto) for p in self.ports}) < len(self.ports):
            return "Hay dos puertos iguales en este equipo."
        if len({m.target for m in self.mounts}) < len(self.mounts):
            return "Hay dos volúmenes en la misma ruta del contenedor."
        for m in self.mounts:
            if not m.target.startswith("/") or m.target == "/":
                return f"La ruta dentro del contenedor debe empezar con «/»: {m.target or '(vacía)'}"
            if not m.source.startswith("/") and not re.fullmatch(r"[a-zA-Z0-9][\w.-]+", m.source):
                return f"Ni nombre de volumen ni carpeta completa: {m.source or '(vacío)'}"
        for key, _ in self.env:
            if not key or "=" in key:
                return f"Nombre de variable no válido: {key or '(vacío)'}"
        try:
            shlex.split(self.command)
        except ValueError:
            return "La orden tiene comillas sin cerrar."
        return ""

    def to_api(self) -> dict:
        bindings: dict[str, list] = {}
        for p in self.ports:
            bindings.setdefault(f"{p.inner}/{p.proto}", []).append(
                {"HostIp": "127.0.0.1" if p.local else "", "HostPort": str(p.host)})
        host = {"PortBindings": bindings, "RestartPolicy": {"Name": self.restart},
                "Memory": self.memory * 2**20,
                "Mounts": [{"Type": "bind" if m.source.startswith("/") else "volume",
                            "Source": m.source, "Target": m.target, "ReadOnly": m.read_only}
                           for m in self.mounts]}
        body = {"Image": self.image, "Env": [f"{k}={v}" for k, v in self.env],
                "ExposedPorts": {k: {} for k in bindings}, "HostConfig": host}
        if self.command:
            body["Cmd"] = shlex.split(self.command)
        if self.command == KEEP_ALIVE:
            host["Init"] = True  # si no, «sleep» ignora la orden de terminar
        return body


@dataclass(frozen=True)
class Recipe:
    label: str
    tag: str = "latest"  # versión que se propone
    ports: tuple[int, ...] = ()
    data: tuple[str, ...] = ()
    secret: str = ""  # variable de contraseña obligatoria
    env: tuple[tuple[str, str], ...] = ()
    memory: int = 0
    database: bool = False
    keep_alive: bool = False
    note: str = ""


_BASE = Recipe("", keep_alive=True)
RECIPES = {
    "postgres": Recipe("PostgreSQL", "17", (5432,), ("/var/lib/postgresql/data",), "POSTGRES_PASSWORD",
                       memory=1024, database=True),
    "mariadb": Recipe("MariaDB", "11", (3306,), ("/var/lib/mysql",), "MARIADB_ROOT_PASSWORD",
                      memory=1024, database=True),
    "mysql": Recipe("MySQL", "8.4", (3306,), ("/var/lib/mysql",), "MYSQL_ROOT_PASSWORD",
                    memory=1024, database=True),
    "mongo": Recipe("MongoDB", "8", (27017,), ("/data/db",), "MONGO_INITDB_ROOT_PASSWORD",
                    (("MONGO_INITDB_ROOT_USERNAME", "admin"),), 1024, True),
    "redis": Recipe("Redis", "7-alpine", (6379,), ("/data",), memory=512, database=True,
                    note="Redis no pide contraseña: no lo abras a la red."),
    "nginx": Recipe("Nginx", "alpine", (80,), memory=256,
                    note="Para servir tus páginas, añade su carpeta en /usr/share/nginx/html."),
    "httpd": Recipe("Apache", "2.4", (80,), memory=256,
                    note="Para servir tus páginas, añade su carpeta en /usr/local/apache2/htdocs."),
    "nextcloud": Recipe("Nextcloud", "apache", (80,), ("/var/www/html",), memory=1024),
    "wordpress": Recipe("WordPress", "latest", (80,), ("/var/www/html",), memory=512,
                        note="Necesita además una base de datos MariaDB o MySQL."),
    "grafana/grafana": Recipe("Grafana", "latest", (3000,), ("/var/lib/grafana",), memory=512),
    "ubuntu": replace(_BASE, label="Ubuntu", tag="24.04"),
    "debian": replace(_BASE, label="Debian", tag="13"),
    "fedora": replace(_BASE, label="Fedora"),
    "alpine": replace(_BASE, label="Alpine", tag="3"),
}


def split_image(image: str) -> tuple[str, str]:
    """(nombre, etiqueta o resumen); vacía si no se indicó."""
    if "@" in image:
        name, _, digest = image.partition("@")
        return split_image(name)[0], digest
    name, colon, tag = image.rpartition(":")
    return (name, tag) if colon and "/" not in tag else (image, "")


def recipe_for(image: str) -> Recipe | None:
    """Solo imágenes oficiales: otras con nombre parecido pueden funcionar distinto."""
    name = split_image(image)[0].removeprefix("docker.io/").removeprefix("library/")
    recipe = RECIPES.get(name)
    if name == "postgres" and re.match(r"(1[89]|[2-9]\d)(\D|$)|latest|$", split_image(image)[1]):
        recipe = replace(recipe, data=("/var/lib/postgresql",))  # cambió en la versión 18
    return recipe


def port_free(port: int, proto="tcp") -> bool:
    kind = socket.SOCK_DGRAM if proto == "udp" else socket.SOCK_STREAM
    with socket.socket(socket.AF_INET, kind) as s:
        if proto == "tcp":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
        except PermissionError:
            return True  # los menores de 1024 los abre el servicio, no nosotros
        except OSError:
            return False
    return True


def suggest_port(inner: int, taken=(), free=port_free) -> int:
    port = inner if inner >= 1024 else 8000 + inner
    while port < 65535 and (port in taken or not free(port)):
        port += 1
    return port


def suggest_name(image: str, taken=()) -> str:
    base = re.sub(r"[^a-z0-9_.-]", "-", split_image(image)[0].rsplit("/", 1)[-1]) or "contenedor"
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    return name


def recommend(image: str, name: str, details: dict | None = None, taken_ports=(),
              free=port_free) -> tuple[NewContainer, list[str]]:
    """Propuesta y sus motivos. `details`: lo que declara la imagen, si ya está descargada."""
    config = (details or {}).get("Config") or {}
    recipe, why = recipe_for(image), []
    declared = []
    for spec in config.get("ExposedPorts") or {}:
        number, _, proto = spec.partition("/")
        if number.isdigit():
            declared.append((int(number), proto or "tcp"))
    ports, used = [], set(taken_ports)
    for inner, proto in ([(p, "tcp") for p in recipe.ports] if recipe else sorted(declared)):
        host = suggest_port(inner, used, free)
        used.add(host)
        ports.append(Port(host, inner, proto))
    if ports:
        moved = [p for p in ports if p.host != p.inner]
        why.append("Puertos: solo accesibles desde este equipo."
                   + (f" Se usa el {moved[0].host} porque el {moved[0].inner} "
                      + ("está ocupado." if moved[0].inner >= 1024 else "suele estar reservado.")
                      if moved else ""))
    targets = sorted(config.get("Volumes") or {}) or (list(recipe.data) if recipe else [])
    mounts = tuple(Mount(f"{name}-datos" + (f"-{i}" if i > 1 else ""), t) for i, t in enumerate(targets, 1))
    if mounts:
        why.append("Volumen: conserva los datos aunque elimines o actualices el contenedor.")
    env = ()
    if recipe and recipe.secret:
        env = (*recipe.env, (recipe.secret, secrets.token_urlsafe(12)))
        why.append(f"{recipe.secret}: la imagen la exige; se generó una al azar. Cópiala de Variables, abajo.")
    command = ""
    if recipe and recipe.keep_alive:
        command = KEEP_ALIVE
        why.append("Orden: sin algo que hacer se detendría al instante; así queda abierto para usar "
                   "la terminal.")
    memory = recipe.memory if recipe else 0
    if memory:
        why.append(f"Memoria: con un límite de {memory} MB no puede agotar la del equipo.")
    service = bool(ports)
    if service:
        why.append("Reinicio: vuelve solo tras un fallo o al encender el equipo.")
    if recipe and recipe.note:
        why.append(recipe.note)
    return NewContainer(name, image, tuple(ports), mounts, env, command,
                        "unless-stopped" if service else "no", memory), why


def warnings(spec: NewContainer, taken_ports=(), names=(), volumes=(), details: dict | None = None,
             free=port_free) -> list[str]:
    found, recipe = [], recipe_for(spec.image)
    if spec.name in names:
        found.append(f"Ya hay un contenedor llamado «{spec.name}».")
    for p in spec.ports:
        if p.host in taken_ports or not free(p.host, p.proto):
            found.append(f"El puerto {p.host} de este equipo ya está ocupado.")
        elif recipe and recipe.database and not p.local:
            found.append(f"El puerto {p.host} quedaría abierto a toda la red. Para una base de datos, "
                         "limítalo a este equipo.")
    data = set((((details or {}).get("Config") or {}).get("Volumes") or {})
               or (recipe.data if recipe else ()))
    if lost := sorted(data - {m.target for m in spec.mounts}):
        found.append(f"Sin volumen en {', '.join(lost)}, los datos se pierden al eliminar el contenedor.")
    for m in spec.mounts:
        if m.source in volumes:
            found.append(f"El volumen «{m.source}» ya existe: se usarán los datos que tiene.")
    if recipe and recipe.secret and not dict(spec.env).get(recipe.secret):
        found.append(f"Falta {recipe.secret}: el contenedor no arrancaría.")
    if spec.image and split_image(spec.image)[1] in ("", "latest"):
        found.append("Sin una versión fija, la imagen puede cambiar al actualizarla.")
    return found


def review(container) -> list[str]:
    """Mejoras para un contenedor existente, con lo que se ve en la lista."""
    recipe, found = recipe_for(container.image), []
    if not recipe:
        return found
    if recipe.data and not container.mounts:
        found.append("No tiene volumen: sus datos se pierden al eliminarlo.")
    if recipe.database:
        found += [f"El puerto {p.split(' ')[0]} acepta conexiones de toda la red. Si solo lo usas aquí, "
                  "conviene limitarlo a este equipo." for p in container.ports
                  if "→" in p and "solo este equipo" not in p]
    return found
