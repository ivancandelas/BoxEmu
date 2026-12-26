"""Claves de registros privados y Docker en otro equipo, sin red."""
import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from boxemu import registries
from boxemu.backend import BackendError
from boxemu.containers import ContainerHost, is_container_uri, parse_container, web_url


class RegistriesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        patch = mock.patch.dict(os.environ, {"DOCKER_CONFIG": tmp.name, "PATH": f"{tmp.name}:{os.environ['PATH']}"})
        patch.start()
        self.addCleanup(patch.stop)

    def config(self, data):
        (self.folder / "config.json").write_text(json.dumps(data))

    def test_only_its_server_gets_the_password(self):
        self.config({"auths": {registries.HUB_KEY: {"auth": base64.b64encode(b"ana:se:creta").decode()}, "https://ghcr.io": {"identitytoken": "t"}}})
        self.assertEqual(registries.credentials("docker.io")["password"], "se:creta")
        sent = json.loads(base64.urlsafe_b64decode(registries.header("ana/app:1")["X-Registry-Auth"]))
        self.assertEqual(sent["username"], "ana")
        self.assertEqual(registries.credentials("ghcr.io")["identitytoken"], "t")
        self.assertEqual(registries.header("quay.io/ana/app"), {})
        self.assertEqual(registries.signed_in(), ["docker.io", "ghcr.io"])
        self.assertTrue(registries.keeps_plain_text())

    def test_desktop_keyring(self):
        helper = self.folder / "docker-credential-prueba"
        helper.write_text('#!/bin/sh\nread s\n[ "$1" = list ] && echo \'{"quay.io": "ana"}\' && exit\n'
                          '[ "$s" = quay.io ] && echo \'{"Username": "ana", "Secret": "x"}\' || { echo no; exit 1; }\n')
        helper.chmod(0o755)
        self.config({"credsStore": "prueba"})
        self.assertEqual(registries.credentials("quay.io")["password"], "x")
        self.assertIsNone(registries.credentials("ghcr.io"))
        self.assertEqual(registries.signed_in(), ["quay.io"])
        self.config({"credsStore": "../mala"})
        self.assertIsNone(registries.credentials("quay.io"))

    def test_broken_or_missing_configuration(self):
        self.assertEqual(registries.signed_in(), [])
        (self.folder / "config.json").write_text("[")
        self.assertIsNone(registries.credentials("docker.io"))
        for bad in (("-x", "a", "b"), ("ghcr.io", "", "b"), ("ghcr.io", "--help", "b"), ("ghcr.io", "a", "")):
            with self.assertRaises(BackendError):
                registries.login(["false"], *bad)

    def test_servers(self):
        for image, server in (("nginx", "docker.io"), ("ana/app", "docker.io"), ("ghcr.io/a/b:1", "ghcr.io"), ("localhost/a", "localhost"),
                              ("equipo:5000/a", "equipo:5000")):
            self.assertEqual(registries.server_of(image), server)


class RemoteTest(unittest.TestCase):
    def test_uri(self):
        host = ContainerHost("docker+ssh://ana@servidor:2200")
        self.assertTrue(is_container_uri(host.uri))
        self.assertEqual((host.local, host.ssh, host.scheme), (False, ["-p", "2200", "ana@servidor"], "docker"))
        self.assertEqual(host.cli(), ["docker", "-H", "ssh://ana@servidor:2200"])
        for bad in ("docker+ssh://-oProxyCommand=x", "docker+ssh://", "docker+ssh://ana@-x"):
            with self.assertRaises(BackendError, msg=bad):
                ContainerHost(bad)

    def test_pages_open_on_the_other_computer(self):
        port = lambda ip: parse_container("docker+ssh://ana@servidor", {"Id": "1", "Names": ["/a"], "State": "running", "Ports": [
            {"IP": ip, "PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"}]})
        self.assertEqual(web_url(port("0.0.0.0")), "http://servidor:8080")
        self.assertEqual(web_url(port("127.0.0.1")), "")
        self.assertEqual(port("0.0.0.0").kind, "docker")


if __name__ == "__main__":
    unittest.main()
