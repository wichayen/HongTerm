"""Application settings."""

from __future__ import annotations

from collections.abc import Mapping

from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFontComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from hongterm.core.models import AiMode
from hongterm.storage.settings import Settings

AI_MODE_LABELS = {
    AiMode.READ_ONLY: "Read only",
    AiMode.ASK: "Ask before sending",
    AiMode.AUTO: "Automatic",
}


_RX_NEWLINES = {
    "Unchanged": "AS_IS",
    "LF starts a new line": "LF_TO_CRLF",
    "CR starts a new line": "CR_TO_CRLF",
}


def choices(options: Mapping[str, object], current: object = None) -> QComboBox:
    """A list of labels with values; `current` is the selected value."""
    box = QComboBox()
    for label, value in options.items():
        box.addItem(label, value)
    if (index := box.findData(current)) >= 0:
        box.setCurrentIndex(index)
    return box


def spin_box(low: int, high: int, value: int) -> QSpinBox:
    box = QSpinBox()
    box.setRange(low, high)
    box.setValue(value)
    return box


class SettingsDialog(QDialog):
    def __init__(self, settings: Settings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.font_family = QFontComboBox()
        self.font_family.setFontFilters(QFontComboBox.FontFilter.MonospacedFonts)
        self.font_family.setCurrentFont(QFont(settings.font_family))
        self.font_size = spin_box(6, 72, settings.font_size)
        self.scrollback = spin_box(0, 1_000_000, settings.scrollback)
        self.enter_sends = QComboBox()
        self.enter_sends.addItems(["CR", "LF", "CRLF"])
        self.enter_sends.setCurrentText(settings.enter_sends)
        self.backspace_sends = choices(
            {"DEL (0x7F)": "DEL", "BS (0x08)": "BS"}, settings.backspace_sends
        )
        self.rx_newline = choices(_RX_NEWLINES, settings.rx_newline)
        self.local_echo = QCheckBox("Show sent text (for devices that do not echo)")
        self.local_echo.setChecked(settings.local_echo)
        self.auto_reconnect = QCheckBox("Reopen a lost serial port when it is back")
        self.auto_reconnect.setChecked(settings.auto_reconnect)
        self.ai_mode = QComboBox()
        for mode, label in AI_MODE_LABELS.items():
            self.ai_mode.addItem(label, mode.value)
        self.ai_mode.setCurrentIndex(self.ai_mode.findData(settings.default_ai_mode))
        self.max_events = spin_box(100, 1_000_000, settings.max_events)
        self.log_dir = QLineEdit(settings.log_dir)
        self.log_dir.setPlaceholderText("Default folder")
        self.auto_log = QCheckBox("Log every new session")
        self.auto_log.setChecked(settings.auto_log)
        self.log_raw = QCheckBox("Also save the received bytes unchanged (.raw)")
        self.log_raw.setChecked(settings.log_raw)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(self._build_form())
        layout.addWidget(QLabel("* Used after HongTerm is restarted."))
        layout.addWidget(buttons)

    def _build_form(self) -> QFormLayout:
        browse = QPushButton("Browse...")
        browse.clicked.connect(self._browse)
        folder = QHBoxLayout()
        folder.addWidget(self.log_dir)
        folder.addWidget(browse)
        form = QFormLayout()
        form.addRow("Font:", self.font_family)
        form.addRow("Font size:", self.font_size)
        form.addRow("Scrollback lines:", self.scrollback)
        form.addRow("Enter sends:", self.enter_sends)
        form.addRow("Backspace sends:", self.backspace_sends)
        form.addRow("Received line ends:", self.rx_newline)
        form.addRow("", self.local_echo)
        form.addRow("", self.auto_reconnect)
        form.addRow("AI mode of new sessions: *", self.ai_mode)
        form.addRow("Events kept per session: *", self.max_events)
        form.addRow("Log folder:", folder)
        form.addRow("", self.auto_log)
        form.addRow("", self.log_raw)
        return form

    def values(self) -> dict[str, object]:
        """Changed fields of `Settings`, by name."""
        return {
            "font_family": self.font_family.currentFont().family(),
            "font_size": self.font_size.value(),
            "scrollback": self.scrollback.value(),
            "enter_sends": self.enter_sends.currentText(),
            "backspace_sends": self.backspace_sends.currentData(),
            "rx_newline": self.rx_newline.currentData(),
            "local_echo": self.local_echo.isChecked(),
            "auto_reconnect": self.auto_reconnect.isChecked(),
            "default_ai_mode": self.ai_mode.currentData(),
            "max_events": self.max_events.value(),
            "log_dir": self.log_dir.text().strip(),
            "auto_log": self.auto_log.isChecked(),
            "log_raw": self.log_raw.isChecked(),
        }

    def _browse(self) -> None:
        if folder := QFileDialog.getExistingDirectory(self, "Log folder", self.log_dir.text()):
            self.log_dir.setText(folder)
