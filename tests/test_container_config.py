"""Configuración de contenedores: lógica y, con BOXEMU_DOCKER_TESTS=1, Docker real con contenedores propios."""
import copy
import json
import os
import unittest
import uuid
from dataclasses import replace

from boxemu.backend import OFF, RUNNING, BackendError
from boxemu.container_config import MB, Current, changed
from boxemu.containers import DOCKER, ContainerHost, NotFound
from boxemu.recipes import Mount, Port, suggest_port

ID = "abcdef123456" + "0" * 52
IMAGE = {"Id": "sha256:1", "Config": {"Env": ["PATH=/bin", "LANG=C"]}}
INFO = {
    "Id": ID, "Name": "/tienda", "Image": "sha256:1", "State": {"Running": True},
    "Config": {"Hostname": ID[:12], "Image": "web:1", "Env": ["PATH=/bin", "LANG=es", "CLAVE=a=b"],
               "ExposedPorts": {"80/tcp": {}}, "Labels": {"mia": "si"}, "User": "1000"},
    "HostConfig": {
        "NetworkMode": "tienda_red", "Memory": 256 * MB, "NanoCpus": 1500000000, "CapAdd": ["NET_ADMIN"],
        "RestartPolicy": {"Name": "always"}, "Binds": ["/srv/web:/web:ro,z"],
        "Mounts": [{"Type": "volume", "Source": "datos", "Target": "/datos"}, {"Type": "tmpfs", "Target": "/tmp"}],
        "PortBindings": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}, {"HostIp": "::", "HostPort": "8080"}],
                         "90/udp": [{"HostIp": "192.168.1.5", "HostPort": "90"}]}},
    "Mounts": [{"Type": "bind", "Source": "/srv/web", "Destination": "/web", "RW": False},
               {"Type": "volume", "Name": "datos", "Destination": "/datos", "RW": True},
               {"Type": "volume", "Name": "f" * 64, "Destination": "/cache", "RW": True},
               {"Type": "tmpfs", "Destination": "/tmp"}],
    "NetworkSettings": {"Networks": {
        "otra": {"Aliases": None, "IPAMConfig": None},
        "tienda_red": {"Aliases": ["web", ID[:12]], "IPAMConfig": {"IPv4Address": "172.30.0.9"}, "IPAddress": "x"}}}}


def current(change=None, **extra):
    info = copy.deepcopy(INFO)
    if change:
        change(info)
    return Current(info, IMAGE, 8192 * MB, 8, **{"tag_id": "sha256:1", **extra})


class ReadTest(unittest.TestCase):
    def test_settings(self):
        s = current().settings
        self.assertEqual((s.name, s.restart, s.memory, s.cpus), ("tienda", "always", 256, 1.5))
        self.assertEqual(s.ports, (Port(8080, 80, "tcp", False), Port(90, 90, "udp", False)))
        self.assertEqual(s.mounts, (Mount("/srv/web", "/web", True), Mount("datos", "/datos"),
                                    Mount("f" * 64, "/cache")))
        self.assertEqual(s.env, (("LANG", "es"), ("CLAVE", "a=b")))
        self.assertEqual(s.problem(), "")

    def test_whole_machine_is_no_limit(self):
        c = current(lambda i: i["HostConfig"].update(Memory=8192 * MB, NanoCpus=8 * 10**9))
        self.assertEqual((c.settings.memory, c.settings.cpus), (0, 0))

    def test_who_cannot_be_rebuilt(self):
        self.assertEqual(current().fixed_reason(), "")
        compose = current(lambda i: i["Config"]["Labels"].update({"com.docker.compose.project": "x"}))
        self.assertIn("Compose", compose.fixed_reason())
        self.assertIn("temporal", current(lambda i: i["HostConfig"].update(AutoRemove=True)).fixed_reason())
        self.assertIn("vpn", current(sharing=["vpn"]).fixed_reason())


