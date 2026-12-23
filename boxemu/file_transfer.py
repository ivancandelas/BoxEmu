"""Envío de archivos del equipo a la máquina, por el agente de SPICE."""
from __future__ import annotations

import os
import shutil
import tempfile
import threading
import zipfile
from functools import partial
from pathlib import Path

from gi.repository import Gio
from PySide6.QtCore import QObject, QTimer, Signal

from .i18n import tr
from .ui.spice_screen import Spice, on_signal
from .ui.tasks import run_async

TEMP = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "boxemu"  # /tmp puede estar en memoria


class Cancelled(Exception):
    pass


def pack(folder: Path, target: Path, stop: threading.Event):
    """El agente solo recibe archivos sueltos: la carpeta viaja en un .zip."""
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=1, strict_timestamps=False) as out:
        for place, folders, files in os.walk(folder):
            place = Path(place)
            if not folders and not files:
                out.write(place, place.relative_to(folder.parent))  # también las vacías
            for name in files:
                path = place / name
                if not path.is_file():
                    continue  # enlaces rotos, tuberías…
                info = zipfile.ZipInfo.from_file(path, path.relative_to(folder.parent), strict_timestamps=False)
                info.compress_type = zipfile.ZIP_DEFLATED
                with path.open("rb") as source, out.open(info, "w", force_zip64=True) as sink:
                    while data := source.read(1 << 20):
                        if stop.is_set():
                            raise Cancelled
                        sink.write(data)
            if stop.is_set():
                raise Cancelled


class FileTransfers(QObject):
    progress = Signal(str, int)  # qué se envía y porcentaje; -1 mientras se prepara
    finished = Signal(str)       # error, o vacío si llegaron todos
    cancelled = Signal()

    def __init__(self, session):
        super().__init__()
        self.main = self._cancel = self._temp = None
        self._stop = threading.Event()
        self._queue: list[list[str]] = []
        self._tasks, self._total, self._label, self._reason = {}, 0, "", ""
        self._wait = QTimer(self, singleShot=True, interval=30000, timeout=self._give_up)
        on_signal(session, "channel-new", self._channel)

    @property
    def busy(self) -> bool:
        return self._cancel is not None

    def _channel(self, _session, channel):
        if isinstance(channel, Spice.MainChannel):
            self.main = channel
            on_signal(channel, "new-file-transfer", self._started)

    def _started(self, _channel, task):
        self._tasks[task] = 0
        on_signal(task, "notify::progress", self._advanced)
        on_signal(task, "finished", self._failed)

    def _failed(self, _task, error):
        """El resultado del envío solo cuenta cuántos fallaron; el motivo viene aquí."""
        if error:
            text = getattr(error, "message", str(error))
            self._reason = tr("the machine is locked. Unlock it and try again.") if "locked" in text else text

    def _advanced(self, task, _spec):
        done = task.get_transferred_bytes()
        if done > 0 and task in self._tasks:  # el primer aviso es solo el inicio
            self._tasks[task] = done
            self._wait.start()
            self.progress.emit(self._label, min(100, sum(self._tasks.values()) * 100 // max(1, self._total)))

    def _ready(self) -> bool:
        return self.main is not None and bool(self.main.get_property("agent-connected"))

    def send(self, paths) -> bool:
        """False si la máquina no tiene el agente. Si ya hay un envío, espera su turno."""
        if not self._ready():
            return False
        self._queue.append([str(p) for p in paths])
        if not self.busy:
            self._next()
        return True

    def _next(self):
        paths = [Path(p) for p in self._queue.pop(0)]
        cancel = self._cancel = Gio.Cancellable()
        self._stop = stop = threading.Event()
        self._tasks, self._total, self._reason = {}, 0, ""
        self._label = paths[0].name if len(paths) == 1 else tr("{n} items", n=len(paths))
        if not any(p.is_dir() for p in paths):
            return self._copy(paths)
        self.progress.emit(self._label, -1)
        TEMP.mkdir(parents=True, exist_ok=True)
        temp = self._temp = Path(tempfile.mkdtemp(prefix="envio-", dir=TEMP))

        def prepare():
            try:
                ready = []
                for i, path in enumerate(paths):
                    if path.is_dir():
                        (temp / str(i)).mkdir()
                        path, folder = temp / str(i) / f"{path.name or 'files'}.zip", path
                        pack(folder, path, stop)
                    ready.append(path)
                return ready
            except BaseException:
                shutil.rmtree(temp, ignore_errors=True)
                raise
        run_async(prepare, lambda ready: self._copy(ready) if cancel is self._cancel else
                  shutil.rmtree(temp, ignore_errors=True),
                  lambda exc: self._end(str(exc)) if cancel is self._cancel else None)

    def _copy(self, paths):
        if not self._ready():
            return self._give_up()
        try:
            self._total = sum(p.stat().st_size for p in paths)
        except OSError as exc:
            return self._end(str(exc))
        self._wait.start()
        self.progress.emit(self._label, 0)
        # Sin función de avance: su enlace para Python se libera antes de tiempo. Para eso está la señal.
        self.main.file_copy_async([Gio.File.new_for_path(str(p)) for p in paths], Gio.FileCopyFlags.NONE,
                                  self._cancel, None, None, partial(self._done, self._cancel))

    def _drop(self):
        self._wait.stop()
        self._cancel = None
        self._tasks = {}
        if self._temp:
            shutil.rmtree(self._temp, ignore_errors=True)
            self._temp = None

    def _end(self, error):
        self._drop()
        if error:
            self._queue.clear()
        if self._queue:
            self._next()
        else:
            self.finished.emit(error)

    def cancel(self):
        """No espera a la máquina: puede que el agente tampoco conteste a esto."""
        if self.busy:
            self._stop.set()
            cancel = self._cancel
            self._queue.clear()
            self._drop()
            cancel.cancel()
            self.cancelled.emit()

    def _give_up(self):
        cancel = self._cancel
        self._end(tr("the machine does not answer. Log in to it and try again."))
        cancel.cancel()

    def _done(self, cancel, channel, result, *_):
        if cancel is not self._cancel:
            return  # se canceló o ya se dio por perdido
        try:
            channel.file_copy_finish(result)
            self._end("")
        except Exception as exc:  # GLib.Error
            text = getattr(exc, "message", str(exc))
            # el motivo llega después
            QTimer.singleShot(200, lambda: self._end(self._reason or text) if cancel is self._cancel else None)
