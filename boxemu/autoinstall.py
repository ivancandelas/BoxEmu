"""Instalación desatendida de Ubuntu, Debian, Fedora y FreeBSD, y el usuario de las imágenes de nube. Sin Qt ni libvirt.

En vez de rehacer la ISO, se saca de ella el núcleo y la máquina arranca con él mientras instala; por un canal avisa
si terminó o falló. Ubuntu lee las respuestas de un disco y solo se salta la confirmación si el núcleo recibe
«autoinstall». Debian y Fedora las toman de su disco inicial (initrd), así que se les añaden ahí. FreeBSD solo
las lee de su disco: se usa una copia de la ISO con ellas, que se borra al terminar. Una imagen de nube ya está
instalada: su cloud-init lee el disco de respuestas en el primer arranque.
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
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .i18n import tr
from .unattended import computer_name, write_iso

ARCH = "x86_64"  # la única comprobada
CHANNEL = "org.boxemu.install.0"
UBUNTU, DEBIAN, FEDORA, FREEBSD, OPENBSD = "ubuntu", "debian", "fedora", "freebsd", "openbsd"
CLOUD = "cloud"  # imagen ya instalada, con cloud-init
BSD = {FREEBSD: "FreeBSD", OPENBSD: "OpenBSD"}
DOMAINS = {UBUNTU: "ubuntu.com", DEBIAN: "debian.org", FEDORA: "fedoraproject.org",
           FREEBSD: "freebsd.org", OPENBSD: "openbsd.org"}  # como en osinfo-db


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
BSD_RESERVED = set("root toor daemon operator bin tty kmem games news man sshd smmsp mailnull bind unbound proxy uucp pop "
                   "auditdistd www ntpd hast tests nobody wheel".split())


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
            return tr("The user name starts with a lowercase letter and allows only lowercase letters without "
                      "accents, numbers, “-” and “_”.")
        if self.user in (BSD_RESERVED if self.system == FREEBSD else RESERVED):
            return tr("{system} reserves that user name. Choose another one.", system=BSD.get(self.system, "Linux"))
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


def cloud_data(a: LinuxAnswers) -> str:
    """Primer arranque de una imagen de nube: un solo usuario, que administra con su contraseña."""
    layout, _, variant = a.keyboard.partition("+")
    name = computer_name(a.computer).lower()
    data = {"hostname": name, "locale": f"{a.language}.UTF-8", "timezone": a.timezone,
            "keyboard": {"layout": layout, **({"variant": variant} if variant else {})},
            "users": [{"name": a.user, "gecos": a.user, "shell": "/bin/bash", "lock_passwd": False,
                       "passwd": hash_password(a.password), "sudo": "ALL=(ALL:ALL) ALL"}],
            "ssh_pwauth": True,  # como en una instalación normal
            # Debian solo genera los idiomas de esa lista.
            "bootcmd": [f"[ ! -f /etc/locale.gen ] || grep -q '^{a.language}.UTF-8' /etc/locale.gen || "
                        f"echo '{a.language}.UTF-8 UTF-8' >> /etc/locale.gen"],
            # Debian no trae quien aplique el teclado a la consola; sin él, la clave podría no poderse escribir.
            "runcmd": ["export DEBIAN_FRONTEND=noninteractive; if command -v apt-get; then P=; "
                       "command -v qemu-ga || P=qemu-guest-agent; command -v setupcon || P=\"$P console-setup\"; "
                       "[ -z \"$P\" ] || { timeout 60 apt-get update && timeout 300 apt-get install -y "
                       "-o Dpkg::Options::=--force-confold $P; }; setupcon --force --save; "
                       "else command -v qemu-ga || timeout 300 dnf install -y qemu-guest-agent; fi || true",
                       "systemctl start qemu-guest-agent || true",
                       f"hostnamectl set-hostname {name} || true",  # Fedora 45 no hace caso a «hostname»
                       f"echo {DONE} > /dev/virtio-ports/{CHANNEL} || true"]}  # aunque no haya Internet
    return "#cloud-config\n" + json.dumps(data, indent=1) + "\n"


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


# Distribución de teclado de X -> la de la consola de FreeBSD, si no se llaman igual.
KEYMAPS = {"latam": "latinamerican", "gb": "uk", "hu": "hu.102", "us+intl": "us.intl.acc"} | {
    k: k for k in re.findall("..", "bebrcachczdedkeeesfifrgrhrilisitjpltnlnoplptrusesisktruaus")}  # de dos en dos


def installerconfig(a: LinuxAnswers) -> str:
    """Respuestas del instalador de FreeBSD: una parte antes de instalar y otra ya dentro del sistema."""
    layout = a.keyboard.partition("+")[0]
    keymap = KEYMAPS.get(a.keyboard) or KEYMAPS.get(layout, "us")
    secret, home = hash_password(a.password), f"/home/{a.user}"
    # Los discos nuevos traen paquetes y los viejos, base.txz. Un «bsddialog» que siempre dice que no evita que
    # el instalador se quede esperando una respuesta. No trae sudo: sin contraseña de root no se podría administrar.
    # Si falla, espera con el motivo en pantalla. El agente no se instala sin red, pero el sistema sí.
    return f"""kldload -n virtio_console || true
