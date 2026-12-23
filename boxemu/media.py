"""Discos, ISO, imágenes y volúmenes de todas las conexiones. Sin Qt.

Antes de borrar se vuelve a consultar el uso en todas ellas: una máquina de otra
conexión puede tener el mismo archivo.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, replace

from .backend import BackendError
from .containers import is_container_uri
from .i18n import tr

DISK, ISO, IMAGE, VOLUME = "disk", "iso", "image", "volume"


@dataclass(frozen=True)
class Medium:
    kind: str
    uri: str
    id: str  # ruta, etiqueta o identificador de imagen, o nombre de volumen
    name: str
    place: str  # pool o motor
    size: int  # bytes ocupados; -1 = no se sabe
    capacity: int = 0  # bytes, solo discos
    format: str = ""
    used_by: tuple[str, ...] = ()

    @property
    def key(self):
        return self.kind, self.uri, self.id


def collect(hosts) -> tuple[list[Medium], list[str]]:
    """(medios, problemas) de las conexiones que los tienen."""
    found, problems, users = [], [], {}
    for host in hosts:
        try:
            if hasattr(host, "media"):
                found += host.media()
            elif hasattr(host, "disk_users"):
                users |= host.disk_users()
        except Exception as exc:  # una conexión caída no oculta las demás
            problems.append(f"{host.uri}: {exc}")
    for m in found:
        if m.kind in (DISK, ISO):
            users.setdefault(m.id, set()).update(m.used_by)
    unique, seen = [], set()
    for m in found:
        if m.kind in (DISK, ISO):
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
    if problems and any(not is_container_uri(m.uri) for m in items):
        raise BackendError(tr("Usage cannot be checked on all connections, so nothing was deleted.\n\n")
                           + "\n".join(problems))
    now, failed = {m.key: m for m in current}, []
    for item in items:
        m = now.get(item.key)
        if not m:
            continue  # ya no está
        if m.used_by:
            failed.append(tr("{name}: used by {names}.", name=m.name, names=", ".join(m.used_by)))
            continue
        try:
            _host(hosts, m.uri).delete_medium(m.kind, m.id)
        except Exception as exc:  # se informa al final, junto con los demás
            failed.append(f"{m.name}: {exc}")
    return failed


def resize(hosts, item: Medium, gib: int):
    _host(hosts, item.uri).resize_disk(item.id, gib)
