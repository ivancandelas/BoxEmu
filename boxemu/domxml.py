"""Lectura, creación y edición del XML de dominios. Sin Qt ni libvirt.

DomainConfig edita el árbol original en el sitio: todo lo que BoxEmu no
entiende (passthrough, qemu:commandline, etc.) se conserva intacto.
"""
from __future__ import annotations

import base64
import copy
import ipaddress
import random
import re
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from dataclasses import dataclass, field, replace

from .i18n import tr

NS = "https://boxemu.invalid/xmlns/domain/1.0"
OSINFO_NS = "http://libosinfo.org/xmlns/libvirt/domain/1.0"
ET.register_namespace("boxemu", NS)
ET.register_namespace("libosinfo", OSINFO_NS)
ET.register_namespace("qemu", "http://libvirt.org/schemas/domain/qemu/1.0")


@dataclass(frozen=True)
class OSPreset:
    id: str
    label: str
    memory: int  # MiB
    cpus: int
    disk: int  # GiB
    bus: str
    nic: str
    video: str
    efi: bool = False
    secure: bool = False  # Secure Boot + TPM 2.0
    windows: bool = False
    dos: bool = False  # equipo de los noventa: sin PCI Express, VirtIO ni USB, que DOS y Windows 9x no conocen
    old: bool = False  # Windows anterior a USB 3.0 y UEFI: solo lo que trae controlador de fábrica

    @property
    def bios(self) -> bool:
        """No arranca con UEFI ni admite carpetas compartidas."""
        return self.dos or self.old

    @property
    def cd_bus(self) -> str:
        return "ide" if self.bus == "ide" else "sata"


PRESETS = {p.id: p for p in (
    OSPreset("linux", tr("Linux (64-bit)"), 4096, 2, 25, "virtio", "virtio", "virtio"),
    OSPreset("win11", "Windows 11", 8192, 4, 80, "sata", "e1000e", "qxl",
             efi=True, secure=True, windows=True),
    OSPreset("win10", "Windows 10", 4096, 2, 50, "sata", "e1000e", "qxl", windows=True),
    # En SATA, el instalador de Windows 7 se cuelga al copiar (visto con QEMU 8.2).
    OSPreset("win7", "Windows Vista / 7", 4096, 2, 40, "ide", "e1000", "qxl", windows=True, old=True),
    OSPreset("winxp", "Windows 2000 / XP", 1024, 1, 20, "ide", "rtl8139", "qxl", windows=True, old=True),
    OSPreset("win9x", "Windows 95 / 98 / Me", 256, 1, 8, "ide", "pcnet", "cirrus", dos=True),
    OSPreset("bsd", tr("BSD (64-bit)"), 2048, 2, 20, "virtio", "virtio", "vga"),
    OSPreset("dos", "DOS / FreeDOS", 64, 1, 2, "ide", "pcnet", "vga", dos=True),
    OSPreset("other", tr("Other / unknown"), 1024, 1, 10, "sata", "e1000e", "vga"),
)}

# Arquitecturas para las que sabemos generar máquinas -> tipo de placa.
MULTI_MONITOR, MAX_MONITORS = ("virtio", "qxl"), 4
ARCHES = {"x86_64": "q35", "aarch64": "virt", "riscv64": "virt"}

DISK_PREFIX = {"virtio": "vd", "sata": "sd", "scsi": "sd", "usb": "sd", "ide": "hd", "fdc": "fd"}


@dataclass(frozen=True)
class Disk:
    target: str
    bus: str
    device: str  # disk | cdrom | floppy
    source: str
    format: str

    @property
    def removable(self) -> bool:
        """Unidad de CD o de disquete: se le puede cambiar el disco."""
        return self.device in ("cdrom", "floppy")


@dataclass(frozen=True)
class Forward:
    """Regla de reenvío de puertos de un adaptador NAT.

    Se valida al construirla porque sus campos acaban en una orden de QEMU.
    """
    name: str
    proto: str  # tcp | udp
    host_ip: str  # vacío = todas las interfaces
    host_port: int
    guest_ip: str  # vacío = la dirección que asigna el NAT
    guest_port: int

    def __post_init__(self):
        if self.proto not in ("tcp", "udp"):
            raise ValueError(tr("Invalid protocol: {proto}", proto=self.proto))
        for port in (self.host_port, self.guest_port):
            if not 1 <= port <= 65535:
                raise ValueError(tr("Port out of range: {port}", port=port))
        for ip in (self.host_ip, self.guest_ip):
            if ip:
                try:
                    ipaddress.IPv4Address(ip)
                except ValueError:
                    raise ValueError(tr("Invalid IPv4 address: {ip}", ip=ip)) from None

    @property
    def endpoint(self) -> str:
        return f"{self.proto}:{self.host_ip}:{self.host_port}"

    @property
    def rule(self) -> str:
        return f"{self.endpoint}-{self.guest_ip}:{self.guest_port}"


@dataclass(frozen=True)
class Nic:
    kind: str  # user | network | bridge | ...
    source: str
    model: str
    mac: str
    connected: bool
    forwards: tuple[Forward, ...] = ()
    origin: int | None = None  # posición en el XML; None = adaptador nuevo


