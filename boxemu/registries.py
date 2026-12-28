"""Registros de imágenes privados. Sin Qt.

BoxEmu no guarda contraseñas: usa las de `docker login`, que las deja donde diga la configuración de Docker.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from .backend import BackendError
from .i18n import tr

HUB, HUB_KEY = "docker.io", "https://index.docker.io/v1/"


def runtime_dir() -> str:
    return os.environ.get("XDG_RUNTIME_DIR") or (f"/run/user/{os.getuid()}" if hasattr(os, "getuid") else tempfile.gettempdir())


def config_path(scheme="docker") -> Path:
    if scheme == "podman":
        own = Path(os.environ.get("REGISTRY_AUTH_FILE") or Path(runtime_dir(), "containers/auth.json"))
        return own if own.exists() else Path.home() / ".config/containers/auth.json"
    return Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker") / "config.json"


def _config(scheme) -> dict:
    try:
        data = json.loads(config_path(scheme).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def server_of(image: str) -> str:
    first, slash, _ = image.partition("/")
    return first if slash and ("." in first or ":" in first or first == "localhost") else HUB


def _plain(key: str) -> str:
    """El servidor de una entrada de la configuración, que puede llevar «https://» y una ruta."""
    server = re.sub(r"^https?://", "", key).partition("/")[0]
    return HUB if server in ("index.docker.io", "registry-1.docker.io") else server


def _helper(name, order, given="") -> str:
    """Los programas `docker-credential-…` guardan las claves en el llavero del escritorio."""
    if not re.fullmatch(r"[\w.-]+", name):
        return ""
    try:
        done = subprocess.run([f"docker-credential-{name}", order], input=given, capture_output=True, text=True, timeout=30)
        return done.stdout if done.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def credentials(server: str, scheme="docker") -> dict | None:
    """Lo que hay que enviar a ese servidor, o None si no se ha iniciado sesión en él."""
    config = _config(scheme)
    for key, auth in (config.get("auths") or {}).items():
        if _plain(key) == server and isinstance(auth, dict):
            if auth.get("identitytoken"):
                return {"identitytoken": auth["identitytoken"], "serveraddress": key}
            if auth.get("auth"):
                try:
                    user, _, secret = base64.b64decode(auth["auth"]).decode().partition(":")
                except ValueError:
                    continue
                return {"username": user, "password": secret.rstrip("\0"), "serveraddress": key}
    store = (config.get("credHelpers") or {}).get(server) or config.get("credsStore")
    for key in ([HUB_KEY] if server == HUB else [server, f"https://{server}"]) if store else ():
        try:
            found = json.loads(_helper(store, "get", key))
        except ValueError:
            continue
        if found.get("Secret"):
            token = {"identitytoken": found["Secret"]} if found.get("Username") == "<token>" else {
                "username": found["Username"], "password": found["Secret"]}
            return {**token, "serveraddress": key}
    return None


def header(image: str, scheme="docker") -> dict[str, str]:
    """La clave solo se envía a Docker cuando la imagen es de ese servidor."""
    found = credentials(server_of(image), scheme)
    return {"X-Registry-Auth": base64.urlsafe_b64encode(json.dumps(found).encode()).decode()} if found else {}


def signed_in(scheme="docker") -> list[str]:
    config = _config(scheme)
    found = {_plain(k) for k in config.get("auths") or {}} | set(config.get("credHelpers") or {})
    if store := config.get("credsStore"):
        try:
            found |= {_plain(k) for k in json.loads(_helper(store, "list"))}
        except ValueError:
            pass
    return sorted(found)


def keeps_plain_text(scheme="docker") -> bool:
    return not _config(scheme).get("credsStore")


def login(engine: list[str], server: str, user: str, secret: str):
    if not re.fullmatch(r"[\w.-]+(:\d+)?", server) or not user or user.startswith("-") or not secret:
        raise BackendError(tr("Write the server, for example ghcr.io, the user and the password."))
    # Por la entrada, no como argumento: los argumentos los ve cualquier usuario del equipo.
    _run([*engine, "login", *([] if server == HUB else [server]), "--username", user, "--password-stdin"], secret)


def logout(engine: list[str], server: str):
    _run([*engine, "logout", *([] if server == HUB else [server])])


def _run(command, given=""):
    try:
        done = subprocess.run(command, input=given, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackendError(str(exc)) from None
    if done.returncode:
        raise BackendError(done.stderr.strip()[-500:] or tr("Error {status}", status=done.returncode))
