"""Instalación desatendida de Ubuntu, Debian y Fedora: respuestas y núcleo del instalador. Sin Qt ni libvirt.

En vez de rehacer la ISO, se saca de ella el núcleo y la máquina arranca con él mientras instala; por un canal avisa
si terminó o falló. Ubuntu lee las respuestas de un disco y solo se salta la confirmación si el núcleo recibe
«autoinstall». Debian y Fedora las toman de su disco inicial (initrd), así que se les añaden ahí.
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
UBUNTU, DEBIAN, FEDORA = "ubuntu", "debian", "fedora"
DOMAINS = {UBUNTU: "ubuntu.com", DEBIAN: "debian.org", FEDORA: "fedoraproject.org"}  # como en osinfo-db


@dataclass(frozen=True)
class Installer:
    """Dónde está cada cosa en la ISO. `mark` solo lo traen aquellas cuyo instalador admite respuestas."""
    info: str  # archivo que la identifica
    pattern: str  # lo que dice: versión, arquitectura y, en Ubuntu, si es LTS
    kernel: str
    initrd: str
    mark: str
    options: str  # {label}: nombre del volumen


INSTALLERS = {
    UBUNTU: Installer("/.disk/info",
                      r"Ubuntu(?:-Server)? (?P<version>\d+\.\d+)[\d.]*(?P<lts> LTS)?\b.* (?P<arch>amd64|arm64)\b",
                      "/casper/vmlinuz", "/casper/initrd", "/casper/install-sources.yaml", "autoinstall quiet splash"),
    DEBIAN: Installer("/.disk/info",
                      r"Debian GNU/Linux (?P<version>\d+)[\d.]* .* (?P<arch>amd64|arm64) (?:NETINST|DVD|CD)\b",
                      "/install.amd/vmlinuz", "/install.amd/initrd.gz", "/install.amd/initrd.gz",
                      "auto=true priority=critical vga=788 quiet"),
    # No dice de quién es: otras de la familia traen el mismo archivo, pero no el aviso legal de Fedora.
    FEDORA: Installer("/.discinfo", r"[\d.]+\n(?:Fedora )?(?P<version>\d+)\n(?P<arch>x86_64|aarch64)\b",
                      "/images/pxeboot/vmlinuz", "/images/pxeboot/initrd.img", "/Fedora-Legal-README.txt",
                      "inst.stage2=hd:LABEL={label} inst.ks=file:/ks.cfg quiet"),
}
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
    system: str = UBUNTU
    desktop: bool = True  # Debian y Fedora: Ubuntu trae una ISO para cada caso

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


# main-menu[240]: WARNING **: Configuring 'partman-base' failed with error code 1
ERROR = "main-menu.[0-9].*failed with error code"


def cpio(files: dict[str, tuple[int, str]]) -> bytes:
    """Archivos (permisos y contenido) en el formato del disco inicial de Linux (cpio «newc»)."""
    out = b""
    entries = [(name, 0o100000 | mode, text.encode()) for name, (mode, text) in files.items()]
    for inode, (name, mode, body) in enumerate([*entries, ("TRAILER!!!", 0, b"")], 1):
        raw = name.encode() + b"\0"
        fields = (inode, mode, 0, 0, 1, 0, len(body), 0, 0, 0, 0, len(raw), 0)
        for part in (b"070701" + b"".join(b"%08X" % n for n in fields) + raw, body):
            out += part + b"\0" * (-len(part) % 4)
    return out


def _tell(word: str) -> str:
    """Orden que avisa por el canal desde el instalador de Debian, que no tiene udev con nombres."""
    return (f"modprobe virtio_console; p=$(grep -lx {CHANNEL} /sys/class/virtio-ports/*/name | head -n1); "
            f"echo {word} > /dev/$(basename $(dirname $p))")


def debian_files(a: LinuxAnswers) -> dict[str, tuple[int, str]]:
    """Lo que se añade al disco inicial de Debian: las respuestas y quien vigila los errores.

    El instalador no avisa de ellos: solo quedan en su registro mientras espera en pantalla. No sirve
    preseed/early_command, que espera a que acabe todo lo que lanza.
    """
    watch = f"""#!/bin/sh
while sleep 5; do
    if grep -q '{ERROR}' /var/log/syslog; then
        {_tell(FAILED)}
        break
    fi
