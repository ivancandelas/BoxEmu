"""BoxEmu: interfaz al estilo VirtualBox para QEMU/KVM mediante libvirt."""
__version__ = "0.38.0"
AUTHOR = "Ivan Candelas"
SPONSOR = "Nexus Core"

import sys

if sys.platform == "win32":
    from . import windows
    windows.setup()
