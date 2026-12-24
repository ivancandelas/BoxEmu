import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from boxemu.backend import CRASHED, OFF, PAUSED, RUNNING, SAVED, BackendError, read_tail
from boxemu.external import (LOOSE, LooseQemuHost, VirtualBoxHost, describe_qemu, describe_vbox, is_loose_qemu,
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
