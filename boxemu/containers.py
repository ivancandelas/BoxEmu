"""Contenedores de Docker y Podman por su API local, sin Qt ni dependencias.

`ContainerHost` ofrece los mismos métodos que `backend.Host` para que la ventana
principal trate igual máquinas y contenedores.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from urllib.parse import quote, urlencode, urlsplit

from . import registries
from .backend import OFF, PAUSED, RUNNING, BackendError
from .diagnosis import inspection_text, moment
from .diagnosis import read as read_diagnosis
from .i18n import tr, trc
from .importer import Cancelled
from .recipes import NewContainer, split_image
from .usage import Counters

if sys.platform == "win32":
    from . import windows
else:
    windows = None
if sys.platform == "darwin":
    from . import macos
else:
    macos = None

DOCKER, PODMAN = "docker:///system", "podman:///session"
API = "/v1.41"  # la admiten Docker 20.10 o posterior y Podman 4 o posterior; si el servicio pide una más nueva, se usa esa
STATES = {"running": RUNNING, "restarting": RUNNING, "paused": PAUSED}
MAX_LOG_LINES = 2000
HELPER = "boxemu.helper"  # contenedores que BoxEmu crea para mirar un volumen, y borra después
RELEASE = 2  # segundos
REST = 7  # el servicio de Podman se cierra tras 5 sin consultas
BUSY_PORT = "address already in use"
PODS = "/v4.0.0/libpod/pods"  # la API propia de Podman; la de Docker no conoce los pods
# El ssh de Windows no acepta un socket como entrada ni reparte una conexión; en macOS no hay una carpeta de ruta corta y privada para compartirla
SHARES = not (windows or macos)
IDLE = 60  # segundos que espera abierta una conexión por ssh que no se puede repartir
SETTLE = 3  # segundos que debe aguantar un contenedor recién creado de nuevo


def socket_path(uri: str) -> str:
    if uri == DOCKER:
        return windows.DOCKER_PIPE if windows else macos.docker_socket() if macos else "/var/run/docker.sock"
    if uri == PODMAN:
        return windows.PODMAN_PIPE if windows else macos.podman_socket() if macos else os.path.join(registries.runtime_dir(), "podman/podman.sock")
    raise BackendError(tr("Unknown container connection: {uri}", uri=uri))


def is_container_uri(uri: str) -> bool:
    return uri.partition(":")[0] in ("docker", "podman", "docker+ssh")


def ssh_target(uri: str) -> list[str]:
    """Argumentos de ssh para «docker+ssh://persona@equipo:puerto»."""
    parts = urlsplit(uri)
    who = f"{parts.username}@{parts.hostname}" if parts.username else parts.hostname or ""
    if not re.fullmatch(r"(?:[\w.][\w.-]*@)?[\w.:][\w.:-]*", who):  # un guion al principio sería una opción de ssh
        raise BackendError(tr("Unknown container connection: {uri}", uri=uri))
    return [*(["-p", str(parts.port)] if parts.port else []), who]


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
    compose: tuple[str, str, str] = ()  # (carpeta, archivos, archivos de variables), separados por comas
    pod: str = ""  # de Podman; si no es de Compose, también es su grupo

    is_container, is_qemu, has_forwards = True, False, False
    can = frozenset(("settings", "start", "show", "pause", "reset", "shutdown", "poweroff", "delete", "files"))
    snapshots = 0

    @property
    def key(self):
        return self.uri, self.uuid

    @property
    def active(self):
        return self.state != OFF

    @property
    def kind(self):
        return self.uri.partition(":")[0].partition("+")[0]


# Puertos internos en los que suele responder una página.
WEB_PORTS = {"80", "443", "3000", "5000", "5173", "8000", "8069", "8080", "8081", "8443", "8888", "9000", "9090"}


def web_url(vm) -> str:
    """Dirección para abrir en el navegador, o vacío si no parece publicar una página."""
    if hasattr(vm, "page"):  # Proxmox: la suya en el servidor
        return vm.page
    for port in vm.ports if vm.is_container and vm.state == RUNNING else ():
        found = re.match(r"(\d+) → (\d+)/tcp", port)
        if found and found[2] in WEB_PORTS:
            place = urlsplit(vm.uri).hostname if "+ssh:" in vm.uri else "localhost"
            if place != "localhost" and tr(" (this computer only)") in port:
                continue  # solo se puede abrir allá
            return f"{'https' if found[2] in ('443', '8443') else 'http'}://{place}:{found[1]}"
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
                     for m in data.get("Mounts") or [])),
        tuple(labels.get(f"com.docker.compose.project.{k}", "") for k in ("working_dir", "config_files", "environment_file"))
        if labels.get("com.docker.compose.project") else ())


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


