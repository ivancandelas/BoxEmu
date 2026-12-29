"""Máquinas que no administra libvirt: VirtualBox y QEMU iniciado a mano. Sin Qt.

Igual que `containers`, estos adaptadores ofrecen lo que usa la ventana principal.
`External.can` dice qué acciones admite cada máquina.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import networks
from .backend import CRASHED, OFF, PAUSED, RUNNING, SAVED, STATE_TEXT, STOPPING, BackendError, read_tail
from .coexist import pin_process
from .domxml import guess_os
from .focus import present
from .i18n import tr
from .importer import Cancelled
from .usage import Counters, process_load

if sys.platform == "darwin":
    from . import macos

VBOX, LOOSE = "vbox:///user", "process:///qemu"
VBOX_PROGRAM = "VBoxManage"


@dataclass(frozen=True)
class External:
    uri: str
    uuid: str
    name: str
    state: str
    kind: str  # vbox | qemu
    os_id: str
    can: frozenset[str]
    blocks: tuple  # ((icono, título, ((etiqueta, texto), …)), …)
    group: str = ""
    log: str = ""
    window: bool = False  # ya tiene su propia ventana abierta

    is_container = is_qemu = has_forwards = False
    snapshots = 0

    @property
    def key(self):
        return self.uri, self.uuid

    @property
    def active(self):
        return self.state in (RUNNING, PAUSED, STOPPING)

    @property
    def text(self):
        return STATE_TEXT[self.state]


class ExternalHost:
    can_create = can_import = session = False
    local, limits, cpus = True, None, None

    def get(self, uuid) -> External:
        found = next((v for v in self.list_vms() if v.uuid == uuid), None)
        if not found:
            raise BackendError(tr("The machine no longer exists."))
        return found

    @staticmethod
    def processors() -> int:
        return os.cpu_count() or 1

    def _pids(self) -> dict[str, int]:
        return {}

    def counters(self) -> dict[str, Counters]:
        loads = {uuid: process_load(pid) for uuid, pid in self._pids().items()}
        return {uuid: load for uuid, load in loads.items() if load}

    def log_text(self, vm) -> str:
        if not vm.log:
            return tr("This machine does not keep a log that BoxEmu can read.")
        try:
            return read_tail(vm.log)
        except OSError as exc:
            return tr("Could not read {log}: {error}", log=vm.log, error=exc.strerror)


# --- VirtualBox -------------------------------------------------------------------------
_VBOX_STATES = {"running": RUNNING, "paused": PAUSED, "saved": SAVED, "aborted": CRASHED,
                "aborted-saved": SAVED, "gurumeditation": CRASHED, "stuck": CRASHED, "stopping": STOPPING,
                "saving": STOPPING, "starting": RUNNING, "restoring": RUNNING}
_NICS = {"nat": "NAT", "bridged": tr("Bridged adapter"), "hostonly": tr("Host-only"), "intnet": tr("Internal network"),
         "natnetwork": tr("NAT network"), "none": "", "null": tr("Not attached")}


def parse_vbox(text: str) -> dict[str, str]:
    """Salida de «showvminfo --machinereadable»."""
    found = {}
    for line in text.splitlines():
        match = re.fullmatch(r'("(?:[^"\\]|\\.)*"|[^=]+)=(.*)', line)
        if match:
            key, value = (re.sub(r"\\(.)", r"\1", p[1:-1]) if len(p) > 1 and p[0] == p[-1] == '"' else p
                          for p in match.groups())
            found[key] = value
    return found


def parse_mediums(text: str) -> list[dict]:
    """Salida de «list hdds -l»: cada disco, con {campo: [líneas]}; lo que no cabe en una sigue en la siguiente, con sangría."""
    found = []
    for block in re.split(r"\n\s*\n", text):
        medium, last = {}, None
        for line in block.splitlines():
            if m := re.match(r"([A-Z][A-Za-z ]+):\s*(.*)", line):
                last = medium.setdefault(m[1], [])
                last.append(m[2].strip())
            elif last is not None and line.strip():
                last.append(line.strip())
        if "UUID" in medium and medium.get("Location"):
            found.append(medium)
    return found


def _machines(medium) -> set[str]:
    """«nombre (UUID: …) [instantánea (UUID: …)]»"""
    return {re.split(r" \(UUID: [0-9a-f-]{36}\)", line)[0] for line in medium.get("In use by VMs", ()) if "(UUID: " in line}


def _megabytes(medium, field) -> int:
    number = re.match(r"\d+", medium.get(field, [""])[0])
    return int(number[0]) * 2**20 if number else 0


# Tipos de controlador donde poner un disco, del mejor al peor; no el de USB ni el de disquetes.
_CONTROLLERS = ("IntelAhci", "VirtioSCSI", "LsiLogicSas", "LsiLogic", "BusLogic", "NVMe", "PIIX4", "PIIX3", "ICH6")


def free_port(data: dict[str, str]) -> tuple[str, int, int, int] | None:
    """(controlador, puerto, dispositivo, puertos que debe tener o 0 si ya los tiene) para un disco más."""
    found = []
    for key, name in data.items():
        if (m := re.fullmatch(r"storagecontrollername(\d+)", key)) and (kind := data.get(f"storagecontrollertype{m[1]}")) in _CONTROLLERS:
            free = sorted((int(p[1]), int(p[2])) for k, v in data.items() if v == "none" and (p := re.fullmatch(re.escape(name) + r"-(\d+)-(\d+)", k)))
            count, most = (int(data.get(f"storagecontroller{what}{m[1]}", 0)) for what in ("portcount", "maxportcount"))
            if free:
                found.append((_CONTROLLERS.index(kind), (name, *free[0], 0)))
            elif count < most:
                found.append((_CONTROLLERS.index(kind), (name, count, 0, count + 1)))
    return min(found)[1] if found else None


def describe_vbox(uri, data: dict[str, str]) -> External:
    state = _VBOX_STATES.get(data.get("VMState", ""), OFF)
    os_type = data.get("ostype", "")
    disks = []
    for key, value in data.items():
        if (m := re.fullmatch(r"(.+)-(\d+)-(\d+)", key)) and value not in ("none", "emptydrive") \
                and ("/" in value or "\\" in value) and not m[1].endswith(("ImageUUID", "nonrotational", "discard")):
            disks.append((f"{m[1]} {m[2]}", Path(value).name))
    nics = [(tr("Adapter {n}", n=n), _NICS.get(data[f"nic{n}"], data[f"nic{n}"]))
            for n in range(1, 9) if data.get(f"nic{n}", "none") != "none"]
    ports = []
    for key, value in data.items():
        if key.startswith("Forwarding(") and len(parts := value.split(",")) == 6:
            ports.append((tr("Port {port}", port=parts[0]), f"{parts[2] or '*'}:{parts[3]} → {parts[5]}/{parts[1]}"))
    group = data.get("groups", "/").split(",")[0].strip("/")
    general = [(tr("Name"), data["name"]), (tr("Type"), tr("VirtualBox machine")), (tr("Operating system"), os_type)]
    system = [(tr("Base memory"), f"{data.get('memory', '?')} MB"), (tr("Processors"), data.get("cpus", "?")),
              (tr("Firmware"), "UEFI" if data.get("firmware", "").upper().startswith("EFI") else "BIOS")]
    display = [(tr("Graphics controller"), data.get("graphicscontroller", "")),
               (tr("Video memory"), f"{data.get('vram', '?')} MB")]
    blocks = (("general", tr("General"), tuple(general)), ("system", tr("System"), tuple(system)),
              ("display", tr("Display"), tuple(display)),
              ("storage", tr("Storage"), tuple(disks) or (("", tr("No disks")),)),
              ("network", tr("Network"), tuple(nics + ports) or (("", tr("No adapters")),)))
    log = Path(data.get("LogFldr", "/no")) / "VBox.log"
    return External(uri, data["UUID"], data["name"], state, "vbox", guess_os(os_type) or "other",
                    frozenset(("start", "headless", "show", "pause", "reset", "save", "shutdown", "poweroff",
                               "discard")),
                    blocks, group, str(log), active_window(data.get("SessionName", "")))


def active_window(session: str) -> bool:
    return session.upper().startswith("GUI")


class VirtualBoxHost(ExternalHost):
    start_cpus: frozenset | None = None  # reparto preventivo; ver Coexist.prepare
    window_open = False  # el programa de VirtualBox: desde ahí puede iniciarse una en cualquier momento
    can_preview = True
    interval = 2  # sondeos de la ventana entre consultas: cada una cuesta más que en libvirt

    def __init__(self, uri=VBOX):
        self.uri = uri
        self._cache: dict[str, tuple] = {}
        self._held: dict[int, set[int]] = {}  # servicios limitados y los núcleos que tenían
        self._hold_lock = threading.Lock()

    def _run(self, *args, timeout=60) -> str:
        env = {**os.environ, "LC_ALL": "C.UTF-8", "LANGUAGE": "C"}
        try:
            done = subprocess.run(["VBoxManage", *args], capture_output=True, text=True, errors="replace",
                                  timeout=timeout, env=env)
        except FileNotFoundError:
            raise BackendError(tr("VirtualBox is not installed.")) from None
        except subprocess.TimeoutExpired:
            raise BackendError(tr("VirtualBox is taking too long to respond.")) from None
        if done.returncode:
            raise BackendError(self._explain(done.stderr))
        return done.stdout

    @staticmethod
    def _explain(text) -> str:
        if "VERR_VMX_IN_VMX_ROOT_MODE" in text or "VERR_SVM_IN_USE" in text:
            return (tr("VirtualBox cannot use virtualization because KVM is holding it. Shut down your QEMU/KVM "
                       "machines first. If none is running, your system reserves it at boot; in that case “sudo "
                       "modprobe -r kvm_intel” (or kvm_amd) helps."))
        if "VERR_VM_DRIVER_NOT_INSTALLED" in text or "vboxdrv" in text:
            return tr("The VirtualBox module is not loaded. Try “sudo /sbin/vboxconfig”.")
        lines = [ln.removeprefix("VBoxManage: error: ") for ln in text.splitlines()
                 if ln.startswith("VBoxManage: error: ") and "Details: code" not in ln and "Context:" not in ln]
        return "\n".join(lines) or text.strip()[-500:] or tr("VirtualBox returned an error.")

    # --- Redes --------------------------------------------------------------------------
    can_network = True
    network_kinds = (networks.NAT,)  # las demás se ven, y se cambian en VirtualBox

    def network_list(self) -> list:
        def records(what):
            try:
                return networks.vbox_records(self._run("list", what))
            except BackendError:
                if what in ("hostonlynets", "hostonlyifs"):
                    return []  # según el sistema hay unas u otras
                raise
        running, machines = set(self._uuids("runningvms")), []
        for uuid in self._uuids("vms"):
            try:
                data = parse_vbox(self._run("showvminfo", uuid, "--machinereadable"))
            except BackendError:
                continue
            machines.append((data["name"], uuid in running, networks.vbox_uses(data)))
        return networks.parse_vbox_networks(self.uri, *map(records, ("natnets", "hostonlyifs", "hostonlynets", "dhcpservers")), machines)

    def _network(self, key):
        found = next((n for n in self.network_list() if n.id == key), None)
        if not found:
            raise BackendError(tr("The network no longer exists."))
        return found

    def create_network(self, spec):
        if any(n.name == spec.name and n.kind == networks.NAT for n in self.network_list()):
            raise BackendError(tr("A network named “{name}” already exists.", name=spec.name))  # VirtualBox no siempre se queja
        self._run("natnetwork", "add", "--netname", spec.name, "--network", spec.subnet, "--enable", "--dhcp", "on" if spec.dhcp else "off")

    def edit_network(self, key, spec) -> str:
        net = self._network(key)
        if net.running:  # no lo notarían hasta reiniciarse
            raise BackendError(tr("“{name}” has to be shut down first.", name=net.running[0]))
        self._run("natnetwork", "modify", "--netname", net.name, "--network", spec.subnet, "--dhcp", "on" if spec.dhcp else "off")
        return ""

    def delete_network(self, key):
        net = self._network(key)
        if net.used_by:
            raise BackendError(tr("A machine or container is using it."))
        self._run("natnetwork", "remove", "--netname", net.name)

    def _uuids(self, what) -> list[str]:
        return re.findall(r"\{([0-9a-f-]{36})\}$", self._run("list", what), re.M)

    def list_vms(self) -> list[External]:
        running, found = set(self._uuids("runningvms")), {}
        self.hold_service()
        self.window_open = any(self._processes("VirtualBox"))
        for uuid in self._uuids("vms"):
            old, active = self._cache.get(uuid), uuid in running
            # Solo se vuelve a leer lo que pudo cambiar.
            if old and not active and not old[0] and old[1] == self._stamp(old[2]):
                found[uuid] = old
                continue
            try:
                data = parse_vbox(self._run("showvminfo", uuid, "--machinereadable"))
            except BackendError:
                continue  # se borró a mitad, o su disco externo no está conectado
            path = data.get("CfgFile", "")
            found[uuid] = (active, self._stamp(path), path, describe_vbox(self.uri, data))
        self._cache = found
        return sorted((v[3] for v in found.values()), key=lambda v: v.name.lower())

    @staticmethod
    def _stamp(path):
        try:
            return os.stat(path).st_mtime_ns
        except OSError:
            return 0

    # --- Discos -------------------------------------------------------------------------
    disk_form = "vbox"  # qué formulario usa «Discos e imágenes»

    def _disks(self) -> list[tuple[dict, list[dict]]]:
        """[(disco, los que guardan sus cambios desde cada instantánea)]"""
        known = parse_mediums(self._run("list", "hdds", "-l"))
        by_parent = {}
        for m in known:
            by_parent.setdefault(m.get("Parent UUID", ["base"])[0], []).append(m)

        def below(medium):
            return [d for child in by_parent.get(medium["UUID"][0], ()) for d in (child, *below(child))]
        return [(m, below(m)) for m in by_parent.get("base", ()) if os.path.isabs(m["Location"][0])]  # los de iSCSI no son archivos

    def media(self) -> list:
        from .media import DISK, Medium
        found = []
        for m, derived in self._disks():
            path, state, fmt = Path(m["Location"][0]), m.get("State", [""])[0], m.get("Storage format", [""])[0]
            names = set().union(*map(_machines, (m, *derived)))
            if derived and not names:
                names = {tr("{name} (derived disk)", name=Path(derived[0]["Location"][0]).name)}
            lost = state == "inaccessible"
            found.append(Medium(DISK, self.uri, str(path), path.name, path.parent.name, -1 if lost else sum(_megabytes(x, "Size on disk") for x in (m, *derived)),
                                0 if lost else _megabytes(m, "Capacity"), fmt, tuple(sorted(names)), tr(
                                    "Its file cannot be opened. If it is on an external drive, connect it.") if lost else "",
                                grows=fmt in ("VDI", "VHD") and not derived and not lost))
        return found

    def disk_users(self) -> dict[str, set[str]]:
        """Los archivos que usan sus máquinas, también los ISO: así no se borran desde otra conexión."""
        users = {}
        for what in ("hdds", "dvds"):
            for m in parse_mediums(self._run("list", what, "-l")):
                if (names := _machines(m)) and os.path.isabs(m["Location"][0]):
                    users.setdefault(os.path.realpath(m["Location"][0]), set()).update(names)
        return users

    def _disk(self, path) -> tuple[dict, list[dict]]:
        found = next(((m, derived) for m, derived in self._disks() if m["Location"][0] == path), None)
        if not found:
            raise BackendError(tr("The disk no longer exists."))
        if found[0].get("State", [""])[0] == "inaccessible":
            raise BackendError(tr("Its file cannot be opened. If it is on an external drive, connect it."))
        return found

    def delete_medium(self, _kind, path):
        medium, derived = self._disk(path)
        if derived or "In use by VMs" in medium:
            raise BackendError(tr("A machine or container is using it."))
        self._run("closemedium", "disk", medium["UUID"][0], "--delete", timeout=300)

    def resize_disk(self, path, gib):
        medium, derived = self._disk(path)
        if gib * 2**30 <= _megabytes(medium, "Capacity"):
            raise BackendError(tr("A disk can only be enlarged."))
        if derived:
            raise BackendError(tr("Its machine has snapshots: delete them before enlarging the disk."))
        on = _machines(medium) & {v.name for v in self.list_vms() if v.state != OFF}
        if on:
            raise BackendError(tr("“{name}” has to be shut down first.", name=", ".join(sorted(on))))
        self._run("modifymedium", "disk", medium["UUID"][0], "--resize", str(gib * 1024), timeout=3600)

    def _users(self, medium) -> list:
        """Las máquinas que lo tienen, también si solo es en una instantánea."""
        found = {m[1] for line in medium.get("In use by VMs", ()) if (m := re.search(r"\(UUID: ([0-9a-f-]{36})\)", line))}
        return [v for v in self.list_vms() if v.uuid in found]

    def _must_be_off(self, vms):
        if on := sorted(v.name for v in vms if v.state not in (OFF, CRASHED)):
            raise BackendError(tr("“{name}” has to be shut down first.", name=", ".join(on)))

    def unplug_disk(self, path) -> str:
        """Lo quita de su máquina; el archivo se queda."""
        medium, derived = self._disk(path)
        if derived:  # quedarían sueltos los cambios hechos desde la instantánea
            raise BackendError(tr("Its machine has snapshots: delete them before disconnecting the disk."))
        vms = self._users(medium)
        self._must_be_off(vms)
        for vm in vms:
            for key, value in parse_vbox(self._run("showvminfo", vm.uuid, "--machinereadable")).items():
                if (place := re.fullmatch(r"(.+)-ImageUUID-(\d+)-(\d+)", key)) and value == medium["UUID"][0]:
                    self._run("storageattach", vm.uuid, "--storagectl", place[1], "--port", place[2], "--device", place[3], "--medium", "none")
        return ""

    def duplicate_disk(self, path, folder, name, progress=None, cancelled=None) -> str:
        """Una copia suelta. De un disco con instantáneas se copia lo que tiene ahora, no lo que tenía en la primera."""
        medium, derived = self._disk(path)
        now = [m for m in (medium, *derived) if any(line.endswith(")") for line in m.get("In use by VMs", ()))]  # acaba en «]» si es de una instantánea
        if derived and len(now) != 1:
            raise BackendError(tr("It is only used by snapshots, so it is not known which of its versions to copy."))
        self._must_be_off([v for m in (medium, *derived) for v in self._users(m)])
        target = self._new_path(folder, name)
        self._copy((now or [medium])[0]["UUID"][0], target, progress, cancelled)
        return str(target)

    def edit_disk(self, path, folder, name, gib=0, progress=None, cancelled=None) -> str:
        """Lo agranda, le cambia el nombre o lo lleva a otra carpeta; su máquina lo sigue teniendo. Devuelve dónde quedó."""
        medium, derived = self._disk(path)
        self._must_be_off([v for m in (medium, *derived) for v in self._users(m)])
        old = Path(path)
        target = old if (str(old.parent), old.stem) == (str(Path(folder)), name.strip()) else self._new_path(folder, name, old.suffix)
        if gib:
            self.resize_disk(path, gib)
        if target != old:
            self._watch(["modifymedium", "disk", medium["UUID"][0], "--move", str(target)], progress)
        return str(target)

    def compact(self, path, progress=None, cancelled=None) -> int:
        """Bytes recuperados. VirtualBox solo devuelve los bloques llenos de ceros."""
        medium, derived = self._disk(path)
        chain = [medium, *derived]
        self._must_be_off([v for m in chain for v in self._users(m)])
        size = lambda: sum(Path(m["Location"][0]).stat().st_size for m in chain)
        before = size()
        for n, m in enumerate(chain):
            self._watch(["modifymedium", "disk", m["UUID"][0], "--compact"],
                        progress and (lambda percent, n=n: progress((n * 100 + percent) // len(chain))))
        return max(0, before - size())

    def import_disk(self, source, folder, name, progress=None, cancelled=None) -> str:
        """Una copia en VDI de un disco de otra carpeta; el original no se toca ni queda en su registro."""
        known = {os.path.realpath(m["Location"][0]) for m in parse_mediums(self._run("list", "hdds", "-l"))}
        target = self._new_path(folder, name)
        try:
            self._copy(str(source), target, progress, cancelled)
        finally:
            if os.path.realpath(source) not in known:
                try:
                    self._run("closemedium", "disk", str(source))
                except BackendError:
                    pass  # no llegó a apuntarlo
        return str(target)

    def forget_disk(self, path):
        """Quita de su registro un disco cuyo archivo ya no está. No borra nada."""
        medium, derived = next(((m, d) for m, d in self._disks() if m["Location"][0] == path), (None, ()))
        if not medium:
            return
        if derived or "In use by VMs" in medium:
            raise BackendError(tr("A machine or container is using it."))
        if medium.get("State", [""])[0] != "inaccessible":
            raise BackendError(tr("Its file is there again, so it stays in the list."))
        self._run("closemedium", "disk", medium["UUID"][0])

    @staticmethod
    def _new_path(folder, name, suffix=".vdi") -> Path:
        path = Path(folder, re.sub(r'[\\/:*?"<>|\s]+', "-", name.strip()) + suffix)
        if path.exists():
            raise BackendError(tr("There is already a disk with that name."))
        return path

    def _copy(self, uuid, target, progress, cancelled):
        try:
            self._watch(["clonemedium", "disk", uuid, str(target), "--format", "VDI"], progress, cancelled)
        except Cancelled:
            self._clear(target)
            raise

    def _watch(self, args, progress=None, cancelled=None):
        """VBoxManage escribe «0%...10%...» en su salida de errores; si se le interrumpe, borra lo que llevaba."""
        env = {**os.environ, "LC_ALL": "C.UTF-8", "LANGUAGE": "C"}
        run = subprocess.Popen(["VBoxManage", *args], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace", env=env)
        said = []

        def listen():
            for letter in iter(lambda: run.stderr.read(1), ""):
                said.append(letter)
                if letter == "%" and progress and (now := re.search(r"(\d+)%$", "".join(said[-4:]))):
                    progress(int(now[1]))
        reader = threading.Thread(target=listen, daemon=True)
        reader.start()
        asked = False
        while run.poll() is None:
            if cancelled and cancelled() and not asked:
                asked = True
                run.terminate()
            time.sleep(0.1)
        reader.join(5)
        run.stderr.close()
        if asked:
            raise Cancelled
        if run.returncode:
            raise BackendError(self._explain("".join(said)))

    def _clear(self, target):
        """En Windows, el servicio de VirtualBox sigue copiando un rato aunque se cierre quien lo pidió."""
        end = time.monotonic() + 3600
        while target.exists() and time.monotonic() < end:
            try:
                self._run("closemedium", "disk", str(target), "--delete")
            except BackendError:
                time.sleep(1)

    def disk_targets(self) -> tuple[list, str]:
        """(máquinas apagadas, carpeta donde VirtualBox guarda las suyas)"""
        return [v for v in self.list_vms() if v.state in (OFF, CRASHED)], self.disk_folder()

    def disk_folder(self) -> str:
        found = re.search(r"^Default machine folder:\s*(.+)$", self._run("list", "systemproperties"), re.M)
        return found[1].strip() if found else str(Path.home())

    def new_disk(self, folder, name, gib, full=False, uuid="") -> str:
        """uuid: la máquina apagada a la que se conecta. Si no se puede, no queda un disco suelto."""
        path = self._new_path(folder, name)
        self._run("createmedium", "disk", "--filename", str(path), "--size", str(gib * 1024), "--format", "VDI", "--variant",
                  "Fixed" if full else "Standard", timeout=6 * 3600)
        if uuid:
            try:
                self._plug(uuid, path)
            except BackendError:
                self._run("closemedium", "disk", str(path), "--delete")
                raise
        return str(path)

    def _plug(self, uuid, path):
        data = parse_vbox(self._run("showvminfo", uuid, "--machinereadable"))
        if data.get("VMState") not in ("poweroff", "aborted"):
            raise BackendError(tr("“{name}” has to be shut down first.", name=data.get("name", "")))
        port = free_port(data)
        if not port:
            raise BackendError(tr("There is no room for more disks or adapters."))
        name, number, device, grown = port
        if grown:
            self._run("storagectl", uuid, "--name", name, "--portcount", str(grown))
        self._run("storageattach", uuid, "--storagectl", name, "--port", str(number), "--device", str(device), "--type", "hdd", "--medium", str(path))

    def screenshot(self, uuid) -> bytes:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "p.png"
            self._run("controlvm", uuid, "screenshotpng", str(path), timeout=10)
            return path.read_bytes()

    def start(self, uuid, window=True) -> list[str]:
        if self.get(uuid).state == PAUSED:
            self._run("controlvm", uuid, "resume")
        else:
            self._start(uuid, window)
        return []

    def _wanted(self) -> frozenset | None:
        return self.cpus["vbox"] if self.cpus else self.start_cpus

    def hold_service(self, release=False):
        """Las máquinas heredan los núcleos del servicio de VirtualBox, también las que inicie su propio programa.

        Hay que hacerlo antes: una vez encendida, el sistema ya no deja cambiárselos.
        """
        if not hasattr(os, "sched_setaffinity"):
            return
        with self._hold_lock:
            cpus = None if release else self._wanted()
            if not cpus and not self._held:
                return
            alive = [pid for pid, _ in self._processes("VBoxSVC")]
            self._held = {pid: old for pid, old in self._held.items() if pid in alive}
            for pid in alive:
                try:
                    now = os.sched_getaffinity(pid)
                    if cpus and now != cpus:
                        self._held.setdefault(pid, now)
                        pin_process(pid, cpus)
                    elif not cpus and pid in self._held:
                        pin_process(pid, self._held.pop(pid))
                except OSError:
                    pass  # terminó mientras tanto

    def _start(self, uuid, window):
        args = ("startvm", uuid, "--type", "gui" if window else "headless")
        cpus = self._wanted()
        if not cpus:
            self.hold_service()
            return self._run(*args, timeout=120)
        before = os.sched_getaffinity(0)
        self._run("list", "vms")  # así el servicio ya corre
        self.hold_service()
        os.sched_setaffinity(0, cpus)  # solo este hilo; por si el servicio se reinicia al llamarlo
        try:
            self._run(*args, timeout=120)
        finally:
            os.sched_setaffinity(0, before)
        if self.cpus:
            self.pin_cpus(uuid, cpus)

    @staticmethod
    def _processes(*names):
        for entry in Path("/proc").iterdir() if os.path.exists("/proc/self") else ():
            if entry.name.isdigit():
                try:
                    if entry.stat().st_uid != os.getuid():
                        continue
                    args = (entry / "cmdline").read_bytes().decode(errors="replace").split("\0")
                except OSError:
                    continue
                if Path(args[0]).name in names:
                    yield int(entry.name), args

    def _pids(self):
        known = {u for u, v in self._cache.items() if v[0]}
        return {a: pid for pid, args in self._processes("VBoxHeadless", "VirtualBoxVM") for a in args if a in known}

    def counters(self):
        if sys.platform == "darwin":
            return {u: Counters(p.seconds, p.memory, (0, 0)) for p in macos.processes("VBoxHeadless", "VirtualBoxVM")
                    for u, v in self._cache.items() if v[0] and u in p.line}
        if sys.platform != "win32":
            return super().counters()
        from . import windows
        found = {}
        for p in windows.processes("VBoxHeadless.exe", "VirtualBoxVM.exe"):  # cada máquina tiene varios
            line = windows.command_line(p.pid)
            for uuid in (u for u, v in self._cache.items() if v[0] and u in line):
                old = found.get(uuid) or Counters(0, 0, (0, 0))
                found[uuid] = Counters(old.cpu + p.seconds, old.memory + p.memory, (old.disk[0] + p.read, old.disk[1] + p.written))
        return found

    def pin_cpus(self, uuid, cpus):
        found = [pid for pid, args in self._processes("VBoxHeadless", "VirtualBoxVM", "VirtualBox")
                 if uuid in args]
        for pid in found:
            if all(os.sched_getaffinity(int(t)) <= cpus for t in os.listdir(f"/proc/{pid}/task")):
                continue
            try:
                pin_process(pid, cpus)
            except PermissionError:
                raise BackendError(tr("it was already running with all the processors and VirtualBox does not allow "
                                      "changing them. Shut it down and start it again from BoxEmu.")) from None
        if not found:
            raise BackendError(tr("its process was not found."))

    def pause(self, uuid):
        self._run("controlvm", uuid, "pause")

    def shutdown(self, uuid):
        self._run("controlvm", uuid, "acpipowerbutton")

    def reset(self, uuid):
        self._run("controlvm", uuid, "reset")

    def power_off(self, uuid):
        self._run("controlvm", uuid, "poweroff")

    def save_state(self, uuid):
        self._run("controlvm", uuid, "savestate", timeout=300)

    def discard_state(self, uuid):
        self._run("discardstate", uuid)

    def _window_pids(self, uuid) -> list[int]:
        if sys.platform == "darwin":
            return [p.pid for p in macos.processes("VirtualBoxVM") if uuid in p.line]
        if sys.platform != "win32":
            return [pid for pid, args in self._processes("VirtualBoxVM") if uuid in args]
        from . import windows
        return [p.pid for p in windows.processes("VirtualBoxVM.exe") if uuid in windows.command_line(p.pid).lower()]

    def window_command(self, uuid) -> list[str]:
        """Ventana de VirtualBox para una máquina que corre sin pantalla. Vacío si ya la tenía: se pone delante."""
        if self.get(uuid).window:
            if present(self._window_pids(uuid)):
                return []
            raise BackendError(tr("This machine already has its VirtualBox window open."))
        return ["VirtualBoxVM", "--startvm", uuid, "--separate"]


# --- QEMU suelto -------------------------------------------------------------------------
_FLAGS = {"enable-kvm", "S", "nographic", "snapshot", "no-reboot", "no-shutdown", "nodefaults", "daemonize",
          "no-user-config", "no-acpi", "no-hpet", "full-screen", "s", "usb", "no-fd-bootchk", "h", "version"}


def parse_qemu(args: list[str]) -> dict[str, list[str]]:
    """Opciones de la línea de órdenes; los argumentos sueltos son discos."""
    found: dict[str, list[str]] = {}
    i = 1
    while i < len(args):
        name = args[i].lstrip("-")
        if not args[i].startswith("-"):
            found.setdefault("hda", []).append(args[i])
        elif name in _FLAGS or i + 1 == len(args):
            found.setdefault(name, []).append("")
        else:
            i += 1
            found.setdefault(name, []).append(args[i])
        i += 1
    return found


def _value(text, key) -> str:
    return next((p[len(key) + 1:] for p in text.split(",") if p.startswith(key + "=")), "")


def describe_qemu(uri, uuid, exe, args, cwd, state=RUNNING) -> External:
    o = parse_qemu(args)
    first = lambda *names: next((o[n][0] for n in names if o.get(n)), "")
    disks = [(tr("Disk"), _value(d, "file")) for d in o.get("drive", []) if _value(d, "file")]
    disks += [(tr("Disk"), _value(d, "filename")) for d in o.get("blockdev", []) if _value(d, "filename")]
    disks += [(tr("Disk"), p) for k in ("hda", "hdb", "hdc", "hdd") for p in o.get(k, [])]
    disks += [(tr("Optical disc"), p) for p in o.get("cdrom", [])]
    name = first("name").split(",")[0].removeprefix("guest=") or (f"Android {first('avd')}" if first("avd") else "")
    name = name or next((Path(p).stem for _, p in disks), "")
    if first("kernel"):
        disks.append(("Kernel", first("kernel")))
    # Sin nombre ni discos, la carpeta orienta más que «vmlinuz», que es igual en todas.
    name = name or (tr("QEMU in {name}", name=Path(cwd).name) if Path(cwd).name else "QEMU")
    kvm = "enable-kvm" in o or any("kvm" in v for k in ("accel", "machine", "M") for v in o.get(k, []))
    memory = first("m")
    memory = (_value(memory, "size") or memory.split(",")[0]) or "128"
    qmp = next((m[1] for v in o.get("qmp", []) if (m := re.match(r"unix:([^,]+)", v))), "")
    can = {"poweroff"} | ({"pause", "start", "reset", "shutdown"} if qmp else set())
    general = [(tr("Name"), name), (tr("Type"), tr("QEMU started outside BoxEmu")), (tr("Process"), uuid.split("-")[0]),
               (tr("Folder"), cwd)]
    if not qmp:
        general.append((tr("Control"), tr("It can only be terminated. To pause or shut it down from here, start it "
                                          "with -qmp unix:control.sock,server,nowait")))
    system = [(tr("Base memory"), memory + (" MB" if memory.isdigit() else "")),
              (tr("Processors"), _value(first("smp"), "cpus") or first("smp").split(",")[0] or "1"),
              (tr("Acceleration"), "KVM" if kvm else tr("Software emulation (TCG)")),
              (tr("Architecture"), Path(exe).name.removeprefix("qemu-system-").split("-")[0])]
    display = first("display") or (tr("none") if "nographic" in o else "")
    display = f"VNC {first('vnc')}" if first("vnc") else "SPICE" if first("spice") else display or tr("window")
    blocks = (("general", tr("General"), tuple(general)), ("system", tr("System"), tuple(system)),
              ("display", tr("Display"), ((tr("Output"), display.replace("none", tr("none"))),)),
              ("storage", tr("Storage"), tuple(disks) or (("", tr("No disks")),)))
    return External(uri, uuid, name, state, "kvm" if kvm else "qemu",
                    guess_os(" ".join([name, *(p for _, p in disks)])) or "other", frozenset(can), blocks)


def is_loose_qemu(args: list[str]) -> bool:
    exe = Path(args[0]).name if args else ""
    if not re.match(r"qemu-(system-|kvm$)", exe):
        return False
    return not any("master-key.aes" in a or "/libvirt/qemu/" in a for a in args)  # esas ya salen en su conexión


class LooseQemuHost(ExternalHost):
    """Procesos de QEMU de este equipo que nadie administra. Solo Linux por ahora."""
    hide_empty = True

    def __init__(self, uri=LOOSE, proc="/proc"):
        self.uri, self.proc = uri, Path(proc)

    def _read(self, pid) -> tuple[list[str], str] | None:
        try:
            args = (self.proc / pid / "cmdline").read_bytes().decode(errors="replace").split("\0")[:-1]
            stat = (self.proc / pid / "stat").read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            return None
        return (args, stat[19]) if args and stat[0] != "Z" else None  # 19: instante de inicio

    def list_vms(self) -> list[External]:
        found = []
        for entry in self.proc.iterdir() if self.proc.is_dir() else ():
            if not entry.name.isdigit() or not (data := self._read(entry.name)) or not is_loose_qemu(data[0]):
                continue
            try:
                cwd = os.readlink(entry / "cwd")
            except OSError:
                cwd = ""  # de otro usuario
            vm = describe_qemu(self.uri, f"{entry.name}-{data[1]}", data[0][0], data[0], cwd)
            if "pause" in vm.can:
                state = self._state(data[0], cwd)
                vm = describe_qemu(self.uri, vm.uuid, data[0][0], data[0], cwd, state)
            found.append(vm)
        return sorted(found, key=lambda v: v.name.lower())

    def _pids(self):
        return {f"{e.name}-{data[1]}": int(e.name) for e in self.proc.iterdir()
                if e.name.isdigit() and (data := self._read(e.name)) and is_loose_qemu(data[0])}

    def disk_users(self) -> dict[str, set[str]]:
        """Discos abiertos por estos procesos, para no borrarlos desde el administrador."""
        found: dict[str, set[str]] = {}
        for vm in self.list_vms():
            cwd = next(v for k, v in vm.blocks[0][2] if k == tr("Folder"))
            for label, path in vm.blocks[-1][2]:
                if label:
                    found.setdefault(os.path.realpath(os.path.join(cwd, path)), set()).add(vm.name)
        return found

    def _qmp(self, args, cwd, command) -> dict:
        path = next(m[1] for v in parse_qemu(args)["qmp"] if (m := re.match(r"unix:([^,]+)", v)))
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(1)
            try:
                s.connect(os.path.join(cwd, path))
                stream = s.makefile("rw")
                stream.readline()
                for name in ("qmp_capabilities", command):
                    stream.write(json.dumps({"execute": name}) + "\n")
                    stream.flush()
                    while "event" in (answer := json.loads(stream.readline() or "{}")):
                        pass
            except (OSError, ValueError):
                raise BackendError(tr("QEMU does not respond on its control channel; another program may "
                                      "be using it.")) from None
        if "error" in answer:
            raise BackendError(answer["error"].get("desc", tr("QEMU rejected the command.")))
        return answer.get("return", {})

    def _state(self, args, cwd) -> str:
        try:
            return PAUSED if self._qmp(args, cwd, "query-status").get("status") in ("paused", "prelaunch") \
                else RUNNING
        except BackendError:
            return RUNNING

    def _control(self, uuid, command):
        pid, start = uuid.split("-")
        data = self._read(pid)
        if not data or data[1] != start:
            raise BackendError(tr("The machine has already ended."))
        self._qmp(data[0], os.readlink(self.proc / pid / "cwd"), command)

    def start(self, uuid, window=True) -> list[str]:
        self._control(uuid, "cont")
        return []

    def pause(self, uuid):
        self._control(uuid, "stop")

    def shutdown(self, uuid):
        self._control(uuid, "system_powerdown")

    def reset(self, uuid):
        self._control(uuid, "system_reset")

    def pin_cpus(self, uuid, cpus):
        pid, start = uuid.split("-")
        data = self._read(pid)
        if data and data[1] == start:
            try:
                pin_process(int(pid), cpus)
            except PermissionError:
                raise BackendError(tr("it was started by another user.")) from None

    def power_off(self, uuid):
        """Pide a QEMU que termine; escribe lo pendiente en los discos y sale."""
        pid, start = uuid.split("-")
        try:
            handle = os.pidfd_open(int(pid))
        except OSError:
            raise BackendError(tr("The machine has already ended.")) from None
        try:
            # Con el descriptor abierto, el número ya no puede pasar a otro proceso.
            data = self._read(pid)
            if not data or data[1] != start or not is_loose_qemu(data[0]):
                raise BackendError(tr("The machine has already ended."))
            signal.pidfd_send_signal(handle, signal.SIGTERM)
        except PermissionError:
            raise BackendError(tr("It was started by another user: you do not have permission to "
                                  "terminate it.")) from None
        finally:
            os.close(handle)


def available() -> list[str]:
    return ([VBOX] if shutil.which("VBoxManage") else []) + ([LOOSE] if Path("/proc/self/stat").exists() else [])
