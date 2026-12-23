"""Consumo de procesador y memoria del equipo y de lo que corre en él. Sin Qt."""
from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Load:
    cpu: float | None  # % de todo el equipo; None hasta tener dos lecturas
    memory: int  # bytes


@dataclass(frozen=True)
class Equipment:
    cpu: float | None
    memory: int
    memory_total: int
    disk: int
    disk_total: int


def process_load(pid, proc="/proc") -> tuple[float, int] | None:
    """(segundos de procesador, bytes de memoria) de un proceso; None si ya terminó."""
    try:
        fields = Path(proc, str(pid), "stat").read_text().rpartition(")")[2].split()
        return ((int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK"),
                int(fields[21]) * os.sysconf("SC_PAGE_SIZE"))
    except (OSError, IndexError, ValueError):
        return None


class Meter:
    """Convierte contadores acumulados en porcentajes, comparando con la lectura anterior."""

    def __init__(self, clock=time.monotonic):
        self._old: dict = {}
        self._clock = clock

    def _percent(self, key, seconds, cpus) -> float | None:
        now, old = self._clock(), self._old.get(key)
        self._old[key] = (now, seconds)
        if not old or now <= old[0] or seconds < old[1]:  # primera lectura, o se reinició
            return None
        return min(100.0, 100 * (seconds - old[1]) / (now - old[0]) / cpus)

    def read(self, host) -> dict[tuple, Load]:
        cpus = max(1, host.processors())
        found = {(host.uri, uuid): Load(self._percent((host.uri, uuid), seconds, cpus), memory)
                 for uuid, (seconds, memory) in host.counters().items()}
        for key in [k for k in self._old if k[0] == host.uri and k not in found]:
            del self._old[key]
        return found

    def equipment(self, proc="/proc", folder=None) -> Equipment | None:
        """None donde no hay /proc: ahí no se muestra el consumo del equipo."""
        try:
            first = Path(proc, "stat").read_text().splitlines()[0].split()[1:9]
            memory = dict(line.split(":") for line in Path(proc, "meminfo").read_text().splitlines())
        except (OSError, IndexError, ValueError):
            return None
        ticks = [int(n) for n in first]
        busy = (sum(ticks) - ticks[3] - ticks[4]) / os.sysconf("SC_CLK_TCK")  # sin reposo ni espera de disco
        total, free = (int(memory[k].split()[0]) * 1024 for k in ("MemTotal", "MemAvailable"))
        disk = shutil.disk_usage(folder or Path.home())
        return Equipment(self._percent(("", ""), busy, os.cpu_count() or 1), total - free, total,
                         disk.used, disk.total)
