import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from boxemu.backend import CRASHED, OFF, PAUSED, RUNNING, SAVED, BackendError, read_tail
from boxemu.external import (LOOSE, free_port, parse_mediums, LooseQemuHost, VirtualBoxHost, describe_qemu, describe_vbox, is_loose_qemu,
                             parse_vbox)

INFO = r'''name="Con \"comillas\" = ñ"
groups="/Trabajo"
ostype="Ubuntu (64-bit)"
UUID="35514c8d-5882-4b73-a77b-719ee43b2a7d"
CfgFile="/no/x.vbox"
LogFldr="/no/Logs"
memory=2048
cpus=2
firmware="EFI"
VMState="poweroff"
"SATA-0-0"="/discos/a.vdi"
"SATA-ImageUUID-0-0"="1234/5"
"SATA-1-0"="emptydrive"
nic1="nat"
nic2="none"
Forwarding(0)="ssh,tcp,127.0.0.1,2222,,22"
'''
FAKE = '''#!{python}
import sys, pathlib
here = pathlib.Path(__file__).parent
with open(here / "calls", "a") as f: f.write(" ".join(sys.argv[1:]) + "\\n")
state = (here / "state").read_text()
info = (here / "info").read_text()
uuid = "{{35514c8d-5882-4b73-a77b-719ee43b2a7d}}"
if sys.argv[1:3] == ["list", "vms"] or sys.argv[1:3] == ["list", "runningvms"] and state in ("running", "paused"):
    print('"a" ' + uuid)
elif sys.argv[1] == "showvminfo": print(info.replace("poweroff", state))
elif sys.argv[1] == "startvm":
    print("VBoxManage: error: fallo VERR_VMX_IN_VMX_ROOT_MODE", file=sys.stderr); sys.exit(1)
'''


A, B, C, D = (f"{n * 8}-7db3-402e-8e75-10f19c4f6cb2" for n in "abcd")
HDDS = f"""UUID:           {A}
Parent UUID:    base
State:          created
Type:           normal (base)
Location:       /discos/Win: 10/uno.vdi
Storage format: VDI
Format variant: dynamic default
Capacity:       2048 MBytes
Size on disk:   100 MBytes
Encryption:     disabled
Property:       AllocationBlockSize=1048576
In use by VMs:  Casa (vieja) (UUID: {A}) [antes (UUID: {B})]
                Otra (UUID: {C})
Child UUIDs:    {B}

UUID:           {B}
Parent UUID:    {A}
State:          created
Location:       /discos/Snapshots/x.vdi
Storage format: VDI
Capacity:       2048 MBytes
Size on disk:   50 MBytes

UUID:           {C}
Parent UUID:    base
State:          inaccessible
Access Error:   Could not open the medium '/usb/dos.vdi'.
VD: error VERR_PATH_NOT_FOUND opening image file
Location:       /usb/dos.vdi
Storage format: VDI
Capacity:       0 MBytes

UUID:           {D}
Parent UUID:    base
State:          created
Location:       /discos/tres.vmdk
Storage format: VMDK
Capacity:       1024 MBytes
Size on disk:   3 MBytes
"""


class LogTest(unittest.TestCase):
    def test_only_the_end(self):
        with tempfile.NamedTemporaryFile() as file:
            path = Path(file.name)
            path.write_text("ñandú\nb\n")
            self.assertEqual(read_tail(path), "ñandú\nb\n")
            path.write_text("primera\nñandú\núltima\n")
            self.assertEqual(read_tail(path, 14), "última\n")  # sin líneas ni letras a medias


