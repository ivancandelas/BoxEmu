"""Verificación del equipo con sistemas simulados."""
import os
import subprocess
import sys
import unittest

from boxemu import system_check as sc

CAPS = "<graphics supported='yes'><enum name='type'><value>{}</value></enum></graphics>"


class FakeProbe(sc.Probe):
    """Equipo completo por defecto; `gone` quita piezas."""

    def __init__(self, *gone, version=10_000_000, groups="active", cpu="flags: vmx"):
        self.gone, self.version, self.groups, self.cpu = set(gone), version, groups, cpu

    def which(self, *names):
        return next((f"/usr/bin/{n}" for n in names if n not in self.gone), "")

    def exists(self, *paths):
        return next((p for p in paths if p not in self.gone and "all-paths" not in self.gone), "")

    def read(self, path):
        return self.cpu

    def writable(self, path):
        return f"w:{path}" not in self.gone

    def machine(self):
        return "x86_64"

    def virtiofsd_version(self):
        return 1, 10

    def group_state(self, group):
        return self.groups

    def has_module(self, name):
        return name not in self.gone

    def osinfo(self):
        return "osinfo" not in self.gone

    def spice_gtk(self):
        return "spice-gtk" not in self.gone

    def libvirt_session(self):
        if "session" in self.gone:
            raise RuntimeError("sin servicio")
        return self.version, CAPS.format("vnc" if "spice" in self.gone else "spice")

    def usable_arches(self):
        return {"x86_64", "aarch64", "riscv64"} - self.gone

    def qemu_version(self, binary):
        return "8.2"

    def free_disk_gib(self):
        return 5 if "disk" in self.gone else 100

    def total_ram_gib(self):
        return 16


def system(text, kernel="Linux"):
    return sc.detect_system(kernel, text)


UBUNTU = system('ID=ubuntu\nID_LIKE=debian\nPRETTY_NAME="Ubuntu 24.04"')


def check(key, *gone, on=UBUNTU, **kw):
    return next(c for c in sc.run_checks(on, FakeProbe(*gone, **kw)) if c.key == key)


