"""Turns session events into the bytes shown by the terminal emulator. Pure, no Qt."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterator
from enum import Enum, auto
from functools import partial

from hongterm.core.echo import strip_escapes
from hongterm.core.models import Direction, Event, Source
from hongterm.storage.session_log import escape_text

_DEFAULT_FG = b"39"
_ECHO_FG = {Source.HUMAN: b"92", Source.AI: b"94"}
_NOTICE_FG = b"90"
_ERROR_FG = b"91"

_ESC, _BEL, _CR = 0x1B, 0x07, 0x0D
_CANCEL = (0x18, 0x1A)  # CAN, SUB: abort any sequence
_PLAIN_RUN = re.compile(rb"[^\x18\x1a\x1b\x80-\xff]+")
_MAX_SEQUENCE = 256  # longer CSI sequences are passed through but not interpreted
_MAX_HELD = 100  # messages and local echo waiting for a safe position
_ALTERNATE_SCREEN = (b"1049", b"1047", b"47")
_MOUSE_MODES = b"\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l"  # a soft reset leaves them on
_LINE_BREAK = re.compile(rb"\r\n|\r|\n")
_NOT_ECHOED = re.compile(r"[\x00-\x07\x0b\x0c\x0e-\x1f\x80-\x9f]")


class _State(Enum):
    GROUND = auto()
    ESCAPE = auto()  # after ESC, including intermediate bytes
    CSI = auto()
    OSC = auto()  # ends with BEL or ST
    STRING = auto()  # DCS, SOS, PM, APC; end with ST only


# The same introducers exist as ESC + letter and as one C1 character (U+0080..U+009F).
_INTRODUCERS = {
    ord("["): _State.CSI,
    ord("]"): _State.OSC,
    ord("P"): _State.STRING,
    ord("X"): _State.STRING,
    ord("^"): _State.STRING,
    ord("_"): _State.STRING,
}


def _utf8_following(byte: int) -> int:
    """How many continuation bytes a UTF-8 lead byte announces."""
    if 0xC2 <= byte <= 0xDF:
        return 1
    if 0xE0 <= byte <= 0xEF:
        return 2
    if 0xF0 <= byte <= 0xF4:
        return 3
    return 0


def sgr_foreground(params: bytes, current: bytes) -> bytes:
    """Foreground selected by `CSI params m`, as SGR parameters; `current` when unchanged."""
    fields = params.split(b";")
    index = 0
    while index < len(fields):
        field = fields[index]
        code = field.split(b":")[0]
        if code in (b"", b"0", b"00", b"39"):
            current = _DEFAULT_FG
        elif code == b"38" and b":" in field:
            current = field
        elif code in (b"38", b"48", b"58") and b":" not in field:
            length = {b"5": 3, b"2": 5}.get(b"".join(fields[index + 1 : index + 2]), 0)
            colour = fields[index : index + length]
            if not length or len(colour) < length:
                break  # malformed: the terminal ignores the rest as well
            if code == b"38":
                current = b";".join(colour)
            index += length - 1
        elif code.isdigit() and (30 <= int(code) <= 37 or 90 <= int(code) <= 97):
            current = code
        index += 1
    return current


def _is_zero_width(char: str) -> bool:
    """Whether xterm.js adds `char` to the cell before it. It cannot after an escape sequence."""
    return unicodedata.category(char) in ("Mn", "Me", "Cf") or "\u1160" <= char <= "\u11ff"


class TerminalRenderer:
    """Adds colour around echoed input without disturbing the device's own output.

    It follows the byte stream just closely enough to know where inserting a colour change is
    safe (never inside an escape sequence, a UTF-8 character or a base character with its
    combining marks, all of which may be split across events) and which foreground colour the
    device has selected. The echo colour therefore stays active until something else follows.
    """

    def __init__(self) -> None:
        self.newline = "AS_IS"  # AS_IS | LF_TO_CRLF | CR_TO_CRLF
        self.local_echo = False
        self._foreground = _DEFAULT_FG
        self._saved_foreground = _DEFAULT_FG
        self._shown: Source | None = None  # whose echo colour is active in the terminal
        self._held: list[Callable[[], bytes]] = []
        self._line_start = True
        self._after_cr = False
        self._alternate = b""  # the mode that selected the alternate screen
        self._reset_parser()

    def _reset_parser(self) -> None:
        self._state = _State.GROUND
        self._sequence = bytearray()
        self._character = bytearray()  # an unfinished character, not yet passed on
        self._character_source: Source | None = None
        self._utf8_left = 0  # inside strings only
        self._maybe_c1 = False

    @property
    def safe(self) -> bool:
        """Whether something can be inserted at the current position."""
        return self._state is _State.GROUND and not self._character

    def render(self, event: Event) -> bytes:
        if event.direction is Direction.RX:
            return self._render_rx(event)
        if event.direction is Direction.EVENT:
            return self.notice(event.message, error=event.error)
        if self.local_echo and event.data and event.source in _ECHO_FG:
            return self._insert(partial(self._local_echo, event.data, event.source))
        return b""

    def notice(self, text: str, *, error: bool = False) -> bytes:
        """A message on its own line. Held back while the device is inside a sequence."""
        colour = _ERROR_FG if error else _NOTICE_FG
        line = b"\x1b[%bm[%b]" % (colour, escape_text(text).encode("utf-8", "replace"))
        return self._insert(partial(self._own_line, line))

    def abort_sequence(self) -> bytes:
        """Give up on an unfinished sequence (link closed, data lost) and show held messages."""
        if self.safe:
            return b""
        cancel = b"" if self._state is _State.GROUND else b"\x18"
        self._reset_parser()
        return cancel + self._release_held()

    def reset(self) -> bytes:
        """Leave every mode a dead program may have left behind; the scrollback stays."""
        out = self.abort_sequence()
        if self._alternate:
            out += b"\x1b[?%bl" % self._alternate
            self._alternate = b""
            self._line_start = False  # unknown
        self._foreground = self._saved_foreground = _DEFAULT_FG
        self._shown = None
        return out + b"\x1b[!p" + _MOUSE_MODES

    def _insert(self, show: Callable[[], bytes]) -> bytes:
        if self.safe:
            return show()
        self._held = [*self._held, show][-_MAX_HELD:]
        return b""

    def _release_held(self) -> bytes:
        held, self._held = self._held, []
        return b"".join(show() for show in held)

    def _own_line(self, line: bytes) -> bytes:
        start = b"" if self._line_start else b"\r\n"
        self._line_start = True
        self._shown = None  # the line ends by restoring the device colour
        return b"%b%b\x1b[%bm\r\n" % (start, line, self._foreground)

    def _local_echo(self, data: bytes, source: Source) -> bytes:
        """Sent data as text: cursor keys and other control input have nothing to show."""
        text = _NOT_ECHOED.sub("", strip_escapes(data).decode("utf-8", "replace"))
        if not text:
            return b""
        colour = b"" if _is_zero_width(text[0]) else self._select(source)
        shown = _LINE_BREAK.sub(b"\r\n", text.encode())
        self._note_column(shown)
        return colour + shown.replace(b"\x7f", b"\b").replace(b"\b", b"\b \b")

    def _render_rx(self, event: Event) -> bytes:
        out = bytearray()
        for start, end, source in _segments(event):
            self._render_segment(event.data[start:end], source, out)
        if self.safe:
            out += self._release_held()
        return bytes(out)

    def _render_segment(self, data: bytes, source: Source | None, out: bytearray) -> None:
        position = 0
        while position < len(data):
            byte = data[position]
            if self._character:
                if byte & 0xC0 == 0x80:
                    self._collect(byte, out)
                    position += 1
                    continue
                self._finish_character(out)  # truncated
            if self._state is _State.GROUND:
                if run := _PLAIN_RUN.match(data, position):
                    out += self._release_held() + self._select(source)
                    shown = self._convert_newlines(run[0])
                    out += shown
                    self._note_column(shown)
                    position = run.end()
                    continue
                if byte < 0x80:
                    # Our colour is never active when a sequence starts: it could save it.
                    out += self._release_held() + self._select(None)
            if byte >= 0x80 and self._state in (_State.GROUND, _State.ESCAPE, _State.CSI):
                self._state = _State.GROUND  # the terminal drops an unfinished sequence
                self._character_source = source
                self._collect(byte, out)
            else:
                out.append(byte)
                self._advance(byte)
            position += 1

    def _collect(self, byte: int, out: bytearray) -> None:
        self._character.append(byte)
        if len(self._character) > _utf8_following(self._character[0]):
            self._finish_character(out)

    def _finish_character(self, out: bytearray) -> None:
        data, self._character = bytes(self._character), bytearray()
        char = data.decode("utf-8", "replace")
        self._after_cr = False
        if "\x80" <= char <= "\x9f":
            out += self._release_held() + self._select(None) + data
            self._apply_c1(ord(char))
        elif len(char) == 1 and _is_zero_width(char) and not self._held:
            out += data  # keeps the colour of the character it belongs to
        else:
            out += self._release_held() + self._select(self._character_source) + data
        self._line_start = False

    def _select(self, source: Source | None) -> bytes:
        """The colour change needed before text of `source`, if any."""
        if source is self._shown:
            return b""
        self._shown = source
        return b"\x1b[%bm" % (_ECHO_FG[source] if source else self._foreground)

    def _convert_newlines(self, data: bytes) -> bytes:
        if self.newline == "LF_TO_CRLF":
            return data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        if self.newline == "CR_TO_CRLF":
            if self._after_cr:
                data = data.removeprefix(b"\n")  # the CR before it already ended the line
            self._after_cr = data.endswith(b"\r")
            return data.replace(b"\r\n", b"\r").replace(b"\r", b"\r\n")
        return data

    def _note_column(self, data: bytes) -> None:
        printed = data.rstrip(b"\n")
        if printed:
            self._line_start = printed[-1] == _CR

    def _advance(self, byte: int) -> None:
        """Follow a byte that is part of a sequence or string, or starts one."""
        if self._utf8_left:
            if byte & 0xC0 == 0x80:
                self._continue_character(byte)
                return
            self._utf8_left = 0
        if byte in _CANCEL:
            self._state = _State.GROUND
        elif byte == _ESC:
            self._begin(_State.ESCAPE)
        elif byte >= 0x80:
            self._utf8_left = _utf8_following(byte)
            self._maybe_c1 = byte == 0xC2
        elif self._state is _State.ESCAPE:
            self._advance_escape(byte)
        elif self._state is _State.CSI:
            self._advance_csi(byte)
        elif self._state is _State.OSC and byte == _BEL:
            self._state = _State.GROUND

    def _begin(self, state: _State) -> None:
        self._state = state
        self._sequence.clear()

    def _continue_character(self, byte: int) -> None:
        self._utf8_left -= 1
        if self._maybe_c1 and byte < 0xA0:
            self._apply_c1(byte)
        self._maybe_c1 = False

    def _apply_c1(self, code: int) -> None:
        if code == 0x9C:  # ST
            self._state = _State.GROUND
        elif state := _INTRODUCERS.get(code - 0x40):
            self._begin(state)

    def _advance_escape(self, byte: int) -> None:
        if byte < 0x20 or byte == 0x7F:
            return  # executed or ignored without ending the sequence
        if byte < 0x30:
            self._sequence.append(byte)
            return
        if not self._sequence and byte in _INTRODUCERS:
            self._begin(_INTRODUCERS[byte])
            return
        if not self._sequence:
            self._apply_escape(byte)
        self._state = _State.GROUND

    def _apply_escape(self, final: int) -> None:
        if final == ord("7"):
            self._saved_foreground = self._foreground
        elif final == ord("8"):
            self._foreground = self._saved_foreground
        elif final == ord("c"):
            self._saved_foreground = _DEFAULT_FG
            self._line_start = True
            self._alternate = b""
            self._foreground = _DEFAULT_FG

    def _advance_csi(self, byte: int) -> None:
        if byte < 0x20 or byte == 0x7F:
            return
        if byte < 0x40:
            if len(self._sequence) <= _MAX_SEQUENCE:
                self._sequence.append(byte)
            return
        self._state = _State.GROUND
        if len(self._sequence) <= _MAX_SEQUENCE:
            self._apply_csi(bytes(self._sequence), byte)

    def _apply_csi(self, params: bytes, final: int) -> None:
        if final == ord("m") and all(byte in b"0123456789;:" for byte in params):
            self._foreground = sgr_foreground(params, self._foreground)
        elif final == ord("s") and not params:
            self._saved_foreground = self._foreground
        elif final == ord("u") and not params:
            self._foreground = self._saved_foreground
        elif final == ord("p") and params == b"!":  # soft reset
            self._saved_foreground = _DEFAULT_FG
            self._foreground = _DEFAULT_FG
        elif final in b"hl" and params.startswith(b"?"):
            self._switch_screen(params[1:].split(b";"), entering=final == ord("h"))

    def _switch_screen(self, modes: list[bytes], *, entering: bool) -> None:
        for mode in _ALTERNATE_SCREEN:
            if mode in modes:
                self._alternate = mode if entering else b""
        if b"1049" in modes:  # also saves and restores the cursor with its colour
            if entering:
                self._saved_foreground = self._foreground
            else:
                self._foreground = self._saved_foreground


def _segments(event: Event) -> Iterator[tuple[int, int, Source | None]]:
    """Split an RX event into (start, end, echo source) pieces covering all of its data."""
    position = 0
    for span in event.spans:
        if span.start > position:
            yield position, span.start, None
        yield max(position, span.start), span.end, span.source
        position = max(position, span.end)
    yield position, len(event.data), None
