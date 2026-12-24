"""Dispositivos USB: lista por señales y qué tiene montado el equipo, con un /sys de mentira."""
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from boxemu import usb
from boxemu.backend import BackendError


class MountedTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for target, name in (("SYS", ""), ("MOUNTS", "mountinfo")):
            patch = mock.patch.object(usb, target, self.root / name)
            patch.start()
            self.addCleanup(patch.stop)
        self.hub, self.stick = self.device("2-1", 2, 7), self.device("2-1/2-1.4", 2, 12)
        self.block(self.stick / "2-1.4:1.0/host4/block/sdz", "8:32")
        self.block(self.stick / "2-1.4:1.0/host4/block/sdz/sdz1", "8:33", "partition")
        self.block(self.stick / "2-1.4:1.0/host4/block/sdz/sdz2", "8:34", "partition")
        luks = self.root / "devices/virtual/block/dm-5"
        self.block(luks, "252:5")
        (self.stick / "2-1.4:1.0/host4/block/sdz/sdz2/holders").mkdir()
        (self.stick / "2-1.4:1.0/host4/block/sdz/sdz2/holders/dm-5").symlink_to(luks)
        self.mounts("")

    def device(self, path, bus, number):
        folder = self.root / "devices/usb2" / path
        folder.mkdir(parents=True)
        (folder / "busnum").write_text(f"{bus}\n")
        (folder / "devnum").write_text(f"{number}\n")
        links = self.root / "bus/usb/devices"
        links.mkdir(parents=True, exist_ok=True)
        (links / folder.name).symlink_to(folder)
        return folder

    @staticmethod
    def block(folder, number, *files):
        folder.mkdir(parents=True)
        (folder / "dev").write_text(number + "\n")
        for name in files:
            (folder / name).write_text("1\n")

    def mounts(self, text):
        (self.root / "mountinfo").write_text("22 1 252:0 / / rw shared:1 - ext4 /dev/mapper/sistema rw\n" + text)

    def test_mounted(self):
        self.assertEqual(usb.mounted((2, 12)), [])
        self.mounts("90 22 8:33 / /media/a/Mi\\040memoria rw shared:5 - exfat /dev/sdz1 rw\n"
                    "91 22 252:5 / /media/a/cifrada rw - ext4 /dev/mapper/luks-1 rw\n"
                    "92 22 0:77 / /media/a/btrfs rw - btrfs /dev/sdz1 rw\n")
        self.assertEqual(usb.mounted((2, 12)), [("/dev/sdz1", "/media/a/Mi memoria"), ("/dev/dm-5", "/media/a/cifrada"),
                                                ("/dev/sdz1", "/media/a/btrfs")])
        self.assertEqual(usb.mounted((2, 7)), [])  # lo del concentrador no incluye lo que cuelga de él
        self.assertEqual(usb.mounted((1, 12)), [])

    def test_waits_for_the_computer_before_closing(self):
        part = self.stick / "2-1.4:1.0"
        (part / "bInterfaceNumber").write_text("00")
        manager, steps = mock.Mock(), []
        manager.is_device_connected.return_value = True
        slots = {}
        devices = usb.UsbDevices(manager, lambda _m, name, slot: slots.__setitem__(name, slot))
        slots["device-added"](None, SimpleNamespace(get_description=lambda _f: "Memoria 2-12"))

        def step():
            steps.append(1)
            if len(steps) == 3:
                (part / "driver").mkdir()
        disconnect = mock.Mock()
        devices.close(disconnect, step)
        self.assertEqual((steps, manager.disconnect_device.call_count, disconnect.call_count), ([], 1, 1))  # sin usar
        devices.passed.add((2, 12))
        devices.close(disconnect, step)
        self.assertEqual(len(steps), 3)
        (part / "driver").rmdir()
        started = time.monotonic()
        devices.close(disconnect, lambda: None, 0.1)  # nunca se queda esperando
        self.assertLess(time.monotonic() - started, 1)

    def test_unmount(self):
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch("subprocess.run", return_value=done) as run:
            usb.unmount([])
            run.assert_not_called()
            usb.unmount([("/dev/sdz1", "/media/a")])
            self.assertEqual(run.call_args[0][0][-2:], ["-b", "/dev/sdz1"])
            done.returncode, done.stderr = 1, "target is busy"
            with self.assertRaisesRegex(BackendError, "/media/a(.|\\n)*target is busy"):
                usb.unmount([("/dev/sdz1", "/media/a")])
            run.side_effect = FileNotFoundError("udisksctl")
            with self.assertRaises(BackendError):
                usb.unmount([("/dev/sdz1", "/media/a")])

    def test_list(self):
        slots, calls = {}, []
        devices = usb.UsbDevices(None, lambda _m, name, slot: slots.__setitem__(name, slot))
        stop = devices.watch(lambda: calls.append(1))
        a, b, c = (SimpleNamespace(get_description=lambda f, n=n, x=x: f"{n} {x}" if "%d" in f else n)
                   for n, x in (("Memoria", "2-10"), ("Memoria", "2-9"), ("Cámara", "1-3")))
        for device in (a, b, c, c):
            slots["device-added"](None, device)
        self.assertEqual([n for _d, n in devices.listed()], ["Cámara", "Memoria · 2-9", "Memoria · 2-10"])
        slots["device-removed"](None, a)
        self.assertEqual([n for _d, n in devices.listed()], ["Cámara", "Memoria"])
        self.assertEqual(len(calls), 5)
        stop()
        slots["device-removed"](None, b)
        self.assertEqual(len(calls), 5)


if __name__ == "__main__":
    unittest.main()
