import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from boxemu import external
from boxemu.coexist import CALM, Coexist, split_cpus
from boxemu.external import VirtualBoxHost


def vm(kind, active=True, uri="h"):
    return SimpleNamespace(kind=kind, active=active, uri=uri, uuid=kind, key=(uri, kind), name=kind)


class Host:
    def __init__(self, local=True, fail=False):
        self.local, self.fail, self.pins, self.cpus = local, fail, [], None

    def pin_cpus(self, uuid, cpus):
        if self.fail:
            raise RuntimeError("sin permiso")
        self.pins.append((uuid, set(cpus)))


class CoexistTest(unittest.TestCase):
    def test_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            for n in range(8):
                folder = Path(tmp, f"cpu{n}/topology")
                folder.mkdir(parents=True)
                (folder / "thread_siblings_list").write_text(f"{n % 4},{n % 4 + 4}\n")
            self.assertEqual(split_cpus(range(8), tmp), {"kvm": {0, 4, 1, 5}, "vbox": {2, 6, 3, 7}})
            self.assertEqual(split_cpus([0, 4], tmp), {"kvm": {0}, "vbox": {4}})
        self.assertEqual(split_cpus(range(3), "/no"), {"kvm": {0, 1}, "vbox": {2}})
        self.assertIsNone(split_cpus([0]))

    def test_clash(self):
        c, hosts = Coexist({"kvm": {0}, "vbox": {1}}), {"h": Host(), "r": Host(local=False)}
        self.assertTrue(c.clash(hosts, [vm("kvm"), vm("vbox")]))
        self.assertTrue(c.clash(hosts, [vm("kvm"), vm("vbox", False)], [vm("vbox", False)]))
        for other in (vm("vbox", False), vm("kvm"), vm("docker"), vm("qemu"), vm("vbox", uri="r")):
            self.assertFalse(c.clash(hosts, [vm("kvm"), other]))

    def test_open_virtualbox_window_separates_kvm_beforehand(self):
        c, host = Coexist({"kvm": {0}, "vbox": {1}}), Host()
        host.window_open = True
        self.assertIsNone(c.check({"h": host}, [vm("kvm", False)]))
        self.assertEqual(c.check({"h": host}, [vm("kvm")]), [])
        self.assertEqual(host.pins, [("kvm", {0})])

    def test_protects_once_and_releases_calmly(self):
        c, host = Coexist({"kvm": {0}, "vbox": {1}}), Host()
        both, hosts = [vm("kvm"), vm("vbox")], {"h": host}
        self.assertEqual(c.check(hosts, both), [])
        self.assertEqual(host.pins, [("kvm", {0}), ("vbox", {1})])
        self.assertIsNone(c.check(hosts, both))  # ya estaba: no repite
        self.assertEqual((len(host.pins), host.cpus), (2, c.parts))
        for _ in range(CALM - 1):
            c.check(hosts, [vm("kvm")])
        self.assertTrue(c.active)
        c.check(hosts, [vm("kvm")])
        self.assertEqual((c.active, host.cpus, host.pins[-1]), (False, None, ("kvm", {0, 1})))

    def test_virtualbox_is_born_in_its_half(self):
        c, host = Coexist({"kvm": {0}, "vbox": {1}}), Host()
        host.start_cpus = None
        c.prepare({"h": host}, [vm("kvm", False), vm("vbox", False)])
        self.assertEqual(host.start_cpus, {1})
        c.prepare({"h": host}, [vm("vbox", False)])
        self.assertIsNone(host.start_cpus)
        c.reserve = False
        c.prepare({"h": host}, [vm("kvm", False), vm("vbox", False)])
        self.assertIsNone(host.start_cpus)

    def test_virtualbox_service_is_held_and_released(self):
        cpus, half = {"svc": {0, 1, 2, 3}}, frozenset({2, 3})
        host = VirtualBoxHost()
        host._processes = lambda *_names: [("svc", [])]
        with mock.patch.object(external.os, "sched_getaffinity", cpus.get), \
                mock.patch.object(external, "pin_process", cpus.__setitem__):
            host.hold_service()
            self.assertEqual(cpus["svc"], {0, 1, 2, 3})  # nada que proteger
            host.start_cpus = half
            host.hold_service()
            host.hold_service()
            self.assertEqual(cpus["svc"], half)
            host.start_cpus = None
            host.hold_service()
            self.assertEqual(cpus["svc"], {0, 1, 2, 3})
            host.cpus = {"kvm": {0, 1}, "vbox": half}
            host.hold_service()
            self.assertEqual(cpus["svc"], half)
            host.hold_service(release=True)
            self.assertEqual(cpus["svc"], {0, 1, 2, 3})

    def test_problems(self):
        self.assertIn("sin permiso", Coexist({"kvm": {0}, "vbox": {1}}).protect({"h": Host(fail=True)}, [vm("kvm")])[0])


if __name__ == "__main__":
    unittest.main()
