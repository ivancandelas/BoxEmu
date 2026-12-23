import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from boxemu.coexist import CALM, Coexist, split_cpus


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

    def test_problems(self):
        self.assertIn("sin permiso", Coexist({"kvm": {0}, "vbox": {1}}).protect({"h": Host(fail=True)}, [vm("kvm")])[0])


if __name__ == "__main__":
    unittest.main()
