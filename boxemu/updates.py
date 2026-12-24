"""Saber si hay una versión nueva. Solo consulta y avisa: no descarga ni instala. Sin Qt."""
from __future__ import annotations

import json
import re
import urllib.request

from . import launcher
from .backend import BackendError
from .i18n import tr

REPO = "ivancandelas/BoxEmu"
API = f"https://api.github.com/repos/{REPO}/releases/latest"  # sin borradores ni versiones de prueba
EVERY = 24 * 3600


def parse(version: str) -> tuple[int, ...]:
    """(0, 10, 0) de «v0.10.0»; vacío si no es una versión."""
    found = re.fullmatch(r"v?(\d{1,6}(?:\.\d{1,6}){1,3})", version.strip())
    return tuple(map(int, found[1].split("."))) if found else ()


def is_newer(version: str, current: str) -> bool:
    return parse(version) > parse(current)


def is_due(last: float, now: float) -> bool:
    """Una vez al día; si el reloj se atrasó, también."""
    return not 0 <= now - last < EVERY


def latest() -> str:
    """La última publicada. No se envía nada del equipo ni la versión instalada."""
    request = urllib.request.Request(API, headers={"User-Agent": "BoxEmu", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=15) as answer:
            version = parse(json.loads(answer.read(2**20))["tag_name"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise BackendError(tr("Could not look up the latest version: {exc}", exc=exc)) from None
    if not version:
        raise BackendError(tr("The answer about the latest version was not understood."))
    return ".".join(map(str, version))


def page(version: str) -> str:
    return f"https://github.com/{REPO}/releases/tag/v{version}"


def how_to(version: str) -> str:
    """Qué hacer con ella, según cómo se instaló este BoxEmu."""
    if image := launcher.appimage():
        return tr("Download the AppImage and replace this file with it: {path}", path=image)
    if launcher.packaged():
        return tr("Download the .deb package and install it with: {command}",
                  command=f"sudo apt install ./boxemu_{version}_amd64.deb")
    return tr("You run BoxEmu from its source code: update it with git pull.")
