"""Completion logic and text handling of the MCP tools, without a network or a clock."""

from __future__ import annotations

import asyncio
import re
import time
from types import SimpleNamespace

import pytest

from hongterm.core.event_stream import EventStream
from hongterm.core.models import (
    AiState,
    Direction,
    HongTermError,
    SerialConfig,
    Source,
    SshConfig,
    TelnetConfig,
)
from hongterm.mcp_server.completion import (
    MAX_LINE_CHARS,
    CommandTracker,
    find_echo_end,
    match_prompt,
    match_prompt_with_input,
    run_unless,
    with_exit_marker,
)
from hongterm.mcp_server.text import BoundedText, TextStream, render, render_line
from hongterm.mcp_server.tools import AiActivity, _read, config_from_profile

PROMPT = "root@pynq:~# "


def track(sent: str, *chunks: bytes, prompt: str = PROMPT, **options) -> CommandTracker:
    tracker = CommandTracker(sent, prompt, **options)
    for chunk in chunks:
        tracker.feed(chunk, 0.0)
    return tracker


def finished(tracker: CommandTracker, quiet: float) -> tuple[str, str] | None:
    completion = tracker.poll(quiet)
    return (completion.reason, tracker.output(completion)[0]) if completion else None


# --- text -----------------------------------------------------------------------------------


@pytest.mark.parametrize("size", [1, 2, 3, 7, 1000])
def test_text_stream_is_independent_of_chunk_boundaries(size: int) -> None:
    data = "\x1b[1;32mok\x1b[0m\r\r\n\x1b]0;title\x07สวัสดี\x1bP1$r\x1b\\\x1b(Bend\x07\r\n".encode()
    stream = TextStream()
    text = "".join(stream.feed(data[i : i + size]) for i in range(0, len(data), size))
    assert text == "ok\nสวัสดีend\n"


def test_unterminated_escape_does_not_swallow_output_forever() -> None:
    stream = TextStream()
    assert "x" * 100 in stream.feed(b"\x1b]0;" + b"x" * 5000)
    assert "after" in stream.feed(b"after")


def test_a_run_of_carriage_returns_does_not_block() -> None:
    started = time.perf_counter()
    assert render(TextStream().feed(b"a" + b"\r" * 65_000 + b"x")) == "x"
    assert TextStream().feed(b"a" + b"\r" * 65_000 + b"\n") == "a\n"
    assert time.perf_counter() - started < 1.0


def test_render_line_applies_overwriting() -> None:
    assert render_line("10%\r20%\r100%") == "100%"
    assert render_line("ab\b \bc") == "ac"
    assert render_line(TextStream().feed(b"downloading 100%\r\x1b[K# ")) == "# "
    assert render("a\rb\nc") == "b\nc"


def test_bounded_text_keeps_both_ends_and_reports_the_gap() -> None:
    text = BoundedText(100)
    for _ in range(100):
        text.append("0123456789")
    value = text.value()
    assert text.omitted == 900
    assert "900 characters omitted" in value
    assert len(value) < 150


# --- prompt --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "prompt", "expected"),
    [
        ("root@pynq:~# ", "root@pynq:~# ", ("same", 0)),
        ("abcroot@pynq:~# ", "root@pynq:~# ", ("same", 3)),
        ("root@pynq:/tmp# ", "root@pynq:~# ", ("similar", 0)),
        ("abcroot@pynq:/tmp# ", "root@pynq:~# ", ("similar", 3)),
        ("[me@host dir]$ ", "[me@host ~]$ ", ("similar", 0)),
        ("abc# ", "# ", ("similar", 3)),
        ("/tmp # ", "~ # ", ("other", 0)),
        ("root@pynq:/home# ", "me@pynq:~$ ", ("other", 0)),
        (">>> ", "me@pynq:~$ ", ("other", 0)),
        ("ZynqMP> ", "", ("other", 0)),
        ("host% ", "host2% ", ("other", 0)),
        ("> ", "root@pynq:~# ", None),
        ("50%", "root@pynq:~# ", None),
        ("Password: ", "root@pynq:~# ", None),
        ("", "", None),
        # No space although the known prompt has one, or a progress bar.
        ("Loading: ####", "ZynqMP> ", ("weak", 0)),
        ("Loading: #", "ZynqMP> ", ("weak", 0)),
        ("x 40%[====>", "me@pynq:~$ ", ("weak", 0)),
        ("a  #####", "# ", ("weak", 7)),
        ("#", "# ", ("weak", 0)),
        ("50% # ", "# ", ("weak", 4)),
        ("Loading: ###", "", ("weak", 0)),
        ("foo>", "bar>", ("other", 0)),
        ("ZynqMP>", "ZynqMP> ", ("same", 0)),
    ],
)
def test_match_prompt(line: str, prompt: str, expected: tuple[str, int] | None) -> None:
    match = match_prompt(line, prompt)
    assert (match and (match.kind, match.start)) == expected


