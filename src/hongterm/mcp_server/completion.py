"""Sends a command as the AI and decides when it has finished. Core loop only."""

from __future__ import annotations

import asyncio
import re
import secrets as random_secrets
import time
from collections.abc import Callable, Coroutine
from copy import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Self

from hongterm.core.models import AiState, Direction, Event, HongTermError, SessionState, Source
from hongterm.mcp_server.text import (
    ERASE,
    MAX_OUTPUT_CHARS,
    BoundedText,
    TextStream,
    clean,
    render,
    render_line,
)

if TYPE_CHECKING:
    from hongterm.core.event_stream import EventStream
    from hongterm.core.session import Session

MAX_LINE_CHARS = 65_536
READ_BATCH = 500
WAIT_SLICE = 0.25  # upper bound for noticing a state change that publishes no event
FAST_SEND = 0.5  # a send quicker than this did not wait for the human


# --- Command completion -------------------------------------------------------------------


@dataclass(frozen=True)
class PromptMatch:
    kind: Literal["same", "similar", "other", "weak"]
    start: int  # where the prompt begins; anything before it is output without a newline


# The lookbehind keeps a long line without "@" from taking quadratic time.
_USER_AT_HOST = re.compile(r"(?<![\w.-])[\w.-]+@[\w.-]+")
_MAX_PROMPT_CHARS = 200
_CONTINUATION = ">"  # the shell waits for the rest of an unfinished command
# "Loading: ####", "40%[====>", "10% #": a transfer that may only be stalled.
_PROGRESS = re.compile(r"[#=]{2,}>?$|[^>]>{2,}$|(?<!\w)\d{1,3}(?:\.\d+)? ?%")


def match_prompt(line: str, prompt: str) -> PromptMatch | None:
    """Is the unfinished last `line` a shell prompt, given the `prompt` seen before the command?

    Prompts normally end in a space. Without it, or on a line that looks like a progress bar, a
    line is only "weak" evidence, unless the previous prompt is there in full.
    """
    space_missing = not line[-1:].isspace() and (not prompt or prompt[-1].isspace())
    line, prompt = line.rstrip(), prompt.rstrip()
    if not line:
        return None
    weak = space_missing or _PROGRESS.search(line[-_MAX_PROMPT_CHARS:]) is not None
    if prompt and line.endswith(prompt):
        start = len(line) - len(prompt)
        if len(prompt) >= 3:
            return PromptMatch("same", start)
        # A bare "#" or "$" at the end of a line proves little.
        return PromptMatch("weak" if weak else "similar" if start else "same", start)
    if line == _CONTINUATION:
        return None
    if prompt and line[-1] == prompt[-1] and (user := _USER_AT_HOST.search(prompt)):
        start = line.rfind(prompt[: user.end()], max(0, len(line) - _MAX_PROMPT_CHARS))
        if start >= 0:
            return PromptMatch("weak" if space_missing else "similar", start)
    endings = "#$>" + (prompt[-1] if prompt and not prompt[-1].isalnum() else "")
    if line[-1] in endings and len(line) <= _MAX_PROMPT_CHARS:
        return PromptMatch("weak" if weak else "other", 0)
    return None


def match_prompt_with_input(line: str, prompt: str, typed: bytes) -> PromptMatch | None:
    """Like `match_prompt`, when the human has already `typed` something after the prompt."""
    line = line.rstrip()
    text = typed.decode("utf-8", "replace").rstrip(" ")
    kinds = ("same", "similar")
    if text and text.isprintable():
        if not line.endswith(text):
            return None
        ends = [len(line) - len(text)]
    elif text and prompt.strip():
        # Tab, history or editing keys: what they put on the line is unknown.
        if len(prompt.rstrip()) < 3:
            kinds = ("same",)  # a bare "#" counts only at the start of the line
        ending = re.compile(re.escape(prompt.rstrip()[-1]) + r"\s")
        ends = [found.end() for found in ending.finditer(line, max(0, len(line) - 1000))]
    else:
        return None
    for end in ends:
        match = match_prompt(line[:end], prompt)
        if match and match.kind in kinds:
            return match
    return None


