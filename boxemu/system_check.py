"""Verificación del equipo: qué hay, qué falta y cómo resolverlo en cada sistema.

No importa Qt ni libvirt al cargarse, porque pueden ser justo lo que falta. Todo lo
que depende del sistema operativo (paquetes, rutas, permisos) vive en este módulo.
Nunca ejecuta órdenes de administrador: solo las muestra.
"""
from __future__ import annotations

import importlib.util
import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from . import launcher, versions
from .i18n import tr

OK, MISSING, WARNING, NOT_APPLICABLE = "ok", "missing", "warning", "na"
STATUS_TEXT = {OK: tr("Available"), MISSING: tr("Missing"), WARNING: tr("Review"), NOT_APPLICABLE: tr("Not applicable")}

DEBIAN, FEDORA, ARCH, SUSE, LINUX, MACOS, WINDOWS, FREEBSD = (
    "debian", "fedora", "arch", "suse", "linux", "macos", "windows", "freebsd")
INSTALL = {DEBIAN: "sudo apt install", FEDORA: "sudo dnf install", ARCH: "sudo pacman -S --needed",
           SUSE: "sudo zypper install"}
_PY = f"python{sys.version_info[0]}{sys.version_info[1]}"  # openSUSE lo lleva en el nombre
PACKAGES = {
    "libvirt-python": {DEBIAN: "python3-libvirt", FEDORA: "python3-libvirt",
                       ARCH: "libvirt-python", SUSE: f"{_PY}-libvirt-python"},
    "qemu": {DEBIAN: "qemu-system-x86", FEDORA: "qemu-kvm", ARCH: "qemu-desktop",
             SUSE: "qemu-x86"},
    "libvirt": {DEBIAN: "libvirt-daemon-system libvirt-clients",
                FEDORA: "libvirt-daemon-kvm libvirt-daemon-config-network",
                ARCH: "libvirt dnsmasq", SUSE: "libvirt-daemon-qemu libvirt-client"},
    "spice": {DEBIAN: "qemu-system-modules-spice",
              FEDORA: "qemu-ui-spice-core qemu-char-spice qemu-audio-spice",
              ARCH: "qemu-ui-spice-core qemu-chardev-spice qemu-audio-spice",
              SUSE: "qemu-spice"},
    "spice-gtk": {DEBIAN: "python3-gi gir1.2-spiceclientgtk-3.0",
                  FEDORA: "python3-gobject spice-gtk3 gobject-introspection", ARCH: "python-gobject spice-gtk",
                  SUSE: f"{_PY}-gobject typelib-1_0-SpiceClientGtk-3_0"},
    "virt-viewer": dict.fromkeys(INSTALL, "virt-viewer"),
    "uefi": {DEBIAN: "ovmf", FEDORA: "edk2-ovmf", ARCH: "edk2-ovmf", SUSE: "qemu-ovmf-x86_64"},
    "tpm": {DEBIAN: "swtpm swtpm-tools", FEDORA: "swtpm swtpm-tools", ARCH: "swtpm",
            SUSE: "swtpm"},
    "virtiofs": {DEBIAN: "virtiofsd uidmap", FEDORA: "virtiofsd shadow-utils",
                 ARCH: "virtiofsd shadow", SUSE: "virtiofsd shadow"},
    "qemu-img": {DEBIAN: "qemu-utils", FEDORA: "qemu-img", ARCH: "qemu-img", SUSE: "qemu-img"},
    "docker": {DEBIAN: "docker.io", FEDORA: "moby-engine", ARCH: "docker", SUSE: "docker"},
    "podman": dict.fromkeys(INSTALL, "podman"),
    "incus": dict.fromkeys(INSTALL, "incus"),
    "osinfo": {DEBIAN: "python3-gi gir1.2-libosinfo-1.0 osinfo-db",
               FEDORA: "python3-gobject libosinfo osinfo-db",
               ARCH: "python-gobject libosinfo osinfo-db",
               SUSE: f"{_PY}-gobject typelib-1_0-Libosinfo-1_0 osinfo-db"},
    "xorriso": {DEBIAN: "xorriso", FEDORA: "xorriso", ARCH: "libisoburn", SUSE: "xorriso"},
    # En Debian y Ubuntu, el firmware de RISC-V no trae lo que libvirt necesita.
    "arches": {DEBIAN: "qemu-system-arm qemu-efi-aarch64",
               FEDORA: "qemu-system-aarch64 edk2-aarch64 qemu-system-riscv edk2-riscv64",
               ARCH: "qemu-system-aarch64 edk2-aarch64 qemu-system-riscv edk2-riscv64",
               SUSE: "qemu-arm qemu-uefi-aarch64 qemu-extra qemu-uefi-riscv64"},
}
RELOGIN = tr("Log out and back in for the group to take effect.")


