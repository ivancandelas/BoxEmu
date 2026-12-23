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
from pathlib import Path

OK, MISSING, WARNING, NOT_APPLICABLE = "ok", "missing", "warning", "na"
STATUS_TEXT = {OK: "Disponible", MISSING: "Falta", WARNING: "Revisar", NOT_APPLICABLE: "No aplica"}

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
                  FEDORA: "python3-gobject spice-gtk3", ARCH: "python-gobject spice-gtk",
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
RELOGIN = "Cierra la sesión y vuelve a entrar para que el grupo tenga efecto."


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
            MACOS: "BoxEmu todavía no se ha probado en macOS. QEMU usaría la aceleración HVF; "
                   "la ventana propia, las carpetas compartidas y las redes de libvirt no están "
                   "disponibles.",
            WINDOWS: "BoxEmu todavía no funciona en Windows: libvirt no gestiona QEMU en este "
                     "sistema. Está en los planes; mientras tanto, usa un equipo con Linux.",
            FREEBSD: "BoxEmu todavía no se ha probado en FreeBSD. Con bhyve solo podría "
                     "administrar máquinas que ya existan.",
        }.get(self.family, "BoxEmu se ha probado sobre todo en Ubuntu. En este sistema los nombres "
                           "de paquetes pueden variar según la versión.")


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

    def user_id(self) -> int:
        return os.getuid()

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


def _package_fix(system, key) -> dict:
    packages = PACKAGES[key].get(system.family, "")
    if packages:
        return {"fix": f"{INSTALL[system.family]} {packages}", "command": True, "packages": packages}
    return {"fix": "Instálalo con el gestor de paquetes de tu sistema."}


