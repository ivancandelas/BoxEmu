"""Inicio: qué corre, cuánto consume el equipo, qué requiere atención y accesos para crear."""
from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (QCommandLinkButton, QFrame, QGridLayout, QHBoxLayout, QLabel, QScrollArea,
                               QToolButton, QVBoxLayout, QWidget)

from ..containers import UNHEALTHY
from ..i18n import tr
from .hub_dialog import bytes_text
from .icons import item_icon
from .table_view import cpu_text
from .widgets import Gauge

SHOWN = 5


def of_total(used, total) -> str:
    return tr("{used} of {total}", used=bytes_text(used), total=bytes_text(total))


def needs_attention(vm) -> bool:
    return vm.state == "crashed" or vm.text == UNHEALTHY


class _Block(QFrame):
    """Lista corta de máquinas; cada una lleva a su detalle."""

    def __init__(self, title, chosen):
        super().__init__(objectName="section")
        self.chosen, self._shown = chosen, None
        self.layout_ = QVBoxLayout(self)
        self.layout_.setContentsMargins(12, 10, 12, 10)
        self.layout_.setSpacing(2)
        self.layout_.addWidget(QLabel(title, objectName="bannerTitle"))
        self.grid = QGridLayout()
        self.grid.setColumnStretch(0, 1)
        self.grid.setHorizontalSpacing(18)
        self.layout_.addLayout(self.grid)
        self.layout_.addStretch()

    def show_rows(self, rows):
        """rows: [(máquina, texto, …)]"""
        wanted = [(vm.key, vm.name, *texts) for vm, *texts in rows]
        if wanted == self._shown:
            return
        keep = self._shown and [r[0] for r in self._shown] == [r[0] for r in wanted]
        self._shown = wanted
        if keep:  # mismas filas: solo cambian los valores
            for n, (_, *texts) in enumerate(rows):
                for column, text in enumerate(texts, 1):
                    self.grid.itemAtPosition(n, column).widget().setText(text)
            return
        while item := self.grid.takeAt(0):
            item.widget().deleteLater()
        for n, (vm, *texts) in enumerate(rows):
            button = QToolButton(text=vm.name.replace("&", "&&"), icon=item_icon(vm), autoRaise=True,
                                 toolTip=tr("View details"))
            button.setIconSize(QSize(20, 20))
            button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            button.clicked.connect(lambda _=False, key=vm.key: self.chosen.emit(key))
            self.grid.addWidget(button, n, 0, Qt.AlignLeft)
            for column, text in enumerate(texts, 1):
                self.grid.addWidget(QLabel(text, textFormat=Qt.PlainText), n, column, Qt.AlignRight)


class HomeView(QScrollArea):
    chosen = Signal(object)

    def __init__(self, tiles):
        """tiles: [(título, texto, icono, función)]"""
        super().__init__(widgetResizable=True)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(18)
        self.title = QLabel(objectName="title")
        self.cpu, self.memory, self.disk = Gauge(tr("Processor")), Gauge(tr("Memory")), Gauge(tr("Disk"))
        self.gauges = QWidget()
        row = QHBoxLayout(self.gauges)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(26)
        for gauge in (self.cpu, self.memory, self.disk):
            row.addWidget(gauge)
        self.attention = _Block(tr("Need attention"), self.chosen)
        self.top = _Block(tr("Using the most memory"), self.chosen)
        blocks = QHBoxLayout()
        blocks.setSpacing(14)
        for block in (self.attention, self.top):
            blocks.addWidget(block, 1)
        grid = QGridLayout()
        for n, (title, text, image, slot) in enumerate(tiles):
            tile = QCommandLinkButton(title, text)
            tile.setIcon(image)
            tile.setIconSize(QSize(32, 32))
            tile.clicked.connect(lambda _=False, s=slot: s())
            grid.addWidget(tile, n // 2, n % 2)
        for widget in (self.title, self.gauges):
            layout.addWidget(widget)
        layout.addLayout(blocks)
        layout.addLayout(grid)
        layout.addStretch()
        self.setWidget(page)
        self.show_state([], {}, None)

    def show_state(self, vms, loads, equipment):
        on = sum(v.active for v in vms)
        self.title.setText(tr("{on} of {count} running", on=on,
                              count=len(vms)) if vms else tr("There are no machines or containers yet"))
        self.gauges.setVisible(equipment is not None)
        if equipment:
            e = equipment
            self.cpu.show_value(e.cpu, tr("Measuring…") if e.cpu is None else f"{e.cpu:.0f} %")
            self.memory.show_value(100 * e.memory / e.memory_total, of_total(e.memory, e.memory_total))
            self.disk.show_value(100 * e.disk / e.disk_total, of_total(e.disk, e.disk_total))
        bad = [(v, v.text) for v in vms if needs_attention(v)][:SHOWN]
        self.attention.setVisible(bool(bad))
        self.attention.show_rows(bad)
        used = sorted((v for v in vms if v.active and v.key in loads), key=lambda v: -loads[v.key].memory)[:SHOWN]
        self.top.setVisible(bool(used))
        self.top.show_rows([(v, cpu_text(loads[v.key]), bytes_text(loads[v.key].memory)) for v in used])
