"""Saber si hay una versión nueva y, si BoxEmu es un AppImage, reemplazarlo cuando la persona lo pide. Sin Qt."""
from __future__ import annotations

import http.client
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import launcher
from .backend import BackendError
from .download import Damaged, open_url, to_file
from .i18n import tr
from .importer import Cancelled

REPO = "ivancandelas/BoxEmu"
API = f"https://api.github.com/repos/{REPO}/releases"
LATEST = API + "/latest"  # sin borradores ni versiones de prueba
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


def _open(url):
    return open_url(url, Accept="application/vnd.github+json")


def latest() -> str:
    """La última publicada. No se envía nada del equipo ni la versión instalada."""
    try:
        with _open(LATEST) as answer:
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
    if can_install():
        return tr("BoxEmu can download it and replace this file: {path}", path=launcher.appimage())
    if image := launcher.appimage():
        return tr("Download the AppImage and replace this file with it: {path}", path=image)
    if getattr(sys, "frozen", False) and Path(sys.executable).with_name("unins000.exe").exists():
        return tr("Download the installer from its page and open it: it replaces this version and keeps your settings.")
    if getattr(sys, "frozen", False):
        return tr("Download it from its page and replace the BoxEmu folder with the new one.")
    if launcher.packaged():
        return tr("Download the .deb package and install it with: {command}",
                  command=f"sudo apt install ./boxemu_{version}_amd64.deb")
    return tr("You run BoxEmu from its source code: update it with git pull.")


def can_install() -> bool:
    """Solo un AppImage en una carpeta donde se pueda escribir; un paquete lo actualiza el sistema."""
    image = launcher.appimage()
    return bool(image) and platform.machine() == "x86_64" and os.access(Path(image).resolve().parent, os.W_OK)


def _asset(version) -> tuple[str, int, str]:
    """Dirección, tamaño y suma SHA-256 del AppImage de esa versión."""
    name = f"BoxEmu-{version}-x86_64.AppImage"
    try:
        with _open(f"{API}/tags/v{version}") as answer:
            asset = next(a for a in json.loads(answer.read(2**20))["assets"] if a["name"] == name)
        kind, _, digest = asset["digest"].partition(":")
        if kind != "sha256" or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError(asset["digest"])
        return f"https://github.com/{REPO}/releases/download/v{version}/{name}", int(asset["size"]), digest
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration) as exc:
        raise BackendError(tr("The new version could not be downloaded: {exc}", exc=exc or name)) from None


def install(version, progress=lambda percent: None, cancelled=lambda: False):
    """Descarga el AppImage, comprueba la suma y que arranque, y solo entonces reemplaza el actual, de una vez."""
    image = Path(launcher.appimage()).resolve()
    url, size, digest = _asset(version)
    new = image.with_name(f".{image.name}.new")
    try:
        try:
            to_file(url, new, size, digest, "sha256", progress, cancelled)
        except (OSError, http.client.HTTPException) as exc:
            raise BackendError(tr("The new version could not be downloaded: {exc}", exc=exc)) from None
        except Damaged:
            raise BackendError(tr("The download is damaged, so nothing was changed. Try again.")) from None
        shutil.copymode(image, new)
        _try(new)
        if cancelled():
            raise Cancelled
        os.replace(new, image)
    finally:
        new.unlink(missing_ok=True)


def _try(image):
    """Que arranque en este equipo: podría necesitar un Python más nuevo."""
    clean = {k: v for k, v in os.environ.items() if k not in ("APPIMAGE", "APPDIR", "ARGV0", "OWD")}
    try:
        result = subprocess.run([str(image), "--help"], env=clean, capture_output=True, text=True, timeout=60)
        error = "" if result.returncode == 0 else (result.stderr.strip() or str(result.returncode))
    except (OSError, subprocess.SubprocessError) as exc:
        error = str(exc)
    if error:
        raise BackendError(tr("The new version does not start on this computer, so nothing was changed.") + f"\n\n{error}")
