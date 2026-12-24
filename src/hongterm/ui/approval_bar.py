"""Asks the user to allow an AI action, without taking the keyboard from the terminal."""

from __future__ import annotations

import re

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from hongterm.core.manager import ApprovalRequest
from hongterm.storage.session_log import escape_text

ARM_DELAY_MS = 400
_MAX_SUMMARY = 200
_LONG_WORD = re.compile(r"(\S{30})")
_STYLE = """
ApprovalBar { background: #fff4ce; border: 1px solid #d8a800; }
ApprovalBar QLabel { color: #202020; }
ApprovalBar QPlainTextEdit { background: #ffffff; color: #202020; }
"""


class ApprovalBar(QFrame):
    """Shows one request at a time. Only a mouse click answers it.

    The buttons never take focus and have no shortcut, so typing meant for the terminal cannot
    approve anything. They are disabled briefly when the request changes, so a click aimed at
    the previous request does not answer the next one. Allow also needs the end of the text to be
    in view, so nothing can hide below the visible part.
    """

    answered = Signal(str, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._queue: list[ApprovalRequest] = []
        self._shown_id = ""
        self.title = self._label(bold=True)
        self.counter = self._label()
        self.detail = QPlainTextEdit(readOnly=True)
        self.detail.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.detail.setMaximumHeight(self.detail.fontMetrics().height() * 4 + 12)
        self.detail.verticalScrollBar().valueChanged.connect(self._update_buttons)
        self.detail.verticalScrollBar().rangeChanged.connect(self._update_buttons)
        self.length = self._label()
        self._armed = False
        self.allow_button = self._button("Allow", True)
        self.deny_button = self._button("Deny", False)
        self._arm_timer = QTimer(self, singleShot=True, interval=ARM_DELAY_MS)
        self._arm_timer.timeout.connect(lambda: self._set_armed(True))
        self._build_layout()
        self.setStyleSheet(_STYLE)
        self.hide()

    def _label(self, *, bold: bool = False) -> QLabel:
        label = QLabel()
        label.setTextFormat(Qt.TextFormat.PlainText)  # the text comes from the AI client
        label.setWordWrap(bold)
        font = label.font()
        font.setBold(bold)
        label.setFont(font)
        return label

    def _button(self, text: str, allow: bool) -> QPushButton:
        button = QPushButton(text)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setAutoDefault(False)
        button.clicked.connect(lambda: self._answer(allow))
        return button

    def _build_layout(self) -> None:
        text = QVBoxLayout()
        text.addWidget(self.title)
        text.addWidget(self.detail)
        text.addWidget(self.length)
        buttons = QVBoxLayout()
        for widget in (self.counter, self.allow_button, self.deny_button):
            buttons.addWidget(widget)
        buttons.addStretch()
        layout = QHBoxLayout(self)
        layout.addLayout(text, 1)
        layout.addLayout(buttons)

    @property
    def current(self) -> ApprovalRequest | None:
        return self._queue[0] if self._queue else None

    def add(self, request: ApprovalRequest) -> None:
        self._queue.append(request)
        self._refresh()

    def remove(self, request_id: str) -> None:
        """The request was answered, cancelled or timed out."""
        self._queue = [request for request in self._queue if request.id != request_id]
        self._refresh()

    def _answer(self, allow: bool) -> None:
        if request := self.current:
            self.remove(request.id)
            self.answered.emit(request.id, allow)

    def _refresh(self) -> None:
        request = self.current
        self.setVisible(request is not None)
        self.counter.setText(f"1 of {len(self._queue)}" if len(self._queue) > 1 else "")
        if request is None:
            self._shown_id = ""
            return
        if request.id == self._shown_id:
            return
        self._shown_id = request.id
        where = f" in {request.session_name} ({request.session_id})" if request.session_id else ""
        summary = request.summary
        if len(summary) > _MAX_SUMMARY:
            summary = summary[:_MAX_SUMMARY] + "..."
        title = escape_text(f"AI asks for permission{where}: {summary}")
        # Zero-width spaces let a long word wrap instead of widening the window.
        self.title.setText(_LONG_WORD.sub("\\1\u200b", title))
        self._set_armed(False)
        self.detail.setPlainText(escape_text(request.detail))
        self._update_buttons()
        self._arm_timer.start()

    def _set_armed(self, armed: bool) -> None:
        self._armed = armed
        self._update_buttons()

    def _update_buttons(self) -> None:
        bar = self.detail.verticalScrollBar()
        end_visible = bar.value() >= bar.maximum()
        length = f"{len(self.detail.toPlainText())} characters"
        self.length.setText(length if end_visible else f"{length}. Scroll to the end to allow this")
        self.allow_button.setEnabled(self._armed and end_visible)
        self.deny_button.setEnabled(self._armed)