class ChangeTest(unittest.TestCase):
    def test_update_sends_only_changes(self):
        c = current()
        self.assertEqual(c.update_body(c.settings), {})
        self.assertFalse(changed(c.settings, c.settings))
        self.assertEqual(c.update_body(replace(c.settings, memory=0, cpus=0)), {
            "Memory": 8192 * MB, "MemorySwap": 16384 * MB, "NanoCpus": 8 * 10**9})
        quota = current(lambda i: i["HostConfig"].update(NanoCpus=0, CpuQuota=50000, CpuPeriod=100000))
        self.assertEqual(quota.settings.cpus, 0.5)
        self.assertEqual(quota.update_body(replace(quota.settings, cpus=2)), {"CpuPeriod": 100000, "CpuQuota": 200000})

    def test_rebuild_keeps_everything_else(self):
        c = current()
        body, extra = c.rebuild_body(replace(c.settings, ports=(c.settings.ports[0], Port(9000, 91))))
        host = body["HostConfig"]
        self.assertEqual(host["PortBindings"], {
            "80/tcp": INFO["HostConfig"]["PortBindings"]["80/tcp"],
            "91/tcp": [{"HostIp": "127.0.0.1", "HostPort": "9000"}]})
        self.assertEqual((body["User"], host["CapAdd"], body["Labels"]), ("1000", ["NET_ADMIN"], {"mia": "si"}))
        self.assertNotIn("Hostname", body)  # era el automático
        self.assertEqual(host["Binds"], ["/srv/web:/web:ro,z"])
        self.assertEqual({m["Target"]: m.get("Source") for m in host["Mounts"]},
                         {"/datos": "datos", "/tmp": None, "/cache": "f" * 64})  # también el volumen sin nombre
        self.assertEqual(body["NetworkingConfig"]["EndpointsConfig"], {"tienda_red": {
            "Aliases": ["web"], "IPAMConfig": {"IPv4Address": "172.30.0.9"}}})
        self.assertEqual(extra, {"otra": {}})
        self.assertEqual(sorted(body["Env"]), ["CLAVE=a=b", "LANG=es", "PATH=/bin"])
        self.assertEqual(INFO["HostConfig"]["Binds"], c.info["HostConfig"]["Binds"])

    def test_rebuild_changes(self):
        c = current(tag_id="sha256:2")
        body, _ = c.rebuild_body(replace(c.settings, env=(("NUEVA", "1"),), mounts=(Mount("/srv/web", "/web"),)))
        self.assertEqual(body["Env"], ["PATH=/bin", "LANG=C", "NUEVA=1"])
        self.assertEqual(body["Image"], "sha256:1")  # la etiqueta ya apunta a otra versión
        self.assertEqual(body["HostConfig"]["Binds"], [])
        self.assertEqual([m["Target"] for m in body["HostConfig"]["Mounts"]], ["/tmp", "/web"])

    def test_shared_network(self):
        c = current(lambda i: i["HostConfig"].update(NetworkMode="container:x"))
        body, extra = c.rebuild_body(c.settings)
        self.assertEqual((extra, "NetworkingConfig" in body, "ExposedPorts" in body), ({}, False, False))

    def test_advanced_is_read(self):
        s = current(lambda i: (i["Config"].update(Hostname="equipo", Healthcheck={"Test": ["CMD-SHELL", "true"], "Interval": 5}),
                               i["HostConfig"].update(Devices=[{"PathOnHost": "/dev/dri"}]))).settings
        self.assertEqual((s.network, s.user, s.hostname, s.health, s.gpu), ("tienda_red", "1000", "equipo", "true", "dri"))
        usual = lambda mode, net: current(lambda i: (i["HostConfig"].update(NetworkMode=mode), i["NetworkSettings"].update(Networks={net: {}}))).settings.network
        self.assertEqual([usual(*x) for x in (("default", "bridge"), ("bridge", "bridge"), ("bridge", "podman"), ("mia", "mia"), ("mia", "otra"))],
                         ["", "", "", "mia", "otra"])

    def test_advanced_changes(self):
        c = current(lambda i: i["Config"].update(Healthcheck={"Test": ["CMD-SHELL", "true"], "Interval": 5}))
        body, extra = c.rebuild_body(replace(c.settings, network="nueva", user="", hostname="yo", health="false", gpu="nvidia"))
        host = body["HostConfig"]
        self.assertEqual((host["NetworkMode"], body["NetworkingConfig"]["EndpointsConfig"], "User" in body, body["Hostname"]),
                         ("nueva", {"nueva": {}}, False, "yo"))
        self.assertNotIn("tienda_red", extra)
        self.assertEqual(body["Healthcheck"], {"Test": ["CMD-SHELL", "false"], "Interval": 5, "Timeout": 10**10, "Retries": 3})
        self.assertEqual(len(host["DeviceRequests"]), 1)
        self.assertEqual(host["CapAdd"], ["NET_ADMIN"])
        for network, mode in (("host", "host"), ("none", "none"), ("", "default")):
            body, extra = c.rebuild_body(replace(c.settings, network=network))
            self.assertEqual((body["HostConfig"]["NetworkMode"], "NetworkingConfig" in body, "tienda_red" in extra), (mode, False, False))
        self.assertEqual(c.rebuild_body(replace(c.settings, health="none"))[0]["Healthcheck"], {"Test": ["NONE"]})

    def test_what_podman_adds_is_not_shown(self):
        c = current(lambda i: i["Config"].update(Hostname="abc", Env=["container=podman", "HOSTNAME=abc", "HOME=/root", "HOME2=/", "A=1"]))
        self.assertEqual(c.settings.env, (("HOME2", "/"), ("A", "1")))

    def test_old_oddities_do_not_block_other_changes(self):
        s = replace(current().settings, network="host", hostname="con_guion")
        self.assertEqual(replace(s, memory=512).problem(s), "")
        self.assertTrue(replace(s, hostname="con_otro").problem(s))
        self.assertTrue(s.problem(replace(s, network="")))

    def test_problems(self):
        s = current().settings
        self.assertIn("6 MB", replace(s, memory=3).problem())
        self.assertIn("mismo nombre", replace(s, env=(("A", "1"), ("A", "2"))).problem())
        self.assertEqual(replace(s, ports=(Port(0, 1), Port(0, 2))).problem(), "")


