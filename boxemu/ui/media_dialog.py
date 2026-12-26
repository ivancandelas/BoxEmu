"""Administrador de discos e imágenes de todas las conexiones."""
import re
from dataclasses import replace
from datetime import date
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QHeaderView,
                               QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton, QTabWidget,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import media
from ..backend import explain
from ..i18n import tr, trn
from ..media import DISK, IMAGE, ISO, VOLUME
from .hub_dialog import HubDialog, bytes_text
from .icons import icon
from .tasks import on_ui, run_async

TABS = ((DISK, "storage", tr("Disks")), (ISO, "cd", tr("Optical discs (ISO)")),
        (IMAGE, "system", tr("Container images")), (VOLUME, "shares", tr("Volumes")))
WARN = {DISK: tr("All its contents are lost. This cannot be undone."),
        ISO: tr("You will have to download it again if you need it."),
        IMAGE: tr("It can be downloaded again, unless you built it on this computer."),
        VOLUME: tr("The data stored in them is lost. This cannot be undone.")}


class _Item(QTreeWidgetItem):
    """Ordena el tamaño por su valor, no por su texto."""

    def __lt__(self, other):
        column = self.treeWidget().sortColumn()
        a, b = self.data(column, Qt.UserRole + 1), other.data(column, Qt.UserRole + 1)
        return a < b if a is not None and b is not None else self.text(column).lower() < other.text(column).lower()