@dataclass(frozen=True)
class UsbFilter:
    """Un dispositivo USB que se pasa solo a la máquina."""
    vendor: str  # identificadores en hexadecimal: 0951, 1666
    product: str
    serial: str = ""  # vacío: el dispositivo no tiene; vale cualquiera de ese modelo
    name: str = field(default="", compare=False)


FSTAB, FSTAB_MARK = "io.systemd.credential.binary:fstab.extra=", "# BoxEmu"


def automount_text(name: str) -> str:
    return tr("It appears in {folder} when the machine starts, if its system has systemd 254 or later (Ubuntu 24.04, "
              "Debian 13, Fedora 39). Otherwise, or to see it now, use the command.", folder=f"/mnt/{name}")


@dataclass(frozen=True)
class SharedFolder:
    name: str  # etiqueta con la que se monta en el invitado
    path: str
    auto: bool = field(default=True, compare=False)  # que la monte el invitado al arrancar

    def __post_init__(self):
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,36}", self.name):
            raise ValueError(tr("The folder name allows up to 36 characters: unaccented letters, numbers, dots, "
                                "hyphens and underscores."))
        if not self.path.startswith("/"):
            raise ValueError(tr("The folder path must be absolute."))

    @property
    def mount_command(self) -> str:
        return (f"sudo mkdir -p /mnt/{self.name} && "
                f"sudo mount -t virtiofs {self.name} /mnt/{self.name}")


def drive_text(disk) -> str:
    """«sda: imagen.iso», o que está vacía."""
    return f"{disk.target}: " + (Path(disk.source).name or tr("empty"))


def _sub(parent, tag, text=None, **attrs):
    el = ET.SubElement(parent, tag, {k: str(v) for k, v in attrs.items()})
    if text is not None:
        el.text = str(text)
    return el


def _steady_pit(clock):
    """Con «delay», el valor por omisión, KVM deja de dar pulsos si un juego reprograma el reloj: Doom se congela."""
    _sub(clock, "timer", name="pit", tickpolicy="discard")


def _add_sound(devices, model):
    _sub(devices, "sound", model=model)
    if model == "sb16":
        # La Sound Blaster no abre su salida hasta que un programa la usa, y SPICE solo anuncia el audio al conectar
        # la ventana: no se oiría. El altavoz del PC la abre desde el arranque, y muchos juegos de DOS lo usan.
        _sub(devices, "sound", model="pcspk")


def _to_mib(el) -> int:
    factor = {"b": 1, "bytes": 1, "KB": 1000, "k": 1024, "KiB": 1024, "MB": 10**6,
              "M": 2**20, "MiB": 2**20, "GB": 10**9, "G": 2**30, "GiB": 2**30}
    return int(el.text) * factor.get(el.get("unit", "KiB"), 1024) // 2**20


