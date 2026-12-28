"""BoxEmu en el menú de aplicaciones de Linux: archivo .desktop e icono del usuario. Sin Qt."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

APP_ID = "boxemu"
ICON = Path(__file__).with_name("boxemu.svg")
ROOT = ICON.parent.parent  # el repositorio, o la carpeta con run.py dentro de un paquete


def appimage() -> str:
    """El archivo AppImage, solo si este BoxEmu corre desde él y no desde una terminal que él abrió."""
    image, folder = os.environ.get("APPIMAGE"), os.environ.get("APPDIR")
    return image if image and folder and ROOT.is_relative_to(Path(folder).resolve()) else ""


def command(module="", *args, detached=False) -> list[str]:
    """Orden que abre BoxEmu, o uno de sus módulos, en otro proceso.

    detached: sigue vivo al cerrar BoxEmu. En una AppImage necesita su propio montaje, porque el de este
    proceso desaparece con él.
    """
    if getattr(sys, "frozen", False):  # BoxEmu.exe
        start = [sys.executable]
    elif detached and appimage():
        start = [appimage()]
    elif (ROOT / "run.py").exists():
        start = [sys.executable, str(ROOT / "run.py")]
    else:
        return [sys.executable, "-m", f"boxemu.{module}" if module else "boxemu", *args]
    return [*start, *(("--module", module) if module else ()), *args]


def packaged() -> bool:
    """Instalado con el paquete del sistema."""
    return ROOT.is_relative_to("/usr")


def available() -> bool:
    """Un paquete del sistema ya trae su propia entrada en el menú."""
    return sys.platform.startswith("linux") and not packaged()


def _data() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")


def desktop_path() -> Path:
    return _data() / "applications" / f"{APP_ID}.desktop"


def icon_path() -> Path:
    return _data() / "icons/hicolor/scalable/apps" / f"{APP_ID}.svg"


def _quoted(text: str) -> str:
    """Argumento de Exec: se protege de la shell y de los códigos % del formato."""
    for char in '\\"`$':
        text = text.replace(char, "\\" + char)
    return '"' + text.replace("\\", "\\\\").replace("%", "%%") + '"'


NAMES = {
    "de": ("Virtuelle Maschinen und Container", "Virtuelle Maschinen und Container verwalten"),
    "es": ("Máquinas virtuales y contenedores", "Administra máquinas virtuales y contenedores"),
    "fr": ("Machines virtuelles et conteneurs", "Gérer des machines virtuelles et des conteneurs"),
    "it": ("Macchine virtuali e container", "Gestisce macchine virtuali e container"),
    "ja": ("仮想マシンとコンテナー", "仮想マシンとコンテナーを管理します"),
    "ko": ("가상 머신 및 컨테이너", "가상 머신과 컨테이너를 관리합니다"),
    "pl": ("Maszyny wirtualne i kontenery", "Zarządzanie maszynami wirtualnymi i kontenerami"),
    "pt_BR": ("Máquinas virtuais e contêineres", "Gerencie máquinas virtuais e contêineres"),
    "ru": ("Виртуальные машины и контейнеры", "Управление виртуальными машинами и контейнерами"),
    "zh_CN": ("虚拟机和容器", "管理虚拟机和容器"),
}


def _translated(key, which) -> str:
    return "".join(f"{key}[{code}]={texts[which]}\n" for code, texts in NAMES.items())


def content(program="", python=sys.executable, folder=ROOT) -> str:
    """program: la orden, si BoxEmu está empaquetado; si no, se ejecuta desde su carpeta."""
    place = "" if program else "Path=" + str(folder).replace("\\", "\\\\") + "\n"
    program = program or f"{_quoted(python)} -m boxemu"
    return f"""[Desktop Entry]
Type=Application
Name=BoxEmu
GenericName=Virtual machines and containers
{_translated("GenericName", 0)}Comment=Manage virtual machines and containers
{_translated("Comment", 1)}Exec={program}
{place}Icon={APP_ID}
Terminal=false
Categories=System;Emulator;
Keywords=virtual;machine;vm;qemu;kvm;libvirt;docker;podman;virtualbox;container;máquina;contenedor;
StartupNotify=true
StartupWMClass={APP_ID}
"""


def installed() -> bool:
    return desktop_path().exists()


def install() -> Path:
    for path in (desktop_path(), icon_path()):
        path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ICON, icon_path())
    desktop_path().write_text(content(_quoted(appimage()) if appimage() else ""), encoding="utf-8")
    os.utime(_data() / "icons/hicolor")  # avisa a los escritorios de que hay un icono nuevo
    return desktop_path()


def remove():
    for path in (desktop_path(), icon_path()):
        path.unlink(missing_ok=True)
