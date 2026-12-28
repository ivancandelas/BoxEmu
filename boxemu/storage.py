"""Ubicaciones (pools de libvirt) y lo que se le hace a un disco sin cambiar su máquina: conectar en caliente y compactar. Sin Qt."""
from __future__ import annotations

import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from . import backend, disks
from .backend import BackendError
from .domxml import DomainConfig
from .i18n import tr
from .importer import Cancelled
from .virt import libvirt

HOT = ("virtio", "scsi", "usb")  # conectores que admiten poner y quitar discos con la máquina encendida
FORBIDDEN = ("/", "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib64", "/proc", "/root", "/run", "/sbin", "/sys", "/tmp", "/usr", "/var")
STOPPED = "stopped"
UNPLUG = 12  # segundos que se espera a que el sistema de dentro suelte el disco


# --- Ubicaciones ----------------------------------------------------------------------------
def places(host) -> list:
    """También las detenidas, por ejemplo por estar en un disco que no está conectado."""
    from .media import PLACE, Medium
    found = []
    for pool in host.conn.listAllStoragePools():
        try:
            root = ET.fromstring(pool.XMLDesc())
            active, free = bool(pool.isActive()), pool.info()[3]
        except libvirt.libvirtError as exc:
            if exc.get_error_code() == libvirt.VIR_ERR_NO_STORAGE_POOL:
                continue  # otro programa la quitó mientras tanto
            raise
        if root.get("type") in ("dir", "fs", "netfs"):
            folder = root.findtext("target/path", "")
            found.append(Medium(PLACE, host.uri, pool.name(), pool.name(), folder, -1, free if active else 0, "" if active else STOPPED,
                                drive=drive(host, folder) if active else ""))
    if host.session and host.local and backend.SESSION_POOL not in {m.name for m in found}:  # se crea al usarla por primera vez
        found.append(Medium(PLACE, host.uri, backend.SESSION_POOL, backend.SESSION_POOL, str(backend.SESSION_DIR), 0, 0, "", drive=drive(host, Path.home())))
    return found


def drive(host, folder) -> str:
    """Identifica el disco donde está la carpeta, para saber cuáles comparten el espacio libre. En otro equipo no se sabe."""
    try:
        return str(os.stat(folder).st_dev) if host.local else ""
    except OSError:
        return ""


def _check_name(host, name):
    if not re.fullmatch(r"[^\W_][\w .-]{0,49}", name) or name != name.strip():
        raise BackendError(tr("Write a name without slashes or symbols."))
    if name in {p.name() for p in host.conn.listAllStoragePools()} | ({backend.SESSION_POOL} if host.session else set()):
        raise BackendError(tr("There is already a location with that name."))


def place_problem(folder, local=True) -> str:
    """Por qué no sirve esa carpeta, o vacío."""
    if not folder.startswith("/"):
        return tr("Choose the folder.")
    path = os.path.normpath(folder)
    if path in FORBIDDEN or path == str(Path.home()):
        return tr("Choose a folder just for this: that one has other files of the system or yours.")
    if local and not os.path.isdir(path):
        return tr("That folder does not exist.")
    return ""


def unreachable(folder) -> str:
    """La carpeta de más arriba en la que no puede entrar el usuario de QEMU de la conexión del sistema, o vacío."""
    path = Path(folder)
    for step in (*reversed(path.parents), path):
        try:
            if not step.stat().st_mode & 0o001:
                return str(step)
        except OSError:
            return ""
    return ""


def add_place(host, name, folder):
    """Registra una carpeta que ya existe; no cambia lo que haya dentro."""
    if problem := place_problem(folder, host.local):
        raise BackendError(problem)
    folder = os.path.normpath(folder)
    _check_name(host, name)
    if host.session and not os.access(folder, os.W_OK):
        raise BackendError(tr("You do not have permission to write in that folder."))
    if other := next((m.name for m in places(host) if m.place == folder), ""):
        raise BackendError(tr("That folder is already the location “{name}”.", name=other))
    root = ET.Element("pool", type="dir")
    ET.SubElement(root, "name").text = name
    ET.SubElement(ET.SubElement(root, "target"), "path").text = folder
    pool = host.conn.storagePoolDefineXML(ET.tostring(root, encoding="unicode"))
    try:
        pool.create()
        pool.setAutostart(1)
    except libvirt.libvirtError:
        if pool.isActive():
            pool.destroy()
        pool.undefine()
        raise


