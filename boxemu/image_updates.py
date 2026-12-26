"""Qué contenedores tienen una imagen más nueva en su registro. Sin Qt. Solo se consulta cuando la persona lo pide."""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from .backend import explain
from .i18n import tr
from .recipes import split_image

NEW, SAME, LOCAL, UNKNOWN = "new", "same", "local", "unknown"
AT_ONCE = 6


@dataclass(frozen=True)
class Status:
    vm: object
    image: str
    state: str
    text: str


def _image_of(host, vm) -> str:
    """Cuando su etiqueta pasó a otra imagen, la lista de Docker solo da el identificador."""
    if re.fullmatch(r"(sha256:)?[0-9a-f]{12,64}", vm.image):
        return host.configuration_image(vm.uuid)
    return vm.image


def compare(host, image: str) -> tuple[str, str]:
    """(estado, explicación) de una etiqueta."""
    if "@" in image or re.fullmatch(r"(sha256:)?[0-9a-f]{12,64}", image):
        return LOCAL, tr("It is fixed to an exact image.")
    details = host.image_details(image)
    if details is None:
        return NEW, tr("Its image is no longer on this computer.")
    digests = {d.partition("@")[2] for d in details.get("RepoDigests") or []}
    if not digests:
        return LOCAL, tr("It was built on this computer.")
    try:
        published = host.published_digest(image)
    except Exception as exc:  # sin red, privada o retirada: las demás siguen
        return UNKNOWN, explain(exc)
    return (SAME, tr("Up to date.")) if published in digests else (NEW, tr("There is a new image."))


def check(hosts, visible=lambda uri, vms: vms) -> list[Status]:
    """De los contenedores de estos motores, sin los que visible() quite (los de la papelera); cada imagen se consulta una vez."""
    found = []
    for host in hosts:
        ids = {c["Id"]: c.get("ImageID") for c in json.loads(host._call("GET", "/containers/json", all=1))}
        mine = [(vm, _image_of(host, vm)) for vm in visible(host.uri, host.list_vms())]
        images = sorted({image for _, image in mine})
        with ThreadPoolExecutor(AT_ONCE) as pool:
            states = dict(zip(images, pool.map(lambda i: (*compare(host, i), (host.image_details(i) or {}).get("Id")), images)))
        for vm, image in mine:
            state, text, current = states[image]
            if state in (SAME, UNKNOWN, LOCAL) and current and "@" not in image and ids.get(vm.uuid) not in (None, current):
                state, text = NEW, tr("The new image is already downloaded.")
            found.append(Status(vm, image, state, text))
    order = [NEW, UNKNOWN, LOCAL, SAME]
    return sorted(found, key=lambda s: (order.index(s.state), s.vm.group, s.vm.name.lower()))


def is_database_jump(old: str, new: str) -> bool:
    """Otra versión principal de una base de datos: suele no abrir los datos de la anterior."""
    from .recipes import recipe_for
    recipe, (a, x), (b, y) = recipe_for(new), split_image(old), split_image(new)
    major = lambda tag: (re.match(r"\d+", tag or "") or [""])[0]
    return bool(recipe and recipe.database and a == b and major(x) != major(y))
