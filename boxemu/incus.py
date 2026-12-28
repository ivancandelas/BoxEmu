"""Contenedores LXC de Incus por su API local, sin Qt ni dependencias.

`IncusHost` ofrece los mismos métodos que `backend.Host` y `ContainerHost`. A diferencia de los de Docker, cada
contenedor es un sistema completo: arranca sus servicios, se actualiza y conserva lo que se guarda dentro.
"""
from __future__ import annotations

import http.client
import json
import os
import platform
import re
import shutil
import time
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from .backend import CRASHED, OFF, PAUSED, RUNNING, STOPPING, BackendError
from .containers import NotFound, _UnixConnection, plain_text
from .download import open_url
from .i18n import tr, trc
from .importer import Cancelled
from .recipes import Mount, Port
from .usage import Counters

INCUS = "incus:///system"
FOLDER = "/var/lib/incus"
IMAGES = "https://images.linuxcontainers.org"
ARCH = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), platform.machine())
STATES = {"Running": RUNNING, "Frozen": PAUSED, "Error": CRASHED, "Stopping": STOPPING, "Aborting": STOPPING,
          "Starting": RUNNING, "Freezing": RUNNING, "Thawed": RUNNING}
MB = 2**20
# Hasta reiniciar el equipo: BoxEmu no cambia el cortafuegos por su cuenta.
OPEN_FIREWALL = ("sudo iptables -I DOCKER-USER -i incusbr0 -j ACCEPT; sudo iptables -I DOCKER-USER -o incusbr0 "
                 "-m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT")
NAMES = {"Almalinux": "AlmaLinux", "Alt": "ALT Linux", "Amazonlinux": "Amazon Linux", "Archlinux": "Arch Linux", "Busybox": "BusyBox",
         "Cachyos": "CachyOS", "Centos": "CentOS", "Mint": "Linux Mint", "Nixos": "NixOS", "Openeuler": "openEuler",
         "Opensuse": "openSUSE", "Openwrt": "OpenWrt", "Oracle": "Oracle Linux", "Rockylinux": "Rocky Linux", "Voidlinux": "Void Linux"}
