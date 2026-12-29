"""Saber si hay una versión nueva y ponerla cuando la persona lo pide: en un AppImage o, en Windows, con el instalador. Sin Qt."""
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
# A la vista el avance y los errores. Los visores usan los mismos archivos: hay que cerrarlos.
SETUP_OPTIONS = "/SILENT", "/NORESTART", "/FORCECLOSEAPPLICATIONS", "/reopen=1"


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


def installed() -> bool:
    """En Windows, con el instalador y no con el .zip."""
    return bool(getattr(sys, "frozen", False)) and Path(sys.executable).with_name("unins000.exe").exists()


def how_to(version: str) -> str:
    """Qué hacer con ella, según cómo se instaló este BoxEmu."""
    if installed():
        return tr("BoxEmu can download it and install it. Your settings are kept.")
    if can_install():
        return tr("BoxEmu can download it and replace this file: {path}", path=launcher.appimage())
    if image := launcher.appimage():
        return tr("Download the AppImage and replace this file with it: {path}", path=image)
    if getattr(sys, "frozen", False) and sys.platform == "darwin":
        return tr("Download the .dmg, quit BoxEmu and drag the new one to Applications, replacing the current one.")
    if getattr(sys, "frozen", False):
        return tr("Download it from its page and replace the BoxEmu folder with the new one.")
    if launcher.packaged():
        return tr("Download the .deb package and install it with: {command}",
                  command=f"sudo apt install ./boxemu_{version}_amd64.deb")
    return tr("You run BoxEmu from its source code: update it with git pull.")


def can_install() -> bool:
    """Lo instalado en Windows, o un AppImage en una carpeta donde se pueda escribir; un paquete lo actualiza el sistema."""
    if installed():
        return True
    image = launcher.appimage()
    return bool(image) and platform.machine() == "x86_64" and os.access(Path(image).resolve().parent, os.W_OK)


def _asset(version, name) -> tuple[str, int, str]:
    """Dirección, tamaño y suma SHA-256 de un archivo de esa versión."""
    try:
        with _open(f"{API}/tags/v{version}") as answer:
            asset = next(a for a in json.loads(answer.read(2**20))["assets"] if a["name"] == name)
        kind, _, digest = asset["digest"].partition(":")
        if kind != "sha256" or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError(asset["digest"])
        return f"https://github.com/{REPO}/releases/download/v{version}/{name}", int(asset["size"]), digest
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration) as exc:
        raise BackendError(tr("The new version could not be downloaded: {exc}", exc=exc or name)) from None


def _setup() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "boxemu/BoxEmu-setup.exe"


def open_installer():
    """Lo ya descargado. Cierra lo que quede de BoxEmu, instala y lo abre de nuevo."""
    if sys.platform == "win32":  # si no, buscaría sus bibliotecas en la carpeta que va a reemplazar
        import ctypes
        ctypes.WinDLL("kernel32").SetDllDirectoryW(None)
    subprocess.Popen([str(_setup()), *SETUP_OPTIONS], cwd=_setup().parent, env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"})


def ready() -> bool:
    """Otra ventana de BoxEmu pudo borrarlo al abrirse."""
    return _setup().exists()


def tidy():
    """Al abrir BoxEmu: el instalador ya se usó, o se descargará otra vez."""
    try:
        _setup().unlink(missing_ok=True)
    except OSError:
        pass  # aún está terminando; la próxima vez


def install(version, progress=lambda percent: None, cancelled=lambda: False):
    """Descarga el AppImage, comprueba la suma y que arranque, y solo entonces reemplaza el actual, de una vez.

    En Windows solo descarga y comprueba el instalador: después, open_installer().
    """
    if installed():
        _setup().parent.mkdir(parents=True, exist_ok=True)
        return _download(version, f"BoxEmu-{version}-windows-x64-setup.exe", _setup(), progress, cancelled)
    image = Path(launcher.appimage()).resolve()
    new = image.with_name(f".{image.name}.new")
    try:
        _download(version, f"BoxEmu-{version}-x86_64.AppImage", new, progress, cancelled)
        shutil.copymode(image, new)
        _try(new)
        if cancelled():
            raise Cancelled
        os.replace(new, image)
    finally:
        new.unlink(missing_ok=True)


def _download(version, name, path, progress, cancelled):
    url, size, digest = _asset(version, name)
    try:
        to_file(url, path, size, digest, "sha256", progress, cancelled)
    except (OSError, http.client.HTTPException) as exc:
        raise BackendError(tr("The new version could not be downloaded: {exc}", exc=exc)) from None
    except Damaged:
        raise BackendError(tr("The download is damaged, so nothing was changed. Try again.")) from None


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
