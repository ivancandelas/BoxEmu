"""Instantáneas automáticas: cuándo toca una y cuáles se borran. Sin Qt.

Se piden por máquina y las guarda BoxEmu, no libvirt: volver a una instantánea repone también la configuración que la máquina
tenía entonces. Solo se borran las que están anotadas aquí, con su nombre y su fecha; las que tomó la persona, nunca.
"""
from __future__ import annotations

import json
import os
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from .i18n import tr

if sys.platform == "win32":
    import msvcrt

    def _lock(file):
        msvcrt.locking(file.fileno(), msvcrt.LK_LOCK, 1)  # insiste 10 segundos; se suelta al cerrar
else:
    import fcntl

    def _lock(file):
        fcntl.flock(file, fcntl.LOCK_EX)

START = 0  # antes de cada inicio
HOUR = 3600
EVERY = START, HOUR, 4 * HOUR, 24 * HOUR, 7 * 24 * HOUR
KEEP = 5
SPARE = 3  # las que pueden quedar de más sin avisar


@dataclass(frozen=True)
class Plan:
    every: int  # segundos, o START
    keep: int = KEEP
    since: float = 0  # la última, o cuando se activó
    used: bool = True  # se encendió después de la última: hay algo nuevo que guardar
    taken: list = field(default_factory=list)  # [nombre, fecha], de la más vieja a la más nueva


class Plans:
    """Lo leen y escriben varios procesos: siempre se consulta el archivo."""

    def __init__(self, path: Path | None = None):
        """Sin ruta, solo dura mientras viva el objeto."""
        self.path = path
        self._own: dict[tuple[str, str], Plan] = {}

    def all(self) -> dict[tuple[str, str], Plan]:
        if not self.path:
            return dict(self._own)
        try:
            return {(uri, uuid): Plan(**data) for uri, uuid, data in json.loads(self.path.read_text())}
        except (OSError, ValueError, TypeError):
            return {}  # no existe o está dañado: no se toma ni se borra ninguna

    def of(self, key) -> Plan | None:
        return self.all().get(tuple(key))

    @contextmanager
    def _changing(self):
        if not self.path:
            yield self._own
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(".lock"), "w") as lock:
            _lock(lock)
            plans = self.all()
            before = dict(plans)
            yield plans
            if plans != before:
                temporary = self.path.with_suffix(".tmp")
                temporary.write_text(json.dumps([[*k, asdict(p)] for k, p in plans.items()], ensure_ascii=False))
                temporary.replace(self.path)

    def set(self, key, every: int | None, keep=KEEP):
        """every=None la desactiva; las que ya se tomaron siguen anotadas por si se vuelve a activar."""
        with self._changing() as plans:
            old = plans.get(key)
            if every is None:
                if old and old.taken:
                    plans[key] = replace(old, every=-1)
                else:
                    plans.pop(key, None)
            elif not old or old.every != every:
                plans[key] = Plan(every, keep, time.time(), True, old.taken if old else [])
            else:
                plans[key] = replace(old, keep=keep)

    def change(self, key, **values):
        with self._changing() as plans:
            if key in plans:
                plans[key] = replace(plans[key], **values)

    def change_address(self, old, new, others=()):
        with self._changing() as plans:
            for key in [k for k in plans if k[0] == old]:
                plan = plans.pop(key)
                if key[1] not in others:
                    plans[new, key[1]] = plan

    def forget_missing(self, uri, uuids):
        """Se olvidan las máquinas que ya no existen en esa conexión."""
        if any(k[0] == uri and k[1] not in uuids for k in self.all()):
            with self._changing() as plans:
                for key in [k for k in plans if k[0] == uri and k[1] not in uuids]:
                    del plans[key]


def is_on(plan: Plan | None) -> bool:
    return bool(plan) and plan.every >= 0


def _touched(cfg, since) -> bool:
    """Si algún disco cambió después. Cubre lo que se usó con BoxEmu cerrado; de un servidor no se sabe."""
    for disk in cfg.disks:
        try:
            if disk.device == "disk" and disk.source and os.stat(disk.source).st_mtime > since:
                return True
        except OSError:
            pass
    return False


def has_news(plan: Plan, cfg, local=True) -> bool:
    return plan.used or local and _touched(cfg, plan.since)


def due(plan: Plan | None, cfg, *, running: bool, limit: str = "", local=True, now=None) -> bool:
    """Si toca una ya. limit: por qué no se puede con la máquina encendida; entonces espera a que se apague."""
    if not is_on(plan) or plan.every == START or running and limit:
        return False
    now = time.time() if now is None else now
    if 0 <= now - plan.since < plan.every:  # si el reloj retrocedió, no se espera a que vuelva a alcanzarla
        return False
    return running or has_news(plan, cfg, local)


def take(host, plans: Plans, uuid) -> str:
    """Toma una y borra las automáticas que sobren. Devuelve por qué no se pudieron borrar, o vacío."""
    key = host.uri, uuid
    active = host.get(uuid).active
    if active:
        host.require_snapshot_room(uuid)
    name = time.strftime(tr("Automatic %Y-%m-%d %H.%M.%S"))
    created = host.take_snapshot(uuid, name, tr("Taken by BoxEmu"))
    plan = plans.of(key)
    if not plan:  # se eliminó la máquina mientras tanto
        return ""
    taken = [*plan.taken, [name, created]]
    # Después de terminar: tomarla también cambia la fecha de los discos.
    plans.change(key, taken=taken, since=time.time(), used=active)
    exist = {(s.title or s.name, s.created): s.name for s in host.snapshots(uuid)}
    taken = [t for t in taken if tuple(t) in exist]
    problem, left, again = "", taken[:-plan.keep], True
    while left and again:  # borrar una puede permitir borrar otra de la que dependía
        left, before = [], left
        for old in before:
            try:
                host.delete_snapshot(uuid, exist[tuple(old)])
            except Exception as exc:
                problem = str(exc)
                left.append(old)
        again = len(left) < len(before)
    # Borrar también cambia la fecha de los discos.
    plans.change(key, taken=left + taken[-plan.keep:], since=time.time())
    # Si se volvió a una de ellas, libvirt no la borra mientras haya dos caminos que salgan de ella. Se vuelve a intentar con la
    # siguiente, y solo se avisa si se van juntando.
    return problem if len(left) >= SPARE else ""


def before_start(host, plans: Plans, uuid, cfg) -> list[str]:
    """Con la máquina apagada. Un fallo se cuenta, pero no impide iniciarla."""
    key = host.uri, uuid
    plan = plans.of(key)
    if not is_on(plan):
        return []
    warnings = []
    if plan.every == START and has_news(plan, cfg, host.local):
        try:
            problem = take(host, plans, uuid)
            if problem:
                warnings.append(tr("Old automatic snapshots could not be deleted: {problem}", problem=problem))
        except Exception as exc:
            warnings.append(tr("The automatic snapshot could not be taken: {problem}", problem=exc))
    plans.change(key, used=True)
    return warnings
