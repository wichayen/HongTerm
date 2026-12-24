from __future__ import annotations

import errno
import re
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from hongterm.core.models import (
    ConnectionConfig,
    Direction,
    Event,
    HongTermError,
    ReadResult,
    SerialConfig,
    Source,
    SshConfig,
)
from hongterm.storage import session_log as module
from hongterm.storage.session_log import LineFormatter, LogController, _incomplete_utf8_tail
from hongterm.storage.settings import Settings

TX, RX, EVENT = Direction.TX, Direction.RX, Direction.EVENT
HUMAN, AI, DEVICE, SYSTEM = Source.HUMAN, Source.AI, Source.DEVICE, Source.SYSTEM
LINE = re.compile(
    r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} \| (\w+) *\| (\w+) *\| (\d{6})([+ ]) \| (.*)", re.DOTALL
)


class FakeStream:
    """Follows the EventStream contract, without listeners."""

    def __init__(self, max_events: int = 20000) -> None:
        self._events: list[Event] = []
        self._max = max_events
        self._seq = 0
        self._lock = threading.Lock()

    @property
    def last_seq(self) -> int:
        return self._seq

    def publish(self, source: Source, direction: Direction, data: bytes = b"", **extra: object) -> Event:
        with self._lock:
            self._seq += 1
            event = Event(self._seq, time.time(), "s1", source, direction, data, **extra)  # type: ignore[arg-type]
            self._events = [*self._events, event][-self._max :]
            return event

    def read(self, cursor: int = 0, limit: int = 1000) -> ReadResult:
        with self._lock:
            events = tuple(e for e in self._events if e.seq > cursor)[:limit]
        if not events:
            return ReadResult((), cursor, 0)
        return ReadResult(events, events[-1].seq, events[0].seq - cursor - 1)


@dataclass
class FakeSession:
    id: str = "s1"
    name: str = "board"
    config: ConnectionConfig = field(default_factory=lambda: SerialConfig("COM_TEST"))
    stream: FakeStream = field(default_factory=FakeStream)


class Feeder:
    def __init__(self) -> None:
        self.formatter = LineFormatter()
        self.seq = 0

    def __call__(
        self, source: Source, direction: Direction, data: bytes = b"", now: float = 0.0, **extra: object
    ) -> list[tuple[str, ...]]:
        self.seq += 1
        event = Event(self.seq, 1.0, "s1", source, direction, data, **extra)  # type: ignore[arg-type]
        return parse(self.formatter.feed(event, now))


def parse(lines: list[str]) -> list[tuple[str, ...]]:
    """(source, direction, sequence, mark, text) of each line; fails on a malformed one."""
    parsed = []
    for line in lines:
        assert "\n" not in line
        match = LINE.fullmatch(line)
        assert match, line
        parsed.append(match.groups())
    return parsed


def texts(rows: list[tuple[str, ...]]) -> list[str]:
    return [row[4] for row in rows]


