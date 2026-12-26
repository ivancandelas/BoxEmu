import os
import subprocess
import tempfile
import unittest
import uuid
from dataclasses import replace

from boxemu.backend import BackendError, Host
from boxemu.containers import DOCKER, ContainerHost
from boxemu.networks import Network, reservation_problem, reservations
from boxemu.networks import automatic_range, docker_edited, docker_same, endpoint_body, suggest_ipv6
from boxemu.networks import (BRIDGE, HOST_ONLY, INTERNAL, NAT, NetworkSpec, docker_body, host_routes, network_xml,
                             parse_docker, parse_network, suggest_subnet)

CUSTOM = """<network xmlns:dnsmasq="http://libvirt.org/schemas/network/dnsmasq/1.0"><name>x</name>
<uuid>5708f56f-5bb4-45ac-afdf-0642e4963dd8</uuid><forward mode="nat"/><bridge name="virbr7"/><domain name="casa"/>
<ip address="192.168.99.1" netmask="255.255.255.0"><dhcp><range start="192.168.99.50" end="192.168.99.60"/>
<host mac="52:54:00:00:00:01" ip="192.168.99.5"/></dhcp></ip><dnsmasq:options><dnsmasq:option value="foo"/>
</dnsmasq:options></network>"""


class ReservationTest(unittest.TestCase):
    def test_reads_the_ipv4_ones(self):
        self.assertEqual(reservations(CUSTOM), {"52:54:00:00:00:01": "192.168.99.5"})
        both = CUSTOM.replace("<ip address", '<ip family="ipv6" address="fd00::1" prefix="64"/><ip address', 1)
        self.assertEqual(reservations(both), {"52:54:00:00:00:01": "192.168.99.5"})
        self.assertEqual(reservations("<network><name>x</name></network>"), {})

    def test_problems(self):
        net = Network("a", "n", "mia", NAT, True, "10.1.0.0/24", "10.1.0.1", ("10.1.0.2", "10.1.0.254"))
        check = lambda *ips: reservation_problem(net, dict(enumerate(ips)))
        self.assertEqual(check("10.1.0.5", "", "10.1.0.6", ""), "")
        for bad, words in ((("casa",), "10.1.0.10"), (("10.2.0.5",), "10.1.0.0/24"), (("10.1.0.255",), "10.1.0.0/24"), (("fd00::1",), "10.1.0.0/24"),
                           (("10.1.0.1",), "este equipo"), (("10.1.0.5", "10.1.0.5"), "repetida")):
            self.assertIn(words, check(*bad))
        self.assertIn("DHCP", reservation_problem(replace(net, dhcp=None), {}))


