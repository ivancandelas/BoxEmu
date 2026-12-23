"""Pestaña «Detalles»: resumen de la máquina y vista previa."""
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFontDatabase, QFontMetrics, QPixmap
from PySide6.QtWidgets import (QFormLayout, QFrame, QHBoxLayout, QLabel, QScrollArea, QToolButton,
                               QVBoxLayout, QWidget)

from .. import recipes
from ..advice import review
from ..backend import RUNNING, VM
from ..domxml import PRESETS
from .icons import icon, kind_label
from .widgets import restyle

NIC_KINDS = {"user": "NAT", "network": "Red virtual", "bridge": "Adaptador puente"}
PREVIEW = (320, 200)


def nic_text(nic) -> str:
    text = NIC_KINDS.get(nic.kind, nic.kind)
    if nic.source:
        text += f" «{nic.source}»"
    text = f"{nic.model or 'predeterminado'} ({text})"
    if nic.forwards:
        text += f", {len(nic.forwards)} puerto(s) reenviado(s)"
    return text + ("" if nic.connected else ", desconectado")


def container_sections(vm):
    rows = [("Nombre", vm.name), ("Tipo", f"Contenedor de {kind_label(vm.kind)[0]}"),
            ("Estado", vm.text)]
    if vm.group:
        rows.append(("Proyecto", vm.group))
    if vm.service:
        rows.append(("Servicio", vm.service))
    yield "general", "general", "General", rows
    yield "", "system", "Imagen", [("Imagen", vm.image), ("Identificador", vm.uuid[:12])]
    if tips := recipes.review(vm):
        yield "", "tip", "Sugerencias", [("", text) for text in tips]
    yield "network", "network", "Red", (
        [("Puerto", p) for p in vm.ports] + [(name, ip or "sin dirección") for name, ip in vm.networks]
        or [("", "Sin red")])
    yield "storage", "storage", "Almacenamiento", list(vm.mounts) or [
        ("", "Sin volúmenes: lo que se guarde dentro se pierde al eliminar el contenedor.")]


def sections(vm: VM, limits=None):
    """(página de configuración, icono, título, filas) de cada bloque."""
    if vm.is_container:
        yield from container_sections(vm)
        return
    if vm.can is not None:  # VirtualBox y QEMU suelto ya traen su resumen
        yield from (("", *block) for block in vm.blocks)
        return
    cfg = vm.config
    # LXC y otros controladores no tienen perfiles de sistema de BoxEmu.
    kind = cfg.root.get("type", "")
    yield "general", "general", "General", [
        ("Nombre", vm.name), ("Tipo", kind_label(vm.kind)[0]),
        ("Sistema operativo", PRESETS[cfg.os_id].label), ("Conexión", vm.uri)]
    accel = {"kvm": "KVM", "qemu": "Emulación por software (TCG)"}.get(kind, kind.upper())
    arch_el = cfg.root.find("os/type")
    rows = [("Memoria base", f"{cfg.memory} MB"), ("Procesadores", str(cfg.cpus)),
            ("Aceleración", accel),
            ("Arquitectura", arch_el.get("arch", "") if arch_el is not None else "")]
    if kind in ("kvm", "qemu"):
        rows.append(("Firmware", "UEFI" if cfg.efi else "BIOS"))
        if cfg.tpm:
            rows.append(("TPM", "2.0"))
        rows.append(("Placa", cfg.machine))
    yield "system", "system", "Sistema", rows
    if tips := review(cfg, limits):
        yield tips[0][0], "tip", "Sugerencias", [("", text) for _, text in tips]
    yield "display", "display", "Pantalla", [
        ("Controlador gráfico", cfg.video or "Ninguno"),
        ("Protocolo", cfg.graphics.upper() or "Ninguno (consola de texto)")]
    labels = {"cdrom": "[Unidad óptica] ", "floppy": "[Disquete] "}
    yield "storage", "storage", "Almacenamiento", [
        (f"{d.bus.upper()} {d.target}",
         labels.get(d.device, "") + (Path(d.source).name or "Vacío"))
        for d in cfg.disks] or [("", "Sin discos")]
    yield "audio", "audio", "Audio", [("Controlador", cfg.sound or "Deshabilitado")]
    yield "network", "network", "Red", [
        (f"Adaptador {i}", nic_text(n)) for i, n in enumerate(cfg.nics, 1)] or [("", "Sin adaptadores")]
    if cfg.shares:
        yield "shares", "shares", "Carpetas compartidas", [(s.name, s.path) for s in cfg.shares]
    if cfg.description:
        yield "general", "notes", "Descripción", [("", cfg.description)]


