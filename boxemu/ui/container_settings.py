"""Configuración de un contenedor existente."""
import re
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout, QFrame,
                               QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox, QTabWidget,
                               QVBoxLayout, QWidget)

from ..container_config import MB, Current, Settings, changed
from ..recipes import RESTART, Mount, Port, port_free
from .container_dialog import RowTable, _mount_row, _port_row
from .icons import icon
from .wizard import warning_label

PAGES = {"general": 0, "ports": 1, "network": 1, "storage": 2, "shares": 2, "env": 3}
SECRET = re.compile(r"pass|secret|token|key|credential", re.I)


def port_row(p):
    row = _port_row(p)
    if p and not p.host:
        row[0].setMinimum(0)
        row[0].setSpecialValueText("Automático")
        row[0].setValue(0)
    return row


def env_row(pair):
    key, value = (QLineEdit(text) for text in pair or ("", ""))
    if SECRET.search(key.text()):
        value.setEchoMode(QLineEdit.PasswordEchoOnEdit)
        value.setToolTip("Oculto por parecer una contraseña. Se ve al escribir.")
    return key, value


class ContainerSettingsDialog(QDialog):
    def __init__(self, parent, current: Current, taken_ports=(), names=(), page="general"):
        super().__init__(parent, windowTitle=f"Configuración de {current.settings.name}")
        self.resize(720, 480)
        self.current, self.old = current, current.settings
        self.taken, self.names = set(taken_ports), set(names) - {self.old.name}
        self.fixed = current.fixed_reason()

        self.name = QLineEdit(self.old.name)
        self.restart = QComboBox()
        for key, text in RESTART.items():
            self.restart.addItem(text, key)
        self.restart.setCurrentIndex(self.restart.findData(self.old.restart))
        self.restart.setEnabled(not current.temporary)
        self.memory = QSpinBox(maximum=current.total // MB, singleStep=128, suffix=" MB",
                               specialValueText="Sin límite", value=self.old.memory)
        self.cpus = QDoubleSpinBox(maximum=current.processors, singleStep=0.5, decimals=2, value=self.old.cpus,
                                   specialValueText="Sin límite")
        general = QWidget()
        form = QFormLayout(general)
        image = QLabel(current.config.get("Image", ""), textFormat=Qt.PlainText,
                       textInteractionFlags=Qt.TextSelectableByMouse)
        for label, widget in (("Imagen:", image), ("Nombre:", self.name), ("Reinicio automático:", self.restart),
                              ("Límite de memoria:", self.memory), ("Límite de procesadores:", self.cpus)):
            form.addRow(label, widget)
        form.addRow("", QLabel(f"Este equipo tiene {current.total // MB} MB y {current.processors} procesadores.",
                               objectName="dim"))

        self.ports = RowTable(["En este equipo", "En el contenedor", "Protocolo", "Acceso"], port_row,
                              lambda h, i, p, l: Port(h.value(), i.value(), p.currentText().lower(), l.isChecked()),
                              self._check, "Conecta un puerto del equipo con el contenedor.")
        self.mounts = RowTable(["Volumen o carpeta", "Ruta en el contenedor", "Acceso"], _mount_row,
                               lambda s, t, r: Mount(s.text().strip(), t.text().strip(), r.isChecked()),
                               self._check, "Lo guardado aquí se conserva.")
        self.env = RowTable(["Variable", "Valor"], env_row, lambda k, v: (k.text().strip(), v.text()),
                            self._check, "Sin contar las que ya trae la imagen.")
        self.tabs = QTabWidget()
        for widget, name, title in ((general, "general", "General"), (self.ports, "network", "Puertos"),
                                    (self.mounts, "storage", "Volúmenes"), (self.env, "notes", "Variables")):
            self.tabs.addTab(widget, icon(name), title)
        for table, values in ((self.ports, self.old.ports), (self.mounts, self.old.mounts), (self.env, self.old.env)):
            table.set_values(values)
            if self.fixed:
                table.set_read_only()
        self.tabs.setCurrentIndex(PAGES.get(page, 0))

        self.effect, self.warning = QLabel(wordWrap=True, textFormat=Qt.PlainText), warning_label()
        self.box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = self.box.button(QDialogButtonBox.Ok)
        self.ok.setProperty("primary", True)
        self.box.accepted.connect(self._accept)
        self.box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        if self.fixed:
            layout.addWidget(self._notice())
        layout.addWidget(self.tabs, 1)
        for widget in (self.warning, self.effect, self.box):
            layout.addWidget(widget)
        for signal in (self.name.textChanged, self.restart.currentIndexChanged, self.memory.valueChanged,
                       self.cpus.valueChanged):
            signal.connect(self._check)
        self._check()

    def _notice(self):
        bar = QFrame(objectName="banner")
        row = QHBoxLayout(bar)
        files = [f if Path(f).is_absolute() else str(Path(self.current.folder) / f) for f in self.current.files]
        row.addWidget(QLabel("\n".join([self.fixed, *files]), wordWrap=True, textFormat=Qt.PlainText,
                             textInteractionFlags=Qt.TextSelectableByMouse), 1)
        folder = Path(files[0]).parent if files else None
        if folder and folder.is_dir():
            row.addWidget(QPushButton("Abrir carpeta", autoDefault=False, clicked=lambda: QDesktopServices.openUrl(
                QUrl.fromLocalFile(str(folder)))))
        return bar

    def settings(self) -> Settings:
        return Settings(self.name.text().strip(), self.restart.currentData() or self.old.restart, self.memory.value(),
                        self.cpus.value(), self.ports.values(), self.mounts.values(), self.env.values())

    def _check(self, *_):
        new, notes = self.settings(), []
        if new.name in self.names:
            notes.append(f"Ya hay un contenedor llamado «{new.name}».")
        mine = {p.host for p in self.old.ports}
        for p in new.ports:
            if p.host and p.host not in mine and (p.host in self.taken or not port_free(p.host, p.proto)):
                notes.append(f"El puerto {p.host} de este equipo ya está ocupado.")
        if lost := [m.target for m in self.old.mounts if m.target not in {n.target for n in new.mounts}]:
            notes.append(f"Dejará de ver los datos de {', '.join(lost)}. El volumen o la carpeta no se borra.")
        if new.memory and new.memory != self.old.memory and new.memory * MB < self.current.used_memory:
            notes.append(f"Ahora usa {self.current.used_memory // MB} MB: con menos memoria, el sistema puede cerrar "
                         "su programa.")
        if self.current.project and changed(self.old, new):
            notes.append("El archivo de Compose no se entera: puede deshacer este cambio la próxima vez que lo uses.")
        self.warning.setText("\n".join(notes))
        self.warning.setVisible(bool(notes))
        rebuild, any_change = new.rebuilds(self.old), changed(self.old, new)
        on = self.current.info["State"]["Running"]
        self.effect.setText("" if not any_change else
                            "Docker no permite cambiar esto en uno que ya existe: se creará de nuevo"
                            + (", y se detendrá unos segundos." if on else ".") if rebuild else
                            "Se aplica al momento, sin detenerlo.")
        self.ok.setText("Guardar y crear de nuevo" if rebuild else "Guardar")
        self.ok.setEnabled(any_change)

    def _accept(self):
        new = self.settings()
        if problem := new.problem():
            return QMessageBox.warning(self, "Configuración", problem)
        if new.rebuilds(self.old):
            text = (f"Se creará «{new.name}» de nuevo con los cambios. Conserva sus volúmenes, redes y demás opciones.\n\n"
                    "Los archivos guardados fuera de los volúmenes no pasan al nuevo: se quedan en el anterior, que irá "
                    "a la papelera por si los necesitas.\n\nSi el nuevo no arranca, todo vuelve a quedar como estaba.")
            if QMessageBox.question(self, "Crear de nuevo", text + "\n\n¿Continuar?",
                                    defaultButton=QMessageBox.No) != QMessageBox.Yes:
                return None
        return self.accept()
