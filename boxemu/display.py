"""Cómo llegar a la pantalla de una máquina de libvirt: un descriptor si es de este equipo, un túnel SSH si es de otro."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit

from .backend import BackendError
from .i18n import tr
from .virt import libvirt

SSH = ("ssh", "libssh", "libssh2")
EVERYWHERE = ("", "0.0.0.0", "::", "127.0.0.1", "localhost")


def reachable(uri) -> bool:
    """Si la ventana propia sabe llegar a las pantallas de esa conexión."""
    parts = urlsplit(uri)
    way = parts.scheme.partition("+")[2]
    return way in SSH if parts.hostname else way in ("", "unix")


@dataclass(frozen=True)
class Outlet:
    """La salida de pantalla de una máquina encendida."""
    kind: str
    index: int
    target: str  # adónde lleva el túnel, visto desde el servidor: «127.0.0.1:5900» o la ruta de un socket; vacío si no se puede
    password: str = ""


def outlet(xml: str) -> Outlet | None:
    for index, el in enumerate(ET.fromstring(xml).findall("devices/graphics")):
        kind = el.get("type", "")
        if kind not in ("spice", "vnc"):
            continue
        listen = el.find("listen")
        place = listen if listen is not None else el
        target = el.get("socket") or place.get("socket") or ""
        if not target and el.get("port", "-1") not in ("-1", "0"):
            where = place.get("address") or el.get("listen") or ""
            where = "127.0.0.1" if where in EVERYWHERE else f"[{where}]" if ":" in where else where
            target = f"{where}:{el.get('port')}"
        return Outlet(kind, index, target, el.get("passwd", ""))
    return None


def ssh_command(uri, forward) -> list[str]:
    """Con lo mismo que libvirt entiende en la dirección de la conexión."""
    parts, query = urlsplit(uri), {k: v[-1] for k, v in parse_qs(urlsplit(uri).query).items()}
    command = [query.get("command") or "ssh", "-N", "-T", "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
               "-o", "ControlPath=none", "-L", forward]
    if query.get("no_tty") == "1":
        command += ["-o", "BatchMode=yes"]
    if query.get("no_verify") == "1":
        command += ["-o", "StrictHostKeyChecking=no"]
    if query.get("keyfile"):
        command += ["-i", query["keyfile"]]
    if parts.port:
        command += ["-p", str(parts.port)]
    if parts.username:
        command += ["-l", unquote(parts.username)]
    return [*command, "--", parts.hostname]


class Door:
    """prepare() averigua la pantalla de ahora y abre el túnel si hace falta; connect() da cada conexión nueva."""
    PATIENCE = 40  # segundos: puede que ssh pregunte algo

    def __init__(self, host, uuid):
        self.host, self.uuid = host, uuid
        self.outlet: Outlet | None = None
        self._process, self._folder, self._target, self._closed = None, "", "", False

    def prepare(self) -> str:
        """Devuelve la contraseña de la pantalla, o vacío si no tiene."""
        dom = self.host.conn.lookupByUUIDString(self.uuid)
        self.outlet = found = outlet(dom.XMLDesc(0 if self.host.local else libvirt.VIR_DOMAIN_XML_SECURE))
        if not found:
            raise BackendError(tr("This machine has no display."))
        if self.host.local:
            return ""  # libvirt deja pasar sin contraseña
        if not found.target:
            raise BackendError(tr("The display of this machine has no port or only accepts TLS, so it cannot be viewed from another computer over SSH."))
        if not self._alive() or found.target != self._target:
            self._dig(found.target)
        return found.password

    def _alive(self) -> bool:
        return bool(self._process) and self._process.poll() is None

    def _dig(self, target):
        self._fill()
        self._folder, self._target = tempfile.mkdtemp(prefix="boxemu-"), target
        path = os.path.join(self._folder, "s")
        try:
            with open(os.path.join(self._folder, "log"), "w+b") as said:
                self._process = subprocess.Popen(ssh_command(self.host.uri, f"{path}:{target}"), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=said)
                end = time.monotonic() + self.PATIENCE
                while not os.path.exists(path):
                    if self._closed or self._process.poll() is not None or time.monotonic() > end:
                        said.seek(0)
                        reason = said.read().decode(errors="replace").strip()
                        raise BackendError(reason or tr("the other computer did not answer"))
                    time.sleep(0.05)
        except FileNotFoundError:
            self._fill()
            raise BackendError(tr("The program “{scheme}” is missing.", scheme="ssh")) from None
        except BackendError:
            self._fill()
            raise
        if self._closed:  # se cerró la ventana mientras tanto
            self._fill()

    def connect(self) -> socket.socket:
        if self.host.local:
            dom = self.host.conn.lookupByUUIDString(self.uuid)
            return socket.socket(fileno=dom.openGraphicsFD(self.outlet.index, libvirt.VIR_DOMAIN_OPEN_GRAPHICS_SKIPAUTH))
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.connect(os.path.join(self._folder, "s"))
        except OSError as exc:
            sock.close()
            raise BackendError(str(exc)) from None
        return sock

    def _fill(self):
        if self._process:
            if self._process.poll() is None:
                self._process.terminate()
            self._process.wait()
        if self._folder:
            shutil.rmtree(self._folder, ignore_errors=True)
        self._process, self._folder, self._target = None, "", ""

    def close(self):
        self._closed = True
        self._fill()