@pytest.mark.parametrize(
    ("line", "prompt", "typed", "expected"),
    [
        ("root@pynq:~# ls", "root@pynq:~# ", b"ls", ("same", 0)),
        ("abcroot@pynq:/tmp# ls ", "root@pynq:~# ", b"ls ", ("similar", 3)),
        ("# ls", "# ", b"ls", ("same", 0)),
        ("root@pynq:~# reboot", "root@pynq:~# ", b"ls", None),
        ("root@pynq:~# cat /etc/hostname", "root@pynq:~# ", b"cat /etc/ho\t", ("same", 0)),
        ("# cat /etc/hostname", "# ", b"cat /etc/ho\t", ("same", 0)),
        ("# ls", "# ", b"lx\x7fs", ("same", 0)),
        ("50 # ls", "# ", b"lx\x7fs", None),  # a bare "#" inside a line proves nothing
        ("working ls", "root@pynq:~# ", b"ls", None),
        ("root@pynq:~# ls", "root@pynq:~# ", b"", None),
    ],
)
def test_prompt_followed_by_human_input(
    line: str, prompt: str, typed: bytes, expected: tuple[str, int] | None
) -> None:
    match = match_prompt_with_input(line, prompt, typed)
    assert (match and (match.kind, match.start)) == expected


def test_matching_a_prompt_takes_bounded_time() -> None:
    started = time.perf_counter()
    assert match_prompt("xa", "a" * 65_000) is None
    assert match_prompt("a" * 65_000 + "#", "a" * 65_000 + "@b#") is None
    assert time.perf_counter() - started < 0.5


# --- echo ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "echo",
    [
        "cat /etc/hostname\n",
        "cat /etc/ho\nstname\n",  # wrapped with a newline
        "cat /etc/ho \rstname\n",  # wrapped with space, CR
        "cat /etc/hos\rstname\n",  # wrapped by repeating a character
        "cat /etc/hostname \r\n",
        "root@pynq:~# cat /etc/hostname\n",  # prompt redrawn
    ],
)
def test_echo_is_found_in_all_wrappings(echo: str) -> None:
    text = echo + "pynq\n"
    end = find_echo_end(text, "cat /etc/hostname", PROMPT)
    assert end is not None and text[end:] == "pynq\n"


def test_command_text_inside_output_is_not_an_echo() -> None:
    assert find_echo_end("uid is id\n", "id", PROMPT) is None
    assert find_echo_end("cat /etc", "cat /etc", PROMPT) is None  # Enter not echoed yet


def test_looking_for_the_echo_takes_bounded_time() -> None:
    started = time.perf_counter()
    assert find_echo_end("\r" + "w" * 60_000, "w", PROMPT) is None
    assert find_echo_end("\r" + "w" * 60_000 + "\nw\n", "w", PROMPT) is None
    assert time.perf_counter() - started < 1.0


# --- completion ----------------------------------------------------------------------------


def test_prompt_returning_completes_after_quiet_time() -> None:
    tracker = track("uname", b"una", b"me\r\nLinux\r\nroot@py", b"nq:~# ")
    assert tracker.poll(0.05) is None
    assert finished(tracker, 0.2) == ("prompt", "Linux")
    assert tracker.responded


