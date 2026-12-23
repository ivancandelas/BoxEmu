import os
import subprocess
import tempfile
import unittest
import uuid

from boxemu.backend import BackendError, Host
from boxemu.containers import DOCKER, ContainerHost
from boxemu.networks import (BRIDGE, HOST_ONLY, INTERNAL, NAT, NetworkSpec, docker_body, host_routes, network_xml,
                             parse_docker, parse_network, suggest_subnet)

CUSTOM = """<network xmlns:dnsmasq="http://libvirt.org/schemas/network/dnsmasq/1.0"><name>x</name>
<uuid>5708f56f-5bb4-45ac-afdf-0642e4963dd8</uuid><forward mode="nat"/><bridge name="virbr7"/><domain name="casa"/>
<ip address="192.168.99.1" netmask="255.255.255.0"><dhcp><range start="192.168.99.50" end="192.168.99.60"/>
<host mac="52:54:00:00:00:01" ip="192.168.99.5"/></dhcp></ip><dnsmasq:options><dnsmasq:option value="foo"/>
</dnsmasq:options></network>"""


class NetworksTest(unittest.TestCase):
    def test_problems(self):
        taken = [("la red «a»", "192.168.150.0/24")]
        self.assertEqual(NetworkSpec("red", NAT, "192.168.151.0/24").problem(taken), "")
        for spec in (NetworkSpec("mi red"), NetworkSpec("r", NAT, "192.168.1.5/24"), NetworkSpec("r", NAT, "8.8.8.0/24"),
                     NetworkSpec("r", NAT, "10.0.0.0/30"), NetworkSpec("r", BRIDGE), NetworkSpec("r", NAT, "127.0.0.0/8"),
                     NetworkSpec("r", NAT, "192.168.0.0/16")):
            self.assertTrue(spec.problem(taken), spec)
        self.assertEqual(suggest_subnet(taken), "192.168.151.0/24")

    def test_routes(self):
        with tempfile.NamedTemporaryFile("w") as f:
            f.write("Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"
                    "eth0 00000000 0101A8C0 0003 0 0 100 00000000 0 0 0\n"
                    "eth0 0001A8C0 00000000 0001 0 0 100 00FFFFFF 0 0 0\n")
            f.flush()
            self.assertEqual(host_routes(f.name), [("la conexión eth0", "192.168.1.0/24")])

    def test_xml_of_each_kind(self):
        for spec in (NetworkSpec("n", NAT, "10.9.0.0/24"), NetworkSpec("n", HOST_ONLY, "10.9.0.0/24", dhcp=False),
                     NetworkSpec("n", INTERNAL), NetworkSpec("n", BRIDGE, device="br0")):
            net = parse_network("", network_xml(spec), True, True)
            self.assertEqual((net.kind, net.subnet, bool(net.dhcp)),
                             (spec.kind, spec.subnet, spec.dhcp and bool(spec.subnet)))
        self.assertEqual(net.device, "br0")

    def test_edit_keeps_what_it_does_not_know(self):
        same = network_xml(NetworkSpec("x", NAT, "192.168.99.0/24"), CUSTOM)
        for part in ("192.168.99.50", "52:54:00:00:00:01", "foo", "casa", "virbr7"):
            self.assertIn(part, same)
        moved = network_xml(NetworkSpec("x", HOST_ONLY, "10.1.0.0/24"), CUSTOM)
        self.assertEqual(parse_network("", moved, True, True).kind, HOST_ONLY)
        self.assertIn("foo", moved)
        self.assertNotIn("192.168.99", moved)

    def test_docker(self):
        net = parse_docker(DOCKER, {"Id": "a" * 64, "Name": "bridge", "Driver": "bridge", "IPAM": {"Config": None}})
        self.assertEqual((net.kind, net.builtin, net.device), (NAT, True, "br-" + "a" * 12))
        self.assertEqual(docker_body(NetworkSpec("r", INTERNAL, "10.2.0.0/24"))["IPAM"],
                         {"Config": [{"Subnet": "10.2.0.0/24"}]})

    def test_libvirt_lifecycle(self):
        host = Host("test:///default")
        host.create_network(NetworkSpec("nueva", NAT, "10.9.0.0/24"))
        find = lambda: next((n for n in host.network_list() if n.name == "nueva"), None)
        self.assertEqual((find().active, find().autostart), (True, True))
        with self.assertRaisesRegex(BackendError, "Ya existe"):
            host.create_network(NetworkSpec("nueva"))
        host.stop_network(find().id)  # el controlador de prueba no aplica cambios a una red activa
        self.assertEqual(host.edit_network(find().id, NetworkSpec("nueva", NAT, "10.10.0.0/24", autostart=False)), "")
        self.assertEqual((find().subnet, find().active, find().autostart), ("10.10.0.0/24", False, False))
        host.start_network(find().id)
        self.assertTrue(find().active)
        host.stop_network(find().id)
        self.assertFalse(find().active)
        host.delete_network(find().id)
        self.assertIsNone(find())
        used = next(n for n in host.network_list() if n.used_by)
        with self.assertRaisesRegex(BackendError, "La usa"):
            host.delete_network(used.id)


@unittest.skipUnless(os.environ.get("BOXEMU_DOCKER_TESTS"), "requiere BOXEMU_DOCKER_TESTS=1")
class DockerNetworkTest(unittest.TestCase):
    def test_lifecycle(self):
        host, name = ContainerHost(DOCKER), "boxemu-test-" + uuid.uuid4().hex[:6]
        run = lambda *a: subprocess.run(["docker", *a], capture_output=True, text=True)
        self.addCleanup(run, "network", "rm", name)
        self.addCleanup(run, "rm", "-f", name)
        host.create_network(NetworkSpec(name, INTERNAL))
        find = lambda: next((n for n in host.network_list() if n.name == name), None)
        self.assertEqual((find().kind, find().used_by), (INTERNAL, ()))
        self.assertTrue(find().subnet)
        run("create", "--name", name, "alpine:3", "true")
        host.connect_network(find().id, name)
        self.assertEqual((find().used_by, find().running), ((name,), ()))
        with self.assertRaisesRegex(BackendError, "La usa"):
            host.delete_network(find().id)
        host.connect_network(find().id, name, False)
        host.delete_network(find().id)
        self.assertIsNone(find())


if __name__ == "__main__":
    unittest.main()