class SystemCheckTest(unittest.TestCase):
    def test_version_limits_are_not_problems(self):
        checks = {c.key: c for c in sc.run_checks(UBUNTU, FakeProbe())}
        for key, need in (("virtiofs", "11.3"), ("uefi", "10.10")):
            self.assertEqual(checks[key].status, sc.OK)
            self.assertIn(need, checks[key].limit)
        recent = FakeProbe(version=11_003_000)
        recent.virtiofsd_version = lambda: (1, 13)
        self.assertFalse([c.key for c in sc.run_checks(UBUNTU, recent) if c.limit])

    def test_detects_systems(self):
        for text, family in (("ID=linuxmint\nID_LIKE='ubuntu debian'", sc.DEBIAN),
                             ("ID=fedora", sc.FEDORA), ('ID="rocky"\nID_LIKE="rhel centos fedora"', sc.FEDORA),
                             ("ID=manjaro\nID_LIKE=arch", sc.ARCH),
                             ('ID="opensuse-tumbleweed"', sc.SUSE), ("ID=void", sc.LINUX), ("", sc.LINUX)):
            self.assertEqual(system(text).family, family, text)
        self.assertEqual(system("", "Darwin").family, sc.MACOS)
        self.assertEqual(system("", "Windows").family, sc.WINDOWS)

    def test_complete_machine_has_nothing_to_fix(self):
        checks = sc.run_checks(UBUNTU, FakeProbe())
        self.assertEqual([c.key for c in checks if c.status != sc.OK or c.fix], [])
        self.assertEqual(sc.install_all(UBUNTU, checks), "")

    def test_every_row_explains_itself_on_every_system(self):
        everything = ("libvirt", "spice-gtk", "all-paths", "virt-viewer", "swtpm", "newuidmap", "virsh",
                      "libvirtd", "virtqemud", "qemu-system-x86_64", "qemu-system-aarch64")
        systems = [system(f"ID={i}") for i in ("debian", "fedora", "arch", "suse", "void")]
        systems += [system("", k) for k in ("Darwin", "Windows", "FreeBSD")]
        for s in systems:
            for c in sc.run_checks(s, FakeProbe(*everything, cpu="")):
                self.assertTrue(c.purpose and c.impact, c)
                self.assertTrue(c.fix or c.status == sc.OK, (s, c))
            if s.family in sc.INSTALL:
                self.assertTrue(all(s.family in p for p in sc.PACKAGES.values()))

    def test_fix_depends_on_the_system(self):
        self.assertEqual(check("spice-gtk", "spice-gtk").fix,
                         "sudo apt install python3-gi gir1.2-spiceclientgtk-3.0")
        self.assertEqual(check("spice-gtk", "spice-gtk", on=system("ID=fedora")).fix,
                         "sudo dnf install python3-gobject spice-gtk3 gobject-introspection")
        self.assertFalse(check("spice-gtk", "spice-gtk", on=system("ID=void")).command)

    def test_kvm_permission_and_pending_login(self):
        self.assertIn("usermod -aG kvm", check("kvm", "w:/dev/kvm", groups="none").fix)
        self.assertEqual(check("kvm", "w:/dev/kvm", groups="pending").fix, sc.RELOGIN)
        self.assertEqual(check("kvm", "/dev/kvm", cpu="flags: svm").fix, "sudo modprobe kvm_amd")
        self.assertFalse(check("kvm", "/dev/kvm", cpu="").command)

    def test_failures_are_reported_not_raised(self):
        self.assertEqual(check("libvirt", "session").detail, "sin servicio")
        self.assertEqual(check("spice", "spice").status, sc.MISSING)
        self.assertEqual(check("virtiofs", version=9_000_000).status, sc.WARNING)
        self.assertEqual(check("disk", "disk").status, sc.WARNING)

    def test_containers(self):
        sock = "w:/var/run/docker.sock"
        self.assertIn("control total", check("docker", sock).fix)
        self.assertFalse(check("docker", sock).command)
        self.assertEqual(check("docker", sock, "docker").fix, "sudo apt install docker.io")
        self.assertIn("systemctl", check("docker", sock, "/var/run/docker.sock").fix)
        podman = f"w:/run/user/{sc.Probe().user_id()}/podman/podman.sock"
        self.assertIn("--user", check("podman", podman).fix)
        socks = "w:/var/lib/incus/unix.socket", "w:/var/lib/incus/unix.socket.user"
        self.assertEqual(check("incus", socks[0]).status, sc.OK)  # basta el de cada usuario
        self.assertIn("incus-admin", check("incus", *socks).fix)
        self.assertEqual(check("incus", *socks, "incus").fix, "sudo apt install incus")

    def test_only_usable_architectures_count(self):
        self.assertEqual(check("arches", "riscv64").status, sc.OK)  # Ubuntu no puede tenerla
        self.assertEqual(check("arches", "aarch64").fix, "sudo apt install qemu-system-arm qemu-efi-aarch64")
        self.assertEqual(check("arches", "riscv64", on=system("ID=fedora")).status, sc.MISSING)

    def test_install_all_joins_packages(self):
        checks = sc.run_checks(UBUNTU, FakeProbe("swtpm", "virt-viewer"))
        self.assertEqual(sc.install_all(UBUNTU, checks),
                         "sudo apt install virt-viewer swtpm swtpm-tools")
        self.assertEqual(sc.missing_required(checks), [])

    def test_module_works_without_qt_or_libvirt(self):
        code = ("import sys\nfor m in ('libvirt', 'PySide6', 'gi'): sys.modules[m] = None\n"
                "from boxemu import system_check as s\nassert not s.own_viewer_available()\n"
                "print(s.STATUS_TEXT[s.OK])")
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                env={**os.environ, "PYTHONPATH": os.getcwd()})
        self.assertEqual(result.stdout.strip(), "Disponible", result.stderr)


if __name__ == "__main__":
    unittest.main()