done </dev/null >/dev/null 2>&1 &
"""
    return {"preseed.cfg": (0o600, preseed(a)), "lib/debian-installer-startup.d/S99boxemu": (0o755, watch)}


def preseed(a: LinuxAnswers) -> str:
    """Respuestas del instalador de Debian."""
    layout, _, variant = a.keyboard.partition("+")
    disk = ('d=$(list-devices disk | head -n1); debconf-set partman-auto/disk "$d"; '
            'debconf-set grub-installer/bootdev "$d"')
    keys = (f"sed -i 's/^XKBLAYOUT=.*/XKBLAYOUT=\"{layout}\"/; s/^XKBVARIANT=.*/XKBVARIANT=\"{variant}\"/' "
            "/target/etc/default/keyboard")
    # A estas alturas el CD ya no está montado y apt esperaría a que alguien lo insertara. Sin red no se instalan,
    # pero el sistema sí.
    tools = ("sed -i 's/^deb cdrom/#&/' /target/etc/apt/sources.list; in-target apt-get update; "
             "in-target apt-get install -y qemu-guest-agent" + (" spice-vdagent" if a.desktop else ""))
    lines = (
        ("debian-installer/locale", "string", f"{a.language}.UTF-8"),
        ("keyboard-configuration/xkb-keymap", "select", layout),
        ("netcfg/choose_interface", "select", "auto"),
        ("netcfg/get_hostname", "string", computer_name(a.computer).lower()),
        ("netcfg/get_domain", "string", ""),
        ("hw-detect/load_firmware", "boolean", "false"),
        ("apt-setup/use_mirror", "boolean", "true"),  # con el DVD no usaría ninguno, y no trae los agentes
        ("mirror/country", "string", "manual"),
        ("mirror/http/hostname", "string", "deb.debian.org"),
        ("mirror/http/directory", "string", "/debian"),
        ("mirror/http/proxy", "string", ""),
        ("passwd/root-login", "boolean", "false"),  # el usuario queda en sudo
        ("passwd/user-fullname", "string", a.user),
        ("passwd/username", "string", a.user),
        ("passwd/user-password-crypted", "password", hash_password(a.password)),
        ("clock-setup/utc", "boolean", "true"),
        ("time/zone", "string", a.timezone),
        ("clock-setup/ntp", "boolean", "true"),
        ("partman-auto/method", "string", "regular"),
        ("partman-auto/choose_recipe", "select", "atomic"),
        ("partman-partitioning/confirm_write_new_label", "boolean", "true"),
        ("partman/choose_partition", "select", "finish"),
        ("partman/confirm", "boolean", "true"),
        ("partman/confirm_nooverwrite", "boolean", "true"),
        ("partman-efi/non_efi_system", "boolean", "true"),
        ("apt-setup/cdrom/set-first", "boolean", "false"),
        ("apt-setup/disable-cdrom-entries", "boolean", "true"),
        ("apt-setup/non-free-firmware", "boolean", "true"),
        ("pkgsel/include", "string", "console-setup"),  # sin él, la consola se queda en teclado inglés
        ("grub-installer/only_debian", "boolean", "true"),
        ("grub-installer/with_other_os", "boolean", "true"),
        ("finish-install/reboot_in_progress", "note", ""),
        ("debian-installer/exit/poweroff", "boolean", "true"),  # el siguiente arranque ya no lleva este núcleo
        ("partman/early_command", "string", disk),
        ("preseed/late_command", "string", f"{keys}; {tools} || true; {_tell(DONE)}"),
    )
    chosen = "standard, gnome-desktop" if a.desktop else "standard"
    # El sistema instalado vuelve a preguntar el teclado si no se da por contestada «variant», aunque vaya vacía.
    package = "keyboard-configuration keyboard-configuration"
    keyboard = (f"{package}/variant select \n{package}/layoutcode string {layout}\n"
                f"{package}/variantcode string {variant}\n")
    return "".join(f"d-i {key} {kind} {value}\n" for key, kind, value in lines) + keyboard + (
        f"tasksel tasksel/first multiselect {chosen}\npopularity-contest popularity-contest/participate boolean false\n")


def kickstart(a: LinuxAnswers) -> str:
    """Respuestas del instalador de Fedora."""
    layout, _, variant = a.keyboard.partition("+")
    keyboard = f"{layout} ({variant})" if variant else layout
    tell = f"echo {{}} > /dev/virtio-ports/{CHANNEL}"
    # El reparto automático de Server no pasa de 15 GB, sea cual sea el disco.
    disk, chosen = ("autopart --type=btrfs", "workstation") if a.desktop else (
        "reqpart --add-boot\npart / --fstype=xfs --size=4096 --grow", "server")
    # «cmdline»: si algo falta, termina con error en vez de quedarse preguntando.
    return f"""cmdline