@dataclass(frozen=True)
class System:
    family: str
    name: str

    @property
    def linux(self) -> bool:
        return self.family in (*INSTALL, LINUX)

    @property
    def note(self) -> str:
        """Hasta dónde llega BoxEmu en este sistema."""
        return {
            DEBIAN: "",
            MACOS: tr("BoxEmu has not been tested on macOS yet. QEMU would use HVF acceleration; the built-in window, "
                      "shared folders and libvirt networks are not available."),
            WINDOWS: tr("On Windows, BoxEmu manages Proxmox VE servers, containers and VirtualBox. QEMU machines on this "
                        "computer and SPICE displays are not available yet."),
            FREEBSD: tr("BoxEmu has not been tested on FreeBSD yet. With bhyve it could only manage machines that "
                        "already exist."),
        }.get(self.family, tr("BoxEmu has mostly been tested on Ubuntu. On this system package names may vary with the "
                              "version."))


@dataclass(frozen=True)
class Check:
    key: str
    name: str
    required: bool
    purpose: str
    impact: str  # qué sucede si falta
    status: str
    detail: str = ""
    fix: str = ""
    command: bool = False  # fix es una orden que se puede copiar
    packages: str = ""
    limit: str = ""  # funciona, pero con una versión más reciente haría más


def parse_os_release(text: str) -> dict[str, str]:
    pairs = (line.split("=", 1) for line in text.splitlines() if "=" in line)
    return {k.strip(): v.strip().strip("\"'") for k, v in pairs}


def detect_system(kernel: str | None = None, os_release: str | None = None) -> System:
    kernel = kernel or platform.system()
    if kernel == "Darwin":
        return System(MACOS, "macOS")
    if kernel == "Windows":
        return System(WINDOWS, "Windows")
    if kernel == "FreeBSD":
        return System(FREEBSD, "FreeBSD")
    if os_release is None:
        path = next((p for p in (Path("/etc/os-release"), Path("/usr/lib/os-release"))
                     if p.is_file()), None)
        os_release = path.read_text() if path else ""
    info = parse_os_release(os_release)
    ids = [info.get("ID", ""), *info.get("ID_LIKE", "").split()]
    aliases = {"debian": DEBIAN, "ubuntu": DEBIAN, "fedora": FEDORA, "rhel": FEDORA, "arch": ARCH,
               "suse": SUSE, "opensuse": SUSE}
    family = next((aliases[i] for i in ids if i in aliases), None)
    if family is None and ids[0].startswith("opensuse"):
        family = SUSE
    return System(family or LINUX, info.get("PRETTY_NAME", "Linux"))


