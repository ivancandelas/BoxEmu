"""Identifica una ISO por su contenido y consulta sus requisitos en osinfo-db.

La lectura corre en otro proceso (`python3 -m boxemu.osinfo ISO`): si falta la
biblioteca o la imagen está dañada, el asistente sigue funcionando sin sugerencias.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from . import autoinstall, launcher
from .domxml import windows_id


@dataclass(frozen=True)
class OSInfo:
    id: str
    name: str
    family: str  # linux | winnt | freebsd…
    arch: str = ""  # vacío = la imagen no lo dice
    eol: str = ""  # AAAA-MM-DD
    min_memory: int = 0  # MiB; 0 = sin dato
    min_cpus: int = 0
    min_disk: int = 0  # GiB
    memory: int = 0  # recomendados
    cpus: int = 0
    disk: int = 0
    auto: str = ""  # «ubuntu», «debian», «fedora» o «freebsd», si su instalador admite respuestas
    live: bool = False  # Debian o Fedora «en vivo»: ese instalador no admite respuestas
    language: str = ""  # el de la ISO de Windows, p. ej. es-MX

    @property
    def preset(self) -> str:
        """Perfil de BoxEmu que mejor le queda."""
        if self.family == "winnt":
            return windows_id(self.id.rsplit("/", 1)[-1])
        if self.family.endswith("bsd"):
            return "bsd"
        return self.family if self.family in ("linux", "dos") else "other"


def identify(path: str) -> OSInfo | None:
    """None si no se reconoce, no se puede leer o falta la biblioteca."""
    if not Path(path).is_file():
        return None
    try:
        out = subprocess.run(launcher.command("osinfo", str(Path(path).resolve())),
                             capture_output=True, text=True, timeout=20, check=True,
                             cwd=Path(__file__).parents[1]).stdout
        data = json.loads(out)
        return OSInfo(**data) if data else None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None


def expected(iso) -> OSInfo:
    """Lo mismo para una ISO del catálogo que aún no se descarga."""
    distro = iso.osinfo.split("/")[-2]
    auto = distro if iso.auto and shutil.which("xorriso") else ""
    try:
        out = subprocess.run(launcher.command("osinfo", "--id", iso.osinfo), capture_output=True, text=True, timeout=20,
                             check=True, cwd=Path(__file__).parents[1]).stdout
        resources = json.loads(out)
        return OSInfo(iso.osinfo, iso.name, distro if iso.os_id == "bsd" else iso.os_id, "x86_64", auto=auto, **resources)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return OSInfo(iso.osinfo, iso.name, distro if iso.os_id == "bsd" else iso.os_id, "x86_64", auto=auto)


def media_language(volume: str) -> str:
    """CCCOMA_X64FRE_ES-MX_DV9 -> es-MX"""
    found = re.search(r"_([A-Z]{2})-([A-Z]{2})_", volume)
    return f"{found[1].lower()}-{found[2]}" if found else ""


def _version(os_) -> tuple:
    try:
        return tuple(int(n) for n in (os_.get_version() or "").split("."))
    except ValueError:
        return ()


def _resources(os_, arch) -> dict:
    found = {}
    for prefix, items in (("min_", os_.get_minimum_resources()), ("", os_.get_recommended_resources())):
        items = items.get_elements()
        match = next((r for wanted in (arch, "all") for r in items
                      if r.get_architecture() == wanted), None)
        if match:
            found |= {f"{prefix}memory": max(0, match.get_ram()) // 2**20,
                      f"{prefix}cpus": max(0, match.get_n_cpus()),
                      f"{prefix}disk": max(0, match.get_storage()) // 2**30}
    return found


def _latest(db, distro, arch):
    """La última versión conocida de esa distribución que dice sus requisitos."""
    return max((o for o in db.get_os_list().get_elements() if o.get_distro() == distro and _version(o)
                and _resources(o, arch)), key=_version, default=None)


def _freedos(volume: str) -> OSInfo | None:
    """FD14-LiveCD -> FreeDOS 1.4. osinfo-db solo conoce hasta la 1.3."""
    found = re.match(r"FD(\d)(\d)[-_]", volume, re.I)
    if not found:
        return None
    version = f"{found[1]}.{found[2]}"
    return OSInfo(f"http://freedos.org/freedos/{version}", f"FreeDOS {version}", "dos", "i686", min_memory=32,
                  min_cpus=1, memory=64)


# Versiones más nuevas que osinfo-db, por la etiqueta del disco: (patrón, nombre, distribución y dominio en osinfo-db).
_LABELS = ((r"Install-Leap-(?P<version>\d+\.\d+)-(?P<arch>\w+)", "openSUSE Leap", "opensuse", "opensuse.org"),
           (r"alpine-\w+ (?P<version>\d+\.\d+)[\d.]* (?P<arch>\w+)", "Alpine Linux", "alpinelinux", "alpinelinux.org"),
           (r"Rocky-(?P<version>\d+)-\d+-(?P<arch>\w+?)-", "Rocky Linux", "rocky", "rockylinux.org"),
           (r"AlmaLinux-(?P<version>\d+)-\d+-(?P<arch>\w+?)-", "AlmaLinux", "almalinux", "almalinux.org"),
           (r"Linux Mint (?P<version>\d+(?:\.\d+)?) .*(?P<arch>64)-?bit", "Linux Mint", "linuxmint", "linuxmint.com"),
           (r"Fedora-.*-(?P<version>\d+)$", "Fedora", "fedora", "fedoraproject.org"))


def label(volume: str) -> tuple[str, str, str, str]:
    """(id, nombre, distribución, arquitectura) que dice la etiqueta; vacíos si no se conoce."""
    for pattern, name, distro, domain in _LABELS:
        if found := re.match(pattern, volume):
            arch = found.groupdict().get("arch", "")
            return (f"http://{domain}/{distro}/{found['version']}", f"{name} {found['version']}", distro,
                    "x86_64" if arch == "64" else arch)
    return "", "", "", ""


# Etiquetas de las evaluaciones de Windows 7, que osinfo-db no conoce y son las que Microsoft aún ofrece.
_WINDOWS_7 = re.compile(r"(?:GRMC|GSP1RMC|LRMC)\w*?EVAL_", re.I)


def _database():
    import gi
    gi.require_version("Libosinfo", "1.0")
    from gi.repository import Libosinfo
    loader = Libosinfo.Loader()
    loader.process_default_path()
    return Libosinfo, loader.get_db()


def _requirements(id_, arch="x86_64") -> dict:
    """Los de ese sistema o, si es más nuevo que la base de datos, los de la última versión conocida."""
    distro = id_.split("/")[-2]
    if distro == "freedos":
        return {"min_memory": 32, "min_cpus": 1, "memory": 64}
    if distro in autoinstall.BSD:
        return {}
    db = _database()[1]
    os_ = db.get_os(id_)
    if not (os_ and _resources(os_, arch)):
        os_ = _latest(db, distro, arch)
    return _resources(os_, arch) if os_ else {}


def _read(path) -> OSInfo | None:
    Libosinfo, db = _database()
    media = Libosinfo.Media.create_from_location(path, None)
    db.identify_media(media)
    os_ = media.get_os()
    known = autoinstall.release(path) if not os_ or os_.get_distro() in autoinstall.INSTALLERS | autoinstall.BSD else None
    auto = known[0] if known and known[3] == autoinstall.ARCH and autoinstall.can_install(
        path, known[0]) else ""
    if not os_ and known:
        system, name, version, arch = known
        if system in autoinstall.BSD:  # osinfo-db solo conoce versiones viejas: sus requisitos no sirven
            return OSInfo(f"http://{autoinstall.DOMAINS[system]}/{system}/{version}", name, system, arch, auto=auto)
        source = _latest(db, system, arch)
        return OSInfo(f"http://{autoinstall.DOMAINS[system]}/{system}/{version}", name, "linux", arch, auto=auto,
                      **_resources(source, arch) if source else {})
    arch, volume = media.get_architecture() or "", media.get_volume_id() or ""
    if not os_ and _WINDOWS_7.match(volume):
        os_, arch = db.get_os("http://microsoft.com/win/7"), "x86_64" if "XEVAL" in volume.upper() else "i686"
    labelled = label(volume)
    if arch == "i686" and "x86_64" in volume:  # osinfo-db confunde el instalador por red de Tumbleweed
        arch = "x86_64"
    if not os_:
        id_, name, distro, arch = labelled
        if not id_:
            return _freedos(volume)
        source = _latest(db, distro, arch)
        return OSInfo(id_, name, "linux", arch, **_resources(source, arch) if source else {})
    source, name = os_, os_.get_name()
    if not _version(os_):
        # Versión más nueva que la base de datos: sirven los requisitos de la última conocida.
        source = _latest(db, os_.get_distro(), arch) or os_
        name = known[1] if known else labelled[1] or name
    return OSInfo(os_.get_id(), name, os_.get_family() or "", "" if arch == "all" else arch,
                  os_.get_eol_date_string() or "", **_resources(source, arch),
                  auto=auto, live=media.get_live() and not auto and os_.get_distro() in (
                      autoinstall.DEBIAN, autoinstall.FEDORA), language=media_language(volume))


if __name__ == "__main__":
    if sys.argv[1] == "--id":
        print(json.dumps(_requirements(sys.argv[2])))
    else:
        result = _read(sys.argv[1])
        print(json.dumps(asdict(result) if result else None))