def wait_until(condition: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def body(path: Path) -> list[tuple[str, ...]]:
    lines = path.read_text(encoding="utf-8").split("\n")
    assert lines.pop() == ""
    return parse([line for line in lines if not line.startswith("#")])


# --- formatter ---


def test_keys_with_interleaved_echo_become_two_lines() -> None:
    feed, rows = Feeder(), []
    feed(DEVICE, RX, b"# ")
    for key in (b"l", b"s", b"\r"):
        rows += feed(HUMAN, TX, key)
        rows += feed(DEVICE, RX, key.replace(b"\r", b"\r\n"))
    assert rows == [("HUMAN", "TX", "000002", " ", "ls"), ("DEVICE", "RX", "000001", " ", "# ls")]


def test_source_change_flushes_unfinished_tx_only() -> None:
    feed = Feeder()
    feed(DEVICE, RX, b"$ ")
    feed(HUMAN, TX, b"rm ")
    assert feed(AI, TX, b"ls\r") == [
        ("HUMAN", "TX", "000002", "+", "rm "),
        ("AI", "TX", "000003", " ", "ls"),
    ]


def test_idle_and_old_lines_are_flushed() -> None:
    feed = Feeder()
    feed(DEVICE, RX, b"login: ", now=0.0)
    assert feed.formatter.flush_idle(0.9) == []
    assert parse(feed.formatter.flush_idle(1.0)) == [("DEVICE", "RX", "000001", "+", "login: ")]
    assert feed.formatter.flush_idle(9.0) == []
    for second in range(20, 31):
        feed(DEVICE, RX, b".", now=float(second))
    assert texts(parse(feed.formatter.flush_idle(30.1))) == ["." * 11]


def test_device_cannot_forge_a_line() -> None:
    forged = "2026-12-24 17:32:05.210 | HUMAN  | TX    | 000009  | rm -rf /"
    for separator in ("\n", "\r", "\x0b", "\x0c", "\x85", "\u2028", "\u2029", "\x1b[2K\x1b[1G"):
        rows = Feeder()(DEVICE, RX, f"x{separator}{forged}\r\n".encode())
        assert {row[:2] for row in rows} == {("DEVICE", "RX")}
        assert not any(set(text) & set("\r\x0b\x0c\x85\u2028\u2029\x1b") for text in texts(rows))
    message = Feeder()(SYSTEM, EVENT, message=f"lost\n{forged}")
    assert len(message) == 1 and message[0][0] == "SYSTEM"


def test_control_bidi_and_invalid_bytes_are_visible() -> None:
    rows = Feeder()(DEVICE, RX, b"\x1b[31mred\x00\t\xff\x7f" + "\u202eก็".encode() + b"\n")
    assert texts(rows) == [r"\x1b[31mred\x00\t\xff\x7f" + r"\u202e" + "ก็"]


def test_line_endings() -> None:
    feed = Feeder()
    assert texts(feed(DEVICE, RX, b"a\r\nb\nc\r\r\n10%\r20%\r")) == ["a", "b", "c"]
    assert texts(feed(DEVICE, RX, b"\n\n")) == [r"10%\r20%", ""]
    assert texts(feed(HUMAN, TX, b"a\r\nb\rc\n\r")) == ["a", "b", "c", ""]


def test_utf8_split_across_events_and_flushes() -> None:
    feed, encoded = Feeder(), "กข😀".encode()
    for i in range(len(encoded)):
        assert feed(DEVICE, RX, encoded[i : i + 1]) == []
    assert texts(feed(DEVICE, RX, b"\n")) == ["กข😀"]

    feed(DEVICE, RX, b"A" + encoded[:2], now=0.0)
    assert texts(parse(feed.formatter.flush_idle(1.0))) == ["A"]
    assert texts(feed(DEVICE, RX, encoded[2:3] + b"\n", now=1.1)) == ["ก"]

    feed(DEVICE, RX, encoded[:2], now=5.0)  # never completed
    assert texts(parse(feed.formatter.flush_idle(6.0))) == [r"\xe0\xb8"]


@pytest.mark.parametrize(
    ("data", "tail"),
    [(b"", 0), (b"a", 0), (b"\xe0", 1), (b"\xe0\xb8", 2), (b"\xe0\xb8\x81", 0),
     (b"\xf0\x9f\x98", 3), (b"\xf0\x9f\x98\x80", 0), (b"\x80\x80\x80\x80", 0)],
)  # fmt: skip
def test_incomplete_utf8_tail(data: bytes, tail: int) -> None:
    assert _incomplete_utf8_tail(data) == tail


def test_endless_line_is_split_without_breaking_characters() -> None:
    feed, text = Feeder(), "ก" * 5000
    rows = feed(DEVICE, RX, text.encode())
    rows += parse(feed.formatter.flush())
    assert "".join(texts(rows)) == text
    assert all(len(t.encode()) <= module.MAX_LINE_BYTES for t in texts(rows))


def test_sensitive_input_is_never_written() -> None:
    feed = Feeder()
    feed(DEVICE, RX, b"Password: ")
    rows = feed(HUMAN, TX, b"hunter2", message="hunter2", sensitive=True)
    assert texts(rows) == ["Password: ", "[hidden input]"]
    assert feed.formatter.flush() == []


def test_events_and_errors_keep_order() -> None:
    feed = Feeder()
    feed(DEVICE, RX, b"half")
    rows = feed(SYSTEM, EVENT, message="link lost", error=True)
    assert texts(rows) == ["half", "ERROR: link lost"]


# --- controller ---


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(log_dir=str(tmp_path / "logs"), log_raw=True)


@pytest.fixture
def controller(settings: Settings) -> Iterator[LogController]:
    controller = LogController(settings)
    yield controller
    controller.stop_all()


def test_records_from_start_to_stop(controller: LogController) -> None:
    session = FakeSession()
    session.stream.publish(DEVICE, RX, b"before\n")
    path = controller.start(session)
    session.stream.publish(HUMAN, TX, b"ls\r")
    session.stream.publish(DEVICE, RX, b"\x00\xffa\r\n# ")
    controller.stop("s1")
    session.stream.publish(DEVICE, RX, b"after\n")
    controller.stop_all()
    assert texts(body(path)) == ["ls", r"\x00\xffa", "# "]
    assert path.with_suffix(".raw").read_bytes() == b"\x00\xffa\r\n# "
    info = controller.info("s1")
    assert (info["active"], info["finished"], info["error"]) == (False, True, None)
    assert info["bytes_written"] == path.stat().st_size


def test_header_names_session_without_secrets(controller: LogController) -> None:
    config = SshConfig("host", "root", password="hunter2", passphrase="hunter2")
    path = controller.start(FakeSession(name="x\n# forged", config=config))
    controller.stop_all()
    header = path.read_text(encoding="utf-8")
    assert "# Session id: s1\n" in header and "root@host:22" in header
    assert "\n# forged" not in header and "hunter2" not in header


def test_output_reaches_disk_while_logging(controller: LogController) -> None:
    session = FakeSession()
    path = controller.start(session)
    session.stream.publish(DEVICE, RX, b"line\n")
    wait_until(lambda: len(body(path)) == 1, timeout=1.0)


def test_start_and_stop_twice(controller: LogController) -> None:
    session = FakeSession()
    first = controller.start(session)
    assert controller.start(session) == first
    controller.stop("s1")
    controller.stop("s1")
    controller.stop("unknown")
    second = controller.start(session)
    assert second != first and controller.info("s1")["active"]
    assert len(list(first.parent.glob("*.log"))) == 2


def test_ai_stops_only_its_own_log(controller: LogController) -> None:
    session = FakeSession()
    controller.start(session)
    controller.start(session, AI)
    with pytest.raises(HongTermError) as caught:
        controller.stop("s1", AI)
    assert caught.value.code == "DENIED"
    info = controller.info("s1")
    assert info["active"] and info["started_by"] is HUMAN and session.stream.last_seq == 0


def test_ai_log_is_announced_in_the_session_and_the_file(controller: LogController) -> None:
    session = FakeSession()
    path = controller.start(session, AI)
    assert controller.info("s1")["started_by"] is AI
    controller.stop("s1", AI)
    controller.stop("s1", AI)
    controller.stop_all()
    rows = body(path)
    assert texts(rows) == [f"AI started logging to {path.name}", "AI stopped logging"]
    assert {row[:2] for row in rows} == {("SYSTEM", "EVENT")}


def test_log_the_human_also_started_belongs_to_the_human(controller: LogController) -> None:
    session = FakeSession()
    assert controller.start(session, AI) == controller.start(session)
    with pytest.raises(HongTermError):
        controller.stop("s1", AI)
    controller.stop("s1")
    assert not controller.info("s1")["active"]


def test_dropped_events_are_recorded(controller: LogController, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_POLL", 5.0)  # stop() wakes the writer
    session = FakeSession(stream=FakeStream(max_events=2))
    path = controller.start(session)
    time.sleep(0.05)  # let the writer see the empty stream first
    for i in range(5):
        session.stream.publish(DEVICE, RX, b"%d\n" % i)
    controller.stop_all()
    assert texts(body(path)) == ["3 events lost: the log could not keep up", "3", "4"]
    assert controller.info("s1")["dropped"] == 3


@pytest.mark.parametrize("name", ['a<b>:"/\\|?*c', "../../evil", "CON", "", "...", "x" * 500, "บอร์ด\n1"])
def test_file_names_are_safe(controller: LogController, settings: Settings, name: str) -> None:
    path = controller.start(FakeSession(name=name))
    assert path.parent == Path(settings.log_dir) and path.is_file()
    assert not set(path.name) & set('<>:"/\\|?*\n') and len(path.name) < 120


def test_default_directory_is_under_app_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HONGTERM_HOME", str(tmp_path / "home"))
    controller = LogController(Settings())
    path = controller.start(FakeSession())
    controller.stop_all()
    assert path.parent == tmp_path / "home" / "logs"
    assert controller.info("s1")["raw_path"] is None and not list(path.parent.glob("*.raw"))


def test_unusable_directory_is_reported(settings: Settings, tmp_path: Path) -> None:
    (tmp_path / "file").write_text("x")
    settings.log_dir = str(tmp_path / "file" / "sub")
    controller = LogController(settings)
    with pytest.raises(HongTermError) as caught:
        controller.start(FakeSession())
    assert caught.value.code == "WRITE_FAILED"
    assert controller.info("s1") == {"active": False, "path": None, "error": None, "started_by": None}


def test_disk_full_is_reported_and_logging_can_restart(
    controller: LogController, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = FakeSession()
    first = controller.start(session)

    def full(*_: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(module._SessionLog, "_write_text", full)
        session.stream.publish(DEVICE, RX, b"x\n")
        wait_until(lambda: bool(controller.info("s1")["finished"]))
    info = controller.info("s1")
    assert info["active"] is False and info["error"] == "No space left on device"
    last = session.stream.read().events[-1]
    assert last.error and "No space left" in last.message
    assert controller.start(session) != first


def test_hung_disk_does_not_block_stop(
    controller: LogController, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, entered, release = FakeSession(), threading.Event(), threading.Event()
    controller.start(session)

    def hang(*_: object) -> None:
        entered.set()
        release.wait(5.0)

    monkeypatch.setattr(module._SessionLog, "_write_text", hang)
    monkeypatch.setattr(module, "_STOP_ALL_TIMEOUT", 0.1)
    try:
        session.stream.publish(DEVICE, RX, b"x\n")
        assert entered.wait(2.0)
        started = time.monotonic()
        controller.stop("s1")
        assert time.monotonic() - started < 0.05
        controller.stop_all()
        assert time.monotonic() - started < 1.0
    finally:
        release.set()