class DockerEditTest(unittest.TestCase):
    data = {"Id": "1" * 64, "Name": "mia", "Driver": "bridge", "Scope": "local", "Internal": False, "Options": {"a": "b"}, "Labels": {"c": "d"},
            "IPAM": {"Driver": "default", "Config": [{"Subnet": "10.1.0.0/24", "Gateway": "10.1.0.1"}, {"Subnet": "fd00::/64"}]}}

    def test_keeps_what_is_not_shown(self):
        body = docker_edited(self.data, NetworkSpec("mia", INTERNAL, "10.2.0.0/24"))
        self.assertEqual((body["Internal"], body["Options"], body["Labels"]), (True, {"a": "b"}, {"c": "d"}))
        self.assertEqual(body["IPAM"]["Config"], [{"Subnet": "10.2.0.0/24"}, {"Subnet": "fd00::/64"}])
        self.assertEqual(docker_edited(self.data, NetworkSpec("mia", NAT, "10.1.0.0/24")), docker_same(self.data))

    def test_who_can_be_edited(self):
        can = lambda **x: parse_docker("", {**self.data, **x}).editable
        self.assertEqual([can(), can(Name="bridge"), can(Driver="overlay"), can(Labels={"com.docker.compose.project": "x"})], [True, False, False, False])

    def test_fixed_addresses(self):
        end = {"IPAMConfig": {"IPv4Address": "10.1.0.9"}, "Aliases": ["web", "c" * 12]}
        self.assertEqual(endpoint_body(end, "c" * 64), ({"IPAMConfig": {"IPv4Address": "10.1.0.9"}, "Aliases": ["web"]}, False))
        self.assertEqual(endpoint_body(end, "c" * 64, ["10.1.0.0/16"])[1], False)
        self.assertEqual(endpoint_body(end, "c" * 64, ["10.2.0.0/24"]), ({"Aliases": ["web"]}, True))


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

    def test_more_options(self):
        spec = NetworkSpec("n", NAT, "10.9.0.0/24", gateway="10.9.0.254", dhcp_range=("10.9.0.100", "10.9.0.150"), domain="casa.lan", ipv6="fd12:3456:789a::/64")
        self.assertEqual(spec.problem(), "")
        xml = network_xml(spec)
        net = parse_network("", xml, True, True)
        self.assertEqual((net.gateway, net.dhcp, net.domain, net.ipv6), ("10.9.0.254", ("10.9.0.100", "10.9.0.150"), "casa.lan", "fd12:3456:789a::/64"))
        self.assertIn('<nat ipv6="yes"', xml)
        alone = network_xml(replace(spec, kind=HOST_ONLY), xml)
        self.assertEqual(parse_network("", alone, True, True).ipv6, "fd12:3456:789a::/64")
        self.assertNotIn("<nat", alone)
        less = parse_network("", network_xml(replace(spec, domain="", ipv6=""), xml), True, True)
        self.assertEqual((less.domain, less.ipv6, less.dhcp), ("", "", net.dhcp))
        moved = network_xml(NetworkSpec("x", NAT, "192.168.99.0/24", dhcp_range=("192.168.99.100", "192.168.99.110")), CUSTOM)
        self.assertIn("52:54:00:00:00:01", moved)  # la dirección reservada sigue
        self.assertEqual(parse_network("", moved, True, True).dhcp, ("192.168.99.100", "192.168.99.110"))
        for change in ({"gateway": "10.8.0.1"}, {"gateway": "10.9.0.0"}, {"gateway": "x"}, {"gateway": "10.9.0.120"}, {"dhcp_range": ("10.9.0.9", "10.9.0.2")},
                       {"dhcp_range": ("10.9.0.9", "10.9.1.2")}, {"pool": "10.8.0.0/25"}, {"pool": "fd00::/64"}, {"domain": "a b"}, {"ipv6": "fd00::/48"},
                       {"ipv6": "10.0.0.0/8"}, {"subnet": "", "pool": "10.9.0.0/25"}):
            self.assertTrue(replace(spec, **change).problem(), change)
        self.assertEqual(automatic_range("10.9.0.0/24"), ("10.9.0.2", "10.9.0.254"))
        self.assertEqual(automatic_range("10.9.0.0/24", "10.9.0.254"), ("10.9.0.1", "10.9.0.253"))
        self.assertEqual(NetworkSpec("n", NAT, "10.9.0.0/24", ipv6=suggest_ipv6()).problem(), "")
        full = NetworkSpec("n", NAT, "10.9.0.0/24", gateway="10.9.0.9", pool="10.9.0.128/25", ipv6="fd00:1::/64")
        body = docker_body(full)
        self.assertEqual(body["IPAM"]["Config"], [{"Subnet": "10.9.0.0/24", "Gateway": "10.9.0.9", "IPRange": "10.9.0.128/25"}, {"Subnet": "fd00:1::/64"}])
        self.assertTrue(body["EnableIPv6"])
        body = docker_edited(DockerEditTest.data, NetworkSpec("mia", NAT, "10.1.0.0/24", pool="10.1.0.128/25", ipv6=""))
        self.assertEqual((body["IPAM"]["Config"], body["EnableIPv6"]), ([{"Subnet": "10.1.0.0/24", "IPRange": "10.1.0.128/25"}], False))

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
        self.assertEqual(host.edit_network(find().id, NetworkSpec(name, NAT, "10.213.0.0/24")), "")
        self.assertEqual((find().subnet, find().kind, find().used_by), ("10.213.0.0/24", NAT, (name,)))
        full = NetworkSpec(name, NAT, "10.213.0.0/24", gateway="10.213.0.9", pool="10.213.0.128/25", ipv6=suggest_ipv6())
        host.edit_network(find().id, full)
        self.assertEqual((find().gateway, find().pool, find().ipv6), (full.gateway, full.pool, full.ipv6))
        self.assertEqual(host.connect_networks(find().id, {name: name}, False), "")
        self.assertEqual(host.connect_networks(find().id, {name: name}, alias="otro", ip="10.213.0.77"), "")
        end = host._inspect(name)["NetworkSettings"]["Networks"][name]
        self.assertEqual((end["IPAMConfig"]["IPv4Address"], "otro" in end["Aliases"]), ("10.213.0.77", True))
        self.assertIn("nadie", host.connect_networks(find().id, {"nadie": "nadie"}))
        host.connect_network(find().id, name, False)
        host.delete_network(find().id)
        self.assertIsNone(find())


if __name__ == "__main__":
    unittest.main()
