"""Configuración recomendada al crear y revisión de máquinas existentes. Sin Qt ni libvirt."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .domxml import PRESETS, DomainConfig
from .osinfo import OSInfo


@dataclass(frozen=True)
class Machine:
    """Lo que ofrece el equipo donde correrá la máquina. 0 = sin dato."""
    memory: int  # MiB
    cpus: int
    free_memory: int = 0  # MiB
    free_disk: int = 0  # GiB


@dataclass(frozen=True)
class Tip:
    field: str  # memory | cpus | disk
    value: int
    why: str


def size(mib: int) -> str:
    return f"{mib / 1024:.1f}".removesuffix(".0").replace(".", ",") + " GB" if mib >= 1024 else f"{mib} MB"


def recommend(os_id: str, info: OSInfo | None, host: Machine) -> dict[str, Tip]:
    p = PRESETS[os_id]
    name = info.name if info else p.label
    # Con solo el mínimo, el sistema arranca pero va justo: el doble, o el perfil si es más.
    memory = (info.memory or max(p.memory, 2 * info.min_memory)) if info else p.memory
    if p.secure:
        memory = max(memory, p.memory)
    disk = (info.disk or max(p.disk, info.min_disk)) if info else p.disk
    if p.windows and not (info and info.disk):
        disk = max(disk, p.disk)
    cpus = max(p.cpus, info.cpus, info.min_cpus) if info else p.cpus

    minimum = info.min_memory if info else 0
    why = f"Uso cómodo de {name}" + (f"; el mínimo es {size(minimum)}." if minimum else ".")
    half = host.memory // 2 // 128 * 128
    if memory > half:
        memory = max(half, 128)
        why = f"La mitad de la memoria de este equipo; {name} preferiría más."
    tips = {"memory": Tip("memory", memory, why)}

    allowed = max(1, host.cpus // 2)
    tips["cpus"] = Tip("cpus", min(cpus, allowed),
                       f"La mitad de los {host.cpus} de este equipo, para que siga respondiendo."
                       if cpus >= allowed else f"Suficientes para {name}; el equipo tiene {host.cpus}.")
    why = "Sistema, actualizaciones y algunos programas"
    why += f"; el mínimo es {info.min_disk} GB." if info and info.min_disk else "."
    tips["disk"] = Tip("disk", disk, why + " Solo ocupa lo que se use.")
    return tips


def warnings(info: OSInfo | None, host: Machine, *, memory: int, cpus: int, disk: int, arch="x86_64",
             virt="kvm", today: date | None = None) -> dict[str, list[str]]:
    """Avisos sobre lo elegido, por página: general, hardware y disk (disk=0: sin disco)."""
    general, hardware, storage = [], [], []
    if info:
        if info.arch and info.arch != arch and not (arch == "x86_64" and info.arch.startswith("i")):
            general.append(f"La imagen es para {info.arch}, pero la máquina sería {arch}: no arrancará.")
        if info.eol and info.eol < (today or date.today()).isoformat():
            general.append(f"{info.name} ya no recibe actualizaciones de seguridad (desde {info.eol}).")
        if memory < info.min_memory:
            hardware.append(f"{info.name} necesita al menos {size(info.min_memory)} de memoria.")
        if cpus < info.min_cpus:
            hardware.append(f"{info.name} necesita al menos {info.min_cpus} procesadores.")
        if disk and disk < info.min_disk:
            storage.append(f"{info.name} necesita un disco de al menos {info.min_disk} GB.")
    if virt == "qemu":
        general.append("Sin KVM la máquina se emula por software: será mucho más lenta.")
    if host.memory and memory > host.memory * 3 // 4:
        hardware.append("Es más de tres cuartas partes de la memoria del equipo: puede volverse lento.")
    elif host.free_memory and memory > host.free_memory:
        hardware.append(f"Ahora mismo hay {size(host.free_memory)} libres. Cierra programas u otras "
                        "máquinas antes de iniciarla.")
    if host.cpus > 1 and cpus >= host.cpus:
        hardware.append("Usa todos los procesadores del equipo: deja alguno libre.")
    if disk and host.free_disk and disk > host.free_disk:
        storage.append(f"Solo hay {host.free_disk} GB libres: el disco no podrá llenarse.")
    return {"general": general, "hardware": hardware, "disk": storage}


def review(cfg: DomainConfig, host: Machine | None = None) -> list[tuple[str, str]]:
    """Mejoras para una máquina existente: (página de configuración, texto)."""
    if not cfg.is_qemu:
        return []
    p, found = PRESETS[cfg.os_id], []
    arch = cfg.root.find("os/type")
    arch = arch.get("arch", "") if arch is not None else ""
    if cfg.os_id == "win11" and not (cfg.tpm and cfg.efi):
        found.append(("system", "Windows 11 exige UEFI y TPM 2.0; falta alguno."))
    if host and host.cpus and cfg.cpus > host.cpus:
        found.append(("system", f"Tiene {cfg.cpus} procesadores y el equipo {host.cpus}: irá más lenta."))
    if host and host.memory and cfg.memory > host.memory * 3 // 4:
        found.append(("system", "Usa más de tres cuartas partes de la memoria del equipo."))
    if cfg.os_id == "linux" and arch == "x86_64":
        slow = [d.target for d in cfg.disks if d.device == "disk" and d.bus in ("ide", "sata")]
        if slow:
            found.append(("storage", f"Disco {', '.join(slow)}: con VirtIO sería más rápido. Linux ya "
                                     "trae el controlador, pero conviene una copia antes de cambiarlo."))
        if any(n.model in ("e1000", "e1000e", "rtl8139") for n in cfg.nics):
            found.append(("network", "Adaptador de red: con VirtIO sería más rápido."))
    if not p.windows and cfg.root.get("type") == "qemu" and arch == "x86_64":
        found.append(("system", "Se emula por software. Con KVM sería mucho más rápida."))
    return found
