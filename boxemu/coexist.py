"""Permite que VirtualBox y KVM corran a la vez sin congelarse. Sin Qt.

En Linux, VirtualBox usa el procesador por su cuenta aunque KVM también lo esté usando. Si
los dos pasan por el mismo núcleo, KVM encuentra cambiado el estado que dejó cargado y
congela su máquina («KVM: entry failed»). En núcleos distintos no ocurre, así que mientras
haya máquinas de los dos tipos encendidas se les reparten; después se les devuelven todos.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

from .i18n import tr

RIVALS = {"kvm": "vbox", "vbox": "kvm"}
CALM = 4  # consultas seguidas sin los dos tipos antes de devolver los núcleos


def split_cpus(cpus=None, base="/sys/devices/system/cpu") -> dict[str, frozenset[int]] | None:
    """Mitad para cada uno, sin partir núcleos con hilos si se puede. None con un solo procesador."""
    cpus = sorted(cpus if cpus is not None else os.sched_getaffinity(0))
    if len(cpus) < 2:
        return None
    cores: dict[str, list[int]] = {}
    for n in cpus:
        try:
            core = Path(base, f"cpu{n}/topology/thread_siblings_list").read_text().strip()
        except OSError:
            core = str(n)
        cores.setdefault(core, []).append(n)
    groups = list(cores.values()) if len(cores) > 1 else [[n] for n in cpus]
    half = (len(groups) + 1) // 2
    return {"kvm": frozenset(n for g in groups[:half] for n in g),
            "vbox": frozenset(n for g in groups[half:] for n in g)}


def pin_process(pid: int, cpus):
    """Limita todos los hilos de un proceso; los nuevos heredan el límite."""
    done: set[str] = set()
    for _ in range(5):  # pueden aparecer hilos mientras se recorren
        threads = set(os.listdir(f"/proc/{pid}/task")) - done
        if not threads:
            return
        for tid in threads:
            try:
                os.sched_setaffinity(int(tid), cpus)
            except ProcessLookupError:
                pass  # el hilo terminó
        done |= threads


class Coexist:
    def __init__(self, parts=None):
        self.parts = parts if parts is not None else split_cpus() if hasattr(os, "sched_getaffinity") else None
        self.active = False
        self.reserve = True  # si no, VirtualBox usa todos hasta que haya una KVM encendida
        self._pinned: set[tuple] = set()
        self._calm = 0
        self._lock = threading.Lock()

    @staticmethod
    def _local(hosts, vms):
        return [v for v in vms if v.kind in RIVALS and v.uri in hosts and hosts[v.uri].local]

    def clash(self, hosts, vms, starting=()) -> bool:
        """¿Coincidirían, o ya coinciden, máquinas de los dos tipos en este equipo?

        Con la ventana de VirtualBox abierta se da por hecho: si KVM esperara con todos los núcleos, se
        congelaría en cuanto naciera la otra, sin tiempo de separarlas.
        """
        kinds = {v.kind for v in self._local(hosts, vms) if v.active}
        kinds |= {v.kind for v in self._local(hosts, starting)}
        kinds |= {"vbox" for h in hosts.values() if getattr(h, "window_open", False)}
        return len(kinds) == 2

    def prepare(self, hosts, vms):
        """Si en este equipo también hay máquinas KVM, las de VirtualBox nacen en su mitad.

        Después ya no se les podría cambiar, y KVM no tendría dónde correr sin chocar.
        """
        both = self.reserve and any(v.kind == "kvm" for v in self._local(hosts, vms))
        for host in hosts.values():
            if hasattr(host, "start_cpus"):
                host.start_cpus = self.parts["vbox"] if both and self.parts else None

    def protect(self, hosts, vms) -> list[str]:
        """Reparte los núcleos entre lo encendido y lo que se inicie. Devuelve lo que no se pudo."""
        if not self.parts:
            return [tr("This computer has a single processor, so it cannot be shared out.")]
        with self._lock:
            self.active, self._calm, problems = True, 0, []
            for host in hosts.values():
                host.cpus = self.parts  # lo aplican al iniciar
            running = [v for v in self._local(hosts, vms) if v.active]
            self._pinned &= {v.key for v in running}
            for vm in running:
                if vm.key in self._pinned:
                    continue
                try:
                    hosts[vm.uri].pin_cpus(vm.uuid, self.parts[vm.kind])
                    self._pinned.add(vm.key)
                except Exception as exc:  # se informa junto con los demás
                    problems.append(f"{vm.name}: {exc}")
            return problems

    def release(self, hosts, vms):
        with self._lock:
            for host in hosts.values():
                host.cpus = None
            everything = frozenset().union(*self.parts.values())
            for vm in self._local(hosts, vms):
                if vm.key in self._pinned and vm.active:
                    try:
                        hosts[vm.uri].pin_cpus(vm.uuid, everything)
                    except Exception:  # se apagó, o seguirá con la mitad hasta apagarse
                        pass
            self._pinned.clear()
            self.active = False

    def check(self, hosts, vms) -> list[str] | None:
        """En cada sondeo: cubre lo iniciado fuera de BoxEmu y libera al terminar.

        Devuelve los problemas si acaba de repartir, y None si no cambió nada.
        """
        if self.clash(hosts, vms):
            running = {v.key for v in self._local(hosts, vms) if v.active}
            self._calm = 0
            return None if self.active and running <= self._pinned else self.protect(hosts, vms)
        if self.active:
            self._calm += 1  # una consulta atrasada no debe quitar la protección
            if self._calm >= CALM:
                self.release(hosts, vms)
        return None
