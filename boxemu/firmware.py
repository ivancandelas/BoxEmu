"""Configuración de arranque UEFI (NVRAM) de cada instantánea, que libvirt no guarda. Sin Qt.

Solo en la conexión de usuario: en la del sistema ese archivo es de root.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path


def folder(uuid) -> Path:
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"
    return Path(base, "boxemu/firmware", uuid)


def nvram(xml) -> Path | None:
    """El archivo de la máquina. Puede no existir aún: se crea en el primer arranque."""
    el = ET.fromstring(xml).find("os/nvram")
    if el is None:
        return None
    source = el.find("source")
    path = (source.get("file") if source is not None else el.text or "").strip()
    return Path(path) if path else None


def machine_file(uuid) -> Path:
    """Junto a los de libvirt, que lo borra con la máquina. Con el UUID: no cambia al renombrarla."""
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base, "libvirt/qemu/nvram", f"{uuid}_VARS.qcow2")


def create(template, path: Path):
    """Configuración sin estrenar en qcow2, el único formato que cabe en una instantánea encendida."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".boxemu-")
    os.close(handle)
    try:
        subprocess.run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", str(template), temp], check=True,
                       capture_output=True, timeout=30)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def template(raw) -> Path:
    """La plantilla del firmware en qcow2; la misma para todas las máquinas que usan ese firmware."""
    name = hashlib.sha256(Path(raw).read_bytes()).hexdigest()[:32]
    path = folder("plantillas") / f"{name}.qcow2"
    if not path.exists():
        create(raw, path)
    return path


def kept(uuid, snap) -> Path:
    # Con la fecha: otra instantánea con el mismo nombre, hecha fuera de BoxEmu, no usa esta copia.
    root = ET.fromstring(snap.getXMLDesc())
    key = f"{snap.getName()}\n{root.findtext('creationTime', '')}"
    return folder(uuid) / hashlib.sha256(key.encode()).hexdigest()[:32]


def _copy(source: Path, target: Path):
    """Copia completa o nada: un corte a medias no deja la máquina sin arranque."""
    handle, temp = tempfile.mkstemp(dir=target.parent, prefix=".boxemu-")
    try:
        with os.fdopen(handle, "wb") as out, source.open("rb") as data:
            shutil.copyfileobj(data, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, target)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def keep(uuid, snap, path: Path):
    copy = kept(uuid, snap)
    copy.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        _copy(path, copy)
    else:
        copy.with_suffix(".new").touch()  # aún no había arrancado: al volver, tampoco


def has(uuid, snap) -> bool:
    copy = kept(uuid, snap)
    return copy.exists() or copy.with_suffix(".new").exists()


def bring_back(uuid, snap, path: Path):
    copy = kept(uuid, snap)
    if copy.exists():
        _copy(copy, path)
    elif copy.with_suffix(".new").exists():
        path.unlink(missing_ok=True)


def forget(copy: Path):
    for path in (copy, copy.with_suffix(".new")):
        path.unlink(missing_ok=True)


def forget_all(uuid):
    shutil.rmtree(folder(uuid), ignore_errors=True)
