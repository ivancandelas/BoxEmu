"""Ejecución de llamadas bloqueantes fuera del hilo de la interfaz."""
import threading

from PySide6.QtCore import QObject, Qt, Signal


class _Dispatcher(QObject):
    call = Signal(object)

    def __init__(self):
        super().__init__()
        self.call.connect(self._run, Qt.QueuedConnection)

    def _run(self, fn):
        fn()


_dispatcher = None


def _send(dispatcher, fn):
    try:
        dispatcher.call.emit(fn)
    except RuntimeError:  # BoxEmu se cerró mientras el trabajo seguía: ya no hay a quién avisar
        pass


def on_ui(fn):
    """Ejecuta fn en el hilo de la interfaz, desde un trabajo en curso."""
    if _dispatcher:
        _send(_dispatcher, fn)


def run_async(work, on_done=None, on_error=None):
    """Corre work() en un hilo; los callbacks se ejecutan en el hilo de Qt."""
    global _dispatcher
    if _dispatcher is None:
        _dispatcher = _Dispatcher()
    dispatcher = _dispatcher

    def target():
        try:
            result = work()
        except Exception as exc:  # se entrega a la interfaz
            if on_error:
                _send(dispatcher, lambda e=exc: on_error(e))
        else:
            if on_done:
                _send(dispatcher, lambda: on_done(result))

    threading.Thread(target=target, daemon=True).start()
