"""Administrador de discos e imágenes de todas las conexiones."""
from dataclasses import replace
from datetime import date
from pathlib import Path

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QHeaderView,
                               QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QPushButton, QTabWidget,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import container_files, media
from ..backend import SESSION_POOL, explain
from ..i18n import tr, trn
from ..media import DISK, IMAGE, ISO, PLACE, VOLUME
from ..storage import STOPPED
from .disk_form import BringForm, CopyForm, DiskForm, ImportForm, IsoForm, OutsideDiskForm, PlaceForm, RestoreForm, VolumeForm, short
from .hub_dialog import HubDialog, bytes_text
from .icons import engine_icon, icon
from .tasks import on_ui, run_async

TABS = ((DISK, "storage", tr("Disks")), (ISO, "cd", tr("Optical discs (ISO)")),
        (IMAGE, "system", tr("Container images")), (VOLUME, "shares", tr("Volumes")), (PLACE, "home", tr("Locations")))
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
    create_vm, create_vm_disk, create_container = Signal(str), Signal(str), Signal(str)
    task = Signal(str, object, object, bool)  # título, trabajo(progreso, cancelado), lo que se dice al terminar o una función que lo da, si se puede cancelar
    switch = Signal(object, str, str, int)  # conexión, volumen, nombre de la copia que usarán sus contenedores, bytes
    build, upload = Signal(), Signal(object, str)  # upload: imagen, nombre con el que se sube
    add_iso = Signal(object, object, dict)  # conexión, imagen del catálogo por descargar o None, argumentos de add_iso
    move = Signal(object, dict, object, str)  # conexión, argumentos de edit_disk, máquina que lo usa, nombre
    browse, backup, restore = Signal(object), Signal(object, str), Signal(object, str, str)  # restore: conexión, archivo, nombre

    def __init__(self, parent, hosts, label):
        super().__init__(parent, windowTitle=tr("Disks and images"))
        self.resize(900, 560)
        self.hosts, self.label, self._made = hosts, label, None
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
        tree.setHeaderLabels([tr("Name"), tr("Takes up"), tr("Maximum size") if kind == DISK else tr("Free") if kind == PLACE else "",
                              tr("Contains") if kind == PLACE else tr("Used by"), tr("Folder") if kind == PLACE else tr("Place")])
        tree.setColumnHidden(2, kind not in (DISK, PLACE))
        tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        tree.header().setSectionResizeMode(0, QHeaderView.Interactive)
        for column, width in enumerate((330, 90, 120, 190)):
            tree.setColumnWidth(column, width)
        tree.sortByColumn(0, Qt.AscendingOrder)
        tree.itemSelectionChanged.connect(self._sync)
        if kind == DISK:
            tree.itemDoubleClicked.connect(lambda *_: self.buttons[DISK, "edit"].isEnabled() and self._edit())
        if kind == PLACE:
            tree.itemDoubleClicked.connect(lambda *_: self._content())
        bar = QHBoxLayout()
        own = {DISK: (("new", "add", tr("New disk…"), self._new_disk),
                      ("import", "export", tr("Import…"), self._import_disk),
                      ("edit", "settings", tr("Edit…"), self._edit)),
               ISO: (("add", "add", tr("Add…"), self._add_iso),
                     ("edit", "settings", tr("Edit…"), self._edit_iso),
                     ("vm", "new", tr("Create machine…"), lambda: self._create(self.create_vm))),
               IMAGE: (("hub", "add", tr("Search Docker Hub…"), self._hub),
                       ("build", "settings", tr("Build…"), lambda: (self.accept(), self.build.emit())),
                       ("container", "new", tr("Create container…"), lambda: self._create(self.create_container))),
               VOLUME: (("volume", "add", tr("New volume…"), self._new_volume),
                        ("edit", "settings", tr("Edit…"), self._edit_volume),
                        ("browse", "shares", tr("View files…"), lambda: self.browse.emit(self.selected()[0]))),
               PLACE: (("place_new", "add", tr("Add folder…"), self._add_place),
                       ("place_edit", "settings", tr("Edit…"), self._edit_place),
                       ("content", "storage", tr("View its disks"), self._content))}[kind]
        extra = {DISK: (("copy", tr("Duplicate…"), self._duplicate), ("vm", tr("Create machine…"), lambda: self._create(self.create_vm_disk)),
                        ("unplug", tr("Disconnect from its machine…"), self._unplug), ("compact", tr("Compact…"), self._compact),
                        ("forget", tr("Remove from the list…"), self._forget),
                        ("folder", tr("Open its folder"), self._open_folder)),
                 PLACE: (("place_start", tr("Start using it again"), self._start_place), ("refresh", tr("Look for new files"), self._refresh_place),
                         ("folder", tr("Open its folder"), self._open_folder)),
                 ISO: (("folder", tr("Open its folder"), self._open_folder),),
                 IMAGE: (("tag", tr("Change name…"), self._tag), ("pull", tr("Update"), self._pull), ("save", tr("Save to a file…"), self._save_image),
                         ("load", tr("Load from a file…"), self._load_image), ("upload", tr("Upload…"), self._upload)),
                 VOLUME: (("backup", tr("Back up…"), self._backup), ("restore", tr("Restore a backup…"), self._restore),
                          ("empty", tr("Empty…"), self._empty))}[kind]
        for key, image, text, slot in own:
            self.buttons[kind, key] = button = QPushButton(icon(image), text, autoDefault=False)
            button.clicked.connect(lambda _=False, s=slot: s())
            bar.addWidget(button)
        more = QPushButton(tr("More"), autoDefault=False)
        menu = QMenu(more)
        for key, text, slot in extra:
            self.buttons[kind, key] = action = menu.addAction(text)
            action.triggered.connect(lambda _=False, s=slot: s())
        more.setMenu(menu)
        bar.addWidget(more)
        self.buttons[kind, "delete"] = button = QPushButton(icon("delete"), tr("Remove from the list…") if kind == PLACE else tr("Delete…"),
                                                                      autoDefault=False)
        button.clicked.connect(lambda _=False: self._remove_place() if kind == PLACE else self._delete())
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
            made, fresh = any(m.key == self._made for m in mine), None  # el recién creado queda elegido
            tree.setSortingEnabled(False)
            tree.clear()
            for m in mine:
                if kind == PLACE:
                    m, inside = self._weigh(m, items)
                row = _Item([m.name, "", bytes_text(m.capacity) if m.capacity else tr("Stopped") if m.format == STOPPED else "", inside,
                             f"{short(m.place)} — {self.label(m.uri)}"] if kind == PLACE else [m.name, "", bytes_text(m.capacity) if m.capacity else "",
                             ", ".join(m.used_by) or (tr("Nobody (disconnected from “{name}”)", name=m.spare) if m.spare else tr("Nobody")), f"{m.place} — {self.label(m.uri)}"
                             if m.kind in (DISK, ISO) else m.place])
                self._set_size(row, m)
                row.setData(2, Qt.UserRole + 1, m.capacity)
                row.setToolTip(0, m.place if kind == PLACE else "\n".join(filter(None, (m.id.partition("|")[2] or m.id, m.blocked))))
                row.setToolTip(3, ", ".join(m.used_by))
                tree.addTopLevelItem(row)
                row.setSelected(m.key == self._made if made else m.key in chosen)
                if m.key == self._made:
                    fresh = row
            tree.setSortingEnabled(True)
            tree.verticalScrollBar().setValue(place)
            if fresh:
                tree.scrollToItem(fresh)
                self._made = None
            self.tabs.setTabText([t[0] for t in TABS].index(kind), f"{title} ({len(mine)})")
        self._filter()
        self.status.setText(tr("Could not be queried:\n") + "\n".join(problems) if problems else "")
        self._sync()

    def _inside(self, place, items) -> list:
        """Los discos e ISO de su carpeta, aunque salgan por otra conexión que ve la misma."""
        here = {h.uri for h in self.hosts if getattr(h, "local", False)}
        return [m for m in items if m.kind in (DISK, ISO) and str(Path(m.id).parent) == place.place and (
            m.uri == place.uri or {m.uri, place.uri} <= here)]

    def _weigh(self, place, items):
        """(la ubicación con lo que ocupa lo que contiene, cuánto es)."""
        mine = self._inside(place, items)
        count, isos = sum(m.kind == DISK for m in mine), sum(m.kind == ISO for m in mine)
        text = ", ".join(filter(None, (count and tr("Disks: {count}", count=count), isos and f"ISO: {isos}")))
        return replace(place, size=sum(max(0, m.size) for m in mine)), text or tr("Nothing")

    def _filter(self, *_):
        text = self.filter.text().lower()
        for tree in self.trees.values():
            for i in range(tree.topLevelItemCount()):
                row = tree.topLevelItem(i)
                hidden = text not in f"{row.text(0)} {row.text(3)} {row.text(4)}".lower()
                row.setHidden(hidden)
                if hidden:  # lo que no se ve no debe poder borrarse
                    row.setSelected(False)

    def kind(self):
        return TABS[self.tabs.currentIndex()][0]

    def selected(self) -> list:
        return [i.data(0, Qt.UserRole) for i in self.trees[self.kind()].selectedItems()]

    def _sync(self, *_):
        kind, chosen = self.kind(), self.selected()
        one = chosen[0] if len(chosen) == 1 else None
        host = next((h for h in self.hosts if one and h.uri == one.uri), None)
        free, named = one and not one.used_by, one and not one.id.startswith("sha256:")
        creates = any(getattr(h, "can_create", False) for h in self.hosts)
        stopped = bool(one) and one.format == STOPPED
        own = kind == PLACE and one and one.name == SESSION_POOL and host.session  # se crea sola al usarla
        files = kind != DISK or getattr(host, "can_create", False)
        outside = one and kind == DISK and hasattr(host, "disk_form")
        able = {"new": creates or any(hasattr(h, "disk_form") for h in self.hosts), "add": creates, "import": creates or any(hasattr(h, "forget_disk") for h in self.hosts),
                "edit": (one.grows or host.disk_form == "vbox") and not one.blocked if outside else one and files and (kind != ISO or free), "copy": one and not one.blocked if outside else one and files,
                "vm": one and (kind == ISO or free and getattr(host, "can_import", False)), "folder": one and getattr(host, "local", False) and not one.blocked,
                "hub": any(hasattr(h, "search") for h in self.hosts), "build": self._engines(), "volume": self._engines(), "restore": self._engines(),
                "load": self._engines(), "upload": one, "tag": one, "pull": named, "save": one, "browse": one, "backup": one, "container": named,
                "unplug": one and one.used_by and (files or outside and not one.blocked), "compact": one and (one.format in ("qcow2", "raw") if files else hasattr(host, "compact") and one.format == "VDI" and not one.blocked),
                "forget": free and one.blocked and hasattr(host, "forget_disk"), "empty": one,
                "place_new": creates, "place_edit": one and not own, "content": one and not stopped, "place_start": stopped,
                "refresh": one and not stopped, "delete": one and not own if kind == PLACE else chosen and not any(m.used_by or m.blocked for m in chosen)}
        for (k, key), button in self.buttons.items():
            if k == kind:
                button.setEnabled(not self.busy and bool(able[key]))
        self.buttons[kind, "delete"].setToolTip(tr("BoxEmu needs it: it is where it keeps your machines.") if own else tr("A machine or container is using it.")
                                                if any(m.used_by for m in chosen) else next((m.blocked for m in chosen if m.blocked), ""))
        if not self.busy and not self.problems:
            total = bytes_text(sum(max(0, m.size) for m in chosen))
            self.status.setText(one.blocked if one and one.blocked else tr("Selected: {chosen}, {total}", chosen=len(chosen), total=total) if chosen else "")
            if kind == PLACE:
                same = [m.name for m in self._items(PLACE) if one and one.drive and m.drive == one.drive and m.key != one.key and m.place != one.place]
                self.status.setText(tr("On the same drive, so they share the free space: {names}", names=", ".join([one.name, *dict.fromkeys(
                    n for n in same if n != one.name)])) if same else "")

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
        spare = "\n".join(tr("“{disk}” is disconnected, but “{name}” still keeps it.", disk=m.name, name=m.spare) for m in chosen[:12] if m.spare)
        box.setInformativeText((text + "\n\n" if len(names) > 1 else "") + (spare + "\n\n" if spare else "") + WARN[kind])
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

    def _items(self, kind):
        tree = self.trees[kind]
        return [tree.topLevelItem(i).data(0, Qt.UserRole) for i in range(tree.topLevelItemCount())]

    def _restore(self):
        form = RestoreForm(self, [(h, self.label(h.uri)) for h in self._engines()], {(m.uri, m.id) for m in self._items(VOLUME)})

        def restore():
            self.restore.emit(*form.values())
            self.accept()
        form.accepted.connect(restore)
        form.open()

    def _new_disk(self):
        """VirtualBox y Proxmox piden otras cosas: si hay varios sitios, primero se elige."""
        outside = [h for h in self.hosts if hasattr(h, "disk_form")]
        own = any(getattr(h, "can_create", False) for h in self.hosts)
        if len(outside) + own == 1:
            return self._new_outside(outside[0]) if outside else self._new_own_disk()
        menu = QMenu(self)
        if own:
            menu.addAction(icon("system"), "KVM / QEMU", self._new_own_disk)
        for host in outside:
            menu.addAction(engine_icon(host.uri), self.label(host.uri), lambda h=host: self._new_outside(h))
        menu.popup(self.buttons[DISK, "new"].mapToGlobal(self.buttons[DISK, "new"].rect().bottomLeft()))

    def _new_outside(self, host):
        form = OutsideDiskForm(self, host, self.label(host.uri))

        def created(key):
            self._made = DISK, host.uri, key
            self.reload()
        form.accepted.connect(lambda: self._work(tr("Creating…"), lambda spec=form.values(): host.new_disk(**spec), created))
        form.open()

    def _edit_outside(self, m, host):
        form = OutsideDiskForm(self, host, self.label(m.uri), m)

        def save():
            spec = form.changes()
            if form.moves():  # puede tardar: sigue en la ventana principal. VirtualBox no sabe dejarlo a medias sin riesgo
                return self._start(tr("Changing “{name}”", name=m.name), lambda *report: host.edit_disk(m.id, **spec, progress=report[0], cancelled=report[1]),
                                   tr("“{name}” was changed.", name=m.name), host.disk_form != "vbox")

            def saved(key):
                self._made = DISK, host.uri, key
                self.reload()
            self._work(tr("Saving…"), lambda: host.edit_disk(m.id, **spec), saved)
        form.accepted.connect(save)
        form.open()

    def _forget(self):
        m = self.selected()[0]
        if self._ask(tr("Remove from the list"), tr("Remove “{name}” from the list?", name=m.name), tr(
                "Its file cannot be opened. If it is on a drive you will connect again, leave it. No file is deleted."), tr("Remove")):
            self._work(tr("Saving…"), lambda: self._place(m).forget_disk(m.id), lambda _: self.reload())

    def _new_own_disk(self):
        form = DiskForm(self, [(h, self.label(h.uri)) for h in self.hosts if getattr(h, "can_create", False)],
                        {(m.uri, m.place, m.name) for m in self._items(DISK)})

        def create():
            host, spec = form.host(), form.values()

            def created(result):
                self._made = DISK, host.uri, result[0]
                self.reload()
                if result[1]:
                    QMessageBox.information(self, tr("New disk"), result[1])

            def work():
                path = host.new_disk(**spec)
                return path, host.plug(spec["uuid"], path) if spec["uuid"] else ""
            self._work(tr("Creating…"), work, created)
        form.accepted.connect(create)
        form.open()

    def _add_iso(self):
        form = IsoForm(self, [(h, self.label(h.uri)) for h in self.hosts if getattr(h, "can_create", False)],
                       {(m.uri, m.place, m.name) for m in self._items(ISO)})

        def add():  # tarda: sigue en la ventana principal
            self.add_iso.emit(*form.values())
            self.accept()
        form.accepted.connect(add)
        form.open()

    def _new_volume(self):
        form = VolumeForm(self, [(h, self.label(h.uri)) for h in self._engines()], {(m.uri, m.id) for m in self._items(VOLUME)})

        def create():
            host, spec = form.host(), form.spec()

            def created(_):
                self._made = VOLUME, host.uri, spec.name
                self.reload()
            self._work(tr("Creating…") if spec.kind == container_files.PLAIN else tr("Checking that it can be opened…"),
                       lambda: container_files.create_volume(host, spec), created)
        form.accepted.connect(create)
        form.open()

    def _start(self, title, work, text, can_cancel=True):
        """Lo que tarda sigue en la ventana principal: work(progreso, cancelado)."""
        self.task.emit(title, work, text, can_cancel)
        self.accept()

    def _with_places(self, hosts, then):
        """Consulta el espacio de cada ubicación y abre el formulario."""
        self._work(tr("Querying…"), lambda: {h.uri: h.pool_space() for h in hosts}, lambda found: (self.status.setText(""), then(found)))

    def _exists(self, kind):
        found = {(m.uri, m.place if kind in (DISK, ISO) else "", m.name) for m in self._items(kind)}
        return lambda uri, place, name: (uri, place, name) in found

    def _place(self, m):
        return next(h for h in self.hosts if h.uri == m.uri)

    def _open_folder(self):
        m = self.selected()[0]
        QDesktopServices.openUrl(QUrl.fromLocalFile(m.place if m.kind == PLACE else str(Path(m.id).parent)))

    def _import_disk(self):
        """Con VirtualBox y QEMU a la vez, primero se elige para cuál."""
        outside = [h for h in self.hosts if hasattr(h, "forget_disk")]
        own = any(getattr(h, "can_create", False) for h in self.hosts)
        if len(outside) + own == 1:
            return self._bring(outside[0]) if outside else self._import_own()
        menu, button = QMenu(self), self.buttons[DISK, "import"]
        if own:
            menu.addAction(icon("system"), "KVM / QEMU", self._import_own)
        for host in outside:
            menu.addAction(engine_icon(host.uri), self.label(host.uri), lambda h=host: self._bring(h))
        menu.popup(button.mapToGlobal(button.rect().bottomLeft()))

    def _bring(self, host):
        form = BringForm(self, host, self.label(host.uri))

        def go():
            spec = form.values()
            self._start(tr("Importing “{name}”", name=spec["name"]), lambda *report: host.import_disk(**spec, progress=report[0], cancelled=report[1]),
                        tr("“{name}” is in Disks and images.", name=spec["name"]))
        form.accepted.connect(go)
        form.open()

    def _import_own(self):
        hosts = [h for h in self.hosts if getattr(h, "can_create", False)]

        def show(places):
            form = ImportForm(self, [(h, self.label(h.uri)) for h in hosts], self._exists(DISK), places)

            def go():
                host, spec = form.values()
                self._start(tr("Importing “{name}”", name=spec["stem"]), lambda *report: host.import_disk(**spec, progress=report[0], cancelled=report[1]),
                            tr("“{name}” is in Disks and images.", name=spec["stem"]))
            form.accepted.connect(go)
            form.open()
        self._with_places(hosts, show)

    def _duplicate(self):
        m = self.selected()[0]
        if hasattr(self._place(m), "disk_form"):
            return self._duplicate_outside(m, self._place(m))
        host, end = self._place(m), Path(m.name).suffix
        exists = self._exists(DISK)

        def show(places):
            form = CopyForm(self, tr("Duplicate “{name}”", name=m.name), [(host, self.label(m.uri))], tr("{name}-copy", name=Path(m.name).stem),
                            tr("Duplicate"), lambda uri, place, name: exists(uri, place, name + end), tr("The copy is not connected to any machine."),
                            places=places[m.uri], place=m.place)
            form._was = None
            form._sync()

            def go():
                _, name, pool, _ = form.values()
                self._start(tr("Copying “{name}”", name=m.name), lambda *report: host.duplicate_disk(m.id, name, pool, *report),
                            tr("“{name}” is in Disks and images.", name=name))
            form.accepted.connect(go)
            form.open()
        self._with_places([host], show)

    def _duplicate_outside(self, m, host):
        form = OutsideDiskForm(self, host, self.label(m.uri), copy=m)
        form.accepted.connect(lambda: self._start(
            tr("Copying “{name}”", name=m.name), lambda *report, spec=form.values(): host.duplicate_disk(m.id, **spec, progress=report[0], cancelled=report[1]),
            tr("The copy of “{name}” is in Disks and images.", name=m.name)))
        form.open()

    def _unplug_outside(self, m, host):
        if len(m.used_by) > 1:
            return QMessageBox.information(self, tr("Disconnect disk"), tr("Several machines use this disk. Change it in the settings of each one."))

        def done(note):
            if note:
                QMessageBox.information(self, tr("Disconnect disk"), note)
            self.reload()
        if self._ask(tr("Disconnect disk"), tr("Disconnect “{disk}” from “{name}”?", disk=m.name, name=m.used_by[0]), tr(
                "The disk is not deleted. If the system of the machine is on it, it will not start."), tr("Disconnect")):
            self._work(tr("Disconnecting…"), lambda: host.unplug_disk(m.id), done)

    def _ask(self, title, text, detail, action, danger=False) -> bool:
        box = QMessageBox(QMessageBox.Warning if danger else QMessageBox.Question, title, text, parent=self)
        box.setInformativeText(detail)
        yes = box.addButton(action, QMessageBox.DestructiveRole if danger else QMessageBox.AcceptRole)
        box.setDefaultButton(box.addButton(tr("Cancel"), QMessageBox.RejectRole))
        box.exec()
        return box.clickedButton() is yes

    def _unplug(self):
        m = self.selected()[0]
        host = self._place(m)
        if hasattr(host, "disk_form"):
            return self._unplug_outside(m, host)

        def show(vms):
            owners = [v for v in vms if any(d.source == m.id for d in v.config.disks)]
            if len(owners) != 1:
                self.status.setText("")
                return QMessageBox.information(self, tr("Disconnect disk"), tr(
                    "Several machines use this disk. Change it in the settings of each one.") if owners else tr(
                    "It is used by {names}, but not as a connected disk.", names=", ".join(m.used_by)))
            vm = owners[0]
            if self._ask(tr("Disconnect disk"), tr("Disconnect “{disk}” from “{name}”?", disk=m.name, name=vm.name), tr(
                    "It is running: unmount the disk inside it first, or unsaved data will be lost. The file is not deleted.") if vm.active else tr(
                    "The file is not deleted. If its system is on this disk, it will not start."), tr("Disconnect"), vm.active):
                self._work(tr("Disconnecting…"), lambda: host.unplug(vm.uuid, m.id), lambda _: self.reload())
        self._work(tr("Querying…"), host.list_vms, show)

    def _compact(self):
        m = self.selected()[0]
        host = self._place(m)
        if hasattr(host, "disk_form"):
            if self._ask(tr("Compact disk"), tr("Compact “{name}”?", name=m.name), tr(
                    "It gives back to this computer the space filled with zeros. Its maximum size and its files do not change. Its machine must be off.\n\n"
                    "To recover more, first fill the free space with zeros inside the machine: “zerofree” in Linux or “sdelete -z” in Windows."), tr("Compact")):
                self._start(tr("Compacting “{name}”", name=m.name), lambda *report: host.compact(m.id, *report), lambda freed: tr(
                    "“{name}”: {size} recovered.", name=m.name, size=bytes_text(freed)) if freed >= 2**20 else tr(
                    "“{name}” had nothing to give back. Fill its free space with zeros inside the machine and try again.", name=m.name), False)
            return
        if self._ask(tr("Compact disk"), tr("Compact “{name}”?", name=m.name), tr(
                "It gives back to this computer the space the disk takes up and no longer uses. Its maximum size and its files do not change.\n\n"
                "If its machine is off, a compact copy is made and replaces the disk at the end: it may take a while and needs free space. "
                "If it is running, its system is asked to do it, which needs the guest agent."), tr("Compact")):
            self._start(tr("Compacting “{name}”", name=m.name), lambda *report: host.compact(m.id, *report), lambda freed: tr(
                "“{name}”: {size} recovered.", name=m.name, size=bytes_text(freed)) if freed >= 2**20 else tr(
                "“{name}” had nothing to give back. Inside the machine, delete what you do not need, run “fstrim -av” or optimize the drives in "
                "Windows, and try again.", name=m.name))

    def _empty(self):
        m = self.selected()[0]
        host = self._place(m)

        def show(where):
            self.status.setText("")
            if self._ask(tr("Empty volume"), tr("Delete everything “{name}” contains?", name=m.name), "\n\n".join(filter(None, (
                    where and tr("Its files are in {where}: they are deleted from there.", where=where),
                    m.used_by and tr("It is used by {names}.", names=", ".join(m.used_by)),
                    tr("The volume stays, empty. This cannot be undone.")))), tr("Empty"), True):
                self._work(tr("Emptying…"), lambda: container_files.empty(host, m.id), lambda _: self.reload())
        self._work(tr("Querying…"), lambda: container_files.outside(host, m.id), show)

    # --- Ubicaciones -------------------------------------------------------------------------
    def _add_place(self):
        known = self._items(PLACE)
        form = PlaceForm(self, [(h, self.label(h.uri)) for h in self.hosts if getattr(h, "can_create", False)],
                         {(m.uri, m.name) for m in known}, {(m.uri, m.place): m.name for m in known})

        def go():
            host, name, folder = form.host(), form.name.text().strip(), form.folder.edit.text().strip()

            def added(_):
                self._made = PLACE, host.uri, name
                self.reload()
            self._work(tr("Adding “{name}”", name=name), lambda: host.add_place(name, folder), added)
        form.accepted.connect(go)
        form.open()

    def _edit_place(self):
        m = self.selected()[0]
        host = self._place(m)
        form = PlaceForm(self, [(host, self.label(m.uri))], {(x.uri, x.name) for x in self._items(PLACE)}, edit=m)

        def go():
            name = form.name.text().strip()

            def renamed(_):
                self._made = PLACE, m.uri, name
                self.reload()
            self._work(tr("Saving…"), lambda: host.rename_place(m.name, name), renamed)
        form.accepted.connect(go)
        form.open()

    def _content(self):
        """Los discos de esa ubicación, o sus ISO si no tiene."""
        m = self.selected()[0]
        inside = self._inside(m, self._items(DISK) + self._items(ISO))
        kind = DISK if not inside or any(x.kind == DISK for x in inside) else ISO
        first = next((x for x in inside if x.kind == kind), None)
        self.filter.setText(f"{first.place if first else m.name} — {self.label(first.uri if first else m.uri)}")
        self.tabs.setCurrentIndex([t[0] for t in TABS].index(kind))

    def _start_place(self):
        m = self.selected()[0]
        self._work(tr("Starting…"), lambda: self._place(m).start_place(m.name), lambda _: self.reload())

    def _refresh_place(self):
        m = self.selected()[0]
        self._work(tr("Querying…"), lambda: self._place(m).refresh_place(m.name), lambda _: self.reload())

    def _remove_place(self):
        m = self.selected()[0]
        inside = self._inside(m, self._items(DISK) + self._items(ISO))
        if self._ask(tr("Remove location"), tr("Remove “{name}” from the list?", name=m.name), tr(
                "The folder and its files stay as they are, and the machines that use them keep working. You can add it again at any time.") + (
                "\n\n" + tr("Files BoxEmu will stop showing: {count}", count=len(inside)) if inside else ""),
                tr("Remove")):
            self._work(tr("Removing…"), lambda: self._place(m).remove_place(m.name), lambda _: self.reload())

    def _edit_iso(self):
        m = self.selected()[0]
        host, exists = self._place(m), self._exists(ISO)

        def show(places):
            form = CopyForm(self, tr("Edit “{name}”", name=m.name), [(host, self.label(m.uri))], Path(m.name).stem, tr("Save"),
                            lambda uri, place, name: exists(uri, place, name + ".iso"), places=places[m.uri], place=m.place)

            def go():
                _, name, pool, _ = form.values()
                self._start(tr("Changing “{name}”", name=m.name), lambda *report: host.edit_iso(m.id, name, pool, *report),
                            tr("“{name}” was changed.", name=m.name))
            form.accepted.connect(go)
            form.open()
        self._with_places([host], show)

    def _edit_volume(self):
        m = self.selected()[0]
        host, exists = self._place(m), self._exists(VOLUME)
        hosts = sorted(self._engines(), key=lambda h: h is not host)
        form = CopyForm(self, tr("Edit “{name}”", name=m.name), [(h, self.label(h.uri)) for h in hosts], m.name, tr("Save"), exists,
                        tr("A volume cannot be changed: its content is copied to a new one."), tr("Keep the original too"),
                        tr("It is used by {names}, so the original is kept. Afterwards, choose the new one in their settings.",
                           names=", ".join(m.used_by)) if m.used_by else "", switch=tr(
                               "Make them use the copy: they are recreated, and stop while it is copied") if m.used_by else "")
        form.switch.setChecked(False)

        def go():
            target, name, _, keep = form.values()
            if form.switches():
                self.switch.emit(host, m.id, name, max(0, m.size))
                return self.accept()
            self._start(tr("Copying the volume “{name}”", name=m.name), lambda *report: container_files.copy_volume(
                host, m.id, target, name, keep, *report, size=max(0, m.size)), tr("The volume “{name}” is ready.", name=name))
        form.accepted.connect(go)
        form.open()

    def _tag(self):
        m = self.selected()[0]
        host, loose = self._place(m), m.id.startswith("sha256:")
        form = CopyForm(self, tr("Change name"), [(host, self.label(m.uri))], "" if loose else m.name, tr("Save"), self._exists(IMAGE),
                        tr("For example, user/app:1. Without a tag, “latest” is used."), "" if loose else tr("Keep the previous name too"),
                        tr("It is used by {names}, so the previous name is kept.", names=", ".join(m.used_by)) if m.used_by and not loose else "")
        form.accepted.connect(lambda: self._work(tr("Saving…"), lambda: host.tag_image(m.id, form.name.text().strip(), form.keep.isChecked()),
                                                 lambda _: self.reload()))
        form.open()

    def _pull(self):
        m = self.selected()[0]
        host = self._place(m)
        self._start(tr("Updating “{name}”", name=m.name), lambda *report: host.pull(m.id, *report), tr(
            "“{name}” is up to date. The containers keep using the previous one until you update them.", name=m.name))

    def _save_image(self):
        m = self.selected()[0]
        host, start = self._place(m), Path.home() / (m.name.replace("/", "-").replace(":", "-")[:60] + ".tar")
        path, _ = QFileDialog.getSaveFileName(self, tr("Save to a file…"), str(start), "(*.tar)")
        if path:
            self._start(tr("Saving “{name}”", name=m.name), lambda *report: container_files.save_image(host, m.id, path, *report, size=max(0, m.size)),
                        tr("The image was saved in {path}", path=path))

    def _load_image(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("Load from a file…"), str(Path.home()), "(*.tar *.tar.gz *.tgz)")
        hosts = self._engines()
        if not path:
            return
        chosen = self.selected()
        host = self._place(chosen[0]) if chosen else hosts[0]
        labels = [self.label(h.uri) for h in hosts]
        if len(hosts) > 1:
            where, ok = QInputDialog.getItem(self, tr("Load from a file…"), tr("Connection:"), labels, hosts.index(host), False)
            if not ok:
                return
            host = hosts[labels.index(where)]
        self._start(tr("Loading “{name}”", name=Path(path).name), lambda *report: container_files.load_image(host, path, *report),
                    tr("The image is in Disks and images."))

    def _edit(self):
        m = self.selected()[0]
        host = next(h for h in self.hosts if h.uri == m.uri)
        if hasattr(host, "disk_form"):
            return self._edit_outside(m, host)
        form = DiskForm(self, [(host, self.label(m.uri))], {(o.uri, o.place, o.name) for o in self._items(DISK)}, m)

        def save():
            spec = {"path": m.id} | form.changes()
            if form.copies():  # puede tardar: sigue en la ventana principal
                self.move.emit(host, spec, form.owner_key(), m.name)
                return self.accept()

            def saved(result):
                path, note = result
                if note:
                    QMessageBox.information(self, self.windowTitle(), note)
                self._made = DISK, host.uri, path
                self.reload()
            self._work(tr("Saving…"), lambda: host.edit_disk(**spec), saved)
        form.accepted.connect(save)
        form.open()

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
