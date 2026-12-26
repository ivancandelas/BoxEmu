"""«docker run» pegado y opciones avanzadas al crear."""
import os
import subprocess
import time
import unittest
import uuid
from dataclasses import replace
from pathlib import Path

from boxemu import docker_run
from boxemu.backend import BackendError
from boxemu.containers import DOCKER, ContainerHost
from boxemu.recipes import NVIDIA, Mount, NewContainer, Port, warnings


class ParseTest(unittest.TestCase):
    def test_typical_page(self):
        spec, ignored = docker_run.parse("""$ sudo docker run -d \\
            --name=jellyfin --user 1000:1000 -p 8096:8096/tcp -p 7359:7359/udp -p127.0.0.1:80:8080 \\
            -v "$HOME/config":/config -v cache:/cache:ro,z --mount type=bind,source=/srv/media,target=/media,readonly \\
            -e TZ=Europe/Madrid --env 'CLAVE=a = b' --restart=unless-stopped --net host --cpus 1.5 -m 512m --shm-size=1g \\
            --gpus all --cap-add NET_ADMIN --label mia=si jellyfin/jellyfin:10 --opcion "dos palabras" """)
        self.assertEqual(ignored, [])
        self.assertEqual((spec.name, spec.image, spec.command), ("jellyfin", "jellyfin/jellyfin:10", "--opcion 'dos palabras'"))
        self.assertEqual(spec.ports, (Port(8096, 8096, "tcp", False), Port(7359, 7359, "udp", False), Port(80, 8080, "tcp", True)))
        self.assertEqual(spec.mounts, (Mount(f"{Path.home()}/config", "/config"), Mount("cache", "/cache", True), Mount("/srv/media", "/media", True)))
        self.assertEqual(spec.env, (("TZ", "Europe/Madrid"), ("CLAVE", "a = b")))
        self.assertEqual((spec.restart, spec.network, spec.cpus, spec.memory, spec.shm, spec.gpu, spec.caps, spec.labels, spec.user),
                         ("unless-stopped", "host", 1.5, 512, 1024, NVIDIA, ("NET_ADMIN",), (("mia", "si"),), "1000:1000"))

    def test_joined_flags_and_defaults(self):
        spec, ignored = docker_run.parse("docker container run -itdp 81:80 -v /datos nginx")
        self.assertEqual((spec.ports, spec.tty, ignored), ((Port(81, 80, "tcp", False),), True, []))
        self.assertEqual(spec.mounts, (Mount("nginx_datos", "/datos"),))
        self.assertEqual(docker_run.parse("docker run nginx", {"nginx"})[0].name, "nginx-2")

    def test_what_is_not_applied_is_told(self):
        _, ignored = docker_run.parse("docker run --rm -p 1-3:1-3 -v ./aqui:/x -v $PWD:/y --ulimit nofile=9 --restart rara alpine")
        self.assertEqual(ignored, ["--rm", "--publish 1-3:1-3", "--volume ./aqui:/x", "--volume $PWD:/y", "--ulimit nofile=9", "--restart rara"])

    def test_errors(self):
        for bad in ("", "ls", "docker ps", "docker run", "docker run -p", "docker run 'x"):
            with self.assertRaises(BackendError, msg=bad):
                docker_run.parse(bad)

    def test_api(self):
        spec = NewContainer("a", "b", network="red", user="5", hostname="yo", health="true", gpu=NVIDIA, cpus=.5, devices=("/dev/a:/dev/b",),
                            entrypoint="sh -c", tty=True, privileged=True)
        body = spec.to_api()
        host = body["HostConfig"]
        self.assertEqual((body["User"], body["Hostname"], body["Entrypoint"], body["Healthcheck"]["Test"]), ("5", "yo", ["sh", "-c"], ["CMD-SHELL", "true"]))
        self.assertEqual((host["NetworkMode"], host["NanoCpus"], host["Devices"][0]["PathInContainer"]), ("red", 5 * 10**8, "/dev/b"))
        self.assertTrue(any("--privileged" in w for w in warnings(spec)))
        self.assertTrue(replace(spec, network="host", ports=(Port(1, 1),)).problem())
        self.assertEqual(set(NewContainer("a", "b").to_api()["HostConfig"]), {"PortBindings", "RestartPolicy", "Memory", "Mounts"})


@unittest.skipUnless(os.environ.get("BOXEMU_DOCKER_TESTS"), "usa Docker de verdad")
class RealTest(unittest.TestCase):
    def test_advanced(self):
        name = "boxemu-test-" + uuid.uuid4().hex[:6]
        spec, _ = docker_run.parse(f"docker run --name {name} --hostname yo -u 1000 --cpus .5 --health-cmd true --network none --init --add-host otro:10.0.0.9 "
                                   "-w /tmp --shm-size 32m alpine sh -c 'hostname; id -u; pwd; grep otro /etc/hosts; df -m /dev/shm; sleep 30'")
        host = ContainerHost(DOCKER)
        try:
            cid = host.create(spec)
            for _ in range(50):  # el programa tarda un momento en escribir
                text = host.log_text(host.get(cid))
                if " 32 " in text:
                    break
                time.sleep(0.1)
            for part in ("yo\n1000\n/tmp\n10.0.0.9", " 32 "):
                self.assertIn(part, text)
            self.assertEqual(host._inspect(cid)["State"]["Health"]["Status"], "starting")
        finally:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)


if __name__ == "__main__":
    unittest.main()
