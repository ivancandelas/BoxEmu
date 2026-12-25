"""Contenedores de Docker y Podman por su API local, sin Qt ni dependencias.

`ContainerHost` ofrece los mismos métodos que `backend.Host` para que la ventana
principal trate igual máquinas y contenedores.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import socket
import time
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from .backend import OFF, PAUSED, RUNNING, BackendError
from .i18n import tr, trc
from .importer import Cancelled
from .recipes import NewContainer, split_image
from .usage import Counters

DOCKER, PODMAN = "docker:///system", "podman:///session"
API = "/v1.41"  # la admiten Docker 20.10 o posterior y Podman 4 o posterior
STATES = {"running": RUNNING, "restarting": RUNNING, "paused": PAUSED}
MAX_LOG_LINES = 2000
SETTLE = 3  # segundos que debe aguantar un contenedor recién creado de nuevo


def socket_path(uri: str) -> str:
    if uri == DOCKER:
        return "/var/run/docker.sock"
    if uri == PODMAN:
        return os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
                            "podman/podman.sock")
    raise BackendError(tr("Unknown container connection: {uri}", uri=uri))


def is_container_uri(uri: str) -> bool:
    return uri.partition(":")[0] in ("docker", "podman")


def _disk_traffic(stats) -> tuple[int, int] | None:
    """(leído, escrito). Con LVM o cifrado el mismo dato aparece en cada capa: se toma la que más tiene."""
    layers = {}
    for e in (stats.get("blkio_stats") or {}).get("io_service_bytes_recursive") or []:
        layer = layers.setdefault((e.get("major"), e.get("minor")), {})
        layer[e.get("op", "").lower()] = e.get("value", 0)
    pairs = [(v.get("read", 0), v.get("write", 0)) for v in layers.values()]
    return max(pairs, key=sum) if pairs else None


def _net_traffic(stats) -> tuple[int, int] | None:
    nets = (stats.get("networks") or {}).values()
    return (sum(n.get("rx_bytes", 0) for n in nets), sum(n.get("tx_bytes", 0) for n in nets)) if nets else None


@dataclass(frozen=True)
class Container:
    uri: str
    uuid: str
    name: str
    state: str
    text: str  # estado legible
    image: str
    group: str  # proyecto de Compose
    service: str
    ports: tuple[str, ...]
    networks: tuple[tuple[str, str], ...]  # (red, IP)
    mounts: tuple[tuple[str, str], ...]  # (destino, origen)

    is_container, is_qemu, has_forwards = True, False, False
    can = frozenset(("settings", "start", "show", "pause", "reset", "shutdown", "poweroff", "delete"))
    snapshots = 0

    @property
    def key(self):
        return self.uri, self.uuid

    @property
    def active(self):
        return self.state != OFF

    @property
    def kind(self):
        return self.uri.partition(":")[0]


# Puertos internos en los que suele responder una página.
WEB_PORTS = {"80", "443", "3000", "5000", "5173", "8000", "8069", "8080", "8081", "8443", "8888", "9000", "9090"}


def web_url(vm) -> str:
    """Dirección para abrir en el navegador, o vacío si no parece publicar una página."""
    for port in vm.ports if vm.is_container and vm.state == RUNNING else ():
        found = re.match(r"(\d+) → (\d+)/tcp", port)
        if found and found[2] in WEB_PORTS:
            return f"{'https' if found[2] in ('443', '8443') else 'http'}://localhost:{found[1]}"
    return ""


UNHEALTHY = tr("Running, with problems")


def status_text(state: str, status: str) -> str:
    if state == "running":
        if "(unhealthy)" in status:
            return UNHEALTHY
        return tr("Running, starting up") if "health: starting" in status else trc("container", "Running")
    if state == "exited":
        code = re.search(r"\((\d+)\)", status)
        return tr("Stopped (code {code})", code=code[1]) if code and code[1] != "0" else tr("Stopped")
    return {"paused": tr("Paused"), "restarting": tr("Restarting"), "created": tr("Not started"),
            "removing": tr("Being removed"), "dead": tr("Broken")}.get(state, tr("Stopped"))


def parse_container(uri: str, data: dict) -> Container:
    labels = data.get("Labels") or {}
    ports = {}  # Docker repite cada puerto para IPv4 e IPv6
    for p in data.get("Ports") or []:
        inner = f"{p['PrivatePort']}/{p.get('Type', 'tcp')}"
        if p.get("PublicPort"):
            local = p.get("IP", "") in ("127.0.0.1", "::1")
            ports[f"{p['PublicPort']} → {inner}" + (tr(" (this computer only)") if local else "")] = None
        else:
            ports[tr("{inner} (not published)", inner=inner)] = None
    networks = (data.get("NetworkSettings") or {}).get("Networks") or {}
    return Container(
        uri, data["Id"], (data.get("Names") or [data["Id"][:12]])[0].lstrip("/"),
        STATES.get(data["State"], OFF), status_text(data["State"], data.get("Status", "")),
        data.get("Image", ""), labels.get("com.docker.compose.project", ""),
        labels.get("com.docker.compose.service", ""), tuple(sorted(ports)),
        tuple(sorted((n, (v or {}).get("IPAddress", "")) for n, v in networks.items())),
        tuple(sorted((m.get("Destination", ""), m.get("Name") or m.get("Source", ""))
                     for m in data.get("Mounts") or [])))


def plain_text(text: str) -> str:
    """Sin los colores de terminal."""
    return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|\r(?=\n)", "", text)


def decode_log(raw: bytes) -> str:
    """Sin terminal, la API intercala una cabecera de 8 bytes en cada fragmento."""
    parts, at = [], 0
    while at + 8 <= len(raw) and raw[at] <= 2 and raw[at + 1:at + 4] == b"\0\0\0":
        size = int.from_bytes(raw[at + 4:at + 8], "big")
        parts.append(raw[at + 8:at + 8 + size])
        at += 8 + size
    return plain_text((b"".join(parts) if at >= len(raw) else raw).decode(errors="replace"))


class NotFound(BackendError):
    pass


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


class ContainerHost:
    can_create = can_import = session = False  # las máquinas virtuales tienen su propio asistente
    local = True
    limits = cpus = None

    def __init__(self, uri: str):
        self.uri = uri
        self.path = socket_path(uri)
        self.scheme = uri.partition(":")[0]

    def _call(self, method, path, timeout=20, body=None, on_line=None, **query) -> bytes:
        """on_line recibe cada línea de una respuesta larga en cuanto llega."""
        conn = _UnixConnection(self.path, timeout)
        try:
            conn.request(method, f"{API}{path}" + (f"?{urlencode(query)}" if query else ""),
                         None if body is None else json.dumps(body), {"Content-Type": "application/json"})
            answer = conn.getresponse()
            if on_line and answer.status < 400:
                for line in answer:
                    on_line(line)
            body = answer.read()
        except PermissionError:
            raise BackendError(tr("No permission to use {engine}. See Help → Check computer.",
                                  engine=self.scheme.capitalize())) from None
        except (FileNotFoundError, ConnectionRefusedError):
            raise BackendError(tr("{engine} is not running.", engine=self.scheme.capitalize())) from None
        except TimeoutError:
            raise BackendError(tr("{engine} is taking too long to respond.", engine=self.scheme.capitalize())) from None
        finally:
            conn.close()
        if answer.status >= 400:
            try:
                message = json.loads(body)["message"]
            except (ValueError, KeyError, TypeError):
                message = body.decode(errors="replace")[:300]
            raise (NotFound if answer.status == 404 else BackendError)(message or tr("Error {status}",
                                                                                     status=answer.status))
        return body

    def _post(self, uuid, action, **query):
        self._call("POST", f"/containers/{quote(uuid, safe='')}/{action}", 90, **query)

    # --- Consulta ---------------------------------------------------------------------
    def list_vms(self) -> list[Container]:
        found = json.loads(self._call("GET", "/containers/json", all=1))
        return sorted((parse_container(self.uri, c) for c in found), key=lambda c: c.name.lower())

    def get(self, uuid) -> Container:
        found = next((c for c in self.list_vms() if c.uuid == uuid), None)
        if not found:
            raise BackendError(tr("The container no longer exists."))
        return found

    def log_text(self, vm, lines=MAX_LOG_LINES) -> str:
        return decode_log(self._call("GET", f"/containers/{vm.uuid}/logs", stdout=1, stderr=1,
                                     tail=lines))

    @staticmethod
    def processors() -> int:
        return os.cpu_count() or 1

    def counters(self) -> dict[str, Counters]:
        """Consumo acumulado de lo encendido, por id."""
        found = {}
        for c in json.loads(self._call("GET", "/containers/json")):
            try:
                # one-shot: sin él, el motor espera un segundo por contenedor.
                s = json.loads(self._call("GET", f"/containers/{c['Id']}/stats", stream="false",
                                          **{"one-shot": "true"}))
            except NotFound:
                continue  # terminó a mitad de la consulta
            memory = s.get("memory_stats") or {}
            cache = (memory.get("stats") or {}).get("inactive_file", 0)  # como «docker stats»
            seconds = ((s.get("cpu_stats") or {}).get("cpu_usage") or {}).get("total_usage", 0) / 1e9
            found[c["Id"]] = Counters(seconds, max(0, memory.get("usage", 0) - cache), _disk_traffic(s), _net_traffic(s))
        return found

    def images(self) -> list[str]:
        found = json.loads(self._call("GET", "/images/json"))
        return sorted({t for i in found for t in i.get("RepoTags") or [] if "<none>" not in t})

    def volumes(self) -> set[str]:
        return {v["Name"] for v in json.loads(self._call("GET", "/volumes")).get("Volumes") or []}

    def image_details(self, image) -> dict | None:
        """None si la imagen no está descargada."""
        try:
            return json.loads(self._call("GET", f"/images/{quote(image)}/json"))
        except NotFound:
            return None

    def media(self) -> list:
        """Imágenes (una por etiqueta) y volúmenes, con los contenedores que los usan. Sin lo que ocupan los volúmenes."""
        from .media import IMAGE, VOLUME, Medium
        images, volumes = {}, {}
        for c in json.loads(self._call("GET", "/containers/json", all=1)):
            name = (c.get("Names") or [c["Id"][:12]])[0].lstrip("/")
            images.setdefault(c.get("ImageID"), set()).add(name)
            for m in c.get("Mounts") or []:
                if m.get("Type") == "volume":
                    volumes.setdefault(m.get("Name"), set()).add(name)
        found, place = [], self.scheme.capitalize()
        for i in json.loads(self._call("GET", "/images/json")):
            tags = [t for t in i.get("RepoTags") or [] if "<none>" not in t]
            for tag in tags or [i["Id"]]:
                found.append(Medium(IMAGE, self.uri, tag, tag if tags else tr("Untagged ({i})", i=i["Id"][-12:]),
                                    place, i.get("Size", -1), used_by=tuple(sorted(images.get(i["Id"], ())))))
        for v in json.loads(self._call("GET", "/volumes")).get("Volumes") or []:
            found.append(Medium(VOLUME, self.uri, v["Name"], v["Name"], place, -1,
                                used_by=tuple(sorted(volumes.get(v["Name"], ())))))
        return found

    def volume_sizes(self) -> dict[str, int]:
        """Lo que ocupa cada volumen. Tarda: el motor recorre todos sus archivos."""
        data = json.loads(self._call("GET", "/system/df", 120, type="volume"))
        return {v["Name"]: (v.get("UsageData") or {}).get("Size", -1) for v in data.get("Volumes") or []}

    # --- Redes ----------------------------------------------------------------------------
    can_network = True

    def network_list(self) -> list:
        from .networks import parse_docker
        users: dict[str, list] = {}
        for c in json.loads(self._call("GET", "/containers/json", all=1)):
            name = (c.get("Names") or [c["Id"][:12]])[0].lstrip("/")
            for net, info in ((c.get("NetworkSettings") or {}).get("Networks") or {}).items():
                # Un contenedor detenido puede recordar solo el nombre de su red.
                users.setdefault((info or {}).get("NetworkID") or net, []).append((name, c["State"] == "running"))
        found = []
        for data in json.loads(self._call("GET", "/networks")):
            mine = sorted({*users.get(data["Id"], ()), *users.get(data["Name"], ())})
            found.append(parse_docker(self.uri, data, [n for n, _ in mine], [n for n, on in mine if on]))
        return found

    def create_network(self, spec):
        from .networks import docker_body
        if any(n.name == spec.name for n in self.network_list()):
            raise BackendError(tr("A network named “{name}” already exists.", name=spec.name))
        self._call("POST", "/networks/create", 60, docker_body(spec))

    def delete_network(self, uuid):
        info = next((n for n in self.network_list() if n.id == uuid), None)
        if not info:
            raise BackendError(tr("The network no longer exists."))
        if info.used_by:  # Docker solo mira los encendidos; los detenidos ya no arrancarían
            raise BackendError(tr("It is used by {names}. Disconnect them first.", names=", ".join(info.used_by)))
        self._call("DELETE", f"/networks/{uuid}", 60)

    def connect_network(self, uuid, container, on=True):
        self._call("POST", f"/networks/{uuid}/{'connect' if on else 'disconnect'}", 60, {"Container": container})

    def delete_medium(self, kind, name):
        """Sin forzar: el servicio se niega si algo lo usa."""
        self._call("DELETE", f"/{'volumes' if kind == 'volume' else 'images'}/{quote(name)}", 60)

    def search(self, term) -> list:
        from .hub import parse_search
        return parse_search(json.loads(self._call("GET", "/images/search", 30, term=term, limit=50)))

    # --- Crear ----------------------------------------------------------------------------
    def pull(self, image, progress=None, cancelled=None):
        """Descarga una imagen pública. progress recibe un porcentaje."""
        name, tag = split_image(image)
        layers: dict[str, tuple[int, int]] = {}

        def on_line(line):
            if cancelled and cancelled():
                raise Cancelled
            if not line.strip():
                return
            event = json.loads(line)
            if event.get("error"):
                raise BackendError(event["error"])
            detail = event.get("progressDetail") or {}
            if detail.get("total") and event.get("status") == "Downloading":
                layers[event.get("id", "")] = detail["current"], detail["total"]
            elif event.get("status") in ("Download complete", "Pull complete"):
                size = layers.get(event.get("id", ""), (1, 1))[1]
                layers[event.get("id", "")] = size, size
            if progress and layers:
                progress(100 * sum(a for a, _ in layers.values()) / sum(b for _, b in layers.values()))
        try:
            self._call("POST", "/images/create", 120, on_line=on_line, fromImage=name, tag=tag or "latest")
        except NotFound:
            raise BackendError(tr("The image “{image}” does not exist, or it is private.", image=image)) from None

    def create(self, spec: NewContainer, progress=None, cancelled=None) -> str:
        """Crea el contenedor y, si se pidió, lo inicia. Si no arranca, no deja restos."""
        if problem := spec.problem():
            raise BackendError(problem)
        if self.image_details(spec.image) is None:
            self.pull(spec.image, progress, cancelled)
        if cancelled and cancelled():
            raise Cancelled
        uuid = json.loads(self._call("POST", "/containers/create", 60, spec.to_api(), name=spec.name))["Id"]
        if spec.start:
            try:
                self.start(uuid)
            except BackendError:
                self.delete(uuid, True)
                raise
        return uuid

    # --- Configurar -----------------------------------------------------------------------
    def _inspect(self, uuid) -> dict:
        return json.loads(self._call("GET", f"/containers/{quote(uuid, safe='')}/json"))

    def configuration(self, uuid):
        from .container_config import Current
        info, machine = self._inspect(uuid), json.loads(self._call("GET", "/info"))
        used = 0
        if info["State"]["Running"]:
            used = (json.loads(self._call("GET", f"/containers/{uuid}/stats", stream="false", **{"one-shot": "true"}))
                    .get("memory_stats") or {}).get("usage", 0)
        sharing = [c["Names"][0].lstrip("/") for c in json.loads(self._call("GET", "/containers/json", all=1))
                   if (c.get("HostConfig") or {}).get("NetworkMode") == f"container:{info['Id']}"]
        return Current(info, self.image_details(info["Image"]), machine["MemTotal"], machine["NCPU"], used, sharing,
                       (self.image_details(info["Config"]["Image"]) or {}).get("Id", ""))

    def reconfigure(self, uuid, new) -> tuple[str, str]:
        """Aplica los cambios. Devuelve (contenedor, el anterior si hubo que crearlo de nuevo)."""
        now = self.configuration(uuid)
        if problem := new.problem():
            raise BackendError(problem)
        names = {c.name for c in self.list_vms()}
        if new.name != now.settings.name and new.name in names:
            raise BackendError(tr("A container named “{name}” already exists.", name=new.name))
        if new.rebuilds(now.settings):
            return self._rebuild(uuid, now, new, names)
        if body := now.update_body(new):
            self._call("POST", f"/containers/{uuid}/update", 60, body)
        if new.name != now.settings.name:
            self._post(uuid, "rename", name=new.name)
        return uuid, ""

    def _rebuild(self, uuid, now, new, names) -> tuple[str, str]:
        """Aparta el actual, crea otro con los cambios y, si no funciona, deja todo como estaba."""
        if reason := now.fixed_reason():
            raise BackendError(reason)
        body, networks = now.rebuild_body(new)
        state, fresh, moved = now.info["State"], "", False
        ran = state["Running"] or state.get("Restarting", False)
        try:
            if ran:
                if state.get("Paused"):
                    self._post(uuid, "unpause")
                self._post(uuid, "stop")
            self._post(uuid, "rename", name=now.old_name(names))
            moved = True
            fresh = json.loads(self._call("POST", "/containers/create", 60, body, name=new.name))["Id"]
            for network, endpoint in networks.items():
                self._call("POST", f"/networks/{quote(network, safe='')}/connect", 60,
                           {"Container": fresh, "EndpointConfig": endpoint})
            if ran:
                self._post(fresh, "start")
                self._settle(fresh)
        except Exception as exc:
            try:
                if fresh:
                    self._call("DELETE", f"/containers/{fresh}", 60, force=1, v=1)
                if moved:
                    self._post(uuid, "rename", name=now.settings.name)
                if ran:
                    self._post(uuid, "start")
            except BackendError as worse:
                raise BackendError(tr("{exc}\n\nAlso, it could not be put back as it was: {worse}\nThe original "
                                      "container still exists, with its data ({uuid}).", exc=exc, worse=worse,
                                      uuid=uuid[:12])) from exc
            raise BackendError(tr("{exc}\n\nNothing was changed: the container is as it was.", exc=exc)) from exc
        if now.settings.restart != "no":  # si no, el anterior podría encenderse al reiniciar el equipo
            self._call("POST", f"/containers/{uuid}/update", 60, {"RestartPolicy": {"Name": "no"}})
        return fresh, uuid

    def _settle(self, uuid):
        """Falla si se cae nada más empezar; terminar sin error es válido."""
        end = time.monotonic() + SETTLE
        while time.monotonic() < end:
            info = self._inspect(uuid)
            state = info["State"]
            if info.get("RestartCount") or state.get("Restarting") or (not state["Running"] and state["ExitCode"]):
                lines = decode_log(self._call("GET", f"/containers/{uuid}/logs", stdout=1, stderr=1, tail=5)).strip()
                raise BackendError(tr("With those changes the container stops as soon as it starts.")
                                   + (f"\n\n{lines}" if lines else ""))
            if not state["Running"]:
                return
            time.sleep(0.25)

    # --- Operaciones ----------------------------------------------------------------------
    def start(self, uuid) -> list[str]:
        self._post(uuid, "unpause" if self.get(uuid).state == PAUSED else "start")
        return []

    def pause(self, uuid):
        self._post(uuid, "pause")

    def shutdown(self, uuid):
        """Pide al programa que termine; pasado el plazo del contenedor, lo corta."""
        self._post(uuid, "stop")

    def power_off(self, uuid):
        self._post(uuid, "kill")

    def reset(self, uuid):
        self._post(uuid, "restart")

    def delete(self, uuid, with_volumes=False) -> list[str]:
        """Solo contenedores detenidos. Los volúmenes con nombre no se borran nunca."""
        self._call("DELETE", f"/containers/{quote(uuid, safe='')}", 60, v=int(with_volumes))
        return []

    def terminal_command(self, uuid) -> list[str]:
        if not shutil.which(self.scheme):
            raise BackendError(tr("The program “{scheme}” is missing.", scheme=self.scheme))
        target = ["-H", f"unix://{self.path}"] if self.scheme == "docker" else []
        return [self.scheme, *target, "exec", "-it", uuid, "sh", "-c",
                "command -v bash >/dev/null && exec bash || exec sh"]


def available_engines() -> list[str]:
    """Motores con su servicio en marcha y con permiso para usarlos."""
    return [uri for uri in (DOCKER, PODMAN) if os.access(socket_path(uri), os.R_OK | os.W_OK)]