class Probe:
    """Lo que se consulta del equipo; las pruebas lo sustituyen por uno simulado."""

    def which(self, *names) -> str:
        return next((p for n in names if (p := shutil.which(n))), "")

    def exists(self, *paths) -> str:
        return next((p for p in paths if Path(p).exists()), "")

    def read(self, path) -> str:
        try:
            return Path(path).read_text(errors="replace")
        except OSError:
            return ""

    def writable(self, path) -> bool:
        return os.access(path, os.R_OK | os.W_OK)

    def pipe(self, path) -> bool:
        from . import windows
        return windows.pipe_exists(path)

    def user_id(self) -> int:
        return os.getuid() if hasattr(os, "getuid") else 0

    def machine(self) -> str:
        return {"AMD64": "x86_64", "arm64": "aarch64"}.get(platform.machine(), platform.machine())

    def group_state(self, group) -> str:
        """active | pending (asignado, falta volver a entrar) | none"""
        import grp
        import pwd
        try:
            entry = grp.getgrnam(group)
        except KeyError:
            return "none"
        if entry.gr_gid in (*os.getgroups(), os.getgid()):
            return "active"
        return "pending" if pwd.getpwuid(os.getuid()).pw_name in entry.gr_mem else "none"

    def has_module(self, name) -> bool:
        return importlib.util.find_spec(name) is not None

    def osinfo(self) -> bool:
        try:
            import gi
            gi.require_version("Libosinfo", "1.0")
        except (ImportError, ValueError):
            return False
        return bool(self.exists("/usr/share/osinfo/os", "/usr/local/share/osinfo/os"))

    def spice_gtk(self) -> bool:
        try:
            import gi
            gi.require_version("Gtk", "3.0")
            gi.require_version("SpiceClientGtk", "3.0")
            gi.require_version("cairo", "1.0")  # GTK la necesita y Fedora la trae en otro paquete
        except (ImportError, ValueError):
            return False
        return True

    def libvirt_session(self) -> tuple[int, str]:
        """(versión de libvirt, capacidades de QEMU) de la conexión de usuario."""
        import libvirt
        libvirt.registerErrorHandler(lambda *_: None, None)
        conn = libvirt.open("qemu:///session")
        try:
            return conn.getLibVersion(), conn.getDomainCapabilities()
        finally:
            conn.close()

    def usable_arches(self) -> set[str]:
        """Arquitecturas con emulador y firmware."""
        from .backend import SESSION, Host
        return {arch for arch, _ in Host(SESSION).guests()}

    def virtiofsd_version(self) -> tuple[int, int]:
        return versions.virtiofsd()

    def qemu_version(self, binary) -> str:
        try:
            out = subprocess.run([binary, "--version"], capture_output=True, text=True,
                                 timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return ""
        match = re.search(r"version (\S+)", out)
        return match[1] if match else ""

    def free_disk_gib(self) -> float:
        return shutil.disk_usage(Path.home()).free / 2**30

    def total_ram_gib(self) -> float:
        try:
            return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30
        except (ValueError, OSError, AttributeError):
            return 0


def own_viewer_available() -> bool:
    """¿Están los enlaces de spice-gtk para la ventana propia?"""
    return Probe().spice_gtk()


@cache
def picture_node() -> str:
    """Gráfica cuya imagen saben mostrar las ventanas sin copiarla; vacío si ninguna. En otro proceso: un controlador
    con problemas podría cerrar el programa."""
    try:
        return subprocess.run(launcher.command("ui.gl_surface"), cwd=launcher.ROOT, capture_output=True, text=True,
                              timeout=20).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _package_fix(system, key) -> dict:
    packages = PACKAGES[key].get(system.family, "")
    if packages:
        return {"fix": f"{INSTALL[system.family]} {packages}", "command": True, "packages": packages}
    return {"fix": tr("Install it with your system's package manager.")}


def run_checks(system: System | None = None, probe: Probe | None = None) -> list[Check]:
    system, probe = system or detect_system(), probe or Probe()
    out: list[Check] = []

    def add(key, name, required, purpose, impact, found, detail="", *, status=None, limit="", **fix):
        if status is None:
            status = OK if found else MISSING
        if status == OK:
            fix = {}
        elif not fix:
            fix = _package_fix(system, key)
        out.append(Check(key, name, required, purpose, impact, status, detail, limit=limit if status == OK else "", **fix))

    if not system.linux:
        return _other_systems(system, probe)

    arch = probe.machine()
    # --- Virtualización ---
    flags = probe.read("/proc/cpuinfo")
    kvm = probe.exists("/dev/kvm")
    vendor_ok = arch != "x86_64" or re.search(r"\b(vmx|svm)\b", flags)
    add("cpu", tr("Processor virtualization"), False, tr("Lets machines use the processor directly, at near-native "
                                                         "speed."), tr("Machines run by emulation, much slower."),
                                                         bool(vendor_ok or kvm),
                                                         fix=tr("Enable it in the computer's BIOS/UEFI: it is usually called "
            "Intel VT-x, AMD-V "
            "or SVM. Inside another virtual machine, enable nested virtualization."))
    purpose = tr("Gives access to KVM, the Linux accelerator.")
    impact = tr("Machines run by emulation, much slower.")
    if not kvm:
        module = "" if arch != "x86_64" else ("kvm_amd" if "svm" in flags.split() else "kvm_intel")
        add("kvm", tr("Access to /dev/kvm"), False, purpose, impact, False, tr("The device does not exist"),
            **({"fix": f"sudo modprobe {module}", "command": True} if module and vendor_ok else
               {"fix": tr("Enable the processor's virtualization first.")}))
    elif probe.writable("/dev/kvm"):
        add("kvm", tr("Access to /dev/kvm"), False, purpose, impact, True)
    else:
        pending = probe.group_state("kvm") == "pending"
        add("kvm", tr("Access to /dev/kvm"), False, purpose, impact, False, tr("No permission"),
            **({"fix": RELOGIN} if pending else
               {"fix": "sudo usermod -aG kvm $USER", "command": True}))

    # --- Base ---
    binary = probe.which(f"qemu-system-{arch}") or probe.exists("/usr/libexec/qemu-kvm")
    add("qemu", "QEMU", True, tr("It is the program that runs the virtual machines."),
        tr("Machines cannot be created or started on this computer; others can be managed over SSH."),
        bool(binary), probe.qemu_version(binary) if binary else "")
    module = probe.has_module("libvirt")
    add("libvirt-python", "python-libvirt", True, tr("Connects BoxEmu with libvirt."),
        tr("BoxEmu cannot open."), module)
    version, capabilities, error = 0, "", ""
    if module:
        try:
            version, capabilities = probe.libvirt_session()
        except Exception as exc:  # el motivo exacto se muestra al usuario
            error = str(exc)
    text = ".".join(str(version // d % 1000) for d in (10**6, 1000, 1)) if version else ""
    add("libvirt", tr("libvirt (user connection)"), True, tr("Manages your machines without needing administrator "
                                                             "permissions."), tr("The “QEMU/KVM — user” section "
                                                                                 "appears disconnected."),
        bool(version), text or error or tr("Could not be checked"))
    if capabilities:
        spice = re.search(r"<graphics.*?<value>spice</value>.*?</graphics>", capabilities, re.S)
        add("spice", tr("SPICE in QEMU"), True,
            tr("Shows the display and carries sound, the clipboard and USB devices."),
            tr("Machines created with BoxEmu do not start."), bool(spice))
    sockets = [p for p in ("/run/libvirt/libvirt-sock", "/run/libvirt/virtqemud-sock")
               if probe.exists(p)]
    purpose = tr("Lets you use the computer's shared machines and their virtual networks.")
    impact = tr("The “QEMU/KVM — system” section appears disconnected; the user one keeps working.")
    if any(probe.writable(p) for p in sockets):
        add("libvirt-system", tr("libvirt (system connection)"), False, purpose, impact, True)
    elif sockets:
        pending = probe.group_state("libvirt") == "pending"
        add("libvirt-system", tr("libvirt (system connection)"), False, purpose, impact, False,
            tr("No permission"), **({"fix": RELOGIN} if pending else
                              {"fix": "sudo usermod -aG libvirt $USER", "command": True}))
    else:
        add("libvirt-system", tr("libvirt (system connection)"), False, purpose, impact, False,
            tr("The service is not active"),
            **(_package_fix(system, "libvirt") if not version else
               {"fix": "sudo systemctl enable --now libvirtd", "command": True}))

    # --- Funciones opcionales ---
    own = probe.spice_gtk()
    add("spice-gtk", "spice-gtk", False, tr("Draws the machine's own window, with its menus and the host key."),
        tr("virt-viewer is used, with fewer features."), own)
    viewer = probe.which("virt-viewer")
    add("virt-viewer", "virt-viewer", False, tr("Shows VNC machines and machines on remote servers."),
        tr("Those machines cannot be viewed on screen.") if own else
        tr("spice-gtk is missing too: no machine could be viewed."), bool(viewer))
    add("uefi", tr("UEFI firmware (OVMF)"), False, tr("Boots modern systems and Secure Boot."),
        tr("UEFI and Windows 11 machines cannot be created."),
        bool(probe.exists("/usr/share/OVMF", "/usr/share/edk2/ovmf", "/usr/share/edk2/x64",
                          "/usr/share/edk2-ovmf", "/usr/share/qemu/ovmf-x86_64.bin",
                          "/usr/share/AAVMF")),
        limit=versions.uefi_limit(versions.of_libvirt(version), True) if version else "")
    add("tpm", tr("Virtual TPM (swtpm)"), False, tr("Emulates the TPM 2.0 chip that Windows 11 requires."),
        tr("Windows 11 cannot be installed."),
        bool(probe.which("swtpm") and probe.which("swtpm_setup")))
    daemon = probe.exists("/usr/libexec/virtiofsd", "/usr/lib/virtiofsd", "/usr/lib/qemu/virtiofsd")
    old = 0 < version < 10_000_000
    add("virtiofs", tr("Shared folders (virtiofsd)"), False, tr("Shares the computer's folders with the machines."),
        tr("Shared folders cannot be connected."),
        bool(daemon and probe.which("newuidmap")),
        tr("libvirt {version} is older than 10.0", version=text) if daemon and old else "",
        limit=versions.shares_limit(versions.of_libvirt(version), probe.virtiofsd_version()) if version else "",
        status=WARNING if daemon and old else None,
        **({"fix": tr("Update to libvirt 10.0 or later to use them without being an administrator.")}
           if daemon and old else {}))
    add("qemu-img", tr("Import machines (qemu-img)"), False, tr("Converts VirtualBox and VMware disks."),
        tr("Machines cannot be imported."), bool(probe.which("qemu-img")))
    add("osinfo", tr("Recognize systems (osinfo-db)"), False, tr("Identifies ISO images and suggests memory, "
                                                                 "processors and disk."),
                                                                 tr("The system is only guessed from the file name."),
                                                                 probe.osinfo())
    add("xorriso", tr("Unattended installation (xorriso)"), False, tr("Installs Windows 11, Ubuntu, Debian, Fedora and FreeBSD "
                                                                      "without you answering their screens."), tr("The installer has to be "
                                                                                      "answered by hand."),
        bool(probe.which("xorriso", "genisoimage", "mkisofs")))
    others = [a for a in ("x86_64", "aarch64", "riscv64") if a != arch]
    if system.family == DEBIAN:
        others = [a for a in others if a != "riscv64"]
    usable = probe.usable_arches() if version else set()
    add("arches", tr("Other architectures"), False, tr("Emulates ARM and RISC-V computers.") if "riscv64" in others
        else tr("Emulates ARM computers."), tr("Only machines with this computer's architecture are offered."),
        usable.issuperset(others), ", ".join(a for a in others if a in usable))

    # --- Contenedores ---
    purpose, impact = tr("View and control {} containers."), tr("{} containers do not appear.")
    if not probe.which("docker"):
        fix = {}
    elif not probe.exists("/var/run/docker.sock"):
        fix = {"fix": "sudo systemctl enable --now docker", "command": True}
    elif probe.group_state("docker") == "pending":
        fix = {"fix": RELOGIN}
    else:  # ese grupo equivale a ser administrador: hay que decirlo antes de copiar la orden
        fix = {"fix": tr("Add your user to the “docker” group with “sudo usermod -aG docker $USER”. That group gives "
                         "full control of the computer.")}
    add("docker", "Docker", False, purpose.format("Docker"), impact.format("Docker"),
        probe.writable("/var/run/docker.sock"), **fix)
    socket = f"/run/user/{probe.user_id()}/podman/podman.sock"
    add("podman", "Podman", False, purpose.format("Podman"), impact.format("Podman"),
        probe.writable(socket), "" if not probe.which("podman") or probe.writable(socket)
        else tr("The service is not active"), **({"fix": "systemctl --user enable --now podman.socket",
                                               "command": True} if probe.which("podman") else {}))
    if not probe.which("incus"):
        fix = {}
    elif not probe.exists("/var/lib/incus/unix.socket"):
        fix = {"fix": "sudo systemctl enable --now incus.socket", "command": True}
    elif probe.group_state("incus-admin") == "pending":
        fix = {"fix": RELOGIN}
    else:
        fix = {"fix": tr("Add your user to the “incus-admin” group with “sudo usermod -aG incus-admin $USER”. That group gives "
                         "full control of the computer.")}
    add("incus", "Incus", False, purpose.format("LXC"), impact.format("LXC"),
        probe.writable("/var/lib/incus/unix.socket") or probe.writable("/var/lib/incus/unix.socket.user"), **fix)

    # --- Recursos ---
    disk, ram = probe.free_disk_gib(), probe.total_ram_gib()
    add("disk", tr("Free space"), False, tr("Stores the machines' disks in your home folder."),
        tr("A machine may stop or be damaged if the disk fills up."), True, f"{disk:.0f} GB",
        status=OK if disk >= 20 else WARNING, fix=tr("Free up space or use another pool when creating the machine."))
    add("ram", tr("Memory"), False, tr("It is shared between the computer and the running machines."),
        tr("The computer becomes slow with machines running."), True, f"{ram:.0f} GB",
        status=OK if ram >= 7.5 else WARNING, fix=tr("Assign less memory to each machine."))
    return out


def _other_systems(system: System, probe: Probe) -> list[Check]:
    """macOS, Windows y FreeBSD: qué hay y qué no se puede tener todavía."""
    if system.family == WINDOWS:
        return _windows(probe)
    local = system.family == MACOS
    arch = probe.machine()

    def row(key, name, required, purpose, impact, found, fix, command=False, applicable=True):
        status = NOT_APPLICABLE if not applicable else OK if found else MISSING
        return Check(key, name, required, purpose, impact, status, "", "" if status == OK else fix,
                     command and status == MISSING)
    return [
        row("libvirt-python", "python-libvirt", True, tr("Connects BoxEmu with libvirt."),
            tr("BoxEmu cannot open."), probe.has_module("libvirt"),
            "pip install libvirt-python" if local else tr("There is no tested version for this system."),
            local),
        row("libvirt", "libvirt", True, tr("Manages the machines."), tr("Machines cannot be used."),
            bool(probe.which("libvirtd", "virtqemud", "virsh")),
            "brew install libvirt" if local else
            "sudo pkg install libvirt", True),
        row("qemu", "QEMU", system.family != FREEBSD, tr("Runs the virtual machines."),
            tr("Machines cannot be started on this computer."), bool(probe.which(f"qemu-system-{arch}")),
            "brew install qemu" if local else "sudo pkg install qemu", True),
        row("spice-gtk", "spice-gtk", False, tr("Draws the machine's own window."),
            tr("The machines' display cannot be viewed."), False,
            tr("Pending: BoxEmu will have its own viewer for this system."), applicable=False),
        row("virtiofs", tr("Shared folders"), False, tr("Shares the computer's folders."),
            tr("Shared folders cannot be connected."), False,
            tr("virtiofsd only exists for Linux."), applicable=False),
    ]


def _windows(probe: Probe) -> list[Check]:
    from .containers import DOCKER, PODMAN, socket_path
    from .external import VBOX_PROGRAM

    def row(name, purpose, impact, found):
        return Check(name.lower(), name, False, purpose, impact, OK if found else MISSING, "",
                     "" if found else tr("Install {program} and open it.", program=name))
    purpose, impact = tr("View and control {} containers."), tr("{} containers do not appear.")
    return [*(row(name, purpose.format(name), impact.format(name), bool(probe.pipe(socket_path(uri))))
              for name, uri in (("Docker", DOCKER), ("Podman", PODMAN))),
            row("VirtualBox", tr("View and control {} machines.").format("VirtualBox"), tr("{} machines do not appear.").format("VirtualBox"),
                bool(probe.which(VBOX_PROGRAM)))]


def install_all(system: System, checks: list[Check]) -> str:
    """Una sola orden con todos los paquetes que faltan."""
    packages: dict[str, None] = {}
    for check in checks:
        if check.status == MISSING:
            packages.update(dict.fromkeys(check.packages.split()))
    return f"{INSTALL[system.family]} {' '.join(packages)}" if packages else ""


def missing_required(checks: list[Check]) -> list[Check]:
    return [c for c in checks if c.required and c.status == MISSING]


def as_text(system: System, checks: list[Check]) -> str:
    """Informe para la terminal; sirve cuando ni siquiera está PySide6."""
    lines = [tr("Computer check: {name}", name=system.name)]
    if system.note:
        lines.append(system.note)
    for c in checks:
        kind = tr("required") if c.required else tr("optional")
        lines.append(f"\n[{STATUS_TEXT[c.status]}] {c.name} ({kind}) {c.detail}".rstrip())
        if c.status != OK:
            lines += [tr("  What it is for: {purpose}", purpose=c.purpose), tr("  Without it: {impact}",
                                                                               impact=c.impact),
                      tr("  How to fix it: {fix}", fix=c.fix)]
    return "\n".join(lines)