def test_new_data_restarts_the_quiet_time() -> None:
    tracker = track("x", b"x\r\nroot@pynq:~# ")
    tracker.feed(b"is only text\r\n", 0.1)
    assert tracker.poll(5.0) is None


def test_no_response_never_completes() -> None:
    tracker = track("x")
    assert tracker.poll(100.0) is None
    assert not tracker.responded


def test_echo_that_looks_like_a_prompt_does_not_complete() -> None:
    tracker = track("echo #", b"echo #")
    assert tracker.poll(100.0) is None


def test_prompt_like_text_in_output() -> None:
    tracker = track("cat log", b"cat log\r\nroot@pynq:~# reboot\r\n# \r\n")
    assert tracker.poll(100.0) is None
    tracker.feed(PROMPT.encode(), 100.0)
    assert finished(tracker, 100.2) == ("prompt", "root@pynq:~# reboot\n#")


def test_output_without_trailing_newline() -> None:
    assert finished(track("printf abc", b"printf abc\r\nabcroot@pynq:~# "), 0.2) == ("prompt", "abc")


def test_changed_directory_needs_more_quiet_time() -> None:
    tracker = track("cd /tmp", b"cd /tmp\r\nroot@pynq:/tmp# ")
    assert tracker.poll(0.2) is None
    assert finished(tracker, 0.5) == ("changed_prompt", "")


def test_unrelated_prompt_and_unknown_prompt() -> None:
    tracker = track("python3", b"python3\r\nPython 3.9\r\n>>> ")
    assert tracker.poll(0.5) is None
    assert finished(tracker, 1.1) == ("changed_prompt", "Python 3.9\n>>>")  # a guess stays visible
    assert finished(track("ls", b"ls\r\na\r\n$ ", prompt=""), 1.1) == ("changed_prompt", "a\n$")


@pytest.mark.parametrize(
    ("prompt", "bar"),
    [("ZynqMP> ", b"Loading: *\b####"), ("root@pynq:~# ", b"x 40%[====>"), ("# ", b"a  #####")],
)
def test_stalled_progress_bar_is_not_a_prompt(prompt: str, bar: bytes) -> None:
    tracker = track("get", b"get\r\n" + bar, prompt=prompt)
    assert tracker.poll(5.0) is None
    late = finished(tracker, 11.0)  # some prompts do look like this; the line stays in the output
    assert late and late[0] == "changed_prompt" and late[1] == render(TextStream().feed(bar))


def test_prompt_with_text_the_human_typed_ahead() -> None:
    tracker = track("sleep 1", b"sleep 1\r\nout\r\n" + PROMPT.encode() + b"ls")
    assert tracker.poll(100.0) is None
    assert tracker.poll(0.2, b"ls") is None
    completion = tracker.poll(0.5, b"ls")
    assert completion and completion.reason == "prompt" and tracker.output(completion)[0] == "out"


def test_shell_continuation_is_not_completion() -> None:
    assert track('echo "a', b'echo "a\r\n> ').poll(100.0) is None


def test_device_without_echo() -> None:
    tracker = track("version", b"U-Boot 2022\r\n=> ", prompt="=> ")
    assert tracker.poll(0.3) is None
    assert finished(tracker, 0.6) == ("prompt", "U-Boot 2022")


def test_coloured_prompt() -> None:
    tracker = track("ls", b"ls\r\n\x1b[1;34mdir\x1b[0m\r\n\x1b[1;32mroot@pynq\x1b[0m:~# ")
    assert finished(tracker, 0.2) == ("prompt", "dir")


def test_kernel_message_that_pushes_the_prompt_away() -> None:
    message = b"[  754.123456] eth0: link up\r\n"
    tracker = track("true", b"true\r\n" + PROMPT.encode() + message + message)
    assert tracker.poll(0.5) is None
    completion = finished(tracker, 1.1)
    assert completion and "link up" in completion[1]
    # The same message in the middle of the output proves nothing.
    assert track("make", b"make\r\ncc a.c\r\n" + message).poll(100.0) is None


