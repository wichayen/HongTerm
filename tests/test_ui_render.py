"""Terminal colouring: only safe insertions, and the device's own colour always comes back."""

from __future__ import annotations

import random
import re

import pytest

from hongterm.core.models import Direction, EchoSpan, Event, Source
from hongterm.ui.render import TerminalRenderer, sgr_foreground

HUMAN, AI = b"\x1b[92m", b"\x1b[94m"


def rx(data: bytes, *spans: tuple[int, int, Source]) -> Event:
    return Event(1, 0.0, "s", Source.DEVICE, Direction.RX, data, spans=tuple(EchoSpan(*s) for s in spans))


def note(text: str, *, error: bool = False) -> Event:
    return Event(1, 0.0, "s", Source.SYSTEM, Direction.EVENT, message=text, error=error)


def test_plain_output_is_unchanged() -> None:
    data = b"\x1b[1;32mroot\x1b[0m:~# \xe0\xb8\x81 \xff\xfe\r\n"
    assert TerminalRenderer().render(rx(data)) == data


def test_tx_is_not_printed() -> None:
    event = Event(1, 0.0, "s", Source.HUMAN, Direction.TX, b"ls\r")
    assert TerminalRenderer().render(event) == b""


def test_echo_is_coloured_by_source() -> None:
    out = TerminalRenderer().render(rx(b"# ls id\r\n", (2, 4, Source.HUMAN), (5, 7, Source.AI)))
    assert out == b"# " + HUMAN + b"ls\x1b[39m " + AI + b"id\x1b[39m\r\n"


def test_adjacent_spans_switch_directly() -> None:
    out = TerminalRenderer().render(rx(b"ab", (0, 1, Source.HUMAN), (1, 2, Source.AI)))
    assert out == HUMAN + b"a" + AI + b"b"


def test_device_colour_from_an_earlier_event_is_restored() -> None:
    renderer = TerminalRenderer()
    renderer.render(rx(b"\x1b[38;5;2"))
    renderer.render(rx(b"08mprompt"))
    assert renderer.render(rx(b"x.", (0, 1, Source.HUMAN))) == HUMAN + b"x\x1b[38;5;208m."


def test_escape_sequence_inside_a_span_stays_intact() -> None:
    out = TerminalRenderer().render(rx(b"l\x1b[31ms.", (0, 7, Source.HUMAN)))
    assert out == HUMAN + b"l\x1b[39m\x1b[31m" + HUMAN + b"s\x1b[31m."


def test_span_touching_a_split_sequence_never_injects_inside_it() -> None:
    renderer = TerminalRenderer()
    assert renderer.render(rx(b"\x1b[3")) == b"\x1b[3"
    out = renderer.render(rx(b"1mab.", (0, 4, Source.AI)))
    assert out == b"1m" + AI + b"ab\x1b[31m."


def test_utf8_character_split_across_events() -> None:
    renderer = TerminalRenderer()
    first = renderer.render(rx(b"\xe0\xb8", (0, 2, Source.HUMAN)))
    second = renderer.render(rx(b"\x81z"))
    assert first + second == HUMAN + b"\xe0\xb8\x81\x1b[39mz"


@pytest.mark.parametrize("terminator", [b"\x07", b"\x1b\\", b"\xc2\x9c"])
def test_osc_string_is_not_touched(terminator: bytes) -> None:
    data = b"\x1b]0;[31m title" + terminator + b"x"
    renderer = TerminalRenderer()
    out = renderer.render(rx(data + b".", (0, len(data), Source.HUMAN)))
    assert out == data[:-1] + HUMAN + b"x\x1b[39m."


def test_cursor_save_and_restore_carry_the_colour() -> None:
    renderer = TerminalRenderer()
    renderer.render(rx(b"\x1b[31m\x1b7\x1b[32m\x1b8"))
    assert renderer.render(rx(b"x.", (0, 1, Source.HUMAN))).endswith(b"x\x1b[31m.")


@pytest.mark.parametrize("reset", [b"\x1bc", b"\x1b[!p", b"\x1b[m", b"\x1b[0m", b"\x1b[1;39m"])
def test_resets_return_to_the_default_colour(reset: bytes) -> None:
    renderer = TerminalRenderer()
    renderer.render(rx(b"\x1b[31m" + reset))
    assert renderer.render(rx(b"x.", (0, 1, Source.HUMAN))).endswith(b"x\x1b[39m.")