class ExternalTest(unittest.TestCase):
    def test_describe_vbox(self):
        data = parse_vbox(INFO)
        vm = describe_vbox("vbox:///user", data)
        self.assertEqual((vm.name, vm.state, vm.group, vm.os_id, vm.kind),
                         ('Con "comillas" = ñ', OFF, "Trabajo", "linux", "vbox"))
        blocks = {title: rows for _, title, rows in vm.blocks}
        self.assertEqual(blocks["Almacenamiento"], (("SATA 0", "a.vdi"),))
        self.assertEqual(blocks["Red"], (("Adaptador 1", "NAT"), ("Puerto ssh", "127.0.0.1:2222 → 22/tcp")))
        for name, state in (("saved", SAVED), ("paused", PAUSED), ("aborted", CRASHED)):
            self.assertEqual(describe_vbox("", data | {"VMState": name}).state, state)

    def test_vbox_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "VBoxManage").write_text(FAKE.format(python=sys.executable))
            (folder / "VBoxManage").chmod(0o755)
            (folder / "info").write_text(INFO)
            calls = lambda: (folder / "calls").read_text().count("showvminfo")
            with mock.patch.dict(os.environ, PATH=f"{tmp}:{os.environ['PATH']}"):
                host = VirtualBoxHost()
                (folder / "state").write_text("poweroff")
                uuid = host.list_vms()[0].uuid
                host.list_vms()
                self.assertEqual(calls(), 1)  # apagada y sin cambios: no se vuelve a leer
                with self.assertRaisesRegex(BackendError, "KVM la tiene ocupada"):
                    host.start(uuid)
                (folder / "state").write_text("running")
                self.assertEqual(host.get(uuid).state, RUNNING)
                (folder / "state").write_text("saved")
                self.assertEqual(host.get(uuid).state, SAVED)

    def test_window_already_open(self):
        """Se pone delante; si no se puede, se dice."""
        host = VirtualBoxHost()
        with mock.patch.object(host, "get", return_value=mock.Mock(window=True)), mock.patch.object(host, "_window_pids", return_value=[7]), \
                mock.patch("boxemu.external.present") as present:
            self.assertEqual(host.window_command("u"), [])
            present.assert_called_once_with([7])
            present.return_value = False
            with self.assertRaisesRegex(BackendError, "ya tiene"):
                host.window_command("u")
            host.get.return_value.window = False
            self.assertEqual(host.window_command("u")[0], "VirtualBoxVM")

    def test_vbox_disks(self):
        self.assertEqual(len(parse_mediums(HDDS)), 4)
        host, ran = VirtualBoxHost(), []

        def run(*args, timeout=60):
            ran.append(args)
            return HDDS if args[:2] == ("list", "hdds") else ""
        with mock.patch.object(host, "_run", run), mock.patch.object(os.path, "isabs", lambda p: str(p).startswith("/")):
            one, two, three = host.media()
            self.assertEqual((one.used_by, one.size >> 20, one.capacity >> 20, one.grows, one.blocked, one.name),
                             (("Casa (vieja)", "Otra"), 150, 2048, False, "", "uno.vdi"))
            self.assertEqual((two.size, two.capacity, two.grows, bool(two.blocked), two.used_by), (-1, 0, False, True, ()))
            self.assertEqual((three.used_by, three.blocked, three.grows), ((), "", False))
            for path in (one.id, two.id, "/no/existe.vdi"):
                with self.assertRaises(BackendError):
                    host.delete_medium("disk", path)
            with self.assertRaisesRegex(BackendError, "instantáneas"):
                host.resize_disk(one.id, 5)
            self.assertFalse([a for a in ran if a[0] != "list"])
            host.delete_medium("disk", three.id)
            self.assertEqual(ran[-1], ("closemedium", "disk", D, "--delete"))

    def test_vbox_copy_and_unplug(self):
        """Se copia lo que el disco tiene ahora, y no se toca el de una máquina encendida."""
        host, copied, ran = VirtualBoxHost(), [], []
        in_use = f"In use by VMs:  Casa (vieja) (UUID: {A}) [antes (UUID: {B})]\n                Otra (UUID: {C})"
        text = [HDDS.replace(in_use, f"In use by VMs:  Casa (UUID: {A}) [antes (UUID: {B})]").replace("Size on disk:   50 MBytes", f"Size on disk:   50 MBytes\nIn use by VMs:  Casa (UUID: {A})")]
        vm = mock.Mock(uuid=A, state=OFF)
        vm.name = "Casa"

        def run(*args, timeout=60):
            ran.append(args)
            return text[0] if args[:2] == ("list", "hdds") else f'"Mi SATA-1-2-0"="/x"\n"Mi SATA-1-ImageUUID-2-0"="{A}"\n' if args[0] == "showvminfo" else ""
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(host, "_run", run), mock.patch.object(host, "list_vms", lambda: [vm]), \
                mock.patch.object(host, "_copy", lambda *a: copied.append(a)), mock.patch.object(os.path, "isabs", lambda p: str(p).startswith("/")):
            one, _, three = host.media()
            path = host.duplicate_disk(one.id, folder, "la copia")
            self.assertEqual((copied.pop()[0], Path(path).name), (B, "la-copia.vdi"))
            host.duplicate_disk(three.id, folder, "tres")
            self.assertEqual(copied.pop()[0], D)
            with self.assertRaisesRegex(BackendError, "instantáneas"):
                host.unplug_disk(one.id)
            vm.state = RUNNING
            with self.assertRaisesRegex(BackendError, "apagar"):
                host.duplicate_disk(one.id, folder, "otra")
            text[0] = HDDS.split("\n\n")[0].replace(in_use, f"In use by VMs:  Casa (UUID: {A})")
            with self.assertRaisesRegex(BackendError, "apagar"):
                host.unplug_disk(one.id)
            self.assertFalse(copied or [a for a in ran if a[0] == "storageattach"])
            vm.state = OFF
            host.unplug_disk(one.id)
            self.assertEqual(ran[-1], ("storageattach", A, "--storagectl", "Mi SATA-1", "--port", "2", "--device", "0", "--medium", "none"))

    def test_vbox_edit_compact_and_forget(self):
        host, ran, watched = VirtualBoxHost(), [], []
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "uno.vdi")
            path.write_bytes(b"x" * 100)
            block = lambda where, state="created", used="": (f"UUID:           {A}\nParent UUID:    base\nState:          {state}\nLocation:       {where}\nStorage format: VDI\n"
                                                             f"Capacity:       2048 MBytes\nSize on disk:   1 MBytes\n{used}")
            text, vm = [block(path, used=f"In use by VMs:  Casa (UUID: {B})\n")], mock.Mock(uuid=B, state=RUNNING)
            vm.name = "Casa"
            with mock.patch.object(host, "_run", lambda *a, timeout=60: (ran.append(a), text[0] if a[:2] == ("list", "hdds") else "")[1]), \
                    mock.patch.object(host, "_watch", lambda args, *_: watched.append(args)), mock.patch.object(host, "list_vms", lambda: [vm]):
                for act in (lambda: host.edit_disk(str(path), folder, "dos"), lambda: host.compact(str(path))):
                    with self.assertRaisesRegex(BackendError, "apagar"):
                        act()
                vm.state = OFF
                self.assertEqual(host.edit_disk(str(path), folder, "dos ñ"), str(Path(folder, "dos-ñ.vdi")))
                self.assertEqual(watched.pop(), ["modifymedium", "disk", A, "--move", str(Path(folder, "dos-ñ.vdi"))])
                self.assertEqual(host.edit_disk(str(path), folder, "uno", 3), str(path))  # solo el tamaño: no se mueve
                self.assertEqual((ran[-1], watched), (("modifymedium", "disk", A, "--resize", "3072"), []))
                Path(folder, "ya.vdi").touch()
                with self.assertRaises(BackendError):
                    host.edit_disk(str(path), folder, "ya", 3)
                self.assertEqual(host.compact(str(path)), 0)
                self.assertEqual(watched.pop(), ["modifymedium", "disk", A, "--compact"])
                with self.assertRaises(BackendError):
                    host.forget_disk(str(path))  # lo usa una máquina
                text[0] = block(path)
                with self.assertRaisesRegex(BackendError, "sigue"):
                    host.forget_disk(str(path))  # el archivo volvió
                text[0] = block(path, "inaccessible")
                host.forget_disk(str(path))
                self.assertEqual(ran[-1], ("closemedium", "disk", A))  # sin --delete
                with mock.patch.object(host, "_copy", side_effect=BackendError("no se pudo")), self.assertRaises(BackendError):
                    host.import_disk("/otro/x.vmdk", folder, "x")
                self.assertEqual(ran[-1], ("closemedium", "disk", "/otro/x.vmdk"))

    def test_vbox_free_port(self):
        ide = {"storagecontrollername0": "IDE", "storagecontrollertype0": "PIIX4", "storagecontrollerportcount0": "2", "storagecontrollermaxportcount0": "2",
               "IDE-0-0": "/a.vdi", "IDE-0-1": "none", "IDE-1-0": "none"}
        sata = {"storagecontrollername1": "SATA-1", "storagecontrollertype1": "IntelAhci", "storagecontrollerportcount1": "1",
                "storagecontrollermaxportcount1": "30", "SATA-1-0-0": "/b.vdi"}
        self.assertEqual(free_port(ide), ("IDE", 0, 1, 0))
        self.assertEqual(free_port(ide | sata), ("SATA-1", 1, 0, 2))
        self.assertEqual(free_port(ide | sata | {"SATA-1-0-0": "none"}), ("SATA-1", 0, 0, 0))
        self.assertIsNone(free_port({"storagecontrollername0": "Floppy", "storagecontrollertype0": "I82078", "Floppy-0-0": "none"}))

    def test_describe_qemu(self):
        vm = describe_qemu(LOOSE, "1-2", "/usr/bin/qemu-system-aarch64", [
            "qemu-system-aarch64", "-enable-kvm", "-m", "size=2G", "-smp", "4,cores=2", "-S", "-drive",
            "if=virtio,file=/d/ubuntu.qcow2", "-vnc", ":3", "-qmp", "unix:q.sock,server,nowait"], "/d")
        self.assertEqual((vm.name, vm.kind, vm.os_id), ("ubuntu", "kvm", "linux"))
        self.assertIn("pause", vm.can)
        text = str(vm.blocks)
        for part in ("'4'", "aarch64", "VNC :3", "2G"):
            self.assertIn(part, text)
        vm = describe_qemu(LOOSE, "1-2", "qemu", ["qemu", "-kernel", "k/vmlinuz-7.0"], "/tmp/pruebas")
        self.assertEqual(vm.name, "QEMU en pruebas")  # «vmlinuz» no diría nada
        vm = describe_qemu(LOOSE, "1-2", "qemu-system-x86_64", ["qemu-system-x86_64", "disco.img"], "/")
        self.assertEqual((vm.name, vm.kind, vm.can), ("disco", "qemu", frozenset({"poweroff"})))

    def test_which_processes(self):
        self.assertTrue(is_loose_qemu(["/usr/bin/qemu-system-x86_64", "a.img"]))
        self.assertTrue(is_loose_qemu(["/usr/libexec/qemu-kvm"]))
        self.assertFalse(is_loose_qemu(["qemu-img", "convert"]))
        self.assertFalse(is_loose_qemu(["vim", "qemu-system-x86_64"]))
        self.assertFalse(is_loose_qemu(["qemu-system-x86_64", "-object",
                                        '{"file":"/run/user/1/libvirt/qemu/run/x/master-key.aes"}']))


