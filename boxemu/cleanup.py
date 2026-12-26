"""Lo que se puede borrar de Docker o Podman para recuperar espacio. Sin Qt. No decide nada: da la lista y borra lo elegido."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import quote

from .backend import explain
from .diagnosis import moment
from .i18n import tr

CACHE, UNTAGGED, IMAGE, VOLUME, NETWORK = "cache", "untagged", "image", "volume", "network"
OLD, ALL = "old", "all"
WEEK = timedelta(days=7)


@dataclass(frozen=True)
class Item:
    uri: str
    kind: str
    id: str
    name: str
    size: int = -1  # -1: no se sabe
    detail: str = ""


def find(host, now: datetime | None = None) -> list[Item]:
    """Solo lo que ningún contenedor usa, ni siquiera detenido. Tarda: Docker mide cada volumen."""
    data = json.loads(host._call("GET", "/system/df", 180))
    found, now = [], now or datetime.now().astimezone()
    used = {c.get("ImageID") for c in json.loads(host._call("GET", "/containers/json", all=1))}
    cache = [c for c in data.get("BuildCache") or [] if not c.get("InUse") and not c.get("Shared")]
    old = [c for c in cache if (moment(c.get("LastUsedAt") or c.get("CreatedAt")) or now) < now - WEEK]
    for which, items, name in ((OLD, old, tr("Not used for a week")), (ALL, cache, tr("All of it"))):
        if items:
            found.append(Item(host.uri, CACHE, which, name, sum(c.get("Size", 0) for c in items)))
    for i in data.get("Images") or []:
        if i["Id"] in used or i.get("Containers", 0) > 0:
            continue
        size = i.get("Size", 0) - max(0, i.get("SharedSize", 0))  # lo que comparte con otra no se recupera
        tags = [t for t in i.get("RepoTags") or [] if "<none>" not in t]
        if not tags:
            source = ((i.get("RepoDigests") or [""])[0] or "").partition("@")[0]
            found.append(Item(host.uri, UNTAGGED, i["Id"], i["Id"].partition(":")[2][:12], size, "" if "<none>" in source else source))
        for tag in tags:
            found.append(Item(host.uri, IMAGE, tag, tag, size if len(tags) == 1 else -1))
    for v in data.get("Volumes") or []:
        usage = v.get("UsageData") or {}
        if usage.get("RefCount", 0) == 0:
            labels = v.get("Labels") or {}
            project = labels.get("com.docker.compose.project", "")
            anonymous = "com.docker.volume.anonymous" in labels or len(v["Name"]) == 64
            found.append(Item(host.uri, VOLUME, v["Name"], v["Name"], usage.get("Size", -1),
                              tr("Project “{name}”", name=project) if project else tr("Unnamed") if anonymous else ""))
    for n in host.network_list():
        if not n.used_by and not n.builtin and n.name != "ingress":
            found.append(Item(host.uri, NETWORK, n.id, n.name))
    return found


def delete(host, items) -> tuple[list[Item], list[str]]:
    """(borrado, problemas). Sin forzar: Docker se niega si algo empezó a usarse mientras tanto."""
    done, problems = [], []
    whole = any(i.kind == CACHE and i.id == ALL for i in items)
    for item in items:
        try:
            if item.kind == CACHE:
                if item.id == ALL or not whole:
                    query = {"all": "true"} if item.id == ALL else {"all": "true", "filters": json.dumps({"until": ["168h"]})}
                    host._call("POST", "/build/prune", 600, **query)
            elif item.kind == NETWORK:
                host.delete_network(item.id)
            else:
                host._call("DELETE", f"/{'volumes' if item.kind == VOLUME else 'images'}/{quote(item.id)}", 300)
            done.append(item)
        except Exception as exc:  # los demás se borran igual
            problems.append(f"{item.name}: {explain(exc)}")
    return done, problems
