"""Asks whether an SSH server's host key can be trusted."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from hongterm.ui.approval_bar import ARM_DELAY_MS
from hongterm.ui.controller import HostKeyRequest

_UNKNOWN = (
    "HongTerm has not connected to this server before. Compare the fingerprint with the one "
    "shown by the server's administrator or its own console before accepting it."
)
_CHANGED = (
    "WARNING: THE HOST KEY OF THIS SERVER HAS CHANGED.\n\n"
    "Someone may be intercepting the connection and could read your password. It can also mean "
    "that the system was reinstalled. Do not continue unless you know why the key changed."
)


class HostKeyDialog(QDialog):
    """Rejecting is the default. A changed key also needs an explicit confirmation.

    The dialog can appear while the user types in the terminal: no key accepts a server, and for
    a moment Enter does not reject it either.
    """

    def __init__(self, request: HostKeyRequest, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.request = request
        self.setWindowTitle("Host key changed" if request.changed else "Unknown host key")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.message = QLabel(_CHANGED if request.changed else _UNKNOWN)
        self.message.setWordWrap(True)
        self.message.setFocusPolicy(Qt.FocusPolicy.StrongFocus)  # a harmless initial focus
        self.confirm = QCheckBox("I have verified the new fingerprint")
        self.confirm.setVisible(request.changed)
        self.confirm.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.buttons = self._build_buttons()
        layout = QVBoxLayout(self)
        layout.addWidget(self.message)
        layout.addLayout(self._build_facts())
        layout.addWidget(self.confirm)
        layout.addWidget(self.buttons)
        if request.changed:
            self.message.setStyleSheet(
                "background: #b71c1c; color: white; font-weight: bold; padding: 10px;"
            )
            self.accept_button.setEnabled(False)
            self.confirm.toggled.connect(self.accept_button.setEnabled)
        self.message.setFocus()
        self._arm_timer = QTimer(self, singleShot=True, interval=ARM_DELAY_MS)
        self._arm_timer.start()
        self.finished.connect(
            lambda result: request.answer(result == QDialog.DialogCode.Accepted.value)
        )

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self._arm_timer.isActive():
            return
        super().keyPressEvent(event)

    def _build_facts(self) -> QFormLayout:
        form = QFormLayout()
        facts = {
            "Server:": f"{self.request.host}:{self.request.port}",
            "Key type:": self.request.key_type,
            "Fingerprint:": self.request.fingerprint,
        }
        for name, value in facts.items():
            label = QLabel(value)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            form.addRow(name, label)
        return form

    def _build_buttons(self) -> QDialogButtonBox:
        box = QDialogButtonBox()
        text = "Replace the saved key and connect" if self.request.changed else "Trust and connect"
        self.accept_button = box.addButton(text, QDialogButtonBox.ButtonRole.AcceptRole)
        self.reject_button = box.addButton("Reject", QDialogButtonBox.ButtonRole.RejectRole)
        self.accept_button.setAutoDefault(False)
        self.accept_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.reject_button.setDefault(True)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        return box