class Section(QFrame):
    def __init__(self, icon_name, title, on_click=None):
        super().__init__(objectName="section")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(10, 6, 10, 10)
        head = QToolButton(objectName="sectionTitle", text=title, icon=icon(icon_name), autoRaise=True)
        head.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        if on_click:
            head.setCursor(Qt.PointingHandCursor)
            head.setToolTip("Abrir en Configuración")
            head.clicked.connect(on_click)
        self.body.addWidget(head)


def network_text(vm) -> str:
    """Redes en una línea, para la tabla."""
    if vm.is_container:
        return ", ".join(name for name, _ in vm.networks)
    if vm.can is not None:
        return ""
    return ", ".join(dict.fromkeys(n.source or NIC_KINDS.get(n.kind, n.kind) for n in vm.config.nics))


class Preview(QLabel):
    """Pantalla de la máquina, o las últimas líneas del contenedor."""

    def __init__(self):
        super().__init__(objectName="preview", textFormat=Qt.PlainText)
        self.setFixedSize(*PREVIEW)
        self._vm = None

    def show_vm(self, vm):
        same = self._vm and vm and self._vm.key == vm.key and self._vm.state == vm.state
        self._vm = vm
        if same or not vm:
            return
        self.setPixmap(QPixmap())
        self.setAlignment(Qt.AlignCenter)
        restyle(self, "mono", False)
        self.setText("Cargando…" if vm.state == RUNNING and (vm.is_container or vm.can is None or "show" in vm.can)
                     else f"Sin imagen: {vm.text.lower()}")

    def _current(self, key):
        return self._vm and self._vm.key == key and self._vm.state == RUNNING

    def set_image(self, key, data: bytes):
        pix = QPixmap()
        if self._current(key) and pix.loadFromData(data):
            self.setAlignment(Qt.AlignCenter)
            self.setPixmap(pix.scaled(PREVIEW[0] - 12, PREVIEW[1] - 12, Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def set_lines(self, key, text):
        if not self._current(key):
            return
        font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        font.setPointSize(8)
        restyle(self, "mono", True)  # en el tema: setFont se perdería al cambiarlo
        metrics = QFontMetrics(font)
        lines = text.replace("\t", " ").rstrip().splitlines()[-(PREVIEW[1] - 12) // metrics.lineSpacing() + 1:]
        self.setAlignment(Qt.AlignLeft | Qt.AlignBottom if lines else Qt.AlignCenter)
        self.setText("\n".join(metrics.elidedText(line, Qt.ElideRight, PREVIEW[0] - 14) for line in lines)
                     or "Todavía no ha escrito nada en su registro.")


class DetailsView(QScrollArea):
    edit_requested = Signal(str)

    def __init__(self):
        super().__init__(widgetResizable=True, frameShape=QFrame.NoFrame)
        self._vm = None
        self.preview = Preview()

    def show_vm(self, vm: VM, limits=None):
        if vm == self._vm:
            return
        same = self._vm and self._vm.key == vm.key
        self._vm = vm
        self.preview.setParent(None)
        page = QWidget()
        outer = QVBoxLayout(page)
        blocks = []
        for target, icon_name, title, rows in sections(vm, limits):
            block = Section(icon_name, title, (lambda _=False, t=target: self.edit_requested.emit(t))
                            if target else None)
            form = QFormLayout()
            form.setContentsMargins(26, 0, 0, 0)
            form.setHorizontalSpacing(18)
            for key, value in rows:
                label = QLabel(value, wordWrap=True, textFormat=Qt.PlainText)
                label.setTextInteractionFlags(Qt.TextSelectableByMouse)
                form.addRow(QLabel(f"{key}:"), label) if key else form.addRow(label)
            block.body.addLayout(form)
            blocks.append(block)
        side = Section("preview", "Últimas líneas" if vm.is_container else "Vista previa")
        side.body.addWidget(self.preview)
        side.body.addStretch()
        top, left = QHBoxLayout(), QVBoxLayout()
        left.addWidget(blocks[0])
        left.addWidget(blocks[1], 1)
        top.addLayout(left, 1)
        top.addWidget(side)
        outer.addLayout(top)
        for block in blocks[2:]:
            outer.addWidget(block)
        outer.addStretch()
        scroll = self.verticalScrollBar().value() if same else 0
        self.setWidget(page)
        self.verticalScrollBar().setValue(scroll)
        self.preview.show_vm(vm)
