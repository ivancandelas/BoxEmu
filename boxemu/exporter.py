"""Guarda una máquina en un .ova que abren VirtualBox, VMware y BoxEmu. Sin Qt ni libvirt; los discos solo se leen."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .domxml import PRESETS
from .i18n import tr
from .importer import ApplianceError, Cancelled, SourceDisk, copy_disk, qemu_img, require_space

FILTER = tr("Virtual appliance (*.ova)")
OVF, RASD, VSSD, VMW, VBOX = (
    "http://schemas.dmtf.org/ovf/envelope/1",
    "http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/CIM_ResourceAllocationSettingData",
    "http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/CIM_VirtualSystemSettingData",
    "http://www.vmware.com/schema/ovf", "http://www.virtualbox.org/ovf/machine")
# Sistema -> (número CIM, nombre en VMware, nombre en VirtualBox)
SYSTEMS = {"linux": ("101", "otherLinux64Guest", "Linux_64"), "bsd": ("78", "freebsd64Guest", "FreeBSD_64"),
           "win11": ("102", "windows11_64Guest", "Windows11_64"), "win10": ("102", "windows9_64Guest", "Windows10_64"),
           "win7": ("105", "windows7_64Guest", "Windows7_64"), "winxp": ("67", "winXPProGuest", "WindowsXP"),
           "win9x": ("17", "win98Guest", "Windows98"), "dos": ("14", "dosGuest", "DOS"), "other": ("102", "otherGuest64", "Other_64")}
CONFIG = 64 * 1024  # sitio reservado al principio para la descripción, que se escribe al final
BLOCK = 2**20


@dataclass
class Machine:
    name: str
    os_id: str
    memory: int  # MiB
    cpus: int
    efi: bool = False
    description: str = ""
    disks: list[SourceDisk] = field(default_factory=list)
    nics: int = 1


def file_name(text) -> str:
    """Nombre que admiten todos los sistemas."""
    return re.sub(r'[\x00-\x1f<>:"/\\|?*]+', "-", text).strip(" .-")[:80] or "vm"


def describe(vm: Machine, files: list[tuple[str, int, int]]) -> bytes:
    """El OVF. files: (nombre, bytes del archivo, bytes que ve la máquina) de cada disco."""
    for prefix, uri in (("ovf", OVF), ("rasd", RASD), ("vssd", VSSD), ("vmw", VMW), ("vbox", VBOX)):
        ET.register_namespace(prefix, uri)

    def add(parent, tag, text=None, space=OVF, **attrs):
        el = ET.SubElement(parent, f"{{{space}}}{tag}",
                           {k if k.startswith("{") else f"{{{OVF}}}{k}": str(v) for k, v in attrs.items()})
        el.text = None if text is None else str(text)
        return el

    root = ET.Element(f"{{{OVF}}}Envelope")
    refs = add(root, "References")
    section = add(root, "DiskSection")
    add(section, "Info", "Virtual disks")
    for n, (name, size, capacity) in enumerate(files, 1):
        add(refs, "File", id=f"file{n}", href=name, size=size)
        add(section, "Disk", diskId=f"disk{n}", fileRef=f"file{n}", capacity=capacity,
            format="http://www.vmware.com/interfaces/specifications/vmdk.html#streamOptimized")
    section = add(root, "NetworkSection")
    add(section, "Info", "Logical networks")
    add(add(section, "Network", name="NAT"), "Description", "NAT")

    system = add(root, "VirtualSystem", id=vm.name)
    add(system, "Info", "A virtual machine")
    add(system, "Name", vm.name)
    if vm.description:
        section = add(system, "AnnotationSection")
        add(section, "Info", "Notes")
        add(section, "Annotation", vm.description)
    number, vmware, virtualbox = SYSTEMS.get(vm.os_id, SYSTEMS["other"])
    section = add(system, "OperatingSystemSection", id=number, **{f"{{{VMW}}}osType": vmware})
    add(section, "Info", "Guest system")
    add(section, "Description", virtualbox)
    add(section, "OSType", virtualbox, VBOX, required="false")

    hardware = add(system, "VirtualHardwareSection")
    add(hardware, "Info", "Virtual hardware")
    about = add(hardware, "System")
    for tag, text in (("ElementName", "Virtual Hardware Family"), ("InstanceID", 0),
                      ("VirtualSystemIdentifier", vm.name), ("VirtualSystemType", "vmx-14")):
        add(about, tag, text, VSSD)

    def item(kind, name, number, **fields):
        fields |= {"ElementName": name, "InstanceID": number, "ResourceType": kind}
        el = add(hardware, "Item")
        for tag in sorted(fields):  # el esquema los pide en orden alfabético
            add(el, tag, fields[tag], RASD)
    item(3, "CPU", 1, VirtualQuantity=vm.cpus, AllocationUnits="hertz * 10^6")
    item(4, "Memory", 2, VirtualQuantity=vm.memory, AllocationUnits="byte * 2^20")
    ide = PRESETS[vm.os_id].bus == "ide"  # los más antiguos no traen controladores SATA ni E1000
    if ide:
        for n in range(2):
            item(5, f"IDE Controller {n}", 3 + n, Address=n, ResourceSubType="PIIX4")
    else:
        item(20, "SATA Controller", 3, Address=0, ResourceSubType="AHCI")
    for n in range(len(files)):
        item(17, f"Hard Disk {n + 1}", 10 + n, Parent=3 + n // 2 if ide else 3, AddressOnParent=n % 2 if ide else n,
             HostResource=f"ovf:/disk/disk{n + 1}")
    for n in range(vm.nics):
        item(10, f"Ethernet {n + 1}", 50 + n, AutomaticAllocation="true", Connection="NAT", ResourceSubType="PCNet32" if PRESETS[vm.os_id].nic in ("pcnet", "rtl8139") else "E1000",
             AddressOnParent=n)
    if vm.efi:
        add(hardware, "Config", space=VMW, required="false", **{f"{{{VMW}}}key": "firmware", f"{{{VMW}}}value": "efi"})
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")


def _capacity(disk: SourceDisk) -> int:
    return json.loads(qemu_img("info", "--output=json", disk.spec))["virtual-size"]


def _header(name, size) -> bytes:
    info = tarfile.TarInfo(name)
    info.size, info.mode = size, 0o644
    return info.tobuf(tarfile.GNU_FORMAT)  # este admite discos de más de 8 GB


def _pad(size) -> bytes:
    return bytes(-size % 512)


def export(vm: Machine, target, progress=None, cancelled=None):
    """Escribe el .ova; si falla o se cancela, lo que hubiera en target sigue igual."""
    target = Path(target)
    sizes = [_capacity(d) for d in vm.disks]
    needed = [json.loads(qemu_img("measure", "--output=json", "-O", "qcow2", d.spec))["required"] for d in vm.disks]
    require_space(target.parent, sum(needed) + max(needed, default=0))
    name, files, sums = file_name(vm.name), [], []
    try:
        with tempfile.TemporaryDirectory(prefix=".boxemu-", dir=target.parent) as tmp:
            part = Path(tmp, "part.ova")
            with part.open("wb") as out:
                out.write(bytes(512 + CONFIG))
                for i, disk in enumerate(vm.disks):
                    report = (lambda p, i=i: progress((i * 100 + p * .95) / len(vm.disks))) if progress else None
                    vmdk = Path(tmp, f"{name}-disk{i + 1}.vmdk")
                    copy_disk(["-o", "subformat=streamOptimized,adapter_type=lsilogic", disk.spec], disk.name, vmdk, "vmdk",
                              report, cancelled)
                    size, digest = vmdk.stat().st_size, hashlib.sha256()
                    out.write(_header(vmdk.name, size))
                    with vmdk.open("rb") as f:
                        while block := f.read(BLOCK):
                            if cancelled and cancelled():
                                raise Cancelled
                            digest.update(block)
                            out.write(block)
                    out.write(_pad(size))
                    vmdk.unlink()  # solo hace falta sitio para uno a la vez
                    files.append((vmdk.name, size, sizes[i]))
                    sums.append((vmdk.name, digest))
                text = describe(vm, files)
                if len(text) > CONFIG:
                    raise ApplianceError(tr("The machine's notes are too long to export."))
                text = text.ljust(CONFIG)  # los espacios al final son válidos en XML
                sums.insert(0, (f"{name}.ovf", hashlib.sha256(text)))
                manifest = "".join(f"SHA256({n})= {d.hexdigest()}\n" for n, d in sums).encode()
                out.write(_header(f"{name}.mf", len(manifest)) + manifest + _pad(len(manifest)) + bytes(1024))
                out.seek(0)
                out.write(_header(f"{name}.ovf", CONFIG) + text)
                out.flush()
                os.fsync(out.fileno())
            os.replace(part, target)
    except OSError as exc:
        raise ApplianceError(tr("Could not write {path}: {error}", path=target, error=exc.strerror or exc)) from exc
