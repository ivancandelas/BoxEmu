"""Configuración de un contenedor que ya existe: leerla, cambiarla al momento o prepararlo de nuevo. Sin Qt."""
from __future__ import annotations

import copy
import shlex
from dataclasses import dataclass, replace

from .i18n import tr
from .recipes import NO_HEALTH, Mount, NewContainer, Port, add_gpu, health_body, read_gpu, remove_gpu

MB = 2**20
LOCAL = ("127.0.0.1", "::1")
OLD_SUFFIX = "-anterior"
USUAL = ("default", "bridge", "podman")  # la red de costumbre, según el motor y su versión


@dataclass(frozen=True)
class Settings:
    name: str
    restart: str
    memory: int  # MiB; 0 = sin límite
    cpus: float  # 0 = sin límite
    ports: tuple[Port, ...]
    mounts: tuple[Mount, ...]
    env: tuple[tuple[str, str], ...]  # sin lo que ya trae la imagen
    image: str = ""
    command: str = ""  # vacía: la de la imagen
    network: str = ""  # vacía: la de costumbre
    user: str = ""  # vacíos, como en NewContainer: lo de la imagen, o automático
    hostname: str = ""
    health: str = ""
    gpu: str = ""

    def rebuilds(self, other) -> bool:
        """Docker solo permite cambiar esto creando el contenedor de nuevo."""
        return self._fixed() != other._fixed()

    def _fixed(self):
        return (set(self.ports), set(self.mounts), dict(self.env), self.image, self.command, self.network, self.user, self.hostname,
                self.health, self.gpu)

    def problem(self, old: Settings | None = None) -> str:
        """old: lo que tenía. Lo que ya estaba así funciona, aunque BoxEmu no lo dejaría elegir."""
        fixed = tuple(p for p in self.ports if p.host)  # 0: Docker elige el puerto y puede repetirse
        if len({k for k, _ in self.env}) < len(self.env):
            return tr("There are two variables with the same name.")
        if 0 < self.memory < 6:
            return tr("The minimum memory limit is 6 MB.")
        return NewContainer(self.name, self.image or "imagen", fixed, self.mounts, self.env, self.command,
                            network="" if old and (self.network, self.ports) == (old.network, old.ports) else self.network,
                            hostname="" if old and self.hostname == old.hostname else self.hostname).problem()


def _pairs(env):
    return [(k, v) for k, _, v in (e.partition("=") for e in env or [])]


def _target(bind: str) -> str:
    return bind.split(":")[1]


