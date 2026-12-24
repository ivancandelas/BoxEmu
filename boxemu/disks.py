"""Reconocer un disco virtual que ya existe, para crear una máquina con él. Sin Qt ni libvirt."""
from __future__ import annotations

import json
import os
import re
import struct
import tempfile
from dataclasses import dataclass
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

from .i18n import tr
from .importer import DISK_FORMATS, ApplianceError, SourceDisk, check_disk, qemu_img

FILTER = tr("Disks (*.qcow2 *.img *.raw *.vdi *.vmdk *.vhd *.vhdx)") + ";;" + tr("All files (*)")
FLOPPY_FILTER = tr("Floppy disk images (*.img *.ima *.flp *.vfd)") + ";;" + tr("All files (*)")
FLOPPIES = {n * 1024 for n in (160, 180, 320, 360, 720, 1200, 1440, 1680, 1722, 2880)}  # tamaños de los disquetes
DIRECT = ("qcow2", "raw")  # los demás son de otros programas: se usa una copia convertida
FORMATS = (*DIRECT, "vdi", "vmdk", "vhdx", "vpc")
BASE = ".boxemu-base.qcow2"  # discos que comparten los clones enlazados; solo los crea BoxEmu
_PACKED = (b"\x1f\x8b", b"\xfd7zXZ\x00", b"\x28\xb5\x2f\xfd", b"BZh", b"PK\x03\x04", b"7z\xbc\xaf\x27\x1c")
_ESP = bytes.fromhex("28732ac11ff8d211ba4b00a0c93ec93b")  # partición de arranque UEFI, en GPT


@dataclass(frozen=True)
class DiskInfo:
    path: str
    format: str
    size: int  # bytes que ve la máquina
    uefi: bool = False  # solo arranca con UEFI
    writable: bool = True

    @property
    def direct(self) -> bool:
        """Se puede usar el archivo tal cual, sin copiarlo."""
        return self.format in DIRECT and self.writable

    @property
    def source(self) -> SourceDisk:
        return SourceDisk(Path(self.path), self.format, Path(self.path).name)


def is_floppy(path) -> bool:
    """Por su tamaño exacto; si no se puede leer (en otro equipo), por la extensión."""
    try:
        return os.path.getsize(path) in FLOPPIES
    except OSError:
        return str(path).lower().endswith((".ima", ".flp", ".vfd"))


def looks_cloud(path) -> bool:
    """Por el nombre: una imagen de nube, con cloud-init. Las «nocloud» de Debian no lo traen."""
    return bool(re.search(r"(?<!no)cloud|-generic-", Path(path).name.lower()))


def only_uefi(start: bytes) -> bool:
    """start: los primeros 34 sectores. Con código de arranque en el primero, también sirve BIOS."""
    if len(start) < 512 or start[510:512] != b"\x55\xaa" or any(start[:440]):
        return False
    if start[512:520] == b"EFI PART":
        return any(start[n:n + 16] == _ESP for n in range(1024, len(start), 128))
    return any(start[446 + 16 * n + 4] == 0xEF for n in range(4))


def has_children(path) -> bool:
    """Si otro qcow2 de la misma carpeta usa este disco como base: modificarlo dañaría al otro."""
    path = os.path.realpath(path)
    for file in Path(path).parent.iterdir():
        try:
            if not file.is_file():
                continue
            with file.open("rb") as f:
                head = f.read(20)
                if len(head) < 20 or head[:4] != b"QFI\xfb":
                    continue
                where, length = struct.unpack(">QI", head[8:20])
                f.seek(where)
                base = f.read(min(length, 4096)) if where else b""
        except OSError:
            continue  # no se deja leer: tampoco es de esta persona
        if base and os.path.realpath(file.parent / os.fsdecode(base)) == path:
            return True
    return False


def untouched(path) -> bool:
    """Un disco derivado en el que todavía no se ha escrito nada: es igual que su base."""
    info = json.loads(qemu_img("info", "--output=json", str(path)))
    return bool(info.get("backing-filename")) and not any(
        part["depth"] == 0 for part in json.loads(qemu_img("map", "--output=json", str(path))))


