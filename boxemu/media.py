"""Discos, ISO, imágenes y volúmenes de todas las conexiones. Sin Qt.

Antes de borrar se vuelve a consultar el uso en todas ellas: una máquina de otra
conexión puede tener el mismo archivo.
"""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace

from .backend import BackendError
from .containers import is_container_uri
from .i18n import tr
from .proxmox import is_proxmox

DISK, ISO, IMAGE, VOLUME, PLACE = "disk", "iso", "image", "volume", "place"


@dataclass(frozen=True)
class Medium:
    kind: str
    uri: str
    id: str  # ruta, etiqueta o identificador de imagen, o nombre de volumen
    name: str
    place: str  # pool o motor
    size: int  # bytes ocupados; -1 = no se sabe
    capacity: int = 0  # bytes; en una ubicación, los libres
    format: str = ""
    used_by: tuple[str, ...] = ()
    blocked: str = ""  # por qué no se puede tocar
    spare: str = ""  # la máquina que lo conserva sin tenerlo conectado
    grows: bool = True  # si se puede agrandar
    drive: str = ""  # ubicaciones: las que tienen el mismo comparten el espacio libre

    @property
    def key(self):
        return self.kind, self.uri, self.id


def _apart(uri) -> bool:
    """Lo suyo no son archivos de este equipo: ninguna otra conexión puede estar usándolo."""
    return is_container_uri(uri) or is_proxmox(uri)


def collect(hosts, partial=None) -> tuple[list[Medium], list[str]]:
    """(medios, problemas) de las conexiones que los tienen, preguntando a todas a la vez.

    partial recibe lo mismo con lo que haya cada vez que contesta una, para no esperar a la más lenta.
    """
    def ask(host):
        try:
            return ((host.media() if hasattr(host, "media") else []) + (host.places() if hasattr(host, "places") else []),
                    host.disk_users() if hasattr(host, "disk_users") else {}, "")
        except Exception as exc:  # una conexión caída no oculta las demás
            return [], {}, f"{host.uri}: {exc}"
    if not hosts:
        return [], []
    answers = {}
    with ThreadPoolExecutor(len(hosts)) as pool:
        asked = {pool.submit(ask, host): n for n, host in enumerate(hosts)}
        for one in as_completed(asked):
            answers[asked[one]] = one.result()
            if partial and len(answers) < len(hosts):
                partial(_merge([answers[n] for n in sorted(answers)]))
    return _merge([answers[n] for n in sorted(answers)])


def _merge(answers) -> tuple[list[Medium], list[str]]:
    found = [m for items, _, _ in answers for m in items]
    problems = [p for _, _, p in answers if p]
    users: dict[str, set] = {}
    for _, known, _ in answers:
        for path, names in known.items():
            users.setdefault(path, set()).update(names)
    shared = lambda m: m.kind in (DISK, ISO) and not _apart(m.uri)
    for m in found:
        if shared(m):
            users.setdefault(m.id, set()).update(m.used_by)
    unique, seen = [], set()
    # VirtualBox lleva su propio registro de discos: los suyos los borra él, aunque estén en una carpeta de libvirt.
    for m in sorted(found, key=lambda m: not m.uri.startswith("vbox:")):
        if shared(m):
            if m.id in seen:
                continue  # la misma carpeta, vista desde dos conexiones
            seen.add(m.id)
            loose = users.get(os.path.realpath(m.id), set())
            m = replace(m, used_by=tuple(sorted(users[m.id] | loose)))
        unique.append(m)
    return sorted(unique, key=lambda m: m.name.lower()), problems


def _host(hosts, uri):
    return next(h for h in hosts if h.uri == uri)


def delete(hosts, items: list[Medium]) -> list[str]:
    """Borra lo que siga libre; devuelve los que no se pudieron borrar y por qué."""
    current, problems = collect(hosts)
    local = [p for p in problems if not any(_apart(h.uri) and p.startswith(f"{h.uri}: ") for h in hosts)]
    if local and any(not _apart(m.uri) for m in items):
        raise BackendError(tr("Usage cannot be checked on all connections, so nothing was deleted.\n\n")
                           + "\n".join(local))
    now, failed = {m.key: m for m in current}, []
    for item in items:
        m = now.get(item.key)
        if not m:
            continue  # ya no está
        if m.used_by:
            failed.append(tr("{name}: used by {names}.", name=m.name, names=", ".join(m.used_by)))
            continue
        if m.blocked:
            failed.append(f"{m.name}: {m.blocked}")
            continue
        try:
            _host(hosts, m.uri).delete_medium(m.kind, m.id)
        except Exception as exc:  # se informa al final, junto con los demás
            failed.append(f"{m.name}: {exc}")
    return failed


def resize(hosts, item: Medium, gib: int):
    _host(hosts, item.uri).resize_disk(item.id, gib)
