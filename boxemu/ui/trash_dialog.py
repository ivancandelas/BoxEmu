"""Papelera: recuperar, o eliminar de verdad."""
from datetime import datetime

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel,
                               QMessageBox, QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from ..backend import explain
from .icons import kind_label
from .tasks import run_async


class TrashDialog(QDialog):
    changed = Signal()

    def __init__(self, parent, trash, hosts, label):
        super().__init__(parent, windowTitle="Papelera")
        self.resize(720, 420)
        self.trash, self.hosts, self.label, self.busy = trash, hosts, label, False
        note = QLabel("Lo que está aquí sigue intacto y ocupa el mismo espacio. Solo se borra si lo eliminas "
                      "para siempre.", wordWrap=True)
        self.tree = QTreeWidget(rootIsDecorated=False, objectName="flat")
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setHeaderLabels(["Nombre", "Tipo", "Conexión", "Eliminada"])
        for column, width in enumerate((250, 100, 180)):
            self.tree.setColumnWidth(column, width)
        self.tree.itemSelectionChanged.connect(self._sync)
        self.restore, self.purge = QPushButton("Recuperar"), QPushButton("Eliminar para siempre…")
        self.empty = QPushButton("Vaciar papelera…")
        self.restore.setProperty("primary", True)
        self.restore.clicked.connect(self._restore)
        self.purge.clicked.connect(lambda: self._purge(self.selected()))
        self.empty.clicked.connect(lambda: self._purge(list(self.trash.items.values())))
        bar = QHBoxLayout()
        for button in (self.restore, self.purge, self.empty):
            button.setAutoDefault(False)
            bar.addWidget(button)
        bar.addStretch()
        self.status = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        box = QDialogButtonBox(QDialogButtonBox.Close)
        box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(note)
        layout.addLayout(bar)
        layout.addWidget(self.tree, 1)
        layout.addWidget(self.status)
        layout.addWidget(box)
        self.reload()
        self.tree.setFocus()  # que Enter o Espacio no vacíen nada por descuido

    def reload(self):
        self.tree.clear()
        for item in sorted(self.trash.items.values(), key=lambda i: -i.when):
            row = QTreeWidgetItem([item.name, kind_label(item.kind)[0], self.label(item.uri),
                                   datetime.fromtimestamp(item.when).strftime("%d/%m/%Y %H:%M")])
            row.setData(0, Qt.UserRole, item)
            self.tree.addTopLevelItem(row)
        self._sync()

    def selected(self):
        return [row.data(0, Qt.UserRole) for row in self.tree.selectedItems()]

    def _sync(self):
        some = bool(self.tree.selectedItems()) and not self.busy
        self.restore.setEnabled(some)
        self.purge.setEnabled(some)
        self.empty.setEnabled(bool(self.trash.items) and not self.busy)

    def _restore(self):
        self.trash.restore([i.key for i in self.selected()])
        self.reload()
        self.changed.emit()

    def _work(self, text, work, on_done):
        self.busy = True
        self.status.setText(text)
        self._sync()

        def done(result):
            self.busy = False
            self.status.setText("")
            on_done(result)
            self._sync()

        def failed(exc):
            self.busy = False
            self.status.setText(explain(exc))
            self._sync()
        run_async(work, done, failed)

    def _purge(self, items):
        hosts = dict(self.hosts)

        def look():
            """Discos de cada máquina que ninguna otra usa."""
            return {i.key: hosts[i.uri].removable_disks(i.uuid) for i in items if not i.is_container and i.uri in hosts}
        self._work("Consultando los discos…", look, lambda disks: self._confirm(items, disks))

    def _confirm(self, items, disks):
        names = ", ".join(i.name for i in items[:8]) + (f" y {len(items) - 8} más" if len(items) > 8 else "")
        box = QMessageBox(QMessageBox.Warning, "Eliminar para siempre", f"¿Eliminar para siempre {names}?", parent=self)
        paths = [p for found in disks.values() for p in found]
        texts, checks = ["No se puede deshacer."], []
        if paths:
            texts.append("Discos:\n" + "\n".join(paths[:12]) + ("\n…" if len(paths) > 12 else ""))
            checks.append("sus discos")
        if any(i.is_container for i in items):
            texts.append("De los contenedores se pierde lo guardado fuera de sus volúmenes. Las imágenes y los "
                         "volúmenes con nombre no se borran.")
            checks.append("los volúmenes sin nombre")
        box.setInformativeText("\n\n".join(texts))
        check = QCheckBox("Borrar también " + " y ".join(checks))
        if checks:
            box.setCheckBox(check)
        remove = box.addButton("Eliminar para siempre", QMessageBox.DestructiveRole)
        box.setDefaultButton(box.addButton("Cancelar", QMessageBox.RejectRole))
        box.exec()
        if box.clickedButton() is not remove:
            return
        everything, hosts = check.isChecked(), dict(self.hosts)

        def work():
            gone, problems = [], []
            for item in items:
                try:
                    if item.uri not in hosts:
                        raise RuntimeError("su conexión no está en BoxEmu.")
                    left = hosts[item.uri].delete(item.uuid, everything)
                    gone.append(item.key)
                    problems += [f"{item.name}: no se pudo borrar {path}" for path in left or []]
                except Exception as exc:  # los demás se eliminan igual
                    problems.append(f"{item.name}: {explain(exc)}")
            return gone, problems

        def done(result):
            gone, problems = result
            self.trash.restore(gone)
            self.reload()
            self.changed.emit()
            if problems:
                QMessageBox.warning(self, "Papelera", "\n".join(problems))
        self._work("Eliminando…", work, done)
