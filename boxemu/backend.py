"""Operaciones sobre libvirt. Sin Qt; todas las llamadas pueden bloquear."""
from __future__ import annotations

import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import libvirt
import libvirt_qemu

from . import importer
from .domxml import ARCHES, PRESETS, Disk, DomainConfig, Nic, SharedFolder, new_domain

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


STATE_TEXT = {RUNNING: "Corriendo", PAUSED: "Pausada", OFF: "Apagada", SAVED: "Guardada",
              STOPPING: "Apagándose", CRASHED: "Abortada"}


class BackendError(Exception):
    pass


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


@dataclass(frozen=True)
class GuestTools:
    spice: bool  # spice-vdagent: portapapeles y resolución
    agent: bool  # qemu-guest-agent: apagado ordenado e IP
    ips: tuple[str, ...]


VIRTIO_WIN_URL = ("https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/"
                  "stable-virtio/virtio-win.iso")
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
        text += ("\n\nPista: en la conexión del sistema QEMU corre como otro usuario y no puede "
                 "leer tu carpeta personal. Mueve el archivo a /var/lib/libvirt/images o crea "
                 "la máquina en la conexión de usuario.")
    return text


def _optional(query) -> int:
    """Consulta que no todos los hipervisores implementan (LXC, bhyve…)."""
    try:
        return query()
    except libvirt.libvirtError as exc:
        if exc.get_error_code() == libvirt.VIR_ERR_NO_SUPPORT:
            return 0
        raise


