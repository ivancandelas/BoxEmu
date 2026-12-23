"""Administrador de discos e imágenes de todas las conexiones."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QHBoxLayout, QHeaderView,
                               QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton, QTabWidget,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import media
from ..backend import explain
from ..media import DISK, IMAGE, ISO, VOLUME
from .hub_dialog import HubDialog, bytes_text
from .icons import icon
from .tasks import run_async

TABS = ((DISK, "storage", "Discos"), (ISO, "cd", "Discos ópticos (ISO)"),
        (IMAGE, "system", "Imágenes de contenedores"), (VOLUME, "shares", "Volúmenes"))
WARN = {DISK: "Se pierde todo su contenido. No se puede deshacer.",
        ISO: "Tendrás que descargarla de nuevo si la necesitas.",
        IMAGE: "Se puede volver a descargar, salvo que la hayas construido en este equipo.",
        VOLUME: "Se pierden los datos guardados en ellos. No se puede deshacer."}


class _Item(QTreeWidgetItem):
    """Ordena el tamaño por su valor, no por su texto."""

    def __lt__(self, other):
        column = self.treeWidget().sortColumn()
        a, b = self.data(column, Qt.UserRole + 1), other.data(column, Qt.UserRole + 1)
        return a < b if a is not None and b is not None else self.text(column).lower() < other.text(column).lower()


class MediaDialog(QDialog):
    create_vm, create_container = Signal(str), Signal(str)

    def __init__(self, parent, hosts, label):
        super().__init__(parent, windowTitle="Discos e imágenes")
        self.resize(900, 560)
        self.hosts, self.label = hosts, label
        self.filter = QLineEdit(placeholderText="Filtrar por nombre o por la máquina que lo usa",
                                clearButtonEnabled=True)
        self.filter.textChanged.connect(self._filter)
        self.tabs, self.trees, self.buttons = QTabWidget(), {}, {}
        for kind, picture, title in TABS:
            self._add_tab(kind, picture, title)
        self.tabs.currentChanged.connect(self._sync)
        self.status = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        box = QDialogButtonBox(QDialogButtonBox.Close)
        box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(self.filter)
        layout.addWidget(self.tabs, 1)
        layout.addWidget(self.status)
        layout.addWidget(box)
        self.busy, self.problems = False, []
        self.reload()

    def _add_tab(self, kind, picture, title):
        page, tree = QWidget(), QTreeWidget(rootIsDecorated=False, sortingEnabled=True, alternatingRowColors=True)
        tree.setHeaderLabels(["Nombre", "Ocupa", "Tamaño máximo" if kind == DISK else "", "Usado por", "Lugar"])
        tree.setColumnHidden(2, kind != DISK)
        tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        tree.header().setSectionResizeMode(0, QHeaderView.Interactive)
        for column, width in enumerate((330, 90, 120, 190)):
            tree.setColumnWidth(column, width)
        tree.sortByColumn(0, Qt.AscendingOrder)
        tree.itemSelectionChanged.connect(self._sync)
        bar = QHBoxLayout()
        own = {DISK: (("new", "add", "Nuevo disco…", self._new_disk),
                      ("resize", "display", "Agrandar…", self._resize)),
               ISO: (("vm", "new", "Crear máquina…", lambda: self._create(self.create_vm)),),
               IMAGE: (("hub", "add", "Buscar en Docker Hub…", self._hub),
                       ("container", "new", "Crear contenedor…", lambda: self._create(self.create_container))),
               VOLUME: ()}[kind]
        for key, image, text, slot in (*own, ("delete", "delete", "Eliminar…", self._delete)):
            button = QPushButton(icon(image), text, autoDefault=False)
            button.clicked.connect(lambda _=False, s=slot: s())
            self.buttons[kind, key] = button
            bar.addWidget(button)
        bar.addStretch()
        layout = QVBoxLayout(page)
        layout.addLayout(bar)
        layout.addWidget(tree)
        self.trees[kind] = tree
        self.tabs.addTab(page, icon(picture), title)

    # --- Lista ---------------------------------------------------------------------------
    def reload(self):
        self._work("Consultando…", lambda: media.collect(self.hosts), self._show)

    def _show(self, result):
        items, self.problems = result
        problems = self.problems
        for kind, picture, title in TABS:
            tree, mine = self.trees[kind], [m for m in items if m.kind == kind]
            tree.setSortingEnabled(False)
            tree.clear()
            for m in mine:
                row = _Item([m.name, bytes_text(m.size), bytes_text(m.capacity) if m.capacity else "",
                             ", ".join(m.used_by) or "Nadie", f"{m.place} — {self.label(m.uri)}"
                             if m.kind in (DISK, ISO) else m.place])
                row.setData(0, Qt.UserRole, m)
                row.setData(1, Qt.UserRole + 1, m.size)
                row.setData(2, Qt.UserRole + 1, m.capacity)
                row.setToolTip(0, m.id)
                row.setToolTip(3, ", ".join(m.used_by))
                tree.addTopLevelItem(row)
            tree.setSortingEnabled(True)
            self.tabs.setTabText([t[0] for t in TABS].index(kind), f"{title} ({len(mine)})")
        self._filter()
        self.status.setText("No se pudo consultar:\n" + "\n".join(problems) if problems else "")
        self._sync()

    def _filter(self, *_):
        text = self.filter.text().lower()
        for tree in self.trees.values():
            for i in range(tree.topLevelItemCount()):
                row = tree.topLevelItem(i)
                hidden = text not in f"{row.text(0)} {row.text(3)}".lower()
                row.setHidden(hidden)
                if hidden:  # lo que no se ve no debe poder borrarse
                    row.setSelected(False)

    def kind(self):
        return TABS[self.tabs.currentIndex()][0]

    def selected(self) -> list:
        return [i.data(0, Qt.UserRole) for i in self.trees[self.kind()].selectedItems()]

    def _sync(self, *_):
        kind, chosen = self.kind(), self.selected()
        for (k, key), button in self.buttons.items():
            if k == kind:
                button.setEnabled(not self.busy and {
                    "new": any(getattr(h, "can_create", False) for h in self.hosts),
                    "hub": any(hasattr(h, "search") for h in self.hosts),
                    "delete": bool(chosen) and not any(m.used_by for m in chosen),
                    "resize": len(chosen) == 1, "vm": len(chosen) == 1,
                    "container": len(chosen) == 1 and not chosen[0].id.startswith("sha256:")}[key])
        self.buttons[kind, "delete"].setToolTip("Lo usa alguna máquina o contenedor."
                                                if any(m.used_by for m in chosen) else "")
        if not self.busy and not self.problems:
            total = bytes_text(sum(max(0, m.size) for m in chosen))
            self.status.setText(f"Seleccionados: {len(chosen)}, {total}" if chosen else "")

    def _work(self, text, work, on_done):
        self.busy = True
        self.status.setText(text)
        self._sync()

        def done(result):
            self.busy = False
            on_done(result)
            self._sync()

        def failed(exc):
            self.busy = False
            self.status.setText("")
            self._sync()
            QMessageBox.critical(self, self.windowTitle(), explain(exc))
        run_async(work, done, failed)

    # --- Acciones ---------------------------------------------------------------------------
    def _create(self, signal):
        chosen = self.selected()[0].id
        self.accept()
        signal.emit(chosen)

    def _delete(self):
        kind, chosen = self.kind(), self.selected()
        names = [m.name for m in chosen]
        text = "\n".join(names[:12]) + (f"\n… y {len(names) - 12} más" if len(names) > 12 else "")
        box = QMessageBox(QMessageBox.Warning, "Eliminar", "¿Eliminar "
                          + (f"«{names[0]}»?" if len(names) == 1 else f"estos {len(names)} elementos?"), parent=self)
        box.setInformativeText((text + "\n\n" if len(names) > 1 else "") + WARN[kind])
        remove = box.addButton("Eliminar", QMessageBox.DestructiveRole)
        box.setDefaultButton(box.addButton("Cancelar", QMessageBox.RejectRole))
        box.exec()
        if box.clickedButton() is not remove:
            return

        def done(failed):
            if failed:
                QMessageBox.warning(self, "Eliminar", "\n\n".join(failed))
            self.reload()
        self._work("Eliminando…", lambda: media.delete(self.hosts, chosen), done)

    def _new_disk(self):
        hosts = [h for h in self.hosts if getattr(h, "can_create", False)]
        labels = [self.label(h.uri) for h in hosts]
        name, ok = QInputDialog.getText(self, "Nuevo disco", "Nombre:")
        if not ok or not name.strip():
            return
        gib, ok = QInputDialog.getInt(self, "Nuevo disco", "Tamaño máximo en GB (crece según se usa):", 20, 1, 65536)
        if not ok:
            return
        where, ok = QInputDialog.getItem(self, "Nuevo disco", "Conexión:", labels, 0, False) \
            if len(hosts) > 1 else (labels[0], True)
        if ok:
            host = hosts[labels.index(where)]
            self._work("Creando…", lambda: host.create_disk(name.strip().replace("/", "-"), gib),
                       lambda _: self.reload())

    def _resize(self):
        m = self.selected()[0]
        now = -(-m.capacity // 2**30)
        gib, ok = QInputDialog.getInt(self, "Agrandar disco", f"Nuevo tamaño máximo de «{m.name}» en GB.\nDespués, "
                                      "amplía la partición dentro del sistema invitado.", now + 10, now + 1, 65536)
        if ok:
            self._work("Agrandando…", lambda: media.resize(self.hosts, m, gib), lambda _: self.reload())

    def _hub(self):
        dialog = HubDialog(self, next(h for h in self.hosts if hasattr(h, "search")))

        def done(_):
            if dialog.choice and dialog.create:
                self.accept()
                self.create_container.emit(dialog.choice)
            elif dialog.choice:
                self.reload()
        dialog.finished.connect(done)
        dialog.open()