class DomainConfig:
    def __init__(self, xml: str):
        self.root = ET.fromstring(xml)

    def to_xml(self) -> str:
        return ET.tostring(self.root, encoding="unicode")

    def _ensure(self, tag):
        el = self.root.find(tag)
        return el if el is not None else ET.SubElement(self.root, tag)

    @property
    def devices(self):
        return self._ensure("devices")

    # --- General -----------------------------------------------------------
    @property
    def name(self) -> str:
        return self.root.findtext("name", "")

    @name.setter
    def name(self, value):
        self._ensure("name").text = value

    @property
    def description(self) -> str:
        return self.root.findtext("description", "")

    @description.setter
    def description(self, value):
        el = self.root.find("description")
        if value:
            self._ensure("description").text = value
        elif el is not None:
            self.root.remove(el)

    @property
    def os_id(self) -> str:
        own = self.root.findtext(f"metadata/{{{NS}}}vm/{{{NS}}}os")
        if own in PRESETS:
            return own
        el = self.root.find(f"metadata/{{{OSINFO_NS}}}libosinfo/{{{OSINFO_NS}}}os")
        guess = (el.get("id", "") if el is not None else "").lower()
        if "freedos" in guess or "msdos" in guess:
            return "dos"
        if "microsoft" in guess:
            return windows_id(guess.rsplit("/", 1)[-1])
        if "bsd" in guess:
            return "bsd"
        return "linux" if guess else "other"

    @os_id.setter
    def os_id(self, value):
        own = self._own_metadata()
        for old in own.findall(f"{{{NS}}}os"):
            own.remove(old)
        _sub(own, f"{{{NS}}}os", value)

    @property
    def osinfo_id(self) -> str:
        """Sistema exacto según osinfo-db; lo comparten virt-manager y otros programas."""
        el = self.root.find(f"metadata/{{{OSINFO_NS}}}libosinfo/{{{OSINFO_NS}}}os")
        return el.get("id", "") if el is not None else ""

    @osinfo_id.setter
    def osinfo_id(self, value):
        meta = self._ensure("metadata")
        for old in meta.findall(f"{{{OSINFO_NS}}}libosinfo"):
            meta.remove(old)
        if value:
            _sub(_sub(meta, f"{{{OSINFO_NS}}}libosinfo"), f"{{{OSINFO_NS}}}os", id=value)

    @property
    def answers(self) -> str:
        """Disco de respuestas de una instalación desatendida sin terminar."""
        return self.root.findtext(f"metadata/{{{NS}}}vm/{{{NS}}}answers", "")

    @answers.setter
    def answers(self, path):
        own = self._own_metadata()
        for old in own.findall(f"{{{NS}}}answers"):
            own.remove(old)
        if path:
            _sub(own, f"{{{NS}}}answers", path)

    def boot_installer(self, kernel, initrd, log, options, channel):
        """Arranca con el núcleo del instalador, que cuenta por `channel` cómo va y queda escrito en `log`."""
        os_el = self.root.find("os")
        for tag, text in (("kernel", kernel), ("initrd", initrd), ("cmdline", options)):
            _sub(os_el, tag, text)
        self.tell_through(log, channel)

    def boot_disc(self, disc, log, channel):
        """Arranca con `disc`, copia de la ISO con respuestas. Su instalador reinicia al acabar: aquí se apaga."""
        drive = next(d for d in self.disks if d.device == "cdrom" and d.source)
        self.set_media(drive.target, disc)
        self._ensure("on_reboot").text = "destroy"
        self.tell_through(log, channel)

    def tell_through(self, log, channel):
        el = _sub(self.root.find("devices"), "channel", type="file")
        _sub(el, "source", path=log, append="off")
        _sub(el, "target", type="virtio", name=channel)

    autostart: bool | None = None  # no va en el XML; lo pone Host.editable_config(). None: no se admite

    @property
    def group(self) -> str:
        """Grupo que le puso BoxEmu 0.16 o anterior; los de ahora los lleva groups.py."""
        return self.root.findtext(f"metadata/{{{NS}}}vm/{{{NS}}}group", "").strip()

    @property
    def usb_filters(self) -> list[UsbFilter]:
        return [UsbFilter(el.get("vendor", ""), el.get("product", ""), el.get("serial", ""), el.get("name", ""))
                for el in self.root.iterfind(f"metadata/{{{NS}}}vm/{{{NS}}}usb")]

    @usb_filters.setter
    def usb_filters(self, filters):
        if list(filters) == self.usb_filters:
            return
        own, tag = self._own_metadata(), f"{{{NS}}}usb"
        for old in own.findall(tag):
            own.remove(old)
        for f in filters:
            _sub(own, tag, vendor=f.vendor, product=f.product, serial=f.serial, name=f.name)

    @property
    def usb_slots(self) -> int:
        """Dispositivos USB que se le pueden pasar a la vez con SPICE."""
        return len(self.root.findall("devices/redirdev"))

    def _own_metadata(self):
        meta = self._ensure("metadata")
        el = meta.find(f"{{{NS}}}vm")
        return el if el is not None else _sub(meta, f"{{{NS}}}vm")

    @property
    def is_qemu(self) -> bool:
        return self.root.get("type") in ("kvm", "qemu")

    # --- Sistema -----------------------------------------------------------
    @property
    def memory(self) -> int:
        return _to_mib(self.root.find("memory"))

    @memory.setter
    def memory(self, mib):
        if mib == self.memory:
            return
        for tag in ("memory", "currentMemory"):
            el = self._ensure(tag)
            el.set("unit", "MiB")
            el.text = str(mib)

    @property
    def cpus(self) -> int:
        return int(self.root.findtext("vcpu", "1"))

    @cpus.setter
    def cpus(self, n):
        if n == self.cpus:
            return
        el = self._ensure("vcpu")
        el.text = str(n)
        el.attrib.pop("current", None)
        # Una topología explícita dejaría de cuadrar con el nuevo total.
        cpu = self.root.find("cpu")
        if cpu is not None and cpu.find("topology") is not None:
            cpu.remove(cpu.find("topology"))

    @property
    def machine(self) -> str:
        el = self.root.find("os/type")
        return el.get("machine", "") if el is not None else ""

    @property
    def efi(self) -> bool:
        os_el = self.root.find("os")
        if os_el is None:
            return False
        loader = os_el.find("loader")
        return os_el.get("firmware") == "efi" or (
            loader is not None and loader.get("type") == "pflash")

    @efi.setter
    def efi(self, enabled):
        if enabled == self.efi:
            return
        os_el = self._ensure("os")
        for tag in ("loader", "nvram", "firmware"):
            for el in os_el.findall(tag):
                os_el.remove(el)
        if enabled:
            os_el.set("firmware", "efi")
        else:
            os_el.attrib.pop("firmware", None)

    @property
    def nvram_format(self) -> str:
        """Formato del archivo con la configuración de arranque; vacío si no se indica."""
        el = self.root.find("os/nvram")
        return el.get("format", "") if el is not None else ""

    def nvram_template(self) -> str:
        """Plantilla raw de la que saldría la configuración de arranque; vacío si no hace falta o no se sabe."""
        el = self.root.find("os/nvram")
        if el is None or not self.efi or self.root.find("os/loader") is None:
            return ""
        return el.get("template", "") if el.get("templateFormat", "raw") == "raw" else ""

    def use_nvram(self, path, template=""):
        """Fija el firmware ya elegido, con su configuración en un archivo qcow2 que ya existe.

        template: también en qcow2. Sin ella libvirt anota la suya, que es raw, y desde la 12 se niega a iniciar (visto en la 12.9).
        """
        os_el = self.root.find("os")
        os_el.attrib.pop("firmware", None)  # si libvirt volviera a elegir, buscaría uno que venga en qcow2
        for tag in ("firmware", "nvram"):
            for old in os_el.findall(tag):
                os_el.remove(old)
        el = ET.Element("nvram", format="qcow2")
        if template:
            el.set("template", str(template))
            el.set("templateFormat", "qcow2")
        el.text = str(path)
        os_el.insert(list(os_el).index(os_el.find("loader")) + 1, el)

    @property
    def tpm(self) -> bool:
        return self.root.find("devices/tpm") is not None

    @tpm.setter
    def tpm(self, enabled):
        if enabled == self.tpm:
            return
        if enabled:
            _sub(_sub(self.devices, "tpm", model="tpm-crb"), "backend",
                 type="emulator", version="2.0")
        else:
            for el in self.devices.findall("tpm"):
                self.devices.remove(el)

    @property
    def boot_editable(self) -> bool:
        """Falso si el dominio usa <boot order=…> por dispositivo."""
        return self.root.find("devices/*/boot") is None

    @property
    def boot_order(self) -> list[str]:
        return [b.get("dev") for b in self.root.findall("os/boot")]

    @boot_order.setter
    def boot_order(self, order):
        if order == self.boot_order:
            return
        os_el = self._ensure("os")
        for el in os_el.findall("boot"):
            os_el.remove(el)
        for dev in order:
            _sub(os_el, "boot", dev=dev)

    @property
    def emulated(self) -> bool:
        return self.root.get("type") == "qemu"

    @emulated.setter
    def emulated(self, on):
        """Solo para DOS y Windows 9x. KVM es mejor en casi todo, pero se detiene en cada punto que dibujan los juegos en «Mode X»:
        el Doom original da 8 cuadros por segundo, y emulado 20."""
        if on == self.emulated:
            return
        self.root.set("type", "qemu" if on else "kvm")
        for el in self.root.findall("cpu"):
            self.root.remove(el)
        clock = self._ensure("clock")
        for el in clock.findall("timer[@name='pit']"):
            clock.remove(el)
        if not on:
            _sub(self.root, "cpu", mode="host-passthrough", migratable="on")
            _steady_pit(clock)

    # --- Pantalla y audio ----------------------------------------------------
    @property
    def video(self) -> str:
        el = self.root.find("devices/video/model")
        return el.get("type", "") if el is not None else ""

    @video.setter
    def video(self, model):
        if model == self.video:
            return
        self.accel3d = False  # es de la tarjeta virtio
        for el in self.devices.findall("video"):
            self.devices.remove(el)
        _sub(_sub(self.devices, "video"), "model", type=model)

    @property
    def monitors(self) -> int:
        cards = self.root.findall("devices/video/model")
        return max(len(cards), *(int(m.get("heads") or 1) for m in cards), 1) if cards else 1

    @monitors.setter
    def monitors(self, count):
        """virtio lleva varios en una tarjeta; QXL necesita una tarjeta por monitor, que es lo que entiende Windows."""
        if count == self.monitors or self.video not in MULTI_MONITOR:
            return
        first, *others = self.devices.findall("video")
        for el in others:
            self.devices.remove(el)
        first.find("model").set("heads", str(count if self.video == "virtio" else 1))
        if self.video == "qxl":
            first.find("model").set("primary", "yes")
            for _ in range(count - 1):
                _sub(_sub(self.devices, "video"), "model", type="qxl", heads=1)

    @property
    def accel3d(self) -> bool:
        return self.root.find("devices/video/model/acceleration[@accel3d='yes']") is not None

    @accel3d.setter
    def accel3d(self, on):
        """La máquina dibuja con la gráfica del equipo (virgl), y «egl-headless» entrega la imagen ya hecha a SPICE, así
        que sirve cualquier visor, a 33 imágenes por segundo. Al iniciar se intenta algo mejor: show_directly."""
        if on == self.accel3d or on and self.video != "virtio":
            return
        model = self.root.find("devices/video/model")
        for el in model.findall("acceleration"):
            model.remove(el)
        for el in self.devices.findall("graphics[@type='egl-headless']"):
            self.devices.remove(el)
        if on:
            _sub(model, "acceleration", accel3d="yes")
            _sub(self.devices, "graphics", type="egl-headless")

    @property
    def direct_picture(self) -> bool:
        """¿La imagen va de la gráfica a la ventana sin copiarse?"""
        return self.root.find("devices/graphics[@type='spice']/gl[@enable='yes']") is not None

    def show_directly(self, node) -> bool:
        """SPICE con GL, sin el tope de 33 imágenes por segundo. Solo para un arranque: así la máquina guardada sirve en
        cualquier equipo. QEMU no lo admite si SPICE escucha en la red."""
        spice = self.root.find("devices/graphics[@type='spice']")
        if not self.accel3d or spice is None or spice.get("port") or spice.get("autoport") == "yes" or \
                {el.get("type") for el in spice.findall("listen")} != {"none"}:
            return False
        for el in self.devices.findall("graphics[@type='egl-headless']"):
            self.devices.remove(el)
        for el in spice.findall("gl"):
            spice.remove(el)
        _sub(spice, "gl", enable="yes", rendernode=node)
        return True

    def open_port(self):
        """En otro servidor no hay descriptor que valga: su pantalla escucha allá, solo para quien ya entró (por SSH)."""
        for el in self.root.findall("devices/graphics[@type='spice']"):
            for listen in el.findall("listen"):
                el.remove(listen)
            el.set("autoport", "yes")
            _sub(el, "listen", type="address", address="127.0.0.1")

    @property
    def graphics(self) -> str:
        return next((t for el in self.root.findall("devices/graphics")
                     if (t := el.get("type", "")) != "egl-headless"), "")

    @property
    def sound(self) -> str:
        el = self.root.find("devices/sound")
        return el.get("model", "") if el is not None else ""

    @sound.setter
    def sound(self, model):
        if model == self.sound:
            return
        for el in self.devices.findall("sound"):
            self.devices.remove(el)
        if model:
            _add_sound(self.devices, model)

    # --- Almacenamiento ------------------------------------------------------
    @property
    def disks(self) -> list[Disk]:
        out = []
        for el in self.root.findall("devices/disk"):
            src, target, drv = el.find("source"), el.find("target"), el.find("driver")
            path = ""
            if src is not None:
                path = next((src.get(k) for k in ("file", "dev", "volume", "name", "dir")
                             if src.get(k)), "")
            out.append(Disk(target.get("dev"), target.get("bus", ""), el.get("device", "disk"),
                            path, drv.get("type", "") if drv is not None else ""))
        return out

    def disk_element(self, target):
        for el in self.root.findall("devices/disk"):
            if el.find("target").get("dev") == target:
                return el
        raise KeyError(target)

    @property
    def usual_bus(self) -> str:
        """El de sus discos; si no tiene, el que conviene a su sistema."""
        return next((d.bus for d in self.disks if d.device == "disk"), None) or PRESETS[self.os_id].bus

    def next_target(self, bus) -> str:
        used, prefix = {d.target for d in self.disks}, DISK_PREFIX[bus]
        return next(prefix + c for c in "abcdefghijklmnopqrstuvwxyz" if prefix + c not in used)

    def add_disk(self, path, bus="virtio", device="disk", fmt="qcow2") -> str:
        target = self.next_target(bus)
        self._scsi_controller(bus)
        el = _sub(self.devices, "disk", type="file", device=device)
        drv = _sub(el, "driver", name="qemu", type=fmt if device == "disk" else "raw")
        if device == "disk":
            drv.set("discard", "unmap")
        if path:
            _sub(el, "source", file=path)
        _sub(el, "target", dev=target, bus=bus)
        if device == "cdrom":
            _sub(el, "readonly")
        return target

    def add_seed(self, path):
        """Disco para cloud-init. Por virtio-scsi: los núcleos de nube no llevan el controlador SATA."""
        self._scsi_controller("scsi", always=True)
        self.add_disk(path, "scsi", "cdrom")

    def _scsi_controller(self, bus, always=False):
        """libvirt pondría uno de LSI, que no se conecta en caliente ni reconocen los sistemas actuales; los antiguos sí."""
        if bus == "scsi" and (always or "i440fx" not in self.machine and self.machine != "pc") and not any(
                c.get("type") == "scsi" for c in self.devices.findall("controller")):
            _sub(self.devices, "controller", type="scsi", index="0", model="virtio-scsi")

    def move_disk(self, old, new, fmt):
        """El disco cambió de sitio o de formato: el conector y el orden de arranque siguen."""
        for el in self.devices.findall("disk"):
            source = el.find("source")
            if source is not None and source.get("file") == old:
                source.set("file", new)
                for chain in el.findall("backingStore"):  # describiría la cadena anterior
                    el.remove(chain)
                driver = el.find("driver")
                (driver if driver is not None else _sub(el, "driver", name="qemu")).set("type", fmt)

    def set_bus(self, target, bus):
        el, new = self.disk_element(target), self.next_target(bus)
        self._scsi_controller(bus)
        el.find("target").attrib.update(dev=new, bus=bus)
        for address in el.findall("address"):  # la pone libvirt según el conector
            el.remove(address)

    def remove_disk(self, target):
        self.devices.remove(self.disk_element(target))

    def set_media(self, target, path):
        """Inserta (o expulsa, con path vacío) un disco óptico o un disquete."""
        el = self.disk_element(target)
        for tag in ("source", "backingStore"):
            for old in el.findall(tag):
                el.remove(old)
        el.set("type", "file")
        if path:
            _sub(el, "source", file=path)

    # --- Red -------------------------------------------------------------------
    @property
    def nics(self) -> list[Nic]:
        out, forwards = [], self._forwards()
        for i, el in enumerate(self.root.findall("devices/interface")):
            kind, src = el.get("type", ""), el.find("source")
            source = ""
            if src is not None:
                source = src.get(kind) or src.get("dev") or ""
            model, mac, link = el.find("model"), el.find("mac"), el.find("link")
            out.append(Nic(kind, source,
                           model.get("type", "") if model is not None else "",
                           mac.get("address", "") if mac is not None else "",
                           link is None or link.get("state") != "down"))
            out[-1] = replace(out[-1], origin=i, forwards=tuple(forwards.get(out[-1].mac, ())))
        return out

    def _forwards(self) -> dict[str, list[Forward]]:
        out: dict[str, list[Forward]] = {}
        for el in self.root.iterfind(f"metadata/{{{NS}}}vm/{{{NS}}}forward"):
            try:
                rule = Forward(el.get("name", ""), el.get("proto", ""), el.get("host_ip", ""),
                               int(el.get("host_port", 0)), el.get("guest_ip", ""),
                               int(el.get("guest_port", 0)))
            except ValueError:
                continue  # metadatos editados a mano
            out.setdefault(el.get("mac", ""), []).append(rule)
        return out

    def _store_forwards(self, nics: list[Nic]):
        if not self._forwards() and not any(n.forwards for n in nics):
            return
        own, tag = self._own_metadata(), f"{{{NS}}}forward"
        for old in own.findall(tag):
            own.remove(old)
        for nic in nics:
            for f in nic.forwards:
                _sub(own, tag, mac=nic.mac, name=f.name, proto=f.proto, host_ip=f.host_ip,
                     host_port=f.host_port, guest_ip=f.guest_ip, guest_port=f.guest_port)

    def add_nic(self, nic: Nic):
        el = _sub(self.devices, "interface", type=nic.kind)
        self._fill_nic(el, nic)

    def _fill_nic(self, el, nic: Nic, old_nic: Nic | None = None):
        tags = ["model", "link", "mac"]
        rewire = old_nic is None or (nic.kind, nic.source) != (old_nic.kind, old_nic.source)
        if rewire:
            tags.append("source")
        if old_nic and nic.kind != old_nic.kind:  # propios del tipo de red anterior
            tags += ["filterref", "virtualport", "backend", "portForward", "target"]
        el.set("type", nic.kind)
        for tag in tags:
            for old in el.findall(tag):
                el.remove(old)
        if nic.mac:
            _sub(el, "mac", address=nic.mac)
        if rewire and nic.kind in ("network", "bridge"):
            _sub(el, "source", **{nic.kind: nic.source})
        if nic.model:
            _sub(el, "model", type=nic.model)
        if not nic.connected:
            _sub(el, "link", state="down")

    def set_nics(self, nics: list[Nic]):
        """Aplica la lista completa. `origin` liga cada adaptador con su elemento:
        los que cambian se editan ahí, los nuevos se añaden y el resto se elimina."""
        # Las reglas se guardan por MAC, así que esos adaptadores necesitan una fija.
        nics = [replace(n, mac=random_mac()) if n.forwards and not n.mac else n for n in nics]
        elements, current = self.root.findall("devices/interface"), self.nics
        for nic in nics:
            if nic.origin is None:
                self.add_nic(nic)
            elif nic != current[nic.origin]:
                self._fill_nic(elements[nic.origin], nic, current[nic.origin])
        kept = {n.origin for n in nics}
        for i, el in enumerate(elements):
            if i not in kept:
                self.devices.remove(el)
        self._store_forwards(nics)

    # --- Carpetas compartidas ------------------------------------------------------
    def share_elements(self) -> dict[SharedFolder, ET.Element]:
        """Carpetas virtiofs con nombre válido; otros sistemas de archivos no se tocan."""
        out, mounted = {}, self._automounts()
        for el in self.root.findall("devices/filesystem"):
            driver, src, target = el.find("driver"), el.find("source"), el.find("target")
            if driver is None or driver.get("type") != "virtiofs" or src is None or target is None:
                continue
            try:
                name = target.get("dir", "")
                out[SharedFolder(name, src.get("dir", ""), name in mounted)] = el
            except ValueError:
                continue
        return out

    @property
    def shares(self) -> list[SharedFolder]:
        return list(self.share_elements())

    # systemd 254 o posterior lee del SMBIOS montajes que añadir a /etc/fstab: el invitado no necesita
    # nada instalado, no se escribe nada en él y al quitar la carpeta no quedan restos.
    @property
    def can_automount(self) -> bool:
        os_el = self.root.find("os")
        mode = os_el.find("smbios") if os_el is not None else None
        return (self.is_qemu and self.os_id == "linux" and self.root.findtext("os/type") == "hvm"
                and self.root.find("os/type").get("arch", "x86_64") in ("x86_64", "i686", "aarch64")
                and (mode is None or mode.get("mode") == "sysinfo"))

    def _fstab_entry(self) -> ET.Element | None:
        for el in self.root.findall("sysinfo[@type='smbios']/oemStrings/entry"):
            if (el.text or "").startswith(FSTAB):
                try:
                    text = base64.b64decode(el.text[len(FSTAB):]).decode()
                except ValueError:
                    continue
                if text.startswith(FSTAB_MARK):  # otra sería de la persona: no se toca
                    return el
        return None

    def _automounts(self) -> set[str]:
        el = self._fstab_entry()
        text = base64.b64decode(el.text[len(FSTAB):]).decode() if el is not None else ""
        return {line.split()[0] for line in text.splitlines() if not line.startswith("#")}

    def _set_automounts(self, names):
        el = self._fstab_entry()
        if not names:
            if el is not None:
                strings = self.root.find("sysinfo[@type='smbios']/oemStrings")
                strings.remove(el)
                if not len(strings):
                    self.root.find("sysinfo[@type='smbios']").remove(strings)
            return
        if el is None:
            info = self.root.find("sysinfo[@type='smbios']")
            if info is None:
                info = _sub(self.root, "sysinfo", type="smbios")
            strings = info.find("oemStrings")
            el = _sub(strings if strings is not None else _sub(info, "oemStrings"), "entry")
            if self.root.find("os/smbios") is None:
                _sub(self.root.find("os"), "smbios", mode="sysinfo")
        lines = [FSTAB_MARK, *(f"{n} /mnt/{n} virtiofs nofail,x-gvfs-show 0 0" for n in names)]
        el.text = FSTAB + base64.b64encode(("\n".join(lines) + "\n").encode()).decode()

    def set_shares(self, shares: list[SharedFolder], idmap=()):
        """idmap: ternas (invitado, anfitrión, cantidad) para usuarios y grupos."""
        current = self.share_elements()
        for share, el in current.items():
            if share not in shares:
                self.devices.remove(el)
        for share in shares:
            if share in current:
                continue
            el = _sub(self.devices, "filesystem", type="mount", accessmode="passthrough")
            _sub(el, "driver", type="virtiofs")
            _sub(el, "source", dir=share.path)
            _sub(el, "target", dir=share.name)
            if idmap:
                ids = _sub(el, "idmap")
                for tag in ("uid", "gid"):
                    for start, target, count in idmap:
                        _sub(ids, tag, start=start, target=target, count=count)
        self._set_automounts([s.name for s in shares if s.auto and s.name.strip(".")] if self.can_automount else [])
        if shares:
            self.enable_shared_memory()

    @property
    def shared_memory(self) -> bool:
        el = self.root.find("memoryBacking/access")
        return el is not None and el.get("mode") == "shared"

    def enable_shared_memory(self):
        """virtiofs lee la memoria del invitado directamente."""
        if self.shared_memory:
            return
        backing = self._ensure("memoryBacking")
        for tag in ("source", "access"):
            for old in backing.findall(tag):
                backing.remove(old)
        _sub(backing, "source", type="memfd")
        _sub(backing, "access", mode="shared")

    # --- Clonado -----------------------------------------------------------------
    def make_clone(self, name: str, disk_map: dict[str, str]) -> "DomainConfig":
        clone = copy.deepcopy(self)
        clone.name = name
        uuid = clone.root.find("uuid")
        if uuid is not None:
            clone.root.remove(uuid)
        for iface in clone.root.findall("devices/interface"):
            for mac in iface.findall("mac"):
                iface.remove(mac)
        # Dos máquinas no pueden reenviar el mismo puerto del anfitrión.
        clone._store_forwards([])
        os_el = clone.root.find("os")
        for nvram in (os_el.findall("nvram") if os_el is not None else []):
            if nvram.get("template"):
                nvram.text = None
            else:
                os_el.remove(nvram)
        for disk in clone.disks:
            if disk.source in disk_map:
                el = clone.disk_element(disk.target)
                for old in el.findall("backingStore"):
                    el.remove(old)
                el.find("source").set("file", disk_map[disk.source])
        return clone