def derive(base, path):
    """Disco nuevo que solo guarda lo que cambie respecto a base."""
    qemu_img("create", "-q", "-f", "qcow2", "-b", str(base), "-F", "qcow2", str(path))


def freeze(path: Path) -> Path:
    """Convierte el disco en una base de solo lectura y deja en su sitio uno derivado. Devuelve la base."""
    if untouched(path):  # ya se hizo antes y no ha cambiado: así la cadena no crece
        base = Path(json.loads(qemu_img("info", "--output=json", str(path)))["full-backing-filename"])
        if base.name.endswith(BASE):
            return base
    stem = path.name.removesuffix(".qcow2")
    base, n = path.with_name(stem + BASE), 1
    while base.exists():
        base, n = path.with_name(f"{stem}-{n}{BASE}"), n + 1
    fresh = path.with_name(f".{base.name}.new")
    os.link(path, base)  # con dos nombres para el mismo archivo, un corte a la mitad no deja a nadie sin disco
    try:
        derive(base, fresh)
        os.chmod(base, 0o444)
        os.replace(fresh, path)
    except BaseException:
        fresh.unlink(missing_ok=True)
        os.chmod(path, 0o600)
        base.unlink()
        raise
    return base


def _being_written(f) -> bool:
    """QEMU marca con un cerrojo el byte 101 de los discos que modifica; qemu-img no avisa si son raw."""
    if not hasattr(fcntl, "F_OFD_GETLK"):
        return False
    ask = struct.pack("hhqqi4x", fcntl.F_WRLCK, os.SEEK_SET, 101, 1, 0)
    try:
        return struct.unpack("hhqqi4x", fcntl.fcntl(f, fcntl.F_OFD_GETLK, ask))[0] != fcntl.F_UNLCK
    except OSError:
        return False


def _start(spec) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp, "inicio")
        qemu_img("dd", "-O", "raw", "bs=512", "count=34", f"if={spec}", f"of={out}")
        return out.read_bytes()


def probe(path) -> DiskInfo:
    """Lee qué es ese archivo, sin cambiarlo. ApplianceError explica por qué no sirve."""
    file = Path(path)
    if not file.is_file():
        raise ApplianceError(tr("That file does not exist."))
    if file.suffix.lower() in (".ova", ".ovf", ".vbox", ".vmx"):
        raise ApplianceError(tr("That is a whole machine, not a disk. Use New → Import."))
    try:
        with file.open("rb") as f:
            head = f.read(512)
            f.seek(16 * 2048 + 1)
            optical = f.read(5) == b"CD001"
            busy = _being_written(f)
    except OSError as exc:
        raise ApplianceError(tr("Could not read {path}: {error}", path=path, error=exc.strerror)) from None
    if head.startswith(_PACKED):
        raise ApplianceError(tr("That file is compressed. Extract it and choose the disk inside."))
    if optical:
        raise ApplianceError(tr("That is an optical disc image. Choose it in “ISO image”."))
    if busy:
        raise ApplianceError(tr("Another machine is using that disk. Turn it off first."))
    info = json.loads(qemu_img("info", "--output=json", str(file)))
    fmt = info["format"]
    if fmt == "raw":  # un .vhd de tamaño fijo solo se distingue por el final
        fmt = "vpc" if DISK_FORMATS.get(file.suffix.lower()) == "vpc" else "raw"
    if fmt not in FORMATS or not info["virtual-size"]:
        raise ApplianceError(tr("That file is not a virtual disk that can be used."))
    disk = DiskInfo(str(file), fmt, info["virtual-size"], writable=os.access(file, os.R_OK | os.W_OK))
    check_disk(disk.source)  # que no dependa de archivos de otra carpeta
    return DiskInfo(disk.path, fmt, disk.size, only_uefi(_start(disk.source.spec)), disk.writable)