def start_place(host, name):
    host.conn.storagePoolLookupByName(name).create()


def refresh_place(host, name):
    """Para ver lo que se haya copiado a la carpeta por fuera."""
    host._refresh(host._pool(name))


def _named_by(host, name) -> list[str]:
    """Máquinas que nombran la ubicación en vez de la ruta del disco; BoxEmu no las crea así."""
    return [d.name() for d in host.conn.listAllDomains() if any(
        s.get("pool") == name for s in ET.fromstring(d.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)).iterfind("devices/disk/source"))]


def _forget(host, name) -> tuple:
    """Deja de usarla. Devuelve lo que hace falta para ponerla otra vez."""
    if host.session and name == backend.SESSION_POOL:
        raise BackendError(tr("BoxEmu needs it: it is where it keeps your machines."))
    if users := _named_by(host, name):
        raise BackendError(tr("It is used by {names}.", names=", ".join(users)))
    pool = host.conn.storagePoolLookupByName(name)
    saved = pool.XMLDesc(libvirt.VIR_STORAGE_XML_INACTIVE) if pool.isPersistent() else pool.XMLDesc(), bool(pool.isActive()), bool(
        pool.isPersistent() and pool.autostart())
    persistent = pool.isPersistent()
    if saved[1]:
        pool.destroy()  # así llama libvirt a detenerla: no toca los archivos
    if persistent:
        try:
            pool.undefine()
        except libvirt.libvirtError:
            if saved[1]:
                pool.create()
            raise
    return saved


def _restore(host, xml, active, autostart):
    pool = host.conn.storagePoolDefineXML(xml)
    pool.setAutostart(autostart)
    if active:
        pool.create()


def remove_place(host, name):
    """La quita de la lista. La carpeta y sus archivos se quedan como están."""
    _forget(host, name)


def rename_place(host, name, new):
    _check_name(host, new)
    saved = _forget(host, name)
    root = ET.fromstring(saved[0])
    root.find("name").text = new
    for tag in ("uuid", "capacity", "allocation", "available"):
        for el in root.findall(tag):
            root.remove(el)
    try:
        _restore(host, ET.tostring(root, encoding="unicode"), *saved[1:])
    except libvirt.libvirtError:
        try:
            half = host.conn.storagePoolLookupByName(new)
            half.undefine()
        except libvirt.libvirtError:
            pass  # no llegó a crearse
        _restore(host, *saved)
        raise


# --- Con la máquina encendida ---------------------------------------------------------------
def _live(xml) -> ET.Element:
    """El disco sin lo que libvirt le asignó para el próximo inicio: ahora puede estar ocupado."""
    el = ET.fromstring(xml)
    for tag in ("address", "alias"):
        for old in el.findall(tag):
            el.remove(old)
    return el


