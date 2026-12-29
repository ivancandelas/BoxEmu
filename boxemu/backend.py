"""Operaciones sobre libvirt. Sin Qt; todas las llamadas pueden bloquear."""
from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from . import autoinstall, autosnap, disks, exporter, firmware, importer, networks, versions, virt
from .advice import Machine
from .domxml import ARCHES, PRESETS, Disk, DomainConfig, Nic, SharedFolder, new_domain
from .i18n import tr
from .unattended import Answers, build_iso, write_iso
from .usage import Counters
from .virt import libvirt, libvirt_qemu

libvirt.registerErrorHandler(lambda *_: None, None)  # los errores llegan como excepciones

SESSION, SYSTEM = "qemu:///session", "qemu:///system"
SESSION_POOL = "boxemu"
SESSION_DIR = Path.home() / "BoxEmu VMs"

RUNNING, PAUSED, OFF, SAVED, STOPPING, CRASHED = (
    "running", "paused", "off", "saved", "stopping", "crashed")
_STATES = {
    libvirt.VIR_DOMAIN_RUNNING: RUNNING, libvirt.VIR_DOMAIN_BLOCKED: RUNNING,
    libvirt.VIR_DOMAIN_PAUSED: PAUSED, libvirt.VIR_DOMAIN_PMSUSPENDED: PAUSED,
    libvirt.VIR_DOMAIN_SHUTDOWN: STOPPING, libvirt.VIR_DOMAIN_CRASHED: CRASHED,
}


STATE_TEXT = {RUNNING: tr("Running"), PAUSED: tr("Paused"), OFF: tr("Powered off"), SAVED: tr("Saved"),
              STOPPING: tr("Shutting down"), CRASHED: tr("Crashed")}


class BackendError(Exception):
    pass


class Space(dict):
    """{ubicación: GiB libres}, con la carpeta de cada una y el disco del equipo en el que está."""

    def __init__(self, *args):
        super().__init__(*args)
        self.folders: dict[str, str] = {}
        self.drives: dict[str, str] = {}


def read_tail(path, size=200_000) -> str:
    """El final de un registro, sin leerlo entero: se consulta cada pocos segundos."""
    with open(path, "rb") as file:
        end = file.seek(0, os.SEEK_END)
        file.seek(max(0, end - size))
        data = file.read(size)
    return (data.split(b"\n", 1)[-1] if end > size else data).decode(errors="replace")


@dataclass(frozen=True)
class VM:
    uri: str
    uuid: str
    name: str
    state: str
    xml: str
    snapshots: int

    @property
    def key(self):
        return self.uri, self.uuid

    @property
    def active(self):
        return self.state in (RUNNING, PAUSED, STOPPING)

    is_container = False
    can = None  # lo decide el estado; otros adaptadores lo limitan

    @property
    def os_id(self) -> str:
        return self.config.os_id

    @property
    def text(self) -> str:
        return STATE_TEXT[self.state]

    @property
    def kind(self) -> str:
        """kvm | qemu | lxc | xen | bhyve…"""
        return self.config.root.get("type", "")

    @property
    def group(self) -> str:
        return self.config.group

    @property
    def is_qemu(self) -> bool:
        return self.config.is_qemu

    @property
    def has_forwards(self) -> bool:
        return any(n.forwards for n in self.config.nics)

    @property
    def config(self):
        return DomainConfig(self.xml)


@dataclass(frozen=True)
class Snapshot:
    name: str
    parent: str
    description: str
    created: int
    state: str
    current: bool
    boot: bool = False  # guarda también el arranque UEFI
    title: str = ""  # el que escribió la persona; name es el que admite libvirt


@dataclass(frozen=True)
class NewVM:
    name: str
    os_id: str
    memory: int
    cpus: int
    disk_gib: int  # 0 = sin disco
    iso: str = ""
    efi: bool = False
    pool: str = ""  # vacío = el predeterminado de la conexión
    virt: str = "kvm"  # kvm | qemu (emulación pura)
    arch: str = "x86_64"
    osinfo: str = ""  # identificador de osinfo-db, si se reconoció la ISO
    answers: Answers | autoinstall.LinuxAnswers | None = None  # instalación desatendida
    own_disk: disks.DiskInfo | None = None  # un disco que ya existe
    copy_disk: bool = True  # con own_disk: usar una copia, sin tocar el original
    grow_gib: int = 0  # con copy_disk: ampliar la copia hasta este tamaño


@dataclass(frozen=True)
class GuestTools:
    spice: bool  # spice-vdagent: portapapeles y resolución
    agent: bool  # qemu-guest-agent: apagado ordenado e IP
    ips: tuple[str, ...]


VIRTIO_WIN_URL = ("https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/"
                  "stable-virtio/virtio-win.iso")
# Las últimas para XP y 7: el disco virtio-win de hoy ya no trae sus controladores.
OLD_TOOLS_URL = ("https://www.spice-space.org/download/windows/spice-guest-tools/spice-guest-tools-0.141/"
                 "spice-guest-tools-0.141.exe")
OLD_TOOLS_SIZE, OLD_TOOLS_SHA256 = 10136459, "b5be0754802bcd7f7fe0ccdb877f8a6224ba13a2af7d84eb087a89b3b0237da2"
TOOLS_COMMANDS = {
    "Ubuntu, Debian, Mint": "sudo apt install spice-vdagent qemu-guest-agent",
    "Fedora, RHEL": "sudo dnf install spice-vdagent qemu-guest-agent",
    "Arch, Manjaro": "sudo pacman -S spice-vdagent qemu-guest-agent",
    "openSUSE": "sudo zypper install spice-vdagent qemu-guest-agent",
}


def explain(exc: Exception) -> str:
    """Mensaje legible, con una pista en los fallos más comunes."""
    text = str(exc)
    if "Permission denied" in text and "/home" in text:
        text += (tr("\n\nHint: on the system connection QEMU runs as another user and cannot read your home folder. "
                    "Move the file to /var/lib/libvirt/images or create the machine on the user connection."))
    return text


TITLE = "BoxEmu: "


def _snapshot_id(title, used=()) -> str:
    """Nombre para libvirt. Desde la 10.9, con la máquina encendida no admite espacios, acentos ni otros alfabetos."""
    text = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_")[:60]
    text = text if text[:1].isalpha() else f"s{text}"
    name, n = text, 1
    while name in used:
        n += 1
        name = f"{text}_{n}"
    return name


def _split_title(snap) -> tuple[str, str]:
    """(nombre que se ve, descripción). El que no cabe en libvirt va en la primera línea de la descripción."""
    description = ET.fromstring(snap.getXMLDesc()).findtext("description", "")
    first, _, rest = description.partition("\n")
    return (first[len(TITLE):], rest) if first.startswith(TITLE) else (snap.getName(), description)


def _is_external(snap) -> bool:
    return any(d.get("snapshot") == "external" for d in ET.fromstring(snap.getXMLDesc()).iterfind("disks/disk"))


def _disk_files(domain) -> dict[str, str]:
    return {d.find("target").get("dev"): d.find("source").get("file", "")
            for d in domain.iterfind("devices/disk") if d.find("source") is not None}


def _optional(query) -> int:
    """Consulta que no todos los hipervisores implementan (LXC, bhyve…)."""
    try:
        return query()
    except libvirt.libvirtError as exc:
        if exc.get_error_code() == libvirt.VIR_ERR_NO_SUPPORT:
            return 0
        raise


def _retry_if_gone(query):
    """Repite una consulta si otro programa quitó una máquina o un pool a la mitad."""
    codes = (libvirt.VIR_ERR_NO_DOMAIN, libvirt.VIR_ERR_NO_DOMAIN_SNAPSHOT,
             libvirt.VIR_ERR_NO_STORAGE_POOL, libvirt.VIR_ERR_NO_STORAGE_VOL)

    @functools.wraps(query)
    def wrapper(*args, **kwargs):
        for attempt in range(8):
            try:
                return query(*args, **kwargs)
            except libvirt.libvirtError as exc:
                stopped = exc.get_error_code() == libvirt.VIR_ERR_OPERATION_INVALID and "storage pool" in str(exc)
                if not (stopped or exc.get_error_code() in codes) or attempt == 7:
                    raise
                time.sleep(0.1)
    return wrapper


@contextmanager
def _watching(look):
    """Llama a look() varias veces por segundo mientras libvirt está ocupado en otra llamada."""
    end = threading.Event()

    def loop():
        while not end.wait(0.3):
            try:
                look()
            except libvirt.libvirtError:
                pass  # aún no empieza o ya terminó
    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    try:
        yield
    finally:
        end.set()
        thread.join()


def accel3d_limit(cfg: DomainConfig) -> str:
    """QEMU no sabe guardar lo que hay en la gráfica."""
    return tr("With 3D acceleration, the state cannot be saved and snapshots cannot be taken while the machine is running. Shut "
              "it down first, or turn off 3D acceleration in Settings → Display.") if cfg.accel3d else ""


