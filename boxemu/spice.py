"""La biblioteca de SPICE, si está instalada. Sin ella solo hay pantallas por VNC."""
from __future__ import annotations

try:
    import gi
    gi.require_version("SpiceClientGLib", "2.0")
    from gi.repository import Gio, GLib, GObject, SpiceClientGLib as Spice
    AVAILABLE = True
except (ImportError, ValueError):
    AVAILABLE = False
    Gio = GObject = Spice = None

    class GLib:
        class Error(Exception):
            pass
