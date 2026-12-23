import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from boxemu.containers import web_url
from boxemu.usage import Meter, process_load


class UsageTest(unittest.TestCase):
    def test_percent_needs_two_readings(self):
        now, seconds = [0.0], [10.0]
        host = SimpleNamespace(uri="h", processors=lambda: 4, counters=lambda: {"a": (seconds[0], 5)})
        meter = Meter(lambda: now[0])
        self.assertEqual((meter.read(host)[("h", "a")].cpu, meter.read(host)[("h", "a")].memory), (None, 5))
        now[0], seconds[0] = 2.0, 14.0
        self.assertEqual(meter.read(host)[("h", "a")].cpu, 50)  # 4 s de los 8 posibles
        now[0], seconds[0] = 4.0, 1.0  # se reinició: el contador empezó de nuevo
        self.assertIsNone(meter.read(host)[("h", "a")].cpu)
        host.counters = dict
        self.assertEqual(meter.read(host), {})
        self.assertEqual(meter._old, {})

    def test_own_process(self):
        seconds, memory = process_load(os.getpid())
        self.assertGreater(seconds, 0)
        self.assertGreater(memory, 2**20)
        self.assertIsNone(process_load(0))

    def test_equipment(self):
        now = [0.0]
        meter = Meter(lambda: now[0])
        hz, cpus = os.sysconf("SC_CLK_TCK"), os.cpu_count()
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "meminfo").write_text("MemTotal: 1000 kB\nMemFree: 1 kB\nMemAvailable: 600 kB\n")
            Path(tmp, "stat").write_text("cpu 0 0 0 0 0 0 0 0 0 0\n")
            self.assertEqual(meter.equipment(tmp).memory, 400 * 1024)
            now[0] = 1.0
            Path(tmp, "stat").write_text(f"cpu {hz * cpus // 4} 0 0 999 999 0 0 0 0 0\n")
            self.assertAlmostEqual(meter.equipment(tmp).cpu, 25, 0)
        self.assertIsNone(meter.equipment("/no-existe"))

    def test_web_url(self):
        url = lambda *ports, state="running": web_url(SimpleNamespace(is_container=True, state=state, ports=ports))
        self.assertEqual(url("5432 → 5432/tcp", "8090 → 80/tcp"), "http://localhost:8090")
        self.assertEqual(url("8443 → 443/tcp (solo este equipo)"), "https://localhost:8443")
        self.assertEqual(url("5432 → 5432/tcp", "80/tcp (sin publicar)"), "")
        self.assertEqual(url("80 → 80/tcp", state="off"), "")


if __name__ == "__main__":
    unittest.main()
