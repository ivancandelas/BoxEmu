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
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from .backend import OFF, PAUSED, RUNNING, BackendError

DOCKER, PODMAN = "docker:///system", "podman:///session"
API = "/v1.41"  # la admiten Docker 20.10 o posterior y Podman 4 o posterior
STATES = {"running": RUNNING, "restarting": RUNNING, "paused": PAUSED}
MAX_LOG_LINES = 2000


def socket_path(uri: str) -> str:
    if uri == DOCKER:
        return "/var/run/docker.sock"
    if uri == PODMAN:
        return os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
                            "podman/podman.sock")
    raise BackendError(f"Conexión de contenedores desconocida: {uri}")


def is_container_uri(uri: str) -> bool:
    return uri.partition(":")[0] in ("docker", "podman")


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


def status_text(state: str, status: str) -> str:
    if state == "running":
        if "(unhealthy)" in status:
            return "Corriendo, con problemas"
        return "Corriendo, iniciándose" if "health: starting" in status else "Corriendo"
    if state == "exited":
        code = re.search(r"\((\d+)\)", status)
        return f"Detenido (código {code[1]})" if code and code[1] != "0" else "Detenido"
    return {"paused": "Pausado", "restarting": "Reiniciándose", "created": "Sin iniciar",
            "removing": "Eliminándose", "dead": "Averiado"}.get(state, "Detenido")


def parse_container(uri: str, data: dict) -> Container:
    labels = data.get("Labels") or {}
    ports = {}  # Docker repite cada puerto para IPv4 e IPv6
    for p in data.get("Ports") or []:
        inner = f"{p['PrivatePort']}/{p.get('Type', 'tcp')}"
        if p.get("PublicPort"):
            local = p.get("IP", "") in ("127.0.0.1", "::1")
            ports[f"{p['PublicPort']} → {inner}" + (" (solo este equipo)" if local else "")] = None
        else:
            ports[f"{inner} (sin publicar)"] = None
    networks = (data.get("NetworkSettings") or {}).get("Networks") or {}
    return Container(
        uri, data["Id"], (data.get("Names") or [data["Id"][:12]])[0].lstrip("/"),
        STATES.get(data["State"], OFF), status_text(data["State"], data.get("Status", "")),
        data.get("Image", ""), labels.get("com.docker.compose.project", ""),
        labels.get("com.docker.compose.service", ""), tuple(sorted(ports)),
        tuple(sorted((n, (v or {}).get("IPAddress", "")) for n, v in networks.items())),
        tuple(sorted((m.get("Destination", ""), m.get("Name") or m.get("Source", ""))
                     for m in data.get("Mounts") or [])))


def decode_log(raw: bytes) -> str:
    """Sin terminal, la API intercala una cabecera de 8 bytes en cada fragmento."""
    parts, at = [], 0
    while at + 8 <= len(raw) and raw[at] <= 2 and raw[at + 1:at + 4] == b"\0\0\0":
        size = int.from_bytes(raw[at + 4:at + 8], "big")
        parts.append(raw[at + 8:at + 8 + size])
        at += 8 + size
    text = (b"".join(parts) if at >= len(raw) else raw).decode(errors="replace")
    return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|\r(?=\n)", "", text)  # colores de terminal


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


class ContainerHost:
    can_create = can_import = session = False
    local = True

    def __init__(self, uri: str):
        self.uri = uri
        self.path = socket_path(uri)
        self.scheme = uri.partition(":")[0]

    def _call(self, method, path, timeout=20, **query) -> bytes:
        conn = _UnixConnection(self.path, timeout)
        try:
            conn.request(method, f"{API}{path}" + (f"?{urlencode(query)}" if query else ""))
            answer = conn.getresponse()
            body = answer.read()
        except PermissionError:
            raise BackendError(f"Sin permiso para usar {self.scheme.capitalize()}. Consulta "
                               "Ayuda → Verificar equipo.") from None
        except (FileNotFoundError, ConnectionRefusedError):
            raise BackendError(f"{self.scheme.capitalize()} no está en marcha.") from None
        except TimeoutError:
            raise BackendError(f"{self.scheme.capitalize()} tarda demasiado en responder.") from None
        finally:
            conn.close()
        if answer.status >= 400:
            try:
                message = json.loads(body)["message"]
            except (ValueError, KeyError, TypeError):
                message = body.decode(errors="replace")[:300]
            raise BackendError(message or f"Error {answer.status}")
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
            raise BackendError("El contenedor ya no existe.")
        return found

    def log_text(self, vm) -> str:
        return decode_log(self._call("GET", f"/containers/{vm.uuid}/logs", stdout=1, stderr=1,
                                     tail=MAX_LOG_LINES))

    def usage(self, uuid) -> str:
        """Uso de procesador y memoria en este momento; tarda uno o dos segundos."""
        s = json.loads(self._call("GET", f"/containers/{uuid}/stats", stream="false"))
        cpu, before = s.get("cpu_stats") or {}, s.get("precpu_stats") or {}
        used = cpu.get("cpu_usage", {}).get("total_usage", 0) \
            - before.get("cpu_usage", {}).get("total_usage", 0)
        total = cpu.get("system_cpu_usage", 0) - before.get("system_cpu_usage", 0)
        percent = 100 * used / total * (cpu.get("online_cpus") or 1) if total > 0 else 0
        memory = s.get("memory_stats") or {}
        cache = (memory.get("stats") or {}).get("inactive_file", 0)  # como «docker stats»
        return (f"Procesador: {percent:.1f} %\n"
                f"Memoria: {max(0, memory.get('usage', 0) - cache) / 2**20:.0f} MB")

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
            raise BackendError(f"Falta el programa «{self.scheme}».")
        target = ["-H", f"unix://{self.path}"] if self.scheme == "docker" else []
        return [self.scheme, *target, "exec", "-it", uuid, "sh", "-c",
                "command -v bash >/dev/null && exec bash || exec sh"]


def available_engines() -> list[str]:
    """Motores con su servicio en marcha y con permiso para usarlos."""
    return [uri for uri in (DOCKER, PODMAN) if os.access(socket_path(uri), os.R_OK | os.W_OK)]