def run_checks(system: System | None = None, probe: Probe | None = None) -> list[Check]:
    system, probe = system or detect_system(), probe or Probe()
    out: list[Check] = []

    def add(key, name, required, purpose, impact, found, detail="", *, status=None, **fix):
        if status is None:
            status = OK if found else MISSING
        if status == OK:
            fix = {}
        elif not fix:
            fix = _package_fix(system, key)
        out.append(Check(key, name, required, purpose, impact, status, detail, **fix))

    if not system.linux:
        return _other_systems(system, probe)

    arch = probe.machine()
    # --- Virtualización ---
    flags = probe.read("/proc/cpuinfo")
    kvm = probe.exists("/dev/kvm")
    vendor_ok = arch != "x86_64" or re.search(r"\b(vmx|svm)\b", flags)
    add("cpu", "Virtualización del procesador", False, "Permite que las máquinas usen el procesador "
        "directamente, a velocidad casi nativa.", "Las máquinas funcionan por emulación, mucho más "
        "lentas.", bool(vendor_ok or kvm), fix="Actívala en la BIOS/UEFI del equipo: suele llamarse "
        "Intel VT-x, AMD-V o SVM. Dentro de otra máquina virtual, activa la virtualización anidada.")
    purpose = "Da acceso a KVM, el acelerador de Linux."
    impact = "Las máquinas funcionan por emulación, mucho más lentas."
    if not kvm:
        module = "" if arch != "x86_64" else ("kvm_amd" if "svm" in flags.split() else "kvm_intel")
        add("kvm", "Acceso a /dev/kvm", False, purpose, impact, False, "El dispositivo no existe",
            **({"fix": f"sudo modprobe {module}", "command": True} if module and vendor_ok else
               {"fix": "Primero activa la virtualización del procesador."}))
    elif probe.writable("/dev/kvm"):
        add("kvm", "Acceso a /dev/kvm", False, purpose, impact, True)
    else:
        pending = probe.group_state("kvm") == "pending"
        add("kvm", "Acceso a /dev/kvm", False, purpose, impact, False, "Sin permiso",
            **({"fix": RELOGIN} if pending else
               {"fix": "sudo usermod -aG kvm $USER", "command": True}))

    # --- Base ---
    binary = probe.which(f"qemu-system-{arch}") or probe.exists("/usr/libexec/qemu-kvm")
    add("qemu", "QEMU", True, "Es el programa que ejecuta las máquinas virtuales.",
        "No se pueden crear ni iniciar máquinas en este equipo; sí administrar otros por SSH.",
        bool(binary), probe.qemu_version(binary) if binary else "")
    module = probe.has_module("libvirt")
    add("libvirt-python", "python-libvirt", True, "Comunica BoxEmu con libvirt.",
        "BoxEmu no puede abrirse.", module)
    version, capabilities, error = 0, "", ""
    if module:
        try:
            version, capabilities = probe.libvirt_session()
        except Exception as exc:  # el motivo exacto se muestra al usuario
            error = str(exc)
    text = ".".join(str(version // d % 1000) for d in (10**6, 1000, 1)) if version else ""
    add("libvirt", "libvirt (conexión de usuario)", True, "Administra tus máquinas sin necesitar "
        "permisos de administrador.", "La sección «QEMU/KVM — usuario» aparece sin conexión.",
        bool(version), text or error or "No se pudo comprobar")
    if capabilities:
        spice = re.search(r"<graphics.*?<value>spice</value>.*?</graphics>", capabilities, re.S)
        add("spice", "SPICE en QEMU", True, "Muestra la pantalla y lleva el sonido, el portapapeles "
            "y los dispositivos USB.", "Las máquinas creadas con BoxEmu no arrancan.", bool(spice))
    sockets = [p for p in ("/run/libvirt/libvirt-sock", "/run/libvirt/virtqemud-sock")
               if probe.exists(p)]
    purpose = "Permite usar las máquinas compartidas del equipo y sus redes virtuales."
    impact = "La sección «QEMU/KVM — sistema» aparece sin conexión; la de usuario sigue funcionando."
    if any(probe.writable(p) for p in sockets):
        add("libvirt-system", "libvirt (conexión del sistema)", False, purpose, impact, True)
    elif sockets:
        pending = probe.group_state("libvirt") == "pending"
        add("libvirt-system", "libvirt (conexión del sistema)", False, purpose, impact, False,
            "Sin permiso", **({"fix": RELOGIN} if pending else
                              {"fix": "sudo usermod -aG libvirt $USER", "command": True}))
    else:
        add("libvirt-system", "libvirt (conexión del sistema)", False, purpose, impact, False,
            "El servicio no está activo",
            **(_package_fix(system, "libvirt") if not version else
               {"fix": "sudo systemctl enable --now libvirtd", "command": True}))

    # --- Funciones opcionales ---
    own = probe.spice_gtk()
    add("spice-gtk", "spice-gtk", False, "Dibuja la ventana propia de la máquina, con sus menús y la "
        "tecla anfitrión.", "Se usa virt-viewer, con menos funciones.", own)
    viewer = probe.which("virt-viewer")
    add("virt-viewer", "virt-viewer", False, "Muestra máquinas VNC y de servidores remotos.",
        "Esas máquinas no se pueden ver en pantalla." if own else
        "Tampoco está spice-gtk: no se podría ver ninguna máquina.", bool(viewer))
    add("uefi", "Firmware UEFI (OVMF)", False, "Arranca sistemas modernos y Secure Boot.",
        "No se pueden crear máquinas UEFI ni Windows 11.",
        bool(probe.exists("/usr/share/OVMF", "/usr/share/edk2/ovmf", "/usr/share/edk2/x64",
                          "/usr/share/edk2-ovmf", "/usr/share/qemu/ovmf-x86_64.bin",
                          "/usr/share/AAVMF")))
    add("tpm", "TPM virtual (swtpm)", False, "Emula el chip TPM 2.0 que exige Windows 11.",
        "Windows 11 no se puede instalar.",
        bool(probe.which("swtpm") and probe.which("swtpm_setup")))
    daemon = probe.exists("/usr/libexec/virtiofsd", "/usr/lib/virtiofsd", "/usr/lib/qemu/virtiofsd")
    old = 0 < version < 10_000_000
    add("virtiofs", "Carpetas compartidas (virtiofsd)", False, "Comparte carpetas del equipo con las "
        "máquinas.", "No se pueden conectar carpetas compartidas.",
        bool(daemon and probe.which("newuidmap")),
        f"libvirt {text} es anterior a la 10.0" if daemon and old else "",
        status=WARNING if daemon and old else None,
        **({"fix": "Actualiza a libvirt 10.0 o posterior para usarlas sin ser administrador."}
           if daemon and old else {}))
    add("qemu-img", "Importar máquinas (qemu-img)", False, "Convierte los discos de VirtualBox y VMware.",
        "No se pueden importar máquinas.", bool(probe.which("qemu-img")))
    add("osinfo", "Reconocer sistemas (osinfo-db)", False, "Identifica las ISO y sugiere memoria, "
        "procesadores y disco.", "El sistema se deduce solo del nombre del archivo.", probe.osinfo())
    add("xorriso", "Instalación desatendida (xorriso)", False, "Instala Windows 11 sin que respondas las "
        "pantallas.", "Hay que responder el instalador a mano.",
        bool(probe.which("xorriso", "genisoimage", "mkisofs")))
    others = [a for a in ("x86_64", "aarch64", "riscv64") if a != arch]
    if system.family == DEBIAN:
        others = [a for a in others if a != "riscv64"]
    usable = probe.usable_arches() if version else set()
    add("arches", "Otras arquitecturas", False, "Emula equipos ARM y RISC-V." if "riscv64" in others
        else "Emula equipos ARM.", "Solo se ofrecen máquinas de la arquitectura de este equipo.",
        usable.issuperset(others), ", ".join(a for a in others if a in usable))

    # --- Contenedores ---
    purpose, impact = "Ver y controlar los contenedores de {}.", "No aparecen los contenedores de {}."
    if not probe.which("docker"):
        fix = {}
    elif not probe.exists("/var/run/docker.sock"):
        fix = {"fix": "sudo systemctl enable --now docker", "command": True}
    elif probe.group_state("docker") == "pending":
        fix = {"fix": RELOGIN}
    else:  # ese grupo equivale a ser administrador: hay que decirlo antes de copiar la orden
        fix = {"fix": "Añade tu usuario al grupo «docker» con «sudo usermod -aG docker $USER». Ese grupo "
                      "da control total del equipo."}
    add("docker", "Docker", False, purpose.format("Docker"), impact.format("Docker"),
        probe.writable("/var/run/docker.sock"), **fix)
    socket = f"/run/user/{probe.user_id()}/podman/podman.sock"
    add("podman", "Podman", False, purpose.format("Podman"), impact.format("Podman"),
        probe.writable(socket), "" if not probe.which("podman") or probe.writable(socket)
        else "El servicio no está activo", **({"fix": "systemctl --user enable --now podman.socket",
                                               "command": True} if probe.which("podman") else {}))

    # --- Recursos ---
    disk, ram = probe.free_disk_gib(), probe.total_ram_gib()
    add("disk", "Espacio libre", False, "Guarda los discos de las máquinas en tu carpeta personal.",
        "Una máquina puede detenerse o dañarse si el disco se llena.", True, f"{disk:.0f} GB",
        status=OK if disk >= 20 else WARNING, fix="Libera espacio o usa otro pool al crear la máquina.")
    add("ram", "Memoria", False, "Se reparte entre el equipo y las máquinas encendidas.",
        "El equipo se vuelve lento con máquinas encendidas.", True, f"{ram:.0f} GB",
        status=OK if ram >= 7.5 else WARNING, fix="Asigna menos memoria a cada máquina.")
    return out


def _other_systems(system: System, probe: Probe) -> list[Check]:
    """macOS, Windows y FreeBSD: qué hay y qué no se puede tener todavía."""
    local = system.family == MACOS
    arch = probe.machine()

    def row(key, name, required, purpose, impact, found, fix, command=False, applicable=True):
        status = NOT_APPLICABLE if not applicable else OK if found else MISSING
        return Check(key, name, required, purpose, impact, status, "", "" if status == OK else fix,
                     command and status == MISSING)
    return [
        row("libvirt-python", "python-libvirt", True, "Comunica BoxEmu con libvirt.",
            "BoxEmu no puede abrirse.", probe.has_module("libvirt"),
            "pip install libvirt-python" if local else "No hay una versión probada para este sistema.",
            local, system.family != WINDOWS),
        row("libvirt", "libvirt", True, "Administra las máquinas.", "No se pueden usar máquinas.",
            bool(probe.which("libvirtd", "virtqemud", "virsh")),
            "brew install libvirt" if local else
            "sudo pkg install libvirt" if system.family == FREEBSD else
            "No gestiona QEMU en Windows.", True, system.family != WINDOWS),
        row("qemu", "QEMU", system.family != FREEBSD, "Ejecuta las máquinas virtuales.",
            "No se pueden iniciar máquinas en este equipo.", bool(probe.which(f"qemu-system-{arch}")),
            "brew install qemu" if local else "sudo pkg install qemu" if system.family == FREEBSD
            else "BoxEmu aún no puede usar QEMU en Windows.", True, system.family != WINDOWS),
        row("spice-gtk", "spice-gtk", False, "Dibuja la ventana propia de la máquina.",
            "No se puede ver la pantalla de las máquinas.", False,
            "Pendiente: BoxEmu tendrá un visor propio para este sistema.", applicable=False),
        row("virtiofs", "Carpetas compartidas", False, "Comparte carpetas del equipo.",
            "No se pueden conectar carpetas compartidas.", False,
            "virtiofsd solo existe para Linux.", applicable=False),
    ]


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
    lines = [f"Verificación del equipo: {system.name}"]
    if system.note:
        lines.append(system.note)
    for c in checks:
        kind = "obligatorio" if c.required else "opcional"
        lines.append(f"\n[{STATUS_TEXT[c.status]}] {c.name} ({kind}) {c.detail}".rstrip())
        if c.status != OK:
            lines += [f"  Para qué sirve: {c.purpose}", f"  Si no está: {c.impact}",
                      f"  Cómo resolverlo: {c.fix}"]
    return "\n".join(lines)