_KERNEL_MESSAGE = re.compile(r"\[ *\d+\.\d{6}\] ")


def prompt_before_kernel_message(lines: str, prompt: str, known: bool) -> bool:
    """Does the shell wait at a prompt that a kernel message has pushed out of the last line?

    The console driver prints at the cursor and the shell does not redraw its prompt. `known` is the
    answer before these lines.
    """
    for line in reversed(lines.rstrip("\n").split("\n")):
        message = _KERNEL_MESSAGE.search(line)
        if message is None:
            return False
        if message.start() > 0:
            found = match_prompt(render_line(line[: message.start()]), prompt)
            return found is not None and found.kind in ("same", "similar")
    return known


_ECHO_NEWLINE = re.compile(r"[ \t\r\b\x1b]*\n")


def _squeeze(text: str) -> tuple[str, list[int]]:
    """Text without white space and line-wrap artefacts, and the position of each character."""
    chars: list[str] = []
    positions: list[int] = []
    for index, char in enumerate(text):
        if char.isspace() or char in "\b\x1b":
            continue
        # Some shells wrap by printing the character, CR, then the same character again.
        if index >= 2 and text[index - 1] == "\r" and text[index - 2] == char:
            continue
        chars.append(char)
        positions.append(index)
    return "".join(chars), positions


def _echo_window(sent: str) -> int:
    """The echo is only looked for in this many characters."""
    return 2 * len(sent) + 8192


def _echo_can_start(text: str, first: int, prompt: str) -> bool:
    """Only a prompt may stand in front of the echo on its line. Otherwise the command text merely
    appears inside the output."""
    before = render_line(text[text.rfind("\n", 0, first) + 1 : first])
    return not before.strip() or match_prompt(before, prompt) is not None


def find_echo_end(text: str, sent: str, prompt: str) -> int | None:
    """Index just after the echoed command line, or None when it is not (completely) there."""
    text = text[: _echo_window(sent)]
    wanted, _ = _squeeze(sent)
    squeezed, positions = _squeeze(text)
    at = squeezed.find(wanted) if wanted else -1
    while at >= 0:
        first, last = positions[at], positions[at + len(wanted) - 1]
        # The cheap test first: at most one candidate per line passes it, whatever the output is.
        newline = _ECHO_NEWLINE.match(text, last + 1)
        if newline and _echo_can_start(text, first, prompt):
            return newline.end()
        at = squeezed.find(wanted, at + 1)
    return None


@dataclass(frozen=True)
class Timing:
    """Seconds of silence needed before a conclusion is drawn."""

    same_prompt: float = 0.15
    similar_prompt: float = 0.4
    other_prompt: float = 1.0
    weak_prompt: float = 10.0
    no_echo: float = 0.5
    no_echo_busy: float = 1.0  # the same since the first byte, for a device that keeps printing
    without_marker: float = 2.0  # prompt is back although the exit-code marker was not printed
    after_marker: float = 1.0  # marker printed but no recognisable prompt

    def next_after(self, quiet: float) -> float:
        steps = sorted(vars(self).values())
        return next((step - quiet for step in steps if step > quiet), WAIT_SLICE)


@dataclass(frozen=True)
class Completion:
    reason: Literal["prompt", "changed_prompt", "expect", "exit_marker"]
    prompt: str = ""