class OldApi(BackendError):
    pass


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        if windows:
            self.sock = windows.Pipe(self._path, self.timeout)
            return
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def _send_all(sock, process):
    """Lo que se escribe en el socket, a la entrada del programa."""
    try:
        while data := sock.recv(65536):
            process.stdin.write(data)
            process.stdin.flush()
    except OSError:
        pass  # terminó uno de los dos
    try:
        process.stdin.close()
    except OSError:
        pass


def _receive_all(sock, process):
    """La salida del programa, al socket."""
    try:
        while data := process.stdout.read1(65536):
            sock.sendall(data)
    except OSError:
        pass
    process.stdout.close()
    try:
        sock.shutdown(socket.SHUT_WR)
    except OSError:
        pass


class _SshConnection(http.client.HTTPConnection):
    """Como el propio programa docker: `docker system dial-stdio` une su entrada y salida con el servicio de allá."""

    def __init__(self, target, timeout):
        super().__init__("localhost", timeout=timeout)
        self._target, self._process, self._answering, self.used = target, None, False, False

    def connect(self):
        self.sock, far = socket.socketpair()
        self.sock.settimeout(self.timeout)
        options = ["-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        remote = [*self._target, "docker", "system", "dial-stdio"]
        try:
            if SHARES:
                # Una sola conexión para todas las consultas; se cierra sola al minuto de no usarla.
                shared = os.path.join(registries.runtime_dir(), "boxemu-ssh-%C")
                options += ["-o", "ControlMaster=auto", "-o", f"ControlPath={shared}", "-o", "ControlPersist=60"]
                with far:
                    self._process = subprocess.Popen(["ssh", *options, *remote], stdin=far, stdout=far, stderr=subprocess.PIPE)
            else:
                options += ["-o", "ServerAliveInterval=15"]  # si se pierde la red, que termine y no parezca abierta
                self._process = subprocess.Popen(["ssh", *options, *remote], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                 stderr=subprocess.PIPE)
                for carry in (_send_all, _receive_all):
                    threading.Thread(target=carry, args=(far, self._process), daemon=True).start()
        except FileNotFoundError:
            far.close()
            raise ConnectionError(tr("The program “{scheme}” is missing.", scheme="ssh")) from None

    def getresponse(self):
        self._answering = True
        try:
            return super().getresponse()
        except ConnectionError:
            try:
                self._process.wait(2)
                # La conexión compartida hereda esta salida y no la cierra: se lee solo lo que haya.
                if SHARES:
                    os.set_blocking(self._process.stderr.fileno(), False)
                said = (self._process.stderr.read() or b"").decode(errors="replace").strip()
            except subprocess.TimeoutExpired:
                said = ""
            raise ConnectionError(said or tr("the other computer did not answer")) from None
        finally:
            self._answering = False

    def close(self):
        super().close()
        # Si la respuesta no dice su tamaño, getresponse() llama aquí antes de que se lea: ssh tiene que seguir.
        if self._process and not self._answering:
            self._process.stderr.close()
            if self._process.poll() is None:
                self._process.terminate()
            self._process.wait()
            self._process = None


class ContainerHost:
    can_create = can_import = session = False  # las máquinas virtuales tienen su propio asistente
    local = True
    limits = cpus = None
    api = API
    _processors = 0

    def __init__(self, uri: str):
        self.uri = uri
        self.scheme, plus, _ = uri.partition(":")[0].partition("+")
        self.local = not plus
        self.ssh = ssh_target(uri) if plus else []
        self.path = "" if plus else socket_path(uri)
        self._awake, self._resting = threading.Event(), 0  # mientras se deja en reposo a Podman, las consultas esperan
        self._awake.set()
        self._idle, self._idle_lock, self._tidying = [], threading.Lock(), False

    def _take_idle(self, timeout):
        """Una conexión por ssh que ya terminó otra consulta, o None."""
        with self._idle_lock:
            conn = self._idle.pop()[1] if self._idle else None
        if conn:
            conn.used, conn.timeout = True, timeout
            conn.sock.settimeout(timeout)
        return conn

    def _keep_idle(self, conn):
        with self._idle_lock:
            self._idle.append((time.monotonic(), conn))
            if self._tidying:
                return
            self._tidying = True
        self._tidy_later()

    def _tidy_later(self):
        timer = threading.Timer(IDLE, self._tidy)
        timer.daemon = True
        timer.start()

    def _tidy(self, everything=False):
        """Cierra las que llevan un rato sin usarse."""
        with self._idle_lock:
            limit = time.monotonic() - IDLE
            old = [c for when, c in self._idle if everything or when <= limit]
            self._idle = [i for i in self._idle if i[1] not in old]
            again = self._tidying = bool(self._idle) or everything and self._tidying
        for conn in old:
            conn.close()
        if again and not everything:
            self._tidy_later()

    def _connect(self, timeout) -> http.client.HTTPConnection:
        return _UnixConnection(self.path, timeout) if self.local else _SshConnection(self.ssh, timeout)

    @contextmanager
    def _open(self, method, path, /, timeout=20, body=None, headers=None, **query):
        """La respuesta sin leer, para lo que no cabe en memoria. body: bytes o un archivo, que se envía por partes."""
        if threading.get_ident() != self._resting:
            self._awake.wait(REST * 2)
        # Solo para leer: si la conexión guardada ya no sirve, repetirlo no cambia nada allá.
        lasting = not self.local and not SHARES and method == "GET" and body is None
        conn, answer = lasting and self._take_idle(timeout) or self._connect(timeout), None
        chunked = hasattr(body, "read")

        def ask():
            conn.request(method, f"{'' if path.startswith(PODS) else self.api}{path}" + (f"?{urlencode(query)}" if query else ""), body,
                         {"Content-Type": "application/json", **({"Transfer-Encoding": "chunked"} if chunked else {}), **(headers or {})},
                         encode_chunked=chunked)
            return conn.getresponse()
        try:
            try:
                answer = ask()
            except (http.client.HTTPException, ConnectionError):
                if not getattr(conn, "used", False):
                    raise
                conn.close()
                conn = self._connect(timeout)
                answer = ask()
            if answer.status >= 400:
                self._fail(answer.status, answer.read())
            yield answer
        except PermissionError:
            raise BackendError(tr("No permission to use {engine}. See Help → Check computer.",
                                  engine=self.scheme.capitalize())) from None
        except (FileNotFoundError, ConnectionRefusedError):
            raise BackendError(tr("{engine} is not running.", engine=self.scheme.capitalize())) from None
        except TimeoutError:
            self._tidy(everything=True)  # las demás van por la misma red
            raise BackendError(tr("{engine} is taking too long to respond.", engine=self.scheme.capitalize())) from None
        except (http.client.HTTPException, ConnectionError) as exc:
            raise BackendError(tr("The connection with {engine} was cut: {exc}", engine=self.scheme.capitalize(), exc=exc)) from None
        finally:
            if lasting and answer and answer.isclosed() and not answer.will_close and conn.sock:
                self._keep_idle(conn)
            else:
                conn.close()

    @staticmethod
    def _fail(status, body):
        try:
            message = json.loads(body)["message"]
        except (ValueError, KeyError, TypeError):
            message = body.decode(errors="replace")[:300]
        kind = NotFound if status == 404 else OldApi if status == 400 and "too old" in message else BackendError
        raise kind(message or tr("Error {status}", status=status))

    def _call(self, method, path, /, timeout=20, body=None, on_line=None, headers=None, **query) -> bytes:
        """on_line recibe cada línea de una respuesta larga en cuanto llega."""
        data = None if body is None else json.dumps(body).encode()
        try:
            with self._open(method, path, timeout, data, headers, **query) as answer:
                if on_line:
                    for line in answer:
                        on_line(line)
                return answer.read()
        except OldApi:
            if self.api == API and self._newer_api():
                return self._call(method, path, timeout, body, on_line, headers, **query)
            raise

    def _newer_api(self) -> bool:
        """La más antigua que admite el servicio, para que las respuestas sean lo más parecidas posible."""
        conn = self._connect(20)
        try:
            conn.request("GET", "/version")
            version = json.loads(conn.getresponse().read()).get("MinAPIVersion", "")
        finally:
            conn.close()
        self.api = f"/v{version}" if re.fullmatch(r"\d+\.\d+", version) else self.api
        return self.api != API

    def _post(self, uuid, action, **query):
        self._call("POST", f"/containers/{quote(uuid, safe='')}/{action}", 90, **query)

    # --- Consulta ---------------------------------------------------------------------
    def list_vms(self) -> list[Container]:
        found = json.loads(self._call("GET", "/containers/json", all=1))
        boxes = [parse_container(self.uri, c) for c in found if HELPER not in (c.get("Labels") or {})]
        return sorted(self._in_pods(boxes) if self.scheme == "podman" else boxes, key=lambda c: c.name.lower())

    def get(self, uuid) -> Container:
        found = next((c for c in self.list_vms() if c.uuid == uuid), None)
        if not found:
            raise BackendError(tr("The container no longer exists."))
        return found

    def log_text(self, vm, lines=MAX_LOG_LINES, times=False) -> str:
        text = decode_log(self._call("GET", f"/containers/{vm.uuid}/logs", stdout=1, stderr=1, tail=lines, timestamps=int(times)))
        return re.sub(r"(?m)^\d{4}-\S+Z", lambda m: f"{moment(m[0]):%Y-%m-%d %H:%M:%S} ", text) if times else text

    def diagnosis(self, uuid):
        """Lo que se puede saber de un contenedor sin tocarlo. Recorrer sus archivos tarda algo si son muchos."""
        info, top, changes = self._inspect(uuid), None, None
        path = f"/containers/{quote(uuid, safe='')}"
        try:
            if info["State"].get("Running"):
                top = json.loads(self._call("GET", f"{path}/top", ps_args="-eo pid,user,%cpu,%mem,etime,args"))
        except BackendError:
            pass  # terminó mientras tanto, o su sistema no lo admite
        try:
            changes = json.loads(self._call("GET", f"{path}/changes", 60))
        except BackendError:
            pass
        return read_diagnosis(info, top, changes)

    def inspection(self, uuid) -> str:
        return inspection_text(self._inspect(uuid))

    def processors(self) -> int:
        if self.local:
            return os.cpu_count() or 1
        if not self._processors:
            self._processors = json.loads(self._call("GET", "/info")).get("NCPU") or 1
        return self._processors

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

    def edit_network(self, uuid, spec) -> str:
        """Docker no deja cambiar una red: se crea de nuevo y se reconectan sus contenedores, o queda como estaba. Devuelve un aviso."""
        from .networks import docker_edited, docker_fixed, docker_same, endpoint_body
        data = json.loads(self._call("GET", f"/networks/{uuid}"))
        if reason := docker_fixed(data):
            raise BackendError(reason)
        name, body, joined = data["Name"], docker_edited(data, spec), []
        if body == docker_same(data):
            return ""
        if spec.name != name and any(n.name == spec.name for n in self.network_list()):
            raise BackendError(tr("A network named “{name}” already exists.", name=spec.name))
        if spec.name != name and next((n for n in self.network_list() if n.id == uuid), None).used_by:  # cada uno guarda el nombre de su red
            raise BackendError(tr("Docker does not allow renaming a network that containers use. Disconnect them first."))
        for c in json.loads(self._call("GET", "/containers/json", all=1)):  # también los apagados
            if name in ((c.get("NetworkSettings") or {}).get("Networks") or {}):
                info = self._inspect(c["Id"])
                joined.append((c["Id"], info["Name"].lstrip("/"), info["NetworkSettings"]["Networks"][name]))

        def create(what, subnets=None) -> list[str]:
            made, moved = json.loads(self._call("POST", "/networks/create", 60, what))["Id"], []
            if subnets is not None:
                subnets = [x["Subnet"] for x in json.loads(self._call("GET", f"/networks/{made}"))["IPAM"]["Config"] if x.get("Subnet")]
            for container, title, endpoint in joined:
                keep, lost = endpoint_body(endpoint, container, subnets)
                moved += [title] * lost
                self._call("POST", f"/networks/{made}/connect", 60, {"Container": container, "EndpointConfig": keep})
            return moved

        def remove():
            left = json.loads(self._call("GET", "/networks"))
            for net in (n for n in left if n["Name"] in (name, spec.name)):
                for container, *_ in joined:
                    try:
                        self._call("POST", f"/networks/{net['Id']}/disconnect", 60, {"Container": container, "Force": True})
                    except BackendError:  # ya no estaba: si quedara alguno, no se podría borrar
                        pass
                self._call("DELETE", f"/networks/{net['Id']}", 60)
        try:
            remove()
            moved = create(body, [])
        except Exception as exc:
            try:
                remove()
                create(docker_same(data))
            except BackendError as worse:
                raise BackendError(tr("{exc}\n\nAlso, the network could not be put back as it was: {worse}\nThese containers may have "
                                      "been left without it: {names}", exc=exc, worse=worse, names=", ".join(j[1] for j in joined))) from exc
            raise BackendError(tr("{exc}\n\nNothing was changed: the network is as it was.", exc=exc)) from exc
        return tr("These had a fixed address outside the new subnet and now have an automatic one: {names}", names=", ".join(moved)) if moved else ""

    def delete_network(self, uuid):
        info = next((n for n in self.network_list() if n.id == uuid), None)
        if not info:
            raise BackendError(tr("The network no longer exists."))
        if info.used_by:  # Docker solo mira los encendidos; los detenidos ya no arrancarían
            raise BackendError(tr("It is used by {names}. Disconnect them first.", names=", ".join(info.used_by)))
        self._call("DELETE", f"/networks/{uuid}", 60)

    def connect_network(self, uuid, container, on=True, alias="", ip=""):
        """alias: otro nombre con el que la encuentran los demás de esa red. ip: fija; vacía, automática."""
        extra = {k: v for k, v in (("Aliases", [alias] if alias else None), ("IPAMConfig", {"IPv4Address": ip} if ip else None)) if v}
        self._call("POST", f"/networks/{uuid}/{'connect' if on else 'disconnect'}", 60,
                   {"Container": container} | ({"EndpointConfig": extra} if extra else {}))

    def connect_networks(self, uuid, containers, on=True, **extra) -> str:
        """containers: {nombre o identificador: nombre}. Sigue con los demás si uno falla; devuelve los que fallaron y por qué."""
        failed = []
        for container, name in containers.items():
            try:
                self.connect_network(uuid, container, on, **extra)
            except BackendError as exc:
                failed.append(f"{name}: {exc}")
        return "\n\n".join(failed)

    def tag_image(self, image, target, keep=False):
        """Le da otro nombre. keep: conserva también el anterior."""
        name, tag = split_image(target)
        if not re.fullmatch(r"[a-z0-9][\w.\-/:]*", name) or "@" in target:
            raise BackendError(tr("Write a valid image, for example “postgres:17”."))
        new = f"{name}:{tag or 'latest'}"
        if any(m.id == new for m in self.media() if m.kind == "image"):
            raise BackendError(tr("There is already an image with that name."))
        self._call("POST", f"/images/{quote(image)}/tag", 60, repo=name, tag=tag or "latest")
        if not keep and not image.startswith("sha256:"):
            self._call("DELETE", f"/images/{quote(image)}", 60, noprune=1)  # solo quita el nombre: queda el nuevo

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
            self._call("POST", "/images/create", 120, on_line=on_line, headers=registries.header(image, self.scheme),
                       fromImage=name, tag=tag or "latest")
        except NotFound:
            raise BackendError(tr("The image “{image}” does not exist, or it is private. If it is yours, sign in in Containers → Private "
                                  "registries.", image=image)) from None

    def upload(self, image, target, progress=None, cancelled=None):
        """Pone a una imagen otro nombre, si hace falta, y la sube a su registro."""
        name, tag = split_image(target)
        tag = tag or "latest"
        if not re.fullmatch(r"[a-z0-9][\w.\-/:]*", name) or "@" in target:
            raise BackendError(tr("Write a valid image, for example “postgres:17”."))
        if f"{name}:{tag}" != image:
            self._call("POST", f"/images/{quote(image)}/tag", 60, repo=name, tag=tag)
        layers: dict[str, tuple[int, int]] = {}

        def on_line(line):
            if cancelled and cancelled():
                raise Cancelled
            event = json.loads(line) if line.strip() else {}
            if event.get("error"):
                raise BackendError(event["error"])
            detail = event.get("progressDetail") or {}
            if detail.get("total"):
                layers[event.get("id", "")] = min(detail["current"], detail["total"]), detail["total"]
                if progress:
                    progress(100 * sum(a for a, _ in layers.values()) / sum(b for _, b in layers.values()))
        # Docker exige la cabecera aunque el registro no pida clave.
        self._call("POST", f"/images/{quote(name)}/push", 600, on_line=on_line,
                   headers=registries.header(target, self.scheme) or {"X-Registry-Auth": "e30="}, tag=tag)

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

    def configuration_image(self, uuid) -> str:
        """La imagen con la que se creó, tal como se escribió."""
        return self._inspect(uuid)["Config"]["Image"]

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
                       (self.image_details(info["Config"]["Image"]) or {}).get("Id", ""), self.get(uuid).pod)

    def update_image(self, uuid, progress=None, cancelled=None) -> tuple[str, str]:
        """Descarga lo último de su misma etiqueta y lo crea de nuevo. Devuelve lo mismo que reconfigure()."""
        now = self.configuration(uuid)
        if reason := now.fixed_reason():
            raise BackendError(reason)
        self.pull(now.settings.image, progress, cancelled)
        if cancelled and cancelled():
            raise Cancelled
        now = self.configuration(uuid)
        if now.tag_id == now.info["Image"]:
            return uuid, ""  # ya estaba al día
        return self._rebuild(uuid, now, now.settings, {c.name for c in self.list_vms()}, True)

    def published_digest(self, image) -> str:
        """Resumen de lo que ofrece ahora su registro, sin descargarlo."""
        if self.scheme == "podman":  # su API no tiene esta consulta
            raise BackendError(tr("Podman cannot check it without downloading it. Update it to get the latest one."))
        return json.loads(self._call("GET", f"/distribution/{quote(image)}/json", 30, headers=registries.header(image, self.scheme)))[
            "Descriptor"]["digest"]

    def reconfigure(self, uuid, new, progress=None, cancelled=None) -> tuple[str, str]:
        """Aplica los cambios. Devuelve (contenedor, el anterior si hubo que crearlo de nuevo)."""
        now = self.configuration(uuid)
        if problem := new.problem(now.settings):
            raise BackendError(problem)
        names = {c.name for c in self.list_vms()}
        if new.name != now.settings.name and new.name in names:
            raise BackendError(tr("A container named “{name}” already exists.", name=new.name))
        if new.rebuilds(now.settings):
            if new.image != now.settings.image and self.image_details(new.image) is None:
                self.pull(new.image, progress, cancelled)
            return self._rebuild(uuid, now, new, names)
        if body := now.update_body(new):
            self._call("POST", f"/containers/{uuid}/update", 60, body)
        if new.name != now.settings.name:
            self._post(uuid, "rename", name=new.name)
        return uuid, ""

    def _rebuild(self, uuid, now, new, names, renew=False) -> tuple[str, str]:
        """Aparta el actual, crea otro con los cambios y, si no funciona, deja todo como estaba."""
        if reason := now.fixed_reason():
            raise BackendError(reason)
        body, networks = now.rebuild_body(new, renew)
        if self.scheme == "podman" and not body["HostConfig"].get("MemorySwappiness"):
            body["HostConfig"].pop("MemorySwappiness", None)  # dice 0 cuando no se eligió, y no lo admite de vuelta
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
                self._start_again(fresh)
                self._settle(fresh)
        except Exception as exc:
            try:
                if fresh:
                    self._call("DELETE", f"/containers/{fresh}", 60, force=1, v=1)
                if moved:
                    self._post(uuid, "rename", name=now.settings.name)
                if ran:
                    self._start_again(uuid)
            except BackendError as worse:
                raise BackendError(tr("{exc}\n\nAlso, it could not be put back as it was: {worse}\nThe original "
                                      "container still exists, with its data ({uuid}).", exc=exc, worse=worse,
                                      uuid=uuid[:12])) from exc
            raise BackendError(tr("{exc}\n\nNothing was changed: the container is as it was.", exc=exc)) from exc
        if now.settings.restart != "no":  # si no, el anterior podría encenderse al reiniciar el equipo
            self._call("POST", f"/containers/{uuid}/update", 60, {"RestartPolicy": {"Name": "no"}})
        return fresh, uuid

    def _start_again(self, uuid):
        """El puerto de uno recién apagado puede tardar un momento en quedar libre."""
        try:
            return self._when_free(lambda: self._post(uuid, "start"))
        except BackendError as exc:
            if self.scheme != "podman" or BUSY_PORT not in str(exc).lower():
                raise
        # Si un arranque falla, Podman deja el puerto tomado hasta que su servicio se cierra, y no se cierra si se le consulta
        self._resting = threading.get_ident()
        self._awake.clear()
        try:
            time.sleep(REST)
            return self._post(uuid, "start")
        finally:
            self._awake.set()

    @staticmethod
    def _when_free(start):
        end = time.monotonic() + RELEASE
        while True:
            try:
                return start()
            except BackendError as exc:
                if BUSY_PORT not in str(exc).lower() or time.monotonic() > end:
                    raise
                time.sleep(0.3)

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

    def cli(self) -> list[str]:
        """El programa del motor, apuntando al mismo servicio que usa BoxEmu."""
        if not self.local:
            parts = urlsplit(self.uri)
            return [self.scheme, "-H", f"ssh://{parts.netloc}"]
        return [self.scheme, *(["-H", "npipe:" + self.path.replace("\\", "/") if windows else f"unix://{self.path}"] if self.scheme == "docker" else [])]

    # --- Pods ------------------------------------------------------------------------------
    def _in_pods(self, boxes) -> list[Container]:
        """Pone cada contenedor en su pod. El interno, que solo guarda la red, se enseña si el pod no tiene otro."""
        try:
            pods = json.loads(self._call("GET", f"{PODS}/json")) or []
        except BackendError:  # Podman anterior a la 4
            return boxes
        where = {c["Id"]: pod for pod in pods for c in pod.get("Containers") or []}
        found = []
        for box in boxes:
            if pod := where.get(box.uuid):
                if box.uuid == pod.get("InfraId") and len(pod["Containers"]) > 1:
                    continue
                box = replace(box, pod=pod["Name"], group=box.group or pod["Name"])
            found.append(box)
        return found

    def pod_action(self, name, action):
        """start | stop | restart | delete. «restart» de Podman enciende antes de liberar los puertos: se hace en dos pasos."""
        path = f"{PODS}/{quote(name, safe='')}"
        if action == "delete":
            return self._call("DELETE", path, 120, force="true")
        if action in ("stop", "restart"):
            self._pod_call(f"{path}/stop")
        if action in ("start", "restart"):
            self._when_free(lambda: self._pod_call(f"{path}/start"))

    def _pod_call(self, path):
        answer = self._call("POST", path, 120)  # 304, sin contenido, si ya estaba así
        if answer.strip() and (errors := json.loads(answer).get("Errs")):
            raise BackendError("\n".join(errors))

    def execute(self, uuid, command, timeout=30) -> str:
        """Ejecuta algo dentro y da lo que escribió. Falla si termina con error."""
        made = json.loads(self._call("POST", f"/containers/{uuid}/exec", body={"Cmd": command, "AttachStdout": True, "AttachStderr": True}))
        raw = self._call("POST", f"/exec/{made['Id']}/start", timeout, {"Detach": False, "Tty": False})
        text = decode_log(raw)
        code = json.loads(self._call("GET", f"/exec/{made['Id']}/json")).get("ExitCode")
        if code:
            raise BackendError(text.strip()[-600:] or tr("Error {status}", status=code))
        return text

    def terminal_command(self, uuid) -> list[str]:
        shell = ["exec", "-it", uuid, "sh", "-c", "command -v bash >/dev/null && exec bash || exec sh"]
        if (windows or macos) and not self.local:  # así no hace falta tener Docker también aquí
            return ["ssh", "-t", *self.ssh, shlex.join([self.scheme, *shell])]
        if not shutil.which(self.scheme):
            raise BackendError(tr("The program “{scheme}” is missing.", scheme=self.scheme))
        return [*self.cli(), *shell]


def available_engines() -> list[str]:
    """Motores con su servicio en marcha y con permiso para usarlos."""
    return [uri for uri in (DOCKER, PODMAN) if (windows.pipe_exists(socket_path(uri)) if windows else
                                                os.access(socket_path(uri), os.R_OK | os.W_OK))]
