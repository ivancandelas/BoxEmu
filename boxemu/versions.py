"""Lo que depende de la versión de libvirt y virtiofsd: si alcanza, se permite; si no, se dice cuál hace falta. Sin Qt."""
from __future__ import annotations

import functools
import re
import subprocess
from pathlib import Path

from .i18n import tr

# Carpetas: las versiones con las que se comprobó. Otras algo anteriores quizá sirvan, pero hay avisos de estados
# que después no se recuperan. UEFI: según las notas de libvirt, 10.9 las toma y 10.10 corrige volver a ellas.
SHARES = (11, 3), (1, 13)
UEFI = (10, 10)
VIRTIOFSD = ("/usr/libexec/virtiofsd", "/usr/lib/virtiofsd", "/usr/lib/qemu/virtiofsd")


def of_libvirt(number: int) -> tuple[int, int]:
    return number // 1_000_000, number // 1000 % 1000


@functools.cache
def virtiofsd() -> tuple[int, int]:
    """La de este equipo; (0, 0) si no se sabe."""
    program = next((p for p in VIRTIOFSD if Path(p).exists()), "")
    try:
        text = subprocess.run([program, "--version"], capture_output=True, text=True, timeout=5).stdout if program else ""
    except (OSError, subprocess.SubprocessError):
        text = ""
    found = re.search(r"virtiofsd\D*(\d+)\.(\d+)", text)
    return (int(found[1]), int(found[2])) if found else (0, 0)


def _text(version) -> str:
    return ".".join(map(str, version)) if any(version) else "?"


def shares_limit(libvirt: tuple[int, int], daemon: tuple[int, int]) -> str:
    """Vacío si se puede guardar el estado con carpetas conectadas; si no, la explicación."""
    if libvirt >= SHARES[0] and daemon >= SHARES[1]:
        return ""
    return tr("While shared folders are connected, the state cannot be saved, and snapshots cannot be taken with the "
              "machine running.") + " " + tr(
        "It is possible with libvirt {libvirt} and virtiofsd {virtiofsd} or later; here you have {libvirt2} and "
        "{virtiofsd2}.", libvirt=_text(SHARES[0]), virtiofsd=_text(SHARES[1]), libvirt2=_text(libvirt),
        virtiofsd2=_text(daemon))


def uefi_limit(libvirt: tuple[int, int], qcow2: bool) -> str:
    """Lo mismo para las instantáneas de una máquina UEFI encendida."""
    if libvirt >= UEFI and qcow2:
        return ""
    text = tr("UEFI machines only allow snapshots while powered off.") + " "
    if libvirt >= UEFI:
        return text + tr("To take them while running, its firmware settings would have to be in qcow2 format.")
    return text + tr("With libvirt {need} or later they can be taken while running, if the firmware settings are in "
                     "qcow2 format; here you have {have}.", need=_text(UEFI), have=_text(libvirt))