url --metalink=https://mirrors.fedoraproject.org/metalink?repo=fedora-$releasever&arch=$basearch
lang {a.language}.UTF-8
keyboard --xlayouts='{keyboard}'
timezone {a.timezone} --utc
network --bootproto=dhcp --device=link --activate --hostname={computer_name(a.computer).lower()}
rootpw --lock
user --name={a.user} --gecos="{a.user}" --groups=wheel --iscrypted --password={hash_password(a.password)}
zerombr
clearpart --all --initlabel
{disk}
bootloader
firstboot --disable
poweroff
%packages
@^{chosen}-product-environment
qemu-guest-agent
{"spice-vdagent" if a.desktop else ""}
%end
%post
systemctl set-default {"graphical" if a.desktop else "multi-user"}.target
%end
%post --nochroot
{tell.format(DONE)}
%end
%onerror
{tell.format(FAILED)}
%end
"""


def _label(iso) -> str:
    with open(iso, "rb") as f:
        f.seek(16 * 2048 + 40)  # descriptor principal de ISO 9660
        return f.read(32).decode("ascii", "replace").strip()


def release(iso) -> tuple[str, str, str, str] | None:
    """(sistema, nombre, versión, arquitectura) si el instalador de la ISO admite respuestas; None si no.

    Lo dice el contenido de la ISO: osinfo-db tarda en conocer las versiones nuevas.
    """
    if not shutil.which("xorriso"):
        return None
    with tempfile.TemporaryDirectory() as tmp:
        texts = {}
        for number, name in enumerate(dict.fromkeys(i.info for i in INSTALLERS.values())):
            path = Path(tmp, str(number))
            texts[name] = path.read_text(errors="replace") if _extract(iso, [(name, path)]) else ""
        for system, installer in INSTALLERS.items():
            found = re.match(installer.pattern, texts[installer.info])  # Kubuntu, Debian Live… sin probar
            if found and _extract(iso, [(installer.mark, Path(tmp, "m")), (installer.kernel, Path(tmp, "k"))]):
                about = found.groupdict()
                return (system, f"{system.title()} {about['version']}{about.get('lts') or ''}", about["version"],
                        {"amd64": "x86_64", "arm64": "aarch64"}.get(about["arch"], about["arch"]))
    return None


class Media:
    """Archivos de una instalación en curso: el núcleo y, en Ubuntu, su disco de respuestas (`iso`)."""

    def __init__(self, answers):
        self.iso = Path(answers)
        self.folder = self.iso.with_name(self.iso.name.removesuffix("-respuestas.iso") + "-instalador")
        self.kernel, self.initrd, self.log, self._options = (
            self.folder / n for n in ("vmlinuz", "initrd", "estado", "opciones"))

    def build(self, answers: LinuxAnswers, iso):
        if self.folder.exists():
            raise RuntimeError(tr("{path} already exists.", path=self.folder))
        installer = INSTALLERS[answers.system]
        if answers.system == UBUNTU:
            write_iso(self.iso, "cidata", {"user-data": user_data(answers), "meta-data": "instance-id: boxemu\n"})
        self.folder.mkdir(mode=0o700)
        try:
            files = [(installer.kernel, self.kernel), (installer.initrd, self.initrd)]
            if not _extract(iso, files):
                raise RuntimeError(tr("The installer could not be read from the ISO image."))
            for _, path in files:
                path.chmod(0o600)
            self._options.write_text(installer.options.format(label=_label(iso)))
            if answers.system != UBUNTU:
                added = debian_files(answers) if answers.system == DEBIAN else {
                    "ks.cfg": (0o600, kickstart(answers))}
                with self.initrd.open("ab") as out:  # el núcleo une los discos iniciales que van seguidos
                    out.write(b"\0" * (-out.tell() % 4) + cpio(added))
        except BaseException:
            self.remove()
            raise

    @property
    def ready(self) -> bool:
        return self.kernel.is_file() and self.initrd.is_file()

    @property
    def options(self) -> str:
        """Parámetros del núcleo."""
        try:
            return self._options.read_text()
        except OSError:
            return INSTALLERS[UBUNTU].options  # empezada con BoxEmu 0.5.0

    @property
    def state(self) -> str:
        """Lo que contó el instalador: DONE, FAILED o vacío."""
        try:
            words = self.log.read_text(errors="replace").split()
        except OSError:
            return ""
        return next((w for w in (DONE, FAILED) if w in words), "")

    def remove(self):
        self.iso.unlink(missing_ok=True)
        for path in (self.kernel, self.initrd, self.log, self._options):
            path.unlink(missing_ok=True)
        try:
            self.folder.rmdir()
        except OSError:
            pass  # no existe, o tiene algo que no es nuestro
