"""Crear contenedores: datos del formulario, recetas por imagen y avisos. Sin Qt."""
from __future__ import annotations

import re
import secrets
import shlex
import socket
from dataclasses import dataclass, replace
from pathlib import Path

from .i18n import tr, trc

NO_HEALTH = "none"  # sin comprobación, aunque la imagen traiga una
KEEP_ALIVE = "sleep infinity"
NVIDIA, DRI = "nvidia", "dri"
RESTART = {"unless-stopped": tr("Always, unless you stop it"), "no": tr("Never"),
           "on-failure": tr("Only if it fails"), "always": tr("Always")}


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
    cpus: float = 0  # 0 = sin límite
    network: str = ""  # vacía: la de costumbre
    user: str = ""
    hostname: str = ""
    health: str = ""  # orden que comprueba si funciona; vacía: la de la imagen
    gpu: str = ""  # NVIDIA | DRI
    # Lo que solo llega de un «docker run» pegado:
    devices: tuple[str, ...] = ()  # /dev/x[:/dev/y[:rwm]]
    caps: tuple[str, ...] = ()
    labels: tuple[tuple[str, str], ...] = ()
    hosts: tuple[str, ...] = ()  # nombre:IP
    entrypoint: str = ""
    workdir: str = ""
    shm: int = 0  # MiB
    privileged: bool = False
    init: bool = False
    tty: bool = False

    def problem(self) -> str:
        """Motivo por el que no se puede crear, o vacío."""
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+", self.name):
            return tr("The name only allows unaccented letters, numbers, dots and hyphens (at least two).")
        if not re.fullmatch(r"[a-z0-9][\w.\-/:@]*", self.image):
            return tr("Write a valid image, for example “postgres:17”.")
        if len({(p.host, p.proto) for p in self.ports}) < len(self.ports):
            return tr("There are two identical ports on this computer.")
        if len({m.target for m in self.mounts}) < len(self.mounts):
            return tr("There are two volumes on the same container path.")
        for m in self.mounts:
            if not m.target.startswith("/") or m.target == "/":
                return tr("The path inside the container must start with “/”: {value}", value=m.target or tr("(empty)"))
            if not m.source.startswith("/") and not re.fullmatch(r"[a-zA-Z0-9][\w.-]+", m.source):
                return tr("Neither a volume name nor a full folder path: {value}", value=m.source or trc("name",
                                                                                                         "(empty)"))
        for key, _ in self.env:
            if not key or "=" in key:
                return tr("Invalid variable name: {value}", value=key or trc("name", "(empty)"))
        try:
            shlex.split(self.command), shlex.split(self.entrypoint)
        except ValueError:
            return tr("The command has an unclosed quote.")
        if self.hostname and not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,61}[A-Za-z0-9])?", self.hostname):
            return tr("The computer name can only have unaccented letters, digits, dots and hyphens.")
        if self.network == "host" and self.ports:
            return tr("With the “host” network there are no ports to connect: the container uses those of this computer directly.")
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
        self._add_more(body, host)
        if self.command == KEEP_ALIVE:
            host["Init"] = True  # si no, «sleep» ignora la orden de terminar
        return body

    def _add_more(self, body, host):
        if self.cpus:
            host["NanoCpus"] = round(self.cpus * 1e9)
        if self.network:
            host["NetworkMode"] = self.network
        for key, value in (("User", self.user), ("Hostname", self.hostname), ("WorkingDir", self.workdir), ("Tty", self.tty),
                           ("OpenStdin", self.tty), ("Labels", dict(self.labels)), ("Entrypoint", shlex.split(self.entrypoint))):
            if value:
                body[key] = value
        if self.health:
            body["Healthcheck"] = health_body(self.health)
        devices = [d.split(":") for d in self.devices]
        if devices:
            host["Devices"] = [{"PathOnHost": d[0], "PathInContainer": d[1] if len(d) > 1 else d[0],
                                "CgroupPermissions": d[2] if len(d) > 2 else "rwm"} for d in devices]
        add_gpu(host, self.gpu)
        for key, value in (("CapAdd", list(self.caps)), ("ExtraHosts", list(self.hosts)), ("ShmSize", self.shm * 2**20),
                           ("Privileged", self.privileged), ("Init", self.init)):
            if value:
                host[key] = value


def health_body(command, old: dict | None = None) -> dict:
    """old: la comprobación anterior, para conservar sus plazos."""
    if command == NO_HEALTH:
        return {"Test": ["NONE"]}
    return {"Interval": 30 * 10**9, "Timeout": 10 * 10**9, "Retries": 3, **(old or {}), "Test": ["CMD-SHELL", command]}


def _card_groups() -> set[str]:
    return {str(p.stat().st_gid) for p in Path("/dev/dri").glob("render*")}


def add_gpu(host: dict, gpu):
    if gpu == DRI:  # el programa puede no ser root: necesita el grupo dueño de la tarjeta
        host["Devices"] = [*(host.get("Devices") or []),
                           {"PathOnHost": "/dev/dri", "PathInContainer": "/dev/dri", "CgroupPermissions": "rwm"}]
        host["GroupAdd"] = sorted({*(host.get("GroupAdd") or []), *_card_groups()})
    if gpu == NVIDIA:
        host["DeviceRequests"] = [*(host.get("DeviceRequests") or []), {"Driver": "", "Count": -1, "Capabilities": [["gpu"]]}]


def _is_gpu(request) -> bool:
    return any("gpu" in group for group in request.get("Capabilities") or [])