class CommandTracker:
    """Follows the RX bytes after one command and decides when it is done. No I/O, no clock."""

    def __init__(
        self,
        sent: str,
        prompt: str,
        *,
        expect: str | None = None,
        marker: re.Pattern[str] | None = None,
        limit: int = MAX_OUTPUT_CHARS,
        timing: Timing = Timing(),
    ) -> None:
        self._sent = sent
        self._prompt = prompt
        self._expect = expect
        self._marker = marker
        self._timing = timing
        self._stream = TextStream()
        self._before_echo: str | None = ""  # None once the echo is dealt with
        self._body = BoundedText(limit)
        self._line = ""
        self._scan_tail = ""
        self._first_rx = 0.0
        self._last_rx = 0.0
        self._marker_at: float | None = None
        self._prompt_overwritten = False
        self.responded = False
        self.expect_found = False
        self.exit_code: int | None = None

    def feed(self, data: bytes, now: float) -> None:
        if not data:
            return
        if not self.responded:
            self.responded = True
            self._first_rx = now
        self._last_rx = now
        text = self._stream.feed(data)
        if self._before_echo is None:
            self._accept(text, now)
            return
        self._before_echo += text
        end = find_echo_end(self._before_echo, self._sent, self._prompt)
        if end is not None:
            self._finish_echo(self._before_echo[end:], now)
        elif len(self._before_echo) > _echo_window(self._sent):
            self._finish_echo(self._before_echo, now)

    def poll(self, now: float, typed: bytes = b"") -> Completion | None:
        """`typed`: unfinished input of the human, which may stand behind the prompt."""
        if self.expect_found:
            return Completion("expect")
        if not self.responded:
            return None
        quiet = now - self._last_rx
        if self._before_echo is not None:
            waited = quiet >= self._timing.no_echo or now - self._first_rx >= self._timing.no_echo_busy
            if not waited or self._echo_is_partial():
                return None
            self._finish_echo(self._before_echo, now)
            if self.expect_found:
                return Completion("expect")
        line = render_line(self._line)
        match = match_prompt(line, self._prompt)
        needed = self._quiet_needed(match)
        if typed and (occupied := match_prompt_with_input(line, self._prompt, typed)):
            match, needed = occupied, max(self._quiet_needed(occupied), self._timing.similar_prompt)
        if self._marker_at is not None:
            return self._after_marker(match, line, quiet, now - self._marker_at)
        if match is None and self._prompt_overwritten and not line.strip():
            match = PromptMatch("other", len(line))
            needed = self._quiet_needed(match)
        if match is None or quiet < needed:
            return None
        reason: Literal["prompt", "changed_prompt"] = "prompt" if match.kind == "same" else "changed_prompt"
        # A guess stays in the output, where the reader can judge it.
        guessed = match.kind in ("other", "weak")
        return Completion(reason, "" if guessed else line[match.start :])

    def finish(self, now: float) -> Completion | None:
        """The wait ends here: a last look for `expect` in text still held back for the echo."""
        if self._before_echo is not None and not self._echo_is_partial():
            self._finish_echo(self._before_echo, now)
        return Completion("expect") if self.expect_found else None

    def next_check(self, now: float) -> float:
        """Seconds until `poll` may answer differently without new data."""
        return self._timing.next_after(now - self._last_rx) if self.responded else WAIT_SLICE

    def output(self, completion: Completion | None) -> tuple[str, bool]:
        """Output without echo and final prompt, and whether part of it was cut."""
        line = render_line(self._line)
        if completion and completion.prompt:
            line = line[: len(line) - len(completion.prompt)]
        result = copy(self._body)
        result.append(render(self._before_echo or "") + line)
        return result.value().rstrip(), result.omitted > 0

    def _after_marker(
        self, match: PromptMatch | None, line: str, quiet: float, since: float
    ) -> Completion | None:
        if match and quiet >= self._timing.same_prompt:
            return Completion("exit_marker", line[match.start :])
        return Completion("exit_marker") if since >= self._timing.after_marker else None

    def _quiet_needed(self, match: PromptMatch | None) -> float:
        if match is None:
            return 0.0
        needed = {
            "same": self._timing.same_prompt,
            "similar": self._timing.similar_prompt,
            "other": self._timing.other_prompt,
            "weak": self._timing.weak_prompt,
        }[match.kind]
        return max(needed, self._timing.without_marker) if self._marker else needed

    def _echo_is_partial(self) -> bool:
        """The text ends with the beginning of the echo; a message may stand in front of it."""
        text = self._before_echo or ""
        seen, positions = _squeeze(text)
        wanted, _ = _squeeze(self._sent)
        return any(
            wanted.startswith(seen[at:]) and _echo_can_start(text, positions[at], self._prompt)
            for at in range(max(0, len(seen) - len(wanted)), len(seen))
        )

    def _finish_echo(self, rest: str, now: float) -> None:
        self._before_echo = None
        self._accept(rest, now)

    def _accept(self, text: str, now: float) -> None:
        self._look_for_expected(text)
        self._line += text
        end = self._line.rfind("\n") + 1
        if end:
            self._store(self._line[:end], now)
            self._line = self._line[end:]
        if len(self._line) > MAX_LINE_CHARS:
            # Keep enough to still recognise a marker or prompt at the end.
            self._body.append(render_line(self._line[:-4096]))
            self._line = self._line[-4096:]

    def _look_for_expected(self, text: str) -> None:
        if not self._expect or self.expect_found:
            return
        scanned = self._scan_tail + text.replace(ERASE, "")
        self.expect_found = self._expect in scanned
        keep = len(self._expect) - 1
        self._scan_tail = scanned[-keep:] if keep else ""

    def _store(self, lines: str, now: float) -> None:
        found = self._marker.search(lines) if self._marker and self._marker_at is None else None
        if found:
            self.exit_code = int(found[1])
            self._marker_at = now
            after = lines[found.end() :].removeprefix("\n")
            lines = lines[: found.start()]
            if after and lines and not lines.endswith("\n"):
                lines += "\n"
            lines += after
        self._prompt_overwritten = prompt_before_kernel_message(
            lines, self._prompt, self._prompt_overwritten
        )
        self._body.append(render(lines))


