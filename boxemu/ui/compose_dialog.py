"""Un proyecto de Compose: su registro y sus archivos. También, crear uno nuevo."""
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFontDatabase
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QPlainTextEdit, QPushButton, QTabWidget, QVBoxLayout, QWidget)

from .. import compose
from ..backend import explain
from ..compose import Project
from ..i18n import tr
from .icons import icon
from .log_view import LogView
from .tasks import run_async
from .wizard import warning_label

EVERY = 3000


def _editor(text="") -> QPlainTextEdit:
    edit = QPlainTextEdit(text, lineWrapMode=QPlainTextEdit.NoWrap)
    edit.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
    edit.setTabStopDistance(2 * edit.fontMetrics().horizontalAdvance(" "))
    return edit


class ComposeWindow(QDialog):
    """No impide usar la ventana principal. `apply` pide levantar el proyecto con lo guardado."""
    apply = Signal(object)
    leftovers = Signal(list)  # servicios que ya no están en el archivo, para quitar sus contenedores

    def __init__(self, parent, engine, project: Project, services=(), page="log"):
        super().__init__(parent, windowTitle=tr("Project “{name}”", name=project.name))
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(820, 600)
        self.engine, self.project, self._loading, self._closed = engine, project, False, False
        self.services = set(services)
        self.log = LogView(project.name)
        self.service = QComboBox()
        self.service.addItem(tr("All services"), "")
        for name in sorted(set(services)):
            self.service.addItem(name, name)
        self.log.row.insertWidget(0, self.service)
        self.service.currentIndexChanged.connect(lambda: self._load(False))
        self.tabs = QTabWidget()
        self.tabs.addTab(self.log, icon("notes"), tr("Log"))
        self.edits: dict[Path, QPlainTextEdit] = {}
        self.before: dict[Path, str | None] = {}
        self.gone: list[str] = []
        self.clean = QPushButton(icon("delete"), tr("Remove their containers…"), autoDefault=False, visible=False, clicked=self._clean)
        self.note, self.warning = QLabel(wordWrap=True, textFormat=Qt.PlainText, objectName="dim"), warning_label()
        self.warning.hide()
        problem = project.problem()
        for path in [] if problem else dict.fromkeys([*project.paths(), project.env_path()]):
            try:
                self.before[path] = compose.read(path)
            except Exception as exc:
                problem = explain(exc)
                continue
            edit = self.edits[path] = _editor(self.before[path] or "")
            if self.before[path] is None:
                edit.setPlaceholderText(tr("It does not exist yet. Example:") + "\nPASSWORD=…")
            edit.textChanged.connect(self._edited)
            self.tabs.addTab(edit, icon("settings"), path.name)
        self.note.setText(problem or project.folder)
        self.save = QPushButton(tr("Save"), autoDefault=False, clicked=lambda: self._save(False))
        self.save_apply = QPushButton(tr("Save and apply"), autoDefault=False, clicked=lambda: self._save(True))
        self.save_apply.setProperty("primary", True)
        folder = QPushButton(tr("Open folder"), autoDefault=False, visible=Path(project.folder or "/no").is_dir(),
                             clicked=lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(project.folder)))
        close = QPushButton(tr("Close"), autoDefault=False, clicked=self.close)
        bottom, layout = QHBoxLayout(), QVBoxLayout(self)
        for widget in (folder, None, self.save, close, self.save_apply):
            bottom.addWidget(widget) if widget else bottom.addStretch()
        layout.addWidget(self.note)
        layout.addWidget(self.tabs, 1)
        layout.addWidget(self.warning)
        layout.addWidget(self.clean, 0, Qt.AlignLeft)
        layout.addLayout(bottom)
        self.timer = QTimer(self, interval=EVERY)
        self.timer.timeout.connect(self._load)
        self.timer.start()
        self.tabs.currentChanged.connect(self._tab)
        if page == "files" and self.edits:
            self.tabs.setCurrentIndex(1)
        self._tab()
        self._edited()
        if self.edits:
            run_async(self._left, lambda gone: gone and not self._closed and self._tell(self.warning.text(), gone), lambda _: None)

    def _tab(self, *_):
        editing = self.tabs.currentWidget() is not self.log
        self.save.setVisible(editing)
        self.save_apply.setVisible(editing)
        self._load()

    # --- Registro ---------------------------------------------------------------------
    def _load(self, same=True):
        if self._loading or (same and (self.tabs.currentWidget() is not self.log or self.isMinimized())):
            return
        self._loading, service = True, self.service.currentData()

        def show(text):
            self._loading = False
            if self._closed:
                return
            if service != self.service.currentData():
                return self._load(False)
            self.log.show_text(text or tr("Nothing yet."), same)
        run_async(lambda: compose.logs(self.engine, self.project, service), show, lambda exc: show(explain(exc)))

    # --- Archivos ---------------------------------------------------------------------
    def texts(self) -> dict[Path, str]:
        return {path: edit.toPlainText() for path, edit in self.edits.items()}

    def changed(self) -> bool:
        return any(text != (self.before[path] or "") for path, text in self.texts().items())

    def _edited(self):
        self.save.setEnabled(self.changed())
        self.save_apply.setText(tr("Save and apply") if self.changed() else tr("Apply"))

    def _left(self) -> list[str]:
        now = compose.services(self.engine, self.project) if self.services else None
        return [] if now is None else sorted(self.services - now)

    def _tell(self, text, gone=()):
        self.gone = list(gone)
        if gone:
            text = "\n".join(filter(None, (text, tr("No longer in the file, but their containers are still there: {names}.", names=", ".join(gone)))))
        self.clean.setVisible(bool(gone))
        self.warning.setText(text)
        self.warning.setVisible(bool(text))

    def _clean(self):
        gone = self.gone
        self.services -= set(gone)
        self._tell("")
        self.leftovers.emit(gone)

    def _save(self, then_apply):
        texts, before = self.texts(), dict(self.before)
        # Un archivo que no existe y sigue vacío no se crea.
        texts = {p: t for p, t in texts.items() if t or before[p] is not None}
        self.setEnabled(False)

        def work():
            notes = compose.validate(self.engine, self.project, texts)
            compose.save(texts, before)
            return notes, self._left()

        def done(result):
            notes, gone = result
            self.setEnabled(True)
            self.before.update(texts)
            self._edited()
            self._tell(notes, gone)
            if then_apply:
                self.apply.emit(self.project)

        def failed(exc):
            self.setEnabled(True)
            self._tell(tr("It was not saved:") + "\n" + explain(exc))
        run_async(work, done, failed)

    def reject(self):  # también al cerrar la ventana
        if self.changed() and QMessageBox.question(self, self.windowTitle(), tr("Close without saving the changes?"),
                                                   defaultButton=QMessageBox.No) != QMessageBox.Yes:
            return
        self._closed = True
        self.timer.stop()
        super().reject()


