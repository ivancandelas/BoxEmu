"""Pestaña «Consumo»: procesador, memoria, disco y red de los últimos minutos."""
from bisect import bisect_left

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from ..i18n import decimal, tr, trc
from ..usage import History
from . import theme
from .hub_dialog import bytes_text

GAP = 13  # segundos sin lecturas (ventana oculta) a partir de los que la línea se corta
TWO_COLUMNS = 560


def percent_text(value) -> str:
    return decimal(f"{value:.1f} %")


def rate_text(value) -> str:
    return tr("{size}/s", size=bytes_text(value))


def ceiling(peak, base, least) -> float:
    """El siguiente valor redondo, para que la escala no salte en cada lectura."""
    unit = least
    while unit < peak:
        for step in ((2, 5, 10) if base == 10 else (2, 4, 8, 16, 32, 64, 128, 256, 512, 1024)):
            if unit * step >= peak:
                return unit * step
        unit *= base
    return unit


class Plot(QWidget):
    """Una o dos líneas sobre la misma escala. Al pasar el ratón se lee ese momento."""
    pointed = Signal(object)  # segundos (0 o menos) bajo el puntero, o None

    def __init__(self, base, least, most, text):
        super().__init__(mouseTracking=True)
        self.base, self.least, self.most, self.text = base, least, most, text
        self.series, self.mark = [], None  # series: listas de (segundos, valor o None)
        self.setMinimumHeight(110)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def _area(self) -> QRectF:
        line = self.fontMetrics().height()
        return QRectF(1, line + 2, self.width() - 2, self.height() - 2 * line - 6)

    def leaveEvent(self, _):
        self.pointed.emit(None)

    def mouseMoveEvent(self, event):
        area = self._area()
        at = (event.position().x() - area.left()) / area.width() - 1
        self.pointed.emit(max(-1.0, min(0.0, at)) * History.SECONDS)

    def paintEvent(self, _):
        painter, area = QPainter(self), self._area()
        painter.setRenderHint(QPainter.Antialiasing)
        values = [v for line in self.series for _, v in line if v is not None]
        top = min(self.most or float("inf"), ceiling(max(values, default=0), self.base, self.least))
        painter.setPen(QPen(QColor(theme.color("line")), 1))
        for part in (0, .5, 1):
            y = round(area.top() + area.height() * part) + .5
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
        painter.setPen(QColor(theme.color("dim")))
        height = self.fontMetrics().height()
        painter.drawText(QRectF(0, 0, self.width(), height), Qt.AlignLeft, self.text(top))
        below = QRectF(0, area.bottom() + 3, self.width(), height)
        painter.drawText(below, Qt.AlignLeft, tr("{n} min ago", n=History.SECONDS // 60))
        painter.drawText(below, Qt.AlignRight, tr("now"))

        def place(when, value):
            return QPointF(area.right() + area.width() * when / History.SECONDS,
                           area.bottom() - area.height() * min(value, top) / top)
        for n, line in enumerate(self.series):
            color = QColor(theme.color(f"series{n + 1}"))
            path, last = QPainterPath(), None
            for when, value in line:
                if value is None:
                    last = None
                    continue
                point = place(when, value)
                path.moveTo(point) if last is None or when - last > GAP else path.lineTo(point)
                last = when
            if len(self.series) == 1 and not path.isEmpty():
                self._fill(painter, path, area, color)
            painter.setPen(QPen(color, 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(path)
        if self.mark is not None:
            x = area.right() + area.width() * self.mark / History.SECONDS
            painter.setPen(QPen(QColor(theme.color("dim")), 1))
            painter.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
            for n, line in enumerate(self.series):
                value = next((v for when, v in line if when == self.mark), None)
                if value is not None:
                    painter.setPen(QPen(QColor(theme.color("base")), 2))
                    painter.setBrush(QColor(theme.color(f"series{n + 1}")))
                    painter.drawEllipse(place(self.mark, value), 5, 5)

    @staticmethod
    def _fill(painter, path, area, color):
        color = QColor(color)
        color.setAlpha(28)
        for part in path.toSubpathPolygons():
            shape = QPainterPath(QPointF(part[0].x(), area.bottom()))
            for point in part:
                shape.lineTo(point)
            shape.lineTo(part[-1].x(), area.bottom())
            painter.fillPath(shape, color)


class Chart(QFrame):
    """Título, valores de ahora (o del momento señalado) y la gráfica."""

    def __init__(self, title, names, base, least, most, text):
        super().__init__(objectName="section")
        self.text, self.count = text, max(1, len(names))
        self.plot = Plot(base, least, most, text)
        self.title = QLabel(title, objectName="bannerTitle")
        self.names, self.keys, self.values = names, [], []
        head = QHBoxLayout()
        head.setSpacing(6)
        head.addWidget(self.title)
        head.addStretch()
        for n in range(self.count):
            key, value = QLabel(), QLabel(textFormat=Qt.PlainText)
            if names:
                key.setTextFormat(Qt.RichText)
                head.addWidget(key)
                self.keys.append(key)
            head.addWidget(value)
            head.addSpacing(6)
            self.values.append(value)
        self.note = QLabel(wordWrap=True, alignment=Qt.AlignCenter, textFormat=Qt.PlainText, objectName="dim")
        self.note.setMinimumHeight(110)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.addLayout(head)
        layout.addWidget(self.plot, 1)
        layout.addWidget(self.note, 1)

    def show_series(self, series, missing):
        """missing: por qué no hay datos, si no los hay."""
        self.plot.series = series
        known = any(v is not None for line in series for _, v in line)
        self.note.setText(missing if series[0] and len(series[0]) > 1 else tr("Measuring…"))
        self.note.setVisible(not known)
        self.plot.setVisible(known)
        for n, key in enumerate(self.keys):
            key.setText(f'<span style="color:{theme.color(f"series{n + 1}")}">▬</span> {self.names[n]}')
            key.setVisible(known)
        self.show_at(None)

    def show_at(self, when):
        self.plot.mark, read = when, []
        for line, label in zip(self.plot.series, self.values):
            value = next((v for t, v in reversed(line) if when is None or t == when), None)
            label.setText("" if value is None else self.text(value))
            read.append(label.text())
        self.plot.setAccessibleName(f"{self.title.text()}: {', '.join(read)}")
        self.plot.update()


class UsageView(QScrollArea):
    def __init__(self):
        super().__init__(widgetResizable=True, frameShape=QFrame.NoFrame)
        self.charts = {
            "cpu": Chart(tr("Processor"), (), 10, 10, 100, percent_text),
            "memory": Chart(tr("Memory"), (), 1024, 2**20, None, bytes_text),
            "disk": Chart(tr("Disk"), (trc("disk", "Read"), trc("disk", "Written")), 1024, 1024, None, rate_text),
            "net": Chart(tr("Network"), (trc("network", "Received"), trc("network", "Sent")), 1024, 1024, None,
                         rate_text)}
        self.charts["cpu"].setToolTip(tr("Share of all the computer's processors"))
        self.off = QLabel(tr("Turn it on to see how much it uses."), alignment=Qt.AlignCenter, objectName="dim")
        self.when = QLabel(objectName="dim")
        self.page = QWidget()
        self.grid = QGridLayout(self.page)
        self.grid.setSpacing(12)
        self.setWidget(self.page)
        self._columns, self._times, self._at = 0, [], None
        for chart in self.charts.values():
            chart.plot.pointed.connect(self._point)
        self._arrange()

    def show_usage(self, vm, samples):
        """samples: lo que devuelve History.of()."""
        self._times = [when for when, _ in samples]
        for widget in (*self.charts.values(), self.when):
            widget.setVisible(vm.active)
        self.off.setVisible(not vm.active)
        if not vm.active:
            return
        for name, chart in self.charts.items():
            if name in ("cpu", "memory"):
                series, missing = [[(t, getattr(load, name)) for t, load in samples]], tr("There is no data.")
            else:
                pairs = [(t, getattr(load, name)) for t, load in samples]
                series = [[(t, p and p[side]) for t, p in pairs] for side in (0, 1)]
                missing = tr("There is no data.") if name == "disk" or vm.can is not None or vm.is_container else tr(
                    "With this kind of network, the traffic is only known if qemu-guest-agent is running inside the "
                    "machine.")
            chart.show_series(series, missing)
        self._point(self._at)

    def _point(self, at):
        """Todas las gráficas marcan el mismo momento: la lectura más cercana al puntero."""
        self._at, when = at, None
        if at is not None and self._times:
            n = bisect_left(self._times, at)
            when = min(self._times[max(0, n - 1):n + 1], key=lambda t: abs(t - at))
        for chart in self.charts.values():
            chart.show_at(when)
        self.when.setText(tr("The last {n} minutes, while BoxEmu is open.", n=History.SECONDS // 60) if when is None
                          else tr("{n} s ago", n=round(-when)))

    def _arrange(self):
        columns = 2 if self.width() >= TWO_COLUMNS else 1
        if columns == self._columns:
            return
        self._columns = columns
        for widget in (*self.charts.values(), self.when, self.off):
            self.grid.removeWidget(widget)
        for n, chart in enumerate(self.charts.values()):
            self.grid.addWidget(chart, n // columns, n % columns)
        self.grid.setColumnStretch(0, 1)
        self.grid.setColumnStretch(1, columns - 1)
        self.grid.addWidget(self.when, 4, 0, 1, columns)
        self.grid.addWidget(self.off, 5, 0, 1, columns)

    def resizeEvent(self, event):
        self._arrange()
        super().resizeEvent(event)
