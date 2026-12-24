"""Dispositivos USB del equipo que se pasan a una máquina con SPICE; lo común a los dos visores. Sin Qt ni GTK."""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import NamedTuple

from .backend import BackendError
from .domxml import UsbFilter
from .i18n import tr

SYS = Path("/sys")
MOUNTS = Path("/proc/self/mountinfo")
UDEV = Path("/run/udev/data")
INPUT, NETWORK = "input", "network"
SETTLE = 2000  # ms desde que se conecta: el escritorio aún puede estar montándolo


class Device(NamedTuple):
    """Lo que el equipo sabe de un dispositivo USB."""
    address: tuple[int, int]
    id: UsbFilter
    role: str = ""  # INPUT o NETWORK: el equipo lo echaría de menos


class UsbDevices:
    """Los dispositivos conectados, siempre al día.

    Se siguen por señales y nunca con manager.get_devices(): desde Python esa función libera cada dispositivo dos
    veces, y el visor se cae al usarlo.
    """

    def __init__(self, manager, listen):
        self.manager, self._devices, self._watchers = manager, {}, []
        self.passed = set()  # direcciones de los que se pasaron alguna vez
        self.filters: list[UsbFilter] = []  # los que se pasan solos
        self._seen, self._automatic, self._closed = set(), None, False
        listen(manager, "device-added", lambda _m, device: self._changed(device, True))
        listen(manager, "device-removed", lambda _m, device: self._changed(device, False))

    def _changed(self, device, added):
        address = self.address(device)
        self._devices.pop(address, None)
        if added:
            self._devices[address] = device
            self._consider(address)
        self._notify()

    def _notify(self):
        for watcher in list(self._watchers):
            watcher()

    def watch(self, watcher):
        """Avisa de cada cambio; devuelve la función que deja de avisar."""
        self._watchers.append(watcher)
        return lambda: self._watchers.remove(watcher)

    @staticmethod
    def address(device) -> tuple[int, int]:
        """Bus y número de dispositivo."""
        bus, number = device.get_description("%s %s %s %d-%d").rsplit(" ", 1)[1].split("-")
        return int(bus), int(number)

    def pass_on(self, device, run, done, failed):
        """Lo desmonta si hace falta y lo pasa. run(trabajo, bien, mal) corre el trabajo fuera de la interfaz."""
        address = self.address(device)
        self._seen.add(address)

        def finished(source, result):
            try:
                source.connect_device_finish(result)
            except Exception as exc:  # GLib.Error
                return failed(exc)
            self.passed.add(address)
            done()
        run(lambda: unmount(mounted(address)), lambda _: self.manager.connect_device_async(device, None, finished),
            failed)

    # --- Los que se pasan solos --------------------------------------------------------
    def automate(self, filters, run, later, tell):
        """filters() los consulta, y puede tardar; later(ms, función); tell(texto) informa."""
        self._automatic = filters, run, later, tell
        for address in self._devices:
            self._consider(address)

    def _consider(self, address):
        """Una sola vez por conexión: si la persona lo devuelve al equipo, no se le vuelve a quitar."""
        if self._automatic and address not in self._seen:
            self._seen.add(address)
            filters, run, later, _tell = self._automatic

            def wanted():
                found, device = filters(), identify(address)
                return found, bool(device and device.id in found and not _held_by_another(address))

            def answered(result):
                self.filters = result[0]
                self._notify()
                if result[1]:
                    self._try(address, 30)
            later(SETTLE, lambda: self._closed or run(wanted, answered, lambda _exc: None))

    def _try(self, address, attempts):
        device = self._devices.get(address)
        if self._closed or device is None or self.manager.is_device_connected(device):
            return
        _filters, run, later, tell = self._automatic
        name = device.get_description("%s %s")
        try:  # recién abierta la ventana, los canales USB tardan un poco en estar listos
            self.manager.can_redirect_device(device)
        except Exception as exc:  # GLib.Error
            if attempts:
                return later(1000, lambda: self._try(address, attempts - 1))
            return tell(tr("“{name}” could not be passed to the machine: {exc}", name=name,
                           exc=getattr(exc, "message", exc)))

        def done():
            self._notify()
            tell(tr("“{name}” was passed to the machine", name=name))
        self.pass_on(device, run, done, lambda exc: tell(getattr(exc, "message", str(exc))))

    def close(self, disconnect, step, seconds=3.0):
        """Antes de terminar el proceso: devuelve los dispositivos y espera a que el equipo los recupere.

        SPICE los suelta en segundo plano, también si la máquina se apagó con ellos. Si el proceso termina antes, el
        equipo no vuelve a verlos hasta desenchufarlos. disconnect cierra la sesión; step atiende los eventos.
        """
        self._closed = True
        for device in self._devices.values():
            if self.manager.is_device_connected(device):
                self.manager.disconnect_device(device)
        disconnect()
        end = time.monotonic() + seconds
        while time.monotonic() < end and any(map(_without_driver, self.passed)):
            step()
            time.sleep(0.02)

    def listed(self) -> list[tuple[object, str]]:
        """Cada dispositivo con su texto; los que se llaman igual se distinguen por su dirección."""
        names = {address: device.get_description("%s %s %s") for address, device in self._devices.items()}
        repeated = {name for name in names.values() if list(names.values()).count(name) > 1}
        return [(self._devices[address], name + (" · {}-{}".format(*address) if name in repeated else ""))
                for address, name in sorted(names.items(), key=lambda item: (item[1].casefold(), item[0]))]


def _folders(address) -> list[Path]:
    """La carpeta de /sys de un dispositivo; vacío si ya no está."""
    found = []
    for device in (SYS / "bus/usb/devices").glob("*"):
        try:
            if (int((device / "busnum").read_text()), int((device / "devnum").read_text())) == tuple(address):
                found.append(device.resolve())
        except (OSError, ValueError):
            pass  # las interfaces no tienen dirección
    return found