# Lo que sigue a «Windows» o «win» en los nombres de osinfo-db, VirtualBox, VMware y los archivos.
_WINDOWS = (("win11", r"11"), ("win9x", r"95|98|9x|me(?![a-z])|millennium"), ("winxp", r"xp|2k3|2k(?!\d)|2000|2003|net"),
            ("win7", r"7|vista|2k8|2008|longhorn"))


def windows_id(text: str) -> str:
    """Perfil para «xp», «Windows7_64», «winNetStandard»… Lo desconocido es reciente."""
    text = re.sub(r"[\s_-]", "", text.lower()).removeprefix("microsoft").removeprefix("windows").removeprefix("win")
    text = text.removeprefix("server")
    return next((os_id for os_id, words in _WINDOWS if re.match(words, text)), "win10")


def guess_os(text: str) -> str | None:
    text = text.lower()
    if found := re.search(r"(?<![a-z])win(?:dows)?[\s_-]*(?:server[\s_-]*)?(?:\d|xp|me\b|vista|millennium)\w*", text):
        return windows_id(found[0])
    if text == "dos" or re.search(r"\bfd1\d-?(live|legacy|full|lite|floppy|bonus)", text):  # FD14LIVE.iso; «dos» suelto es un número
        return "dos"
    for os_id, words in (
            ("dos", ("freedos", "msdos", "ms-dos", "pc-dos", "dr-dos")),
            ("win10", ("windows",)), ("bsd", ("bsd",)),
            ("linux", ("ubuntu", "debian", "fedora", "arch", "mint", "suse", "centos", "rocky",
                       "alma", "kali", "alpine", "linux", "manjaro", "nixos"))):
        if any(w in text for w in words):
            return os_id
    return None


