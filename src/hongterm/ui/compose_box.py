"""Optional box for writing several lines before sending them."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QHBoxLayout, QPlainTextEdit, QPushButton, QWidget

_MAX_HISTORY = 100


class _Editor(QPlainTextEdit):
    submitted = Signal()
    history_step = Signal(int)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            match event.key():
                case Qt.Key.Key_Return | Qt.Key.Key_Enter:
                    self.submitted.emit()
                    return
                case Qt.Key.Key_Up:
                    self.history_step.emit(-1)
                    return
                case Qt.Key.Key_Down:
                    self.history_step.emit(1)
                    return
        super().keyPressEvent(event)


class ComposeBox(QWidget):
    submitted = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._history: list[str] = []
        self._position = 0  # len(history) = the text being written
        self._draft = ""
        self.editor = _Editor()
        self.editor.setPlaceholderText("Ctrl+Enter sends, Ctrl+Up / Ctrl+Down shows the history")
        self.editor.setMaximumHeight(self.editor.fontMetrics().height() * 4 + 12)
        self.editor.submitted.connect(self.submit)
        self.editor.history_step.connect(self._step)
        self.send_button = QPushButton("Send")
        self.send_button.clicked.connect(self.submit)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.addWidget(self.editor, 1)
        layout.addWidget(self.send_button)

    def submit(self) -> None:
        text = self.editor.toPlainText()
        if not text or not self.isEnabled():
            return
        if self._history[-1:] != [text]:
            self._history = [*self._history, text][-_MAX_HISTORY:]
        self._position, self._draft = len(self._history), ""
        self.editor.clear()
        self.submitted.emit(text)

    def _step(self, step: int) -> None:
        target = self._position + step
        if not 0 <= target <= len(self._history):
            return
        if self._position == len(self._history):
            self._draft = self.editor.toPlainText()
        self._position = target
        self.editor.setPlainText([*self._history, self._draft][target])
