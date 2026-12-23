"""Portapapeles de texto entre el equipo y la máquina, por el agente de SPICE."""
from __future__ import annotations

import ctypes

from .ui.spice_screen import Spice, on_signal

SELECTION, TEXT, AGENT_CRLF = 0, 1, 9  # portapapeles normal, UTF-8, la máquina usa CR LF


def _array(data, count, kind):
    """Según la versión, los datos de una señal llegan ya convertidos o como dirección."""
    if isinstance(data, (list, tuple, bytes)):
        return data[:count]
    return (kind * count).from_address(int(data))


class Clipboard:
    def __init__(self, session, clipboard):
        self.clipboard, self.main, self.enabled = clipboard, None, True
        self._ours = False  # el texto actual vino de la máquina
        clipboard.dataChanged.connect(self.offer)
        on_signal(session, "channel-new", self._channel)

    def _channel(self, _session, channel):
        if isinstance(channel, Spice.MainChannel):
            self.main = channel
            on_signal(channel, "main-agent-update", lambda *_: self.offer())
            on_signal(channel, "main-clipboard-selection-grab", self._grabbed)
            on_signal(channel, "main-clipboard-selection", self._received)
            on_signal(channel, "main-clipboard-selection-request", self._requested)

    def _ready(self):
        return self.enabled and self.main is not None and self.main.get_property("agent-connected")

    def offer(self):
        """Avisa a la máquina de que hay texto. Algunos sistemas lo piden al momento, sin esperar a pegar."""
        if self._ready() and not self._ours and self.clipboard.mimeData().hasText():
            self.main.clipboard_selection_grab(SELECTION, [TEXT])

    def _requested(self, _channel, selection, kind):
        if selection != SELECTION or kind != TEXT or not self._ready():
            return False
        text = self.clipboard.text()
        if self.main.agent_test_capability(AGENT_CRLF):
            text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        self.main.clipboard_selection_notify(selection, TEXT, text.encode())
        return True

    def _grabbed(self, channel, selection, types, count):
        if selection != SELECTION or not self._ready() or not types:
            return False
        if TEXT in _array(types, count, ctypes.c_uint32):
            channel.clipboard_selection_request(selection, TEXT)
        return True

    def _received(self, channel, selection, kind, data, size):
        if selection != SELECTION or kind != TEXT or not self._ready() or not data:
            return
        text = bytes(_array(data, size, ctypes.c_uint8)).decode("utf-8", "replace")
        if channel.agent_test_capability(AGENT_CRLF):
            text = text.replace("\r\n", "\n")
        self._ours = True
        try:
            self.clipboard.setText(text)
        finally:
            self._ours = False
