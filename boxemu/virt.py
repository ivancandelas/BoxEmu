"""libvirt, si está instalado. Sin él, BoxEmu sigue sirviendo para Proxmox, contenedores y VirtualBox."""
from __future__ import annotations

try:
    import libvirt
    import libvirt_qemu
    AVAILABLE = True
except ImportError:
    AVAILABLE = False

    class _Missing:
        """Lo justo para cargar los módulos que lo usan: cualquier conexión falla."""
        class libvirtError(Exception):
            def get_error_code(self):
                return -1

        def __getattr__(self, name):
            if name.startswith("VIR_"):
                return name
            raise AttributeError(name)

        def registerErrorHandler(self, *_):
            pass

        def open(self, _uri):
            raise self.libvirtError("python-libvirt")

    libvirt = libvirt_qemu = _Missing()
