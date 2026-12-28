"""Papelera: máquinas y contenedores ocultos que siguen intactos hasta vaciarla. Sin Qt.

Solo se anota cuáles son; nada cambia en libvirt ni en Docker, así que recuperar es inmediato.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path


def default_path() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share", "boxemu/trash.json")


@dataclass(frozen=True)
class Trashed:
    uri: str
    uuid: str
    name: str
    kind: str
    is_container: bool
    when: float

    @property
    def key(self):
        return self.uri, self.uuid


class Trash:
    def __init__(self, path: Path | None = None):
        """Sin ruta, solo dura mientras viva el objeto."""
        self.path = path
        self.items: dict[tuple, Trashed] = {}
        try:
            for data in json.loads(path.read_text()) if path else ():
                item = Trashed(**data)
                self.items[item.key] = item
        except (OSError, ValueError, TypeError):
            pass  # no existe o está dañada: se vuelve a mostrar todo, que es lo seguro

    def _save(self):
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps([asdict(i) for i in self.items.values()], ensure_ascii=False))
            temporary.replace(self.path)

    def put(self, vms):
        for vm in vms:
            self.items[vm.key] = Trashed(vm.uri, vm.uuid, vm.name, vm.kind, vm.is_container, time.time())
        self._save()

    def restore(self, keys):
        if any([self.items.pop(k, None) for k in keys]):
            self._save()

    def change_address(self, old, new, others=()):
        moved = [i if i.uri != old else replace(i, uri=new) for i in self.items.values() if i.uri != old or i.uuid not in others]
        self.items = {i.key: i for i in moved}
        self._save()

    def visible(self, uri, vms) -> list:
        """Lo que debe verse de una conexión recién consultada.

        Lo que alguien encendió sale solo de la papelera, y se olvida lo que ya no existe.
        """
        found = {v.key: v for v in vms}
        self.restore([k for k in self.items if k[0] == uri and (k not in found or found[k].active)])
        return [v for v in vms if v.key not in self.items]