OURS = "boxemu-"  # dispositivos que administra BoxEmu
NAME = re.compile(r"[A-Za-z](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
UNITS = {"": 1, "B": 1, "kB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30,
         "TiB": 2**40}


def socket_path() -> str:
    """El de administración si se puede usar; si no, el de cada usuario, con menos permisos."""
    main, own = (os.path.join(os.environ.get("INCUS_DIR", FOLDER), name) for name in ("unix.socket", "unix.socket.user"))
    return own if not os.access(main, os.W_OK) and os.access(own, os.W_OK) else main


def installed() -> bool:
    return hasattr(os, "getuid") and bool(shutil.which("incus")) or os.path.exists(FOLDER)


def available() -> bool:
    return os.access(socket_path(), os.R_OK | os.W_OK)


@dataclass(frozen=True)
class Image:
    name: str  # Debian 13 (trixie)
    alias: str  # debian/13
    system: str
    detail: str
    size: int


@dataclass(frozen=True)
class Settings:
    """Lo que se elige al crear y se puede cambiar después."""
    name: str
    cpus: int = 0  # 0 = sin límite
    memory: int = 0  # MiB; 0 = sin límite
    autostart: bool = False
    nesting: bool = False  # permite usar Docker dentro
    ports: tuple[Port, ...] = ()
    mounts: tuple[Mount, ...] = ()

    def problem(self) -> str:
        if not NAME.fullmatch(self.name):
            return tr("The name can only have letters without accents, digits and hyphens, and starts with a letter (63 at most).")
        for m in self.mounts:
            if not os.path.isdir(m.source) or not m.source.startswith("/"):
                return tr("The folder “{path}” does not exist.", path=m.source)
            if not m.target.startswith("/") or m.target.rstrip("/") == "":
                return tr("Type where “{path}” will appear in the container, for example /mnt/files.", path=m.source)
        targets, ports = [m.target.rstrip("/") for m in self.mounts], [(p.host, p.proto) for p in self.ports]
        if len(set(targets)) < len(targets):
            return tr("Two folders use the same path in the container.")
        if len(set(ports)) < len(ports):
            return tr("The same port of this computer is used twice.")
        return ""

    def config(self) -> dict[str, str]:
        """Vacío = quitar ese ajuste."""
        return {"limits.cpu": str(self.cpus or ""), "limits.memory": f"{self.memory}MiB" if self.memory else "",
                "boot.autostart": "true" if self.autostart else "", "security.nesting": "true" if self.nesting else ""}

    def devices(self) -> dict[str, dict]:
        found = {f"{OURS}{p.proto}-{p.host}": {
            "type": "proxy", "listen": f"{p.proto}:{'127.0.0.1' if p.local else '0.0.0.0'}:{p.host}",
            "connect": f"{p.proto}:127.0.0.1:{p.inner}"} for p in self.ports}
        for n, m in enumerate(self.mounts):
            found[f"{OURS}folder-{n}"] = {"type": "disk", "source": m.source, "path": m.target, "shift": "true",
                                          **({"readonly": "true"} if m.read_only else {})}
        return found


def _bytes(text) -> int:
    """«512MiB» → bytes; un porcentaje u otra cosa, 0."""
    found = re.fullmatch(r"(\d+)\s*([A-Za-z]*)", text or "")
    return int(found[1]) * UNITS.get(found[2], 0) if found else 0


def parse_settings(data: dict) -> Settings:
    """De la configuración propia del contenedor. Lo que pusieron otros programas no se toca ni se muestra."""
    config, ports, mounts = data.get("config") or {}, [], []
    for name, d in sorted((data.get("devices") or {}).items()):
        if not name.startswith(OURS):
            continue
        if d.get("type") == "proxy":
            proto, where, port = d["listen"].split(":")
            ports.append(Port(int(port), int(d["connect"].rsplit(":", 1)[1]), proto, where == "127.0.0.1"))
        elif d.get("type") == "disk":
            mounts.append(Mount(d["source"], d["path"], d.get("readonly") == "true"))
    cpus = config.get("limits.cpu", "")
    return Settings(data["name"], int(cpus) if cpus.isdigit() else 0, _bytes(config.get("limits.memory")) // MB,
                    config.get("boot.autostart") == "true", config.get("security.nesting") == "true", tuple(ports), tuple(mounts))


@dataclass(frozen=True)
class SystemContainer:
    uuid: str
    name: str
    state: str
    text: str
    image: str
    ports: tuple[str, ...]
    networks: tuple[tuple[str, str], ...]
    mounts: tuple[tuple[str, str], ...]
    uri: str = INCUS
    group: str = ""
    service: str = ""

    is_container, is_qemu, has_forwards, kind = True, False, False, "incus"
    can = frozenset(("settings", "start", "show", "pause", "reset", "shutdown", "poweroff", "delete"))
    snapshots = 0

    @property
    def key(self):
        return self.uri, self.uuid

    @property
    def active(self):
        return self.state != OFF


def parse_container(data: dict) -> SystemContainer:
    config, devices = data.get("config") or {}, data.get("expanded_devices") or data.get("devices") or {}
    state = STATES.get(data.get("status", ""), OFF)
    ports, mounts, networks = [], [], []
    for d in devices.values():
        if d.get("type") == "proxy" and d.get("bind", "host") == "host":
            listen, inner = d.get("listen", "").split(":"), d.get("connect", "").rsplit(":", 1)
            if len(listen) == 3 and len(inner) == 2:
                ports.append(f"{listen[2]} → {inner[1]}/{listen[0]}"
                             + (tr(" (this computer only)") if listen[1] == "127.0.0.1" else ""))
        elif d.get("type") == "disk" and d.get("path") != "/":
            mounts.append((d.get("path", ""), d.get("source", "")))
    for name, net in ((data.get("state") or {}).get("network") or {}).items():
        if net.get("type") == "loopback" or name == "lo":
            continue
        ip = next((a["address"] for a in net.get("addresses") or [] if a["family"] == "inet" and a["scope"] == "global"), "")
        networks.append((name, ip))
    texts = {RUNNING: trc("container", "Running"), PAUSED: tr("Paused"), CRASHED: tr("Broken")}
    return SystemContainer(
        config.get("volatile.uuid") or data["name"], data["name"], state, texts.get(state, tr("Stopped")),
        config.get("image.description") or " ".join(filter(None, (config.get("image.os"), config.get("image.release")))),
        tuple(sorted(ports)), tuple(sorted(networks)), tuple(sorted(mounts)))


def catalog() -> list[Image]:
    """Las imágenes de contenedor del proyecto Linux Containers para este equipo. La comprueba y descarga Incus."""
    try:
        with open_url(f"{IMAGES}/streams/v1/images.json") as answer:
            products = json.loads(answer.read(2**25))["products"].values()
        return sorted(filter(None, map(_image, products)), key=lambda i: (i.system.lower(), [-n for n in _numbers(i.name)], i.name))
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise BackendError(tr("The list of images could not be read: {exc}", exc=exc)) from None


def _numbers(text) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", text)] or [0]


def _image(product) -> Image | None:
    """None si no es para este equipo, es solo de máquina virtual o espera datos que BoxEmu no da (cloud-init)."""
    if product["arch"] != ARCH or "cloud" in product["variant"] or not product["versions"]:
        return None
    items = product["versions"][max(product["versions"])]["items"]
    root = next((items[k] for k in ("root.squashfs", "root.tar.xz") if k in items), None)
    if not root or "incus.tar.xz" not in items:
        return None
    aliases = product["aliases"].split(",")
    release, variant = product.get("release_title") or product["release"], product["variant"]
    number = next((a.split("/")[1] for a in aliases if a.count("/") and re.match(r"\d", a.split("/")[1])), "")
    system = NAMES.get(product["os"], product["os"])
    version = "" if release == "current" else f" {number} ({release})" if number and release != number else f" {number or release}"
    return Image(system + version, aliases[0], system, "" if variant == "default" else variant, root["size"])


def percent(operation: dict) -> float | None:
    """«rootfs: 45% (12.3MB/s)» → 45"""
    for key, value in (operation.get("metadata") or {}).items():
        if key.endswith("_progress") and (found := re.search(r"(\d+)%", str(value))):
            return float(found[1])
    return None


class IncusHost:
    can_create = can_import = session = can_network = False
    local = True
    limits = cpus = None
    scheme = "incus"

    def __init__(self, uri: str = INCUS):
        self.uri, self.path = uri, socket_path()
        # Con el socket de usuario, cada persona tiene su propio proyecto.
        self.project = f"user-{os.getuid()}" if self.path.endswith(".user") else "default"

    # --- API --------------------------------------------------------------------------
    def _request(self, method, path, body=None, patience=30, **query) -> bytes:
        conn = _UnixConnection(self.path, patience)
        try:
            conn.request(method, f"{path}?{urlencode({'project': self.project, **query})}",
                         None if body is None else json.dumps(body), {"Content-Type": "application/json"})
            answer = conn.getresponse()
            data = answer.read()
        except PermissionError:
            raise BackendError(tr("No permission to use {engine}. See Help → Check computer.", engine="Incus")) from None
        except (FileNotFoundError, ConnectionRefusedError):
            raise BackendError(tr("{engine} is not running.", engine="Incus")) from None
        except TimeoutError:
            raise BackendError(tr("{engine} is taking too long to respond.", engine="Incus")) from None
        finally:
            conn.close()
        if answer.status >= 400:
            try:
                message = json.loads(data)["error"]
            except (ValueError, KeyError, TypeError):
                message = data.decode(errors="replace")[:300]
            raise (NotFound if answer.status == 404 else BackendError)(message or tr("Error {status}", status=answer.status))
        return data

    def _get(self, path, **query):
        return json.loads(self._request("GET", f"/1.0{path}", **query))["metadata"]

    def _do(self, method, path, body=None, progress=None, cancelled=None, timeout=300):
        """Una orden; si tarda, la sigue hasta que termina."""
        answer = json.loads(self._request(method, f"/1.0{path}", body, 60))
        if answer.get("type") != "async":
            return answer.get("metadata")
        uuid, end, stopping = answer["metadata"]["id"], time.monotonic() + timeout, False
        while True:
            try:
                now = self._get(f"/operations/{uuid}")
            except NotFound:  # terminó y el servicio ya la olvidó
                return None
            if now["status_code"] >= 400 and now["status_code"] != 401:
                raise BackendError(now.get("err") or now.get("status"))
            if now["status_code"] == 401:
                raise Cancelled
            if now["status_code"] == 200:
                if stopping:
                    raise Cancelled
                return now.get("metadata")
            if progress and (value := percent(now)) is not None:
                progress(value)
                end = time.monotonic() + timeout  # avanza
            if cancelled and cancelled() and not stopping:
                stopping = True
                if now.get("may_cancel"):
                    self._request("DELETE", f"/1.0/operations/{uuid}")
            if time.monotonic() > end:
                raise BackendError(tr("{engine} is taking too long to respond.", engine="Incus"))
            time.sleep(0.2)

    # --- Consulta ---------------------------------------------------------------------
    def _instances(self) -> list[dict]:
        return [i for i in self._get("/instances", recursion=2) if i.get("type") == "container"]

    def list_vms(self) -> list[SystemContainer]:
        return sorted(map(parse_container, self._instances()), key=lambda c: c.name.lower())

    def get(self, uuid) -> SystemContainer:
        found = next((c for c in self.list_vms() if c.uuid == uuid), None)
        if not found:
            raise BackendError(tr("The container no longer exists."))
        return found

    def _path(self, uuid) -> str:
        """La API los nombra por su nombre; BoxEmu, por un identificador que no cambia."""
        return f"/instances/{quote(self.get(uuid).name, safe='')}"

    def log_text(self, vm, lines=2000) -> str:
        """Lo que salió por su consola: el arranque y los avisos del sistema."""
        try:
            raw = self._request("GET", f"/1.0/instances/{quote(vm.name, safe='')}/console")
        except BackendError:
            return ""  # apagado y sin nada guardado
        return "\n".join(plain_text(raw.decode(errors="replace")).splitlines()[-lines:])

    @staticmethod
    def processors() -> int:
        return os.cpu_count() or 1

    def counters(self) -> dict[str, Counters]:
        found = {}
        for i in self._instances():
            state = i.get("state") or {}
            if STATES.get(i.get("status", ""), OFF) == OFF:
                continue
            nets = [n.get("counters") or {} for name, n in (state.get("network") or {}).items() if name != "lo"]
            found[parse_container(i).uuid] = Counters(
                (state.get("cpu") or {}).get("usage", 0) / 1e9, (state.get("memory") or {}).get("usage", 0), None,
                (sum(n.get("bytes_received", 0) for n in nets), sum(n.get("bytes_sent", 0) for n in nets)) if nets else None)
        return found

    def media(self) -> list:
        return []

    def network_list(self) -> list:
        return []

    def docker_blocks(self) -> bool:
        """Docker cierra el paso a las redes ajenas y, con nftables, las reglas de Incus no lo abren."""
        return os.path.exists("/sys/class/net/docker0") and self._get("")["environment"].get("firewall") == "nftables"

    # --- Crear ------------------------------------------------------------------------
    def is_ready(self) -> bool:
        """Recién instalado, Incus no tiene dónde guardar los contenedores."""
        devices = (self._get("/profiles/default").get("devices") or {}).values()
        return any(d.get("type") == "disk" and d.get("path") == "/" for d in devices)

    def prepare(self):
        """Lo mismo que «incus admin init --minimal»: una carpeta donde guardarlos y una red con Internet."""
        if self.is_ready():
            return
        profile, pools = self._get("/profiles/default"), self._get("/storage-pools")
        pool = pools[0].rsplit("/", 1)[1] if pools else "default"
        if not pools:
            self._do("POST", "/storage-pools", {"name": pool, "driver": "dir"})
        devices = {**(profile.get("devices") or {}), "root": {"type": "disk", "path": "/", "pool": pool}}
        if not any(d.get("type") == "nic" for d in devices.values()):
            if "/1.0/networks/incusbr0" not in self._get("/networks"):
                self._do("POST", "/networks", {"name": "incusbr0", "type": "bridge"})
            devices["eth0"] = {"type": "nic", "name": "eth0", "network": "incusbr0"}
        self._do("PUT", "/profiles/default", {"config": profile.get("config") or {}, "devices": devices,
                                              "description": profile.get("description", "")})

    def create(self, spec: Settings, image: Image, progress=None, cancelled=None) -> str:
        """Descarga la imagen si hace falta, crea el contenedor y lo enciende. Si no arranca, no deja restos."""
        if problem := spec.problem():
            raise BackendError(problem)
        if any(i["name"] == spec.name for i in self._get("/instances", recursion=1)):
            raise BackendError(tr("A container named “{name}” already exists.", name=spec.name))
        self.prepare()
        path = f"/instances/{quote(spec.name, safe='')}"
        try:
            self._do("POST", "/instances", {
                "name": spec.name, "type": "container", "devices": spec.devices(),
                "config": {k: v for k, v in spec.config().items() if v},
                "source": {"type": "image", "protocol": "simplestreams", "server": IMAGES, "alias": image.alias}}, progress, cancelled)
        except Cancelled:
            self._discard(path)
            raise
        try:
            self._do("PUT", f"{path}/state", {"action": "start", "timeout": 60})
            return parse_container(self._get(path)).uuid
        except BackendError as exc:
            reason = self._why(spec.name) or str(exc)
            self._discard(path)
            raise BackendError(reason) from None

    def _discard(self, path):
        for method, where, body in (("PUT", f"{path}/state", {"action": "stop", "force": True, "timeout": 30}), ("DELETE", path, None)):
            try:
                self._do(method, where, body)
            except BackendError:
                pass  # no llegó a existir o ya estaba apagado

    def _why(self, name) -> str:
        """Incus responde «mira el registro»: aquí van sus errores."""
        try:
            log = self._request("GET", f"/1.0/instances/{quote(name, safe='')}/logs/lxc.log").decode(errors="replace")
        except BackendError:
            return ""
        found = [m[1] for m in re.finditer(r" ERROR +(.*)", log)]
        return tr("The container could not start:") + "\n" + "\n".join(found[:3]) if found else ""

    # --- Configurar -------------------------------------------------------------------
    def configuration(self, uuid) -> Settings:
        return parse_settings(self._get(self._path(uuid)))

    def reconfigure(self, uuid, new: Settings):
        """Aplica los cambios, también encendido; el nombre, solo apagado."""
        if problem := new.problem():
            raise BackendError(problem)
        path = self._path(uuid)
        data = self._get(path)
        old = parse_settings(data)
        if new.name != old.name:
            if data["status"] != "Stopped":
                raise BackendError(tr("Shut down the container to change its name."))
            self._do("POST", path, {"name": new.name})
            path = f"/instances/{quote(new.name, safe='')}"
            data = self._get(path)
        was, wanted, config = old.config(), new.config(), dict(data.get("config") or {})
        for key, value in wanted.items():
            if value == was[key]:
                continue  # un valor que BoxEmu no sabe mostrar, como «50%», se queda
            config.pop(key, None)
            if value:
                config[key] = value
        devices = {k: v for k, v in (data.get("devices") or {}).items() if not k.startswith(OURS)} | new.devices()
        self._do("PUT", path, {**{k: data[k] for k in ("architecture", "description", "ephemeral", "profiles") if k in data},
                               "config": config, "devices": devices})

    # --- Operaciones ------------------------------------------------------------------
    def _state(self, uuid, action, **extra):
        vm = self.get(uuid)
        try:
            self._do("PUT", f"/instances/{quote(vm.name, safe='')}/state", {"action": action, "timeout": 60, **extra}, timeout=90)
        except BackendError as exc:
            raise BackendError((self._why(vm.name) if action == "start" else "") or str(exc)) from None

    def start(self, uuid) -> list[str]:
        self._state(uuid, "unfreeze" if self.get(uuid).state == PAUSED else "start")
        return []

    def pause(self, uuid):
        self._state(uuid, "freeze")

    def shutdown(self, uuid):
        self._state(uuid, "stop")

    def power_off(self, uuid):
        self._state(uuid, "stop", force=True)

    def reset(self, uuid):
        self._state(uuid, "restart")

    def delete(self, uuid, with_volumes=False) -> list[str]:
        self._do("DELETE", self._path(uuid))
        return []

    def terminal_command(self, uuid) -> list[str]:
        """Una sesión de administrador, sin contraseña, como «incus shell»."""
        if not shutil.which("incus"):
            raise BackendError(tr("The program “{scheme}” is missing.", scheme="incus"))
        return ["incus", "exec", f"--project={self.project}", self.get(uuid).name, "--", "sh", "-c",
                "cd; command -v bash >/dev/null && exec bash -l || exec sh -l"]
