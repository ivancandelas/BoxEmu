"""Envío de archivos del equipo a la máquina, por el agente de SPICE."""
from __future__ import annotations

from functools import partial

from gi.repository import Gio
from PySide6.QtCore import QObject, QTimer, Signal

from .i18n import tr
from .ui.spice_screen import Spice, on_signal


class FileTransfers(QObject):
    progress = Signal(str, int)  # nombre y porcentaje
    finished = Signal(str)       # error, o vacío si llegaron todos

    def __init__(self, session):
        super().__init__()
        self.main = self._cancel = None
        self._wait = QTimer(self, singleShot=True, interval=30000, timeout=self._give_up)
        on_signal(session, "channel-new", self._channel)

    @property
    def busy(self) -> bool:
        return self._wait.isActive()

    def _channel(self, _session, channel):
        if isinstance(channel, Spice.MainChannel):
            self.main = channel
            on_signal(channel, "new-file-transfer", self._started)

    def _started(self, _channel, task):
        on_signal(task, "notify::progress", self._advanced)

    def _advanced(self, task, _spec):
        done = task.get_progress()
        if done > 0:  # el primer aviso es solo el inicio
            self._wait.start()
            self.progress.emit(task.get_filename() or "", int(done * 100))

    def _give_up(self):
        """El agente dejó de contestar; puede que tampoco avise al cancelar, así que no se espera."""
        cancel, self._cancel = self._cancel, None
        cancel.cancel()
        self.finished.emit(tr("the machine does not answer. Log in to it and try again."))

    def send(self, paths) -> bool:
        """False si la máquina no tiene el agente."""
        if self.main is None or not self.main.get_property("agent-connected"):
            return False
        self._cancel = Gio.Cancellable()
        self._wait.start()
        # Sin función de avance: su enlace para Python se libera antes de tiempo. Para eso está la señal.
        self.main.file_copy_async([Gio.File.new_for_path(p) for p in paths], Gio.FileCopyFlags.NONE, self._cancel, None,
                                  None, partial(self._done, self._cancel))
        return True

    def _done(self, cancel, channel, result, *_):
        if cancel is not self._cancel:
            return  # ya se dio por perdido
        self._wait.stop()
        try:
            channel.file_copy_finish(result)
            self.finished.emit("")
        except Exception as exc:  # GLib.Error
            self.finished.emit(getattr(exc, "message", str(exc)))