def test_private_sequences_ending_in_m_are_not_colours() -> None:
    renderer = TerminalRenderer()
    renderer.render(rx(b"\x1b[>4;31m"))
    assert renderer.render(rx(b"x.", (0, 1, Source.HUMAN))).endswith(b"x\x1b[39m.")


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        (b"1;4", b"33"),
        (b"48;5;31", b"33"),
        (b"48;2;31;32;35", b"33"),
        (b"48;5;1;34", b"34"),
        (b"38;2;1;2;3", b"38;2;1;2;3"),
        (b"38;5;9;1", b"38;5;9"),
        (b"38:2::1:2:3", b"38:2::1:2:3"),
        (b"38;5", b"33"),
        (b"38", b"33"),
        (b"97", b"97"),
        (b"4:3", b"33"),
        (b"0;1;31", b"31"),
        (b"31;", b"39"),
    ],
)
def test_sgr_foreground(params: bytes, expected: bytes) -> None:
    assert sgr_foreground(params, b"33") == expected


def test_notice_gets_its_own_line_and_restores_colour() -> None:
    renderer = TerminalRenderer()
    renderer.render(rx(b"\x1b[31mabc"))
    assert renderer.render(note("Closed")) == b"\r\n\x1b[90m[Closed]\x1b[31m\r\n"
    assert renderer.render(note("Bad", error=True)) == b"\x1b[91m[Bad]\x1b[31m\r\n"


def test_notice_cannot_carry_control_characters() -> None:
    out = TerminalRenderer().render(note("a\x1b[2J\r\nb"))
    assert out == b"\x1b[90m[a\\x1b[2J\\r\\nb]\x1b[39m\r\n"


def test_notice_waits_for_the_end_of_a_sequence() -> None:
    renderer = TerminalRenderer()
    renderer.render(rx(b"\x1b["))
    assert renderer.render(note("Late")) == b""
    assert renderer.render(rx(b"31mX")) == b"31m\x1b[90m[Late]\x1b[31m\r\nX"


def test_notice_released_inside_an_echo_keeps_the_echo_colour() -> None:
    renderer = TerminalRenderer()
    out = renderer.render(rx(b"a\xe0\xb8", (0, 3, Source.HUMAN)))
    assert out == HUMAN + b"a"
    assert renderer.render(note("N")) == b""
    out = renderer.render(rx(b"\x81b.", (0, 2, Source.HUMAN)))
    notice = b"\r\n\x1b[90m[N]\x1b[39m\r\n"
    assert out == notice + HUMAN + b"\xe0\xb8\x81b\x1b[39m."


def test_abort_releases_notices_when_the_link_is_gone() -> None:
    renderer = TerminalRenderer()
    renderer.render(rx(b"\x1b]0;unfinished"))
    renderer.render(note("Lost", error=True))
    assert renderer.abort_sequence() == b"\x18\x1b[91m[Lost]\x1b[39m\r\n"
    assert renderer.safe
    assert renderer.abort_sequence() == b""


def test_long_sequence_is_passed_through_and_forgotten() -> None:
    renderer = TerminalRenderer()
    data = b"\x1b[" + b"1;" * 5000 + b"31mx"
    assert renderer.render(rx(data)) == data
    assert renderer.safe


THAI = "\u0e01\u0e34\u0e19\u0e49\u0e33"


def test_thai_echoed_key_by_key_is_not_broken_by_colour_changes() -> None:
    renderer = TerminalRenderer()
    out = renderer.render(rx(b"# "))
    for char in THAI:
        data = char.encode()
        out += renderer.render(rx(data, (0, len(data), Source.HUMAN)))
    assert out == b"# " + HUMAN + THAI.encode()


def test_no_colour_change_between_a_character_and_its_mark() -> None:
    data = "\u0e01\u0e34x".encode()
    out = TerminalRenderer().render(rx(data, (0, 3, Source.HUMAN)))
    assert out == HUMAN + data[:6] + b"\x1b[39mx"
    renderer = TerminalRenderer()
    out = renderer.render(rx(data[:3], (0, 3, Source.HUMAN)))
    out += renderer.render(rx(data[3:4])) + renderer.render(rx(data[4:]))
    assert out == HUMAN + data[:6] + b"\x1b[39mx"


def test_c1_sequence_after_an_echo_starts_with_the_device_colour() -> None:
    renderer = TerminalRenderer()
    out = renderer.render(rx(b"x", (0, 1, Source.HUMAN))) + renderer.render(rx(b"\xc2\x9b32my"))
    assert out == HUMAN + b"x\x1b[39m\xc2\x9b32my"


def test_abort_drops_a_half_received_character() -> None:
    renderer = TerminalRenderer()
    assert renderer.render(rx(b"a\xe0\xb8")) == b"a"
    assert renderer.abort_sequence() == b""
    assert renderer.render(rx(b"b")) == b"b"


def test_reset_leaves_the_alternate_screen_only_when_it_is_shown() -> None:
    renderer = TerminalRenderer()
    renderer.render(rx(b"\x1b[31m"))
    out = renderer.reset()
    assert b"[!p" in out and b"1049" not in out and b"\x1b[?1000l" in out
    renderer.render(rx(b"\x1b[?1049h\x1b]0;title"))
    assert renderer.reset().startswith(b"\x18\x1b[?1049l")
    assert b"1049" not in renderer.reset()
    # The device's colour went away too.
    assert renderer.render(rx(b"x.", (0, 1, Source.HUMAN))) == HUMAN + b"x\x1b[39m."


