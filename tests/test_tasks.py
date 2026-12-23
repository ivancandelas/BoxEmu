import threading
import unittest

try:
    from PySide6.QtWidgets import QApplication
    import shiboken6
    from boxemu.ui import tasks
except ImportError:
    tasks = None


@unittest.skipUnless(tasks, "requiere PySide6")
class TasksTest(unittest.TestCase):
    def test_finishing_after_the_app_closed(self):
        """Cerrar BoxEmu con una consulta en curso no debe mostrar un error en la terminal."""
        QApplication.instance() or QApplication([])
        failures, gate, before = [], threading.Event(), set(threading.enumerate())
        previous, threading.excepthook = threading.excepthook, failures.append
        saved, tasks._dispatcher = tasks._dispatcher, tasks._Dispatcher()
        try:
            tasks.run_async(gate.wait, lambda _: None)
            tasks.run_async(lambda: gate.wait() and 1 / 0, None, lambda _: None)
            shiboken6.delete(tasks._dispatcher)
            gate.set()
            for thread in set(threading.enumerate()) - before:
                thread.join(5)
            tasks.on_ui(lambda: None)
        finally:
            threading.excepthook, tasks._dispatcher = previous, saved
        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