def _read(path) -> str:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


def _describe(folder) -> Device:
    vendor, product = _read(folder / "idVendor"), _read(folder / "idProduct")
    # El nombre lo da el propio dispositivo; si calla, el catálogo del sistema.
    catalog = dict(line[2:].partition("=")[::2] for line in _read(UDEV / f"c{_read(folder / 'dev')}").splitlines()
                   if line.startswith("E:"))
    maker = _read(folder / "manufacturer") or catalog.get("ID_VENDOR_FROM_DATABASE", "")
    model = _read(folder / "product") or catalog.get("ID_MODEL_FROM_DATABASE", "")
    name = (model if model.casefold().startswith(maker.casefold()) else f"{maker} {model}").strip()
    name = name or f"{vendor}:{product}"
    role = ""
    for part in folder.glob("*:*"):
        if (part / "net").is_dir():
            role = NETWORK
        elif _read(part / "bInterfaceClass") == "03" and _read(part / "bInterfaceProtocol") in ("01", "02"):
            role = role or INPUT  # teclado o ratón
    return Device((int(_read(folder / "busnum")), int(_read(folder / "devnum"))),
                  UsbFilter(vendor, product, _read(folder / "serial"), name), role)


def identify(address) -> Device | None:
    return next(map(_describe, _folders(address)), None)


def connected() -> list[Device]:
    """Los que hay ahora en el equipo, sin concentradores."""
    found = []
    for folder in (SYS / "bus/usb/devices").glob("*"):
        if _read(folder / "busnum") and _read(folder / "bDeviceClass") != "09":
            try:
                found.append(_describe(folder))
            except ValueError:
                pass  # se desconectó mientras tanto
    return sorted(found, key=lambda d: (d.id.name.casefold(), d.address))


def _held_by_another(address) -> bool:
    """Otra ventana de BoxEmu ya lo pasó a su máquina: no se le quita."""
    node = "/dev/bus/usb/{:03}/{:03}".format(*address)
    for process in Path("/proc").glob("[0-9]*/fd"):
        try:
            if process.parent.name != str(os.getpid()) and any(os.readlink(f) == node for f in process.iterdir()):
                return True
        except OSError:
            continue  # de otra persona, o ya terminó
    return False


def _without_driver(address) -> bool:
    """El equipo lo ve, pero todavía no lo usa: lo tiene la máquina."""
    return any(not (part.parent / "driver").exists()
               for folder in _folders(address) for part in folder.glob("*:*/bInterfaceNumber"))


def _blocks(address) -> dict[str, str]:
    """Discos, particiones y lo que haya encima (LUKS, LVM) de un dispositivo USB: {«8:33»: «/dev/sdc1»}."""
    found = {}

    def add(folder):
        try:
            number = (folder / "dev").read_text().strip()
        except OSError:
            return
        if number in found:
            return
        found[number] = f"/dev/{folder.name}"
        for child in (*folder.glob("*/partition"), *folder.glob("holders/*/dev")):
            add(child.parent.resolve())

    for device in _folders(address):
        for folder, names, _files in os.walk(device):
            names[:] = [n for n in names if not (Path(folder) / n / "busnum").exists()]  # otro aparato de un concentrador
            if Path(folder).name == "block":
                for name in names:
                    add(Path(folder) / name)
                names[:] = []
    return found


def mounted(address) -> list[tuple[str, str]]:
    """Lo que el equipo tiene montado de ese dispositivo: (/dev/sdc1, carpeta)."""
    blocks = _blocks(address)
    if not blocks:
        return []
    found = []
    for line in MOUNTS.read_text(errors="surrogateescape").splitlines():
        left, _, right = line.partition(" - ")
        fields, source = left.split(" "), right.split(" ")[1]
        block = blocks.get(fields[2]) or (source if source in blocks.values() else "")  # btrfs usa otro número
        if block:
            folder = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
            found.append((block, folder))
    return found


def unmount(mounts):
    """Guarda lo pendiente y desmonta. Sin pedir contraseña: lo que la necesita no es una memoria conectada a mano."""
    for block, folder in mounts:
        try:
            done = subprocess.run(["udisksctl", "unmount", "--no-user-interaction", "-b", block], text=True,
                                  capture_output=True, timeout=300)
            error = "" if done.returncode == 0 else done.stderr.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            error = str(exc)
        if error:
            raise BackendError(tr("“{folder}” could not be unmounted, so the device was not passed to the machine. "
                                  "Close whatever is using it and try again.", folder=folder) + f"\n\n{error}")


def question(name, address) -> tuple[str, str, str] | None:
    """Lo que hay que confirmar antes de pasarlo: pregunta, explicación y botón. Nada si no afecta al equipo."""
    mounts = mounted(address)
    if mounts:
        return (tr("“{name}” is in use on this computer: {folders}", name=name,
                   folders=", ".join(folder for _block, folder in mounts)),
                tr("It will be unmounted first, so that nothing is lost. Save and close the files you have open on it."),
                tr("Unmount and pass it"))
    device = identify(address)
    return role_question(name, device.role) if device else None


def role_question(name, role) -> tuple[str, str, str] | None:
    if role == INPUT:
        return (tr("“{name}” is a keyboard or mouse of this computer", name=name),
                tr("This computer will stop using it until you return it or close the machine window. Make sure you "
                   "have another one."), tr("Pass it anyway"))
    if role == NETWORK:
        return (tr("“{name}” is a network adapter of this computer", name=name),
                tr("This computer will stop using it until you return it or close the machine window. If it is your "
                   "only connection, you will have no network."), tr("Pass it anyway"))
    return None
