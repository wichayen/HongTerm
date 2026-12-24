"""Finds the device's echo of recently sent input inside the received bytes.

The tracker is conservative. Input is compared only where an echo can plausibly be: right after
it was sent, at the start of a line, or after a shell prompt. Once a line turns out to be device
output, the rest of that line is ignored. A short match that runs straight into other text
("l" against "link up") is taken back.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterable
from enum import Enum, auto
from typing import NamedTuple

from .models import EchoSpan, Source

_ESC, _BEL, _BS, _LF, _CR, _CAN, _SUB, _DEL = 0x1B, 0x07, 0x08, 0x0A, 0x0D, 0x18, 0x1A, 0x7F
_SPACE = 0x20

_EXPIRY_S = 2.0
_MAX_PENDING = 65536
_MAX_STRING_ESCAPE = 4096
# A match this long is trusted even when it is cut off by unrelated text.
_TRUSTED_RUN = 4
_PROMPT_ENDS = b"#$>%"

_ESCAPE_RE = re.compile(
    rb"\x1b(?:"
    rb"\[[0-?]*[ -/]*[@-~]?"  # CSI
    rb"|[\]PX^_][^\x07\x18\x1a\x1b\n]*(?:\x07|\x1b\\)?"  # OSC, DCS, SOS, PM, APC
    rb"|O[@-~]?"  # SS3, sent by application-mode cursor keys
    rb"|[ -/]*[0-~]?"
    rb")"
)


def strip_escapes(data: bytes) -> bytes:
    return _ESCAPE_RE.sub(b"", data)


class _EscapeState(Enum):
    TEXT = auto()
    START = auto()
    CSI = auto()
    STRING = auto()


class _EscapeParser:
    """Tells which received bytes belong to escape sequences, across chunk boundaries."""

    def __init__(self) -> None:
        self._state = _EscapeState.TEXT
        self._length = 0

    @property
    def active(self) -> bool:
        return self._state is not _EscapeState.TEXT

    def feed(self, byte: int) -> bool:
        match self._state:
            case _EscapeState.TEXT:
                if byte != _ESC:
                    return False
                self._state = _EscapeState.START
                return True
            case _EscapeState.START:
                return self._feed_start(byte)
            case _EscapeState.CSI:
                if 0x20 <= byte <= 0x3F:
                    return True
                self._state = _EscapeState.TEXT
                return True if 0x40 <= byte <= 0x7E else self.feed(byte)
            case _EscapeState.STRING:
                return self._feed_string(byte)

    def _feed_start(self, byte: int) -> bool:
        if byte == _ESC or 0x20 <= byte <= 0x2F:
            return True
        if byte == ord("["):
            self._state = _EscapeState.CSI
        elif byte in b"]PX^_":
            self._state = _EscapeState.STRING
            self._length = 0
        else:
            self._state = _EscapeState.TEXT
            return 0x30 <= byte <= 0x7E
        return True

    def _feed_string(self, byte: int) -> bool:
        self._length += 1
        if byte == _ESC:  # ST is ESC \, which START consumes as a two-byte sequence
            self._state = _EscapeState.START
            return True
        if byte in (_BEL, _CAN, _SUB):
            self._state = _EscapeState.TEXT
            return True
        # Line noise can look like an unterminated string; do not swallow output forever.
        if byte == _LF or self._length > _MAX_STRING_ESCAPE:
            self._state = _EscapeState.TEXT
            return False
        return True

    def skim(self, data: bytes) -> None:
        """Advance over data nobody needs to inspect byte by byte."""
        index = 0
        while self.active and index < len(data):
            self.feed(data[index])
            index += 1
        last = data.rfind(b"\x1b", index)
        if last >= 0:
            for byte in data[last:]:
                self.feed(byte)


class _Sent(NamedTuple):
    byte: int  # printable, _CR for any Enter, _BS for any backspace
    source: Source
    at: float


class _Mark(NamedTuple):
    index: int
    source: Source


class EchoTracker:
    def __init__(self) -> None:
        self._escape = _EscapeParser()
        self.clear()

    def clear(self) -> None:
        """Forget pending input. The escape parser follows the RX stream, so it is kept."""
        self._pending: deque[_Sent] = deque()
        self._last_match = float("-inf")
        self._lf_source: Source | None = None  # Enter matched a CR; an LF may complete it
        self._previous = 0
        self._begin_chunk()
        self._align()

    def _begin_chunk(self) -> None:
        self._accepted: list[_Mark] = []
        self._run: list[_Mark] = []  # matches in this chunk that may still be taken back
        self._taken: list[_Sent] = []

    def _align(self) -> None:
        """The next printable byte may be an echo."""
        self._aligned = True
        self._run_chars = 0
        self._maybe_wrap = False  # an unexpected space, fine if CR or BS follows
        self._matched_space = False
        self._skip_space = False  # the next space only erases or repeats a character

    def sent(self, data: bytes, source: Source, now: float) -> None:
        self._expire(now)
        if not self._pending:
            self._align()
        text = strip_escapes(data).replace(b"\r\n", b"\r").replace(b"\n", b"\r")
        for byte in text[: max(_MAX_PENDING - len(self._pending), 0)]:
            byte = _BS if byte == _DEL else byte
            # Other control characters have no predictable echo.
            if byte >= _SPACE or byte in (_CR, _BS):
                self._pending.append(_Sent(byte, source, now))

    def received(self, data: bytes, now: float) -> tuple[EchoSpan, ...]:
        self._expire(now)
        self._begin_chunk()
        for index, byte in enumerate(data):
            if not self._pending and self._lf_source is None:
                self._escape.skim(data[index:])
                break
            if self._escape.feed(byte):
                self._skip_space = False
            else:
                self._step(data, index, now)
        self._accept_run()
        return _to_spans(data, self._accepted)

    def _expire(self, now: float) -> None:
        # Progress keeps a long command alive while a slow link is still echoing it.
        while self._pending and now - max(self._pending[0].at, self._last_match) > _EXPIRY_S:
            self._pending.popleft()

    def _step(self, data: bytes, index: int, now: float) -> None:
        byte = data[index]
        lf_source, self._lf_source = self._lf_source, None
        if byte == _LF and lf_source is not None:
            self._accepted.append(_Mark(index, lf_source))
        elif byte == _LF:
            self._on_line_feed(data, index, now)
        elif byte == _CR:
            self._on_carriage_return(data, index, now)
        elif byte == _BS:
            self._on_backspace()
        elif byte >= _SPACE and byte != _DEL:
            self._on_printable(data, index, now)

    def _head_is(self, byte: int) -> bool:
        return self._aligned and bool(self._pending) and self._pending[0].byte == byte

    def _on_line_feed(self, data: bytes, index: int, now: float) -> None:
        if self._head_is(_CR):
            self._match(data, index, now)
        else:
            self._end_run(_LF)
        self._align()

    def _on_carriage_return(self, data: bytes, index: int, now: float) -> None:
        if self._maybe_wrap:
            self._maybe_wrap = False
        elif self._head_is(_CR):
            source = self._pending[0].source
            self._match(data, index, now)
            self._lf_source = source
        elif self._matched_space:
            self._skip_space = True

    def _on_backspace(self) -> None:
        self._maybe_wrap = False
        if self._head_is(_BS):
            self._taken.append(self._pending.popleft())
            self._skip_space = True
        elif self._matched_space:
            self._skip_space = True

    def _on_printable(self, data: bytes, index: int, now: float) -> None:
        byte = data[index]
        previous, self._previous = self._previous, byte
        if self._maybe_wrap:
            self._leave_echo(_SPACE)
        if not self._aligned:
            if byte == _SPACE and previous in _PROMPT_ENDS:
                self._align()
            return
        skip_space, self._skip_space = self._skip_space, False
        if skip_space and byte == _SPACE:
            return
        if self._next_printable() == byte:
            while self._pending[0].byte == _BS:  # backspace on an empty line echoes nothing
                self._taken.append(self._pending.popleft())
            self._match(data, index, now)
        elif byte == _SPACE:
            self._maybe_wrap = True
        else:
            self._leave_echo(byte)

    def _next_printable(self) -> int | None:
        return next((item.byte for item in self._pending if item.byte != _BS), None)

    def _match(self, data: bytes, index: int, now: float) -> None:
        item = self._pending.popleft()
        self._taken.append(item)
        self._run.append(_Mark(index, item.source))
        self._last_match = now
        self._matched_space = item.byte == _SPACE
        if not _is_continuation(item.byte):
            self._run_chars += 1
        if item.byte == _CR:
            self._accept_run()
            self._align()
        elif not self._pending:
            self._check_what_follows(data[index + 1 : index + 3])

    def _check_what_follows(self, rest: bytes) -> None:
        """All input is matched: text glued to a short match means it was device output."""
        if rest and rest not in (b" \r", b" \b"):
            self._end_run(rest[0])

    def _leave_echo(self, byte: int) -> None:
        self._end_run(byte)
        self._aligned = False
        self._maybe_wrap = False
        self._matched_space = False

    def _end_run(self, next_byte: int) -> None:
        # Kernel messages start with "[" or a new line and may cut an echo anywhere.
        interrupted = next_byte < _SPACE or next_byte == ord("[")
        if interrupted or self._run_chars >= _TRUSTED_RUN:
            self._accept_run()
        elif self._run or self._taken:
            self._pending.extendleft(reversed(self._taken))
            self._run.clear()
            self._taken.clear()
            self._aligned = False
        self._run_chars = 0

    def _accept_run(self) -> None:
        self._accepted.extend(self._run)
        self._run.clear()
        self._taken.clear()


def _is_continuation(byte: int) -> bool:
    return 0x80 <= byte <= 0xBF


def _char_length(lead: int) -> int:
    if lead >= 0xF0:
        return 4
    if lead >= 0xE0:
        return 3
    return 2 if lead >= 0xC0 else 1


def _to_spans(data: bytes, marks: Iterable[_Mark]) -> tuple[EchoSpan, ...]:
    ranges: list[tuple[int, int, Source]] = []
    for index, source in marks:
        if ranges and ranges[-1][1] == index and ranges[-1][2] == source:
            ranges[-1] = (ranges[-1][0], index + 1, source)
        else:
            ranges.append((index, index + 1, source))
    spans = (_whole_characters(data, *item) for item in ranges)
    return tuple(span for span in spans if span.start < span.end)


def _whole_characters(data: bytes, start: int, end: int, source: Source) -> EchoSpan:
    """Shrink the range so colour codes are never inserted inside a UTF-8 character."""
    while start < end and _is_continuation(data[start]):
        start += 1
    lead = end - 1
    while lead > start and _is_continuation(data[lead]):
        lead -= 1
    if start < end and lead + _char_length(data[lead]) > end:
        end = lead
    return EchoSpan(start, end, source)
