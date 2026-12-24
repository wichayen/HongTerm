"""One terminal session: the only place that writes to a connection. Core loop only."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from functools import partial

from ..connections.base import Connection, OnClosed, OnData
from .echo import EchoTracker, strip_escapes
from .event_stream import EventStream
from .models import (
    AiMode,
    AiState,
    ConnectionConfig,
    Direction,
    HongTermError,
    SerialConfig,
    SessionState,
    Source,
    TelnetConfig,
    describe,
    endpoint_key,
)

logger = logging.getLogger(__name__)

ConnectionFactory = Callable[[ConnectionConfig, OnData, OnClosed], Connection]
# (session, summary, detail); returns when allowed, raises HongTermError otherwise
ApprovalRequester = Callable[["Session", str, str], Awaitable[None]]
# (kind, session); kinds are listed at SessionManager.add_listener
SessionNotifier = Callable[[str, "Session"], None]

HIDDEN_INPUT = "[hidden input]"

_TAIL_KEEP = 65536
_CURRENT_LINE_BYTES = 4096
_PROMPT_CHARS = 256
_PROMPT_LINES = 20  # output that may follow a password prompt before it counts as gone
_ANSWER_QUIET = 0.2  # after a password, AI waits for a prompt followed by this much silence,
# but not longer than this. Rejecting a password can take several seconds, during which there is
# only an empty line. As long as send_ai() waits by default, so that AI input queued before the
# answer fails instead of becoming the next password.
_ANSWER_TIMEOUT = 10.0
_POLL = 0.05

_ASKS_PASSWORD = r"(?:pass\s?word|pass\s?phrase|passcode|\bpin\b|รหัสผ่าน)"
_PASSWORD_PROMPT = re.compile(_ASKS_PASSWORD + r".*[:?]\s*$", re.IGNORECASE)
# The same with other output on the same line. A newline instead means it was answered.
_INTERRUPTED_PROMPT = re.compile(
    rf"(?P<prompt>{_ASKS_PASSWORD}[^:?\n]{{0,{_PROMPT_CHARS}}}[:?])[ \t]*[^\s]", re.IGNORECASE
)
# A command being typed, such as `grep password:`, is not a password prompt. The part before the
# first @ excludes @, or a line full of them would take quadratic time.
_SHELL_PROMPT = re.compile(r"^(?:[^\s@]+@[^#$]*)?[#$] ")
_LOGIN_PROMPT = re.compile(r"(?:login|username):\s*$", re.IGNORECASE)
_READY_PROMPT = re.compile(r"[#$>%] $")
# Kernel and systemd messages can land between a password prompt and the first key.
_STATUS_MESSAGE = re.compile(
    rb"(?:\r?\n)?\[(?: *\d+\.\d+\](?:\[ *[TC]\d+\])?"
    rb"| *(?:OK|FAILED|WARN|DEPEND|INFO|TIME) *\]) [^\n]*\n?"
)
_ERASE_TO_END = re.compile(rb"\x1b\[0?[JK]")
# Printable for Python, but shown as nothing or as a blank.
_BLANK = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
    "\U00016fe4\U0001d159\U000e0100-\U000e01ef]"
)
_HIDDEN_END = re.compile(rb"\r\n|[\r\n\x03\x04]")

_LINE_TOKEN = re.compile(
    rb"(?P<paste_start>\x1b\[200~)|(?P<paste_end>\x1b\[201~)"
    # History recall (Up, Down, PgUp, PgDn) and Alt+key put text on the line.
    rb"|(?P<recall>\x1b(?:\[[0-9;]*[AB]|O[AB]|\[[56]~|[ -NQ-Z\\^-~]))"
    # Cursor keys, and replies xterm.js sends by itself (cursor position, focus, mouse).
    rb"|(?P<other>\x1b(?:\[[0-?]*[ -/]*[@-~]|[\]P][^\x07\x1b]*(?:\x07|\x1b\\)|O[@-~])?)"
    rb"|(?P<end>[\r\n\x03])"
    # Ctrl-D and Ctrl-U do not empty a line in general, but in a paste they are text.
    rb"|(?P<edit>[\x04\x15])"
    # Tab, Ctrl-N/P/R/V/Y may insert text; the remaining control keys do not.
    rb"|(?P<text>[\x09\x0e\x10\x12\x16\x19 -~\x80-\xff])"
    rb"|(?P<control>[\x00-\x1f\x7f])"
)


class HumanLineTracker:
    """Remembers whether the human left unfinished input on the device's command line.

    Backspace does not end a line: whether the device erased anything depends on its erase
    character, and a wrong guess would append an AI command to leftover text. Neither does
    Ctrl-D, which deletes one character, nor Ctrl-U, which keeps the text after the cursor.
    After Ctrl-V the next key is text, even Enter and Ctrl-C.
    """

    def __init__(self) -> None:
        self.reset()

    def feed(self, data: bytes) -> bool:
        """Apply sent input. Returns True if there was unfinished text at any point."""
        touched = self.pending
        for token in _LINE_TOKEN.finditer(data):
            kind = "text" if self._quoted else token.lastgroup
            self._quoted = token[0] == b"\x16" and not self._quoted and not self._in_paste
            match kind:
                case "paste_start":
                    self._in_paste = True
                case "paste_end":
                    self._in_paste = False
                case "end" if not self._in_paste:  # a pasted newline is text to readline
                    self.pending = False
                case "edit" if not self._in_paste:
                    pass
                case "end" | "edit" | "text" | "recall":
                    self.pending = touched = True
        return touched

    def would_touch(self, data: bytes) -> bool:
        probe = HumanLineTracker()
        probe.pending, probe._in_paste = self.pending, self._in_paste
        probe._quoted = self._quoted
        return probe.feed(data)

    def reset(self) -> None:
        self.pending = False
        self._in_paste = False
        self._quoted = False  # the last key was Ctrl-V


class _WriteGate:
    """Strict FIFO lock whose place in the queue is taken synchronously."""

    def __init__(self) -> None:
        self._busy = False
        self._queue: deque[asyncio.Future[None]] = deque()

    def request(self) -> asyncio.Future[None]:
        ticket: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        if self._busy:
            self._queue.append(ticket)
        else:
            self._busy = True
            ticket.set_result(None)
        return ticket

    def release(self) -> None:
        while self._queue:
            ticket = self._queue.popleft()
            if not ticket.done():
                ticket.set_result(None)
                return
        self._busy = False

    def abandon(self, ticket: asyncio.Future[None]) -> None:
        """Give up a ticket that may have been granted in the meantime."""
        if ticket.cancelled():
            return
        if ticket.done():
            self.release()
        else:
            ticket.cancel()


class _Link:
    """State of one connection attempt, so late callbacks cannot affect its successor."""

    def __init__(self) -> None:
        self.connection: Connection | None = None
        self.closed = asyncio.Event()
        self.write_task: asyncio.Task[int] | None = None
        self.write_source: Source | None = None
        self.write_stopped = False  # the user stopped AI during its write
        self.closed_while_opening = False
        self.early: list[bytes] = []  # received before open() returned
        self.close_reason: Exception | None = None


class Session:
    def __init__(
        self,
        session_id: str,
        config: ConnectionConfig,
        connection_factory: ConnectionFactory,
        *,
        name: str = "",
        max_events: int = 20000,
        ai_mode: AiMode = AiMode.ASK,
        request_approval: ApprovalRequester,
        notify: SessionNotifier = lambda kind, session: None,
        check_endpoint: Callable[[Session], None] = lambda session: None,
        opened_by: Source = Source.HUMAN,
    ) -> None:
        self.id = session_id
        self.name = name or describe(config)
        self.config = config
        self.stream = EventStream(session_id, max_events)
        self.state = SessionState.DISCONNECTED
        self.ai_mode = ai_mode
        self.opened_by = opened_by
        self.last_human_seq = 0  # the latest HUMAN TX event
        self._factory = connection_factory
        self._request_approval = request_approval
        self._notify = notify
        self._check_endpoint = check_endpoint

        self._lifecycle = asyncio.Lock()
        self._link: _Link | None = None
        self._opening: asyncio.Task[None] | None = None
        self._open_aborted = False
        self._cleanup: asyncio.Task[None] | None = None
        self._size: tuple[int, int] | None = None

        self._gate = _WriteGate()
        self._echo = EchoTracker()
        self._tail = bytearray()
        self._hidden: tuple[int, Source] | None = None  # event covering the open hidden input
        self._prompt_lines: int | None = None  # lines since an unanswered password prompt
        self._answers = 0  # how many password prompts were answered
        self._answered_at = float("-inf")
        self._received_at = float("-inf")

        self._line = HumanLineTracker()
        self._human_writes = 0  # not yet delivered writes that put text on the line
        self._human_idle = asyncio.Event()
        self._human_idle.set()
        self._ai_stop = asyncio.Event()

    # ---- lifecycle

    async def connect(self) -> None:
        """Open the connection; does nothing when already connected."""
        async with self._lifecycle:
            if self._link is not None:
                return
            await self._wait_cleanup()
            self._check_endpoint(self)
            self._reset_input()
            prompt_kept = self._remote_stays and self._at_password_prompt()
            if self._tail and not self._tail.endswith(b"\n") and not prompt_kept:
                self._tail += b"\n"  # an old prompt must not be taken for the current one
            self._set_state(SessionState.CONNECTING)
            self._event(f"Connecting to {describe(self.config)}")
            await self._open_link()

    async def disconnect(self) -> None:
        """Close the connection because someone asked for it, in whatever state it is."""
        self._notify("disconnect_requested", self)
        await self._disconnect()

    async def _disconnect(self) -> None:
        if self._opening is not None:
            self._open_aborted = True
            self._opening.cancel()
        async with self._lifecycle:
            link = self._link
            if link is None:
                await self._wait_cleanup()
                self._set_state(SessionState.DISCONNECTED)
                return
            self._set_state(SessionState.DISCONNECTING)
            link.closed.set()
            try:
                await self._start_cleanup(link)
            finally:
                self._link = None
                self._reset_input()
                self._set_state(SessionState.DISCONNECTED)
                self._event("Disconnected")

    async def reconnect(self, config: ConnectionConfig | None = None) -> None:
        """Use SessionManager.reconnect(), which knows whether the session still exists."""
        if config is not None:
            self._check_same_endpoint(config)
        await self._disconnect()
        if config is not None:
            self._set_config(config)
        await self.connect()

    async def update_serial(self, config: SerialConfig) -> None:
        """New line settings for the same port, without closing it when it is open."""
        if not isinstance(self.config, SerialConfig) or not isinstance(config, SerialConfig):
            raise HongTermError("INVALID_ARGUMENT", "This session has no serial settings")
        self._check_same_endpoint(config)
        if self.state is SessionState.CONNECTING:
            raise HongTermError("NOT_CONNECTED", f"Session {self.id} is still connecting")
        if self.state is SessionState.CONNECTED:
            link = self._require_link()
            ticket = self._gate.request()
            try:
                await ticket
                self._check_link(link)
                assert link.connection is not None
                await link.connection.reconfigure(config)
            finally:
                self._gate.abandon(ticket)
        self._set_config(config)
        self._event(
            f"Serial settings: {config.baudrate} {config.bytesize}{config.parity}"
            f"{config.stopbits:g}, flow control {config.flow}"
        )
        self._notify("session_state", self)

    def _check_same_endpoint(self, config: ConnectionConfig) -> None:
        if endpoint_key(config) != endpoint_key(self.config):
            raise HongTermError("INVALID_ARGUMENT", "The settings are for a different endpoint")

    def _set_config(self, config: ConnectionConfig) -> None:
        if self.name == describe(self.config):
            self.name = describe(config)
        self.config = config

    async def _open_link(self) -> None:
        link = _Link()
        self._open_aborted = False
        self._link = link
        try:
            link.connection = self._factory(
                self.config, partial(self._on_data, link), partial(self._on_closed, link)
            )
            self._opening = asyncio.create_task(link.connection.open())
            await self._opening
            if link.closed_while_opening:
                raise HongTermError(
                    "CONNECT_FAILED",
                    str(link.close_reason or "The remote side closed the connection"),
                )
        except BaseException as exc:
            await self._abandon_open(link, exc)
            if isinstance(exc, asyncio.CancelledError) and self._open_aborted:
                task = asyncio.current_task()
                if task is None or not task.cancelling():
                    raise HongTermError("CONNECT_FAILED", "Connection attempt cancelled") from None
            if isinstance(exc, HongTermError) or not isinstance(exc, Exception):
                raise
            raise HongTermError("CONNECT_FAILED", _reason(exc)) from exc
        finally:
            self._opening = None
        self._set_state(SessionState.CONNECTED)
        self._event(f"Connected to {describe(self.config)}")
        if self._line.pending:
            self._event(
                "Text typed before may still be on the device's command line. AI waits until you "
                "press Enter or Ctrl-C, or confirm that the line is empty"
            )
        self._deliver_early(link)
        await self._apply_size(link)

    async def _abandon_open(self, link: _Link, exc: BaseException) -> None:
        link.closed.set()
        try:
            await self._start_cleanup(link)
        finally:
            self._deliver_early(link)
            self._link = None
            self._reset_input()
            self._set_state(SessionState.DISCONNECTED)
            if isinstance(exc, asyncio.CancelledError):
                self._event("Connection attempt cancelled")
            else:
                self._event(f"Connection failed: {_reason(exc)}", error=True)

    def _on_closed(self, link: _Link, reason: Exception | None) -> None:
        if self._link is not link or link.closed.is_set():
            return
        if self.state is SessionState.CONNECTING:
            link.closed_while_opening = True
            link.close_reason = reason
            return
        link.closed.set()
        self._link = None
        self._start_cleanup(link)
        self._reset_input()
        if reason is None:
            self._set_state(SessionState.DISCONNECTED)
            self._event("Connection closed by the remote side")
        else:
            self._set_state(SessionState.CONNECTION_LOST)
            self._event(f"Connection lost: {_reason(reason)}", error=True)

    def _start_cleanup(self, link: _Link) -> asyncio.Future[None]:
        """Release the port even if the caller is cancelled; connect() waits for it."""
        self._cleanup = asyncio.create_task(self._close_link(link))
        return asyncio.shield(self._cleanup)

    async def _wait_cleanup(self) -> None:
        if self._cleanup is not None:
            await asyncio.shield(self._cleanup)

    async def _close_link(self, link: _Link) -> None:
        try:
            if link.connection is not None:
                await link.connection.close()
        except Exception as exc:
            logger.warning("Closing session %s failed", self.id, exc_info=True)
            self._event(f"Closing the connection failed: {_reason(exc)}", error=True)
        finally:
            if link.write_task is not None:
                link.write_task.cancel()

    def _require_link(self) -> _Link:
        if self._link is None or self.state is not SessionState.CONNECTED:
            raise HongTermError("NOT_CONNECTED", f"Session {self.id} is not connected")
        return self._link

    def _check_link(self, link: _Link) -> None:
        # Input meant for one connection must not reach the next one after a reconnect.
        if self._require_link() is not link:
            raise HongTermError("NOT_CONNECTED", f"Session {self.id} was reconnected")

    # ---- receiving

    def _on_data(self, link: _Link, data: bytes) -> None:
        if self._link is not link or not data:
            return
        if self.state is SessionState.CONNECTING:
            link.early.append(data)  # shown after the notice, so the prompt stays the last line
        else:
            self._receive(data)

    def _deliver_early(self, link: _Link) -> None:
        for data in link.early:
            self._receive(data)
        link.early.clear()

    def _receive(self, data: bytes) -> None:
        spans = self._echo.received(data, time.monotonic())
        self._received_at = time.perf_counter()
        self._tail += data
        if len(self._tail) > 2 * _TAIL_KEEP:
            del self._tail[:-_TAIL_KEEP]
        self._track_password_prompt(data)
        self.stream.publish(Source.DEVICE, Direction.RX, data, spans=spans)

    def text_tail(self, max_chars: int = 4000) -> str:
        if max_chars <= 0:
            return ""
        return strip_escapes(bytes(self._tail)).decode("utf-8", "replace")[-max_chars:]

    def current_line(self) -> str:
        return _render_line(bytes(self._tail[-_CURRENT_LINE_BYTES:]))

    def _at_password_prompt(self) -> bool:
        """The last line asks for a password, not counting status messages after it."""
        recent = strip_escapes(bytes(self._tail[-_CURRENT_LINE_BYTES:]))
        lines = (self.current_line(), _render_line(_STATUS_MESSAGE.sub(b"", recent)))
        return any(_is_password_prompt(line) for line in lines)

    def _password_expected(self) -> bool:
        """Like _at_password_prompt(), but any other output may have interrupted the prompt."""
        return self._prompt_lines is not None or self._at_password_prompt()

    def _track_password_prompt(self, data: bytes) -> None:
        if b"\n" in data and self._hidden is not None and self._hidden[1] is Source.AI:
            self._hidden = None
        # Checked first because rendering the line for every received chunk is slow.
        ending = strip_escapes(bytes(self._tail[-_PROMPT_CHARS:])).rstrip()[-1:]
        if ending in (b":", b"?") and self._at_password_prompt():
            self._prompt_lines = 0
            return
        lines = self._lines_after_new_prompt(data)
        if lines is not None:
            self._prompt_lines = lines
        elif self._prompt_lines is not None:
            self._prompt_lines += data.count(b"\n")
        else:
            return
        line = self.current_line()
        if (
            self._prompt_lines > _PROMPT_LINES
            or _READY_PROMPT.search(line)
            or _LOGIN_PROMPT.search(line)
        ):
            self._prompt_lines = None

    def _lines_after_new_prompt(self, data: bytes) -> int | None:
        """Newlines after a password prompt that arrived together with a message behind it."""
        earlier = bytes(self._tail[-len(data) - _PROMPT_CHARS : -len(data)])
        start = strip_escapes(earlier[earlier.rfind(b"\n") + 1 :]).decode("utf-8", "replace")
        text = start + strip_escapes(data).decode("utf-8", "replace")
        found = None
        for match in _INTERRUPTED_PROMPT.finditer(text):
            line = text[text.rfind("\n", 0, match.start()) + 1 : match.end()]
            # A prompt that was complete before is known already, and may be answered by now.
            if match.end("prompt") > len(start) and not _SHELL_PROMPT.match(line):
                found = text.count("\n", match.end())
        return found

    # ---- sending

    async def send_human(self, data: bytes) -> None:
        link = self._require_link()
        payload = bytes(data)
        if not payload:
            return
        # Counted before the first await, so an AI write that is waiting sees it at once.
        touches = self._line.would_touch(payload)
        self._human_writes += touches
        self._update_human_line()
        ticket = self._gate.request()
        try:
            await ticket
            self._check_link(link)
        except BaseException:
            self._human_writes -= touches
            self._update_human_line()
            self._gate.abandon(ticket)
            raise
        await self._start_write(link, payload, Source.HUMAN, touches)

    async def send_terminal_reply(self, data: bytes) -> None:
        """Send what the terminal answers by itself, e.g. its cursor position. Dropped when it
        would become part of a password or when there is no connection."""
        link = self._link
        payload = bytes(data)
        if link is None or self.state is not SessionState.CONNECTED or not payload:
            return
        ticket = self._gate.request()
        try:
            await ticket
        except BaseException:
            self._gate.abandon(ticket)
            raise
        if self._link is not link or self._hidden is not None or self._password_expected():
            self._gate.release()
            return
        await self._start_write(link, payload, Source.SYSTEM)

    async def send_ai(
        self,
        data: bytes,
        *,
        summary: str,
        wait_human: float = 10.0,
        on_state: Callable[[AiState], None] = lambda state: None,
    ) -> int:
        """`on_state` hears APPROVAL while the user is asked, and SENDING once they allowed it."""
        payload = bytes(data)
        if not payload:
            raise HongTermError("INVALID_ARGUMENT", "Nothing to send")
        link = self._require_link()
        stop = self._ai_stop
        approved = False
        deadline: float | None = None
        # Only input meant for the prompt that is open now may answer a password prompt.
        prompt = self._answers if self._may_answer_prompt() else None
        while True:
            self._check_ai(link, stop)
            if self.ai_mode is AiMode.ASK and not approved:
                on_state(AiState.APPROVAL)
                await self._wait_approval(link, stop, summary, visible(payload))
                on_state(AiState.SENDING)
                approved = True
            elif self._ai_must_wait(prompt):
                now = asyncio.get_running_loop().time()
                deadline = now + wait_human if deadline is None else deadline
                await self._wait_human(link, stop, prompt, deadline - now)
            else:
                ticket = self._gate.request()
                try:
                    await self._guard(link, stop, ticket)
                    ready = not self._ai_must_wait(prompt) and (
                        approved or self.ai_mode is not AiMode.ASK
                    )
                except BaseException:
                    self._gate.abandon(ticket)
                    raise
                if ready:
                    return await self._start_write(link, payload, Source.AI)
                # Things changed while queued: let others write and start over.
                self._gate.release()

    def _check_ai(self, link: _Link, stop: asyncio.Event) -> None:
        self._check_link(link)
        if stop.is_set():
            raise HongTermError("AI_STOPPED", "The user stopped AI access to this session")
        if self.ai_mode is AiMode.READ_ONLY:
            raise HongTermError("READ_ONLY", "AI may only read this session")

    async def _guard(
        self,
        link: _Link,
        stop: asyncio.Event,
        waiting: asyncio.Future[None],
        timeout: float | None = None,
    ) -> None:
        """Wait, but fail as soon as AI is stopped or the connection goes away."""
        if not waiting.done():
            aborts = [asyncio.create_task(event.wait()) for event in (stop, link.closed)]
            try:
                await asyncio.wait(
                    {waiting, *aborts}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                for task in aborts:
                    task.cancel()
        self._check_ai(link, stop)

    async def _wait_approval(
        self, link: _Link, stop: asyncio.Event, summary: str, detail: str
    ) -> None:
        request = asyncio.ensure_future(self._request_approval(self, summary, detail))
        request.add_done_callback(_consume_result)
        try:
            await self._guard(link, stop, request)
        finally:
            request.cancel()
        await request

    def _may_answer_prompt(self) -> bool:
        answered = self._answered_at > self._received_at  # the device has not reacted yet
        return self._password_expected() and not answered and not self.human_line_pending

    def _ai_must_wait(self, prompt: int | None) -> bool:
        """`prompt` is the value of _answers when the AI input was meant for a password prompt."""
        if self.human_line_pending or self._answer_settling():
            return True
        return prompt != self._answers and self._password_expected()

    def _answer_settling(self) -> bool:
        """A password was just entered and the device has not shown its next prompt yet."""
        now = time.perf_counter()
        if now - self._answered_at > _ANSWER_TIMEOUT:
            return False
        return now - self._received_at < _ANSWER_QUIET or not self.current_line().strip()

    async def _wait_human(
        self, link: _Link, stop: asyncio.Event, prompt: int | None, timeout: float
    ) -> None:
        if timeout > 0:
            idle = asyncio.ensure_future(self._wait_human_idle(prompt))
            try:
                await self._guard(link, stop, idle, timeout)
            finally:
                idle.cancel()
        elif self.human_line_pending:
            raise HongTermError(
                "HUMAN_BUSY", "The user has unfinished input on the command line; wait or ask them"
            )
        else:
            raise HongTermError(
                "HUMAN_BUSY", "A password prompt is open or was just answered; wait or ask the user"
            )

    async def _wait_human_idle(self, prompt: int | None) -> None:
        await self._human_idle.wait()
        while self._ai_must_wait(prompt):
            await asyncio.sleep(_POLL)

    def _start_write(
        self, link: _Link, data: bytes, source: Source, touches_line: bool = False
    ) -> asyncio.Future[int]:
        """Takes over the gate. A started write finishes even if its caller is cancelled."""
        task = asyncio.create_task(self._write(link, data, source))
        task.add_done_callback(_consume_result)
        link.write_task = task
        link.write_source = source
        link.write_stopped = False
        # Not in _write(): a task cancelled before its first step never runs its body.
        task.add_done_callback(lambda _: self._write_finished(link, touches_line))
        return asyncio.shield(task)

    def _write_finished(self, link: _Link, touches_line: bool) -> None:
        link.write_task = None
        link.write_source = None
        self._human_writes -= touches_line
        self._update_human_line()  # before the next writer looks at it
        self._gate.release()

    async def _write(self, link: _Link, data: bytes, source: Source) -> int:
        assert link.connection is not None
        if link.write_stopped:
            raise HongTermError("AI_STOPPED", "The user stopped AI access to this session")
        started = time.perf_counter()
        hidden = self._hidden_length(data, source)
        if source is not Source.SYSTEM:
            self._echo.sent(data[hidden:], source, time.monotonic())
        try:
            await link.connection.write(data)
        except asyncio.CancelledError:
            if not link.closed.is_set():
                raise
            raise self._write_failed(
                link, data, source, "the connection closed during the write"
            ) from None
        except Exception as exc:
            raise self._write_failed(link, data, source, _reason(exc)) from exc
        if source is Source.HUMAN and self._reaches_line(link):
            self._line.feed(data)
        return self._publish_sent(link, data, hidden, source, started)

    def _reaches_line(self, link: _Link) -> bool:
        """Whether text sent over `link` can be on the command line that is used from now on."""
        return self._link is link or self._remote_stays

    def _write_failed(
        self, link: _Link, data: bytes, source: Source, reason: str
    ) -> HongTermError:
        # Part of the text may have arrived, so the line cannot be assumed empty.
        hint = ""
        if (
            source is not Source.SYSTEM
            and self._reaches_line(link)
            and self._line.would_touch(data)
        ):
            self._line.pending = True
            if source is Source.AI:
                hint = ". Part of it may be on the command line; press Ctrl-C to clear it"
        self._event(f"{source} input was not sent completely: {reason}{hint}", error=True)
        if link.write_stopped:
            return HongTermError("AI_STOPPED", f"The user stopped AI during the write: {reason}")
        return HongTermError("WRITE_FAILED", f"Write failed: {reason}")

    def _hidden_length(self, data: bytes, source: Source) -> int:
        """How many leading bytes answer a password prompt and must not be recorded."""
        if source is Source.SYSTEM:
            return 0
        if source is Source.HUMAN:
            # Everything, because one paste can answer several prompts: `passwd` asks twice.
            return len(data) if self._hidden is not None or self._password_expected() else 0
        # Stricter for AI, whose commands must stay on record when the prompt is gone.
        continued = self._hidden is not None and self._hidden[1] is Source.AI
        if not continued and not self._at_password_prompt():
            return 0
        end = _HIDDEN_END.search(data)
        return end.end() if end else len(data)

    def _publish_sent(
        self, link: _Link, data: bytes, hidden: int, source: Source, started: float
    ) -> int:
        seq = 0
        if hidden:
            # One event per answer: an event per key would reveal the length.
            if self._hidden is None or self._hidden[1] is not source:
                event = self.stream.publish(
                    source, Direction.TX, message=HIDDEN_INPUT, sensitive=True
                )
                self._hidden = (event.seq, source)
            seq = self._hidden[0]
            if _HIDDEN_END.search(data[:hidden]):
                self._hidden = None
                self._answers += 1
                self._answered_at = started
            elif self._link is not link or data.endswith(b"\x15"):
                self._hidden = None
        if hidden < len(data):
            seq = self.stream.publish(source, Direction.TX, data[hidden:]).seq
        if source is not Source.SYSTEM and _HIDDEN_END.search(data):
            self._prompt_lines = None
        if source is Source.HUMAN:
            self.last_human_seq = seq
        return seq

    async def resize(self, cols: int, rows: int) -> None:
        """Remembered while disconnected and applied on the next connect."""
        self._size = (cols, rows)
        if self._link is not None and self.state is SessionState.CONNECTED:
            await self._apply_size(self._link)

    async def _apply_size(self, link: _Link) -> None:
        if self._size is None or link.connection is None:
            return
        try:
            await link.connection.resize(*self._size)
        except Exception:
            logger.warning("Resizing session %s failed", self.id, exc_info=True)

    async def send_break(self) -> None:
        link = self._require_link()
        ticket = self._gate.request()
        try:
            await ticket
            self._check_link(link)
            assert link.connection is not None
            await link.connection.send_break()
        except NotImplementedError:
            raise HongTermError(
                "INVALID_ARGUMENT", "This connection type does not support BREAK"
            ) from None
        finally:
            self._gate.abandon(ticket)
        self._event("BREAK sent")

    # ---- human line and AI permissions

    @property
    def human_line_pending(self) -> bool:
        return self._line.pending or self._human_writes > 0

    def reset_human_line(self) -> None:
        self._line.reset()
        self._hidden = None  # the next key opens it again if the prompt is still there
        self._update_human_line()

    def _update_human_line(self) -> None:
        pending = self.human_line_pending
        if pending is not self._human_idle.is_set():
            return
        if pending:
            self._human_idle.clear()
        else:
            self._human_idle.set()
        self._notify("human_line", self)

    @property
    def ai_stopped(self) -> bool:
        return self._ai_stop.is_set()

    @property
    def ai_stop_event(self) -> asyncio.Event:
        """Replaced by resume_ai(): whoever already waits on it stays stopped."""
        return self._ai_stop

    def set_ai_mode(self, mode: AiMode) -> None:
        mode = AiMode(mode)
        if mode is self.ai_mode:
            return
        self.ai_mode = mode
        self._event(f"AI mode: {mode}")
        self._notify("ai_mode", self)

    def stop_ai(self) -> None:
        if self.ai_stopped:
            return
        self._ai_stop.set()
        self._event("AI stopped by the user")
        link = self._link
        if link is not None and link.write_source is Source.AI and link.connection is not None:
            link.write_stopped = True
            link.connection.abort_write()
        self._notify("ai_mode", self)

    def resume_ai(self) -> None:
        if not self.ai_stopped:
            return
        self._ai_stop = asyncio.Event()
        self._event("AI resumed by the user")
        self._notify("ai_mode", self)

    # ---- helpers

    @property
    def _remote_stays(self) -> bool:
        """The device, or the console server in front of it, does not notice a reconnect, so a
        half-typed line and a password prompt are still there. SSH and the demo start afresh."""
        return isinstance(self.config, SerialConfig | TelnetConfig)

    def _reset_input(self) -> None:
        self._echo.clear()
        if self._remote_stays:
            if self._hidden is not None or self._at_password_prompt():
                self._prompt_lines = 0
            self._hidden = None
        else:
            self._prompt_lines = None
            self._answered_at = float("-inf")
            self.reset_human_line()

    def _set_state(self, state: SessionState) -> None:
        if state is not self.state:
            self.state = state
            self._notify("session_state", self)

    def _event(self, message: str, *, error: bool = False) -> None:
        self.stream.publish(Source.SYSTEM, Direction.EVENT, message=message, error=error)


def visible(data: bytes) -> str:
    """Exact, unambiguous text form: anything that would not show is a backslash escape."""
    text = data.decode("utf-8", "surrogateescape")
    return "".join(_visible_char(char) for char in text)


def _visible_char(char: str) -> str:
    if char == "\\":
        return "\\\\"
    if char.isprintable() and not _BLANK.match(char):
        return char
    if "\udc80" <= char <= "\udcff":  # a byte that is not valid UTF-8
        return f"\\x{ord(char) - 0xDC00:02x}"
    return char.encode("unicode_escape").decode("ascii")


def _reason(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


def _consume_result(task: asyncio.Future[object]) -> None:
    """The caller may be gone; its error was already published or no longer matters."""
    if not task.cancelled():
        task.exception()


def _is_password_prompt(line: str) -> bool:
    return (
        _PASSWORD_PROMPT.search(line[-_PROMPT_CHARS:]) is not None
        and not _SHELL_PROMPT.match(line)
        and not _LOGIN_PROMPT.search(line)
    )


def _render_line(data: bytes) -> str:
    """The text after the last newline as a terminal would show it."""
    line = data[data.rfind(b"\n") + 1 :]
    # NUL stands for "erase to end of line" once the escapes are gone.
    line = strip_escapes(_ERASE_TO_END.sub(b"\0", line.replace(b"\0", b"")))
    cells: list[str] = []
    column = 0
    for char in line.decode("utf-8", "replace"):
        if char == "\r":
            column = 0
        elif char == "\b":
            column = max(column - 1, 0)
        elif char == "\0":
            del cells[column:]
        elif char >= " " or char == "\t":
            cells[column : column + 1] = [char]
            column += 1
    return "".join(cells)
