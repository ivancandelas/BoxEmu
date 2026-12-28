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
from dataclasses import dataclass
from pathlib import Path

from .backend import CRASHED, OFF, PAUSED, RUNNING, SAVED, STATE_TEXT, STOPPING, BackendError, read_tail
from .coexist import pin_process
from .domxml import guess_os
from .i18n import tr
from .usage import Counters, process_load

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

    def window_command(self, uuid) -> list[str]:
        """Ventana de VirtualBox para una máquina que corre sin pantalla."""
        if self.get(uuid).window:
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
