"""Sesiones en registros de imágenes privados."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget, QPushButton, QVBoxLayout

from .. import registries
from ..backend import explain
from ..i18n import tr
from .tasks import run_async

COMMON = (registries.HUB, "ghcr.io", "registry.gitlab.com", "quay.io")


class RegistryDialog(QDialog):
    def __init__(self, parent, host):
        super().__init__(parent, windowTitle=tr("Private registries"))
        self.resize(480, 420)
        self.host = host
        about = QLabel(tr("With your session started, BoxEmu can download and upload your private images. For Docker Hub, GitHub and GitLab, use an "
                          "access token instead of your password."), wordWrap=True, objectName="dim")
        self.list = QListWidget()
        self.out = QPushButton(tr("Sign out"), enabled=False, autoDefault=False, clicked=self._logout)
        self.server, self.user, self.secret = QComboBox(editable=True), QLineEdit(), QLineEdit(echoMode=QLineEdit.Password)
        self.server.addItems(COMMON)
        form = QFormLayout()
        for label, widget in ((tr("Server:"), self.server), (tr("User:"), self.user), (tr("Password or token:"), self.secret)):
            form.addRow(label, widget)
        self.status = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.enter = QPushButton(tr("Sign in"), clicked=self._login)
        self.enter.setProperty("primary", True)
        row, layout = QHBoxLayout(), QVBoxLayout(self)
        row.addStretch()
        row.addWidget(QPushButton(tr("Close"), autoDefault=False, clicked=self.reject))
        row.addWidget(self.enter)
        layout.addWidget(about)
        layout.addWidget(QLabel(tr("Signed in to:")))
        layout.addWidget(self.list, 1)
        layout.addWidget(self.out, 0, Qt.AlignLeft)
        layout.addLayout(form)
        if registries.keeps_plain_text(host.scheme):
            layout.addWidget(QLabel(tr("On this computer Docker saves it unencrypted in {path}, which only your user can read.",
                                       path=str(registries.config_path(host.scheme))), wordWrap=True, objectName="dim"))
        layout.addWidget(self.status)
        layout.addLayout(row)
        self.list.itemSelectionChanged.connect(lambda: self.out.setEnabled(bool(self.list.selectedItems())))
        self._reload()

    def _reload(self):
        run_async(lambda: registries.signed_in(self.host.scheme), lambda found: (self.list.clear(), self.list.addItems(found)))

    def _work(self, text, work, on_done):
        self.setEnabled(False)
        self.status.setText(text)

        def finish(message, then=lambda: None):
            self.setEnabled(True)
            self.status.setText(message)
            then()
            self._reload()
        run_async(work, lambda _: finish("", on_done), lambda exc: finish(explain(exc)))

    def _login(self):
        server, user, secret = self.server.currentText().strip(), self.user.text().strip(), self.secret.text()
        self._work(tr("Signing in…"), lambda: registries.login(self.host.cli(), server, user, secret), self.secret.clear)

    def _logout(self):
        server = self.list.selectedItems()[0].text()
        self._work(tr("Signing out…"), lambda: registries.logout(self.host.cli(), server), lambda: None)