error() {{
    echo {FAILED} > /dev/vtcon/{CHANNEL}
    while :; do sleep 60; done
}}
mkdir -p /tmp/boxemu
printf '%s\\n' '#!/bin/sh' 'exit 1' > /tmp/boxemu/bsddialog
chmod +x /tmp/boxemu/bsddialog
export PATH=/tmp/boxemu:$PATH nonInteractive=YES PARTITIONS=DEFAULT
if [ -d /usr/freebsd-packages/repos ]; then
    export BSDINSTALL_PKG_REPOS_DIR=/usr/freebsd-packages/repos/ COMPONENTS=base
else
    export DISTRIBUTIONS="kernel.txz base.txz"
fi
dhclient vtnet0 || true
#!/bin/sh
sysrc hostname={computer_name(a.computer).lower()} ifconfig_DEFAULT=DHCP keymap={keymap}.kbd
ln -sf /usr/share/zoneinfo/{a.timezone} /etc/localtime
echo '{secret}' | pw useradd {a.user} -c {a.user} -m -d {home} -G wheel -s /bin/sh -H 0 || exit 1
echo '{secret}' | pw usermod root -H 0 || exit 1
printf 'me:\\\\\\n\\t:charset=UTF-8:\\\\\\n\\t:lang={a.language}.UTF-8:\\n' > {home}/.login_conf
chown {a.user} {home}/.login_conf
ASSUME_ALWAYS_YES=yes pkg install -y qemu-guest-agent && sysrc qemu_guest_agent_enable=YES
echo {DONE} > /dev/vtcon/{CHANNEL}
"""


def _header(iso) -> tuple[str, str]:
    """(sistema, nombre del volumen) según el descriptor principal de ISO 9660."""
    try:
        with open(iso, "rb") as f:
            f.seek(16 * 2048 + 8)
            data = f.read(64).decode("ascii", "replace")
    except OSError:
        return "", ""
    return data[:32].strip(), data[32:].strip()


def _bsd(iso) -> tuple[str, str, str, str] | None:
    maker, label = _header(iso)
    arches = {"AMD64": "x86_64", "ARM64": "aarch64", "AARCH64": "aarch64"}
    if maker == "FreeBSD":  # 15_2_RELEASE_AMD64_CD
        found = re.match(r"(\d+)_(\d+)_[A-Z0-9_]*?_(AMD64|AARCH64)_", label)
        version = found and f"{found[1]}.{found[2]}"
    else:  # OpenBSD/amd64   8.0 Install CD
        found = re.match(r"OpenBSD/()(\S+)\s+(\d+\.\d+)", label) if maker == "OpenBSD" else None
        version = found and found[3]
    if not found:
        return None
    system = maker.lower()
    return (system, f"{maker} {version}", version, arches.get((found[3] if system == FREEBSD else found[2]).upper(), ""))


def can_install(iso, system: str) -> bool:
    """Si esa ISO, que `release` reconoció, admite respuestas."""
    if system == FREEBSD:
        return bool(shutil.which("xorriso")) and _header(iso)[1].endswith(("_CD", "_DVD"))  # con «bootonly» no hay qué copiar
    return system in INSTALLERS


def release(iso) -> tuple[str, str, str, str] | None:
    """(sistema, nombre, versión, arquitectura) si es un BSD o su instalador admite respuestas; None si no.

    Lo dice el contenido de la ISO: osinfo-db tarda en conocer las versiones nuevas.
    """
    if known := _bsd(iso):
        return known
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
    """Archivos de una instalación en curso: el núcleo y, en Ubuntu, su disco de respuestas (`iso`).

    En FreeBSD, en vez del núcleo, la copia de su disco con las respuestas (`disc`).
    """

    def __init__(self, answers):
        self.iso = Path(answers)
        self.folder = self.iso.with_name(self.iso.name.removesuffix("-respuestas.iso") + "-instalador")
        self.kernel, self.initrd, self.log, self._options, self.disc, self._cloud = (
            self.folder / n for n in ("vmlinuz", "initrd", "estado", "opciones", "disco.iso", "nube"))

    def build(self, answers: LinuxAnswers, iso):
        if self.folder.exists():
            raise RuntimeError(tr("{path} already exists.", path=self.folder))
        if answers.system == FREEBSD:
            self._build_disc(answers, iso)
            return
        if answers.system == CLOUD:
            write_iso(self.iso, "cidata", {"user-data": cloud_data(answers),
                                           "meta-data": f"instance-id: boxemu-{uuid.uuid4()}\n"})
            self.folder.mkdir(mode=0o700)
            self._cloud.touch()
            return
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
            self._options.write_text(installer.options.format(label=_header(iso)[1]))
            if answers.system != UBUNTU:
                added = debian_files(answers) if answers.system == DEBIAN else {
                    "ks.cfg": (0o600, kickstart(answers))}
                with self.initrd.open("ab") as out:  # el núcleo une los discos iniciales que van seguidos
                    out.write(b"\0" * (-out.tell() % 4) + cpio(added))
        except BaseException:
            self.remove()
            raise

    def _build_disc(self, answers, iso):
        self.folder.mkdir(mode=0o700)
        config = self.folder / "respuestas"
        try:
            config.write_text(installerconfig(answers))
            config.chmod(0o600)
            shutil.copyfile(iso, self.disc)
            self.disc.chmod(0o600)
            done = subprocess.run(["xorriso", "-dev", str(self.disc), "-boot_image", "any", "keep", "-map", str(config),
                                   "/etc/installerconfig"], capture_output=True, timeout=300)
            if done.returncode:
                raise RuntimeError(tr("The installer could not be read from the ISO image."))
        except BaseException as exc:
            config.unlink(missing_ok=True)
            self.remove()
            if isinstance(exc, OSError):  # lo más probable: no cabe la copia
                raise RuntimeError(tr("Could not read {path}: {error}", path=iso, error=exc.strerror)) from None
            raise
        config.unlink()

    @property
    def cloud(self) -> bool:
        """Imagen de nube que todavía no avisa de que creó el usuario."""
        return self._cloud.is_file()

    @property
    def ready(self) -> bool:
        """Falta instalar, y para eso se arranca con otra cosa que el disco de la máquina."""
        return self.disc.is_file() or self.kernel.is_file() and self.initrd.is_file()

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
        for path in (self.kernel, self.initrd, self.log, self._options, self.disc, self._cloud):
            path.unlink(missing_ok=True)
        try:
            self.folder.rmdir()
        except OSError:
            pass  # no existe, o tiene algo que no es nuestro
