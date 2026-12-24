"""MCP server controls and the configuration an AI client needs."""

from __future__ import annotations

import json

from PySide6.QtCore import QMimeData, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QHideEvent, QShowEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from hongterm.storage.session_log import escape_text
from hongterm.ui.controller import Controller
from hongterm.ui.settings_dialog import spin_box

TOKEN_VARIABLE = "HONGTERM_MCP_TOKEN"
_STATUS_POLL_MS = 2000
# Keeps the token out of the Windows clipboard history and cloud clipboard.
_NO_HISTORY = 'application/x-qt-windows-mime;value="ExcludeClipboardContentFromMonitorProcessing"'
_HELP = (
    "Clients that start a command: use hongterm-mcp; it needs no token. Clients that use HTTP: "
    f"copy the token into the environment variable {TOKEN_VARIABLE} of the AI client. "
    "The configuration refers to the variable, so the token is not stored in a project file."
)


def client_configuration(url: str) -> str:
    """Entry for an MCP client that expands ${VARIABLE}, such as Claude Code's .mcp.json."""
    server = {
        "type": "http",
        "url": url,
        "headers": {"Authorization": f"Bearer ${{{TOKEN_VARIABLE}}}"},
    }
    return json.dumps({"mcpServers": {"hongterm": server}}, indent=2)


def copy_secret(value: str) -> None:
    data = QMimeData()
    data.setText(value)
    data.setData(_NO_HISTORY, b"\0")
    QGuiApplication.clipboard().setMimeData(data)


class McpPanel(QWidget):
    def __init__(self, controller: Controller, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._copied_token = ""
        self.enabled = QCheckBox("Enable the MCP server")
        self.enabled.setChecked(controller.settings.mcp_enabled)
        self.port = spin_box(1, 65535, controller.settings.mcp_port)
        self.apply_button = QPushButton("Apply")
        self.apply_button.clicked.connect(self._apply)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.clients = QLabel()
        self.clients.setWordWrap(True)
        self.config = QPlainTextEdit(readOnly=True)
        self.note = QLabel()
        self.note.setWordWrap(True)
        for label in (self.status, self.clients, self.note):
            label.setTextFormat(Qt.TextFormat.PlainText)  # client names are untrusted
        self._build_layout()
        self._timer = QTimer(self, interval=_STATUS_POLL_MS)
        self._timer.timeout.connect(self._show_status)
        controller.mcp_changed.connect(self.refresh)
        self.refresh()

    def _build_layout(self) -> None:
        port_row = QHBoxLayout()
        port_row.addWidget(self.port)
        port_row.addWidget(self.apply_button)
        form = QFormLayout()
        form.addRow("Port:", port_row)
        form.addRow("Status:", self.status)
        form.addRow("Recent clients:", self.clients)
        help_text = QLabel(_HELP)
        help_text.setWordWrap(True)
        buttons = QHBoxLayout()
        for text, action in (
            ("Copy token", self._copy_token),
            ("Rotate token...", self._ask_rotate),
            ("Copy configuration", self._copy_configuration),
        ):
            button = QPushButton(text)
            button.clicked.connect(action)
            buttons.addWidget(button)
        layout = QVBoxLayout(self)
        layout.addWidget(self.enabled)
        layout.addLayout(form)
        layout.addWidget(help_text)
        layout.addWidget(self.config)
        layout.addLayout(buttons)
        layout.addWidget(self.note)

    def showEvent(self, event: QShowEvent) -> None:
        self._show_status()
        self._timer.start()
        super().showEvent(event)

    def hideEvent(self, event: QHideEvent) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def refresh(self) -> None:
        self._show_status()
        self.config.setPlainText(client_configuration(self._controller.mcp_url))

    def _show_status(self) -> None:
        controller = self._controller
        if controller.mcp_error:
            self.status.setText(f"Error: {controller.mcp_error}")
        elif controller.mcp_running:
            self.status.setText(f"Running at {controller.mcp_url}")
        else:
            self.status.setText("Stopped")
        names = controller.mcp_clients()
        self.clients.setText(escape_text(", ".join(names)) if names else "None")

    def _apply(self) -> None:
        self.note.clear()
        self._controller.configure_mcp(enabled=self.enabled.isChecked(), port=self.port.value())

    def _copy_configuration(self) -> None:
        QGuiApplication.clipboard().setText(self.config.toPlainText())
        self.note.setText("Configuration copied.")

    def _copy_token(self) -> None:
        self._controller.fetch_token(self._token_ready)

    def _put_on_clipboard(self, token: str) -> None:
        copy_secret(token)
        self._copied_token = token

    def clear_copied_token(self) -> None:
        """Before the program ends. Qt would otherwise free our clipboard data too late."""
        clipboard = QGuiApplication.clipboard()
        if self._copied_token and clipboard.text() == self._copied_token:
            clipboard.clear()
        self._copied_token = ""

    def _token_ready(self, token: str) -> None:
        self._put_on_clipboard(token)
        self.note.setText(
            "Token copied. Treat it like a password. Closing HongTerm removes it from the clipboard."
        )

    def _ask_rotate(self) -> None:
        if any(box.isVisible() for box in self.findChildren(QMessageBox)):
            return
        box = QMessageBox(
            QMessageBox.Icon.Question,
            "Rotate token",
            "Create a new token? Every AI client stops working until it gets the new one.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            self,
        )
        box.finished.connect(
            lambda answer: answer == QMessageBox.StandardButton.Yes.value and self.rotate()
        )
        box.finished.connect(box.deleteLater)
        box.setWindowModality(Qt.WindowModality.NonModal)  # Stop AI must stay usable
        box.show()

    def rotate(self) -> None:
        self._controller.fetch_token(self._rotated, rotate=True)

    def _rotated(self, token: str) -> None:
        self._put_on_clipboard(token)
        self.note.setText("The new token is active and was copied.")
