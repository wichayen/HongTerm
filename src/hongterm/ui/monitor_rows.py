"""Groups single key presses and received fragments into readable monitor rows. Pure, no Qt."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime

from hongterm.core.models import Direction, Event, Source
from hongterm.storage.session_log import escape_text

MAX_ROW_BYTES = 1024
IDLE_SECONDS = 0.1  # a longer pause ends a message
KEY_IDLE_SECONDS = 1.0  # keys come more slowly; one row per key would be useless
_TX_LINE = re.compile(rb"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
_RX_LINE = re.compile(rb"[^\n]*\n|[^\n]+")


@dataclass(slots=True, eq=False)
class Row:
    number: int  # position in the whole history; rows are never reordered
    timestamp: float
    source: Source
    direction: Direction
    data: bytearray = field(default_factory=bytearray)
    message: str = ""
    error: bool = False

    def text(self) -> str:
        if self.message:
            return escape_text(self.message)
        return escape_text(self.data.decode("utf-8", errors="backslashreplace"))

    def hex(self) -> str:
        return self.data.hex(" ").upper() if self.data else self.text()

    def time_text(self) -> str:
        return datetime.fromtimestamp(self.timestamp).strftime("%H:%M:%S.%f")[:-3]

    def export_line(self, *, as_hex: bool) -> str:
        stamp = datetime.fromtimestamp(self.timestamp).isoformat(" ", "milliseconds")
        content = self.hex() if as_hex else self.text()
        return f"{stamp} | {self.source:<6} | {self.direction:<5} | {content}"


class RowBuilder:
    """Appends events to unfinished rows, or starts new ones.

    A row ends with its line. Typing and its echo alternate key by key, so one TX and one RX row
    stay open side by side; input from another source ends the TX row to keep the order readable.
    A pause ends a row as well, because many protocols do not use lines.
    """

    def __init__(self) -> None:
        self._next = 0
        self._open: dict[Direction, Row] = {}
        self._last_time: dict[Direction, float] = {}
        self._answered = False  # the device sent something other than echo since the last TX

    def feed(self, event: Event) -> Iterator[Row]:
        """Yield every row that was created or extended."""
        if event.direction is Direction.EVENT or event.message:
            self._close_for(event)
            row = self._new_row(event)
            row.message, row.error = event.message, event.error
            yield row
            return
        self._close_idle(event)
        pattern = _TX_LINE if event.direction is Direction.TX else _RX_LINE
        for match in pattern.finditer(event.data):
            yield from self._add(event, match[0])

    def dropped(self, count: int, timestamp: float) -> Row:
        self._open.clear()
        row = self._row(timestamp, Source.SYSTEM, Direction.EVENT)
        row.message, row.error = f"{count} events lost (buffer full)", True
        return row

    def _close_for(self, event: Event) -> None:
        if event.direction is Direction.EVENT:
            self._open.clear()
        else:
            self._open.pop(event.direction, None)

    def _close_idle(self, event: Event) -> None:
        idle = event.timestamp - self._last_time.get(event.direction, event.timestamp)
        self._last_time[event.direction] = event.timestamp
        if event.direction is Direction.TX:
            limit = IDLE_SECONDS if self._answered else KEY_IDLE_SECONDS
            self._answered = False
        elif event.spans:
            return  # echo: it belongs together like the keys that caused it
        else:
            limit = IDLE_SECONDS
            self._answered = True
        if idle > limit:
            self._open.pop(event.direction, None)

    def _add(self, event: Event, piece: bytes) -> Iterator[Row]:
        while piece:
            row = self._open.get(event.direction)
            if row is None or row.source is not event.source:
                row = self._open[event.direction] = self._new_row(event)
            room = MAX_ROW_BYTES - len(row.data)
            row.data += piece[:room]
            piece = piece[room:]
            if len(row.data) >= MAX_ROW_BYTES or _is_finished(row):
                del self._open[event.direction]
            yield row

    def _new_row(self, event: Event) -> Row:
        return self._row(event.timestamp, event.source, event.direction)

    def _row(self, timestamp: float, source: Source, direction: Direction) -> Row:
        row = Row(self._next, timestamp, source, direction)
        self._next += 1
        return row


def _is_finished(row: Row) -> bool:
    return row.data.endswith((b"\r", b"\n") if row.direction is Direction.TX else b"\n")
