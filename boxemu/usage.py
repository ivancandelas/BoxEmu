"""Consumo de procesador y memoria del equipo y de lo que corre en él. Sin Qt."""
from __future__ import annotations

import os
import shutil
import sys
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple


class Counters(NamedTuple):
    """Lo acumulado desde que se encendió. None: no se sabe."""
    cpu: float  # segundos de procesador
    memory: int  # bytes de ahora mismo
    disk: tuple[int, int] | None = None  # bytes leídos y escritos
    net: tuple[int, int] | None = None  # bytes recibidos y enviados


@dataclass(frozen=True)
class Load:
    cpu: float | None  # % de todo el equipo; None hasta tener dos lecturas
    memory: int  # bytes
    disk: tuple[float, float] | None = None  # bytes por segundo leídos y escritos
    net: tuple[float, float] | None = None  # bytes por segundo recibidos y enviados


@dataclass(frozen=True)
class Equipment:
    cpu: float | None
    memory: int
    memory_total: int
    disk: int
    disk_total: int


def process_load(pid, proc="/proc") -> Counters | None:
    """Consumo de un proceso; None si ya terminó."""
    try:
        fields = Path(proc, str(pid), "stat").read_text().rpartition(")")[2].split()
        load = Counters((int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK"),
                        int(fields[21]) * os.sysconf("SC_PAGE_SIZE"))
    except (OSError, IndexError, ValueError):
        return None
    try:
        lines = Path(proc, str(pid), "io").read_text().splitlines()
        io = {k: int(v) for k, _, v in (line.partition(":") for line in lines)}
        return load._replace(disk=(io["read_bytes"], io["write_bytes"]))
    except (OSError, KeyError, ValueError):
        return load  # de otro usuario: eso no se deja leer


def _equipment(proc) -> tuple[float, int, int]:
    """(segundos de procesador en uso, memoria en uso, memoria total)"""
    first = Path(proc, "stat").read_text().splitlines()[0].split()[1:9]
    memory = dict(line.split(":") for line in Path(proc, "meminfo").read_text().splitlines())
    ticks = [int(n) for n in first]
    busy = (sum(ticks) - ticks[3] - ticks[4]) / os.sysconf("SC_CLK_TCK")  # sin reposo ni espera de disco
    total, free = (int(memory[k].split()[0]) * 1024 for k in ("MemTotal", "MemAvailable"))
    return busy, total - free, total


def _native_equipment() -> tuple[float, int, int]:
    if sys.platform == "darwin":
        from .macos import equipment
    else:
        from .windows import equipment
    return equipment()


class Meter:
    """Convierte contadores acumulados en porcentajes, comparando con la lectura anterior."""

    def __init__(self, clock=time.monotonic):
        self._old: dict = {}
        self._bytes: dict = {}
        self._clock = clock

    def _percent(self, key, seconds, cpus) -> float | None:
        now, old = self._clock(), self._old.get(key)
        self._old[key] = (now, seconds)
        if not old or now <= old[0] or seconds < old[1]:  # primera lectura, o se reinició
            return None
        return min(100.0, 100 * (seconds - old[1]) / (now - old[0]) / cpus)

    def _rate(self, key, total) -> tuple[float, float] | None:
        now, old = self._clock(), self._bytes.get(key)
        self._bytes[key] = (now, total)
        if not old or not total or not old[1] or now <= old[0] or any(a < b for a, b in zip(total, old[1])):
            return None
        return tuple((a - b) / (now - old[0]) for a, b in zip(total, old[1]))

    def read(self, host) -> dict[tuple, Load]:
        if hasattr(host, "loads"):  # ya da porcentajes
            return {(host.uri, uuid): load for uuid, load in host.loads().items()}
        cpus, found = max(1, host.processors()), {}
        for uuid, c in host.counters().items():
            key = host.uri, uuid
            found[key] = Load(self._percent(key, c.cpu, cpus), c.memory, self._rate((*key, "disk"), c.disk),
                              self._rate((*key, "net"), c.net))
        for known in (self._old, self._bytes):
            for key in [k for k in known if k[0] == host.uri and k[:2] not in found]:
                del known[key]
        return found

    def equipment(self, proc="/proc", folder=None) -> Equipment | None:
        """None donde no se sabe: ahí no se muestra el consumo del equipo."""
        try:
            busy, used, total = _native_equipment() if sys.platform in ("win32", "darwin") else _equipment(proc)
        except (OSError, IndexError, ValueError):
            return None
        disk = shutil.disk_usage(folder or Path.home())
        return Equipment(self._percent(("", ""), busy, os.cpu_count() or 1), used, total, disk.used, disk.total)


class History:
    """Los últimos minutos de consumo de cada máquina, mientras BoxEmu está abierto."""
    SECONDS = 300

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._samples: dict[tuple, deque] = {}

    def add(self, uri, loads):
        """loads: {clave: Load} de lo encendido en esa conexión. Lo que se apagó empieza de nuevo."""
        now = self._clock()
        for key in [k for k in self._samples if k[0] == uri and k not in loads]:
            del self._samples[key]
        for key, load in loads.items():
            samples = self._samples.setdefault(key, deque())
            samples.append((now, load))
            while samples[0][0] < now - self.SECONDS:
                samples.popleft()

    def of(self, key) -> list[tuple[float, Load]]:
        """[(segundos desde la última lectura, 0 o menos, consumo)]"""
        samples = self._samples.get(key) or ()
        return [(when - samples[-1][0], load) for when, load in samples]
