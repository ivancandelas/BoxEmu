"""Pestaña «Detalles»: resumen de la máquina y vista previa."""
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFontDatabase, QFontMetrics, QPixmap
from PySide6.QtWidgets import (QBoxLayout, QFormLayout, QFrame, QHBoxLayout, QLabel, QScrollArea, QToolButton,
                               QVBoxLayout, QWidget)

from .. import recipes
from ..advice import review
from ..backend import RUNNING, VM
from ..domxml import PRESETS
from ..i18n import tr
from .icons import icon, kind_label
from .widgets import restyle

NIC_KINDS = {"user": "NAT", "network": tr("Virtual network"), "bridge": tr("Bridged adapter")}
PREVIEW = (320, 200)
TWO_COLUMNS = 640  # con menos ancho, la vista previa va arriba


def nic_text(nic) -> str:
    text = NIC_KINDS.get(nic.kind, nic.kind)
    if nic.source:
        text += tr(" “{source}”", source=nic.source)
    text = (nic.model or tr("default")) + f" ({text})"
    if nic.forwards:
        text += tr(", {forwards} forwarded port(s)", forwards=len(nic.forwards))
    return text + ("" if nic.connected else tr(", disconnected"))


def container_sections(vm):
    rows = [(tr("Name"), vm.name), (tr("Type"), tr("{kind} container", kind=kind_label(vm.kind)[0])),
            (tr("Status"), vm.text)]
    if vm.group:
        rows.append((tr("Pod") if vm.pod == vm.group else tr("Project"), vm.group))
    if vm.service:
        rows.append((tr("Service"), vm.service))
    yield "general", "general", tr("General"), rows
    yield "", "system", tr("Image"), [(tr("Image"), vm.image), (tr("Identifier"), vm.uuid[:12])]
    if tips := recipes.review(vm):
        yield "", "tip", tr("Suggestions"), [("", text) for text in tips]
    yield "network", "network", tr("Network"), (
        [(tr("Port"), p) for p in vm.ports] + [(name, ip or tr("no address")) for name, ip in vm.networks]
        or [("", tr("No network"))])
    yield "storage", "storage", tr("Storage"), list(vm.mounts) or [
        ("", tr("No volumes: anything saved inside is lost when the container is deleted."))]


def system_container_sections(vm):
    """LXC: un sistema completo, que conserva lo que se guarda dentro."""
    yield "general", "general", tr("General"), [
        (tr("Name"), vm.name), (tr("Type"), tr("{kind} container", kind="LXC (Incus)")), (tr("Status"), vm.text),
        (tr("System"), vm.image)]
    yield "network", "network", tr("Network"), (
        [(tr("Port"), p) for p in vm.ports] + [(name, ip or tr("no address")) for name, ip in vm.networks]
        or [("", tr("No network"))])
    if vm.mounts:
        yield "shares", "shares", tr("Shared folders"), list(vm.mounts)