class Host:
    """Una conexión de libvirt."""

    def __init__(self, uri: str):
        self.uri = uri
        self._conn = None
        self._forward_lock = threading.Lock()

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

    def host_limits(self) -> tuple[int, int]:
        """(MiB de RAM, CPUs lógicas) del anfitrión."""
        info = self.conn.getInfo()
        return info[1], info[2]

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
            return "El registro no está disponible para esta conexión."
        try:
            return path.read_text(errors="replace")[-200_000:]
        except OSError as exc:
            return f"No se pudo leer {path}: {exc.strerror}"

    def start(self, uuid) -> list[str]:
        """Inicia o reanuda. Devuelve avisos que no impiden usar la máquina."""
        dom = self._dom(uuid)
        if dom.isActive():
            dom.resume()
            return []
        dom.create()
        return self.sync_forwards(uuid)

    def pause(self, uuid):
        self._dom(uuid).suspend()

    def shutdown(self, uuid):
        self._dom(uuid).shutdown()

    def reset(self, uuid):
        self._dom(uuid).reset()

    def power_off(self, uuid):
        self._dom(uuid).destroy()

    @staticmethod
    def _require_no_shares(dom, action):
        if dom.isActive() and DomainConfig(dom.XMLDesc()).shares:
            raise BackendError(f"No se puede {action} mientras haya carpetas compartidas "
                               "conectadas. Quítalas en Dispositivos → Carpetas compartidas, o "
                               "apaga la máquina.")

    def save_state(self, uuid):
        dom = self._dom(uuid)
        self._require_no_shares(dom, "guardar el estado")
        dom.managedSave()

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
            active, section = set(), ""
            for line in monitor("info usernet").splitlines():
                if match := re.search(r"\((\S+)\):$", line):
                    section = match[1]
                elif match := re.match(r"\s*(TCP|UDP)\[HOST_FORWARD\]\s+\d+\s+\S+\s+(\d+)", line):
                    active.add((section, match[1].lower(), int(match[2])))
            warnings = []
            for mac, rules in wanted.items():
                for f in rules:
                    if mac not in netdevs or (netdevs[mac], f.proto, f.host_port) in active:
                        continue
                    if error := monitor(f"hostfwd_add {netdevs[mac]} {f.rule}"):
                        warnings.append(f"No se pudo reenviar el puerto {f.host_port}/{f.proto} "
                                        f"(¿en uso o menor que 1024?): {error}")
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
            raise BackendError("No hay ningún pool de almacenamiento activo en esta conexión.")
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
    def _volume_xml(pool, stem, capacity, fmt="qcow2") -> str:
        Host._refresh(pool)
        taken = set(pool.listVolumes())
        stem = re.sub(r"[/\s]+", "-", stem)
        name, n = f"{stem}.{fmt}", 1
        while name in taken:
            name, n = f"{stem}-{n}.{fmt}", n + 1
        root = ET.Element("volume")
        ET.SubElement(root, "name").text = name
        ET.SubElement(root, "capacity", unit="bytes").text = str(capacity)
        ET.SubElement(ET.SubElement(root, "target"), "format", type=fmt)
        return ET.tostring(root, encoding="unicode")

    def create_disk(self, stem, gib, pool="") -> str:
        p = self._pool(pool)
        return p.createXML(self._volume_xml(p, stem, gib * 2**30)).path()

    def _find_volume(self, path):
        try:
            return self.conn.storageVolLookupByPath(path)
        except libvirt.libvirtError:
            # Archivo creado fuera de la API de pools (p. ej. un snapshot externo).
            for pool in self.conn.listAllStoragePools(
                    libvirt.VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE):
                target = ET.fromstring(pool.XMLDesc()).findtext("target/path")
                if target and Path(target) == Path(path).parent:
                    self._refresh(pool)
                    return self.conn.storageVolLookupByPath(path)
            raise

    def disk_size(self, path) -> int:
        return self._find_volume(path).info()[1]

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
            raise BackendError("El nombre no puede estar vacío ni contener «/».")
        if any(d.name() == name for d in self.conn.listAllDomains()):
            raise BackendError(f"Ya existe una máquina llamada «{name}».")

    def create(self, spec: NewVM) -> str:
        self._check_name(spec.name)
        if spec.iso and self.local and not Path(spec.iso).is_file():
            raise BackendError(f"No existe la imagen ISO: {spec.iso}")
        networks = self.networks() if not self.session else []
        network = "default" if "default" in networks or not networks else networks[0]
        cfg = new_domain(spec.name, spec.os_id, spec.memory, spec.cpus, virt=spec.virt, arch=spec.arch,
                         efi=spec.efi, session=self.session, network=network)
        created = []
        try:
            if spec.disk_gib:
                path = self.create_disk(spec.name, spec.disk_gib, spec.pool)
                created.append(path)
                cfg.add_disk(path, PRESETS[spec.os_id].bus if spec.arch == "x86_64" else "virtio")
            cfg.add_disk(spec.iso, "sata" if spec.arch == "x86_64" else "scsi", "cdrom")
            return self.conn.defineXML(cfg.to_xml()).UUIDString()
        except Exception:
            self._delete_volumes(created)
            raise

    @property
    def can_import(self) -> bool:
        """Los discos se escriben directamente en la carpeta del pool del usuario."""
        return self.session and self.local

    def import_appliance(self, vm: importer.Appliance, progress=None, cancelled=None) -> str:
        """Crea una máquina con copias qcow2 de los discos de otra aplicación."""
        self._check_name(vm.name)
        if not self.can_import:
            raise BackendError("Solo se puede importar en la conexión de usuario de este equipo.")
        pool = self._pool()
        folder = Path(ET.fromstring(pool.XMLDesc()).findtext("target/path"))
        importer.require_space(folder, sum(importer.check_disk(d) for d in vm.disks))
        virt = "kvm" if ("x86_64", "kvm") in self.guests() else "qemu"
        cfg = new_domain(vm.name, vm.os_id, vm.memory, vm.cpus, virt=virt, efi=vm.efi)
        cfg.description = vm.description
        cfg.set_nics(vm.nics)
        created = []
        try:
            for i, disk in enumerate(vm.disks):
                name = ET.fromstring(self._volume_xml(pool, vm.name, 1)).findtext("name")
                report = (lambda p, i=i: progress((i * 100 + p) / len(vm.disks))) if progress else None
                importer.convert_disk(disk, folder / name, report, cancelled)
                created.append(folder / name)
                cfg.add_disk(str(folder / name), "sata")
            cfg.add_disk("", "sata", "cdrom")
            self._refresh(pool)
            return self.conn.defineXML(cfg.to_xml()).UUIDString()
        except BaseException:
            for path in created:
                path.unlink(missing_ok=True)
            self._refresh(pool)
            raise

    def editable_config(self, uuid) -> DomainConfig:
        # SECURE conserva las contraseñas VNC/SPICE al redefinir.
        return DomainConfig(self._dom(uuid).XMLDesc(
            libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE))

    def apply_config(self, uuid, cfg: DomainConfig, new_disks=()) -> list[str]:
        """Guarda cfg; new_disks es una lista de (GiB, bus) por crear y conectar.

        El reenvío de puertos y las carpetas compartidas se aplican al momento; el
        resto, en el próximo inicio.
        """
        dom = self._dom(uuid)
        before = {(n.mac, f) for n in self.editable_config(uuid).nics for f in n.forwards}
        old_name = dom.name()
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
            for gib, bus in new_disks:
                path = self.create_disk(cfg.name, gib)
                created.append(path)
                cfg.add_disk(path, bus)
            self.conn.defineXML(cfg.to_xml())
        except Exception:
            self._delete_volumes(created)
            if renamed:
                self._dom(uuid).rename(old_name)
            raise
        after = {(n.mac, f) for n in cfg.nics for f in n.forwards}
        return (self.sync_forwards(uuid, [(mac, f.endpoint) for mac, f in before - after])
                + self._sync_shares(uuid))

    def set_group(self, uuids, name):
        """Mueve máquinas a un grupo; con nombre vacío las saca de él."""
        for uuid in uuids:
            cfg = self.editable_config(uuid)
            cfg.group = name.strip()
            self.conn.defineXML(cfg.to_xml())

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
            raise BackendError("Hay dos carpetas compartidas con el mismo nombre.")
        for share in set(shares) - set(cfg.shares):
            if self.local and not Path(share.path).is_dir():
                raise BackendError(f"No existe la carpeta {share.path}")
        cfg.set_shares(shares, self.share_idmap(cfg.os_id))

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
                    warnings.append(f"«{share.name}» se quitará al apagar: {exc}")
        for share, el in wanted.items():
            if share in live.shares:
                continue
            if not live.shared_memory:
                warnings.append(f"«{share.name}» se conectará cuando apagues y vuelvas a iniciar.")
                continue
            el = ET.fromstring(ET.tostring(el))
            for address in el.findall("address"):  # la fija la máquina en marcha
                el.remove(address)
            try:
                dom.attachDeviceFlags(ET.tostring(el, encoding="unicode"),
                                      libvirt.VIR_DOMAIN_AFFECT_LIVE)
            except libvirt.libvirtError as exc:
                warnings.append(f"«{share.name}» se conectará en el próximo inicio: {exc}")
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

    def change_media(self, uuid, target, path):
        """Cambia un CD/DVD, también con la máquina encendida."""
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
        gone = (libvirt.VIR_ERR_NO_DOMAIN, libvirt.VIR_ERR_NO_DOMAIN_SNAPSHOT,
                libvirt.VIR_ERR_NO_STORAGE_POOL, libvirt.VIR_ERR_NO_STORAGE_VOL)
        for attempt in range(5):
            try:
                return self._removable_disks(uuid)
            except libvirt.libvirtError as exc:
                # Algo desapareció a mitad del recorrido: se recalcula entero.
                if exc.get_error_code() not in gone or attempt == 4:
                    raise
                time.sleep(0.2)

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
            raise BackendError("Apaga la máquina antes de eliminarla.")
        disks = self.removable_disks(uuid) if with_disks else []
        flags = (libvirt.VIR_DOMAIN_UNDEFINE_MANAGED_SAVE
                 | libvirt.VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA)
        if dom.XMLDesc().find("<nvram") >= 0:
            flags |= libvirt.VIR_DOMAIN_UNDEFINE_NVRAM
        dom.undefineFlags(flags)
        return self._delete_volumes(disks)

    def clone(self, uuid, name) -> str:
        """Clon completo: copia los discos y genera UUID y MAC nuevos."""
        self._check_name(name)
        if self._dom(uuid).isActive():
            raise BackendError("Apaga la máquina antes de clonarla.")
        cfg = self.editable_config(uuid)
        mapping = {}
        try:
            for disk in cfg.disks:
                if disk.device != "disk" or not disk.source:
                    continue
                src = self._find_volume(disk.source)
                pool = src.storagePoolLookupByVolume()
                xml = self._volume_xml(pool, name, src.info()[1], disk.format or "qcow2")
                mapping[disk.source] = pool.createXMLFrom(xml, src).path()
            return self.conn.defineXML(cfg.make_clone(name, mapping).to_xml()).UUIDString()
        except Exception:
            self._delete_volumes(mapping.values())
            raise

    # --- Instantáneas -------------------------------------------------------------
    def snapshots(self, uuid) -> list[Snapshot]:
        out = []
        for snap in self._dom(uuid).listAllSnapshots():
            root = ET.fromstring(snap.getXMLDesc())
            out.append(Snapshot(
                snap.getName(), root.findtext("parent/name", ""), root.findtext("description", ""),
                int(root.findtext("creationTime", "0")), root.findtext("state", ""),
                bool(snap.isCurrent())))
        # La fecha solo tiene resolución de segundos: a igualdad, el padre va primero.
        parents = {s.name: s.parent for s in out}

        def depth(name):
            n = 0
            while name := parents.get(name):
                n += 1
            return n
        return sorted(out, key=lambda s: (s.created, depth(s.name)))

    def take_snapshot(self, uuid, name, description=""):
        dom = self._dom(uuid)
        root = ET.Element("domainsnapshot")
        ET.SubElement(root, "name").text = name or time.strftime("Instantánea %Y-%m-%d %H.%M.%S")
        if description:
            ET.SubElement(root, "description").text = description
        self._require_no_shares(dom, "tomar una instantánea con la máquina encendida")
        flags = libvirt.VIR_DOMAIN_SNAPSHOT_CREATE_ATOMIC
        if DomainConfig(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)).efi:
            # libvirt no admite snapshots internos con firmware pflash.
            if dom.isActive():
                raise BackendError("Las máquinas UEFI solo admiten instantáneas estando apagadas.")
            flags |= libvirt.VIR_DOMAIN_SNAPSHOT_CREATE_DISK_ONLY
        dom.snapshotCreateXML(ET.tostring(root, encoding="unicode"), flags)

    def restore_snapshot(self, uuid, name):
        dom = self._dom(uuid)
        dom.revertToSnapshot(dom.snapshotLookupByName(name))

    def delete_snapshot(self, uuid, name):
        self._dom(uuid).snapshotLookupByName(name).delete()


__all__ = ["Host", "VM", "NewVM", "Snapshot", "BackendError", "Disk", "Nic", "SharedFolder",
           "GuestTools", "explain"]