@unittest.skipUnless(os.environ.get("BOXEMU_DOCKER_TESTS"), "usa Docker real")
class RealTest(unittest.TestCase):
    def setUp(self):
        self.host, self.name = ContainerHost(DOCKER), "boxemu-test-" + uuid.uuid4().hex[:6]
        self.mine, self.volumes = [], set()

    def tearDown(self):
        for cid in self.mine:  # solo los identificadores que creó esta prueba
            try:
                self.volumes |= {m["Name"] for m in self.host._inspect(cid)["Mounts"]}
                self.host._call("DELETE", f"/containers/{cid}", 60, force=1, v=1)
            except NotFound:
                pass
        for volume in self.volumes & self.host.volumes():  # al crearlo de nuevo, el volumen ya no se va solo
            self.host.delete_medium("volume", volume)
        self.assertFalse([c.name for c in self.host.list_vms() if c.name.startswith(self.name)])

    def make(self, command="while :; do sleep 0.2; done", **host):
        body = {"Image": "alpine:3", "Cmd": ["sh", "-c", f"trap 'exit 0' TERM; {command}"], "Env": ["UNO=1"],
                "Volumes": {"/anonimo": {}}, "Labels": {"mia": "si"},
                "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}, "CapAdd": ["NET_ADMIN"], **host}}
        cid = json.loads(self.host._call("POST", "/containers/create", 60, body, name=self.name))["Id"]
        self.mine.append(cid)
        self.host.start(cid)
        return cid

    def run_in(self, cid, command):
        import subprocess
        return subprocess.run(["docker", "exec", cid, "sh", "-c", command], capture_output=True, text=True).stdout

    def test_live_changes(self):
        cid = self.make()
        started = self.host._inspect(cid)["State"]["StartedAt"]
        old = self.host.configuration(cid).settings
        new = replace(old, name=self.name + "-b", memory=64, cpus=0.5, restart="on-failure")
        self.assertEqual(self.host.reconfigure(cid, new), (cid, ""))
        self.assertEqual(self.host.configuration(cid).settings, new)
        self.assertEqual(self.run_in(cid, "cat /sys/fs/cgroup/memory.max").strip(), str(64 * MB))
        self.host.reconfigure(cid, replace(new, memory=0, cpus=0))
        after = self.host.configuration(cid)
        self.assertEqual((after.settings.memory, after.settings.cpus), (0, 0))
        self.assertGreater(int(self.run_in(cid, "cat /sys/fs/cgroup/memory.max")), 1024 * MB)
        self.assertEqual(after.info["State"]["StartedAt"], started)  # no se detuvo

    def test_rebuild(self):
        cid = self.make()
        self.run_in(cid, "echo dato > /anonimo/f; echo fuera > /fuera")
        old, port = self.host.configuration(cid).settings, suggest_port(20000)
        fresh, before = self.host.reconfigure(cid, replace(old, ports=(Port(port, 80),), env=(("DOS", "2"),)))
        self.mine.append(fresh)
        self.assertEqual(before, cid)
        c, previous = self.host.get(fresh), self.host.get(cid)
        self.assertEqual((c.name, c.state, c.ports), (self.name, RUNNING, (f"{port} → 80/tcp (solo este equipo)",)))
        self.assertEqual(self.run_in(fresh, "cat /anonimo/f; echo $UNO$DOS; ls /fuera 2>/dev/null"), "dato\n2\n")
        info = self.host._inspect(fresh)
        self.assertEqual((info["HostConfig"]["CapAdd"], info["Config"]["Labels"]["mia"], info["Config"]["Image"],
                          info["HostConfig"]["RestartPolicy"]["Name"]),
                         (self.host._inspect(cid)["HostConfig"]["CapAdd"], "si", "alpine:3", "unless-stopped"))
        self.assertEqual((previous.name, previous.state), (self.name + "-anterior", OFF))
        self.assertEqual(self.host._inspect(cid)["HostConfig"]["RestartPolicy"]["Name"], "no")
        # Eliminar el anterior con sus volúmenes no se lleva el que ya usa el nuevo.
        self.host.delete(cid, True)
        self.assertEqual(self.run_in(fresh, "cat /anonimo/f"), "dato\n")

    def test_goes_back_when_it_fails(self):
        import socket
        cid = self.make('[ "$MAL" ] && { echo no puedo >&2; exit 3; }; while :; do sleep 0.2; done')
        self.run_in(cid, "echo dato > /anonimo/f")
        old = self.host.configuration(cid).settings
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            for new, text in ((replace(old, env=(("MAL", "1"),)), "no puedo"),
                              (replace(old, ports=(Port(busy.getsockname()[1], 80),)), "in use")):
                with self.assertRaises(BackendError) as caught:
                    self.host.reconfigure(cid, new)
                self.assertIn(text, str(caught.exception))
                self.assertIn("No se cambió nada", str(caught.exception))
                self.assertEqual(self.host.configuration(cid).settings, old)
                self.assertEqual(self.host.get(cid).state, RUNNING)
                self.assertEqual(self.run_in(cid, "cat /anonimo/f"), "dato\n")
                self.assertEqual([c.uuid for c in self.host.list_vms() if c.name.startswith(self.name)], [cid])


if __name__ == "__main__":
    unittest.main()
