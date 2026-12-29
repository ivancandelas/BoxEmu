"""Máquinas y contenedores LXC de un servidor o clúster Proxmox VE, por su API. Sin Qt.

La conexión es `proxmox://usuario@reino!token@servidor:8006`. El secreto del token va en el llavero del sistema y nunca
en la configuración de BoxEmu. Si una autoridad conocida no firma el certificado, solo se acepta el que el usuario aprobó.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from urllib.parse import quote, urlencode, urlsplit

from . import launcher, vnc
from .backend import OFF, PAUSED, RUNNING, SAVED, BackendError
from .domxml import guess_os
from .external import External
from .i18n import decimal, tr
from .proxmox_manage import CREATE, NEEDS, Manage
from .trash import default_path
from .usage import Load

if sys.platform == "win32":
    from . import windows as keychain
elif sys.platform == "darwin":
    from . import macos as keychain
else:
    keychain = None

SCHEME, PORT = "proxmox", 8006
TOKEN = re.compile(r"[^\s:/@!]+@[A-Za-z][\w.-]*![A-Za-z][\w.-]*")
POWER, CONSOLE = "VM.PowerMgmt", "VM.Console"
PRIVILEGES = "VM.Audit VM.PowerMgmt VM.Console Sys.Audit"
MANAGE = (f"{PRIVILEGES} VM.Snapshot VM.Backup VM.Clone VM.Allocate VM.Config.CPU VM.Config.Memory VM.Config.Disk VM.Config.CDROM "
          "VM.Config.Network VM.Config.Options VM.Config.HWType Datastore.Audit Datastore.AllocateSpace SDN.Use")
_DISK = re.compile(r"(ide|sata|scsi|virtio|efidisk|tpmstate|mp)\d+|rootfs")
_OS = {"l24": "linux", "l26": "linux", "win11": "win11", "win10": "win10", "win8": "win7", "win7": "win7", "wvista": "win7",
       "w2k8": "win7", "w2k3": "winxp", "w2k": "winxp", "wxp": "winxp"}
# Sys.Audit deja leer los procesadores de cada nodo y las tareas de otros. Quien solo quiera ver y encender puede dejar PRIVILEGES.
SETUP = f"""pveum role add BoxEmu --privs "{MANAGE}"
pveum user add boxemu@pve
pveum acl modify / --users boxemu@pve --roles BoxEmu
pveum user token add boxemu@pve app --privsep 0"""


class Gone(BackendError):
    """La máquina se borró."""


def is_proxmox(uri: str) -> bool:
    return uri.startswith(f"{SCHEME}://")


def make_uri(server: str, token: str) -> str:
    """De lo que se escribe en la ventana; el servidor puede venir copiado del navegador."""
    server, token = server.strip(), token.strip()
    try:
        parts = urlsplit(server if "://" in server else f"https://{server}")
        host, port = parts.hostname, parts.port or PORT
    except ValueError:
        host = None
    if not host or parts.username or re.search(r"\s", server):
        raise BackendError(tr("Type the address of the server, for example 192.168.1.10 or pve.example.com."))
    if not TOKEN.fullmatch(token):
        raise BackendError(tr("The token ID looks like user@pve!name."))
    return f"{SCHEME}://{token}@{f'[{host}]' if ':' in host else host}:{port}"


def address(uri: str) -> tuple[str, int]:
    parts = urlsplit(uri)
    return parts.hostname or "", parts.port or PORT


def label(uri: str) -> str:
    host, port = address(uri)
    return f"Proxmox — {host}" + (f":{port}" if port != PORT else "")


# --- Certificado aprobado -----------------------------------------------------------------
def _pins_path():
    return default_path().with_name("proxmox.json")


def _pins() -> dict:
    try:
        data = json.loads(_pins_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def approved(uri) -> str:
    """La huella que se aprobó; vacía si no hizo falta."""
    return _pins().get(uri, "")


def _save_pin(uri, value):
    pins = {k: v for k, v in _pins().items() if k != uri} | ({uri: value} if value else {})
    path = _pins_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(pins, indent=1))


def _digest(cert: bytes) -> str:
    return ":".join(re.findall("..", hashlib.sha256(cert).hexdigest().upper()))


def _any_certificate() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    return context


def certificate(uri: str) -> tuple[str, bool]:
    """(huella SHA-256, si el sistema ya confía en él). No envía el token."""
    trusted = True
    for context in (ssl.create_default_context(), _any_certificate()):
        try:
            with socket.create_connection(address(uri), 10) as raw, context.wrap_socket(raw, server_hostname=address(uri)[0]) as safe:
                return _digest(safe.getpeercert(True)), trusted
        except ssl.SSLCertVerificationError:
            trusted = False
        except (OSError, ValueError) as exc:
            raise BackendError(_unreachable(uri, exc)) from None
    raise BackendError(tr("The certificate of the server could not be read."))


def _unreachable(uri, exc) -> str:
    host, port = address(uri)
    if isinstance(exc, TimeoutError):
        return tr("{server} is not answering on port {port}.", server=host, port=port)
    return tr("Could not reach {server} on port {port}: {error}", server=host, port=port,
              error=getattr(exc, "strerror", None) or str(exc))


class _Pinned(http.client.HTTPSConnection):
    """Comprueba la huella al conectar, antes de enviar nada."""

    def __init__(self, host, port, pin, timeout):
        super().__init__(host, port, timeout=timeout, context=_any_certificate())
        self._pin = pin

    def connect(self):
        super().connect()
        if _digest(self.sock.getpeercert(True)) != self._pin:
            self.close()
            raise BackendError(tr("The certificate of the server changed. If you renewed it, add the connection again to accept the "
                                  "new one; if not, someone may be impersonating the server."))


# --- Secreto del token --------------------------------------------------------------------
_secrets: dict[str, tuple[float, str]] = {}  # uri → (hasta cuándo vale, secreto)
_secrets_lock = threading.Lock()
_loose: set[str] = set()  # los que no se pudieron guardar en el llavero


def _keyring():
    """(biblioteca, esquema) del llavero del escritorio: GNOME Keyring, KWallet o KeePassXC."""
    import gi
    gi.require_version("Secret", "1")
    from gi.repository import Secret
    return Secret, Secret.Schema.new("io.github.boxemu.Proxmox", Secret.SchemaFlags.NONE, {"uri": Secret.SchemaAttributeType.STRING})


def _entry(uri) -> str:
    return "BoxEmu " + uri


def save_secret(uri, secret) -> bool:
    """False si no hay llavero: entonces solo se recuerda hasta cerrar BoxEmu."""
    with _secrets_lock:
        _secrets[uri] = (float("inf"), secret)
    try:
        if keychain:
            kept = keychain.save_secret(_entry(uri), secret)
        else:
            library, schema = _keyring()
            kept = library.password_store_sync(schema, {"uri": uri}, library.COLLECTION_DEFAULT, f"BoxEmu — {label(uri)}", secret, None)
    except Exception:  # sin la biblioteca, sin servicio o el usuario no lo desbloqueó
        kept = False
    (_loose.discard if kept else _loose.add)(uri)
    return kept


def lend_secret(uri) -> str:
    """La ventana de la máquina es otro proceso. Si el secreto no está en el llavero, se le deja en un archivo que solo lee este
    usuario y que ella borra al leerlo; vacío si no hace falta."""
    if uri not in _loose:
        return ""
    handle, path = tempfile.mkstemp(prefix="boxemu-", dir=os.environ.get("XDG_RUNTIME_DIR") or None)
    with os.fdopen(handle, "w") as file:
        file.write(secret_of(uri))
    return path


def borrow_secret(path) -> str:
    try:
        with open(path) as file:
            return file.read()
    except OSError:
        return ""
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def secret_of(uri) -> str:
    with _secrets_lock:  # una sola petición de desbloqueo aunque pregunten varios hilos
        until, secret = _secrets.get(uri, (0, ""))
        if time.monotonic() < until:
            return secret
        try:
            if keychain:
                secret = keychain.read_secret(_entry(uri))
            else:
                library, schema = _keyring()
                secret = library.password_lookup_sync(schema, {"uri": uri}, None) or ""
        except Exception:
            secret = ""
        # Si no está, no se insiste en cada sondeo: pediría desbloquear el llavero una y otra vez.
        _secrets[uri] = (float("inf") if secret else time.monotonic() + 60, secret)
        return secret


def remember(uri, secret, pin="") -> bool:
    _save_pin(uri, pin)
    return save_secret(uri, secret)


def forget(uri):
    """Al quitar la conexión no queda nada de ella en este equipo."""
    _save_pin(uri, "")
    with _secrets_lock:
        _secrets.pop(uri, None)
        _loose.discard(uri)
    try:
        if keychain:
            return keychain.forget_secret(_entry(uri))
        library, schema = _keyring()
        library.password_clear_sync(schema, {"uri": uri}, None)
    except Exception:
        pass


# --- Máquinas -----------------------------------------------------------------------------
@dataclass(frozen=True)
class Devices:
    """Lo que la ventana de la máquina pregunta de su configuración."""
    usb_slots: int = 0  # puertos USB de tipo SPICE

    disks = nics = shares = ()
    efi = False
    memory = 0


@dataclass(frozen=True)
class Guest(External):
    node: str = ""
    container: bool = False
    max_memory: int = 0  # bytes
    config: Devices = Devices()
    spice: bool = False  # solo se sabe encendida

    ports = networks = mounts = ()
    previews = False  # Proxmox no da la imagen de la pantalla ni el texto de la consola
    image = service = ""

    @property
    def is_container(self):
        return self.container

    @property
    def page(self) -> str:
        """Su sitio en la página de Proxmox, que pide iniciar sesión."""
        host, port = address(self.uri)
        return f"https://{f'[{host}]' if ':' in host else host}:{port}/#v1:0:={'lxc' if self.container else 'qemu'}%2F{self.uuid}"


def _size(number) -> str:
    return decimal(f"{number / 2**30:.1f} GB") if number >= 2**30 else f"{number / 2**20:.0f} MB"


def _options(text) -> dict[str, str]:
    """«virtio=BC:24:11:…,bridge=vmbr0» → diccionario; lo que va sin nombre queda en «»."""
    return {k if eq else "": v if eq else k for k, eq, v in (p.partition("=") for p in str(text).split(","))}


def describe(uri, data: dict, config: dict, allowed=("start", "pause", "shutdown", "reset", "poweroff", "show")) -> Guest:
    """data: una entrada de /cluster/resources. config: su configuración, o vacío si no se pudo leer."""
    box, template = data["type"] == "lxc", bool(data.get("template"))
    state = RUNNING if data.get("status") == "running" else SAVED if data.get("lock") == "suspended" else OFF
    if data.get("qmpstatus") in ("paused", "suspended"):  # suspended: el sistema se durmió; se despierta igual
        state = PAUSED
    os_type = config.get("ostype", "")
    general = [(tr("Name"), data.get("name") or str(data["vmid"])), (tr("Type"), tr("Proxmox container (LXC)") if box else tr("Proxmox machine")),
               ("ID", str(data["vmid"])), (tr("Node"), data["node"])]
    if template:
        general.append((tr("Template"), tr("It is used to create others; it cannot be started.")))
    if data.get("status") == "unknown":
        general.append((tr("Status"), tr("Unknown: its node is not responding.")))
    system = [(tr("Base memory"), _size(data.get("maxmem", 0))), (tr("Processors"), f"{data.get('maxcpu', 0):g}")]
    if not box and config:
        system.append((tr("Firmware"), "UEFI" if config.get("bios") == "ovmf" else "BIOS"))
    disks, nics = [], []
    for key, value in sorted(config.items()):
        if _DISK.fullmatch(key):
            options = _options(value)
            if options.get("", "none") != "none":
                disks.append((key, options[""] + (f" ({options['size']})" if "size" in options else "")))
        elif re.fullmatch(r"net\d+", key):
            options = _options(value)
            nics.append((options.get("name", key), " · ".join(filter(None, (options.get("bridge"), options.get("ip"))))))
    blocks = [("general", tr("General"), tuple(general)), ("system", tr("System"), tuple(system))]
    if config:
        blocks += [("storage", tr("Storage"), tuple(disks) or (("", tr("No disks")),)),
                   ("network", tr("Network"), tuple(nics) or (("", tr("No adapters")),))]
    known = os_type if box else _OS.get(os_type, "")
    can = () if data.get("status") == "unknown" else set(allowed) & {"clone", "delete", "settings", "backups"} if template else set(allowed) - ({"pause"} if box else set())
    return Guest(uri, str(data["vmid"]), data.get("name") or str(data["vmid"]), state, SCHEME,
                 "linux" if box else known or guess_os(data.get("name", "")) or "other", frozenset(can), tuple(blocks),
                 node=data["node"], container=box, max_memory=data.get("maxmem", 0),
                 spice=bool(data.get("spice")), config=Devices(sum(1 for k, v in config.items() if re.fullmatch(r"usb\d+", k) and "spice" in str(v))))


class ProxmoxHost(Manage):
    can_make = False  # si el token puede crear máquinas
    can_create = can_import = session = can_network = local = False
    by_ticket = True  # la pantalla se abre con un pase de un solo uso, no con libvirt
    limits = cpus = None
    interval = 3  # sondeos de la ventana entre consultas: el servidor renueva sus datos cada 10 s
    AGE = 60  # segundos antes de volver a leer una configuración
    PAUSES = 20  # segundos entre consultas de cuáles están en pausa: hacen trabajar más al servidor
    BATCH = 5  # cuántas ya conocidas se releen por consulta

    def __init__(self, uri: str, secret="", pin=None):
        self.uri, (self.host, self.port) = uri, address(uri)
        self.token = uri.partition("://")[2].rpartition("@")[0]
        self._secret, self._pin = secret, pin
        self._lock = threading.Lock()
        self._resources: tuple[float, list] = (0, [])
        self._configs: dict[str, tuple[float, dict]] = {}
        self._asleep: dict[str, tuple[float, dict]] = {}  # nodo → cuándo se miró, {máquina: qmpstatus}
        self._watch: dict[str, float] = {}  # lo que se acaba de encender o apagar → hasta cuándo preguntar por ello
        self._totals: dict[str, tuple] = {}  # uuid → (cuándo cambió, totales, velocidades)
        self._can: tuple[float, tuple] = (0, ())

    # --- API --------------------------------------------------------------------------
    def _connect(self, patience=20):
        pin = _pins().get(self.uri) if self._pin is None else self._pin
        return _Pinned(self.host, self.port, pin, patience) if pin else \
            http.client.HTTPSConnection(self.host, self.port, timeout=patience, context=ssl.create_default_context())

    def _request(self, method, path, conn=None, **values):
        """conn: para varias consultas seguidas por la misma conexión."""
        secret = self._secret or secret_of(self.uri)
        if not secret:
            raise BackendError(tr("The secret of the token is not in the keyring. Add the connection again to type it."))
        own, body = conn or self._connect(), urlencode(values)
        where = f"/api2/json{path}" + (f"?{body}" if body and method in ("GET", "DELETE") else "")
        headers = {"Authorization": f"PVEAPIToken={self.token}={secret}"}
        sent = body if method in ("POST", "PUT") else None
        if sent is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            own.request(method, where, sent, headers)
            answer = own.getresponse()
            data = answer.read()
        except ssl.SSLCertVerificationError:
            raise BackendError(tr("The certificate of the server is not trusted. Add the connection again to review it.")) from None
        except (OSError, http.client.HTTPException) as exc:
            raise BackendError(_unreachable(self.uri, exc)) from None
        finally:
            if not conn:
                own.close()
        if answer.status >= 400:
            raise BackendError(self._problem(answer, data))
        try:
            return json.loads(data)["data"]
        except (ValueError, KeyError, TypeError):
            raise BackendError(tr("The answer is not from a Proxmox VE server.")) from None

    @staticmethod
    def _problem(answer, data) -> str:
        if answer.status == 401:
            return tr("Proxmox did not accept the token: check its ID and its secret, and that it has not expired.")
        try:
            found = json.loads(data)
            text = " ".join([str(found.get("message") or answer.reason or "").strip(),
                             *(f"{k}: {v}".strip() for k, v in (found.get("errors") or {}).items())])
        except (ValueError, AttributeError):
            text = answer.reason or ""
        if answer.status == 403:
            return tr("The token does not have permission for this. {detail}", detail=text).strip()
        return text or tr("Error {status}", status=answer.status)

    def _path(self, guest: Guest, rest="") -> str:
        return f"/nodes/{quote(guest.node, safe='')}/{'lxc' if guest.container else 'qemu'}/{guest.uuid}{rest}"

    # --- Consulta ---------------------------------------------------------------------
    def check(self) -> str:
        """Al añadir la conexión: comprueba el token. Devuelve un aviso si no verá nada."""
        self._request("GET", "/version")
        granted = self._request("GET", "/access/permissions") or {}
        if not any("VM.Audit" in privileges for privileges in granted.values()):
            return tr("The token works, but it has no permission to see machines. If it was created with “Privilege separation”, give "
                      "the token its own permissions.")
        return ""

    def _allowed(self, conn) -> tuple:
        """Con un token de solo lectura no se ofrecen las acciones. Los permisos por máquina los decide el servidor."""
        when, allowed = self._can
        if not when or time.monotonic() - when > self.AGE:
            granted = self._request("GET", "/access/permissions", conn) or {}
            has = {name for privileges in granted.values() for name in privileges}
            # Quien solo puede encender también ve el botón: al usarlo se le explica qué permiso falta.
            allowed = ("start", "pause", "shutdown", "reset", "poweroff", "show") if POWER in has else ("show",) if CONSOLE in has else ()
            allowed += tuple(action for action, needed in NEEDS.items() if needed <= has)
            self.can_make = CREATE <= has
            self._can = time.monotonic(), allowed
        return allowed

    def _load_configs(self, conn, guests):
        now, known = time.monotonic(), self._configs
        for uuid in known.keys() - {str(g["vmid"]) for g in guests}:
            del known[uuid]
        old = sorted((g for g in guests if str(g["vmid"]) in known and now - known[str(g["vmid"])][0] > self.AGE),
                     key=lambda g: known[str(g["vmid"])][0])
        for g in [g for g in guests if str(g["vmid"]) not in known] + old[:self.BATCH]:
            if g.get("status") == "unknown":
                continue
            uuid = str(g["vmid"])
            try:
                found = self._request("GET", f"/nodes/{quote(g['node'], safe='')}/{g['type']}/{uuid}/config", conn)
            except BackendError:  # se borró, o su nodo no responde: se queda lo que se sabía
                found = known.get(uuid, (0, {}))[1]
                conn.close()
            known[uuid] = now, found

    def list_vms(self) -> list[Guest]:
        with self._lock:
            conn = self._connect()
            try:
                found = self._request("GET", "/cluster/resources", conn)
                guests = [r for r in found if r["type"] in ("qemu", "lxc")]
                self._find_paused(conn, guests)
                self._refresh_watched(conn, guests)
                self._load_configs(conn, guests)
                allowed = self._allowed(conn)
            finally:
                conn.close()
            self._resources = time.monotonic(), found
        return sorted((describe(self.uri, g, self._configs.get(str(g["vmid"]), (0, {}))[1], allowed) for g in guests),
                      key=lambda g: g.name.lower())

    def _find_paused(self, conn, guests):
        """El resumen del clúster da por encendida la que está en pausa: lo dice la lista completa de cada nodo."""
        now = time.monotonic()
        running = [g for g in guests if g["type"] == "qemu" and g.get("status") == "running"]
        for node in {g["node"] for g in running}:
            if node not in self._asleep or now - self._asleep[node][0] > self.PAUSES:
                try:
                    found = self._request("GET", f"/nodes/{quote(node, safe='')}/qemu", conn, full=1) or []
                except BackendError:  # el nodo no responde: se ven encendidas, como dice el resumen
                    found = []
                    conn.close()
                self._asleep[node] = now, {str(v["vmid"]): v.get("qmpstatus") for v in found}
        for g in running:
            if state := self._asleep[g["node"]][1].get(str(g["vmid"])):
                g["qmpstatus"] = state

    def _refresh_watched(self, conn, guests):
        """El resumen del clúster va hasta 10 s atrasado: lo que se acaba de tocar se pregunta aparte."""
        now = time.monotonic()
        self._watch = {k: until for k, until in self._watch.items() if until > now}
        for g in guests:
            if str(g["vmid"]) in self._watch:
                try:
                    fresh = self._request("GET", f"/nodes/{quote(g['node'], safe='')}/{g['type']}/{g['vmid']}/status/current", conn)
                    g.pop("lock", None)
                    g.pop("qmpstatus", None)
                    g.update({k: fresh[k] for k in ("status", "qmpstatus", "lock", "name", "maxmem") if k in fresh})
                    if g["node"] in self._asleep:  # que al dejar de vigilarla no vuelva lo de antes
                        self._asleep[g["node"]][1][str(g["vmid"])] = g.get("qmpstatus")
                    g["maxcpu"] = fresh.get("cpus", g.get("maxcpu", 0))
                except BackendError:
                    conn.close()

    def get(self, uuid) -> Guest:
        """Siempre se vuelve a consultar: pudo pasar a otro nodo."""
        found = next((g for g in self._request("GET", "/cluster/resources", type="vm") if str(g.get("vmid")) == uuid), None)
        if not found:
            raise Gone(tr("The machine no longer exists."))
        return describe(self.uri, found, {})

    # --- Pantalla ---------------------------------------------------------------------
    def look(self, uuid, known: Guest | None = None) -> Guest:
        """Estado al momento, para la ventana de la máquina: el resumen del clúster va atrasado. known: lo último que se supo."""
        guest = known or self.get(uuid)
        try:
            now = self._request("GET", self._path(guest, "/status/current"))
        except BackendError:
            if not known:
                raise
            return self.look(uuid)  # se borró o pasó a otro nodo
        if uuid not in self._configs:
            self._configs[uuid] = time.monotonic(), self._request("GET", self._path(guest, "/config"))
        return describe(self.uri, {**now, "type": "lxc" if guest.container else "qemu", "vmid": int(uuid), "node": guest.node,
                                   "maxcpu": now.get("cpus", 0)}, self._configs[uuid][1])

    def window_command(self, uuid) -> list[str]:
        """Orden que abre la pantalla, o la consola de un contenedor."""
        lent = lend_secret(self.uri)
        return launcher.command("qtviewer", "-c", self.uri, *(("--secret-file", lent) if lent else ()), uuid, detached=True)

    def ticket(self, guest: Guest) -> dict:
        """Pase para conectarse a la pantalla SPICE: vale unos segundos. Se entra por el mismo servidor de la conexión."""
        return self._pass(guest, "/spiceproxy", proxy=self.host)

    def vnc(self, guest: Guest) -> tuple:
        """La pantalla de las que no usan SPICE, por el mismo puerto que lo demás: (conexión abierta, contraseña, lo ya recibido)."""
        given = self._pass(guest, "/vncproxy", websocket=1)
        conn = self._connect()
        try:
            conn.connect()  # aquí se comprueba el certificado
            query = urlencode({"port": given["port"], "vncticket": given["ticket"]})
            extra = vnc.upgrade(conn.sock, f"{self.host}:{self.port}", f"/api2/json{self._path(guest, '/vncwebsocket')}?{query}",
                                {"Authorization": f"PVEAPIToken={self.token}={self._secret or secret_of(self.uri)}"})
            return conn.sock, given.get("password") or given["ticket"], extra
        except (OSError, vnc.VncError) as exc:
            conn.close()
            raise BackendError(_unreachable(self.uri, exc) if isinstance(exc, OSError) else
                               tr("Could not open the display: {exc}", exc=exc)) from None

    def _pass(self, guest, what, **values) -> dict:
        try:
            return self._request("POST", self._path(guest, what), **values)
        except BackendError as exc:
            if CONSOLE not in str(exc):
                raise
            raise BackendError(tr("The token cannot open displays: it lacks the VM.Console privilege. If you created the BoxEmu role, run "
                                  "this on the server:") + f'\n\npveum role modify BoxEmu --privs "{PRIVILEGES}"') from None

    def processors(self) -> int:
        return 1

    def loads(self) -> dict[str, Load]:
        """Proxmox ya da el uso de procesador; las velocidades salen de comparar totales, que cambian cada 10 s."""
        with self._lock:
            when, resources = self._resources
        nodes = {r["node"]: r.get("maxcpu") for r in resources if r["type"] == "node"}
        found = {}
        for r in resources:
            if r["type"] not in ("qemu", "lxc") or r.get("status") != "running":
                continue
            uuid, own = str(r["vmid"]), r.get("maxcpu") or 1
            # Como en lo demás, parte de todo el servidor. Sin permiso para verlo, parte de lo que tiene asignado.
            used = max(0, r.get("cpu", 0))  # recién encendida, Proxmox puede dar un negativo
            cpu = 100 * used * own / (nodes.get(r["node"]) or own)
            totals = tuple(r.get(k, 0) for k in ("diskread", "diskwrite", "netin", "netout"))
            then, before, rates = self._totals.get(uuid, (when, totals, None))
            if totals != before and when > then:
                rates = tuple((a - b) / (when - then) for a, b in zip(totals, before)) if all(a >= b for a, b in zip(totals, before)) else None
                then = when
            elif when - then > 25:  # dos renovaciones sin cambios: no hay actividad
                rates, then = (0.0,) * 4, when
            self._totals[uuid] = then, totals, rates
            found[uuid] = Load(min(100.0, cpu), r.get("mem", 0), rates and rates[:2], rates and rates[2:])
        self._totals = {k: v for k, v in self._totals.items() if k in found}
        return found

    def log_text(self, vm, lines=50) -> str:
        """Las últimas tareas de esa máquina en su nodo."""
        tasks = self._request("GET", f"/nodes/{quote(vm.node, safe='')}/tasks", vmid=vm.uuid, limit=lines)
        going = tr("In progress")
        rows = [f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t['starttime']))}  {t['type']:<14} {t['user']:<24} {t.get('status') or going}"
                for t in reversed(tasks)]
        return "\n".join(rows) or tr("There are no tasks of this machine, or the token cannot see those of others (Sys.Audit).")

    # --- Operaciones ------------------------------------------------------------------
    def _do(self, uuid, action, patience, watch=30, **values):
        guest = self.get(uuid)
        task = self._request("POST", self._path(guest, f"/status/{action}"), **values)
        self._watch[uuid] = time.monotonic() + watch
        self._follow(task, patience=patience)

    def _why(self, path) -> list[str]:
        """«startup for container '101' failed» no dice la causa: está en el registro de la tarea."""
        try:
            lines = [line.get("t", "") for line in self._request("GET", f"{path}/log", limit=200)]
        except BackendError:
            return []
        return [line for line in lines if line.strip() and not line.startswith("TASK ")][-4:]

    def start(self, uuid, window=False) -> list[str]:
        self._do(uuid, "resume" if self.look(uuid).state == PAUSED else "start", 120)
        return []

    def pause(self, uuid):
        self._do(uuid, "suspend", 30)  # sin «todisk»: se queda en la memoria del servidor

    def shutdown(self, uuid):
        """Se le pide al sistema y puede tardar minutos: no se espera, para poder forzar el apagado mientras."""
        self._do(uuid, "shutdown", 4, watch=200)

    def reset(self, uuid):
        """Las máquinas, como su botón de reinicio; un contenedor no lo tiene y se reinicia en orden."""
        if self.get(uuid).container:
            self._do(uuid, "reboot", 90)
        else:
            self._do(uuid, "reset", 30)

    def power_off(self, uuid):
        try:
            self._do(uuid, "stop", 60, **{"overrule-shutdown": 1})  # si no, esperaría al apagado que ya está en marcha
        except BackendError as exc:
            if "overrule-shutdown" not in str(exc):
                raise
            self._do(uuid, "stop", 60)  # Proxmox anterior, que no conoce la opción
