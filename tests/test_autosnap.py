import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from boxemu import autosnap
from boxemu.autosnap import HOUR, START, Plan, Plans
from boxemu.backend import _snapshot_id
from boxemu.domxml import new_domain

KEY = "qemu:///session", "u1"


def snap(name, created):
    return SimpleNamespace(name=name, title="", created=created)


class FakeHost:
    uri, local = KEY[0], True

    def __init__(self, active=False):
        self.active, self.found, self.clock, self.broken = active, [], 100, ()
        self.room = 0

    def get(self, uuid):
        return SimpleNamespace(active=self.active)

    def require_snapshot_room(self, uuid):
        self.room += 1

    def take_snapshot(self, uuid, name, description=""):
        if "take" in self.broken:
            raise RuntimeError("sin espacio")
        self.clock += 1
        self.found.append(snap(name=name, created=self.clock))
        return self.clock

    def snapshots(self, uuid):
        return list(self.found)

    def delete_snapshot(self, uuid, name):
        if "delete" in self.broken:
            raise RuntimeError("ocupada")
        self.found = [s for s in self.found if s.name != name]


class AutosnapTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.plans = Plans(self.folder / "x/autosnap.json")
        self.cfg = new_domain("m", "linux", 512, 1)

    def take(self, host):
        self.n = getattr(self, "n", 0) + 1
        with mock.patch.object(autosnap.time, "strftime", lambda *_: f"A{self.n}"):
            return autosnap.take(host, self.plans, KEY[1])

    def names(self, host):
        return [s.name for s in host.found]

    def test_off_until_asked(self):
        self.assertIsNone(self.plans.of(KEY))
        self.assertFalse(autosnap.due(None, self.cfg, running=True))
        self.assertEqual(autosnap.before_start(FakeHost(), self.plans, KEY[1], self.cfg), [])

    def test_kept_between_processes(self):
        self.plans.set(KEY, HOUR, 3)
        other = Plans(self.plans.path)
        self.assertEqual((other.of(KEY).every, other.of(KEY).keep), (HOUR, 3))
        other.change(KEY, used=False)
        self.assertFalse(self.plans.of(KEY).used)
        self.plans.forget_missing(KEY[0], {"otra"})
        self.assertIsNone(other.of(KEY))

    def test_damaged_file(self):
        self.plans.path.parent.mkdir()
        for text in ("{", '[["a"]]', json.dumps([[*KEY, {"raro": 1}]])):
            self.plans.path.write_text(text)
            self.assertEqual(self.plans.all(), {})

    def test_when_it_is_due(self):
        plan = Plan(HOUR, since=1000)

        def due(now, running=True, **kw):
            return autosnap.due(plan, self.cfg, running=running, now=now, **kw)
        self.assertFalse(due(1000 + HOUR - 1))
        self.assertTrue(due(1000 + HOUR))
        self.assertTrue(due(10))  # el reloj retrocedió
        self.assertFalse(due(1000 + HOUR, limit="3D"))
        self.assertTrue(due(1000 + HOUR, running=False, limit="3D"))  # ya se apagó
        plan = Plan(HOUR, since=1000, used=False)
        self.assertFalse(due(1000 + HOUR, running=False))
        plan = Plan(START, since=1000)
        self.assertFalse(due(10**9))
        plan = Plan(-1, since=1000)
        self.assertFalse(due(10**9))

    def test_disk_used_with_boxemu_closed(self):
        disk = self.folder / "d.qcow2"
        disk.write_bytes(b"x")
        self.cfg.add_disk(str(disk), "virtio")
        plan = Plan(HOUR, since=time.time() + 5, used=False)
        self.assertFalse(autosnap.has_news(plan, self.cfg))
        os.utime(disk, (0, time.time() + 60))
        self.assertTrue(autosnap.has_news(plan, self.cfg))
        self.assertFalse(autosnap.has_news(plan, self.cfg, local=False))

    def test_only_old_automatic_ones_are_deleted(self):
        host = FakeHost()
        self.plans.set(KEY, HOUR, 2)
        host.found.append(snap(name="mía", created=1))
        for _ in range(4):
            self.assertEqual(self.take(host), "")
        self.assertEqual(self.names(host), ["mía", "A3", "A4"])
        self.assertFalse(self.plans.of(KEY).used)
        self.assertEqual(host.room, 0)
        # La persona borró una y tomó otra con el mismo nombre: esa es suya.
        host.found = [s for s in host.found if s.name != "A3"] + [snap(name="A3", created=9999)]
        self.take(host)
        self.take(host)
        self.assertEqual(self.names(host), ["mía", "A3", "A5", "A6"])

    def test_turning_it_off_keeps_them(self):
        host = FakeHost()
        self.plans.set(KEY, HOUR, 2)
        self.take(host)
        self.plans.set(KEY, None)
        self.assertFalse(autosnap.is_on(self.plans.of(KEY)))
        self.assertEqual(self.names(host), ["A1"])
        self.plans.set(KEY, START, 1)  # al volver a activarla, sigue contando la que había
        self.take(host)
        self.assertEqual(self.names(host), ["A2"])
        other = KEY[0], "u2"
        self.plans.set(other, HOUR)
        self.plans.set(other, None)
        self.assertIsNone(self.plans.of(other))

    def test_changing_only_how_many_keeps_the_date(self):
        self.plans.set(KEY, HOUR, 2)
        self.plans.change(KEY, since=5.0, used=False)
        self.plans.set(KEY, HOUR, 9)
        plan = self.plans.of(KEY)
        self.assertEqual((plan.since, plan.used, plan.keep), (5.0, False, 9))

    def test_failed_deletion_is_retried(self):
        host = FakeHost(active=True)
        self.plans.set(KEY, HOUR, 1)
        self.take(host)
        host.broken = "delete",
        self.assertEqual([self.take(host) for _ in range(3)], ["", "", "ocupada"])
        self.assertTrue(self.plans.of(KEY).used)  # sigue encendida
        self.assertEqual(host.room, 4)
        host.broken = ()
        self.assertEqual(self.take(host), "")
        self.assertEqual(self.names(host), ["A5"])

    def test_one_waits_for_another(self):
        host = FakeHost()
        delete = host.delete_snapshot

        def ordered(uuid, name):
            if name == "A1" and "A2" in self.names(host):
                raise RuntimeError("tiene dos ramas")
            delete(uuid, name)
        host.delete_snapshot = ordered
        self.plans.set(KEY, HOUR, 1)
        for _ in range(2):
            self.take(host)
        self.assertEqual(self.names(host), ["A1", "A2"])
        self.take(host)
        self.assertEqual(self.names(host), ["A3"])

    def test_before_each_start(self):
        host = FakeHost()

        def start():
            return autosnap.before_start(host, self.plans, KEY[1], self.cfg)
        self.plans.set(KEY, HOUR, 2)
        self.plans.change(KEY, used=False)
        self.assertEqual((start(), host.found), ([], []))
        self.assertTrue(self.plans.of(KEY).used)  # quedará algo nuevo que guardar
        self.plans.set(KEY, START, 2)
        self.assertEqual((start(), len(host.found)), ([], 1))
        self.assertTrue(self.plans.of(KEY).used)
        host.broken = "take",
        warning, = start()
        self.assertIn("sin espacio", warning)



class SnapshotNameTest(unittest.TestCase):
    def test_name_for_libvirt(self):
        for title, name in (("uno", "uno"), ("Instantánea 1", "Instantanea_1"), ("2 días", "s2_dias"), ("快照", "s"),
                            ("Snapshot 2026-12-25 10.11.12", "Snapshot_2026-12-25_10.11.12"), ("../a b", "s.._a_b")):
            self.assertEqual(_snapshot_id(title), name)
            self.assertRegex(name, r"^[A-Za-z][A-Za-z0-9._-]*$")
        self.assertEqual(_snapshot_id("快照", {"s", "s_2"}), "s_3")
        self.assertLessEqual(len(_snapshot_id("a" * 500)), 60)
