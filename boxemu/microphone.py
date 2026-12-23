"""Permiso para que la máquina use el micrófono. Sirve a los dos visores, así que no usa Qt ni GTK."""
from __future__ import annotations

import gi

gi.require_version("SpiceClientGLib", "2.0")
from gi.repository import GObject, SpiceClientGLib as Spice  # noqa: E402


class Microphone:
    """SPICE abre el micrófono en cuanto la máquina lo pide. Aquí se retiene ese aviso hasta que se permita.

    Hay que crearlo antes que Spice.Audio, para enterarse primero.
    """

    def __init__(self, session, asked=lambda: None):
        self.allowed, self._asked = False, asked
        self._wanted = None  # canal y formato, mientras la máquina quiera grabar
        self._own = False
        GObject.Object.connect(session, "channel-new", self._channel)

    @property
    def in_use(self) -> bool:
        return self.allowed and self._wanted is not None

    def _channel(self, _session, channel):
        if isinstance(channel, Spice.RecordChannel):
            self._wanted = None
            GObject.Object.connect(channel, "record-start", self._start)
            GObject.Object.connect(channel, "record-stop", self._stop)

    def _start(self, channel, *sound):
        if self._own:
            return
        self._wanted = channel, sound
        if not self.allowed:
            GObject.signal_stop_emission_by_name(channel, "record-start")
            self._asked()

    def _stop(self, _channel):
        if not self._own:
            self._wanted = None

    def allow(self, on):
        """Vale al momento, aunque la máquina ya esté grabando."""
        if on == self.allowed:
            return
        self.allowed = on
        if self._wanted:
            channel, sound = self._wanted
            self._own = True
            try:
                channel.emit("record-start", *sound) if on else channel.emit("record-stop")
            finally:
                self._own = False
