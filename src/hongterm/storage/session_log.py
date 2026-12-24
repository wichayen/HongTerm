"""Session log files: one writer thread per logged session, reading the stream with its own cursor."""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Protocol

from hongterm.core.models import (
    ConnectionConfig,
    Direction,
    Event,
    HongTermError,
    ReadResult,
    Source,
    describe,
)
from hongterm.storage.settings import Settings, app_dir

logger = logging.getLogger(__name__)

IDLE_FLUSH = 1.0  # an unfinished line is written after this much silence
MAX_LINE_AGE = 10.0  # ... or this long after it began, for output that never ends a line
MAX_LINE_BYTES = 4096
FILE_FLUSH = 1.0
_POLL = 0.1
_BATCH = 1000
_STOP_ALL_TIMEOUT = 3.0
_MAX_NAME = 60
_FORBIDDEN_IN_NAME = frozenset('<>:"/\\|?*')


class _Stream(Protocol):
    @property
    def last_seq(self) -> int: ...
    def read(self, cursor: int = 0, limit: int = 1000) -> ReadResult: ...
    def publish(
        self, source: Source, direction: Direction, data: bytes = b"", *, message: str = "", error: bool = False
    ) -> Event: ...


class LoggedSession(Protocol):
    """The part of `Session` used here; all of it is safe to read from any thread."""

    @property
    def id(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def config(self) -> ConnectionConfig: ...
    @property
    def stream(self) -> _Stream: ...


def escape_text(text: str) -> str:
    """Make every control, bidi and line-separator character visible, so text stays on one line."""
    if text.isprintable():
        return text
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def _escape_bytes(data: bytes) -> str:
    return escape_text(data.decode("utf-8", errors="backslashreplace"))


def _incomplete_utf8_tail(data: bytes) -> int:
    """Number of trailing bytes that begin a UTF-8 character but do not finish it."""
    for back in range(1, min(3, len(data)) + 1):
        byte = data[-back]
        if byte & 0xC0 == 0x80:
            continue
        needed = 4 if byte >= 0xF0 else 3 if byte >= 0xE0 else 2 if byte >= 0xC0 else 1
        return back if needed > back else 0
    return 0


@dataclass(slots=True)
class _Pending:
    """An unfinished line."""

    timestamp: float
    seq: int
    started: float
    updated: float
    data: bytearray = field(default_factory=bytearray)


class LineFormatter:
    """Turns events into log lines. Pure: the monotonic clock is passed in.

    TX and RX are assembled separately, because the echo of each typed key arrives between keys.
    """

    def __init__(self) -> None:
        self._pending: dict[tuple[Source, Direction], _Pending] = {}

    def feed(self, event: Event, now: float) -> list[str]:
        if event.sensitive:
            # Never look at data or message: the marker must not depend on the publisher.
            return self.flush() + [_line(event, "[hidden input]")]
        if event.direction is Direction.EVENT:
            text = f"ERROR: {event.message}" if event.error else event.message
            return self.flush() + [_line(event, escape_text(text))]
        lines: list[str] = []
        if event.direction is Direction.TX:
            for key in [k for k in self._pending if k[1] is Direction.TX and k[0] is not event.source]:
                lines += self._flush_key(key)
        return lines + self._assemble(event, now)

    def dropped(self, count: int, next_seq: int, timestamp: float) -> list[str]:
        lines = self.flush()
        text = f"{count} events lost: the log could not keep up"
        return lines + [_format(timestamp, Source.SYSTEM, Direction.EVENT, next_seq, text)]

    def flush_idle(self, now: float) -> list[str]:
        lines: list[str] = []
        for key, pending in list(self._pending.items()):
            if now - pending.updated >= IDLE_FLUSH or now - pending.started >= MAX_LINE_AGE:
                lines += self._flush_key(key, now=now)
        return lines

    def flush(self) -> list[str]:
        """Write out everything, including a cut UTF-8 character."""
        return [line for key in list(self._pending) for line in self._flush_key(key)]

    def _assemble(self, event: Event, now: float) -> list[str]:
        key = (event.source, event.direction)
        data = event.data
        is_tx = event.direction is Direction.TX
        if is_tx:
            data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        lines: list[str] = []
        *finished, rest = data.split(b"\n")
        for part in finished:
            lines += self._append(key, event, part, now)
            pending = self._pending.pop(key, None)
            body = bytes(pending.data) if pending else b""
            stamp, seq = (pending.timestamp, pending.seq) if pending else (event.timestamp, event.seq)
            # A device ends lines with CR LF, sometimes CR CR LF. A CR elsewhere stays visible.
            lines.append(_format(stamp, *key, seq, _escape_bytes(body if is_tx else body.rstrip(b"\r"))))
        return lines + self._append(key, event, rest, now)

    def _append(
        self, key: tuple[Source, Direction], event: Event, data: bytes, now: float
    ) -> list[str]:
        lines: list[str] = []
        while data:
            pending = self._pending.get(key)
            if pending is None:
                pending = self._pending[key] = _Pending(event.timestamp, event.seq, now, now)
            room = MAX_LINE_BYTES - len(pending.data)
            pending.data += data[:room]
            pending.updated = now
            data = data[room:]
            if len(pending.data) >= MAX_LINE_BYTES:
                lines += self._flush_key(key, now=now)
        return lines

    def _flush_key(self, key: tuple[Source, Direction], *, now: float | None = None) -> list[str]:
        """Write an unfinished line. With `now`, the start of a cut UTF-8 character waits."""
        pending = self._pending.pop(key)
        tail = _incomplete_utf8_tail(pending.data)
        if now is not None and 0 < tail < len(pending.data):
            self._pending[key] = _Pending(
                pending.timestamp, pending.seq, now, now, pending.data[-tail:]
            )
            del pending.data[-tail:]
        text = _escape_bytes(bytes(pending.data))
        return [_format(pending.timestamp, *key, pending.seq, text, unfinished=True)]


def _line(event: Event, text: str) -> str:
    return _format(event.timestamp, event.source, event.direction, event.seq, text)


def _format(
    timestamp: float, source: Source, direction: Direction, seq: int, text: str, *, unfinished: bool = False
) -> str:
    stamp = datetime.fromtimestamp(timestamp).isoformat(sep=" ", timespec="milliseconds")
    # The marker sits before the text, where device output cannot imitate it.
    mark = "+" if unfinished else " "
    return f"{stamp} | {source:<6} | {direction:<5} | {seq:06d}{mark} | {text}"


def _header(session: LoggedSession) -> str:
    started = datetime.now().astimezone().isoformat(sep=" ", timespec="seconds")
    return "\n".join(
        (
            "# HongTerm session log",
            f"# Session:    {escape_text(session.name)}",
            f"# Session id: {escape_text(session.id)}",
            f"# Connection: {escape_text(describe(session.config))}",
            f"# Started:    {started}",
            "# Columns:    local time | source | direction | sequence | text",
            "# Time and sequence belong to the first byte of the line. '+' after the sequence means",
            "# no line end was seen yet. Control characters are written as escapes such as \\x1b.",
            "",
        )
    )


def _safe_name(name: str) -> str:
    cleaned = "".join(c if c.isprintable() and c not in _FORBIDDEN_IN_NAME else "_" for c in name)
    return cleaned.replace(" ", "_")[:_MAX_NAME].strip("._") or "session"


def _log_directory(configured: str) -> Path:
    if not configured.strip():
        return app_dir() / "logs"
    path = Path(os.path.expandvars(configured.strip())).expanduser()
    return path if path.is_absolute() else app_dir() / path


def _open_unique(directory: Path, stem: str, *, raw: bool) -> tuple[Path, BinaryIO, BinaryIO | None]:
    """Create the log (and raw) file; existing files are never touched."""
    directory.mkdir(parents=True, exist_ok=True)
    number = 1
    while True:
        path = directory / (f"{stem}.log" if number == 1 else f"{stem}-{number}.log")
        number += 1
        try:
            text_file = path.open("xb")
        except FileExistsError:
            continue
        if not raw:
            return path, text_file, None
        try:
            return path, text_file, path.with_suffix(".raw").open("xb")
        except OSError as exc:
            text_file.close()
            path.unlink(missing_ok=True)
            if not isinstance(exc, FileExistsError):
                raise


class _SessionLog:
    """One log file and the thread that writes it."""

    def __init__(self, session: LoggedSession, directory: Path, *, raw: bool, started_by: Source) -> None:
        self._stream = session.stream
        self._cursor = session.stream.last_seq
        self._end: int | None = None  # last sequence number to write, set by stop()
        self._stop = threading.Event()
        self._formatter = LineFormatter()
        self._dirty = False
        self._flushed_at = time.monotonic()
        self._files_closed = False
        self.started_at = time.time()
        self.started_by = started_by
        self.bytes_written = 0
        self.dropped = 0
        self.error = ""
        stamp = datetime.fromtimestamp(self.started_at).strftime("%Y%m%d-%H%M%S")
        stem = f"{stamp}_{_safe_name(session.name)}_{_safe_name(session.id)}"
        self.path, self._text, self._raw = _open_unique(directory, stem, raw=raw)
        try:
            self._write_text(_header(session))
            self._text.flush()
        except OSError:
            self._close_files()
            raise
        self._thread = threading.Thread(target=self._run, name=f"log-{session.id}", daemon=True)
        self._thread.start()

    @property
    def active(self) -> bool:
        return not self._stop.is_set() and not self.error

    def stop(self) -> None:
        """Ask the thread to write what was published so far and finish. Does not wait."""
        if not self._stop.is_set():
            self._end = self._stream.last_seq
            self._stop.set()

    def note(self, message: str) -> None:
        """Tell the human, and the log itself, what the AI did with it."""
        self._stream.publish(Source.SYSTEM, Direction.EVENT, message=message)

    def join(self, timeout: float) -> bool:
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def info(self) -> dict[str, object]:
        return {
            "active": self.active,
            "finished": not self._thread.is_alive(),
            "path": str(self.path),
            "raw_path": str(self.path.with_suffix(".raw")) if self._raw else None,
            "started_at": self.started_at,
            "started_by": self.started_by,
            "bytes_written": self.bytes_written,
            "dropped": self.dropped,
            "error": self.error or None,
        }

    def _run(self) -> None:
        try:
            while self._step():
                pass
            self._write_lines(self._formatter.flush())
            self._flush_files()
        except OSError as exc:
            self._fail(exc.strerror or type(exc).__name__)
        except Exception as exc:
            logger.exception("Session log writer failed")
            self._fail(type(exc).__name__)
        finally:
            self._close_files()

    def _step(self) -> bool:
        """Write one batch. Return False when everything up to the stop point is written."""
        stopping = self._stop.is_set()
        result = self._stream.read(self._cursor, _BATCH)
        self._write_batch(result)
        now = time.monotonic()
        self._write_lines(self._formatter.flush_idle(now))
        if self._dirty and (not result.events or now - self._flushed_at >= FILE_FLUSH):
            self._flush_files()
        if stopping:
            return bool(result.events) and not self._reached_end()
        if not result.events:
            self._stop.wait(_POLL)
        return True

    def _reached_end(self) -> bool:
        return self._end is not None and self._cursor >= self._end

    def _write_batch(self, result: ReadResult) -> None:
        if result.dropped:
            self.dropped += result.dropped
            seq = result.events[0].seq if result.events else result.next_seq
            stamp = result.events[0].timestamp if result.events else time.time()
            self._write_lines(self._formatter.dropped(result.dropped, seq, stamp))
        now = time.monotonic()
        for event in result.events:
            if self._end is not None and event.seq > self._end:
                break
            self._write_lines(self._formatter.feed(event, now))
            if self._raw and event.direction is Direction.RX:
                self._raw.write(event.data)
                self._dirty = True
        self._cursor = result.next_seq

    def _write_lines(self, lines: list[str]) -> None:
        if lines:
            self._write_text("\n".join(lines) + "\n")

    def _write_text(self, text: str) -> None:
        self.bytes_written += self._text.write(text.encode("utf-8", errors="backslashreplace"))
        self._dirty = True

    def _flush_files(self) -> None:
        self._text.flush()
        if self._raw:
            self._raw.flush()
        self._dirty = False
        self._flushed_at = time.monotonic()

    def _close_files(self) -> None:
        for file in (self._text, self._raw):
            if file is not None:
                # After a failed write, close() tries to write the same buffer again.
                with contextlib.suppress(OSError):
                    file.close()

    def _fail(self, reason: str) -> None:
        self.error = reason
        logger.warning("Logging to %s stopped: %s", self.path, reason)
        try:
            self._stream.publish(
                Source.SYSTEM, Direction.EVENT, message=f"Logging stopped: {reason}", error=True
            )
        except Exception:
            logger.exception("Cannot report the logging failure in the session")


class LogController:
    """Starts and stops session logs. Thread-safe.

    `start` creates the file in the calling thread, so a bad directory is reported at once;
    all later file access happens in the writer thread.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._logs: dict[str, _SessionLog] = {}  # the latest log of each session

    def start(self, session: LoggedSession, source: Source = Source.HUMAN) -> Path:
        """Return the log path; when already logging, the current one.

        Records events published from now on. Raises HongTermError when the file cannot be created.
        """
        with self._lock:
            current = self._logs.get(session.id)
            if current is not None and current.active:
                if source is Source.HUMAN:
                    current.started_by = source  # from now on the human relies on it
                return current.path
            directory = _log_directory(self._settings.log_dir)
            try:
                log = _SessionLog(session, directory, raw=self._settings.log_raw, started_by=source)
            except (OSError, ValueError) as exc:
                raise HongTermError(
                    "WRITE_FAILED", f"Cannot create a log file in {directory}: {exc}"
                ) from exc
            self._logs[session.id] = log
        if source is Source.AI:
            log.note(f"AI started logging to {log.path.name}")
        return log.path

    def stop(self, session_id: str, source: Source = Source.HUMAN) -> None:
        """Finish the log in the background; `info()["finished"]` tells when it is complete.

        The AI may stop only a log it started itself, otherwise HongTermError DENIED.
        """
        with self._lock:
            log = self._logs.get(session_id)
        if log is None or not log.active:
            return
        if source is Source.AI:
            if log.started_by is not Source.AI:
                raise HongTermError("DENIED", "The human started this log; only they can stop it.")
            log.note("AI stopped logging")
        log.stop()

    def info(self, session_id: str) -> dict[str, object]:
        """Status of the current or latest log. `active` is False when there is none."""
        with self._lock:
            log = self._logs.get(session_id)
        if log is None:
            return {"active": False, "path": None, "error": None, "started_by": None}
        return log.info()

    def stop_all(self) -> None:
        """Finish every log, waiting a bounded time. For application exit."""
        with self._lock:
            logs = list(self._logs.values())
        for log in logs:
            log.stop()
        deadline = time.monotonic() + _STOP_ALL_TIMEOUT
        for log in logs:
            if not log.join(max(0.0, deadline - time.monotonic())):
                logger.warning("The log %s was not finished in time", log.path)
