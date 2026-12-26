"""Qué le pasó a un contenedor: por qué se cerró, su salud, sus procesos y lo que perdería al borrarlo. Sin Qt."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from .i18n import tr, trn

SECRET = re.compile(r"pass|secret|token|key|credential", re.I)
ADDED, CHANGED, DELETED = 1, 0, 2
MOST_FILES = 500
ENGINE_FILES = {"/sbin/docker-init", "/run/podman-init"}  # los pone el motor


@dataclass(frozen=True)
class Diagnosis:
    lines: tuple[tuple[str, str], ...]  # (título, texto)
    problems: tuple[str, ...]
    processes: tuple[tuple[str, ...], ...]  # la primera fila son los títulos
    files: tuple[tuple[int, str], ...]  # (cambio, ruta) fuera de sus volúmenes
    more_files: int = 0


def moment(text: str) -> datetime | None:
    """«2026-01-01T10:00:00.123456789Z» en la hora de este equipo; Docker da el año 1 si no ha ocurrido."""
    found = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d)", text or "")
    return None if not found or found[1].startswith("0001") else datetime.fromisoformat(found[1] + found[2].replace("Z", "+00:00")).astimezone()


def exit_reason(state: dict) -> str:
    code = state.get("ExitCode") or 0
    if state.get("OOMKilled"):
        return tr("The system closed it because it reached its memory limit. Give it more memory in Settings.")
    return {
        0: tr("Its program finished without errors."),
        125: tr("Docker could not start it."),
        126: tr("Its command exists but could not be run: check its permissions or whether the image is for another type of processor."),
        127: tr("Its command does not exist in the image: check how it is written."),
        137: tr("It was closed by force: someone forced it, it took too long to finish or this computer ran out of memory."),
        139: tr("Its program crashed because of an internal error (invalid memory access)."),
        143: tr("It was asked to finish and it did.")}.get(code, tr("Its program ended with error {code}. The log usually says why.", code=code))


def ago(since: datetime, now: datetime | None = None) -> str:
    gone = max(timedelta(), (now or datetime.now().astimezone()) - since)
    minutes = int(gone.total_seconds() // 60)
    if minutes < 1:
        return tr("less than a minute")
    if minutes < 60:
        return trn("{count} minute", "{count} minutes", minutes)
    if minutes < 48 * 60:
        return trn("{count} hour", "{count} hours", minutes // 60)
    return trn("{count} day", "{count} days", minutes // 1440)


def read(info: dict, top: dict | None = None, changes: list | None = None) -> Diagnosis:
    """info: respuesta de inspect; top y changes, las de sus consultas."""
    state, lines, problems = info["State"], [], []
    started, ended = moment(state.get("StartedAt")), moment(state.get("FinishedAt"))
    if state.get("Running"):
        lines.append((tr("Status"), tr("Running for {time}", time=ago(started)) if started else tr("Running")))
    elif not started:
        lines.append((tr("Status"), tr("It has never been started.")))
    else:
        lines.append((tr("Status"), tr("Stopped {time} ago (code {code})", time=ago(ended or started), code=state.get("ExitCode", 0))))
        lines.append((tr("Reason"), exit_reason(state)))
        if state.get("OOMKilled") or state.get("ExitCode") not in (0, 143, None):
            problems.append(exit_reason(state))
    if state.get("Error"):
        lines.append((tr("Error"), state["Error"]))
        problems.append(state["Error"])
    if times := info.get("RestartCount") or 0:
        text = trn("Docker has restarted it {count} time because it closed on its own.",
                   "Docker has restarted it {count} times because it closed on its own.", times)
        lines.append((tr("Restarts"), text))
        problems.append(text)
    lines += _health(state.get("Health"), problems)
    processes = tuple(tuple(row) for row in [(top or {}).get("Titles") or [], *((top or {}).get("Processes") or [])]) if top else ()
    files = sorted(((c["Kind"], c["Path"]) for c in changes or []), key=lambda c: c[1])
    # Una carpeta aparece como cambiada por lo que contiene: basta con lo de dentro.
    paths = [p for _, p in files]
    files = [(kind, path) for n, (kind, path) in enumerate(files)
             if path not in ENGINE_FILES and not (kind == CHANGED and n + 1 < len(paths) and paths[n + 1].startswith(path.rstrip("/") + "/"))]
    return Diagnosis(tuple(lines), tuple(problems), processes, tuple(files[:MOST_FILES]), max(0, len(files) - MOST_FILES))


def _health(health: dict | None, problems) -> list[tuple[str, str]]:
    if not health or health.get("Status") in (None, "none", ""):
        return [(tr("Health"), tr("Its image does not check whether it works well."))]
    last = (health.get("Log") or [{}])[-1]
    said = (last.get("Output") or "").strip()[-600:]
    text = {"healthy": tr("It works well, according to its own check."), "starting": tr("It is still starting: its check has not passed yet."),
            "unhealthy": trn("Its check has failed {count} time in a row.", "Its check has failed {count} times in a row.",
                             health.get("FailingStreak") or 1)}.get(health["Status"], health["Status"])
    if health["Status"] == "unhealthy":
        problems.append(text + (f"\n{said}" if said else ""))
    return [(tr("Health"), text), *([(tr("Last check"), said)] if said else [])]


def inspection_text(info: dict) -> str:
    """Todo lo que sabe Docker, sin contraseñas: se suele copiar para pedir ayuda."""
    def hide(pair):
        name, equal, value = pair.partition("=")
        return f"{name}=••••" if equal and value and SECRET.search(name) else pair
    info = json.loads(json.dumps(info))
    config = info.get("Config") or {}
    config["Env"] = [hide(e) for e in config.get("Env") or []]
    return json.dumps(info, indent=2, ensure_ascii=False)
