"""Entiende un «docker run …» copiado de una página. Sin Qt. Lo que no entiende lo dice, en vez de callarlo."""
from __future__ import annotations

import os
import re
import shlex
from dataclasses import replace
from pathlib import Path

from .backend import BackendError
from .i18n import tr
from .recipes import NVIDIA, RESTART, Mount, NewContainer, Port, suggest_name

# Abreviaturas con valor; las que no llevan valor van en FLAGS.
SHORT = {"-p": "--publish", "-v": "--volume", "-e": "--env", "-m": "--memory", "-u": "--user", "-h": "--hostname", "-w": "--workdir",
         "-l": "--label", "--net": "--network", "-c": "--cpu-shares", "-a": "--attach"}
FLAGS = {"-d", "--detach", "-i", "--interactive", "-t", "--tty", "--rm", "--init", "--privileged", "-P", "--publish-all", "--read-only",
         "--no-healthcheck", "-q", "--quiet", "--oom-kill-disable", "--sig-proxy", "--disable-content-trust"}
SILENT = {"-d", "--detach", "-q", "--quiet", "--pull", "--platform", "--sig-proxy", "--disable-content-trust", "--attach"}
UNITS = {"": 1, "b": 1, "k": 2**10, "m": 2**20, "g": 2**30, "t": 2**40}


def _mib(text) -> int | None:
    found = re.fullmatch(r"(\d+(?:\.\d+)?)([bkmgt]?)b?", text.lower())
    return max(1, round(float(found[1]) * UNITS[found[2]] / 2**20)) if found else None


def _words(text) -> list[str]:
    text = re.sub(r"[\\^`][ \t]*\r?\n", " ", text.strip().lstrip("$# "))
    home = str(Path.home())
    text = re.sub(r"\$\{?HOME\}?", lambda _: home, text)
    try:
        words = shlex.split(text, comments=False)
    except ValueError:
        raise BackendError(tr("The command has an unclosed quote.")) from None
    while words and (words[0] == "sudo" or re.fullmatch(r"\w+=.*", words[0])):
        words.pop(0)
    start = next((n for n, w in enumerate(words[:4]) if w in ("run", "create")), None)
    if start is None or os.path.basename(words[0]) not in ("docker", "podman"):
        raise BackendError(tr("Paste a command that starts with “docker run”."))
    return words[start + 1:]


def parse(text: str, names=()) -> tuple[NewContainer, list[str]]:
    """(lo que pide, lo que no se pudo aplicar)"""
    words, given, ignored = _words(text), [], []
    while words and words[0].startswith("-") and words[0] != "-":
        word = words.pop(0)
        if word == "--":
            break
        name, equal, value = word.partition("=")
        if not word.startswith("--") and len(word) > 2 and word[:2] not in SHORT:  # -it, -dp 80:80
            words[:0] = ["-" + letter for letter in word[1:]]
            continue
        if not word.startswith("--") and len(word) > 2:  # -p80:80
            name, equal, value = word[:2], "=", word[2:].lstrip("=")
        if name in FLAGS:
            value = value or "true"
        elif not equal:
            if not words:
                raise BackendError(tr("The value of {name} is missing.", name=name))
            value = words.pop(0)
        given.append((SHORT.get(name, name), value))
    if not words:
        raise BackendError(tr("The image is missing at the end of the command."))
    image, command = words[0], shlex.join(words[1:])
    spec = NewContainer("", image, command=command)
    name = next((v for k, v in given if k == "--name"), "") or suggest_name(image, names)
    for key, value in given:
        if value == "false" and key in FLAGS:
            continue
        change = _apply(replace(spec, name=name), key, value)
        if change is None:
            if key not in SILENT:
                ignored.append(key if key in FLAGS else f"{key} {value}")
        else:
            spec = replace(spec, **change)
    return replace(spec, name=name), ignored


def _apply(spec: NewContainer, key, value) -> dict | None:
    """Los campos que cambian, o None si no se admite."""
    if key == "--name":
        return {}
    if key == "--publish":
        port = _port(value)
        return port and {"ports": (*spec.ports, port)}
    if key in ("--volume", "--mount"):
        mount = _volume(value, spec) if key == "--volume" else _mount(value)
        return mount and {"mounts": (*spec.mounts, mount)}
    if key == "--env":
        name, equal, text = value.partition("=")
        return {"env": (*spec.env, (name, text if equal else os.environ.get(name, "")))}
    if key == "--label":
        name, _, text = value.partition("=")
        return {"labels": (*spec.labels, (name, text))}
    if key in ("--memory", "--shm-size"):
        size = _mib(value)
        return size and {"memory" if key == "--memory" else "shm": size}
    if key == "--cpus":
        return {"cpus": float(value)} if re.fullmatch(r"\d*\.?\d+", value) else None
    if key == "--restart":
        return {"restart": value.partition(":")[0]} if value.partition(":")[0] in RESTART else None
    if key == "--gpus":
        return {"gpu": NVIDIA} if value.strip("\"'") == "all" else None
    if key in ("--init", "--privileged"):
        return {key[2:]: True}
    if key in ("-t", "--tty"):
        return {"tty": True}
    if key in ("-i", "--interactive"):
        return {}
    many = {"--device": "devices", "--cap-add": "caps", "--add-host": "hosts"}
    if key in many:
        return {many[key]: (*getattr(spec, many[key]), value)}
    one = {"--network": "network", "--user": "user", "--hostname": "hostname", "--health-cmd": "health", "--entrypoint": "entrypoint",
           "--workdir": "workdir"}
    return {one[key]: value} if key in one else None


def _port(text) -> Port | None:
    found = re.fullmatch(r"(?:(\[[0-9a-fA-F:]+\]|[\d.]+):)?(?:(\d*):)?(\d+)(?:/(tcp|udp))?", text)
    if not found:
        return None  # un intervalo de puertos u otra cosa
    ip, host, inner, proto = found.groups()
    if ip and "." not in ip and "[" not in ip:  # «8080:80» también encaja como «dirección:puerto»
        ip, host = None, ip
    return Port(int(host or inner), int(inner), proto or "tcp", (ip or "").strip("[]") in ("127.0.0.1", "::1"))


def _source(text) -> str:
    """Carpeta completa o nombre de volumen; vacío si es relativa, porque no se sabe a qué carpeta."""
    text = os.path.expanduser(text)
    return "" if text.startswith(".") or "$" in text or ("/" in text and not text.startswith("/")) else text


def _volume(text, spec) -> Mount | None:
    parts = text.split(":")
    if len(parts) == 1:  # sin origen: uno con nombre, para que no se pierda
        return Mount(f"{spec.name}_{re.sub(r'[^a-zA-Z0-9]+', '_', parts[0]).strip('_')}", parts[0]) if parts[0].startswith("/") else None
    source = _source(parts[0])
    return Mount(source, parts[1], "ro" in (parts[2].split(",") if len(parts) > 2 else ())) if source and parts[1].startswith("/") else None


def _mount(text) -> Mount | None:
    found = dict((p.partition("=")[0], p.partition("=")[2]) for p in text.split(","))
    source, target = _source(found.get("source") or found.get("src") or ""), found.get("target") or found.get("destination") or found.get("dst")
    if found.get("type", "volume") not in ("bind", "volume") or not source or not target:
        return None
    return Mount(source, target, any(k in found and found[k] != "false" for k in ("readonly", "ro")))