def sections(vm: VM, limits=None):
    """(página de configuración, icono, título, filas) de cada bloque."""
    if vm.is_container and not hasattr(vm, "blocks"):
        yield from system_container_sections(vm) if vm.kind == "incus" else container_sections(vm)
        return
    if vm.can is not None:  # VirtualBox, Proxmox y QEMU suelto ya traen su resumen
        pages = "settings" in vm.can and vm.kind == "proxmox"  # sus apartados se llaman como los iconos
        yield from ((block[0] if pages else "", *block) for block in vm.blocks)
        return
    cfg = vm.config
    # LXC y otros controladores no tienen perfiles de sistema de BoxEmu.
    kind = cfg.root.get("type", "")
    yield "general", "general", tr("General"), [
        (tr("Name"), vm.name), (tr("Type"), kind_label(vm.kind)[0]),
        (tr("Operating system"), PRESETS[cfg.os_id].label), (tr("Connection"), vm.uri)]
    accel = {"kvm": "KVM", "qemu": tr("Software emulation (TCG)")}.get(kind, kind.upper())
    arch_el = cfg.root.find("os/type")
    rows = [(tr("Base memory"), f"{cfg.memory} MB"), (tr("Processors"), str(cfg.cpus)),
            (tr("Acceleration"), accel),
            (tr("Architecture"), arch_el.get("arch", "") if arch_el is not None else "")]
    if kind in ("kvm", "qemu"):
        rows.append((tr("Firmware"), "UEFI" if cfg.efi else "BIOS"))
        if cfg.tpm:
            rows.append(("TPM", "2.0"))
        rows.append((tr("Board"), cfg.machine))
    yield "system", "system", tr("System"), rows
    if tips := review(cfg, limits):
        yield tips[0][0], "tip", tr("Suggestions"), [("", text) for _, text in tips]
    yield "display", "display", tr("Display"), [
        (tr("Graphics controller"), (cfg.video or tr("None")) + (" · " + tr("3D acceleration") if cfg.accel3d else "")),
        (tr("Protocol"), cfg.graphics.upper() or tr("None (text console)"))]
    labels = {"cdrom": tr("[Optical drive] "), "floppy": tr("[Floppy] ")}
    yield "storage", "storage", tr("Storage"), [
        (f"{d.bus.upper()} {d.target}",
         labels.get(d.device, "") + (Path(d.source).name or tr("Empty")))
        for d in cfg.disks] or [("", tr("No disks"))]
    yield "audio", "audio", tr("Audio"), [(tr("Controller"), cfg.sound or tr("Disabled"))]
    yield "network", "network", tr("Network"), [
        (tr("Adapter {i}", i=i), nic_text(n)) for i, n in enumerate(cfg.nics, 1)] or [("", tr("No adapters"))]
    if cfg.shares:
        yield "shares", "shares", tr("Shared folders"), [(s.name, s.path) for s in cfg.shares]
    if cfg.description:
        yield "general", "notes", tr("Description"), [("", cfg.description)]


class Section(QFrame):
    def __init__(self, icon_name, title, on_click=None):
        super().__init__(objectName="section")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(10, 6, 10, 10)
        head = QToolButton(objectName="sectionTitle", text=title, icon=icon(icon_name), autoRaise=True)
        head.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        if on_click:
            head.setCursor(Qt.PointingHandCursor)
            head.setToolTip(tr("Open in Settings"))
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
        accel3d = not vm.is_container and vm.can is None and vm.config.accel3d
        self.setText(tr("There is no preview with 3D acceleration") if vm.state == RUNNING and accel3d
                     else tr("Loading…") if vm.state == RUNNING and (vm.can is None or "show" in vm.can) and getattr(vm, "previews", True)
                     else tr("No picture: {state}", state=vm.text.lower()))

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
                     or tr("It has not written anything to its log yet."))


class DetailsView(QScrollArea):
    edit_requested = Signal(str)

    def __init__(self):
        super().__init__(widgetResizable=True, frameShape=QFrame.NoFrame)
        self._vm = self._top = None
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
        side = Section("preview", tr("Last lines") if vm.is_container else tr("Preview"))
        side.body.addWidget(self.preview)
        side.body.addStretch()
        top, left = QBoxLayout(QBoxLayout.LeftToRight), QVBoxLayout()
        left.addWidget(blocks[0])
        left.addWidget(blocks[1], 1)
        top.addLayout(left, 1)
        top.addWidget(side)
        outer.addLayout(top)
        for block in blocks[2:]:
            outer.addWidget(block)
        outer.addStretch()
        self._top = top
        self._arrange()
        scroll = self.verticalScrollBar().value() if same else 0
        self.setWidget(page)
        self.verticalScrollBar().setValue(scroll)
        self.preview.show_vm(vm)

    def _arrange(self):
        if self._top:
            self._top.setDirection(QBoxLayout.LeftToRight if self.width() >= TWO_COLUMNS else QBoxLayout.BottomToTop)

    def resizeEvent(self, event):
        self._arrange()
        super().resizeEvent(event)
