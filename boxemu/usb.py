"""Dispositivos USB del equipo que se pasan a una máquina con SPICE; lo común a los dos visores. Sin Qt ni GTK."""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

from .backend import BackendError
from .i18n import tr

SYS = Path("/sys")
MOUNTS = Path("/proc/self/mountinfo")


class UsbDevices:
    """Los dispositivos conectados, siempre al día.

    Se siguen por señales y nunca con manager.get_devices(): desde Python esa función libera cada dispositivo dos
    veces, y el visor se cae al usarlo.
    """

    def __init__(self, manager, listen):
        self.manager, self._devices, self._watchers = manager, {}, []
        self.passed = set()  # direcciones de los que se pasaron alguna vez
        listen(manager, "device-added", lambda _m, device: self._changed(device, True))
        listen(manager, "device-removed", lambda _m, device: self._changed(device, False))

    def _changed(self, device, added):
        address = self.address(device)
        self._devices.pop(address, None)
        if added:
            self._devices[address] = device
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

    def close(self, disconnect, step, seconds=3.0):
        """Antes de terminar el proceso: devuelve los dispositivos y espera a que el equipo los recupere.

        SPICE los suelta en segundo plano, también si la máquina se apagó con ellos. Si el proceso termina antes, el
        equipo no vuelve a verlos hasta desenchufarlos. disconnect cierra la sesión; step atiende los eventos.
        """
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


def mounted_text(name, mounts) -> tuple[str, str]:
    """La pregunta antes de pasarlo, y lo que ocurrirá."""
    return (tr("“{name}” is in use on this computer: {folders}", name=name, folders=", ".join(f for _b, f in mounts)),
            tr("It will be unmounted first, so that nothing is lost. Save and close the files you have open on it."))