def test_expected_text_ignores_the_echo_and_chunking() -> None:
    tracker = track("echo done", b"echo done\r\n", expect="done")
    assert tracker.poll(0.0) is None
    tracker.feed(b"do", 1.0)
    assert tracker.poll(1.0) is None
    tracker.feed(b"ne", 1.0)
    assert finished(tracker, 1.0) == ("expect", "done")


def test_expected_text_before_the_prompt_returns() -> None:
    tracker = track("boot", b"boot\r\nlogin: ", expect="login:")
    assert finished(tracker, 0.0) == ("expect", "login:")


def test_expected_text_from_a_busy_device_without_echo() -> None:
    tracker = CommandTracker("selftest", "", expect="SELFTEST OK")
    for tick in range(1, 30):
        tracker.feed(b"SELFTEST OK\r\n" if tick == 20 else b"temp=21\r\n", tick / 10)
        if completion := tracker.poll(tick / 10):
            break
    assert completion and completion.reason == "expect" and tick == 20


@pytest.mark.parametrize("start", [b"\r\n[   12.345678] usb 1-1: new device\r\n# ", b"\r\nnoise\r\n"])
def test_slow_echo_after_a_message_is_not_output(start: bytes) -> None:
    command = "echo READY-" + "x" * 1300 + "; sleep 60; echo READY"
    raw = start + command.encode() + b"\r\n"
    tracker = CommandTracker(command, "# ", expect="READY")
    now = 0.0
    for at in range(0, len(raw), 48):  # 9600 baud
        tracker.feed(raw[at : at + 48], now)
        assert tracker.poll(now) is None
        now += 0.05
    assert tracker.poll(now + 5) is None
    tracker.feed(b"READY\r\n", now + 6)
    assert finished(tracker, now + 6) == ("expect", "READY")


def test_expected_text_is_found_when_the_wait_ends_early() -> None:
    assert track("x", b"READY\r\n", expect="READY").finish(0.1).reason == "expect"
    assert track("echo READY", b"echo READY", expect="READY").finish(0.1) is None  # only the echo


def test_exit_code_marker() -> None:
    line, marker = with_exit_marker("false")
    tracker = track(line, line.encode() + b"\r\n", marker=marker)
    assert tracker.poll(0.4) is None  # the echo contains the marker text but not a number
    tag = re.search(r"__HT_\w+?_", line)[0]
    tracker.feed(f"abc{tag}1__\r\n".encode() + PROMPT.encode(), 1.0)
    assert finished(tracker, 1.2) == ("exit_marker", "abc")
    assert tracker.exit_code == 1


def test_exit_code_with_background_message_and_without_prompt() -> None:
    line, marker = with_exit_marker("x")
    tag = re.search(r"__HT_\w+?_", line)[0]
    tracker = track(line, f"{line}\r\nout\r\n{tag}0__\r\nlate\r\n".encode(), marker=marker)
    assert tracker.poll(0.5) is None
    assert finished(tracker, 1.1) == ("exit_marker", "out\nlate")


def test_missing_marker_falls_back_to_the_prompt() -> None:
    line, marker = with_exit_marker("foo( ")
    tracker = track(line, f"{line}\r\nsyntax error\r\n{PROMPT}".encode(), marker=marker)
    assert tracker.poll(1.0) is None
    assert finished(tracker, 2.1) == ("prompt", "syntax error")
    assert tracker.exit_code is None


@pytest.mark.parametrize(("command", "start"), [
    ("a;", "a; echo"),
    ("a &", "a & echo"),
    ("a", "a; echo"),
    (r"find . -exec ls {} \;", r"find . -exec ls {} \;; echo"),
    (r"find . -exec ls {} \; ;", r"find . -exec ls {} \; ; echo"),
    (r"echo a\\;", r"echo a\\; echo"),
    ("echo a\\  ", "echo a\\ ; echo"),
    (r"echo \&", r"echo \&; echo"),
])
def test_marker_command_line(command: str, start: str) -> None:
    line, marker = with_exit_marker(command)
    assert line.startswith(start)
    assert not marker.search(line)


