"""Instalación desatendida de Ubuntu: respuestas, disco y núcleo del instalador. Sin Qt ni libvirt.

El instalador solo se salta la confirmación si el núcleo recibe «autoinstall». En vez de rehacer la ISO, se saca
de ella el núcleo y la máquina arranca con él mientras instala; por un canal avisa si terminó o falló.
"""
from __future__ import annotations

import ctypes
import json
import locale
import re
import secrets
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .i18n import tr
from .unattended import computer_name, write_iso

ARCH = "x86_64"  # la única comprobada
CHANNEL = "org.boxemu.install.0"
KERNEL = "/casper/vmlinuz", "/casper/initrd"
INFO = "/.disk/info"
MARK = "/casper/install-sources.yaml"  # lo traen las ISO cuyo instalador admite respuestas
DONE, FAILED = "boxemu-done", "boxemu-error"
RESERVED = {"root", "admin", "adm", "daemon", "bin", "sys", "sync", "games", "man", "lp", "mail", "news", "uucp", "proxy",
            "backup", "list", "irc", "nobody", "sudo", "staff", "users", "operator", "plugdev", "netdev", "systemd-network",
            "sshd", "gdm", "messagebus", "syslog", "audio", "video", "disk", "kvm", "lxd", "docker"}


def host_language() -> str:
    found = re.match(r"[a-z]{2,3}_[A-Z]{2}", locale.setlocale(locale.LC_CTYPE) or "")
    return found[0] if found else "en_US"


def host_keyboard() -> str:
    """Distribución del equipo, p. ej. «latam» o «us+intl»."""
    text = ""
    for path in ("/etc/default/keyboard", "/etc/vconsole.conf", "/etc/X11/xorg.conf.d/00-keyboard.conf"):
        try:
            text += Path(path).read_text(errors="replace") + "\n"
        except OSError:
            pass

    def value(name):
        found = re.search(rf'^\s*(?:{name}=|Option\s+"{name.replace("XKB", "Xkb").title()}"\s+)"?([\w,-]*)"?', text, re.M | re.I)
        return found[1].split(",")[0] if found else ""
    layout, variant = value("XKBLAYOUT"), value("XKBVARIANT")
    return f"{layout}+{variant}" if layout and variant else layout or "us"


def host_timezone() -> str:
    try:
        _, _, zone = str(Path("/etc/localtime").resolve()).partition("/zoneinfo/")
    except OSError:
        zone = ""
    return zone or "Etc/UTC"


def suggest_user(name: str) -> str:
    plain = re.sub(r"[^a-z0-9_-]", "", name.lower()).lstrip("0123456789_-")[:32]
    return plain if plain not in RESERVED else ""


def hash_password(password: str) -> str:
    """SHA-512 de crypt(3), lo que guarda Linux: la contraseña no queda escrita en el disco de respuestas."""
    for name in ("libcrypt.so.1", "libcrypt.so.2"):
        try:
            lib = ctypes.CDLL(name)
            break
        except OSError:
            continue
    else:
        raise RuntimeError(tr("The libcrypt library, needed to protect the password, is missing."))
    lib.crypt.restype, lib.crypt.argtypes = ctypes.c_char_p, (ctypes.c_char_p, ctypes.c_char_p)
    done = lib.crypt(password.encode(), f"$6${secrets.token_hex(8)}$".encode())
    if not done or not done.startswith(b"$6$"):
        raise RuntimeError(tr("The password could not be protected."))
    return done.decode()


@dataclass(frozen=True)
class LinuxAnswers:
    user: str
    password: str = field(repr=False)
    computer: str = ""
    language: str = "en_US"
    keyboard: str = "us"  # distribución o distribución+variante
    timezone: str = "Etc/UTC"

    def problem(self) -> str:
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", self.user):
            return tr("The Linux user name starts with a lowercase letter and allows only lowercase letters without "
                      "accents, numbers, “-” and “_”.")
        if self.user in RESERVED:
            return tr("Linux reserves that user name. Choose another one.")
        if not self.password or re.search(r"[\x00-\x1f]", self.password):
            return tr("Type a password for the user.")
        if not re.fullmatch(r"[a-z]{2,3}_[A-Z]{2}", self.language):
            return tr("Write the language and region like “es_MX” or “en_US”.")
        if not re.fullmatch(r"[a-z]{2,10}(\+[\w-]{1,30})?", self.keyboard):
            return tr("Write the keyboard like “us”, “es” or “latam”.")
        return ""