# El servicio de virtio-win viene en manual; así las carpetas vuelven tras reiniciar.
WINDOWS_SHARE_COMMAND = "sc.exe config VirtioFsSvc start= auto; sc.exe start VirtioFsSvc"


def suggest_share_name(path: str) -> str:
    plain = unicodedata.normalize("NFKD", path.rstrip("/").rsplit("/", 1)[-1])
    plain = plain.encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9._-]+", "-", plain).strip("-")[:36] or tr("shared")


def random_mac() -> str:
    return "52:54:00:" + ":".join(f"{random.randrange(256):02x}" for _ in range(3))


def new_domain(name, os_id, memory, cpus, *, virt="kvm", arch="x86_64", efi=None, session=True,
               network="default") -> DomainConfig:
    """Crea una máquina sin discos, con los valores del preset."""
    p, x86 = PRESETS[os_id], arch == "x86_64"
    if not x86 and (p.windows or p.dos):
        raise ValueError(tr("{name} is only available for x86_64.", name=p.label))
    # Las placas «virt» no tienen BIOS clásico; los sistemas antiguos solo arrancan con él.
    efi = not x86 or not p.bios and (p.efi if efi is None else efi)
    root = ET.Element("domain", type=virt)
    _sub(root, "name", name)
    _sub(root, "metadata")
    _sub(root, "memory", memory, unit="MiB")
    _sub(root, "vcpu", cpus)
    os_el = _sub(root, "os")
    _sub(os_el, "type", "hvm", arch=arch, machine="pc" if p.bus == "ide" else ARCHES[arch])
    features = _sub(root, "features")
    if os_id != "win9x":  # su instalador se confunde con ella
        _sub(features, "acpi")
    if x86:
        _sub(features, "apic")
    if efi:
        os_el.set("firmware", "efi")
        fw = _sub(os_el, "firmware")
        on = "yes" if p.secure else "no"
        _sub(fw, "feature", enabled=on, name="enrolled-keys")
        _sub(fw, "feature", enabled=on, name="secure-boot")
        if p.secure:
            _sub(features, "smm", state="on")
    for dev in ("cdrom", "fd", "hd") if p.dos else ("cdrom", "hd"):
        _sub(os_el, "boot", dev=dev)
    if virt == "kvm":
        _sub(root, "cpu", mode="host-passthrough", **({"migratable": "on"} if x86 else {}))
    elif not x86:
        _sub(root, "cpu", mode="maximum")
    clock = _sub(root, "clock", offset="localtime" if p.windows or p.dos else "utc")
    if p.windows and virt == "kvm":
        hv = _sub(features, "hyperv")
        for tag in ("relaxed", "vapic"):
            _sub(hv, tag, state="on")
        _sub(hv, "spinlocks", state="on", retries=8191)
        _sub(clock, "timer", name="hypervclock", present="yes")
    if p.dos and virt == "kvm":
        _steady_pit(clock)
    _sub(root, "on_poweroff", "destroy")
    _sub(root, "on_reboot", "restart")
    _sub(root, "on_crash", "destroy")

    dev = _sub(root, "devices")
    # Sin puerto TCP: el visor recibe un descriptor directamente de libvirt.
    _sub(_sub(dev, "graphics", type="spice"), "listen", type="none")
    _sub(_sub(dev, "video"), "model", type=p.video if x86 else "virtio")
    if x86:
        _add_sound(dev, "sb16" if p.dos else "ac97" if os_id == "winxp" else "ich9")
    _sub(dev, "audio", id=1, type="spice")
    if p.dos:
        # Sin USB, el ratón es PS/2, que es el que entienden los controladores de DOS.
        _sub(dev, "controller", type="usb", model="none")
        _sub(dev, "serial", type="pty")
    else:
        _add_modern_devices(dev, x86, p)

    cfg = DomainConfig(ET.tostring(root, encoding="unicode"))
    cfg.os_id = os_id
    cfg.tpm = p.secure
    if not p.bios:
        cfg.enable_shared_memory()  # permite añadir carpetas compartidas sin apagar
    nic = p.nic if x86 else "virtio"
    cfg.add_nic(Nic("user", "", nic, "", True) if session
                else Nic("network", network, nic, "", True))
    return cfg


