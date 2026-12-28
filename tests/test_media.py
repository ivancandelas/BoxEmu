import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path

from boxemu import hub, media
from boxemu.backend import BackendError
from boxemu.media import DISK, IMAGE, Medium


class FakeHost:
    def __init__(self, uri, *items, broken=False):
        self.uri, self.items, self.broken, self.deleted = uri, list(items), broken, []

    def media(self):
        if self.broken:
            raise BackendError("sin conexión")
        return self.items

    def delete_medium(self, kind, name):
        self.deleted.append(name)


A = Medium(DISK, "a", "/d/x.qcow2", "x", "p", 10)


class MediaTest(unittest.TestCase):
    def test_same_file_in_two_connections(self):
        hosts = [FakeHost("a", A), FakeHost("b", replace(A, uri="b", used_by=("vm",)))]
        items, _ = media.collect(hosts)
        self.assertEqual([(m.uri, m.used_by) for m in items], [("a", ("vm",))])
        self.assertIn("lo usa vm", media.delete(hosts, [A])[0])  # se comprueba de nuevo, no se confía en la lista
        self.assertEqual(hosts[0].deleted, [])

    def test_slow_connection_does_not_hide_the_rest(self):
        shown = threading.Event()

        class Slow(FakeHost):
            def media(self):
                return [*super().media()] if shown.wait(10) else []
        parts = []

        def partial(result):
            parts.append([m.name for m in result[0]])
            shown.set()
        hosts = [Slow("b", replace(A, uri="b", id="/d/y", name="y")), FakeHost("a", A), FakeHost("c", broken=True)]
        items, problems = media.collect(hosts, partial)
        self.assertIn(["x"], parts)
        self.assertEqual(([m.name for m in items], len(problems)), (["x", "y"], 1))

    def test_delete(self):
        host = FakeHost("a", A)
        self.assertEqual((media.delete([host], [A]), host.deleted), ([], ["/d/x.qcow2"]))
        down = FakeHost("b", broken=True)
        host.deleted.clear()
        with self.assertRaisesRegex(BackendError, "no se borró"):
            media.delete([host, down], [A])
        self.assertEqual(host.deleted, [])
        image = Medium(IMAGE, "docker:///system", "i:1", "i:1", "Docker", 1)
        docker = FakeHost("docker:///system", image)
        self.assertEqual((media.delete([docker, down], [image]), docker.deleted), ([], ["i:1"]))

    def test_loose_qemu_protects_its_disks(self):
        class Loose:
            uri = "l"

            def disk_users(self):
                return {str(path): {"suelta"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "x.qcow2"
            items, _ = media.collect([Loose(), FakeHost("a", replace(A, id=str(path)))])
        self.assertEqual(items[0].used_by, ("suelta",))


class ApartTest(unittest.TestCase):
    def test_remote_disks_are_not_local_files(self):
        """Dos servidores pueden tener discos con el mismo nombre, y ninguno tiene que ver con los archivos de aquí."""
        key = "pve|local-lvm:vm-1-disk-0"
        one, two = (FakeHost(f"proxmox://a@pve!b@{n}:8006", Medium(DISK, f"proxmox://a@pve!b@{n}:8006", key, "vm-1-disk-0", "local-lvm", 1)) for n in "xy")
        items, _ = media.collect([one, two])
        self.assertEqual([(m.uri, m.id) for m in items], [(one.uri, key), (two.uri, key)])
        down = FakeHost("a", broken=True)  # lo de aquí no impide borrar lo de allá, ni al revés
        self.assertEqual((media.delete([one, two, down], [items[1]]), one.deleted, two.deleted), ([], [], [key]))
        broken = FakeHost(one.uri, broken=True)
        self.assertEqual(media.delete([broken, FakeHost("a", A)], [A]), [])

    def test_virtualbox_deletes_its_own(self):
        """Un disco registrado en VirtualBox que está en una carpeta de libvirt lo borra VirtualBox."""
        libvirt, vbox = FakeHost("a", A), FakeHost("vbox:///user", replace(A, uri="vbox:///user"))
        items, _ = media.collect([libvirt, vbox])
        self.assertEqual([m.uri for m in items], ["vbox:///user"])

    def test_blocked(self):
        host = FakeHost("vbox:///user", replace(A, uri="vbox:///user", blocked="no se abre"))
        self.assertEqual((media.delete([host], host.items), host.deleted), (["x: no se abre"], []))


class HubTest(unittest.TestCase):
    def test_search(self):
        found = hub.parse_search([{"name": "otro/nginx", "star_count": 900}, {"name": "nginx", "is_official": True}])
        self.assertEqual([(f.name, f.official) for f in found], [("nginx", True), ("otro/nginx", False)])

    def test_tags(self):
        image = lambda arch, size: {"architecture": arch, "os": "linux", "size": size}
        tags = hub.parse_tags({"results": [{"name": "1", "images": [image("arm64", 1), image("amd64", 2)]},
                                           {"name": "solo-arm", "images": [image("arm64", 3)]}]}, "amd64")
        self.assertEqual(tags, [hub.Tag("1", 2)])
        self.assertEqual(hub.suggest_tag("otro/x", tags), "1")
        self.assertEqual(hub.suggest_tag("postgres", tags), "17")
        self.assertEqual(hub.suggest_tag("otro/x", [hub.Tag("latest", 1), *tags]), "latest")


if __name__ == "__main__":
    unittest.main()
