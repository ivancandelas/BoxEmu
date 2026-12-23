"""Portapapeles de texto e imágenes entre el equipo y la máquina, por el agente de SPICE."""
from __future__ import annotations

import ctypes

from PySide6.QtCore import QBuffer, QIODevice, QMimeData

from .ui.spice_screen import Spice, on_signal

SELECTION, TEXT, PNG, BMP, TIFF, JPEG = 0, 1, 2, 3, 4, 5  # portapapeles normal y tipos del agente
AGENT_CLIPBOARD, AGENT_CRLF = 5, 9  # el agente admite portapapeles; la máquina usa CR LF
# Del preferido al último. Windows y Linux aceptan los dos que se ofrecen.
IMAGES = {PNG: ("image/png", "PNG"), BMP: ("image/bmp", "BMP"), JPEG: ("image/jpeg", "JPEG"),
          TIFF: ("image/tiff", "TIFF")}
OFFERED = (PNG, BMP)
OFF, TO_GUEST, TO_HOST, BOTH = "off", "to-guest", "to-host", "both"  # hacia dónde se comparte


def _array(data, count, kind):
    """Según la versión, los datos de una señal llegan ya convertidos o como dirección."""
    if isinstance(data, (list, tuple, bytes)):
        return data[:count]
    return (kind * count).from_address(int(data))


class Clipboard:
    def __init__(self, session, clipboard):
        self.clipboard, self.main, self.mode = clipboard, None, BOTH
        self._ours = False  # el contenido actual vino de la máquina
        self._pending, self._content = [], {}  # tipos que faltan por recibir y lo ya recibido
        clipboard.dataChanged.connect(self.offer)
        on_signal(session, "channel-new", self._channel)

    def _channel(self, _session, channel):
        if isinstance(channel, Spice.MainChannel):
            self.main = channel
            on_signal(channel, "main-agent-update", lambda *_: self.offer())
            on_signal(channel, "main-clipboard-selection-grab", self._grabbed)
            on_signal(channel, "main-clipboard-selection", self._received)
            on_signal(channel, "main-clipboard-selection-request", self._requested)

    def _ready(self, direction):
        # Al conectar, el agente tarda un momento en decir lo que admite.
        return self.mode in (direction, BOTH) and self.main is not None and self.main.get_property("agent-connected") and \
            self.main.agent_test_capability(AGENT_CLIPBOARD)

    # --- Del equipo a la máquina -----------------------------------------------------
    def offer(self):
        """Avisa a la máquina de lo que hay. Algunos sistemas lo piden al momento, sin esperar a pegar."""
        if not self._ready(TO_GUEST) or self._ours:
            return
        data = self.clipboard.mimeData()
        if data is None:
            return
        types = ([TEXT] if data.hasText() else []) + (list(OFFERED) if data.hasImage() else [])
        if types:
            self.main.clipboard_selection_grab(SELECTION, types)

    def _requested(self, _channel, selection, kind):
        if selection != SELECTION or not self._ready(TO_GUEST):
            return False
        if kind == TEXT:
            text = self.clipboard.text()
            if self.main.agent_test_capability(AGENT_CRLF):
                text = text.replace("\r\n", "\n").replace("\n", "\r\n")
            data = text.encode()
        elif kind in OFFERED:
            data = self._image(*IMAGES[kind])
        else:
            return False
        self.main.clipboard_selection_notify(selection, kind, data)
        return True

    def _image(self, mime, name) -> bytes:
        content = self.clipboard.mimeData()
        if mime in content.formats():
            data = bytes(content.data(mime))  # tal cual, sin volver a comprimir
            if data:
                return data
        buffer = QBuffer()
        buffer.open(QIODevice.WriteOnly)
        self.clipboard.image().save(buffer, name)
        return bytes(buffer.data())

    # --- De la máquina al equipo -----------------------------------------------------
    def _grabbed(self, channel, selection, types, count):
        if selection != SELECTION or not self._ready(TO_HOST) or not types:
            return False
        types = set(_array(types, count, ctypes.c_uint32))
        self._content = {}
        self._pending = [TEXT] if TEXT in types else []
        self._pending += [kind for kind in IMAGES if kind in types][:1]
        self._request(channel)
        return True

    def _request(self, channel):
        if self._pending:
            channel.clipboard_selection_request(SELECTION, self._pending[0])

    def _received(self, channel, selection, kind, data, size):
        if selection != SELECTION or kind not in self._pending or not self._ready(TO_HOST):
            return
        self._pending.remove(kind)
        if data and size:
            self._content[kind] = bytes(_array(data, size, ctypes.c_uint8))
            self._publish(channel)
        self._request(channel)

    def _publish(self, channel):
        content = QMimeData()
        for kind, data in self._content.items():
            if kind == TEXT:
                text = data.decode("utf-8", "replace")
                if channel.agent_test_capability(AGENT_CRLF):
                    text = text.replace("\r\n", "\n")
                content.setText(text)
            else:
                content.setData(IMAGES[kind][0], data)  # sin abrirla: la interpreta quien la pegue
        self._ours = True
        try:
            self.clipboard.setMimeData(content)
        finally:
            self._ours = False
