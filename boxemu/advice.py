"""Configuración recomendada al crear y revisión de máquinas existentes. Sin Qt ni libvirt."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .domxml import PRESETS, DomainConfig
from .i18n import decimal, tr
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


MAX_9X = 512  # MiB


def too_much() -> str:
    return tr("Windows 95, 98 and Me may not start with more than {size} of memory.", size=size(MAX_9X))


def size(mib: int) -> str:
    return decimal(f"{mib / 1024:.1f}".removesuffix(".0")) + " GB" if mib >= 1024 else f"{mib} MB"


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
    why = tr("Comfortable for {name}", name=name) + (tr("; the minimum is {minimum}.",
                                                        minimum=size(minimum)) if minimum else ".")
    half = host.memory // 2 // 128 * 128
    if memory > half:
        memory = max(half, 128)
        why = tr("Half of this computer's memory; {name} would prefer more.", name=name)
    tips = {"memory": Tip("memory", memory, why)}

    allowed = max(1, host.cpus // 2)
    tips["cpus"] = Tip("cpus", min(cpus, allowed),
                       tr("Half of this computer's {cpus}, so that it stays responsive.", cpus=host.cpus)
                       if cpus >= allowed else tr("Enough for {name}; the computer has {cpus}.", name=name,
                                                  cpus=host.cpus))
    why = tr("System, updates and a few programs")
    why += tr("; the minimum is {min_disk} GB.", min_disk=info.min_disk) if info and info.min_disk else "."
    tips["disk"] = Tip("disk", disk, why + tr(" It only takes up what is used."))
    return tips


def warnings(info: OSInfo | None, host: Machine, *, memory: int, cpus: int, disk: int, arch="x86_64",
             virt="kvm", today: date | None = None, os_id="") -> dict[str, list[str]]:
    """Avisos sobre lo elegido, por página: general, hardware y disk (disk=0: sin disco)."""
    general, hardware, storage = [], [], []
    if info:
        if info.arch and info.arch != arch and not (arch == "x86_64" and info.arch.startswith("i")):
            general.append(tr("The image is for {arch}, but the machine would be {arch2}: it will not boot.",
                              arch=info.arch, arch2=arch))
        if info.eol and info.eol < (today or date.today()).isoformat():
            general.append(tr("{name} no longer receives security updates (since {eol}).", name=info.name,
                              eol=info.eol))
        if memory < info.min_memory:
            hardware.append(tr("{name} needs at least {min_memory} of memory.", name=info.name,
                               min_memory=size(info.min_memory)))
        if cpus < info.min_cpus:
            hardware.append(tr("{name} needs at least {min_cpus} processors.", name=info.name, min_cpus=info.min_cpus))
        if disk and disk < info.min_disk:
            storage.append(tr("{name} needs a disk of at least {min_disk} GB.", name=info.name, min_disk=info.min_disk))
    if os_id == "win9x" and memory > MAX_9X:
        hardware.append(too_much())
    if virt == "qemu":
        general.append(tr("Without KVM the machine is emulated in software: it will be much slower."))
    if host.memory and memory > host.memory * 3 // 4:
        hardware.append(tr("That is more than three quarters of the computer's memory: it may become slow."))
    elif host.free_memory and memory > host.free_memory:
        hardware.append(tr("Only {free_memory} are free right now. Close programs or other "
                           "machines before starting it.", free_memory=size(host.free_memory)))
    if host.cpus > 1 and cpus >= host.cpus:
        hardware.append(tr("It uses all of the computer's processors: leave at least one free."))
    if disk and host.free_disk and disk > host.free_disk:
        storage.append(tr("Only {free_disk} GB are free: the disk will not be able to fill up.",
                          free_disk=host.free_disk))
    return {"general": general, "hardware": hardware, "disk": storage}


def review(cfg: DomainConfig, host: Machine | None = None) -> list[tuple[str, str]]:
    """Mejoras para una máquina existente: (página de configuración, texto)."""
    if not cfg.is_qemu:
        return []
    p, found = PRESETS[cfg.os_id], []
    arch = cfg.root.find("os/type")
    arch = arch.get("arch", "") if arch is not None else ""
    if cfg.os_id == "win11" and not (cfg.tpm and cfg.efi):
        found.append(("system", tr("Windows 11 requires UEFI and TPM 2.0; one of them is missing.")))
    if cfg.os_id == "win9x" and cfg.memory > MAX_9X:
        found.append(("system", too_much()))
    if host and host.cpus and cfg.cpus > host.cpus:
        found.append(("system", tr("It has {cpus} processors and the computer has {cpus2}: it will run slower.",
                                   cpus=cfg.cpus, cpus2=host.cpus)))
    if host and host.memory and cfg.memory > host.memory * 3 // 4:
        found.append(("system", tr("It uses more than three quarters of the computer's memory.")))
    if cfg.os_id == "linux" and arch == "x86_64":
        slow = [d.target for d in cfg.disks if d.device == "disk" and d.bus in ("ide", "sata")]
        if slow:
            found.append(("storage", tr("Disk {names}: VirtIO would be faster. Linux already includes the driver, but "
                                        "make a copy before changing it.", names=", ".join(slow))))
        if any(n.model in ("e1000", "e1000e", "rtl8139") for n in cfg.nics):
            found.append(("network", tr("Network adapter: VirtIO would be faster.")))
    if not (p.windows or p.dos) and cfg.root.get("type") == "qemu" and arch == "x86_64":
        found.append(("system", tr("It is emulated in software. KVM would be much faster.")))
    return found
