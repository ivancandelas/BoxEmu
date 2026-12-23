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


def on_ui(fn):
    """Ejecuta fn en el hilo de la interfaz, desde un trabajo en curso."""
    if _dispatcher:
        _dispatcher.call.emit(fn)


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
                dispatcher.call.emit(lambda e=exc: on_error(e))
        else:
            if on_done:
                dispatcher.call.emit(lambda: on_done(result))

    threading.Thread(target=target, daemon=True).start()