class Host:
    """Una conexión de libvirt."""

    def __init__(self, uri: str):
        self.uri = uri
        self._conn = None
        self._forward_lock = threading.Lock()
        self._libvirt: tuple[int, int] | None = None
        self.cpus: dict | None = None  # reparto con VirtualBox; ver coexist.py
        self.picture_node = lambda: ""  # gráfica con la que se puede ver la imagen sin copiarla; la pone la ventana
        self.plans: autosnap.Plans | None = None  # instantáneas automáticas; las pone la ventana
        self.limits: Machine | None = None  # se consulta con el primer sondeo

    @property
    def session(self) -> bool:
        return urlsplit(self.uri).path == "/session"

    @property
    def local(self) -> bool:
        parts = urlsplit(self.uri)
        return not parts.hostname and parts.scheme.partition("+")[2] in ("", "unix")

    @property
    def scheme(self) -> str:
        return urlsplit(self.uri).scheme.partition("+")[0]

    @property
    def can_create(self) -> bool:
        """Solo sabemos generar máquinas QEMU; el resto se administra."""
        return self.scheme in ("qemu", "test")

    @property
    def conn(self):
        if self._conn is None or not self._conn.isAlive():
            if not virt.AVAILABLE:
                raise BackendError(tr("This connection needs {package}, which is not installed.", package="python-libvirt"))
            self._conn = libvirt.open(self.uri)
        return self._conn

    def guests(self) -> list[tuple[str, str]]:
        """Pares (arquitectura, kvm|qemu) con los que se puede crear, KVM primero."""
        found = {(g.find("arch").get("name"), d.get("type"))
                 for g in ET.fromstring(self.conn.getCapabilities()).findall("guest")
                 if g.findtext("os_type") == "hvm" for d in g.findall("arch/domain")}
        found = {g for g in found if g[0] == "x86_64" or g[0] in ARCHES and self._has_efi(*g)}
        return sorted(found, key=lambda g: (g[1] != "kvm", g[0] != "x86_64", g[0]))

    def _has_efi(self, arch, virt) -> bool:
        """Las placas «virt» no arrancan sin firmware, que suele ir en otro paquete."""
        try:
            caps = self.conn.getDomainCapabilities(None, arch, ARCHES[arch], virt)
        except libvirt.libvirtError:
            return False
        return any(v.text == "efi" for v in
                   ET.fromstring(caps).iterfind("os/enum[@name='firmware']/value"))

    def _dom(self, uuid):
        return self.conn.lookupByUUIDString(uuid)

    # --- Consulta ------------------------------------------------------------
    def list_vms(self) -> list[VM]:
        self.limits = self.limits or Machine(*self.host_limits())
        vms = []
        for dom in self.conn.listAllDomains():
            try:
                vms.append(self._describe(dom))
            except libvirt.libvirtError as exc:
                if exc.get_error_code() != libvirt.VIR_ERR_NO_DOMAIN:
                    raise  # si se borró a mitad del listado, se omite
        return sorted(vms, key=lambda v: v.name.lower())

    def _describe(self, dom) -> VM:
        state = _STATES.get(dom.state()[0], OFF)
        if state == OFF and _optional(dom.hasManagedSaveImage):
            state = SAVED
        return VM(self.uri, dom.UUIDString(), dom.name(), state,
                  dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE), _optional(dom.snapshotNum))

    def get(self, uuid) -> VM:
        return self._describe(self._dom(uuid))

    def networks(self) -> list[str]:
        return sorted(n.name() for n in self.conn.listAllNetworks())

    # --- Gestor de redes ---------------------------------------------------------------
    @property
    def can_network(self) -> bool:
        """Crear redes exige permisos que la conexión de usuario no tiene."""
        return not self.session and self.scheme in ("qemu", "lxc", "xen", "test")

    @_retry_if_gone
    def network_list(self) -> list[networks.Network]:
        users: dict[str, list] = {}
        for dom in self.conn.listAllDomains():
            root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
            for name in {s.get("network") for s in root.iterfind("devices/interface/source") if s.get("network")}:
                users.setdefault(name, []).append((dom.name(), bool(dom.isActive())))
        found = []
        for net in self.conn.listAllNetworks():
            mine = sorted(users.get(net.name(), ()))
            found.append(networks.parse_network(
                self.uri, self._network_xml(net),
                bool(net.isActive()), bool(net.isPersistent() and net.autostart()), [n for n, _ in mine],
                [n for n, on in mine if on]))
        return found

    @staticmethod
    def _network_xml(net) -> str:
        """La configuración guardada; la actual si la red es temporal o el controlador no las distingue."""
        if net.isPersistent():
            try:
                return net.XMLDesc(libvirt.VIR_NETWORK_XML_INACTIVE)
            except libvirt.libvirtError as exc:
                if exc.get_error_code() not in (libvirt.VIR_ERR_INVALID_ARG, libvirt.VIR_ERR_NO_SUPPORT):
                    raise
        return net.XMLDesc()

    def _network(self, uuid) -> tuple:
        info = next((n for n in self.network_list() if n.id == uuid), None)
        if not info:
            raise BackendError(tr("The network no longer exists."))
        return self.conn.networkLookupByUUIDString(uuid), info

    def create_network(self, spec):
        if any(n.name() == spec.name for n in self.conn.listAllNetworks()):
            raise BackendError(tr("A network named “{name}” already exists.", name=spec.name))
        net = self.conn.networkDefineXML(networks.network_xml(spec))
        try:
            net.create()
            net.setAutostart(spec.autostart)
        except libvirt.libvirtError:
            if net.isActive():
                net.destroy()
            net.undefine()  # sin restos si no arranca
            raise

    def edit_network(self, uuid, spec) -> str:
        """Guarda los cambios. Devuelve un aviso si no se pudieron aplicar todavía."""
        net, info = self._network(uuid)
        original = self._network_xml(net)
        changed = networks.network_xml(spec, original)
        if spec.autostart != info.autostart:
            net.setAutostart(spec.autostart)
        if ET.canonicalize(changed) == ET.canonicalize(original):
            return ""
        self.conn.networkDefineXML(changed)
        if not info.active:
            return ""
        if info.running:
            return (tr("The changes were saved. They will apply after you stop and start the network; it is now used "
                       "by {names}.", names=", ".join(info.running)))
        net.destroy()
        try:
            net.create()
        except libvirt.libvirtError:
            self.conn.networkDefineXML(original)
            net.create()  # la anterior sí funcionaba
            raise
        return ""

    def rename_network(self, uuid, new) -> str:
        """libvirt no deja renombrarla: se define otra igual y se cambian las máquinas que la usan. Devuelve un aviso o vacío."""
        net, info = self._network(uuid)
        if problem := networks.NetworkSpec(new, networks.INTERNAL).problem():
            raise BackendError(problem)
        if any(n.name() == new for n in self.conn.listAllNetworks()):
            raise BackendError(tr("A network named “{name}” already exists.", name=new))
        if info.running:
            raise BackendError(tr("It is used by {names}. Shut them down first.", names=", ".join(info.running)))
        users = [self.conn.lookupByName(n) for n in info.used_by]
        for dom in users:
            if self._describe(dom).state == SAVED:
                raise BackendError(tr("“{name}” has a saved state. Start it or discard the state first.", name=dom.name()))
        original = self._network_xml(net)
        root = ET.fromstring(original)
        root.find("name").text = new

        def define(xml):
            made = self.conn.networkDefineXML(xml)
            made.setAutostart(info.autostart)
            if info.active:
                made.create()

        def remove(which):
            if which.isActive():
                which.destroy()
            if which.isPersistent():
                which.undefine()
        saved = []
        remove(net)
        try:
            define(ET.tostring(root, encoding="unicode"))
            for dom in users:
                xml = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE)
                tree = ET.fromstring(xml)
                for source in tree.iterfind("devices/interface/source"):
                    if source.get("network") == info.name:
                        source.set("network", new)
                saved.append(xml)
                self.conn.defineXML(ET.tostring(tree, encoding="unicode"))
        except Exception:
            for xml in saved:
                self.conn.defineXML(xml)
            for half in self.conn.listAllNetworks():
                if half.name() == new:
                    remove(half)
            define(original)
            raise
        kept = [d.name() for d in users if d.snapshotNum()]
        return tr("The snapshots of {names} still name the old network. If you go back to one, choose the new network in Settings.",
                  names=", ".join(kept)) if kept else ""

    def addresses(self, uuid) -> list[networks.Address]:
        """Las máquinas de la red, con la dirección que tienen ahora y la que tienen reservada."""
        net, info = self._network(uuid)
        fixed = networks.reservations(self._network_xml(net))
        leases = {l["mac"].lower(): l["ipaddr"] for l in (net.DHCPLeases() if info.active else ())
                  if l["type"] == libvirt.VIR_IP_ADDR_TYPE_IPV4}
        found = []
        for dom in self.conn.listAllDomains():
            for el in ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)).iterfind("devices/interface"):
                source, mac = el.find("source"), el.find("mac")
                if source is not None and mac is not None and source.get("network") == info.name:
                    mac = mac.get("address").lower()
                    found.append(networks.Address(dom.name(), mac, fixed.pop(mac, ""), leases.get(mac, "")))
        found += [networks.Address("", mac, ip, leases.get(mac, "")) for mac, ip in fixed.items()]  # de otra herramienta o ya sin máquina
        return sorted(found, key=lambda a: (not a.machine, a.machine.lower(), a.mac))

    def reserve(self, uuid, wanted: dict[str, str]):
        """wanted: {mac: dirección, o vacío para quitarla}. Se aplica al momento; cada máquina la toma al pedir dirección otra vez."""
        net, info = self._network(uuid)
        now = networks.reservations(self._network_xml(net))
        if problem := networks.reservation_problem(info, {**now, **wanted}):
            raise BackendError(problem)
        changes = {m: ip for m, ip in wanted.items() if now.get(m, "") != ip}
        index = networks.ipv4_index(self._network_xml(net))

        def update(command, mac, ip):
            flags = [libvirt.VIR_NETWORK_UPDATE_AFFECT_CONFIG] + [libvirt.VIR_NETWORK_UPDATE_AFFECT_LIVE] * info.active
            xml = ET.tostring(ET.Element("host", mac=mac, ip=ip), encoding="unicode")
            for flag in flags:  # por separado: si antes se cambió sin reiniciar la red, pueden no coincidir
                try:
                    net.update(command, libvirt.VIR_NETWORK_SECTION_IP_DHCP_HOST, index, xml, flag)
                except libvirt.libvirtError:
                    if flag == libvirt.VIR_NETWORK_UPDATE_AFFECT_CONFIG or command != libvirt.VIR_NETWORK_UPDATE_COMMAND_DELETE:
                        raise
        done = []
        try:
            for mac in changes:  # primero se quitan todas: así dos máquinas pueden intercambiarlas
                if mac in now:
                    update(libvirt.VIR_NETWORK_UPDATE_COMMAND_DELETE, mac, now[mac])
                    done.append((libvirt.VIR_NETWORK_UPDATE_COMMAND_ADD_LAST, mac, now[mac]))
            for mac, ip in changes.items():
                if ip:
                    update(libvirt.VIR_NETWORK_UPDATE_COMMAND_ADD_LAST, mac, ip)
                    done.append((libvirt.VIR_NETWORK_UPDATE_COMMAND_DELETE, mac, ip))
        except libvirt.libvirtError:
            for undo in reversed(done):
                try:
                    update(*undo)
                except libvirt.libvirtError:
                    pass
            raise

    def start_network(self, uuid):
        self._network(uuid)[0].create()

    def stop_network(self, uuid):
        self._network(uuid)[0].destroy()

    def delete_network(self, uuid):
        net, info = self._network(uuid)
        if info.used_by:
            raise BackendError(tr("It is used by {names}. Change their network adapter first.",
                                  names=", ".join(info.used_by)))
        if net.isActive():
            net.destroy()
        if net.isPersistent():
            net.undefine()

    def host_limits(self) -> tuple[int, int]:
        """(MiB de RAM, CPUs lógicas) del anfitrión."""
        info = self.conn.getInfo()
        return info[1], info[2]

    def processors(self) -> int:
        return self.conn.getInfo()[2]

    def counters(self) -> dict[str, Counters]:
        """Consumo acumulado de lo encendido, por uuid."""
        def total(stats, kind, *names):
            """(entrada, salida) de todos los discos o adaptadores; None si no se sabe."""
            sums = [[v for k, v in stats.items() if re.fullmatch(rf"{kind}\.\d+\.{name}", k)] for name in names]
            return tuple(map(sum, sums)) if all(sums) else None
        found = {}
        for dom, stats in self.conn.getAllDomainStats(
                libvirt.VIR_DOMAIN_STATS_CPU_TOTAL | libvirt.VIR_DOMAIN_STATS_BALLOON
                | libvirt.VIR_DOMAIN_STATS_BLOCK | libvirt.VIR_DOMAIN_STATS_INTERFACE):
            if "cpu.time" in stats:
                memory = stats.get("balloon.rss") or stats.get("balloon.current", 0)
                found[dom.UUIDString()] = Counters(
                    stats["cpu.time"] / 1e9, memory * 1024, total(stats, "block", r"rd\.bytes", r"wr\.bytes"),
                    total(stats, "net", r"rx\.bytes", r"tx\.bytes") or self._guest_traffic(dom))
        return found

    @staticmethod
    def _guest_traffic(dom) -> tuple[int, int] | None:
        """Con la red NAT de usuario, solo el agente del invitado sabe cuánto se ha transmitido."""
        try:
            root = ET.fromstring(dom.XMLDesc())
            if not any(t.get("name") == "org.qemu.guest_agent.0" and t.get("state") == "connected"
                       for t in root.findall("devices/channel/target")):
                return None
            macs = {m.get("address", "").lower() for m in root.findall("devices/interface/mac")}
            nics = json.loads(libvirt_qemu.qemuAgentCommand(dom, '{"execute": "guest-network-get-interfaces"}', 1, 0))
        except (libvirt.libvirtError, ValueError):
            return None  # se apagó, o el agente no responde
        # Solo los adaptadores de la máquina: sus redes internas contarían dos veces.
        used = [n["statistics"] for n in nics.get("return", [])
                if n.get("hardware-address", "").lower() in macs and n.get("statistics")]
        return (sum(n["rx-bytes"] for n in used), sum(n["tx-bytes"] for n in used)) if used else None

    def machine(self) -> Machine:
        """Capacidad del equipo y lo que tiene libre ahora mismo."""
        try:
            stats = self.conn.getMemoryStats(libvirt.VIR_NODE_MEMORY_STATS_ALL_CELLS)
            free = sum(stats.get(k, 0) for k in ("free", "buffers", "cached")) // 1024
        except libvirt.libvirtError:  # no todos los controladores lo dan
            free = 0
        return Machine(*self.host_limits(), free)

    def pool_space(self) -> Space:
        """GiB libres de cada pool; 0 si no se sabe."""
        space = Space()
        for name in self.pools():
            try:
                pool = self.conn.storagePoolLookupByName(name)
                space[name] = pool.info()[3] // 2**30
                space.folders[name] = ET.fromstring(pool.XMLDesc()).findtext("target/path", "")
            except libvirt.libvirtError:
                own = self.session and self.local and name == SESSION_POOL  # aún sin crear
                space[name] = shutil.disk_usage(Path.home()).free // 2**30 if own else 0
                space.folders[name] = str(SESSION_DIR) if own else ""
            space.drives[name] = storage.drive(self, space.folders[name] if os.path.exists(space.folders[name]) else Path.home())
        return space

    @_retry_if_gone
    def places(self) -> list:
        return storage.places(self)

    def screenshot(self, uuid) -> bytes:
        stream = self.conn.newStream()
        chunks: list[bytes] = []
        self._dom(uuid).screenshot(stream, 0)
        stream.recvAll(lambda _s, data, _o: chunks.append(data), None)
        stream.finish()
        return b"".join(chunks)

    def log_path(self, name) -> Path | None:
        if not self.local or self.scheme not in ("qemu", "lxc"):
            return None
        if self.session:
            cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
            return cache / "libvirt/qemu/log" / f"{name}.log"
        return Path("/var/log/libvirt") / self.scheme / f"{name}.log"

    # --- Energía ---------------------------------------------------------------
    def log_text(self, vm) -> str:
        path = self.log_path(vm.name)
        if not path:
            return tr("The log is not available for this connection.")
        try:
            return read_tail(path)
        except OSError as exc:
            return tr("Could not read {path}: {error}", path=path, error=exc.strerror)

    def start(self, uuid) -> list[str]:
        """Inicia o reanuda. Devuelve avisos que no impiden usar la máquina."""
        dom = self._dom(uuid)
        if dom.isActive():
            dom.resume()
            return []
        self._update_nvram(dom)
        cfg = DomainConfig(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        media = self._installer(cfg)
        cloud = autoinstall.Media(cfg.answers) if self._cloud_pending(cfg) else None
        # Con un estado guardado, los discos solos no sirven: falta lo que estaba en la memoria.
        warnings = autosnap.before_start(self, self.plans, uuid, cfg) if self.plans and not cfg.answers \
            and not dom.hasManagedSaveImage() else []

        direct = bool(cfg.accel3d and self.session and self.local and not media and not cloud
                      and not dom.hasManagedSaveImage() and (node := self.picture_node()) and cfg.show_directly(node))

        def create(flags=0):
            if direct:
                try:
                    self.conn.createXML(cfg.to_xml(), flags)
                except libvirt.libvirtError:  # esa gráfica no sirve para esto: como está guardada
                    dom.createWithFlags(flags)
            elif cloud:
                cfg.tell_through(str(cloud.log), autoinstall.CHANNEL)
                self.conn.createXML(cfg.to_xml(), flags)
            elif media:  # solo este arranque lleva el instalador preparado; la máquina guardada no cambia
                if media.disc.is_file():
                    cfg.boot_disc(str(media.disc), str(media.log), autoinstall.CHANNEL)
                else:
                    cfg.boot_installer(*map(str, (media.kernel, media.initrd, media.log, media.options)),
                                       autoinstall.CHANNEL)
                self.conn.createXML(cfg.to_xml(), flags)
            else:
                dom.createWithFlags(flags)
        if self.cpus and cfg.root.get("type") == "kvm":
            # En pausa, para que no llegue a ejecutar nada en los núcleos de VirtualBox.
            create(libvirt.VIR_DOMAIN_START_PAUSED)
            try:
                self.pin_cpus(uuid, self.cpus["kvm"])
            finally:
                dom.resume()
        else:
            create()
        if cfg.answers and not media and not cloud and not self._installed_size(cfg):
            threading.Thread(target=self._press_key, args=(uuid,), daemon=True).start()
        return warnings + self.sync_forwards(uuid)

    def _installed_size(self, cfg) -> bool:
        """¿Ya se escribió algo en el disco? Entonces hay que arrancar de él, no del instalador."""
        disk = next((d.source for d in cfg.disks if d.device == "disk"), "")
        return bool(disk) and self._find_volume(disk).info()[2] > 2**30

    def pin_cpus(self, uuid, cpus):
        """Limita los procesadores virtuales a esos núcleos, solo mientras siga encendida."""
        dom = self._dom(uuid)
        total = self.conn.getInfo()[2]
        chosen = tuple(n in cpus for n in range(max(total, max(cpus) + 1)))
        for vcpu in range(dom.vcpusFlags(libvirt.VIR_DOMAIN_AFFECT_LIVE)):
            dom.pinVcpuFlags(vcpu, chosen, libvirt.VIR_DOMAIN_AFFECT_LIVE)

    def pause(self, uuid):
        self._dom(uuid).suspend()

    def shutdown(self, uuid):
        self._dom(uuid).shutdown()

    def reset(self, uuid):
        self._dom(uuid).reset()

    def power_off(self, uuid):
        self._dom(uuid).destroy()

    def _version(self) -> tuple[int, int]:
        if self._libvirt is None:
            self._libvirt = versions.of_libvirt(self.conn.getLibVersion())
        return self._libvirt

    def shares_limit(self) -> str:
        """Por qué no se guarda el estado con carpetas conectadas; vacío si se puede."""
        return versions.shares_limit(self._version(), versions.virtiofsd() if self.local else (0, 0))

    def _require_no_shares(self, dom, action):
        if dom.isActive() and DomainConfig(dom.XMLDesc()).shares and (limit := self.shares_limit()):
            raise BackendError(tr("Cannot {action} while shared folders are connected. Remove them in Devices → Shared "
                                  "folders, or shut down the machine.", action=action) + "\n\n" + limit)

    def accel3d_problem(self) -> str:
        """Por qué no se puede ofrecer la aceleración 3D; vacío si se puede."""
        if not self.can_import:
            return tr("3D acceleration is only available on this computer's user connection.")
        try:
            caps = ET.fromstring(self.conn.getDomainCapabilities(None, "x86_64", None, None))
            able = any(v.text == "egl-headless" for v in caps.iterfind("devices/graphics/enum[@name='type']/value"))
        except libvirt.libvirtError:
            able = False
        if able and any(os.access(node, os.R_OK | os.W_OK) for node in Path("/dev/dri").glob("renderD*")):
            return ""
        return tr("3D acceleration is not available: QEMU's OpenGL support is missing (package qemu-system-modules-opengl on "
                  "Debian and Ubuntu) or there is no access to the graphics card.")

    def state_limit(self, cfg: DomainConfig) -> str:
        """Por qué no se puede guardar el estado en marcha; vacío si se puede."""
        return accel3d_limit(cfg) or (self.shares_limit() if cfg.shares else "")

    def running_snapshot_limit(self, cfg: DomainConfig) -> str:
        """Por qué no se pueden tomar instantáneas en marcha; vacío si se puede."""
        return self.state_limit(cfg) or self.snapshot_limit(cfg)

    def require_snapshot_room(self, uuid):
        """Encendida, la memoria también se guarda en el disco; si se llenara, la máquina se detendría."""
        cfg = DomainConfig(self._dom(uuid).XMLDesc())
        disk = next((d.source for d in cfg.disks if d.device == "disk" and d.source), "")
        if self.local and disk and Path(disk).is_file():
            importer.require_space(Path(disk).parent, cfg.memory * 2**20)

    def direct_picture(self, uuid) -> bool:
        """Cómo se inició esta vez; en la máquina guardada no consta."""
        return DomainConfig(self._dom(uuid).XMLDesc()).direct_picture

    @staticmethod
    def _require_no_accel3d(dom):
        if dom.isActive() and (limit := accel3d_limit(DomainConfig(dom.XMLDesc()))):
            raise BackendError(limit)

    def save_state(self, uuid, progress=None, cancelled=None):
        dom = self._dom(uuid)
        self._require_no_accel3d(dom)
        self._require_no_shares(dom, tr("save the state"))

        def look():
            if cancelled and cancelled():
                dom.abortJob()  # la máquina sigue encendida
            stats = dom.jobStats()
            total = stats.get("data_total")
            if progress and total and "data_remaining" in stats:
                progress(100 * (total - stats["data_remaining"]) / total)
        with _watching(look):
            try:
                dom.managedSave()
            except libvirt.libvirtError:
                if cancelled and cancelled() and dom.isActive():
                    raise importer.Cancelled from None
                raise

    def discard_state(self, uuid):
        self._dom(uuid).managedSaveRemove()

    # --- Red en caliente --------------------------------------------------------------
    def sync_forwards(self, uuid, removed=()) -> list[str]:
        """Activa en QEMU las reglas guardadas; `removed` son endpoints por retirar.

        Usa el monitor de QEMU porque la vía de libvirt (passt) exige un perfil de
        AppArmor que en Ubuntu 24.04 la bloquea. Las reglas duran lo que el proceso.
        """
        with self._forward_lock:
            dom = self._dom(uuid)
            cfg = DomainConfig(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
            wanted = {n.mac: n.forwards for n in cfg.nics if n.kind == "user" and n.forwards}
            if not dom.isActive() or not (wanted or removed):
                return []

            def monitor(command):
                return libvirt_qemu.qemuMonitorCommand(
                    dom, command, libvirt_qemu.VIR_DOMAIN_QEMU_MONITOR_COMMAND_HMP).strip()
            netdevs = {}
            for el in ET.fromstring(dom.XMLDesc()).findall("devices/interface[@type='user']"):
                netdevs[el.find("mac").get("address")] = "host" + el.find("alias").get("name")
            for mac, endpoint in removed:
                if mac in netdevs:
                    monitor(f"hostfwd_remove {netdevs[mac]} {endpoint}")

            def current():
                found, section = set(), ""
                for line in monitor("info usernet").splitlines():
                    if match := re.search(r"\((\S+)\):$", line):
                        section = match[1]
                    elif match := re.match(r"\s*(TCP|UDP)\[HOST_FORWARD\]\s+\d+\s+\S+\s+(\d+)", line):
                        found.add((section, match[1].lower(), int(match[2])))
                return found
            active, warnings = current(), []
            for mac, rules in wanted.items():
                for f in rules:
                    if mac not in netdevs or (netdevs[mac], f.proto, f.host_port) in active:
                        continue
                    error = monitor(f"hostfwd_add {netdevs[mac]} {f.rule}")
                    # Otra ventana de BoxEmu pudo activarla entre la consulta y la orden.
                    if error and (netdevs[mac], f.proto, f.host_port) not in current():
                        warnings.append(tr("Could not forward port {host_port}/{proto} (in use or below 1024?): {error}",
                                           host_port=f.host_port, proto=f.proto,
                                           error=error))
            return warnings

    def set_link(self, uuid, mac, connected):
        """Conecta o desconecta el cable de red, también en caliente."""
        dom = self._dom(uuid)
        targets = [(libvirt.VIR_DOMAIN_AFFECT_CONFIG, libvirt.VIR_DOMAIN_XML_INACTIVE)]
        if dom.isActive():
            targets.insert(0, (libvirt.VIR_DOMAIN_AFFECT_LIVE, 0))
        for affect, view in targets:
            for el in ET.fromstring(dom.XMLDesc(view)).findall("devices/interface"):
                if el.find("mac").get("address") == mac:
                    for link in el.findall("link"):
                        el.remove(link)
                    ET.SubElement(el, "link", state="up" if connected else "down")
                    dom.updateDeviceFlags(ET.tostring(el, encoding="unicode"), affect)

    # --- Almacenamiento ----------------------------------------------------------
    def pools(self) -> list[str]:
        names = []
        for pool in self.conn.listAllStoragePools(libvirt.VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE):
            try:
                kind = ET.fromstring(pool.XMLDesc()).get("type")
            except libvirt.libvirtError as exc:
                if exc.get_error_code() == libvirt.VIR_ERR_NO_STORAGE_POOL:
                    continue  # otro programa lo quitó mientras tanto
                raise
            if kind in ("dir", "fs", "netfs"):
                names.append(pool.name())
        preferred = [SESSION_POOL] if self.session else ["default", "images"]
        names.sort(key=lambda n: (preferred.index(n) if n in preferred else 99, n))
        if self.session and self.local and SESSION_POOL not in names:
            names.insert(0, SESSION_POOL)  # se crea al usarlo por primera vez
        return names

    def _pool(self, name=""):
        name = name or next(iter(self.pools()), "")
        if not name:
            raise BackendError(tr("There is no active storage pool on this connection."))
        try:
            pool = self.conn.storagePoolLookupByName(name)
        except libvirt.libvirtError:
            if not (self.session and self.local and name == SESSION_POOL):
                raise
            SESSION_DIR.mkdir(exist_ok=True)
            root = ET.Element("pool", type="dir")
            ET.SubElement(root, "name").text = name
            ET.SubElement(ET.SubElement(root, "target"), "path").text = str(SESSION_DIR)
            pool = self.conn.storagePoolDefineXML(ET.tostring(root, encoding="unicode"))
            pool.setAutostart(1)
        if not pool.isActive():
            pool.create()
        return pool

    @staticmethod
    def _refresh(pool):
        """Refresca el pool, esperando un poco si hay otra copia en curso."""
        for attempt in range(20):
            try:
                pool.refresh()
                return
            except libvirt.libvirtError as exc:
                if "asynchronous jobs" not in str(exc) or attempt == 19:
                    raise
                time.sleep(0.25)

    @staticmethod
    def _volume_xml(pool, stem, capacity, fmt="qcow2", full=False) -> str:
        Host._refresh(pool)
        taken = set(pool.listVolumes())
        stem = re.sub(r"[/\s]+", "-", stem)
        name, n = f"{stem}.{fmt}", 1
        while name in taken:
            name, n = f"{stem}-{n}.{fmt}", n + 1
        root = ET.Element("volume")
        ET.SubElement(root, "name").text = name
        ET.SubElement(root, "capacity", unit="bytes").text = str(capacity)
        ET.SubElement(root, "allocation", unit="bytes").text = str(capacity if full else 0)  # sin él, libvirt reserva los raw enteros
        ET.SubElement(ET.SubElement(root, "target"), "format", type=fmt)
        return ET.tostring(root, encoding="unicode")

    def create_disk(self, stem, gib, pool="", fmt="qcow2", full=False) -> str:
        """full: ocupa todo su tamaño desde el principio."""
        p = self._pool(pool)
        # En qcow2, libvirt solo reserva el espacio si se le pide preparar también su índice
        flags = libvirt.VIR_STORAGE_VOL_CREATE_PREALLOC_METADATA if full and fmt == "qcow2" else 0
        return p.createXML(self._volume_xml(p, stem, gib * 2**30, fmt, full), flags).path()

    def new_disk(self, stem, gib, pool="", fmt="qcow2", full=False, uuid="", bus="") -> str:
        """Crea un disco y, con uuid, lo conecta a esa máquina; sin bus, como sus otros discos. Encendida, lo verá al volver a iniciar, o con plug()."""
        path = self.create_disk(stem, gib, pool, fmt, full)
        try:
            if uuid:
                cfg = self.editable_config(uuid)
                cfg.add_disk(path, bus or cfg.usual_bus, fmt=fmt)
                self.conn.defineXML(cfg.to_xml())
        except Exception:
            self._delete_volumes([path])
            raise
        return path

    def plug(self, uuid, path) -> str:
        return storage.plug(self, uuid, path)

    def unplug(self, uuid, path) -> str:
        return storage.unplug(self, uuid, path)

    def compact(self, path, progress=None, cancelled=None) -> int:
        return storage.compact(self, path, progress, cancelled)

    def add_place(self, name, folder):
        storage.add_place(self, name, folder)

    def rename_place(self, name, new):
        storage.rename_place(self, name, new)

    def remove_place(self, name):
        storage.remove_place(self, name)

    def start_place(self, name):
        storage.start_place(self, name)

    def refresh_place(self, name):
        storage.refresh_place(self, name)

    def _find_volume(self, path):
        try:
            return self.conn.storageVolLookupByPath(path)
        except libvirt.libvirtError:
            # Archivo creado fuera de la API de pools (p. ej. un snapshot externo).
            for pool in self.conn.listAllStoragePools(
                    libvirt.VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE):
                try:
                    target = ET.fromstring(pool.XMLDesc()).findtext("target/path")
                except libvirt.libvirtError as exc:
                    if exc.get_error_code() == libvirt.VIR_ERR_NO_STORAGE_POOL:
                        continue
                    raise
                if target and Path(target) == Path(path).parent:
                    self._refresh(pool)
                    return self.conn.storageVolLookupByPath(path)
            raise

    def disk_size(self, path) -> int:
        return self._find_volume(path).info()[1]

    @_retry_if_gone
    def media(self) -> list:
        """Discos e ISO de los pools, con las máquinas de esta conexión que los usan."""
        from .media import DISK, ISO, Medium
        users: dict[str, set[str]] = {}
        for dom in self.conn.listAllDomains():
            try:
                inserted = [d.source for d in DomainConfig(dom.XMLDesc()).disks if d.source]
                for path in {*self._all_disk_paths(dom), *inserted}:
                    users.setdefault(path, set()).add(dom.name())
            except libvirt.libvirtError as exc:
                if exc.get_error_code() != libvirt.VIR_ERR_NO_DOMAIN:
                    raise
        found, names = [], self.pools()
        for pool in self.conn.listAllStoragePools(libvirt.VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE):
            if pool.name() not in names:
                continue
            try:
                if self.session and pool.name() == SESSION_POOL:
                    self._refresh(pool)  # para ver lo que se haya copiado a la carpeta
                volumes = pool.listAllVolumes()
            except libvirt.libvirtError as exc:
                if exc.get_error_code() in (libvirt.VIR_ERR_NO_STORAGE_POOL, libvirt.VIR_ERR_OPERATION_INVALID):
                    continue  # otro programa lo quitó o lo detuvo mientras tanto
                raise
            for vol in volumes:
                try:
                    root = ET.fromstring(vol.XMLDesc())
                    _, capacity, size = vol.info()
                    path = vol.path()
                except libvirt.libvirtError:
                    continue  # se borró a mitad del recorrido
                if base := root.findtext("backingStore/path"):
                    users.setdefault(base, set()).add(tr("{name} (derived disk)", name=vol.name()))
                fmt = root.find("target/format")
                fmt = fmt.get("type", "raw") if fmt is not None else "raw"
                iso = fmt == "iso" or path.lower().endswith(".iso")
                if fmt == "dir" or not iso and fmt == "raw" and capacity < 2**20:
                    continue  # carpetas y archivos de apoyo, como los de cloud-init
                found.append(Medium(ISO if iso else DISK, self.uri, path, vol.name(), pool.name(), size,
                                    capacity, fmt))
        return [replace(m, used_by=tuple(sorted(users.get(m.id, ())))) for m in found]

    def delete_medium(self, _kind, path):
        self._find_volume(path).delete()

    @_retry_if_gone
    def resize_disk(self, path, gib):
        """Solo agranda: reducir un disco destruiría datos."""
        new, vol = gib * 2**30, self._find_volume(path)
        if new <= vol.info()[1]:
            raise BackendError(tr("A disk can only be enlarged."))
        if path in self._backing_files([path]).values():
            raise BackendError(tr("Other disks derive from this one; changing it would damage them."))
        for dom in self.conn.listAllDomains():
            if path not in self._all_disk_paths(dom):
                continue
            state = self._describe(dom).state
            if state == SAVED:
                raise BackendError(tr("“{name}” has a saved state. Start it or discard the state first.",
                                      name=dom.name()))
            if dom.isActive():
                dom.blockResize(path, new, libvirt.VIR_DOMAIN_BLOCK_RESIZE_BYTES)
                return
        vol.resize(new)

    def add_iso(self, source, pool="", name="", move=False, progress=None, cancelled=None) -> str:
        """Copia (o mueve) una imagen de disco óptico a un pool, también de otro equipo."""
        source = Path(source)
        with source.open("rb") as f:
            f.seek(0x8001)
            if f.read(5) not in (b"CD001", b"BEA01", b"NSR02", b"NSR03"):
                raise BackendError(tr("“{name}” is not an optical disc image.", name=source.name))
        p, size = self._pool(pool), source.stat().st_size
        self._refresh(p)
        name = re.sub(r"[/\s]+", "-", name or source.name)
        name += "" if name.lower().endswith(".iso") else ".iso"
        if name in p.listVolumes():
            raise BackendError(tr("There is already an image with that name."))
        folder = ET.fromstring(p.XMLDesc()).findtext("target/path")
        if self.local and folder and os.access(folder, os.W_OK):
            target = Path(folder, name)
            if not (move and source.stat().st_dev == os.stat(folder).st_dev):
                importer.require_space(Path(folder), size)
                self._copy_file(source, target, size, progress, cancelled)
                if move:
                    source.unlink()
            else:
                source.rename(target)
            self._refresh(p)
            return str(target)
        path = self._upload(p, name, source, "raw", size, progress, cancelled)
        if move:
            source.unlink()
        return path

    def _upload(self, p, name, source, fmt, capacity, progress, cancelled) -> str:
        """Por libvirt, que sí puede escribir en las carpetas del sistema o de otro equipo."""
        root, size = ET.Element("volume"), source.stat().st_size
        ET.SubElement(root, "name").text = name
        ET.SubElement(root, "capacity", unit="bytes").text = str(capacity)
        ET.SubElement(root, "allocation", unit="bytes").text = "0"
        ET.SubElement(ET.SubElement(root, "target"), "format", type=fmt)
        vol = p.createXML(ET.tostring(root, encoding="unicode"))
        try:
            stream, sent = self.conn.newStream(), 0
            vol.upload(stream, 0, size)
            try:
                with source.open("rb") as f:
                    while part := f.read(2**18):
                        while part:
                            part = part[stream.send(part):]
                        sent = f.tell()
                        if cancelled and cancelled():
                            raise importer.Cancelled
                        if progress:
                            progress(100 * sent / size)
                stream.finish()
            except BaseException:
                stream.abort()
                raise
        except BaseException:
            vol.delete()
            raise
        self._refresh(p)
        return vol.path()

    @staticmethod
    def _copy_file(source, target, size, progress, cancelled):
        partial = target.with_name(f".{target.name}.part")
        try:
            with source.open("rb") as read, partial.open("wb") as write:
                while part := read.read(2**22):
                    write.write(part)
                    if cancelled and cancelled():
                        raise importer.Cancelled
                    if progress:
                        progress(100 * read.tell() / size)
            partial.replace(target)
        finally:
            partial.unlink(missing_ok=True)

    def edit_iso(self, path, name="", pool="", progress=None, cancelled=None) -> str:
        """Otro nombre u otro lugar, si ninguna máquina la tiene puesta."""
        vol = self._find_volume(path)
        if users := [d.name() for d in self.conn.listAllDomains() if self._uses(d, path)]:
            raise BackendError(tr("It is used by {names}. Eject it first.", names=", ".join(users)))
        here, name = vol.storagePoolLookupByVolume(), name or vol.name()
        if self.local and os.access(path, os.R_OK) and os.access(Path(path).parent, os.W_OK):
            new = self.add_iso(path, pool or here.name(), name, True, progress, cancelled)
            self._refresh(here)
            return new
        p, name = self._pool(pool or here.name()), re.sub(r"[/\s]+", "-", name)
        name += "" if name.lower().endswith(".iso") else ".iso"
        if name in p.listVolumes():
            raise BackendError(tr("There is already an image with that name."))
        root = ET.fromstring(vol.XMLDesc())
        root.find("name").text = name
        for tag in ("key", "source"):
            for el in root.findall(tag):
                root.remove(el)
        for el in root.findall("target/path"):
            root.find("target").remove(el)
        new = p.createXMLFrom(ET.tostring(root, encoding="unicode"), vol).path()  # la hace libvirt, que sí puede leerla
        vol.delete()
        return new

    def import_disk(self, source, stem="", pool="", fmt="qcow2", progress=None, cancelled=None) -> str:
        """Una copia de un disco de otra carpeta o de otro programa; el original no se toca."""
        info, p = disks.probe(source), self._pool(pool)
        folder = Path(ET.fromstring(p.XMLDesc()).findtext("target/path"))
        name = ET.fromstring(self._volume_xml(p, stem or Path(source).stem, 1, fmt)).findtext("name")
        origin = ["-f", info.format, str(source)]
        need = json.loads(importer.qemu_img("measure", "--output=json", "-O", fmt, *origin))["required"]
        if self.can_import and os.access(folder, os.W_OK):
            importer.require_space(folder, need)
            importer.copy_disk(origin, Path(source).name, folder / name, fmt, progress, cancelled)
            self._refresh(p)
            return str(folder / name)
        if need > p.info()[3]:
            raise BackendError(tr("It does not fit: only {free} GB are free.", free=p.info()[3] // 2**30))
        part = lambda base, share: progress and (lambda percent: progress(base + percent * share))
        # Se convierte primero en una carpeta propia: en la del sistema, o en la de otro equipo, solo puede escribir libvirt
        work = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache", "boxemu")
        work.mkdir(parents=True, exist_ok=True)
        importer.require_space(work, need)
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            made = Path(tmp, "disk")
            importer.copy_disk(origin, Path(source).name, made, fmt, part(0, .5), cancelled)
            return self._upload(p, name, made, fmt, json.loads(importer.qemu_img("info", "--output=json", str(made)))["virtual-size"],
                                part(50, .5), cancelled)

    def duplicate_disk(self, path, stem, pool="", progress=None, cancelled=None) -> str:
        """Una copia suelta, sin conectar. Con el disco en uso saldría a medias."""
        vol = self._find_volume(path)
        for dom in self.conn.listAllDomains():
            if dom.isActive() and self._uses(dom, path):
                raise BackendError(tr("“{name}” is running. Shut it down first.", name=dom.name()))
        fmt = ET.fromstring(vol.XMLDesc()).find("target/format").get("type", "raw")
        new = self._copy_volume(vol, stem, "qcow2" if fmt not in disks.DIRECT else fmt, progress, cancelled, self._pool(pool) if pool else None, fmt)
        if cancelled and cancelled():
            self._delete_volumes([new])
            raise importer.Cancelled
        return new

    def edit_disk(self, path, stem="", fmt="", pool="", gib=0, owner=None, bus="", progress=None, cancelled=None) -> tuple[str, str]:
        """Cambia nombre, formato, lugar, tamaño, máquina o conector; vacío es «como está». owner: uuid, o "" para desconectarlo.

        Devuelve (ruta, aviso). El original solo se borra cuando el nuevo ya está hecho y conectado.
        """
        vol = self._find_volume(path)
        stem = re.sub(r"[/\s]+", "-", stem)
        root, was = ET.fromstring(vol.XMLDesc()), Path(path)
        old_fmt = root.find("target/format").get("type", "raw")
        here = vol.storagePoolLookupByVolume().name()
        fmt, pool = fmt or old_fmt, pool or here
        moves = fmt != old_fmt or pool != here or bool(stem) and stem != was.stem
        users = [d for d in self.conn.listAllDomains() if self._uses(d, path)]
        now = next((d.UUIDString() for d in users), "")
        rewires = owner is not None and owner != now or bool(bus) and bool(now)
        if rewires and len(users) > 1:
            raise BackendError(tr("Several machines use this disk. Change it in the settings of each one."))
        if moves and path in self._backing_files([path]).values():
            raise BackendError(tr("Other disks derive from this one; changing it would damage them."))
        if moves or rewires:
            self._check_quiet(users)
        note = ""
        if moves:
            path, note = self._move_disk(vol, was, stem or was.stem, old_fmt, fmt, pool if pool != here else "", users, progress, cancelled)
        if rewires:
            note = "\n\n".join(filter(None, (note, self._rewire(path, fmt, now, now if owner is None else owner, bus))))
        if gib and gib * 2**30 > self.disk_size(path):
            self.resize_disk(path, gib)
        return path, note

    def _uses(self, dom, path) -> bool:
        """También como disco compartido o de solo lectura, que _all_disk_paths no cuenta."""
        return path in self._all_disk_paths(dom) or any(
            d.source == path for flags in (0, libvirt.VIR_DOMAIN_XML_INACTIVE) for d in DomainConfig(dom.XMLDesc(flags)).disks)

    def _check_quiet(self, domains):
        """Las instantáneas guardan la ruta del disco y, algunas, los datos dentro de él: moverlo las dejaría inservibles."""
        for dom in domains:
            if dom.isActive():
                raise BackendError(tr("“{name}” is running. Shut it down first.", name=dom.name()))
            if self._describe(dom).state == SAVED:
                raise BackendError(tr("“{name}” has a saved state. Start it or discard the state first.", name=dom.name()))
            if dom.snapshotNum():
                raise BackendError(tr("“{name}” has snapshots, which would stop working. Delete them first.", name=dom.name()))

    def _move_disk(self, vol, was, stem, old_fmt, fmt, pool, users, progress, cancelled) -> tuple[str, str]:
        old, home = str(was), vol.storagePoolLookupByVolume()
        renames = fmt == old_fmt and not pool and self.local and os.access(was.parent, os.W_OK)
        if renames:
            self._refresh(home)
            taken, new, n = {p.name for p in was.parent.iterdir()}, was.with_name(stem + was.suffix), 1
            while new.name in taken:
                new, n = new.with_name(f"{stem}-{n}{was.suffix}"), n + 1
            was.rename(new)
            new = str(new)
        else:
            new = self._copy_volume(vol, stem, fmt, progress, cancelled, self._pool(pool) if pool else None, old_fmt)
        saved = []
        try:
            self._refresh(home)
            if cancelled and cancelled():
                raise importer.Cancelled
            self._check_quiet(users)  # pudo cambiar mientras se copiaba
            for dom in users:
                xml = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE)
                cfg = self.editable_config(dom.UUIDString())
                cfg.move_disk(old, new, fmt)
                saved.append(xml)
                self.conn.defineXML(cfg.to_xml())
        except BaseException:
            for xml in saved:
                self.conn.defineXML(xml)
            if renames:
                Path(new).rename(old)
                self._refresh(home)
            else:
                self._delete_volumes([new])
            raise
        if not renames and self._delete_volumes([old]):
            return new, tr("The previous disk could not be deleted: {path}", path=old)
        return new, ""

    def _rewire(self, path, fmt, now, owner, bus) -> str:
        source = lambda cfg: next(d.target for d in cfg.disks if d.source == path)
        if owner and owner == now:
            cfg = self.editable_config(owner)
            if cfg.disk_element(source(cfg)).find("target").get("bus") != bus:
                cfg.set_bus(source(cfg), bus)
                self.conn.defineXML(cfg.to_xml())
            return ""
        before = self._dom(now).XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE) if now else ""
        if now:
            cfg = self.editable_config(now)
            cfg.remove_disk(source(cfg))
            self.conn.defineXML(cfg.to_xml())
        try:
            if owner:
                cfg = self.editable_config(owner)
                cfg.add_disk(path, bus or cfg.usual_bus, fmt=fmt)
                self.conn.defineXML(cfg.to_xml())
        except Exception:
            if before:
                self.conn.defineXML(before)
            raise
        return storage.plug(self, owner, path) if owner else ""

    def _delete_volumes(self, paths) -> list[str]:
        """Borra volúmenes y devuelve los que no se pudieron borrar."""
        failed = []
        for path in paths:
            try:
                self._find_volume(path).delete()
            except libvirt.libvirtError:
                failed.append(path)
        return failed

    # --- Ciclo de vida de la máquina -----------------------------------------------
    def _check_name(self, name):
        if not name.strip() or "/" in name:
            raise BackendError(tr("The name cannot be empty or contain “/”."))
        if any(d.name() == name for d in self.conn.listAllDomains()):
            raise BackendError(tr("A machine named “{name}” already exists.", name=name))

    def create(self, spec: NewVM, progress=None, cancelled=None) -> str:
        self._check_name(spec.name)
        if spec.iso and self.local and not Path(spec.iso).is_file():
            raise BackendError(tr("The ISO image does not exist: {iso}", iso=spec.iso))
        if spec.own_disk:
            self._check_own_disk(spec)
        networks = self.networks() if not self.session else []
        network = "default" if "default" in networks or not networks else networks[0]
        cfg = new_domain(spec.name, spec.os_id, spec.memory, spec.cpus, virt=spec.virt, arch=spec.arch,
                         efi=spec.efi, session=self.session, network=network)
        if not self.local:
            cfg.open_port()
        cfg.osinfo_id = spec.osinfo
        created = []
        try:
            if spec.disk_gib:
                path = self.create_disk(spec.name, spec.disk_gib, spec.pool)
                created.append(path)
                cfg.add_disk(path, PRESETS[spec.os_id].bus if spec.arch == "x86_64" else "virtio")
            elif spec.own_disk:
                bus = PRESETS[spec.os_id].bus if spec.arch == "x86_64" else "virtio"
                if spec.copy_disk:
                    created.append(self._copy_own_disk(spec, progress, cancelled))
                    cfg.add_disk(created[0], bus)
                else:
                    cfg.add_disk(spec.own_disk.path, bus, fmt=spec.own_disk.format)
            dos = PRESETS[spec.os_id].dos
            floppy = spec.iso if spec.arch == "x86_64" and spec.iso and disks.is_floppy(spec.iso) else ""
            if spec.iso or not self._is_cloud(spec):  # el de cloud-init queda como unidad vacía
                cfg.add_disk("" if floppy else spec.iso,
                             PRESETS[spec.os_id].cd_bus if spec.arch == "x86_64" else "scsi", "cdrom")
            if dos or floppy:
                cfg.add_disk(floppy, "fdc", "floppy")
                if "fd" not in cfg.boot_order:
                    cfg.boot_order = ["fd", *cfg.boot_order]
            if spec.answers:
                self._add_answers(cfg, spec, created)
            return self._define_new(cfg)
        except Exception:
            self._delete_volumes(created)
            if cfg.answers:
                self._forget_answers(cfg.answers)
            raise

    def create_from_image(self, spec: NewVM, image, folder, progress=None, cancelled=None) -> str:
        """Descarga antes la imagen de nube, si hace falta, y crea la máquina con una copia."""
        from . import cloudimages  # usa BackendError
        self._check_name(spec.name)  # antes de descargar en vano
        if spec.answers and (problem := spec.answers.problem()):
            raise BackendError(problem)

        def part(start, share):
            return (lambda percent: progress(start + percent * share)) if progress else None
        path = cloudimages.fetch(image, folder, part(0, 0.9), cancelled)
        return self.create(replace(spec, own_disk=disks.probe(path)), part(90, 0.1), cancelled)

    def create_from_iso(self, spec: NewVM, iso, folder, progress=None, cancelled=None) -> str:
        """Descarga antes la ISO del catálogo, si hace falta."""
        from . import isos  # usa BackendError
        self._check_name(spec.name)
        if spec.answers and (problem := spec.answers.problem()):
            raise BackendError(problem)
        path = isos.fetch(iso, folder, progress, cancelled)
        return self.create(replace(spec, iso=str(path)))

    def _check_own_disk(self, spec):
        if not self.can_import:
            raise BackendError(tr("An existing disk can only be used on this computer's user connection."))
        path = os.path.realpath(spec.own_disk.path)
        disks.probe(path)  # pudo encenderse o borrarse desde que se eligió
        if spec.copy_disk:
            return
        if not spec.own_disk.direct:
            raise BackendError(tr("That disk has to be copied to be used."))
        users = [dom.name() for dom in self.conn.listAllDomains()
                 if path in map(os.path.realpath, self._all_disk_paths(dom))]
        if users:
            raise BackendError(tr("“{name}” already uses that disk. Make a copy of it instead.", name=", ".join(users)))
        if disks.has_children(path) or path in map(os.path.realpath, self._backing_files([path]).values()):
            raise BackendError(tr("Other disks derive from this one; changing it would damage them."))

    def _copy_own_disk(self, spec, progress, cancelled) -> str:
        pool = self._pool(spec.pool)
        folder = Path(ET.fromstring(pool.XMLDesc()).findtext("target/path"))
        importer.require_space(folder, importer.check_disk(spec.own_disk.source))
        target = folder / ET.fromstring(self._volume_xml(pool, spec.name, 1)).findtext("name")
        importer.convert_disk(spec.own_disk.source, target, progress, cancelled)
        if spec.grow_gib * 2**30 > spec.own_disk.size:
            try:
                importer.qemu_img("resize", "-q", "-f", "qcow2", str(target), f"{spec.grow_gib}G")
            except importer.ApplianceError:
                target.unlink()
                raise
        self._refresh(pool)
        return str(target)

    def _define_new(self, cfg) -> str:
        uuid = self.conn.defineXML(cfg.to_xml()).UUIDString()
        try:
            self._prepare_nvram(uuid)
        except (OSError, subprocess.SubprocessError, libvirt.libvirtError):
            self._dom(uuid).undefineFlags(libvirt.VIR_DOMAIN_UNDEFINE_NVRAM)
            firmware.machine_file(uuid).unlink(missing_ok=True)
            raise
        return uuid

    def _prepare_nvram(self, uuid):
        """Con un libvirt que lo aproveche, la configuración UEFI de una máquina sin estrenar va en qcow2.

        Así admite instantáneas encendida. libvirt no convierte su plantilla: hay que crear el archivo antes.
        """
        cfg = self.editable_config(uuid)  # libvirt ya anotó aquí el firmware que eligió
        template = cfg.nvram_template()
        if not (self.session and self.local and self._version() >= versions.UEFI and Path(template).is_file()
                and shutil.which("qemu-img")):
            return
        path = firmware.machine_file(uuid)
        firmware.create(template, path)
        cfg.use_nvram(path, firmware.template(template))
        self.conn.defineXML(cfg.to_xml())

    def _update_nvram(self, dom):
        """Las que creó BoxEmu 0.21 o anterior no inician con libvirt 12: su plantilla no está en qcow2."""
        cfg = self.editable_config(dom.UUIDString())
        path, raw = firmware.nvram(cfg.to_xml()), cfg.nvram_template()
        if self.session and self.local and cfg.nvram_format == "qcow2" and path and path.is_file() and Path(raw).is_file():
            cfg.use_nvram(path, firmware.template(raw))
            self.conn.defineXML(cfg.to_xml())

    @staticmethod
    def _is_cloud(spec) -> bool:
        return isinstance(spec.answers, autoinstall.LinuxAnswers) and spec.answers.system == autoinstall.CLOUD

    def _add_answers(self, cfg, spec, created):
        if problem := spec.answers.problem():
            raise BackendError(problem)
        if self._is_cloud(spec):
            if spec.os_id != "linux" or not spec.own_disk or not self.can_import:
                raise BackendError(tr("The user can only be created on a Linux cloud image, with the user connection."))
            path = SESSION_DIR / f"{spec.name}-respuestas.iso"
            try:
                autoinstall.Media(path).build(replace(spec.answers, computer=spec.name), "")
            except RuntimeError as exc:
                raise BackendError(str(exc)) from None
            cfg.answers = str(path)
            created.append(str(path))
            cfg.add_seed(str(path))
            return
        linux = isinstance(spec.answers, autoinstall.LinuxAnswers)
        wanted = "win11" if not linux else "bsd" if spec.answers.system == autoinstall.FREEBSD else "linux"
        if spec.os_id != wanted or not spec.iso or not spec.disk_gib or not self.can_import:
            raise BackendError(tr("Unattended installation needs Windows 11, Ubuntu, Debian, Fedora or FreeBSD, its ISO, a new "
                                  "disk and the user connection."))
        path = SESSION_DIR / f"{spec.name}-respuestas.iso"
        try:
            answers = replace(spec.answers, computer=spec.name)
            if linux:
                autoinstall.Media(path).build(answers, spec.iso)
            else:
                build_iso(answers, path)
        except RuntimeError as exc:
            raise BackendError(str(exc)) from None
        cfg.answers = str(path)
        if path.exists():  # solo lo hay en Ubuntu y Windows
            created.append(str(path))
            cfg.add_disk(str(path), "sata", "cdrom")
        if not linux and spec.answers.tools and (tools := self.find_virtio_win()):
            cfg.add_disk(tools, "sata", "cdrom")

    def _press_key(self, uuid):
        """El disco de Windows pide «pulsa una tecla» para arrancar; aquí no hay quien la pulse."""
        for _ in range(16):
            time.sleep(0.5)
            try:
                self._dom(uuid).sendKey(libvirt.VIR_KEYCODE_SET_LINUX, 50, [57], 1, 0)  # espacio
            except libvirt.libvirtError:
                return  # se apagó

    def finish_unattended(self, uuid) -> bool:
        """Borra el disco de respuestas, que lleva la contraseña, cuando el sistema ya está instalado."""
        dom = self._dom(uuid)
        cfg = DomainConfig(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        if not cfg.answers or not self._installed(dom, cfg):
            return False
        path = Path(cfg.answers)
        for drive in cfg.disks:
            # La ISO de Linux volvería a arrancar el instalador; la de Windows pide pulsar una tecla.
            if drive.device == "cdrom" and drive.source and (drive.source == cfg.answers or self._installer(cfg)):
                self.change_media(uuid, drive.target, "")
        cfg = DomainConfig(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        cfg.answers = ""
        self.conn.defineXML(cfg.to_xml())
        self._forget_answers(path)
        return True

    @staticmethod
    def _forget_answers(path):
        # La ruta viene de los metadatos: solo se borra si es uno de los nuestros.
        path = Path(path)
        if path.parent == SESSION_DIR and path.name.endswith("-respuestas.iso"):
            autoinstall.Media(path).remove()

    @staticmethod
    def _installer(cfg) -> autoinstall.Media | None:
        """Lo que falta para instalar Ubuntu, Debian, Fedora o FreeBSD; None si no es el caso."""
        media = autoinstall.Media(cfg.answers) if cfg.answers else None
        return media if media and media.ready else None

    @staticmethod
    def _cloud_pending(cfg) -> bool:
        return bool(cfg.answers) and autoinstall.Media(cfg.answers).cloud

    def cloud_pending(self, uuid) -> bool:
        """Imagen de nube que aún no crea su usuario."""
        return self._cloud_pending(DomainConfig(self._dom(uuid).XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)))

    def install_failed(self, uuid) -> bool:
        media = self._installer(DomainConfig(self._dom(uuid).XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)))
        return bool(media) and media.state == autoinstall.FAILED

    def _installed(self, dom, cfg) -> bool:
        if media := self._installer(cfg):
            return not dom.isActive() and media.state == autoinstall.DONE
        if self._cloud_pending(cfg):
            return autoinstall.Media(cfg.answers).state == autoinstall.DONE
        if dom.isActive():
            return self.guest_tools(dom.UUIDString()).agent
        # Apagada: con el sistema ya copiado, las respuestas no vuelven a hacer falta.
        disk = next((d.source for d in cfg.disks if d.device == "disk"), "")
        return bool(disk) and self._find_volume(disk).info()[2] > 9 * 2**30

    @property
    def can_import(self) -> bool:
        """Los discos se escriben directamente en la carpeta del pool del usuario."""
        return self.session and self.local

    def import_appliance(self, vm: importer.Appliance, progress=None, cancelled=None) -> str:
        """Crea una máquina con copias qcow2 de los discos de otra aplicación."""
        self._check_name(vm.name)
        if not self.can_import:
            raise BackendError(tr("You can only import into this computer's user connection."))
        pool = self._pool()
        folder = Path(ET.fromstring(pool.XMLDesc()).findtext("target/path"))
        importer.require_space(folder, sum(importer.check_disk(d) for d in vm.disks))
        virt = "kvm" if ("x86_64", "kvm") in self.guests() else "qemu"
        cfg = new_domain(vm.name, vm.os_id, vm.memory, vm.cpus, virt=virt, efi=vm.efi)
        cfg.description = vm.description
        cfg.set_nics(vm.nics)
        created, bus = [], vm.bus
        try:
            for i, disk in enumerate(vm.disks):
                name = ET.fromstring(self._volume_xml(pool, vm.name, 1)).findtext("name")
                report = (lambda p, i=i: progress((i * 100 + p) / len(vm.disks))) if progress else None
                importer.convert_disk(disk, folder / name, report, cancelled)
                created.append(folder / name)
                cfg.add_disk(str(folder / name), bus)
            cfg.add_disk("", bus, "cdrom")
            self._refresh(pool)
            return self._define_new(cfg)
        except BaseException:
            for path in created:
                path.unlink(missing_ok=True)
            self._refresh(pool)
            raise

    def editable_config(self, uuid) -> DomainConfig:
        # SECURE conserva las contraseñas VNC/SPICE al redefinir.
        dom = self._dom(uuid)
        cfg = DomainConfig(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE))
        try:
            cfg.autostart = bool(dom.autostart())
        except libvirt.libvirtError:  # no todos los controladores lo tienen
            pass
        return cfg

    def apply_config(self, uuid, cfg: DomainConfig, new_disks=()) -> list[str]:
        """Guarda cfg; new_disks es una lista de argumentos de create_disk, más bus, por crear y conectar.

        El reenvío de puertos, las carpetas compartidas y los discos nuevos se aplican al momento;
        el resto, en el próximo inicio.
        """
        dom = self._dom(uuid)
        previous = self.editable_config(uuid)
        before = {(n.mac, f) for n in previous.nics for f in n.forwards}
        old_name, had_efi = dom.name(), self.editable_config(uuid).efi
        created, renamed = [], False
        try:
            if cfg.name != old_name:
                self._check_name(cfg.name)
                dom.rename(cfg.name)
                renamed = True
                # rename() puede mover rutas derivadas del nombre, como la NVRAM.
                nvram, fresh = cfg.root.find("os/nvram"), self.editable_config(uuid)
                moved = fresh.root.find("os/nvram")
                if nvram is not None and moved is not None:
                    nvram.text = moved.text
            for spec in new_disks:
                spec = dict(spec)
                bus = spec.pop("bus", "")
                path = self.create_disk(**spec)
                created.append(path)
                cfg.add_disk(path, bus or cfg.usual_bus, fmt=spec.get("fmt") or "qcow2")
            dom = self.conn.defineXML(cfg.to_xml())
            if cfg.autostart is not None and cfg.autostart != bool(dom.autostart()):
                dom.setAutostart(cfg.autostart)
            if cfg.efi and not had_efi:
                self._prepare_nvram(uuid)
        except Exception:
            self._delete_volumes(created)
            if renamed:
                self._dom(uuid).rename(old_name)
            raise
        after = {(n.mac, f) for n in cfg.nics for f in n.forwards}
        had = {d.source for d in previous.disks}
        fresh = [d.source for d in cfg.disks if d.device == "disk" and d.source and d.source not in had]
        return ([note for path in fresh if (note := storage.plug(self, uuid, path))] + self.sync_forwards(uuid, [(mac, f.endpoint) for mac, f in before - after])
                + self._sync_shares(uuid))

    def set_usb_filter(self, uuid, device, on) -> list:
        """Añade o quita un dispositivo de los que se pasan solos; devuelve cómo quedan."""
        cfg = self.editable_config(uuid)
        cfg.usb_filters = [f for f in cfg.usb_filters if f != device] + ([device] if on else [])
        self.conn.defineXML(cfg.to_xml())
        return cfg.usb_filters

    # --- Integración con el invitado ---------------------------------------------------
    def share_idmap(self, os_id) -> list[tuple[int, int, int]]:
        """Correspondencia de usuarios para virtiofs sin privilegios.

        libvirt asigna root del invitado al usuario del anfitrión, y así un usuario
        normal del invitado no podría ni entrar. En Linux y BSD se asigna el 1000, el
        primero que crean los instaladores. Va una sola regla porque virtiofsd 1.10
        solo aplica la última; por eso root del invitado no puede crear archivos.
        """
        if not (self.session and self.local) or PRESETS[os_id].windows:
            return []
        return [(1000, os.getuid(), 1)]

    def set_shares(self, uuid, shares: list[SharedFolder]) -> list[str]:
        cfg = self.editable_config(uuid)
        self.update_shares(cfg, shares)
        return self.apply_config(uuid, cfg)

    def update_shares(self, cfg: DomainConfig, shares: list[SharedFolder]):
        if len({s.name for s in shares}) < len(shares):
            raise BackendError(tr("There are two shared folders with the same name."))
        new = set(shares) - set(cfg.shares)
        if new and PRESETS[cfg.os_id].bios:
            raise BackendError(tr("{name} cannot use shared folders. Pass the files in an ISO image.",
                                  name=PRESETS[cfg.os_id].label))
        for share in new:
            if self.local and not Path(share.path).is_dir():
                raise BackendError(tr("The folder {path} does not exist", path=share.path))
        cfg.set_shares(shares, self.share_idmap(cfg.os_id))

    @staticmethod
    def _mount_now(dom, name):
        """Conectada en marcha, solo el agente la puede montar; si no está o no se lo permiten, será al arrancar."""
        script = (f"mkdir -p /mnt/{name}; for n in 1 2 3 4 5; do mountpoint -q /mnt/{name} && exit; "
                  f"mount -t virtiofs -o x-gvfs-show {name} /mnt/{name} && exit; sleep 1; done")
        order = {"execute": "guest-exec", "arguments": {"path": "/bin/sh", "arg": ["-c", script]}}
        try:
            libvirt_qemu.qemuAgentCommand(dom, json.dumps(order), 2, 0)
        except libvirt.libvirtError:
            pass

    def _sync_shares(self, uuid) -> list[str]:
        dom = self._dom(uuid)
        if not dom.isActive():
            return []
        live = DomainConfig(dom.XMLDesc())
        wanted = DomainConfig(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)).share_elements()
        warnings = []
        for share, el in live.share_elements().items():
            if share not in wanted:
                try:
                    dom.detachDeviceFlags(ET.tostring(el, encoding="unicode"),
                                          libvirt.VIR_DOMAIN_AFFECT_LIVE)
                except libvirt.libvirtError as exc:
                    warnings.append(tr("“{name}” will be removed on shutdown: {exc}", name=share.name, exc=exc))
        for share, el in wanted.items():
            if share in live.shares:
                continue
            if not live.shared_memory:
                warnings.append(tr("“{name}” will be connected after you shut down and start again.", name=share.name))
                continue
            el = ET.fromstring(ET.tostring(el))
            for address in el.findall("address"):  # la fija la máquina en marcha
                el.remove(address)
            try:
                dom.attachDeviceFlags(ET.tostring(el, encoding="unicode"),
                                      libvirt.VIR_DOMAIN_AFFECT_LIVE)
                if share.auto:
                    self._mount_now(dom, share.name)
            except libvirt.libvirtError as exc:
                warnings.append(tr("“{name}” will be connected on the next start: {exc}", name=share.name, exc=exc))
        return warnings

    def guest_tools(self, uuid) -> GuestTools:
        dom = self._dom(uuid)
        root = ET.fromstring(dom.XMLDesc())
        on = {t.get("name") for t in root.findall("devices/channel/target")
              if t.get("state") == "connected"}
        ips = []
        if "org.qemu.guest_agent.0" in on:
            try:
                for nic in dom.interfaceAddresses(
                        libvirt.VIR_DOMAIN_INTERFACE_ADDRESSES_SRC_AGENT).values():
                    # La interfaz local no se llama «lo» en Windows.
                    ips += [a["addr"] for a in nic["addrs"] or []
                            if a["type"] == libvirt.VIR_IP_ADDR_TYPE_IPV4
                            and not a["addr"].startswith("127.")]
            except libvirt.libvirtError:
                pass  # el agente está, pero no responde todavía
        return GuestTools("com.redhat.spice.0" in on, "org.qemu.guest_agent.0" in on, tuple(ips))

    @staticmethod
    def find_virtio_win() -> str:
        """ISO de controladores para Windows, si ya está en el equipo."""
        home = Path.home()
        for folder in (Path("/usr/share/virtio-win"), SESSION_DIR, home / "Descargas",
                       home / "Downloads"):
            if found := sorted(folder.glob("virtio-win*.iso")):
                return str(found[-1])
        return ""

    def insert_old_tools(self, uuid, target):
        """Las descarga la primera vez. Van en un disco porque esos Windows ya casi no pueden abrir páginas."""
        from .cloudimages import CloudImage, fetch
        disc = SESSION_DIR / "spice-guest-tools-0.141.iso"
        if not disc.exists():
            SESSION_DIR.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=SESSION_DIR, prefix=".tools-") as folder:
                tools = fetch(CloudImage("spice-guest-tools", OLD_TOOLS_URL, OLD_TOOLS_SIZE, OLD_TOOLS_SHA256, "sha256", ""),
                              Path(folder))
                new = Path(folder, "disc.iso")
                write_iso(new, "TOOLS", {tools.name: tools.read_bytes()})
                new.chmod(0o644)  # en la conexión del sistema la lee otro usuario
                new.replace(disc)
        self.change_media(uuid, target, str(disc))

    def change_media(self, uuid, target, path):
        """Cambia un CD/DVD o un disquete, también con la máquina encendida."""
        dom = self._dom(uuid)
        cfg = self.editable_config(uuid)
        cfg.set_media(target, path)
        xml = ET.tostring(cfg.disk_element(target), encoding="unicode")
        flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG
        if dom.isActive():
            flags |= libvirt.VIR_DOMAIN_AFFECT_LIVE
        dom.updateDeviceFlags(xml, flags)

    def _all_disk_paths(self, dom) -> list[str]:
        """Discos de la VM, incluida la cadena de sus snapshots externos."""
        trees = [ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))]
        trees += [ET.fromstring(s.getXMLDesc()) for s in dom.listAllSnapshots()]
        paths = {}
        for tree in trees:
            for el in tree.iter("disk"):
                src = el.find("source")
                if el.get("device", "disk") == "disk" and src is not None and src.get("file") \
                        and el.find("shareable") is None and el.find("readonly") is None:
                    paths[src.get("file")] = None
        return list(paths)

    def removable_disks(self, uuid) -> list[str]:
        """Discos que se borrarían con la VM; excluye los que usa otra máquina
        y los que sirven de base (backing file) a un volumen ajeno."""
        return self._removable_disks(uuid)

    def _backing_files(self, mine) -> dict[str, str]:
        """volumen -> su archivo base, en todos los pools activos.

        Solo se refrescan los pools que contienen los discos de la VM: si un
        refresco falla libvirt desactiva el pool, y los demás no son asunto nuestro.
        """
        folders = {Path(p).parent for p in mine}
        out = {}
        for pool in self.conn.listAllStoragePools(
                libvirt.VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE):
            target = ET.fromstring(pool.XMLDesc()).findtext("target/path")
            if target and Path(target) in folders:
                self._refresh(pool)
            for vol in pool.listAllVolumes():
                try:
                    base = ET.fromstring(vol.XMLDesc()).findtext("backingStore/path")
                except libvirt.libvirtError as exc:
                    if exc.get_error_code() == libvirt.VIR_ERR_NO_STORAGE_VOL:
                        continue  # el archivo ya no existe: no puede depender de nadie
                    raise
                if base:
                    out[vol.path()] = base
        return out

    @_retry_if_gone
    def _removable_disks(self, uuid) -> list[str]:
        mine, others = [], set()
        for dom in self.conn.listAllDomains():
            if dom.UUIDString() == uuid:
                mine = self._all_disk_paths(dom)
            else:
                others.update(self._all_disk_paths(dom))
        backing = self._backing_files(mine)
        keep = set(others)
        pending = [v for v in {*others, *backing} if v not in mine or v in others]
        while pending:  # sigue cada cadena ajena hasta su raíz
            base = backing.get(pending.pop())
            if base and base not in keep:
                keep.add(base)
                pending.append(base)
        return [p for p in mine if p not in keep]

    def delete(self, uuid, with_disks=False) -> list[str]:
        """Elimina la VM. Devuelve los discos que no se pudieron borrar."""
        dom = self._dom(uuid)
        if dom.isActive():
            raise BackendError(tr("Shut down the machine before deleting it."))
        disks = self.removable_disks(uuid) if with_disks else []
        flags = (libvirt.VIR_DOMAIN_UNDEFINE_MANAGED_SAVE
                 | libvirt.VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA)
        if dom.XMLDesc().find("<nvram") >= 0:
            flags |= libvirt.VIR_DOMAIN_UNDEFINE_NVRAM
        answers = DomainConfig(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)).answers
        dom.undefineFlags(flags)
        if self.session and self.local:
            firmware.forget_all(uuid)
            firmware.machine_file(uuid).unlink(missing_ok=True)  # quedaría si se desactivó UEFI
        if answers:
            self._forget_answers(answers)
        backing = self._backing_files(disks) if disks else {}
        failed = self._delete_volumes(disks)
        self._delete_unused_bases([backing.get(d) for d in disks if d not in failed], backing)
        return failed

    def _delete_unused_bases(self, bases, backing):
        """Las que creó BoxEmu para clones enlazados se borran cuando nadie más depende de ellas."""
        for base in filter(None, bases):
            while base and base.endswith(disks.BASE) and Path(base).exists():
                if disks.has_children(base) or base in self._backing_files([base]).values() or any(
                        base in self._all_disk_paths(dom) for dom in self.conn.listAllDomains()):
                    break
                if self._delete_volumes([base]):
                    break
                base = backing.get(base)

    def linked_clone_problem(self, uuid) -> str:
        """Por qué no se puede clonar compartiendo el disco; vacío si se puede."""
        dom = self._dom(uuid)
        if not self.can_import:
            return tr("Linked clones only work on this computer's user connection.")
        if dom.isActive() or dom.hasManagedSaveImage():
            return tr("Shut down the machine before cloning it.")
        own = [d for d in self.editable_config(uuid).disks if d.device == "disk" and d.source]
        if not own:
            return tr("The machine has no hard disks.")
        others = {p for d in self.conn.listAllDomains() if d.UUIDString() != uuid for p in self._all_disk_paths(d)}
        for disk in own:
            path = Path(disk.source)
            if disk.format != "qcow2" or not path.is_file() or not self._in_pool(path):
                return tr("Its disk is not in BoxEmu's format or is in a folder that BoxEmu does not manage. Make a full "
                          "clone.")
            if disk.source in others or disks.has_children(path) \
                    or disk.source in self._backing_files([disk.source]).values():
                return tr("Another machine depends on its disk. Make a full clone.")
            if dom.snapshotNum() or json.loads(importer.qemu_img("info", "--output=json", disk.source)).get("snapshots"):
                return tr("It has snapshots, and with a linked clone they could no longer be restored. Make a full clone "
                          "or delete them first.")
        return ""

    def _in_pool(self, path) -> bool:
        try:
            return self._find_volume(str(path)) is not None and os.access(path.parent, os.W_OK)
        except libvirt.libvirtError:
            return False

    def linked_clone(self, uuid, name) -> str:
        """Clon que comparte el disco actual: cada máquina guarda aparte solo lo que cambie."""
        self._check_name(name)
        if problem := self.linked_clone_problem(uuid):
            raise BackendError(problem)
        cfg, mapping = self.editable_config(uuid), {}
        try:
            for disk in cfg.disks:
                if disk.device != "disk" or not disk.source:
                    continue
                base = disks.freeze(Path(disk.source))
                pool = self._find_volume(disk.source).storagePoolLookupByVolume()
                new = base.with_name(ET.fromstring(self._volume_xml(pool, name, 1)).findtext("name"))
                disks.derive(base, new)
                mapping[disk.source] = str(new)
                self._refresh(pool)
            if stale := [el for el in cfg.root.findall("devices/disk") if el.find("backingStore") is not None]:
                for el in stale:  # describiría la cadena anterior
                    el.remove(el.find("backingStore"))
                self.conn.defineXML(cfg.to_xml())
            return self._define_new(cfg.make_clone(name, mapping))
        except BaseException:
            self._delete_volumes(mapping.values())  # la original sigue igual, sobre su base
            raise

    def clone(self, uuid, name, progress=None, cancelled=None) -> str:
        """Clon completo: copia los discos y genera UUID y MAC nuevos."""
        self._check_name(name)
        if self._dom(uuid).isActive():
            raise BackendError(tr("Shut down the machine before cloning it."))
        cfg = self.editable_config(uuid)
        disks = [d for d in cfg.disks if d.device == "disk" and d.source]
        mapping = {}
        try:
            for i, disk in enumerate(disks):
                src = self._find_volume(disk.source)
                report = (lambda p, i=i: progress((i * 100 + p) / len(disks))) if progress else None
                mapping[disk.source] = self._copy_volume(src, name, disk.format or "qcow2", report, cancelled)
                if cancelled and cancelled():
                    raise importer.Cancelled
            return self._define_new(cfg.make_clone(name, mapping))
        except BaseException:
            self._delete_volumes(mapping.values())
            raise

    def export(self, uuid, target, progress=None, cancelled=None) -> list[str]:
        """Guarda la máquina en un .ova. Devuelve lo que no viaja o conviene saber."""
        dom, cfg = self._dom(uuid), self.editable_config(uuid)
        if dom.isActive() or dom.hasManagedSaveImage():
            raise BackendError(tr("Shut down the machine before exporting it."))
        if not self.local:
            raise BackendError(tr("Only machines on this computer can be exported."))
        if cfg.root.find("os/type").get("arch", "x86_64") not in ("x86_64", "i686"):
            raise BackendError(tr("VirtualBox and VMware would not start it: only x86 machines are exported."))
        own = [d for d in cfg.disks if d.device == "disk" and d.source]
        for disk in own:
            if not os.access(disk.source, os.R_OK):
                raise BackendError(tr("Your user cannot read the disk {path}.", path=disk.source))
        exporter.export(exporter.Machine(
            cfg.name, cfg.os_id, cfg.memory, cfg.cpus, cfg.efi, cfg.description,
            [importer.SourceDisk(Path(d.source), d.format or "raw", Path(d.source).name) for d in own],
            len(cfg.nics)), target, progress, cancelled)
        notes = []
        if cfg.efi:
            notes.append(tr("It uses UEFI. VirtualBox does not read that from the file: before starting it, turn on EFI in "
                            "Settings → System."))
        if cfg.tpm:
            notes.append(tr("The TPM is not included: if the disk uses BitLocker, have the recovery key at hand."))
        if any(d.bus == "virtio" for d in own) and PRESETS[cfg.os_id].windows:
            notes.append(tr("The disk moves from virtio to SATA. If Windows does not boot, use safe mode once so that it "
                            "enables that controller."))
        if dom.snapshotNum():
            notes.append(tr("Snapshots are not included, only the current state."))
        if cfg.shares or any(n.forwards for n in cfg.nics):
            notes.append(tr("Shared folders and port forwarding are not included."))
        if any(n.kind != "user" for n in cfg.nics):
            notes.append(tr("All its network adapters become NAT."))
        return notes

    def _copy_volume(self, src, name, fmt, progress, cancelled, pool=None, was="") -> str:
        """pool: a otro lugar. was: el formato que tiene, si la copia va en otro."""
        pool, was = pool or src.storagePoolLookupByVolume(), was or fmt
        xml = self._volume_xml(pool, name, src.info()[1], fmt)
        folder = ET.fromstring(pool.XMLDesc()).findtext("target/path")
        if not (self.can_import and folder and os.access(folder, os.W_OK) and shutil.which("qemu-img")):
            # libvirt hace la copia y no se puede interrumpir a la mitad; el avance es lo que ya ocupa.
            new, size = ET.fromstring(xml).findtext("name"), src.info()[2]

            def look():
                if progress and size and fmt != "raw":  # raw reserva todo el sitio al empezar
                    progress(min(99, 100 * pool.storageVolLookupByName(new).info()[2] / size))
            with _watching(look):
                return pool.createXMLFrom(xml, src).path()
        target = Path(folder, ET.fromstring(xml).findtext("name"))
        importer.require_space(Path(folder), json.loads(importer.qemu_img(  # incluye lo que esté en sus bases
            "measure", "--output=json", "-O", fmt, "-f", was, src.path()))["required"])
        importer.copy_disk(["-f", was, src.path()], src.name(), target, fmt, progress, cancelled)
        self._refresh(pool)
        return str(target)

    # --- Instantáneas -------------------------------------------------------------
    def snapshots(self, uuid) -> list[Snapshot]:
        out = []
        own, dom = self.session and self.local, self._dom(uuid)
        full = not self._uefi_limit(dom)
        for snap in dom.listAllSnapshots():
            root = ET.fromstring(snap.getXMLDesc())
            title, description = _split_title(snap)
            out.append(Snapshot(
                snap.getName(), root.findtext("parent/name", ""), description,
                int(root.findtext("creationTime", "0")), root.findtext("state", ""),
                bool(snap.isCurrent()), full or own and firmware.has(uuid, snap), title))
        # La fecha solo tiene resolución de segundos: a igualdad, el padre va primero.
        parents = {s.name: s.parent for s in out}

        def depth(name):
            n = 0
            while name := parents.get(name):
                n += 1
            return n
        return sorted(out, key=lambda s: (s.created, depth(s.name)))

    def take_snapshot(self, uuid, name, description="") -> int:
        """Devuelve su fecha."""
        dom = self._dom(uuid)
        if not dom.isActive():
            self._update_nvram(dom)
        root = ET.Element("domainsnapshot")
        title = name or time.strftime(tr("Snapshot %Y-%m-%d %H.%M.%S"))
        used = {s.getName(): _split_title(s)[0] for s in dom.listAllSnapshots()}
        if title in used.values():
            raise BackendError(tr("There is already a snapshot called “{name}”.", name=title))
        name = _snapshot_id(title, used)
        if name != title:
            description = f"{TITLE}{title}\n{description}".strip()
        ET.SubElement(root, "name").text = name
        if description:
            ET.SubElement(root, "description").text = description
        self._require_no_accel3d(dom)
        self._require_no_shares(dom, tr("take a snapshot while the machine is running"))
        nvram = None
        flags = libvirt.VIR_DOMAIN_SNAPSHOT_CREATE_ATOMIC
        if DomainConfig(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)).efi:
            limit = self._uefi_limit(dom)
            if limit and dom.isActive():
                raise BackendError(limit)
            if limit:
                flags |= libvirt.VIR_DOMAIN_SNAPSHOT_CREATE_DISK_ONLY
                nvram = self._nvram(dom)  # sin límite, libvirt ya la incluye
        inside = self._disks_for_inside(dom) if flags & libvirt.VIR_DOMAIN_SNAPSHOT_CREATE_DISK_ONLY else {}
        snap = self._snapshot_inside(dom, root, inside) if inside else \
            dom.snapshotCreateXML(ET.tostring(root, encoding="unicode"), flags)
        if nvram:
            try:
                firmware.keep(uuid, snap, nvram)
            except OSError as exc:  # mejor ninguna que una a la que no se pueda volver
                snap.delete()
                raise BackendError(tr("The UEFI boot configuration could not be saved: {exc}", exc=exc)) from None
        return int(ET.fromstring(snap.getXMLDesc()).findtext("creationTime", "0"))

    def _disks_for_inside(self, dom) -> dict[str, str]:
        """Discos (destino: archivo) en los que BoxEmu puede guardar la instantánea; vacío si no puede en todos.

        Con UEFI, libvirt anterior a 10.10 hace un archivo aparte por instantánea, y al borrar una después de haber vuelto a
        otra puede dejar inservible una tercera (comprobado con la 10.0). Dentro del disco, como sin UEFI, no pasa.
        """
        if not (self.session and self.local) or any(map(_is_external, dom.listAllSnapshots())):
            return {}  # de las dos clases a la vez, no
        found = {}
        for el in ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)).iterfind("devices/disk"):
            if el.get("device", "disk") != "disk" or el.find("readonly") is not None:
                continue
            driver, source = el.find("driver"), el.find("source")
            path = source.get("file", "") if source is not None else ""
            if driver is None or driver.get("type") != "qcow2" or not os.access(path, os.W_OK):
                return {}
            found[el.find("target").get("dev")] = path
        return found

    @staticmethod
    def _snapshot_inside(dom, root, found):
        """Lo mismo que hace libvirt sin UEFI: la guarda qemu-img y se anota en libvirt, que después sabe volver y borrarla."""
        name, done = root.findtext("name"), []
        ET.SubElement(root, "state").text = "shutoff"
        ET.SubElement(root, "creationTime").text = str(int(time.time()))
        if dom.hasCurrentSnapshot():
            ET.SubElement(ET.SubElement(root, "parent"), "name").text = dom.snapshotCurrent().getName()
        ET.SubElement(root, "memory", snapshot="no")
        own = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE))
        listed = ET.SubElement(root, "disks")
        for target in (el.get("dev") for el in own.iterfind("devices/disk/target")):
            ET.SubElement(listed, "disk", name=target, snapshot="internal" if target in found else "no")
        root.append(own)
        try:
            for path in found.values():
                importer.qemu_img("snapshot", "-c", name, path)
                done.append(path)
            return dom.snapshotCreateXML(ET.tostring(root, encoding="unicode"), libvirt.VIR_DOMAIN_SNAPSHOT_CREATE_REDEFINE
                                         | libvirt.VIR_DOMAIN_SNAPSHOT_CREATE_CURRENT)
        except BaseException:
            for path in done:
                importer.qemu_img("snapshot", "-d", name, path)
            raise

    @staticmethod
    def _require_no_branches(dom, snap):
        """Con archivos aparte, tras volver a una anterior libvirt puede estropear otras al borrar: mejor no borrar ninguna."""
        snaps = dom.listAllSnapshots()
        if not _is_external(snap):
            return
        now = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        for s in snaps:
            made = {d.get("name"): d.find("source").get("file") for d in ET.fromstring(s.getXMLDesc()).iterfind("disks/disk")
                    if d.get("snapshot") == "external" and d.find("source") is not None}
            after = [ET.fromstring(c.getXMLDesc()).find("domain") for c in s.listAllChildren()]
            users = after + ([now] if s.isCurrent() else [])
            if len(users) != 1 or any(_disk_files(users[0]).get(name) != path for name, path in made.items()):
                raise BackendError(tr(
                    "This machine went back to an earlier snapshot, and with this version of libvirt deleting one could damage the "
                    "others. A full clone of the machine starts without snapshots."))

    def snapshot_limit(self, cfg: DomainConfig) -> str:
        """Por qué solo admite instantáneas apagada; vacío si no hay límite."""
        return versions.uefi_limit(self._version(), cfg.nvram_format == "qcow2") if cfg.efi else ""

    def _uefi_limit(self, dom) -> str:
        return versions.uefi_limit(self._version(), DomainConfig(
            dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)).nvram_format == "qcow2")

    def _nvram(self, dom) -> Path | None:
        if not (self.session and self.local):
            return None
        return firmware.nvram(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))

    @staticmethod
    def _snapshot(dom, name):
        """Por su nombre en libvirt o por el que se ve."""
        snaps = dom.listAllSnapshots()
        return next((s for s in snaps if s.getName() == name), None) or next(
            (s for s in snaps if _split_title(s)[0] == name), None) or dom.snapshotLookupByName(name)

    def restore_snapshot(self, uuid, name):
        dom = self._dom(uuid)
        snap = self._snapshot(dom, name)
        dom.revertToSnapshot(snap)
        nvram = self._nvram(dom)
        if nvram and not dom.isActive():
            try:
                firmware.bring_back(uuid, snap, nvram)
            except OSError as exc:
                raise BackendError(tr("The disks were restored, but not the UEFI boot configuration: {exc}",
                                      exc=exc)) from None

    def delete_snapshot(self, uuid, name):
        dom = self._dom(uuid)
        snap = self._snapshot(dom, name)
        self._require_no_branches(dom, snap)
        kept = firmware.kept(uuid, snap)
        try:
            snap.delete()
        except libvirt.libvirtError as exc:
            if "Invalid job ID" not in str(exc):
                raise
            raise BackendError(tr("With this version of libvirt, a snapshot whose name has spaces or accents can only be deleted "
                                  "with the machine powered off.")) from None
        if self.session and self.local:
            firmware.forget(kept)


__all__ = ["Host", "VM", "NewVM", "Snapshot", "BackendError", "Disk", "Nic", "SharedFolder",
           "GuestTools", "explain"]


from . import storage  # noqa: E402 — usa lo de este módulo
