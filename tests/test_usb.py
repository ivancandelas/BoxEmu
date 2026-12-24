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
from boxemu.domxml import UsbFilter, new_domain


class MountedTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for target, name in (("SYS", ""), ("MOUNTS", "mountinfo"), ("UDEV", "udev")):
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

    def describe(self, folder, **files):
        for name, text in files.items():
            (folder / name).write_text(text + "\n")

    def test_identify(self):
        self.describe(self.stick, idVendor="0951", idProduct="1666", serial="A1", manufacturer="Kingston",
                      product="DataTraveler", bDeviceClass="00")
        self.describe(self.hub, idVendor="03f0", idProduct="079d", bDeviceClass="09")
        keyboard, network = self.device("2-3", 2, 3), self.device("2-4", 2, 4)
        self.describe(keyboard, idVendor="3151", idProduct="5006", dev="189:5", bDeviceClass="00")
        (keyboard / "2-3:1.0").mkdir()
        self.describe(keyboard / "2-3:1.0", bInterfaceClass="03", bInterfaceProtocol="01")
        (self.root / "udev").mkdir()
        (self.root / "udev/c189:5").write_text("E:ID_VENDOR_FROM_DATABASE=Acme\nE:ID_MODEL_FROM_DATABASE=Acme K1\n")
        self.describe(network, idVendor="0bda", idProduct="8153", bDeviceClass="00")
        (network / "2-4:1.0/net").mkdir(parents=True)
        self.assertEqual([(d.id.name, d.role) for d in usb.connected()],
                         [("0bda:8153", usb.NETWORK), ("Acme K1", usb.INPUT), ("Kingston DataTraveler", "")])
        self.assertEqual(usb.identify((2, 12)).id, UsbFilter("0951", "1666", "A1"))
        self.assertIsNone(usb.identify((9, 9)))
        self.assertIsNone(usb.question("Memoria", (2, 12)))
        self.assertIn("Acme K1", usb.question("Acme K1", (2, 3))[0])
        self.assertIsNotNone(usb.question("Red", (2, 4)))

    def test_filters_are_saved(self):
        cfg = new_domain("m", "linux", 1024, 1)
        self.assertEqual((cfg.usb_filters, cfg.usb_slots), ([], 3))
        cfg.usb_filters = [UsbFilter("0951", "1666", "A1", "Memoria"), UsbFilter("3151", "5006")]
        again = type(cfg)(cfg.to_xml())
        self.assertEqual([(f.serial, f.name) for f in again.usb_filters], [("A1", "Memoria"), ("", "")])
        again.usb_filters = []
        self.assertEqual(type(cfg)(again.to_xml()).usb_filters, [])

    def automatic(self, filters, held=False):
        """Un equipo con la memoria conectada, sin esperas ni hilos."""
        self.describe(self.stick, idVendor="0951", idProduct="1666", serial="A1", product="Memoria")
        manager, slots, told = mock.Mock(), {}, []
        manager.is_device_connected.return_value = False
        manager.connect_device_async.side_effect = lambda device, _cancel, done: done(manager, None)
        devices = usb.UsbDevices(manager, lambda _m, name, slot: slots.__setitem__(name, slot))
        stick = SimpleNamespace(get_description=lambda f: "Memoria" + (" 2-12" if "%d" in f else ""))

        def run(work, done, failed):
            try:
                result = work()
            except Exception as exc:
                return failed(exc)
            done(result)
        for patch in (mock.patch("boxemu.usb._held_by_another", return_value=held),
                      mock.patch("boxemu.usb.unmount")):
            self.unmount = patch.start()
            self.addCleanup(patch.stop)
        devices.automate(lambda: filters, run, lambda _ms, slot: slot(), told.append)
        return manager, slots, stick, told, devices

    def test_passed_by_itself(self):
        wanted = [UsbFilter("0951", "1666", "A1")]
        self.mounts("90 22 8:33 / /media/a rw - exfat /dev/sdz1 rw\n")
        manager, slots, stick, told, devices = self.automatic(wanted)
        slots["device-added"](None, stick)
        self.assertEqual((manager.connect_device_async.call_count, devices.passed, len(told)), (1, {(2, 12)}, 1))
        self.unmount.assert_called_once_with([("/dev/sdz1", "/media/a")])  # nunca sin desmontar
        slots["device-added"](None, stick)  # devuelto al equipo: no se le vuelve a quitar
        self.assertEqual(manager.connect_device_async.call_count, 1)

    def test_not_passed(self):
        for filters, held in (([], False), ([UsbFilter("0951", "1666", "OTRA")], False),
                              ([UsbFilter("0951", "1666", "A1")], True)):
            with self.subTest(filters=filters, held=held):
                manager, slots, stick, told, _devices = self.automatic(filters, held)
                slots["device-added"](None, stick)
                self.assertEqual((manager.connect_device_async.called, told), (False, []))

    def test_waits_for_the_channels_and_explains(self):
        wanted = [UsbFilter("0951", "1666", "A1")]
        manager, slots, stick, told, _devices = self.automatic(wanted)
        manager.can_redirect_device.side_effect = [RuntimeError("todavía no"), True]
        slots["device-added"](None, stick)
        self.assertTrue(manager.connect_device_async.called)
        manager, slots, stick, told, _devices = self.automatic(wanted)
        manager.can_redirect_device.side_effect = RuntimeError("sin ranuras")
        slots["device-added"](None, stick)
        self.assertFalse(manager.connect_device_async.called)
        self.assertIn("sin ranuras", told[0])
        manager, slots, stick, told, _devices = self.automatic(wanted)
        self.unmount.side_effect = BackendError("ocupada")
        slots["device-added"](None, stick)
        self.assertEqual((manager.connect_device_async.called, told), (False, ["ocupada"]))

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