def plug(host, uuid, path) -> str:
    """Conecta ya un disco que está en la configuración. Devuelve por qué no se pudo, o vacío; en ese caso lo verá al volver a iniciar."""
    dom = host._dom(uuid)
    if not dom.isActive():
        return ""
    cfg = DomainConfig(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
    disk = next(d for d in cfg.disks if d.source == path)
    later = tr("“{name}” is running: it will see the disk the next time it starts.", name=dom.name())
    if disk.bus not in HOT:
        return later
    if disk.target in {d.target for d in DomainConfig(dom.XMLDesc()).disks}:
        return later  # ese nombre lo tiene todavía uno que se quitó
    try:
        scsi = lambda xml: next((c for c in ET.fromstring(xml).iterfind("devices/controller") if c.get("type") == "scsi"), None)
        if disk.bus == "scsi" and scsi(dom.XMLDesc()) is None:
            controller = scsi(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
            dom.attachDeviceFlags(f'<controller type="scsi" index="0" model="{controller.get("model")}"/>', libvirt.VIR_DOMAIN_AFFECT_LIVE)
        dom.attachDeviceFlags(ET.tostring(_live(ET.tostring(cfg.disk_element(disk.target))), encoding="unicode"), libvirt.VIR_DOMAIN_AFFECT_LIVE)
    except libvirt.libvirtError as exc:
        return f"{later}\n\n{exc}"
    return ""


def system_disk(cfg: DomainConfig) -> str:
    """El disco del que arranca: quitarlo con la máquina encendida la estropearía."""
    order = {el.find("target").get("dev"): int(el.find("boot").get("order")) for el in cfg.root.findall("devices/disk")
             if el.get("device", "disk") == "disk" and el.find("boot") is not None}
    return min(order, key=order.get) if order else next((d.target for d in cfg.disks if d.device == "disk"), "")


def unplug(host, uuid, path) -> str:
    """Desconecta un disco de su máquina, también encendida. El archivo se queda. Devuelve un aviso o vacío."""
    dom = host._dom(uuid)
    if host._describe(dom).state == "saved":
        raise BackendError(tr("“{name}” has a saved state. Start it or discard the state first.", name=dom.name()))
    if dom.isActive():
        now = DomainConfig(dom.XMLDesc())
        disk = next((d for d in now.disks if d.source == path), None)
        if disk:
            if disk.target == system_disk(now):
                raise BackendError(tr("“{name}” starts from this disk. Shut it down before disconnecting it.", name=dom.name()))
            if disk.bus not in HOT:
                raise BackendError(tr("Its connector ({bus}) does not allow this while “{name}” is running. Shut it down first.",
                                      bus=disk.bus.upper(), name=dom.name()))
            dom.detachDeviceFlags(ET.tostring(now.disk_element(disk.target), encoding="unicode"), libvirt.VIR_DOMAIN_AFFECT_LIVE)
            end = time.monotonic() + UNPLUG
            while any(d.source == path for d in DomainConfig(dom.XMLDesc()).disks):  # el sistema de dentro tiene que aceptarlo
                if time.monotonic() > end:
                    raise BackendError(tr("The system inside “{name}” did not release the disk. Unmount it there and try again.", name=dom.name()))
                time.sleep(0.2)
    cfg = host.editable_config(uuid)
    for disk in [d for d in cfg.disks if d.source == path]:
        cfg.remove_disk(disk.target)
    host.conn.defineXML(cfg.to_xml())
    return ""


# --- Compactar ------------------------------------------------------------------------------
def compact(host, path, progress=None, cancelled=None) -> int:
    """Devuelve al equipo el espacio que el disco ocupa y ya no usa. Devuelve los bytes recuperados."""
    vol = host._find_volume(path)
    before, users = vol.info()[2], [d for d in host.conn.listAllDomains() if host._uses(d, path)]
    if running := next((d for d in users if d.isActive()), None):
        return _trim(host, running, path, before)
    root = ET.fromstring(vol.XMLDesc())
    fmt = root.find("target/format").get("type", "raw")
    if fmt not in disks.DIRECT:
        raise BackendError(tr("Only qcow2 and raw disks can be compacted."))
    if root.findtext("backingStore/path") or path in host._backing_files([path]).values():
        raise BackendError(tr("It shares data with a linked clone, so it cannot be compacted."))
    host._check_quiet(users)
    if not (host.local and os.access(Path(path).parent, os.W_OK)):
        new, note = host._move_disk(vol, Path(path), Path(path).stem, fmt, fmt, "", users, progress, cancelled)
        return max(0, before - host._find_volume(new).info()[2])
    copy = host._copy_volume(vol, Path(path).stem + "-compact", fmt, progress, cancelled)
    try:
        if cancelled and cancelled():
            raise Cancelled
        host._check_quiet(users)  # pudo encenderse mientras se copiaba
        after = os.stat(copy).st_blocks * 512
        if after >= os.stat(path).st_blocks * 512:
            return 0
        os.chmod(copy, os.stat(path).st_mode & 0o777)
        freed = os.stat(path).st_blocks * 512 - after
        os.replace(copy, path)
        return freed
    finally:
        Path(copy).unlink(missing_ok=True)
        host._refresh(vol.storagePoolLookupByVolume())


def _trim(host, dom, path, before) -> int:
    """Encendida, es el sistema de dentro quien dice qué ya no usa."""
    try:
        dom.fSTrim(None, 0, 0)
    except libvirt.libvirtError as exc:
        raise BackendError(tr("“{name}” is running and its system could not be asked to free the space. Shut it down and try again.",
                              name=dom.name()) + f"\n\n{exc}") from None
    host._refresh(host._find_volume(path).storagePoolLookupByVolume())
    return max(0, before - host._find_volume(path).info()[2])
