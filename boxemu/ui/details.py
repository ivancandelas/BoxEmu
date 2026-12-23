"""Pestaña «Detalles»: resumen de la máquina y vista previa."""
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QFormLayout, QFrame, QHBoxLayout, QLabel, QScrollArea, QToolButton,
                               QVBoxLayout, QWidget)

from .. import recipes
from ..advice import review
from ..backend import RUNNING, VM
from ..domxml import PRESETS
from .icons import icon, kind_label

NIC_KINDS = {"user": "NAT", "network": "Red virtual", "bridge": "Adaptador puente"}
PREVIEW = (240, 160)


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
    yield "", "general", "General", rows
    yield "", "system", "Imagen", [("Imagen", vm.image), ("Identificador", vm.uuid[:12])]
    if tips := recipes.review(vm):
        yield "", "tip", "Sugerencias", [("", text) for text in tips]
    yield "", "network", "Red", (
        [("Puerto", p) for p in vm.ports] + [(name, ip or "sin dirección") for name, ip in vm.networks]
        or [("", "Sin red")])
    yield "", "storage", "Almacenamiento", list(vm.mounts) or [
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


class DetailsView(QScrollArea):
    edit_requested = Signal(str)

    def __init__(self):
        super().__init__(widgetResizable=True, frameShape=QFrame.NoFrame)
        self._vm = None
        self.preview = QLabel(alignment=Qt.AlignCenter, objectName="preview")
        self.preview.setFixedSize(*PREVIEW)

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
        side = Section("preview", "Actividad" if vm.is_container else "Vista previa")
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
        if not same or vm.state != RUNNING:
            self.preview.setPixmap(QPixmap())
            self.preview.setText(vm.name if not vm.is_container else
                                 "Midiendo…" if vm.state == RUNNING else vm.text)

    def set_preview(self, key, data: bytes):
        pix = QPixmap()
        if self._vm and self._vm.key == key and self._vm.state == RUNNING and pix.loadFromData(data):
            self.preview.setPixmap(pix.scaled(*PREVIEW, Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def set_usage(self, key, text):
        if self._vm and self._vm.key == key and self._vm.state == RUNNING:
            self.preview.setText(text)
