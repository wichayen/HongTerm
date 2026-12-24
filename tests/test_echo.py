import pytest

from hongterm.core.echo import EchoTracker
from hongterm.core.models import Source

H, A = Source.HUMAN, Source.AI


def feed(tracker: EchoTracker, *chunks: bytes, now: float = 0.1) -> list[tuple[bytes, Source]]:
    """Echoed text per source, joined over chunks and gaps inside one source's text."""
    found: list[tuple[bytes, Source]] = []
    for chunk in chunks:
        for span in tracker.received(chunk, now):
            text = chunk[span.start : span.end]
            if found and found[-1][1] is span.source:
                found[-1] = (found[-1][0] + text, span.source)
            else:
                found.append((text, span.source))
    return found


def sent(data: bytes, source: Source = A) -> EchoTracker:
    tracker = EchoTracker()
    tracker.sent(data, source, 0.0)
    return tracker


def test_exact_span():
    (span,) = sent(b"ls\r").received(b"ls\r\nfile\r\n", 0.1)
    assert (span.start, span.end, span.source) == (0, 4, A)


@pytest.mark.parametrize("size", range(1, 12))
def test_any_chunk_size(size):
    rx = b"uname -a\r\nLinux pynq\r\nroot@pynq:~# "
    chunks = [rx[i : i + size] for i in range(0, len(rx), size)]
    assert feed(sent(b"uname -a\r"), *chunks) == [(b"uname -a\r\n", A)]


@pytest.mark.parametrize("enter", [b"\r", b"\n", b"\r\n"])
@pytest.mark.parametrize("newline", [b"\r", b"\n", b"\r\n"])
def test_newline_forms(enter, newline):
    assert feed(sent(b"ls" + enter), b"ls" + newline) == [(b"ls" + newline, A)]


def test_per_key_typing():
    tracker = EchoTracker()
    for key in (b"l", b"s", b" ", b"-", b"a"):
        tracker.sent(key, H, 0.0)
        assert feed(tracker, key) == [(key, H)]


def test_kernel_message_before_echo():
    kernel = b"[   12.345678] usb 1-1: ls new device\r\n"
    assert feed(sent(b"ls\r"), kernel, b"ls\r\n") == [(b"ls\r\n", A)]
    assert feed(sent(b"ls\r"), b"\r\n" + kernel + b"root@pynq:~# ls\r\n") == [(b"ls\r\n", A)]


def test_kernel_message_inside_echo():
    rx = b"ls [   12.345678] usb 1-1: attached\r\n-la\r\n"
    assert feed(sent(b"ls -la\r"), rx) == [(b"ls -la\r\n", A)]


@pytest.mark.parametrize(
    "rx", [b"link up\r\n", b"hello world\r\n", b"\r\nlink up\r\n", b"foo\r\nlink up\r\n"]
)
def test_device_output_is_not_coloured(rx):
    assert feed(sent(b"l", H), rx) == []


def test_rejected_match_keeps_input_for_the_real_echo():
    assert feed(sent(b"cat f\r"), b"camera init\r\n# cat f\r\n") == [(b"cat f\r\n", A)]


@pytest.mark.parametrize("size", [1, 2, 3, 100])
def test_backspace(size):
    rx = b"lx\b \bs\r\n"
    chunks = [rx[i : i + size] for i in range(0, len(rx), size)]
    assert feed(sent(b"lx\x7fs\r", H), *chunks) == [(b"lxs\r\n", H)]


def test_backspace_then_space_and_escape_erase():
    assert feed(sent(b"ax\x7f b\r"), b"ax\b \b b\r\n") == [(b"ax b\r\n", A)]
    assert feed(sent(b"ax\x7f b\r"), b"ax\b\x1b[K b\r\n") == [(b"ax b\r\n", A)]


def test_backspace_on_empty_line_has_no_echo():
    assert feed(sent(b"\x7fls\r"), b"\x07ls\r\n") == [(b"ls\r\n", A)]


@pytest.mark.parametrize("size", [1, 2, 3, 100])
@pytest.mark.parametrize("wrap", [b"\r", b" \r", b" \b"])
@pytest.mark.parametrize("split", [4, 5, 6, 9])
def test_line_wrap(size, wrap, split):
    command = b"echo hello world\r"
    rx = command[:split] + wrap + command[split:] + b"\n"
    chunks = [rx[i : i + size] for i in range(0, len(rx), size)]
    assert feed(sent(command), *chunks) == [(command + b"\n", A)]


@pytest.mark.parametrize("size", [1, 2, 3, 5, 100])
def test_escapes_are_skipped_and_never_split(size):
    tracker = sent(b"ls0m\r")
    rx = b"\x1b[?2004l\x1b]0;ls\x07l\x1b[32ms\x1b[0m0m\r\n"
    allowed = {rx.index(b"l\x1b[32m"), rx.index(b"s\x1b[0m"), *range(len(rx) - 4, len(rx))}
    coloured = set()
    for start in range(0, len(rx), size):
        for span in tracker.received(rx[start : start + size], 0.1):
            coloured |= set(range(start + span.start, start + span.end))
    assert coloured == allowed


def test_input_sent_while_an_escape_is_incomplete():
    tracker = EchoTracker()
    assert tracker.received(b"# \x1b[", 0.0) == ()
    tracker.sent(b"0", H, 0.0)
    assert feed(tracker, b"0m", b"0") == [(b"0", H)]


def test_utf8_characters_are_never_split():
    text = "echo ไทย\r".encode()
    for size in range(1, 8):
        tracker = sent(text)
        chunks = [text[i : i + size] for i in range(0, len(text), size)]
        for chunk in chunks:
            for span in tracker.received(chunk, 0.1):
                chunk[span.start : span.end].decode()
    assert feed(sent(text), text) == [(text, A)]


def test_thai_output_sharing_lead_bytes_is_not_coloured():
    assert feed(sent("ก".encode()), "ขคง".encode()) == []


def test_interleaved_sources():
    tracker = EchoTracker()
    tracker.sent(b"ls\r", H, 0.0)
    tracker.sent(b"id\r", A, 0.0)
    assert feed(tracker, b"ls\r", b"\nid\r\n") == [(b"ls\r\n", H), (b"id\r\n", A)]


def test_type_ahead_is_found_after_the_prompt():
    tracker = EchoTracker()
    tracker.sent(b"ls\r", H, 0.0)
    tracker.sent(b"id\r", A, 0.0)
    rx = b"ls\r\nindex.txt\r\nroot@pynq:~# id\r\nuid=0\r\n"
    assert feed(tracker, rx) == [(b"ls\r\n", H), (b"id\r\n", A)]


def test_unechoed_input_expires():
    tracker = sent(b"secret\r", H)
    assert feed(tracker, b"\r\n# ", now=1.0) == []
    tracker.sent(b"ls\r", H, 3.5)
    assert feed(tracker, b"ls\r\n", now=3.6) == [(b"ls\r\n", H)]
    assert feed(sent(b"ls\r"), b"ls\r\n", now=2.5) == []


def test_progress_keeps_a_slow_echo_alive():
    tracker = sent(b"abcdef")
    for step, char in enumerate(b"abcdef"):
        assert feed(tracker, bytes([char]), now=step * 1.5) == [(bytes([char]), A)]


def test_control_keys_and_clear():
    tracker = sent(b"\x1b[A\x03\x1b[200~ls\x1b[201~", H)
    assert feed(tracker, b"ls") == [(b"ls", H)]
    tracker.sent(b"ls", H, 0.0)
    tracker.clear()
    assert feed(tracker, b"ls") == []