def test_marker_cannot_follow_a_lone_backslash() -> None:
    with pytest.raises(HongTermError) as error:
        with_exit_marker("echo a\\")
    assert error.value.code == "INVALID_ARGUMENT"
    assert with_exit_marker("echo a\\\\")


def test_long_output_is_bounded_and_marked() -> None:
    tracker = track("dump", b"dump\r\n", *[b"x" * 99 + b"\r\n"] * 5000, PROMPT.encode())
    output, truncated = tracker.output(tracker.poll(0.2))
    assert truncated and "omitted" in output and len(output) < 25_000


def test_endless_line_is_bounded_and_the_prompt_still_found() -> None:
    chunks = [b"y" * 10_000] * (3 * MAX_LINE_CHARS // 10_000)
    tracker = track("cat bin", b"cat bin\r\n", *chunks, PROMPT.encode())
    output, truncated = tracker.output(tracker.poll(0.2))
    assert truncated and len(output) < 25_000 and "root@" not in output


# --- helpers -------------------------------------------------------------------------------


async def test_run_unless_cancels_the_work_and_prefers_a_result() -> None:
    event = asyncio.Event()
    cancelled = asyncio.Event()

    async def wait() -> None:
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.set()

    async def answer() -> int:
        return 5

    error = HongTermError("AI_STOPPED", "x")
    assert await run_unless(event, answer(), error) == 5
    asyncio.get_running_loop().call_soon(event.set)
    with pytest.raises(HongTermError):
        await asyncio.wait_for(run_unless(event, wait(), error), 1)
    assert cancelled.is_set()


async def test_activity_shows_the_newest_call_and_expires() -> None:
    shown: list[AiState] = []
    activity = AiActivity(lambda state, detail: shown.append(state), idle_timeout=0.05)
    activity.touch()
    with activity.working(AiState.WAITING, "a"):
        with pytest.raises(ValueError), activity.working(AiState.SENDING, "b"):
            raise ValueError
    assert shown == [AiState.IDLE, AiState.WAITING, AiState.SENDING, AiState.WAITING, AiState.IDLE]
    await asyncio.sleep(0.1)
    assert shown[-1] is AiState.DISCONNECTED
    activity.close()
    activity.touch()
    assert shown[-1] is AiState.DISCONNECTED


def test_profiles() -> None:
    ssh = {"name": "b", "type": "ssh", "host": "h", "username": "u", "key_path": "k"}
    assert config_from_profile(ssh) == SshConfig("h", "u", 22, "k")
    assert config_from_profile({"type": "telnet", "host": "h"}) == TelnetConfig("h", 23)
    assert config_from_profile({"type": "serial", "port": "COM9", "baudrate": 9600}) == SerialConfig("COM9", 9600)
    for bad in ({"type": "ssh", "host": "h"}, {"type": "x"}, {"type": "telnet", "host": "h", "port": "?"}):
        with pytest.raises(HongTermError) as error:
            config_from_profile(bad)
        assert error.value.code == "INVALID_ARGUMENT"


@pytest.mark.parametrize("max_chars", [1, 2, 7, 1000])
@pytest.mark.parametrize("live", [False, True])
def test_reading_in_pages_never_splits_characters_or_escapes(max_chars: int, live: bool) -> None:
    text = "ab \x1b[1;32mไทย\x1b[0m ok"
    data = text.encode()
    session = SimpleNamespace(stream=EventStream("s1"))
    chunks = [data[at : at + 2] for at in range(0, len(data), 2)]
    pages, cursor = "", 0
    for index, chunk in enumerate(chunks):
        session.stream.publish(Source.DEVICE, Direction.RX, chunk)
        more = live or index == len(chunks) - 1
        while more:
            page = _read(session, cursor, max_chars)
            assert page["next_cursor"] > cursor or not page["more_available"]
            pages, cursor, more = pages + page["output"], page["next_cursor"], page["more_available"]
    assert cursor == len(chunks)
    if max_chars > 2:
        assert pages == "ab ไทย ok"