def user_data(a: LinuxAnswers) -> str:
    layout, _, variant = a.keyboard.partition("+")

    def tell(word):
        return f"echo {word} > /dev/virtio-ports/{CHANNEL} || true"
    data = {"version": 1, "locale": f"{a.language}.UTF-8", "keyboard": {"layout": layout, "variant": variant},
            "timezone": a.timezone,
            "identity": {"hostname": computer_name(a.computer).lower(), "realname": a.user, "username": a.user,
                         "password": hash_password(a.password)},
            "storage": {"layout": {"name": "direct"}},  # el predeterminado del servidor deja medio disco sin usar
            # Sin red no se instalan, pero el sistema sí.
            "late-commands": ["curtin in-target -- sh -c 'apt-get install -y qemu-guest-agent spice-vdagent' || true",
                              tell(DONE)],
            "error-commands": [tell(FAILED)],
            "shutdown": "poweroff"}  # para que el siguiente arranque ya no lleve el núcleo del instalador
    return "#cloud-config\n" + json.dumps({"autoinstall": data}, indent=1) + "\n"  # JSON también es YAML


def _extract(iso, pairs) -> bool:
    command = ["xorriso", "-osirrox", "on", "-indev", str(iso)]
    for source, target in pairs:
        command += ["-extract", source, str(target)]
    try:
        done = subprocess.run(command, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0 and all(Path(t).is_file() for _, t in pairs)


def release(iso) -> tuple[str, str, str] | None:
    """(nombre, versión, arquitectura) si es un Ubuntu cuyo instalador admite respuestas; None si no.

    Lo dice el contenido de la ISO: osinfo-db tarda en conocer las versiones nuevas.
    """
    if not shutil.which("xorriso"):
        return None
    with tempfile.TemporaryDirectory() as tmp:
        info = Path(tmp, "info")
        if not _extract(iso, [(INFO, info), (MARK, Path(tmp, "m"))]):
            return None
        found = re.match(r"(Ubuntu)(?:-Server)? (\d+\.\d+)[\d.]*( LTS)?\b.* (amd64|arm64)\b", info.read_text(errors="replace"))
    if not found:
        return None  # Kubuntu, Xubuntu… sin probar
    return f"{found[1]} {found[2]}{found[3] or ''}", found[2], {"amd64": "x86_64", "arm64": "aarch64"}[found[4]]


class Media:
    """Archivos de una instalación en curso, junto a su disco de respuestas."""

    def __init__(self, answers):
        self.iso = Path(answers)
        self.folder = self.iso.with_name(self.iso.name.removesuffix("-respuestas.iso") + "-instalador")
        self.kernel, self.initrd, self.log = (self.folder / n for n in ("vmlinuz", "initrd", "estado"))

    def build(self, answers: LinuxAnswers, iso):
        if self.folder.exists():
            raise RuntimeError(tr("{path} already exists.", path=self.folder))
        write_iso(self.iso, "cidata", {"user-data": user_data(answers), "meta-data": "instance-id: boxemu\n"})
        self.folder.mkdir(mode=0o700)
        files = [(KERNEL[0], self.kernel), (KERNEL[1], self.initrd)]
        if not _extract(iso, files):
            self.remove()
            raise RuntimeError(tr("The installer could not be read from the ISO image."))
        for _, path in files:
            path.chmod(0o600)

    @property
    def ready(self) -> bool:
        return self.kernel.is_file() and self.initrd.is_file()

    @property
    def state(self) -> str:
        """Lo último que contó el instalador: DONE, FAILED o vacío."""
        try:
            words = self.log.read_text(errors="replace").split()
        except OSError:
            return ""
        return next((w for w in (DONE, FAILED) if w in words), "")

    def remove(self):
        self.iso.unlink(missing_ok=True)
        for path in (self.kernel, self.initrd, self.log):
            path.unlink(missing_ok=True)
        try:
            self.folder.rmdir()
        except OSError:
            pass  # no existe, o tiene algo que no es nuestro