def _add_modern_devices(dev, x86, p):
    if p.bus != "ide":
        # Ranuras PCI de sobra para conectar dispositivos en caliente; libvirt solo crea
        # las que necesita al arrancar.
        _sub(dev, "controller", type="pci", model="pcie-root")
        for _ in range(16):
            _sub(dev, "controller", type="pci", model="pcie-root-port")
    if p.old:  # USB 2.0 y sus acompañantes 1.1: xHCI no lo conocen
        _sub(dev, "controller", type="usb", index=0, model="ich9-ehci1")
        for i in range(3):
            _sub(_sub(dev, "controller", type="usb", index=0, model=f"ich9-uhci{i + 1}"), "master", startport=2 * i)
    else:
        # El controlador por defecto trae 4 puertos, que ya ocuparían tableta y ranuras.
        _sub(dev, "controller", type="usb", model="qemu-xhci", ports=15)
    _sub(dev, "input", type="tablet", bus="usb")
    if not x86:
        _sub(dev, "input", type="keyboard", bus="usb")
    channel = _sub(dev, "channel", type="spicevmc")
    _sub(channel, "target", type="virtio", name="com.redhat.spice.0")
    for _ in range(3):  # ranuras para conectar USB desde la ventana de la máquina
        _sub(dev, "redirdev", bus="usb", type="spicevmc")
    _sub(dev, "serial", type="pty")  # consola de texto
    agent = _sub(dev, "channel", type="unix")
    _sub(agent, "target", type="virtio", name="org.qemu.guest_agent.0")
    if p.old:
        # Su último controlador puede ocupar un procesador entero después de volver a una instantánea encendida.
        _sub(dev, "memballoon", model="none")
    else:
        _sub(_sub(dev, "rng", model="virtio"), "backend", "/dev/urandom", model="random")
