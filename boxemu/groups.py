"""Grupos de la persona: mezclan máquinas de cualquier conexión y contenedores sueltos. Sin Qt.

Los guarda BoxEmu, sin cambiar nada en libvirt, VirtualBox ni Docker. Una máquina que nunca se movió conserva el grupo que
traía de VirtualBox o de una versión anterior. Los contenedores de Compose siguen en su proyecto.
"""
from __future__ import annotations

import json
from pathlib import Path

from .external import LOOSE
from .i18n import tr


def _key(vm) -> tuple[str, str]:
    """Un contenedor cambia de identificador cada vez que se vuelve a crear; su nombre, no."""
    return vm.uri, vm.name if vm.is_container else vm.uuid


class Groups:
    def __init__(self, path: Path | None = None):
        """Sin ruta, solo dura mientras viva el objeto."""
        self.path = path
        self.names: list[str] = []  # también los vacíos
        self._where: dict[tuple[str, str], str] = {}  # vacío: se sacó de su grupo
        try:
            data = json.loads(path.read_text()) if path else {"names": [], "machines": []}
            self.names = [str(name) for name in data["names"]]
            self._where = {(str(uri), str(who)): str(name) for uri, who, name in data["machines"]}
        except (OSError, ValueError, TypeError, KeyError):
            pass  # no existe o está dañado: se ven sin agrupar

    def _save(self):
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps({"names": self.names, "machines": [[*k, v] for k, v in self._where.items()]},
                                            ensure_ascii=False))
            temporary.replace(self.path)

    def of(self, vm) -> tuple[str, str]:
        """(ámbito, nombre). El ámbito es la conexión en los proyectos de Compose, y vacío en los de la persona."""
        if vm.is_container and vm.group:
            return vm.uri, vm.group
        return "", self._where.get(_key(vm), "" if vm.is_container else vm.group)

    def why_not(self, vms) -> str:
        """Por qué no se pueden cambiar de grupo, o vacío si se puede."""
        if any(getattr(vm, "pod", "") for vm in vms):
            return tr("The containers of a pod cannot be moved.")
        if any(vm.is_container and vm.group for vm in vms):
            return tr("Compose decides the group of its containers, so they cannot be moved.")
        if any(vm.uri == LOOSE for vm in vms):
            return tr("QEMU processes started outside BoxEmu disappear when they end, so they cannot be grouped.")
        return ""

    def add(self, name):
        if name not in self.names:
            self.names.append(name)
            self._save()

    def move(self, vms, name):
        """Con nombre vacío, fuera de los grupos. Devuelve lo que necesita put_back()."""
        before = [(_key(vm), self._where.get(_key(vm))) for vm in vms], list(self.names)
        for vm in vms:
            if name or vm.group:
                self._where[_key(vm)] = name
            else:
                self._where.pop(_key(vm), None)
        if name and name not in self.names:
            self.names.append(name)
        self._save()
        return before

    def put_back(self, before):
        places, names = before
        for key, old in places:
            if old is None:
                self._where.pop(key, None)
            else:
                self._where[key] = old
        used = set(self._where.values())
        self.names = [n for n in self.names if n in names or n in used]
        self._save()

    def rename(self, old, name, vms):
        """vms: las que se ven en él."""
        self.names = list(dict.fromkeys(name if n == old else n for n in self.names if name or n != old))
        self._where = {k: name if v == old else v for k, v in self._where.items() if name or v != old}
        self.move(vms, name)

    def change_address(self, old, new, others=()):
        """La conexión tiene otra dirección. others: las que ya no son la misma máquina."""
        self._where = {(new if k[0] == old else k[0], k[1]): v for k, v in self._where.items() if k[0] != old or k[1] not in others}
        self._save()

    def remove(self, name, vms):
        """Deshace el grupo; sus máquinas quedan sueltas."""
        self.rename(name, "", vms)