class MediaDialog(QDialog):
    create_vm, create_container = Signal(str), Signal(str)
    build, upload = Signal(), Signal(object, str)  # upload: imagen, nombre con el que se sube
    browse, backup, restore = Signal(object), Signal(object, str), Signal(object, str, str)  # restore: conexión, archivo, nombre

    def __init__(self, parent, hosts, label):
        super().__init__(parent, windowTitle=tr("Disks and images"))
        self.resize(900, 560)
        self.hosts, self.label = hosts, label
        self.filter = QLineEdit(placeholderText=tr("Filter by name or by the machine using it"),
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
        self._round, self._sizes = 0, {}  # {conexión: {volumen: bytes}}, lo último que se supo
        self._measuring = set()
        self.reload()

    def _add_tab(self, kind, picture, title):
        page, tree = QWidget(), QTreeWidget(rootIsDecorated=False, sortingEnabled=True, alternatingRowColors=True)
        tree.setHeaderLabels([tr("Name"), tr("Takes up"), tr("Maximum size") if kind == DISK else "", tr("Used by"),
                              tr("Place")])
        tree.setColumnHidden(2, kind != DISK)
        tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        tree.header().setSectionResizeMode(0, QHeaderView.Interactive)
        for column, width in enumerate((330, 90, 120, 190)):
            tree.setColumnWidth(column, width)
        tree.sortByColumn(0, Qt.AscendingOrder)
        tree.itemSelectionChanged.connect(self._sync)
        bar = QHBoxLayout()
        own = {DISK: (("new", "add", tr("New disk…"), self._new_disk),
                      ("resize", "display", tr("Enlarge…"), self._resize)),
               ISO: (("vm", "new", tr("Create machine…"), lambda: self._create(self.create_vm)),),
               IMAGE: (("hub", "add", tr("Search Docker Hub…"), self._hub),
                       ("build", "settings", tr("Build…"), lambda: (self.accept(), self.build.emit())),
                       ("upload", "export", tr("Upload…"), self._upload),
                       ("container", "new", tr("Create container…"), lambda: self._create(self.create_container))),
               VOLUME: (("browse", "shares", tr("View files…"), lambda: self.browse.emit(self.selected()[0])),
                        ("backup", "storage", tr("Back up…"), self._backup),
                        ("restore", "restore", tr("Restore a backup…"), self._restore))}[kind]
        for key, image, text, slot in (*own, ("delete", "delete", tr("Delete…"), self._delete)):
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
        self._round += 1
        turn = self._round

        def partial(result):
            on_ui(lambda: turn == self._round and self.busy and self._show(result))
        self._measuring = {h.uri for h in self.hosts if hasattr(h, "volume_sizes")}
        self._work(tr("Querying…"), lambda: media.collect(self.hosts, partial), self._show)
        for host in self.hosts:
            if host.uri in self._measuring:  # aparte: puede tardar segundos
                run_async(host.volume_sizes, lambda found, u=host.uri: self._measured(turn, u, found),
                          lambda exc, u=host.uri: self._measured(turn, u, {}))

    def _measured(self, turn, uri, found):
        if turn != self._round:
            return
        self._measuring.discard(uri)
        self._sizes[uri] = found
        tree = self.trees[VOLUME]
        tree.setSortingEnabled(False)
        for i in range(tree.topLevelItemCount()):
            row = tree.topLevelItem(i)
            if row.data(0, Qt.UserRole).uri == uri:
                self._set_size(row, row.data(0, Qt.UserRole))
        tree.setSortingEnabled(True)
        self._sync()

    def _set_size(self, row, m):
        if m.kind == VOLUME:
            m = replace(m, size=self._sizes.get(m.uri, {}).get(m.id, -1))
        row.setData(0, Qt.UserRole, m)
        row.setText(1, tr("Measuring…") if m.size < 0 and m.uri in self._measuring else bytes_text(m.size))
        row.setData(1, Qt.UserRole + 1, m.size)

    def _show(self, result):
        items, self.problems = result
        problems = self.problems
        for kind, picture, title in TABS:
            tree, mine = self.trees[kind], [m for m in items if m.kind == kind]
            chosen, place = {i.data(0, Qt.UserRole).key for i in tree.selectedItems()}, tree.verticalScrollBar().value()
            tree.setSortingEnabled(False)
            tree.clear()
            for m in mine:
                row = _Item([m.name, "", bytes_text(m.capacity) if m.capacity else "",
                             ", ".join(m.used_by) or tr("Nobody"), f"{m.place} — {self.label(m.uri)}"
                             if m.kind in (DISK, ISO) else m.place])
                self._set_size(row, m)
                row.setData(2, Qt.UserRole + 1, m.capacity)
                row.setToolTip(0, m.id)
                row.setToolTip(3, ", ".join(m.used_by))
                tree.addTopLevelItem(row)
                row.setSelected(m.key in chosen)
            tree.setSortingEnabled(True)
            tree.verticalScrollBar().setValue(place)
            self.tabs.setTabText([t[0] for t in TABS].index(kind), f"{title} ({len(mine)})")
        self._filter()
        self.status.setText(tr("Could not be queried:\n") + "\n".join(problems) if problems else "")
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
                    "build": bool(self._engines()), "upload": len(chosen) == 1,
                    "browse": len(chosen) == 1, "backup": len(chosen) == 1, "restore": bool(self._engines()),
                    "resize": len(chosen) == 1, "vm": len(chosen) == 1,
                    "container": len(chosen) == 1 and not chosen[0].id.startswith("sha256:")}[key])
        self.buttons[kind, "delete"].setToolTip(tr("A machine or container is using it.")
                                                if any(m.used_by for m in chosen) else "")
        if not self.busy and not self.problems:
            total = bytes_text(sum(max(0, m.size) for m in chosen))
            self.status.setText(tr("Selected: {chosen}, {total}", chosen=len(chosen), total=total) if chosen else "")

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
        text = "\n".join(names[:12]) + (tr("\n… and {value} more", value=len(names) - 12) if len(names) > 12 else "")
        box = QMessageBox(QMessageBox.Warning, tr("Delete"), tr("Delete “{name}”?", name=names[0])
                          if len(names) == 1 else trn("Delete this {count} item?", "Delete these {count} items?",
                                                      len(names)), parent=self)
        box.setInformativeText((text + "\n\n" if len(names) > 1 else "") + WARN[kind])
        remove = box.addButton(tr("Delete"), QMessageBox.DestructiveRole)
        box.setDefaultButton(box.addButton(tr("Cancel"), QMessageBox.RejectRole))
        box.exec()
        if box.clickedButton() is not remove:
            return

        def done(failed):
            if failed:
                QMessageBox.warning(self, tr("Delete"), "\n\n".join(failed))
            self.reload()
        self._work(tr("Deleting…"), lambda: media.delete(self.hosts, chosen), done)

    def _engines(self):
        return [h for h in self.hosts if hasattr(h, "volume_sizes")]

    def _upload(self):
        image = self.selected()[0]
        start = "" if image.id.startswith("sha256:") else image.id
        name, ok = QInputDialog.getText(self, tr("Upload image"), tr(
            "Name to upload it with, including your user or server.\nFor example: user/app:1 or ghcr.io/user/app:1"), text=start)
        if ok and name.strip():
            self.upload.emit(image, name.strip())
            self.accept()

    def _backup(self):
        volume = self.selected()[0]
        start = Path.home() / f"{volume.name[:40]}-{date.today()}.tar.gz"
        path, _ = QFileDialog.getSaveFileName(self, tr("Back up “{name}”", name=volume.name), str(start), "(*.tar.gz)")
        if path:
            self.backup.emit(volume, path)
            self.accept()

    def _restore(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("Restore a backup"), str(Path.home()), "(*.tar.gz *.tgz *.tar)")
        if not path:
            return
        guess = re.sub(r"(-\d{4}-\d\d-\d\d)?\.(tar\.gz|tgz|tar)$", "", Path(path).name)
        name, ok = QInputDialog.getText(self, tr("Restore a backup"), tr("Name of the new volume:"), text=guess)
        hosts, labels = self._engines(), [self.label(h.uri) for h in self._engines()]
        where, ok = QInputDialog.getItem(self, tr("Restore a backup"), tr("Connection:"), labels, 0, False) if ok and len(hosts) > 1 else (
            labels[0], ok)
        if ok and name.strip():
            self.restore.emit(hosts[labels.index(where)], path, name.strip())
            self.accept()

    def _new_disk(self):
        hosts = [h for h in self.hosts if getattr(h, "can_create", False)]
        labels = [self.label(h.uri) for h in hosts]
        name, ok = QInputDialog.getText(self, tr("New disk"), tr("Name:"))
        if not ok or not name.strip():
            return
        gib, ok = QInputDialog.getInt(self, tr("New disk"), tr("Maximum size in GB (it grows as it is used):"), 20, 1,
                                      65536)
        if not ok:
            return
        where, ok = QInputDialog.getItem(self, tr("New disk"), tr("Connection:"), labels, 0, False) \
            if len(hosts) > 1 else (labels[0], True)
        if ok:
            host = hosts[labels.index(where)]
            self._work(tr("Creating…"), lambda: host.create_disk(name.strip().replace("/", "-"), gib),
                       lambda _: self.reload())

    def _resize(self):
        m = self.selected()[0]
        now = -(-m.capacity // 2**30)
        gib, ok = QInputDialog.getInt(self, tr("Enlarge disk"), tr("New maximum size of “{name}” in GB.\nAfterwards, "
                                                                   "enlarge the partition inside the guest system.",
                                                                   name=m.name), now + 10, now + 1, 65536)
        if ok:
            self._work(tr("Enlarging…"), lambda: media.resize(self.hosts, m, gib), lambda _: self.reload())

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
