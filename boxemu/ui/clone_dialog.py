"""Diálogo «Clonar»: nombre y tipo de copia."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QRadioButton

from ..i18n import tr


class CloneDialog(QDialog):
    def __init__(self, parent, name, problem=""):
        """problem: por qué no se puede hacer enlazado; vacío si se puede."""
        super().__init__(parent, windowTitle=tr("Clone machine"))
        self.setMinimumWidth(480)
        self.name = QLineEdit(tr("{name} clone", name=name))
        self.name.selectAll()
        self.full = QRadioButton(tr("Full copy"), checked=True)
        self.linked = QRadioButton(tr("Linked clone"), enabled=not problem)
        form = QFormLayout(self)
        form.addRow(tr("Name:"), self.name)
        for button, text in (
                (self.full, tr("Independent from the original. It takes as long and as much space as its disks.")),
                (self.linked, problem or tr("Ready at once, and it only takes up what changes. Both machines share the "
                                            "current disk, so keep it in its folder."))):
            form.addRow(button)
            note = QLabel(text, wordWrap=True, textFormat=Qt.PlainText, objectName="dim")
            note.setContentsMargins(24, 0, 0, 6)
            form.addRow(note)
        self.box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.box.button(QDialogButtonBox.Ok).setText(tr("Clone"))
        self.box.accepted.connect(self.accept)
        self.box.rejected.connect(self.reject)
        self.name.textChanged.connect(
            lambda text: self.box.button(QDialogButtonBox.Ok).setEnabled(bool(text.strip())))
        form.addRow(self.box)
