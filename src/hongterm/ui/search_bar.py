"""Find in the terminal's scrollback."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QWidget


class SearchBar(QWidget):
    find = Signal(str, bool)  # text, backwards
    closed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.text = QLineEdit()
        self.text.setPlaceholderText("Find")
        self.result = QLabel()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.addWidget(self.text, 1)
        for label, action in (
            ("Previous", lambda: self._search(backwards=True)),
            ("Next", lambda: self._search(backwards=False)),
            ("Close", self.close_bar),
        ):
            button = QPushButton(label)
            button.clicked.connect(action)
            layout.addWidget(button)
        layout.addWidget(self.result)
        self.hide()

    def open_bar(self) -> None:
        self.show()
        self.text.setFocus()
        self.text.selectAll()

    def close_bar(self) -> None:
        self.hide()
        self.result.clear()
        self.closed.emit()

    def show_result(self, found: bool) -> None:
        self.result.setText("" if found else "Not found")

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.close_bar()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            # Backwards by default: the interesting text is above the prompt.
            forward = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            self._search(backwards=not forward)
        else:
            super().keyPressEvent(event)

    def _search(self, *, backwards: bool) -> None:
        self.find.emit(self.text.text(), backwards)
