"""Conexiones de distintos hipervisores; usa el controlador «test» de libvirt."""
import unittest

from boxemu.backend import Host


class HostTest(unittest.TestCase):
    def test_uri_properties(self):
        cases = {  # uri: (session, local, can_create)
            "qemu:///session": (True, True, True),
            "qemu:///system": (False, True, True),
            "qemu+ssh://yo@servidor/system?no_tty=1": (False, False, True),
            "lxc:///system": (False, True, False),
            "xen:///system": (False, True, False),
        }
        for uri, expected in cases.items():
            h = Host(uri)
            self.assertEqual((h.session, h.local, h.can_create), expected, uri)

    def test_foreign_driver_is_manageable(self):
        h = Host("test:///default")
        vm = h.list_vms()[0]
        self.assertEqual(vm.state, "running")
        h.pause(vm.uuid)
        self.assertEqual(h.get(vm.uuid).state, "paused")
        h.start(vm.uuid)
        h.power_off(vm.uuid)
        self.assertEqual(h.get(vm.uuid).state, "off")


if __name__ == "__main__":
    unittest.main()
