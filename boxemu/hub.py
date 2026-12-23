"""Búsqueda de imágenes en Docker Hub. Solo se envía lo que se escribe en el buscador."""
from __future__ import annotations

import json
import platform
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import quote

from .backend import BackendError
from .i18n import tr
from .recipes import recipe_for

ARCH = {"x86_64": "amd64", "AMD64": "amd64", "aarch64": "arm64"}.get(platform.machine(), platform.machine())


@dataclass(frozen=True)
class Found:
    name: str
    official: bool
    stars: int
    description: str


@dataclass(frozen=True)
class Tag:
    name: str
    size: int  # bytes por descargar, para este equipo


def parse_search(data) -> list[Found]:
    found = [Found(r["name"].removeprefix("docker.io/").removeprefix("library/"), bool(r.get("is_official")),
                   r.get("star_count") or 0, r.get("description") or "") for r in data]
    return sorted(found, key=lambda f: (not f.official, -f.stars))


def parse_tags(data, arch=ARCH) -> list[Tag]:
    found = []
    for tag in data.get("results") or []:
        match = next((i for i in tag.get("images") or [] if i.get("architecture") == arch
                      and i.get("os") == "linux"), None)
        if match:  # las que no son para este equipo no servirían
            found.append(Tag(tag["name"], match.get("size") or 0))
    return found


def suggest_tag(name: str, tags: list[Tag]) -> str:
    """Una versión fija si la conocemos; si no, la que publica el autor por defecto."""
    names, recipe = [t.name for t in tags], recipe_for(name)
    if recipe:
        return recipe.tag
    return "latest" if "latest" in names or not names else names[0]


def tags(name: str) -> list[Tag]:
    path = name if "/" in name else f"library/{name}"
    url = f"https://hub.docker.com/v2/repositories/{quote(path)}/tags?page_size=100&ordering=last_updated"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "BoxEmu"}),
                                    timeout=15) as answer:
            return parse_tags(json.load(answer))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise BackendError(tr("Could not look up the versions: {exc}", exc=exc)) from None
