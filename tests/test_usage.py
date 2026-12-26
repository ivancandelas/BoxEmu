import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from boxemu.containers import web_url
from boxemu import backend
from boxemu.usage import Counters, History, Load, Meter, process_load


class UsageTest(unittest.TestCase):
    def test_percent_needs_two_readings(self):
        now, seconds = [0.0], [10.0]
        host = SimpleNamespace(uri="h", processors=lambda: 4, counters=lambda: {"a": Counters(seconds[0], 5)})
        meter = Meter(lambda: now[0])
        self.assertEqual((meter.read(host)[("h", "a")].cpu, meter.read(host)[("h", "a")].memory), (None, 5))
        now[0], seconds[0] = 2.0, 14.0
        self.assertEqual(meter.read(host)[("h", "a")].cpu, 50)  # 4 s de los 8 posibles
        now[0], seconds[0] = 4.0, 1.0  # se reinició: el contador empezó de nuevo
        self.assertIsNone(meter.read(host)[("h", "a")].cpu)
        host.counters = dict
        self.assertEqual(meter.read(host), {})
        self.assertEqual(meter._old, {})

    def test_rates(self):
        now, disk = [0.0], [(100, 50)]
        host = SimpleNamespace(uri="h", processors=lambda: 1, counters=lambda: {"a": Counters(0, 5, disk[0])})
        meter = Meter(lambda: now[0])
        self.assertIsNone(meter.read(host)[("h", "a")].disk)
        now[0], disk[0] = 4.0, (500, 50)
        load = meter.read(host)[("h", "a")]
        self.assertEqual((load.disk, load.net), ((100.0, 0.0), None))
        now[0], disk[0] = 8.0, (0, 0)  # se reinició
        self.assertIsNone(meter.read(host)[("h", "a")].disk)
        now[0], disk[0] = 12.0, None  # dejó de saberse
        self.assertIsNone(meter.read(host)[("h", "a")].disk)
        host.counters = dict
        meter.read(host)
        self.assertEqual(meter._bytes, {})

    def test_history(self):
        now = [1000.0]
        history = History(lambda: now[0])
        for n in range(100):
            history.add("h", {("h", "a"): Load(n, 1)})
            now[0] += 4
        found = history.of(("h", "a"))
        self.assertEqual((found[0][0], found[-1][0], found[-1][1].cpu), (-300, 0, 99))
        history.add("otra", {})
        self.assertTrue(history.of(("h", "a")))
        history.add("h", {})  # se apagó
        self.assertEqual(history.of(("h", "a")), [])

    def test_own_process(self):
        seconds, memory, disk, net = process_load(os.getpid())
        self.assertEqual((len(disk), net), (2, None))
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
        url = lambda *ports, state="running": web_url(SimpleNamespace(uri="docker:///system", is_container=True, state=state, ports=ports))
        self.assertEqual(url("5432 → 5432/tcp", "8090 → 80/tcp"), "http://localhost:8090")
        self.assertEqual(url("8443 → 443/tcp (solo este equipo)"), "https://localhost:8443")
        self.assertEqual(url("5432 → 5432/tcp", "80/tcp (sin publicar)"), "")
        self.assertEqual(url("80 → 80/tcp", state="off"), "")


class GuestTrafficTest(unittest.TestCase):
    """Lo que cuenta el agente del invitado cuando la red es NAT de usuario."""
    XML = """<domain><devices><interface type='user'><mac address='52:54:00:AA:00:01'/></interface>
        <channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0' state='%s'/></channel>
        </devices></domain>"""

    def traffic(self, state, answer):
        dom = SimpleNamespace(XMLDesc=lambda *_: self.XML % state)
        with patch.object(backend.libvirt_qemu, "qemuAgentCommand", return_value=answer) as asked:
            return backend.Host._guest_traffic(dom), asked.called

    def test_only_the_machine_adapters_count(self):
        def nic(mac, received):
            return {"hardware-address": mac, "statistics": {"rx-bytes": received, "tx-bytes": 7}}
        answer = json.dumps({"return": [{"name": "lo"}, nic("52:54:00:aa:00:01", 100), nic("02:42:00:00:00:01", 999)]})
        self.assertEqual(self.traffic("connected", answer), ((100, 7), True))
        self.assertEqual(self.traffic("disconnected", answer), (None, False))  # ni se le pregunta
        self.assertEqual(self.traffic("connected", '{"return": []}')[0], None)


if __name__ == "__main__":
    unittest.main()