def _ends_escaped(text: str) -> bool:
    """Is the last character preceded by an odd number of backslashes?"""
    before = text[:-1]
    return (len(before) - len(before.rstrip("\\"))) % 2 == 1


def with_exit_marker(command: str) -> tuple[str, re.Pattern[str]]:
    """Command that also prints its exit code, and the pattern that finds the printed marker.

    The echoed command contains `$?` where the printed marker has digits, so it cannot match.
    """
    tag = f"__HT_{random_secrets.token_hex(4)}_"
    body = command.rstrip()
    if body.endswith("\\") and not _ends_escaped(body):
        if body == command:
            raise HongTermError(
                "INVALID_ARGUMENT", "A command ending in a backslash cannot be used with capture_exit_code."
            )
        body = command[: len(body) + 1]  # the backslash escapes this white space
    while body.endswith(";") and not _ends_escaped(body):
        body = body[:-1]
    background = re.search(r"(?<!&)&$", body) and not _ends_escaped(body)
    separator = " " if background else "; "
    return f'{body}{separator}echo "{tag}$?__"', re.compile(re.escape(tag) + r"(\d{1,10})__")


# --- Sending and waiting ------------------------------------------------------------------


@dataclass(frozen=True)
class Sent:
    prompt: str  # what the unfinished line showed just before the command
    backlog: bytes  # response bytes that were published before the TX event
    tx_seq: int
    response_cursor: int  # reading from here includes the complete response


def read_until(stream: EventStream, cursor: int, last: int) -> list[Event]:
    events: list[Event] = []
    while cursor < last:
        batch = stream.read(cursor, READ_BATCH)
        if not batch.events:
            break
        events += [event for event in batch.events if event.seq <= last]
        cursor = batch.next_seq
    return events


def _echo_position(events: list[Event]) -> tuple[int, int] | None:
    for index, event in enumerate(events):
        for span in event.spans:
            if span.source is Source.AI:
                return index, span.start
    return None


