"""Device bytes -> plain text, as a terminal would show it. No I/O."""

from __future__ import annotations

import codecs
import re

MAX_OUTPUT_CHARS = 20_000

# Stands for "erase to the end of the line" in cleaned text; a real ESC never survives cleaning.
ERASE = "\x1b"
_ESCAPE = re.compile(
    r"\x1b\[(?P<args>[0-?]*)[ -/]*(?P<final>[@-~])"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[PX^_][^\x1b]*\x1b\\"
    r"|\x1b[ -/]*[0-~]"
    r"|\x1b"
)
_UNFINISHED = re.compile(r"(?:\x1b(?:\[[0-?]*[ -/]*|\][^\x07\x1b]*\x1b?|[PX^_][^\x1b]*\x1b?|[ -/]*)|(?<!\r)\r+)\Z")
_MAX_UNFINISHED = 4096
_CONTROLS = {code: None for code in (*range(0x20), 0x7F) if chr(code) not in "\b\t\n\r\x1b"}


def _replace_escape(match: re.Match[str]) -> str:
    erases = match["final"] in ("K", "J") and match["args"] in ("", "0")
    return ERASE if erases else ""


class TextStream:
    """Turns RX bytes into text without escape sequences, whatever the chunk boundaries."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._pending = ""

    def feed(self, data: bytes) -> str:
        text = self._pending + self._decoder.decode(data)
        self._pending = ""
        unfinished = _UNFINISHED.search(text)
        if unfinished and len(unfinished[0]) <= _MAX_UNFINISHED:
            self._pending = unfinished[0]
            text = text[: unfinished.start()]
        text = _ESCAPE.sub(_replace_escape, text).translate(_CONTROLS)
        # The lookbehind keeps a long run of CRs from taking quadratic time.
        return re.sub(r"(?<!\r)\r+\n", "\n", text)

    @property
    def unfinished(self) -> bool:
        """The data so far ends inside a character or an escape sequence."""
        return bool(self._pending.strip("\r") or self._decoder.getstate()[0])


def clean(data: bytes) -> str:
    return TextStream().feed(data)


def render_line(line: str) -> str:
    """The line as a terminal shows it after carriage returns, backspaces and erasing."""
    if not any(char in line for char in "\r\b\x1b"):
        return line
    cells: list[str] = []
    column = 0
    for char in line:
        if char == "\r":
            column = 0
        elif char == "\b":
            column = max(0, column - 1)
        elif char == ERASE:
            del cells[column:]
        else:
            cells[column : column + 1] = [char]
            column += 1
    return "".join(cells)


def render(text: str) -> str:
    return "\n".join(render_line(line) for line in text.split("\n"))


class BoundedText:
    """Keeps the beginning and the end of a long text and says what is missing."""

    def __init__(self, limit: int = MAX_OUTPUT_CHARS) -> None:
        self._half = max(1, limit // 2)
        self._head = ""
        self._tail = ""
        self.omitted = 0

    def append(self, text: str) -> None:
        room = self._half - len(self._head)
        if room > 0:
            self._head += text[:room]
            text = text[room:]
        self._tail += text
        if len(self._tail) > 4 * self._half:
            self._trim()

    def _trim(self) -> None:
        excess = len(self._tail) - self._half
        if excess > 0:
            self._tail = self._tail[excess:]
            self.omitted += excess

    def value(self) -> str:
        self._trim()
        if not self.omitted:
            return self._head + self._tail
        return f"{self._head}\n[... {self.omitted} characters omitted ...]\n{self._tail}"
