"""Lee máquinas de VirtualBox y VMware (.ova, .ovf, .vbox, .vmx) y convierte sus discos.

No usa Qt ni libvirt. Los originales solo se leen. Como un archivo puede venir de
cualquier sitio, los discos no pueden apuntar a archivos fuera de su carpeta.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tarfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import unquote

from .domxml import Forward, Nic, guess_os

FILTER = "Máquinas virtuales (*.ova *.ovf *.vbox *.vmx)"
DISK_FORMATS = {".vmdk": "vmdk", ".vdi": "vdi", ".vhd": "vpc", ".vhdx": "vhdx", ".hdd": "parallels"}
NIC_MODELS = {"82540em": "e1000", "82543gc": "e1000", "82545em": "e1000", "e1000": "e1000",
              "e1000e": "e1000e", "82574l": "e1000e", "virtio": "virtio", "vmxnet3": "vmxnet3",
              "am79c970a": "pcnet", "am79c973": "pcnet", "pcnet32": "pcnet", "vlance": "pcnet",
              "flexible": "pcnet"}
MAX_CONFIG = 16 * 2**20  # una configuración mayor no es normal


class ApplianceError(Exception):
    """La máquina no se puede importar; el mensaje explica por qué."""


class Cancelled(Exception):
    pass


@dataclass(frozen=True)
class SourceDisk:
    path: Path
    fmt: str
    name: str
    offset: int = 0  # posición dentro de un .ova
    size: int = 0  # 0 = el archivo entero

    @property
    def spec(self) -> str:
        """Descripción para qemu-img, sin que tenga que adivinar el formato."""
        node = {"driver": "file", "filename": str(self.path)}
        if self.size:
            node = {"driver": "raw", "offset": self.offset, "size": self.size, "file": node}
        return "json:" + json.dumps({"driver": self.fmt, "file": node})


@dataclass
class Appliance:
    name: str
    os_id: str = "other"
    memory: int = 1024  # MiB
    cpus: int = 1
    efi: bool = False
    description: str = ""
    disks: list[SourceDisk] = field(default_factory=list)
    nics: list[Nic] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # lo que cambia o conviene revisar


def read_appliance(path) -> Appliance:
    path = Path(path).resolve()
    reader = {".ova": _read_ova, ".ovf": _read_ovf, ".vbox": _read_vbox, ".vmx": _read_vmx}.get(
        path.suffix.lower())
    if not reader:
        raise ApplianceError("Elige un archivo .ova, .ovf, .vbox o .vmx.")
    if not path.is_file():
        raise ApplianceError(f"No existe el archivo: {path}")
    try:
        vm = reader(path)
    except (ET.ParseError, tarfile.TarError, UnicodeError, ValueError) as exc:
        raise ApplianceError(f"El archivo está dañado o no se entiende: {exc}") from exc
    if not vm.disks:
        vm.notes.append("La máquina no tiene discos duros.")
    if vm.efi:
        vm.notes.append("Usa UEFI: se crea un firmware nuevo. Si no arranca, elige el disco en el "
                        "menú de arranque (Esc al encender).")
    if vm.os_id == "win11":
        vm.notes.append("Se crea un TPM nuevo: si el disco usa BitLocker, Windows pedirá la clave de "
                        "recuperación.")
    return vm


# --- Utilidades ---------------------------------------------------------------------
def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1]


def _strip(root):
    """Quita los espacios de nombres: cada versión del formato usa los suyos."""
    for el in root.iter():
        el.tag = _local(el.tag)
        el.attrib = {_local(k): v for k, v in el.attrib.items()}
    return root


def _config_text(path) -> bytes:
    if path.stat().st_size > MAX_CONFIG:
        raise ApplianceError("El archivo de configuración es demasiado grande.")
    return path.read_bytes()


def _disk(path: Path) -> SourceDisk:
    fmt = DISK_FORMATS.get(path.suffix.lower())
    if not fmt:
        raise ApplianceError(f"Formato de disco no admitido: {path.name}")
    if not path.is_file():
        raise ApplianceError(f"Falta el disco: {path}")
    return SourceDisk(path, fmt, path.name)


def _mac(text) -> str:
    digits = re.sub(r"[^0-9a-f]", "", (text or "").lower())
    if len(digits) != 12 or int(digits[:2], 16) & 1:  # ausente, o de multidifusión
        return ""
    return ":".join(digits[i:i + 2] for i in range(0, 12, 2))


def _nic(model, mac="", connected=True, forwards=()) -> Nic:
    return Nic("user", "", NIC_MODELS.get(model.lower(), "e1000"), _mac(mac), connected,
               tuple(forwards))


def _os_id(*texts) -> str:
    for text in filter(None, texts):
        text = text.lower().replace("_", "").replace("-", "")
        if re.match(r"windows11|win11", text):
            return "win11"
        if text.startswith("win"):
            return "win10"
        if re.match(r"rhel|redhat|oracle|sles|asianux|photon|coreos|vmkernel", text):
            return "linux"
        if found := guess_os(text):
            return found
    return "other"


def _review_controllers(vm: Appliance, kinds: set[str]):
    """Los discos pasan a SATA, que es lo que casi todos los sistemas saben arrancar."""
    if vm.os_id.startswith("win") and kinds - {"sata"}:
        vm.notes.append("El disco pasa de otro controlador a SATA. Si Windows no arranca, usa el modo "
                        "seguro una vez para que active ese controlador.")


def _review_networks(vm: Appliance, others: bool):
    if others:
        vm.notes.append("Las redes puente, internas o solo-anfitrión pasan a NAT.")


# --- OVF y OVA ------------------------------------------------------------------------
def _read_ova(path):
    with tarfile.open(path, "r:") as tar:
        members = {m.name: m for m in tar if m.isfile()}
        config = next((m for n, m in members.items() if n.lower().endswith(".ovf")), None)
        if not config:
            raise ApplianceError("El archivo .ova no contiene la descripción de la máquina.")
        if config.size > MAX_CONFIG:
            raise ApplianceError("El archivo de configuración es demasiado grande.")
        text = tar.extractfile(config).read()

    def find(href):
        member = members.get(href)
        if not member:
            raise ApplianceError(f"Falta un disco dentro del archivo: {href}")
        fmt = DISK_FORMATS.get(Path(href).suffix.lower())
        if not fmt:
            raise ApplianceError(f"Formato de disco no admitido: {href}")
        return SourceDisk(path, fmt, href, member.offset_data, member.size)
    return _parse_ovf(text, find, path.stem)


def _read_ovf(path):
    def find(href):
        target = (path.parent / href).resolve()
        if not target.is_relative_to(path.parent):
            raise ApplianceError(f"El disco apunta fuera de la carpeta de la máquina: {href}")
        return _disk(target)
    return _parse_ovf(_config_text(path), find, path.stem)


def _mebibytes(quantity, units) -> int:
    units = (units or "byte * 2^20").lower().replace(" ", "")
    power = re.search(r"2\^(\d+)", units)
    if power:
        factor = 2 ** int(power[1])
    else:
        factor = {"k": 2**10, "m": 2**20, "g": 2**30}.get(units[:1], 1)
    return max(1, int(quantity) * factor // 2**20)


def _parse_ovf(text, find, fallback) -> Appliance:
    root = _strip(ET.fromstring(text))
    systems = list(root.iter("VirtualSystem"))
    if not systems:
        raise ApplianceError("El archivo no describe ninguna máquina.")
    system = systems[0]
    hardware = system.find("VirtualHardwareSection")
    if hardware is None:
        raise ApplianceError("El archivo no describe el hardware de la máquina.")
    os_el = system.find("OperatingSystemSection")
    vm = Appliance(system.findtext("Name") or system.get("id") or fallback)
    if os_el is not None:
        vm.os_id = _os_id(os_el.get("osType"), os_el.findtext("OSType"), os_el.findtext("Description"))
    vm.description = system.findtext("AnnotationSection/Annotation", "").strip()
    if len(systems) > 1:
        vm.notes.append(f"El archivo contiene {len(systems)} máquinas; solo se importa la primera.")

    files = {f.get("id"): f for f in root.iterfind("References/File")}
    disks = {d.get("diskId"): d for d in root.iterfind("DiskSection/Disk")}
    items = [{_local(c.tag): (c.text or "").strip() for c in item} for item in hardware
             if item.tag in ("Item", "StorageItem", "EthernetPortItem")]
    kinds = {i.get("InstanceID"): {"5": "ide", "6": "scsi", "20": "sata"}.get(i.get("ResourceType"))
             for i in items}
    used, other_net = set(), False
    for item in items:
        kind = item.get("ResourceType")
        if kind == "3":
            vm.cpus = max(1, int(item.get("VirtualQuantity", 1)))
        elif kind == "4":
            vm.memory = _mebibytes(item.get("VirtualQuantity", 1024), item.get("AllocationUnits"))
        elif kind == "10":
            vm.nics.append(_nic(item.get("ResourceSubType", ""), item.get("Address", "")))
            other_net |= item.get("Connection", "NAT").lower() not in ("nat", "")
        elif kind == "17":
            disk_id = item.get("HostResource", "").rsplit("/", 1)[-1]
            disk = disks.get(disk_id)
            file = files.get(disk.get("fileRef")) if disk is not None else None
            if file is None:
                raise ApplianceError("Un disco de la máquina no tiene archivo asociado.")
            if file.get("compression") or file.get("chunkSize"):
                raise ApplianceError("Los discos comprimidos o divididos en partes no se admiten; vuelve a "
                                   "exportar la máquina sin esa opción.")
            vm.disks.append(find(unquote(file.get("href", ""))))
            used.add(kinds.get(item.get("Parent")) or "otro")

    for config in hardware.iter("Config"):  # VMware
        if config.get("key") == "firmware":
            vm.efi = config.get("value", "").lower() == "efi"
    machine = system.find("Machine")  # VirtualBox adjunta su configuración completa
    if machine is not None:
        _vbox_hardware(vm, machine)
    else:
        _review_networks(vm, other_net)
    _review_controllers(vm, used)
    return vm


# --- VirtualBox -------------------------------------------------------------------------
def _vbox_hardware(vm: Appliance, machine):
    """Lo que solo está en la configuración de VirtualBox: firmware, MAC y puertos."""
    hw = machine.find("Hardware")
    if hw is None:
        return
    firmware = hw.find("Firmware")
    vm.efi = firmware is not None and firmware.get("type", "BIOS").upper().startswith("EFI")
    nics, others = [], False
    for adapter in hw.iterfind("Network/Adapter"):
        if adapter.get("enabled") != "true":
            continue
        forwards = []
        for rule in adapter.iterfind("NAT/Forwarding"):
            try:
                forwards.append(Forward(rule.get("name", ""), "tcp" if rule.get("proto") == "1" else "udp",
                                        rule.get("hostip", ""), int(rule.get("hostport", 0)),
                                        rule.get("guestip", ""), int(rule.get("guestport", 0))))
            except ValueError:
                vm.notes.append(f"No se importó el reenvío de puertos «{rule.get('name', '')}».")
        others |= adapter.find("NAT") is None
        nics.append(_nic(adapter.get("type", "82540EM"), adapter.get("MACAddress"),
                         adapter.get("cable", "true") == "true", forwards))
    vm.nics = nics
    _review_networks(vm, others)
    if hw.find("SharedFolders/SharedFolder") is not None:
        vm.notes.append("Las carpetas compartidas no se importan; añádelas en Configuración.")


def _read_vbox(path):
    machine = _strip(ET.fromstring(_config_text(path))).find("Machine")
    if machine is None:
        raise ApplianceError("La máquina está cifrada o el archivo no es de VirtualBox. Quita el cifrado "
                           "en VirtualBox y vuelve a intentarlo.")
    hw = machine.find("Hardware")
    if hw is None:
        raise ApplianceError("El archivo no describe el hardware de la máquina.")
    vm = Appliance(machine.get("name") or path.stem, _os_id(machine.get("OSType")))
    vm.description = machine.findtext("Description", "").strip()
    memory, cpu = hw.find("Memory"), hw.find("CPU")
    vm.memory = int(memory.get("RAMSize", 1024)) if memory is not None else 1024
    vm.cpus = int(cpu.get("count", 1)) if cpu is not None else 1
    if machine.get("stateFile"):
        vm.notes.append("Tiene un estado guardado, que no se importa: es mejor apagarla antes en "
                        "VirtualBox.")

    images, children = {}, set()

    def register(disk, child):
        uuid = disk.get("uuid", "").strip("{}").lower()
        images[uuid] = disk
        if child:
            children.add(uuid)
        for sub in disk.findall("HardDisk"):
            register(sub, True)
    for disk in machine.iterfind("MediaRegistry/HardDisks/HardDisk"):
        register(disk, False)

    used = set()
    # Las versiones antiguas guardan los controladores fuera de Hardware.
    controllers = hw.find("StorageControllers")
    if controllers is None:
        controllers = machine.find("StorageControllers")
    for controller in controllers if controllers is not None else []:
        for device in controller.iterfind("AttachedDevice[@type='HardDisk']"):
            image = device.find("Image")
            uuid = image.get("uuid", "").strip("{}").lower() if image is not None else ""
            if uuid not in images:
                raise ApplianceError("Un disco no está en la configuración de la máquina. Expórtala como "
                                   ".ova desde VirtualBox e importa ese archivo.")
            if uuid in children:
                # Solo contiene los cambios; qemu-img puede leerlo como si estuviera vacío.
                raise ApplianceError("La máquina tiene instantáneas y su disco está repartido en varios "
                                   "archivos. En VirtualBox usa Archivo → Exportar servicio virtualizado "
                                   "e importa aquí el .ova; la exportación los une.")
            if any(p.get("name", "").startswith("CRYPT/") for p in images[uuid].findall("Property")):
                raise ApplianceError("El disco está cifrado. Quita el cifrado en VirtualBox y vuelve a "
                                   "intentarlo.")
            vm.disks.append(_disk((path.parent / images[uuid].get("location", "")).resolve()))
            used.add({"AHCI": "sata", "PIIX3": "ide", "PIIX4": "ide", "ICH6": "ide"}.get(
                controller.get("type"), "otro"))
    _vbox_hardware(vm, machine)
    _review_controllers(vm, used)
    return vm


# --- VMware -------------------------------------------------------------------------------
def parse_vmx(data: bytes) -> dict[str, str]:
    encoding = re.search(rb'^\.encoding\s*=\s*"([^"]+)"', data, re.M | re.I)
    try:
        text = data.decode(encoding[1].decode() if encoding else "utf-8")
    except (LookupError, UnicodeDecodeError):
        text = data.decode("latin-1")
    pairs = re.findall(r'^\s*([\w.:]+)\s*=\s*"(.*)"\s*$', text, re.M)
    unescape = lambda v: re.sub(r"\|([0-9A-Fa-f]{2})", lambda m: chr(int(m[1], 16)), v)
    return {k.lower(): unescape(v) for k, v in pairs}


def _read_vmx(path):
    cfg = parse_vmx(_config_text(path))
    if "encryption.keysafe" in cfg:
        raise ApplianceError("La máquina está cifrada. Quita el cifrado en VMware y vuelve a intentarlo.")
    if any(path.parent.glob("*.vmx.lck")):
        raise ApplianceError("La máquina parece estar abierta en VMware. Apágala y ciérrala antes.")
    on = lambda key: cfg.get(key, "").lower() == "true"
    vm = Appliance(cfg.get("displayname") or path.stem, _os_id(cfg.get("guestos")),
                   int(cfg.get("memsize", 1024)), int(cfg.get("numvcpus", 1)),
                   cfg.get("firmware", "").lower() == "efi", cfg.get("annotation", "").strip())
    if cfg.get("checkpoint.vmstate"):
        vm.notes.append("Está suspendida; ese estado no se importa. Es mejor apagarla antes en VMware.")
    slots = sorted((m[1], int(m[2]), int(m[3]), key) for key in cfg
                   if (m := re.fullmatch(r"(scsi|sata|ide|nvme)(\d+):(\d+)\.filename", key)))
    used = set()
    # El disco de arranque suele estar en el primer controlador de este orden.
    for bus, _, _, key in sorted(slots, key=lambda s: (("nvme", "scsi", "sata", "ide").index(s[0]), s)):
        slot, name = key.removesuffix(".filename"), cfg[key]
        kind = cfg.get(f"{slot}.devicetype", "disk").lower()
        if on(f"{slot}.present") and "disk" in kind and name.lower().endswith(".vmdk"):
            # En Windows las rutas llevan «\».
            vm.disks.append(_disk((path.parent / name.replace("\\", "/")).resolve()))
            used.add(bus)
    others = False
    for i in range(10):
        nic = f"ethernet{i}"
        if on(f"{nic}.present"):
            others |= cfg.get(f"{nic}.connectiontype", "bridged").lower() != "nat"
            vm.nics.append(_nic(cfg.get(f"{nic}.virtualdev", "vlance"),
                                cfg.get(f"{nic}.address") or cfg.get(f"{nic}.generatedaddress"),
                                cfg.get(f"{nic}.startconnected", "TRUE").lower() == "true"))
    _review_networks(vm, others)
    _review_controllers(vm, used)
    return vm


# --- Discos ---------------------------------------------------------------------------------
def _qemu_img(*args) -> str:
    try:
        run = subprocess.run(["qemu-img", *args], capture_output=True, text=True, timeout=120)
    except FileNotFoundError:
        raise ApplianceError("Falta qemu-img. Consulta Ayuda → Verificar equipo.") from None
    except subprocess.TimeoutExpired:
        raise ApplianceError("El disco tarda demasiado en responder.") from None
    if run.returncode:
        raise ApplianceError(f"No se puede leer el disco: {run.stderr.strip()[:500]}")
    return run.stdout


def check_disk(disk: SourceDisk) -> int:
    """Valida un disco y devuelve los bytes que puede ocupar su copia."""
    folder = disk.path.parent.resolve()
    for layer in json.loads(_qemu_img("info", "--backing-chain", "--output=json", disk.spec)):
        data = layer.get("format-specific", {}).get("data", {})
        extents = data.get("extents", []) if isinstance(data, dict) else []
        names = [layer["filename"], layer.get("full-backing-filename"),
                 *(e.get("filename") for e in extents)]
        if disk.size:  # dentro de un .ova no puede haber referencias a otros archivos
            if layer.get("backing-filename") or any(e.get("format") for e in extents) or any(
                    n and not n.startswith("json:") for n in names):
                raise ApplianceError(f"El disco {disk.name} hace referencia a archivos externos.")
            continue
        for name in filter(None, names):
            if name.startswith("json:") or not Path(name).resolve().is_relative_to(folder):
                raise ApplianceError(f"El disco {disk.name} apunta fuera de su carpeta: {name}")
    return json.loads(_qemu_img("measure", "--output=json", "-O", "qcow2", disk.spec))["required"]


def convert_disk(disk: SourceDisk, target: Path, progress=None, cancelled=None):
    """Copia el disco a un qcow2 nuevo; progress recibe de 0 a 100."""
    copy_disk([disk.spec], disk.name, target, "qcow2", progress, cancelled)


def copy_disk(source: list[str], label, target: Path, fmt, progress=None, cancelled=None):
    """source: argumentos de qemu-img que indican el origen."""
    with open(target, "xb"):  # nunca sobrescribe un archivo existente
        pass
    try:
        process = subprocess.Popen(["qemu-img", "convert", "-p", "-O", fmt, *source, str(target)],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        text = b""
        try:
            while chunk := process.stdout.read1(4096):
                text = (text + chunk)[-4000:]
                if cancelled and cancelled():
                    raise Cancelled
                if progress and (seen := re.findall(rb"\((\d+\.\d+)/100%\)", text)):
                    progress(float(seen[-1]))
        except BaseException:
            process.terminate()
            raise
        finally:
            process.stdout.close()
            code = process.wait()
        if code:
            message = re.sub(r"\s*\(\d+\.\d+/100%\)\s*", " ", text.decode(errors="replace")).strip()
            raise ApplianceError(f"No se pudo copiar {label}: {message[-500:]}")
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def require_space(folder: Path, needed: int):
    free = shutil.disk_usage(folder).free
    if needed > free - 2**30:  # deja 1 GB libre
        raise ApplianceError(f"No hay espacio: se necesitan hasta {needed / 2**30:.1f} GB y quedan "
                           f"{free / 2**30:.1f} GB libres.")


def without_macs(vm: Appliance) -> Appliance:
    return replace(vm, nics=[replace(n, mac="") for n in vm.nics])