class NewProjectDialog(QDialog):
    """Con una carpeta que ya tiene archivo, lo abre; si no, crea uno. Al aceptar, `project` es el que hay que levantar."""

    def __init__(self, parent, uri, engine, names=()):
        super().__init__(parent, windowTitle=tr("New Compose project"))
        self.resize(720, 560)
        self.uri, self.engine, self.names, self.project = uri, engine, set(names), None
        self._path: Path | None = None
        self.folder, self.name = QLineEdit(placeholderText=tr("Choose a folder with a Compose file, or an empty one")), QLineEdit()
        browse = QPushButton(tr("Browse…"), autoDefault=False, clicked=self._browse)
        row, form = QHBoxLayout(), QFormLayout()
        row.addWidget(self.folder, 1)
        row.addWidget(browse)
        holder = QWidget()
        holder.setLayout(row)
        row.setContentsMargins(0, 0, 0, 0)
        form.addRow(tr("Folder:"), holder)
        form.addRow(tr("Name:"), self.name)
        self.about, self.text, self.warning = QLabel(wordWrap=True, textFormat=Qt.PlainText, objectName="dim"), _editor(), warning_label()
        self.warning.hide()
        self.box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = self.box.button(QDialogButtonBox.Ok)
        self.ok.setText(tr("Create and start"))
        self.ok.setProperty("primary", True)
        self.box.button(QDialogButtonBox.Cancel).setText(tr("Cancel"))
        self.box.accepted.connect(self._create)
        self.box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("A Compose project describes in a file several containers that work together."), wordWrap=True,
                                objectName="dim"))
        layout.addLayout(form)
        layout.addWidget(self.about)
        layout.addWidget(self.text, 1)
        layout.addWidget(self.warning)
        layout.addWidget(self.box)
        self._touched = False
        self.name.textEdited.connect(lambda: setattr(self, "_touched", True))
        self.name.textChanged.connect(self._check)
        self.folder.textChanged.connect(self._look)
        self._look()

    def _browse(self):
        if path := QFileDialog.getExistingDirectory(self, tr("Folder:"), self.folder.text() or str(Path.home())):
            self.folder.setText(path)

    def _look(self, *_):
        folder = Path(self.folder.text().strip())
        found = compose.find_file(folder) if folder.is_absolute() else None
        if found != self._path or not self.text.toPlainText():
            try:
                self.text.setPlainText(compose.read(found) if found else compose.STARTER)
            except Exception as exc:
                self._tell(explain(exc))
        self._path = found
        self.about.setText(tr("It already has “{name}”. Whatever you change here is saved in it.", name=found.name) if found else
                           tr("“compose.yaml” will be created with this example: change it or paste yours."))
        if not self._touched:
            self.name.setText(compose.clean_name(folder.name))
        self._check()

    def _tell(self, text):
        self.warning.setText(text)
        self.warning.setVisible(bool(text))

    def _check(self, *_):
        name = self.name.text()
        bad = ""
        if name in self.names:
            bad = tr("“{name}” already exists. Use another name.", name=name)
        elif name and name != compose.clean_name(name):
            bad = tr("The name can only have lowercase letters, digits, hyphens and underscores, and starts with a letter or digit.")
        self._tell(bad)
        self.ok.setEnabled(bool(name) and not bad and Path(self.folder.text().strip()).is_absolute())

    def _create(self):
        folder, text = Path(self.folder.text().strip()), self.text.toPlainText()
        path = self._path or folder / compose.NAMES[0]
        project = Project(self.uri, self.name.text(), str(folder), (str(path),))
        self.setEnabled(False)

        def work():
            before = compose.read(path)
            if not self._path and before is not None:
                raise FileExistsError(str(path))
            folder.mkdir(parents=True, exist_ok=True)
            compose.validate(self.engine, project, {path: text})
            compose.save({path: text}, {path: before})

        def done(_):
            self.project = project
            self.accept()

        def failed(exc):
            self.setEnabled(True)
            self._tell(explain(exc))
        run_async(work, done, failed)