def read_gpu(host: dict) -> str:
    if any(_is_gpu(d) for d in host.get("DeviceRequests") or []):
        return NVIDIA
    return DRI if any(d.get("PathOnHost") == "/dev/dri" for d in host.get("Devices") or []) else ""


def remove_gpu(host: dict):
    if read_gpu(host) == DRI:
        host["GroupAdd"] = [g for g in host.get("GroupAdd") or [] if g not in _card_groups()]
    host["Devices"] = [d for d in host.get("Devices") or [] if d.get("PathOnHost") != "/dev/dri"]
    host["DeviceRequests"] = [d for d in host.get("DeviceRequests") or [] if not _is_gpu(d)]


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
                    note=tr("Redis does not ask for a password: do not open it to the network.")),
    "nginx": Recipe("Nginx", "alpine", (80,), memory=256,
                    note=tr("To serve your pages, add their folder at /usr/share/nginx/html.")),
    "httpd": Recipe("Apache", "2.4", (80,), memory=256,
                    note=tr("To serve your pages, add their folder at /usr/local/apache2/htdocs.")),
    "nextcloud": Recipe("Nextcloud", "apache", (80,), ("/var/www/html",), memory=1024),
    "wordpress": Recipe("WordPress", "latest", (80,), ("/var/www/html",), memory=512,
                        note=tr("It also needs a MariaDB or MySQL database.")),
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
    base = re.sub(r"[^a-z0-9_.-]", "-", split_image(image)[0].rsplit("/", 1)[-1]) or tr("container")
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
        text = tr("Ports: only reachable from this computer.")
        if moved:
            text += " " + (tr("{host} is used because {inner} is taken.", host=moved[0].host, inner=moved[0].inner)
                           if moved[0].inner >= 1024 else
                           tr("{host} is used because {inner} is usually reserved.", host=moved[0].host,
                              inner=moved[0].inner))
        why.append(text)
    targets = sorted(config.get("Volumes") or {}) or (list(recipe.data) if recipe else [])
    mounts = tuple(Mount(tr("{name}-data", name=name) + (f"-{i}" if i > 1 else ""), t) for i, t in enumerate(targets,
                                                                                                             1))
    if mounts:
        why.append(tr("Volume: keeps the data even if you delete or update the container."))
    env = ()
    if recipe and recipe.secret:
        env = (*recipe.env, (recipe.secret, secrets.token_urlsafe(12)))
        why.append(tr("{secret}: required by the image; a random one was generated. Copy it from Variables, below.",
                      secret=recipe.secret))
    command = ""
    if recipe and recipe.keep_alive:
        command = KEEP_ALIVE
        why.append(tr("Command: with nothing to do it would stop instantly; this keeps it open so you can use the "
                      "terminal."))
    memory = recipe.memory if recipe else 0
    if memory:
        why.append(tr("Memory: with a limit of {memory} MB it cannot use up the computer's.", memory=memory))
    service = bool(ports)
    if service:
        why.append(tr("Restart: it comes back on its own after a failure or when the computer starts."))
    if recipe and recipe.note:
        why.append(recipe.note)
    return NewContainer(name, image, tuple(ports), mounts, env, command,
                        "unless-stopped" if service else "no", memory), why


def warnings(spec: NewContainer, taken_ports=(), names=(), volumes=(), details: dict | None = None,
             free=port_free) -> list[str]:
    found, recipe = [], recipe_for(spec.image)
    if spec.name in names:
        found.append(tr("A container named “{name}” already exists.", name=spec.name))
    for p in spec.ports:
        if p.host in taken_ports or not free(p.host, p.proto):
            found.append(tr("Port {host} on this computer is already taken.", host=p.host))
        elif recipe and recipe.database and not p.local:
            found.append(tr("Port {host} would be open to the whole network. For a database, limit it to this "
                            "computer.", host=p.host))
    data = set((((details or {}).get("Config") or {}).get("Volumes") or {})
               or (recipe.data if recipe else ()))
    if lost := sorted(data - {m.target for m in spec.mounts}):
        found.append(tr("Without a volume at {names}, the data is lost when the container is deleted.",
                        names=", ".join(lost)))
    for m in spec.mounts:
        if m.source in volumes:
            found.append(tr("The volume “{source}” already exists: its current data will be used.", source=m.source))
    if recipe and recipe.secret and not dict(spec.env).get(recipe.secret):
        found.append(tr("{secret} is missing: the container would not start.", secret=recipe.secret))
    if spec.privileged:
        found.append(tr("It asks for full control of this computer (--privileged): only if you trust its image."))
    elif any(m.source in ("/", "/var/run/docker.sock", "/run/docker.sock") for m in spec.mounts):
        found.append(tr("It gives the container full control of this computer: only if you trust its image."))
    if spec.image and split_image(spec.image)[1] in ("", "latest"):
        found.append(tr("Without a fixed version, the image may change when you update it."))
    return found


def review(container) -> list[str]:
    """Mejoras para un contenedor existente, con lo que se ve en la lista."""
    recipe, found = recipe_for(container.image), []
    if not recipe:
        return found
    if recipe.data and not container.mounts:
        found.append(tr("It has no volume: its data is lost when you delete it."))
    if recipe.database:
        found += [tr("Port {port} accepts connections from the whole network. If you only use it here, limit it to "
                     "this computer.", port=p.split(" ")[0]) for p in container.ports
                  if "→" in p and tr("this computer only") not in p]
    return found