class Current:
    """Lo que respondió Docker sobre un contenedor, su imagen y el equipo."""

    def __init__(self, info: dict, image: dict | None, total_memory: int, processors: int, used_memory=0,
                 sharing=(), tag_id="", pod=""):
        self.info, self.config, self.host = info, info["Config"], info["HostConfig"]
        self.image, self.total, self.processors = image or {}, total_memory, processors
        self.used_memory, self.sharing, self.tag_id = used_memory, tuple(sharing), tag_id
        self.pod = pod
        labels = self.config.get("Labels") or {}
        self.project = labels.get("com.docker.compose.project", "")
        self.service = labels.get("com.docker.compose.service", "")
        self.folder = labels.get("com.docker.compose.project.working_dir", "")
        self.files = [f for f in labels.get("com.docker.compose.project.config_files", "").split(",") if f]
        self.swarm = "com.docker.swarm.service.id" in labels
        self.temporary = bool(self.host.get("AutoRemove"))
        self._ports = self._read_ports()
        self._image_env = dict(_pairs((self.image.get("Config") or {}).get("Env")))
        self.settings = Settings(
            info["Name"].lstrip("/"), (self.host.get("RestartPolicy") or {}).get("Name") or "no",
            self._memory(), self._cpus(), tuple(self._ports), self._mounts(),
            tuple((k, v) for k, v in _pairs(self.config.get("Env")) if self._image_env.get(k) != v and not self._from_podman(k, v)),
            self.config.get("Image", ""), self._command(), self._network(), self._own("User"), self._hostname(),
            self._health(), read_gpu(self.host))

    # --- Leer ---------------------------------------------------------------------------
    def _memory(self):
        limit = self.host.get("Memory") or 0
        return 0 if limit >= self.total else limit // MB

    def _cpus(self):
        limit = (self.host.get("NanoCpus") or 0) / 1e9
        if not limit and (self.host.get("CpuQuota") or 0) > 0:
            limit = self.host["CpuQuota"] / (self.host.get("CpuPeriod") or 100000)
        return 0 if limit >= self.processors else round(limit, 2)

    def _read_ports(self) -> dict[Port, list]:
        found = {}
        for inner, bindings in (self.host.get("PortBindings") or {}).items():
            number, _, proto = inner.partition("/")
            for b in bindings or []:
                text = b.get("HostPort") or "0"
                port = Port(int(text) if text.isdigit() else 0, int(number), proto or "tcp", b.get("HostIp") in LOCAL)
                found.setdefault(port, []).append(b)  # IPv4 e IPv6 pueden venir por separado
        return found

    def _command(self) -> str:
        mine = self.config.get("Cmd") or []
        return "" if mine == (self._from_image("Cmd") or []) else shlex.join(mine)

    def _from_podman(self, key, value) -> bool:
        """Podman enseña como elegidas las variables que pone él mismo; repetirlas las dejaría fijas."""
        return "container=podman" in (self.config.get("Env") or []) and (
            key == "container" or key == "HOSTNAME" and value == self.config.get("Hostname") or key == "HOME" and value in ("/", "/root"))

    def _own(self, key) -> str:
        mine = self.config.get(key) or ""
        return "" if mine == (self._from_image(key) or "") else mine

    def _endpoints(self) -> dict:
        return (self.info.get("NetworkSettings") or {}).get("Networks") or {}

    def networks(self) -> tuple[str, ...]:
        return tuple(self._endpoints())

    def _network(self) -> str:
        mode, nets = self.host.get("NetworkMode") or "default", self._endpoints()
        if mode in ("host", "none") or mode.startswith("container:"):
            return mode
        name = next((n for n, e in nets.items() if (e or {}).get("NetworkID") == mode), mode)
        if name in USUAL:
            name = next((n for n in USUAL if n in nets), name)
        if nets and name not in nets:  # se cambió de red después de crearlo
            name = next(iter(nets))
        return "" if name in USUAL else name

    def _hostname(self) -> str:
        name, mode = self.config.get("Hostname") or "", self.host.get("NetworkMode") or ""
        return "" if name == self.info["Id"][:12] or mode == "host" or mode.startswith("container:") else name

    def _health(self) -> str:
        mine = self.config.get("Healthcheck") or {}
        test = mine.get("Test") or []
        if not test or mine == (self._from_image("Healthcheck") or {}):
            return ""
        return NO_HEALTH if test[0] == "NONE" else test[1] if test[0] == "CMD-SHELL" and len(test) == 2 else shlex.join(test[1:])

    def _from_image(self, key):
        return (self.image.get("Config") or {}).get(key)

    def _mounts(self):
        return tuple(Mount((m.get("Name") if m["Type"] == "volume" else m.get("Source")) or "", m["Destination"],
                           not m.get("RW", True))
                     for m in self.info.get("Mounts") or [] if m.get("Type") in ("volume", "bind"))

    def fixed_reason(self) -> str:
        """Por qué no se pueden cambiar puertos, volúmenes y variables, o vacío si se puede."""
        if self.project:
            return (tr("It is managed by Docker Compose. Its ports, volumes and variables are changed in its file; "
                       "here they are only shown."))
        if self.pod:
            return tr("It belongs to a Podman pod: it cannot be recreated on its own.")
        if self.swarm:
            return tr("It is managed by Docker Swarm: its ports, volumes and variables are changed in the service.")
        if self.temporary:
            return tr("It is temporary: Docker deletes it when it stops, so it cannot be recreated with changes.")
        if not self.image:
            return tr("Its image is no longer on this computer: download it again to be able to change this.")
        if self.sharing:
            return tr("It shares its network with {names}, which would stop working if this one is recreated.",
                      names=", ".join(self.sharing))
        return ""

    # --- Cambiar al momento ------------------------------------------------------------------
    def update_body(self, new: Settings) -> dict:
        """Solo lo que cambió. Docker ignora un 0, así que «sin límite» es el total del equipo."""
        old, body = self.settings, {}
        if new.memory != old.memory:
            body["Memory"] = new.memory * MB or self.total
            body["MemorySwap"] = 2 * body["Memory"]
        if new.cpus != old.cpus:
            cpus = new.cpus or self.processors
            if (self.host.get("CpuQuota") or 0) > 0:
                period = self.host.get("CpuPeriod") or 100000
                body |= {"CpuPeriod": period, "CpuQuota": round(cpus * period)}
            else:
                body["NanoCpus"] = round(cpus * 1e9)
        if new.restart != old.restart:
            body["RestartPolicy"] = {"Name": new.restart}
        return body

    # --- Crear de nuevo --------------------------------------------------------------------------
    def rebuild_body(self, new: Settings, renew=False) -> tuple[dict, dict]:
        """renew: con lo que ahora tenga la misma etiqueta. Devuelve (petición para crear uno igual con los cambios, {red adicional: datos}).

        Se parte de todo lo que tenía, para no perder opciones que BoxEmu no muestra."""
        body, host = copy.deepcopy(self.config), copy.deepcopy(self.host)
        short = self.info["Id"][:12]
        mode = host.get("NetworkMode") or "default"
        moved = new.network != self.settings.network
        if moved:
            mode = host["NetworkMode"] = new.network or "default"
        shared = mode == "host" or mode.startswith("container:")
        if shared or body.get("Hostname") == short:
            body.pop("Hostname", None)
        body.pop("MacAddress", None)
        # La etiqueta pudo pasar a otra versión desde entonces: se usa exactamente la misma imagen.
        renew = renew or new.image != self.settings.image
        if renew:
            body["Image"] = new.image
            self._forget_image(body)
        elif self.tag_id != self.info["Image"]:
            body["Image"] = self.info["Image"]
        if new.command != self.settings.command:
            self._set_command(body, new.command)
        self._set_advanced(body, host, new)

        bindings: dict[str, list] = {}
        for p in new.ports:
            bindings.setdefault(f"{p.inner}/{p.proto}", []).extend(self._ports.get(p) or [
                {"HostIp": "127.0.0.1" if p.local else "", "HostPort": str(p.host or "")}])
        host["PortBindings"] = bindings
        if mode.startswith("container:"):
            body.pop("ExposedPorts", None)
        else:
            body["ExposedPorts"] = {**(body.get("ExposedPorts") or {}), **{k: {} for k in bindings}}

        same = {m.target for m in set(new.mounts) & set(self.settings.mounts)}
        host["Binds"] = [b for b in host.get("Binds") or [] if _target(b) in same]
        kept = [m for m in host.get("Mounts") or [] if m.get("Type") not in ("volume", "bind") or m["Target"] in same]
        done = {_target(b) for b in host["Binds"]} | {m["Target"] for m in kept}
        host["Mounts"] = kept + [
            {"Type": "bind" if m.source.startswith("/") else "volume", "Source": m.source, "Target": m.target,
             "ReadOnly": m.read_only} for m in new.mounts if m.target not in done]

        env = {**({} if renew else self._image_env), **dict(new.env)}
        body["Env"] = [f"{k}={v}" for k, v in env.items()]
        if new.memory != self.settings.memory:
            host["Memory"], host["MemorySwap"] = new.memory * MB, 0
        if new.cpus != self.settings.cpus:
            host |= {"CpuQuota": 0, "CpuPeriod": 0, "NanoCpus": round(new.cpus * 1e9)}
        if new.restart != self.settings.restart:
            host["RestartPolicy"] = {"Name": new.restart}
        host["Links"] = [f"{a.lstrip('/')}:{b.rpartition('/')[2]}" for a, _, b in
                         (link.partition(":") for link in host.get("Links") or [])] or None

        nets = {} if shared or mode == "none" else {
            name: {k: v for k, v in {
                "IPAMConfig": ep.get("IPAMConfig"), "Links": ep.get("Links"), "DriverOpts": ep.get("DriverOpts"),
                "Aliases": [a for a in ep.get("Aliases") or [] if a != short]}.items() if v}
            for name, ep in self._endpoints().items()}
        main = "bridge" if mode == "default" else mode
        if moved:
            for name in [self.settings.network] if self.settings.network else USUAL:
                nets.pop(name, None)
            if new.network and not shared and mode != "none":
                nets.setdefault(main, {})
        elif nets and main not in nets:  # se cambió de red después de crearlo
            main = host["NetworkMode"] = next(iter(nets))
        body["HostConfig"] = host
        if main in nets:
            body["NetworkingConfig"] = {"EndpointsConfig": {main: nets.pop(main)}}
        return body, nets

    def _forget_image(self, body):
        """Docker mezcla lo de la imagen con lo elegido: lo que venía de la anterior debe salir de la nueva."""
        if body.get("Entrypoint") == self._from_image("Entrypoint"):
            body.pop("Entrypoint", None)
            if body.get("Cmd") == self._from_image("Cmd"):
                body.pop("Cmd", None)
        for key in ("WorkingDir", "User", "Healthcheck", "StopSignal", "Shell", "OnBuild"):
            if body.get(key) == self._from_image(key):
                body.pop(key, None)
        for key in ("ExposedPorts", "Volumes", "Labels"):
            old = self._from_image(key) or {}
            body[key] = {k: v for k, v in (body.get(key) or {}).items() if k not in old or old[k] != v}

    def _set_advanced(self, body, host, new):
        """Solo lo que cambió. Sin el dato, Docker pone lo de la imagen."""
        old = self.settings
        for key, value, before in (("User", new.user, old.user), ("Hostname", new.hostname, old.hostname)):
            if value != before:
                body.pop(key, None)
                if value:
                    body[key] = value
        if new.health != old.health:
            before = body.pop("Healthcheck", None)
            if new.health:
                body["Healthcheck"] = health_body(new.health, before)
        if new.gpu != old.gpu:
            remove_gpu(host)
            add_gpu(host, new.gpu)

    def _set_command(self, body, command):
        if command:
            body["Cmd"] = shlex.split(command)
        elif body.get("Entrypoint") in (None, self._from_image("Entrypoint")):
            body.pop("Entrypoint", None)  # con uno puesto, Docker no usaría la orden de la imagen
            body.pop("Cmd", None)
        else:
            body["Cmd"] = self._from_image("Cmd")

    def old_name(self, names) -> str:
        base = name = self.settings.name + OLD_SUFFIX
        n = 2
        while name in names:
            name, n = f"{base}-{n}", n + 1
        return name


def changed(old: Settings, new: Settings) -> bool:
    return new.rebuilds(old) or replace(new, ports=(), mounts=(), env=(), command="") != replace(
        old, ports=(), mounts=(), env=(), command="")
