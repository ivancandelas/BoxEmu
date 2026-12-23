"""BoxEmu en el menú de aplicaciones de Linux: archivo .desktop e icono del usuario. Sin Qt."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

APP_ID = "boxemu"
ICON = Path(__file__).with_name("boxemu.svg")


def available() -> bool:
    return sys.platform.startswith("linux")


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


def content(python=sys.executable, folder=ICON.parent.parent) -> str:
    folder = str(folder).replace("\\", "\\\\")
    return f"""[Desktop Entry]
Type=Application
Name=BoxEmu
GenericName=Virtual machines and containers
GenericName[es]=Máquinas virtuales y contenedores
Comment=Manage virtual machines and containers
Comment[es]=Administra máquinas virtuales y contenedores
Exec={_quoted(python)} -m boxemu
Path={folder}
Icon={APP_ID}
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
    desktop_path().write_text(content(), encoding="utf-8")
    os.utime(_data() / "icons/hicolor")  # avisa a los escritorios de que hay un icono nuevo
    return desktop_path()


def remove():
    for path in (desktop_path(), icon_path()):
        path.unlink(missing_ok=True)