async def transmit(
    session: Session, data: bytes, summary: str, on_state: Callable[[AiState], None]
) -> Sent:
    """Send as the AI and work out where the response starts.

    A fast device answers before the TX event is published, and sending may have waited for the
    human, whose own commands then lie in between.
    """
    before = session.stream.last_seq
    line = session.current_line()
    started = time.monotonic()
    # Input at a password prompt may be reported as part of an older hidden event.
    tx_seq = max(before, await session.send_ai(data, summary=summary, on_state=on_state))
    slow = time.monotonic() - started >= FAST_SEND

    events = read_until(session.stream, before, tx_seq)
    waited = slow or any(event.source is Source.HUMAN for event in events)
    received = [event for event in events if event.direction is Direction.RX]
    position = _echo_position(received)
    if position is None:
        position = (len(received), 0) if waited else (0, 0)
    index, offset = position
    earlier = [event.data for event in received[:index]]
    later = [event.data for event in received[index:]]
    if later:
        earlier.append(later[0][:offset])
        later[0] = later[0][offset:]
    shown = line + clean(b"".join(earlier))
    return Sent(
        prompt=render_line(shown.rsplit("\n", 1)[-1]),
        backlog=b"".join(later),
        tx_seq=tx_seq,
        response_cursor=received[index].seq - 1 if later else tx_seq,
    )


@dataclass(frozen=True)
class WaitResult:
    status: Literal["completed", "timeout", "disconnected"]
    completion: Completion | None
    next_cursor: int
    dropped: int
    human_input: bool  # the human typed after the command was sent
    interrupted: bool  # ... and pressed Ctrl-C


class LinkWatch:
    """Notices that the connection went away, even when it is back before anyone looks.

    A session leaves CONNECTED before it publishes the event that says so.
    """

    def __init__(self, session: Session) -> None:
        self._session = session
        self.lost_at: int | None = None  # sequence number of the first event without a connection

    def __enter__(self) -> Self:
        self._remove = self._session.stream.add_listener(self._on_event)
        return self

    def __exit__(self, *_: object) -> None:
        self._remove()

    def _on_event(self, event: Event) -> None:
        if self.lost_at is None and self._session.state is not SessionState.CONNECTED:
            self.lost_at = event.seq


_INPUT_END = re.compile(rb"[\r\n\x03]")


async def follow(
    session: Session, tracker: CommandTracker, cursor: int, timeout: float, link: LinkWatch
) -> WaitResult:
    """Feed RX to the tracker until it completes, the time is over or the link is gone."""
    deadline = time.monotonic() + timeout
    dropped = 0
    human_input = interrupted = False
    typed = b""  # by the human since the last Enter

    def result(
        status: Literal["completed", "timeout", "disconnected"], completion: Completion | None
    ) -> WaitResult:
        return WaitResult(status, completion, cursor, dropped, human_input, interrupted)

    while True:
        batch = session.stream.read(cursor, READ_BATCH)
        now = time.monotonic()
        lost = not batch.events and session.state is not SessionState.CONNECTED
        dropped += batch.dropped
        for event in batch.events:
            if link.lost_at is not None and event.seq >= link.lost_at:
                lost = True  # what follows may come from the next connection
                break
            cursor = event.seq
            if event.direction is Direction.RX:
                tracker.feed(event.data, now)
            elif event.direction is Direction.TX and event.source is Source.HUMAN:
                human_input = True
                interrupted = interrupted or b"\x03" in event.data
                typed = _INPUT_END.split(typed + event.data)[-1]
        if completion := tracker.poll(now, typed if session.human_line_pending else b""):
            return result("completed", completion)
        if lost or now >= deadline:
            if completion := tracker.finish(now):
                return result("completed", completion)
            return result("disconnected" if lost else "timeout", None)
        if batch.events:
            await asyncio.sleep(0)  # a flooding device must not starve the loop
            continue
        await session.stream.wait_beyond(
            cursor, min(WAIT_SLICE, max(0.01, tracker.next_check(now)), deadline - now)
        )


async def run_unless[T](event: asyncio.Event, work: Coroutine[Any, Any, T], error: HongTermError) -> T:
    """Await `work`, or cancel it and raise `error` when the event is set."""
    task = asyncio.ensure_future(work)
    stop = asyncio.ensure_future(event.wait())
    try:
        await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            return task.result()
        raise error
    finally:
        stop.cancel()
        task.cancel()
        await asyncio.gather(task, stop, return_exceptions=True)