@unittest.skipUnless(os.environ.get("BOXEMU_QEMU_TESTS"), "requiere BOXEMU_QEMU_TESTS=1")
class LooseQemuTest(unittest.TestCase):
    def test_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, qmp in (("con", ["-qmp", "unix:q.sock,server,nowait"]), ("sin", [])):
                proc = subprocess.Popen(["qemu-system-x86_64", "-name", f"boxemu-test-{name}", "-m", "64",
                                         "-display", "none", "-net", "none", *qmp], cwd=tmp)
                self.addCleanup(proc.wait)
                self.addCleanup(proc.kill)
                time.sleep(1)
                host = LooseQemuHost()
                vm = next(v for v in host.list_vms() if v.name == f"boxemu-test-{name}")
                self.assertTrue(vm.uuid.startswith(f"{proc.pid}-"))
                if qmp:
                    host.pause(vm.uuid)
                    self.assertEqual(host.get(vm.uuid).state, PAUSED)
                    host.start(vm.uuid)
                    self.assertEqual(host.get(vm.uuid).state, RUNNING)
                    host.reset(vm.uuid)
                with self.assertRaisesRegex(BackendError, "ya terminó"):
                    host.power_off(f"{proc.pid}-1")  # mismo número, otro proceso
                self.assertIsNone(proc.poll())
                host.power_off(vm.uuid)
                self.assertEqual(proc.wait(10), 0)


if __name__ == "__main__":
    unittest.main()