@pytest.mark.parametrize(
    ("newline", "chunks", "expected"),
    [
        ("AS_IS", [b"a\nb\rc\r\n"], b"a\nb\rc\r\n"),
        ("LF_TO_CRLF", [b"a\nb\r\n\nc"], b"a\r\nb\r\n\r\nc"),
        ("CR_TO_CRLF", [b"a\rb\r\nc\r", b"\nd\r", b"\r"], b"a\r\nb\r\nc\r\nd\r\n\r\n"),
    ],
)
def test_received_newlines(newline: str, chunks: list[bytes], expected: bytes) -> None:
    renderer = TerminalRenderer()
    renderer.newline = newline
    assert b"".join(renderer.render(rx(chunk)) for chunk in chunks) == expected


def test_notice_after_a_converted_newline_needs_no_blank_line() -> None:
    renderer = TerminalRenderer()
    renderer.newline = "LF_TO_CRLF"
    renderer.render(rx(b"a\n"))
    assert renderer.render(note("N")).startswith(b"\x1b[90m[N]")


def tx(data: bytes, source: Source = Source.HUMAN, message: str = "") -> Event:
    return Event(1, 0.0, "s", source, Direction.TX, data, message=message)


def test_local_echo_shows_sent_text_only() -> None:
    renderer = TerminalRenderer()
    renderer.local_echo = True
    assert renderer.render(tx(b"a")) == HUMAN + b"a"
    assert renderer.render(tx(b"\x1b[A\x03")) == b""
    assert renderer.render(tx(b"\x7f")) == b"\b \b"
    assert renderer.render(tx(b"\r")) == b"\r\n"
    assert renderer.render(tx(b"id\r", Source.AI)) == AI + b"id\r\n"
    assert renderer.render(tx(b"\x1b[1;1R", Source.SYSTEM)) == b""
    assert renderer.render(tx(b"", message="[hidden input]")) == b""
    assert renderer.render(rx(b"ok")) == b"\x1b[39mok"


def test_local_echo_never_lands_inside_a_sequence() -> None:
    renderer = TerminalRenderer()
    renderer.local_echo = True
    renderer.render(rx(b"\x1b[3"))
    assert renderer.render(tx(b"a")) == b""
    assert renderer.render(rx(b"1mX")) == b"1m" + HUMAN + b"a\x1b[31mX"


def test_any_chunking_gives_the_same_colours_and_loses_no_byte() -> None:
    """Whatever the split, removing our insertions gives the device's bytes back."""
    pieces = [
        b"text", b"\x1b[1;31m", b"\xe0\xb8\x81", b"\x1b]0;t\x07", b"\x1bP1$q\x1b\\", b"\r\n",
        b"\x1b7", b"\x1b8", b"\xc2\x9b32m", b"\xff", b"\x1b[38;2;1;2;3m", b"\x1b(B", b"\xc2\xb0",
    ]
    rng = random.Random(1)
    for _ in range(200):
        data = b"".join(rng.choices(pieces, k=12))
        flags = [rng.random() < 0.5 for _ in data]
        whole = _render_chunks(data, flags, [len(data)])
        cuts = sorted(rng.sample(range(1, len(data)), 4)) + [len(data)]
        split = _render_chunks(data, flags, cuts)
        assert _painted(split) == _painted(whole)
        assert bytes(byte for byte, _ in _painted(split)) == _printable(data)


def _render_chunks(data: bytes, flags: list[bool], cuts: list[int]) -> bytes:
    renderer, out, start = TerminalRenderer(), b"", 0
    for end in cuts:
        spans = [(i - start, i - start + 1, Source.HUMAN) for i in range(start, end) if flags[i]]
        out += renderer.render(rx(data[start:end], *spans))
        start = end
    return out


_SEQUENCE = re.compile(
    rb"(?:\x1b\[|\xc2\x9b)([0-9;]*)m|\x1b\]0;t\x07|\x1bP1\$q\x1b\\|\x1b\(B|(\x1b7)|(\x1b8)"
)


def _painted(data: bytes) -> list[tuple[int, bytes]]:
    """A minimal independent terminal: every printed byte with its foreground."""
    result, colour, saved, position = [], b"39", b"39", 0
    while position < len(data):
        if match := _SEQUENCE.match(data, position):
            if match[1] is not None:
                colour = sgr_foreground(match[1], colour)
            elif match[2]:
                saved = colour
            elif match[3]:
                colour = saved
            position = match.end()
        else:
            assert data[position] != 0x1B, "an insertion broke a sequence"
            result.append((data[position], colour))
            position += 1
    return result


def _printable(data: bytes) -> bytes:
    return _SEQUENCE.sub(b"", data)
