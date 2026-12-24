import asyncio
import time

import pytest

from hongterm.connections.base import Connection
from hongterm.connections.fake_board import FakeBoard
from hongterm.core.models import (
    AiMode,
    DemoConfig,
    Direction,
    HongTermError,
    SerialConfig,
    SessionState,
    Source,
    TelnetConfig,
)
from hongterm.core.session import HumanLineTracker, Session, visible


class FakeConnection(Connection):
    """Records writes; `gate` blocks them, `fail` breaks them, `echo` answers during the write."""

    def __init__(self, on_data, on_closed):
        super().__init__(on_data, on_closed)
        self.written: list[bytes] = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.open_gate = asyncio.Event()
        self.open_gate.set()
        self.writing = asyncio.Event()
        self.fail: Exception | None = None
        self.echo = False
        self.active = 0
        self.closed = 0
        self.size = None
        self.aborted = asyncio.Event()
        self.settings = None

    async def open(self):
        await self.open_gate.wait()

    async def write(self, data):
        assert self.active == 0, "overlapping writes"
        self.active += 1
        self.writing.set()
        try:
            if self.echo:
                self.rx(data)
            gate, aborted = (
                asyncio.create_task(event.wait()) for event in (self.gate, self.aborted)
            )
            try:
                await asyncio.wait({gate, aborted}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                gate.cancel()
                aborted.cancel()
            if self.aborted.is_set():
                raise OSError("interrupted after 1 of 3 bytes")
            if self.fail:
                raise self.fail
            self.written.append(data)
        finally:
            self.active -= 1

    async def close(self):
        self.closed += 1

    async def resize(self, cols, rows):
        self.size = (cols, rows)

    async def reconfigure(self, config):
        if self.fail:
            raise self.fail
        self.settings = config

    def rx(self, data: bytes):
        self._on_data(data)

    def lose(self, reason: Exception | None):
        self._on_closed(reason)


class Rig:
    def __init__(self, mode=AiMode.AUTO, prepare=lambda conn: None, config=None):
        self.conns: list[FakeConnection] = []
        self.notes: list[str] = []
        self.approvals: list[tuple[str, str]] = []
        self.answer: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.prepare = prepare
        self.session = Session(
            "s1",
            config or DemoConfig(),
            self.factory,
            ai_mode=mode,
            request_approval=self.approve,
            notify=lambda kind, session: self.notes.append(kind),
        )

    def factory(self, config, on_data, on_closed):
        conn = FakeConnection(on_data, on_closed)
        self.prepare(conn)
        self.conns.append(conn)
        return conn

    async def approve(self, session, summary, detail):
        self.approvals.append((summary, detail))
        if not await self.answer:
            raise HongTermError("DENIED", "no")

    @property
    def conn(self):
        return self.conns[-1]

    def events(self, direction):
        return [e for e in self.session.stream.read().events if e.direction is direction]

    def tx(self):
        return [(e.source, e.data) for e in self.events(Direction.TX)]


async def connected(mode=AiMode.AUTO, config=None) -> Rig:
    rig = Rig(mode, config=config)
    await rig.session.connect()
    return rig


async def settle():
    for _ in range(10):
        await asyncio.sleep(0)


async def fails(awaitable, code: str) -> HongTermError:
    with pytest.raises(HongTermError) as info:
        await asyncio.wait_for(awaitable, 2)
    assert info.value.code == code
    return info.value


def ai(rig: Rig, data=b"ls\r", **kw):
    return asyncio.create_task(rig.session.send_ai(data, summary="run", **kw))


def human(rig: Rig, data: bytes):
    return asyncio.create_task(rig.session.send_human(data))


# ---- human line tracking


@pytest.mark.parametrize(
    ("data", "pending"),
    [
        (b"l", True),
        (b"ls\r", False),
        (b"ls\n", False),
        (b"ls\x03", False),
        (b"ls\x04", True),  # deletes one character at most
        (b"ls\x1b[H\x15", True),  # keeps the text after the cursor
        (b"ls\x15", True),
        (b"\x04\x15", False),
        (b"ls\x15\r", False),
        (b"l\x7f", True),
        (b"\x7f", False),
        (b"ls\rcd", True),
        (b"ls\rcd\r", False),
        (b"\x1b[A", True),
        (b"\x1bOA", True),
        (b"\x1b[C\x1b[D", False),
        (b"\x1b[24;80R", False),
        (b"\x1b[?1;2c\x1b[I", False),
        (b"\x1b[<0;5;5M", False),
        (b"\t", True),
        (b"\x1b[200~a\rb\r\x1b[201~", True),
        (b"\x1b[200~a\x1b[201~\r", False),
        ("ก".encode(), True),
        (b"ls\x16\r", True),  # Ctrl-V makes the next key text
        (b"ls\x16\x03", True),
        (b"\x16\x01", True),
        (b"ls\x16\x16\r", False),
        (b"ls\x16\r\r", False),
        (b"ls\x16\x01\r", False),
    ],
)
def test_human_line(data, pending):
    tracker = HumanLineTracker()
    tracker.feed(data)
    assert tracker.pending is pending


def test_human_paste_split_over_sends():
    tracker = HumanLineTracker()
    for part in (b"\x1b[200~a\r", b"b\r", b"\x1b[201~"):
        tracker.feed(part)
        assert tracker.pending
    tracker.feed(b"\r")
    assert not tracker.pending


async def test_ctrl_v_and_enter_sent_as_separate_keys_leave_the_line_pending():
    rig = await connected()
    for key in (b"x", b"\x16", b"\r"):
        await rig.session.send_human(key)
    assert rig.session.human_line_pending
    await rig.session.send_human(b"\r")
    assert not rig.session.human_line_pending


def test_visible_is_unambiguous():
    assert visible(b"ls\r\x03") == "ls\\r\\x03"
    assert visible(b"a\\r") == "a\\\\r"
    assert visible("a\u2800\u3164\ufe0f".encode()) == "a\\u2800\\u3164\\ufe0f"
    blank = "\u17b4\u17b5\u180f\U0001d159\U00016fe4"
    assert visible(blank.encode()) == "\\u17b4\\u17b5\\u180f\\U0001d159\\U00016fe4"
    assert visible(b"\xff" + "ก\u202e".encode()) == "\\xffก\\u202e"


# ---- lifecycle


async def test_connect_and_disconnect():
    rig = await connected()
    session = rig.session
    assert session.state is SessionState.CONNECTED
    await session.connect()
    assert len(rig.conns) == 1
    await session.disconnect()
    await session.disconnect()
    assert session.state is SessionState.DISCONNECTED
    assert rig.conn.closed == 1
    rig.conn.rx(b"late")
    rig.conn.lose(OSError("late"))
    assert not rig.events(Direction.RX)
    assert session.state is SessionState.DISCONNECTED
    await fails(session.send_human(b"x"), "NOT_CONNECTED")
    await fails(session.send_ai(b"x", summary=""), "NOT_CONNECTED")


async def test_connection_lost_and_remote_close():
    rig = await connected()
    await rig.session.send_human(b"half")
    rig.conn.lose(OSError("unplugged"))
    assert rig.session.state is SessionState.CONNECTION_LOST
    assert not rig.session.human_line_pending
    assert rig.events(Direction.EVENT)[-1].error
    await rig.session.connect()
    assert rig.conns[0].closed == 1  # released before the port is opened again
    rig.conn.lose(None)
    assert rig.session.state is SessionState.DISCONNECTED


@pytest.mark.parametrize(
    ("error", "code"),
    [(HongTermError("HOST_KEY_REJECTED", "x"), "HOST_KEY_REJECTED"), (OSError("x"), "CONNECT_FAILED")],
)
async def test_open_failure(error, code):
    rig = Rig()

    async def broken():
        raise error

    rig.prepare = lambda conn: setattr(conn, "open", broken)
    await fails(rig.session.connect(), code)
    assert rig.session.state is SessionState.DISCONNECTED
    assert rig.conn.closed == 1
    rig.prepare = lambda conn: None
    await rig.session.connect()


async def test_closed_while_opening():
    rig = Rig()

    def prepare(conn):
        async def open_then_lose():
            conn.lose(OSError("gone"))

        conn.open = open_then_lose

    rig.prepare = prepare
    await fails(rig.session.connect(), "CONNECT_FAILED")
    assert rig.session.state is SessionState.DISCONNECTED


async def test_disconnect_aborts_a_pending_open():
    rig = Rig(prepare=lambda conn: conn.open_gate.clear())
    task = asyncio.create_task(rig.session.connect())
    await settle()
    await asyncio.wait_for(rig.session.disconnect(), 1)
    await fails(task, "CONNECT_FAILED")
    assert rig.conn.closed == 1


async def test_cancelled_connect_releases_the_port():
    rig = Rig(prepare=lambda conn: conn.open_gate.clear())
    task = asyncio.create_task(rig.session.connect())
    await settle()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rig.conn.closed == 1
    assert rig.session.state is SessionState.DISCONNECTED


async def test_size_is_remembered_and_break_unsupported():
    rig = Rig()
    await rig.session.resize(100, 30)
    await rig.session.connect()
    assert rig.conn.size == (100, 30)
    await fails(rig.session.send_break(), "INVALID_ARGUMENT")
    await rig.session.send_human(b"x")  # the write queue was released


# ---- writing


async def test_echo_during_write_is_coloured_and_seq_returned():
    rig = await connected()
    rig.conn.echo = True
    seq = await rig.session.send_ai(b"ls\r", summary="")
    (rx,) = rig.events(Direction.RX)
    assert [(s.start, s.end, s.source) for s in rx.spans] == [(0, 3, Source.AI)]
    (tx,) = rig.events(Direction.TX)
    assert (tx.seq, tx.data) == (seq, b"ls\r")


async def test_writes_are_fifo():
    rig = await connected()
    rig.conn.gate.clear()
    tasks = [human(rig, b"\r"), ai(rig, b"1\r"), human(rig, b"\n"), ai(rig, b"2\r")]
    await settle()
    rig.conn.gate.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 2)
    assert rig.conn.written == [b"\r", b"1\r", b"\n", b"2\r"]
    assert [data for _, data in rig.tx()] == rig.conn.written


async def test_failed_write():
    rig = await connected()
    rig.conn.fail = HongTermError("WRITE_FAILED", "cable")
    await fails(rig.session.send_human(b"ls"), "WRITE_FAILED")
    assert rig.session.human_line_pending  # part of it may have arrived
    await fails(rig.session.send_human(b"\r"), "WRITE_FAILED")
    assert rig.session.human_line_pending  # Enter did not arrive
    assert rig.tx() == []
    assert sum(e.error for e in rig.events(Direction.EVENT)) == 2
    rig.conn.fail = None
    await rig.session.send_human(b"\r")
    assert not rig.session.human_line_pending


async def test_cancelled_queued_write_is_not_sent():
    rig = await connected()
    rig.conn.gate.clear()
    first = human(rig, b"a\r")
    await settle()
    queued = [ai(rig, b"no\r"), human(rig, b"no")]
    await settle()
    for task in queued:
        task.cancel()
    await asyncio.gather(*queued, return_exceptions=True)
    rig.conn.gate.set()
    await first
    assert not rig.session.human_line_pending
    await asyncio.wait_for(ai(rig, b"b\r"), 1)
    assert rig.conn.written == [b"a\r", b"b\r"]


async def test_cancelling_a_started_write_still_records_it():
    rig = await connected()
    rig.conn.gate.clear()
    task = human(rig, b"ls")
    await rig.conn.writing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    rig.conn.gate.set()
    await settle()
    assert rig.tx() == [(Source.HUMAN, b"ls")]
    assert rig.session.human_line_pending


@pytest.mark.parametrize("requested", [True, False])
async def test_connection_goes_away_during_a_write(requested):
    rig = await connected()
    rig.conn.gate.clear()  # this write never returns by itself
    writing = human(rig, b"a\r")
    await rig.conn.writing.wait()
    queued = [ai(rig), human(rig, b"b")]
    await settle()
    if requested:
        await asyncio.wait_for(rig.session.disconnect(), 1)
    else:
        rig.conn.lose(OSError("gone"))
    await fails(writing, "WRITE_FAILED")
    for task in queued:
        await fails(task, "NOT_CONNECTED")
    assert not rig.session.human_line_pending
    await rig.session.connect()
    await asyncio.wait_for(ai(rig), 1)
    assert rig.conn.written == [b"ls\r"]


# ---- AI permissions


async def test_ai_waits_for_the_human_line():
    rig = await connected()
    await rig.session.send_human(b"half")
    await fails(rig.session.send_ai(b"x", summary="", wait_human=0), "HUMAN_BUSY")
    await fails(rig.session.send_ai(b"x", summary="", wait_human=0.02), "HUMAN_BUSY")
    task = ai(rig)
    await settle()
    assert rig.conn.written == [b"half"]
    await rig.session.send_human(b"\r")
    await asyncio.wait_for(task, 1)
    assert rig.conn.written == [b"half", b"\r", b"ls\r"]
    assert rig.notes.count("human_line") == 2


async def test_reset_human_line_lets_ai_continue():
    rig = await connected()
    await rig.session.send_human(b"x")
    task = ai(rig)
    await settle()
    rig.session.reset_human_line()
    await asyncio.wait_for(task, 1)


async def test_human_enter_in_flight_does_not_make_ai_fail():
    rig = await connected()
    await rig.session.send_human(b"x")
    rig.conn.gate.clear()
    enter = human(rig, b"\r")
    await settle()
    task = ai(rig)
    await settle()
    assert not task.done()
    rig.conn.gate.set()
    await asyncio.wait_for(asyncio.gather(enter, task), 1)
    assert rig.conn.written[-1] == b"ls\r"


async def test_human_starts_typing_while_ai_waits_for_approval():
    rig = await connected(AiMode.ASK)
    task = ai(rig)
    await settle()
    await rig.session.send_human(b"vi")
    rig.answer.set_result(True)
    await settle()
    assert rig.conn.written == [b"vi"]
    await rig.session.send_human(b"\r")
    await asyncio.wait_for(task, 1)
    assert rig.conn.written == [b"vi", b"\r", b"ls\r"]
    assert rig.approvals == [("run", "ls\\r")]


async def test_human_starts_typing_while_ai_is_queued():
    rig = await connected()
    rig.conn.gate.clear()
    first = ai(rig, b"one\r")
    await settle()
    second = ai(rig, b"two\r")
    await settle()
    typed = human(rig, b"v")
    await settle()
    rig.conn.gate.set()
    await asyncio.gather(first, typed)
    await settle()
    assert rig.conn.written == [b"one\r", b"v"]
    await rig.session.send_human(b"\r")
    await asyncio.wait_for(second, 1)
    assert rig.conn.written[-1] == b"two\r"


async def test_approved_bytes_cannot_change():
    rig = await connected(AiMode.ASK)
    data = bytearray(b"ls\r")
    task = ai(rig, data)
    await settle()
    data[:] = b"rm\r"
    rig.answer.set_result(True)
    await asyncio.wait_for(task, 1)
    assert rig.conn.written == [b"ls\r"]


async def test_denied_and_read_only():
    rig = await connected(AiMode.ASK)
    rig.answer.set_result(False)
    await fails(ai(rig), "DENIED")
    rig.session.set_ai_mode(AiMode.READ_ONLY)
    await fails(ai(rig), "READ_ONLY")
    assert rig.conn.written == []


async def test_permission_is_checked_again_after_approval():
    rig = await connected(AiMode.ASK)
    task = ai(rig)
    await settle()
    rig.session.set_ai_mode(AiMode.READ_ONLY)
    rig.answer.set_result(True)
    await fails(task, "READ_ONLY")
    assert rig.conn.written == []


async def test_switching_to_ask_while_queued_requires_approval():
    rig = await connected()
    await rig.session.send_human(b"x")
    task = ai(rig)
    await settle()
    rig.session.set_ai_mode(AiMode.ASK)
    await rig.session.send_human(b"\r")
    await settle()
    assert rig.approvals and rig.conn.written == [b"x", b"\r"]
    rig.answer.set_result(True)
    await asyncio.wait_for(task, 1)


async def test_approval_does_not_carry_over_to_a_new_connection():
    rig = await connected(AiMode.ASK)
    task = ai(rig)
    await settle()
    await rig.session.reconnect()
    await fails(task, "NOT_CONNECTED")
    assert rig.answer.cancelled()
    assert rig.conn.written == []


@pytest.mark.parametrize("stage", ["approval", "human", "queue"])
async def test_stop_ai_cancels_every_waiting_stage(stage):
    rig = await connected(AiMode.ASK if stage == "approval" else AiMode.AUTO)
    blocker = None
    if stage == "human":
        await rig.session.send_human(b"x")
    if stage == "queue":
        rig.conn.gate.clear()
        blocker = human(rig, b"a\r")
        await settle()
    before = list(rig.conn.written)
    task = ai(rig)
    await settle()
    stop = rig.session.ai_stop_event
    rig.session.stop_ai()
    rig.session.resume_ai()  # even an immediate resume must not revive it
    await fails(task, "AI_STOPPED")
    assert stop.is_set() and not rig.session.ai_stopped
    assert rig.conn.written == before
    if blocker:
        rig.conn.gate.set()
        await asyncio.wait_for(blocker, 1)
        await asyncio.wait_for(ai(rig, b"next\r"), 1)


async def test_stop_ai_blocks_new_writes_but_not_a_started_one():
    rig = await connected()
    rig.conn.gate.clear()
    task = ai(rig)
    await rig.conn.writing.wait()
    rig.session.stop_ai()
    await fails(ai(rig), "AI_STOPPED")
    rig.conn.gate.set()
    assert await asyncio.wait_for(task, 1) == rig.events(Direction.TX)[0].seq
    await rig.session.send_human(b"x")  # the human is never blocked
    rig.session.resume_ai()
    assert rig.notes.count("ai_mode") == 2


# ---- hidden input


async def test_password_typed_per_key_is_one_event():
    rig = await connected()
    rig.conn.rx(b"\x1b[0mPassword: ")
    for key in (b"s", b"3", b"\x7f", b"c", b"\r"):
        await rig.session.send_human(key)
    rig.conn.rx(b"\r\nroot@pynq:~# ")
    await rig.session.send_human(b"id\r")
    hidden, normal = rig.events(Direction.TX)
    assert (hidden.data, hidden.message, hidden.sensitive) == (b"", "[hidden input]", True)
    assert normal.data == b"id\r"


async def test_ai_password_and_rest_of_the_write():
    rig = await connected()
    rig.conn.rx(b"[sudo] password for xilinx: ")
    rig.conn.echo = True  # must not be coloured: the tracker is not armed
    await rig.session.send_ai(b"secret\rid\r", summary="")
    hidden, normal = rig.events(Direction.TX)
    assert hidden.sensitive and hidden.source is Source.AI
    assert normal.data == b"id\r"
    assert all(b"secret" not in rx.data[s.start : s.end] for rx in rig.events(Direction.RX) for s in rx.spans)


async def test_human_paste_that_answers_two_prompts_is_hidden_completely():
    rig = await connected()
    rig.conn.rx(b"New password: ")
    await rig.session.send_human(b"hunter2\rhunter2\r")
    assert rig.conn.written == [b"hunter2\rhunter2\r"]
    (event,) = rig.events(Direction.TX)
    assert event.sensitive and event.data == b""


async def test_output_during_connect_follows_the_connected_notice():
    rig = Rig(prepare=lambda conn: conn.open_gate.clear())
    task = asyncio.create_task(rig.session.connect())
    await settle()
    rig.conn.rx(b"banner\r\n")
    rig.conn.rx(b"# ")
    rig.conn.open_gate.set()
    await task
    events = rig.session.stream.read().events
    assert [e.message or e.data for e in events[1:]] == ["Connected to Demo board", b"banner\r\n", b"# "]
    assert rig.session.current_line() == "# "


async def test_output_of_a_failed_connect_is_kept():
    rig = Rig(prepare=lambda conn: conn.open_gate.clear())
    task = asyncio.create_task(rig.session.connect())
    await settle()
    rig.conn.rx(b"too many users")
    rig.conn.lose(None)
    rig.conn.open_gate.set()
    await fails(task, "CONNECT_FAILED")
    assert [e.data for e in rig.events(Direction.RX)] == [b"too many users"]


async def test_failed_password_write_does_not_leak():
    rig = await connected()
    rig.conn.rx(b"Password: ")
    rig.conn.fail = OSError("cable")
    await fails(rig.session.send_human(b"hunter2\r"), "WRITE_FAILED")
    assert "hunter2" not in repr(rig.session.stream.read().events)
    rig.conn.fail = None
    await rig.session.send_human(b"hunter2\r")
    assert "hunter2" not in repr(rig.session.stream.read().events)


@pytest.mark.parametrize(
    ("line", "hidden"),
    [
        ("Password:", True),
        ("root@10.0.0.2's password: ", True),
        ("Enter passphrase for key '/home/a/.ssh/id': ", True),
        ("Enter PIN: ", True),
        ("Password: [   12.300000] usb 1-1: attached\r\n", True),
        ("Password: \r\n[   12.300000] usb 1-1: attached\r\n", True),
        ("Password: \r\nLogin incorrect\r\n", False),
        ("root@pynq:~# grep password: ", False),
        ("spinning: ", False),
        ("login: ", False),
    ],
)
async def test_password_prompt_detection(line, hidden):
    rig = await connected()
    rig.conn.rx(line.encode())
    await rig.session.send_human(b"x")
    assert rig.events(Direction.TX)[0].sensitive is hidden


async def test_old_prompt_is_ignored_after_reconnect():
    rig = await connected()
    rig.conn.rx(b"Password: ")
    await rig.session.reconnect()
    assert rig.session.current_line() == ""
    await rig.session.send_human(b"x")
    assert not rig.events(Direction.TX)[0].sensitive


# ---- a device that does not notice the reconnect

SERIAL = SerialConfig("COM_FAKE")


@pytest.mark.parametrize("config", [SERIAL, TelnetConfig("console")])
@pytest.mark.parametrize("lost", [True, False])
async def test_half_typed_line_survives_a_reconnect(config, lost):
    rig = await connected(config=config)
    await rig.session.send_human(b"echo rm -rf /data/")
    if lost:
        rig.conn.lose(OSError("unplugged"))
        await rig.session.connect()
    else:
        await rig.session.reconnect()
    assert rig.session.human_line_pending
    assert "Text typed before" in rig.events(Direction.EVENT)[-1].message
    await fails(rig.session.send_ai(b"uname\r", summary="", wait_human=0), "HUMAN_BUSY")
    await rig.session.send_human(b"\r")
    await asyncio.wait_for(ai(rig), 1)


async def test_human_write_cut_by_the_loss_leaves_the_line_pending():
    rig = await connected(config=SERIAL)
    rig.conn.gate.clear()
    typed = human(rig, b"half")
    await rig.conn.writing.wait()
    rig.conn.lose(OSError("gone"))
    await fails(typed, "WRITE_FAILED")
    await rig.session.connect()
    assert rig.session.human_line_pending


async def test_password_prompt_survives_a_reconnect():
    rig = await connected(config=SERIAL)
    rig.conn.rx(b"[sudo] password for petalinux: ")
    await rig.session.send_human(b"S3")
    rig.conn.lose(OSError("gone"))
    rig.prepare = lambda conn: setattr(conn, "open", broken_open)
    await fails(rig.session.connect(), "CONNECT_FAILED")
    rig.prepare = lambda conn: None
    await rig.session.connect()
    rig.conn.rx(b"\xfe")  # line noise from plugging in
    await rig.session.send_human(b"cret")
    await rig.session.send_human(b"\r")
    rig.conn.rx(b"\r\n# ")
    await rig.session.send_human(b"id\r")
    assert [e.data for e in rig.events(Direction.TX)] == [b"", b"", b"id\r"]


async def broken_open():
    raise OSError("no such port")


async def test_new_prompt_after_a_reconnect_ends_the_old_password_prompt():
    rig = await connected(config=SERIAL)
    rig.conn.rx(b"Password: ")
    await rig.session.reconnect()
    rig.conn.rx(b"\r\nLogin timed out\r\n\r\npynq login: ")
    await rig.session.send_human(b"root\r")
    assert rig.tx() == [(Source.HUMAN, b"root\r")]


# ---- password prompts and AI


@pytest.mark.parametrize(
    "message",
    [
        b"[  OK  ] Started Network.\r\n",
        b"[\x1b[0;32m  OK  \x1b[0m] Started Network.\r\n",
        b"[    5.1][    T1] usb 1-1: new device\r\n",
        b"random: crng init done\r\n",
    ],
)
async def test_message_after_a_password_prompt_does_not_expose_the_password(message):
    rig = await connected()
    rig.conn.rx(b"\r\nPassword: ")
    rig.conn.rx(message)
    await rig.session.send_human(b"S3cret\r")
    assert rig.events(Direction.TX)[0].sensitive


@pytest.mark.parametrize("message", [b"[  OK  ] Started x.\r\n", b"[    5.1][    T1] usb: x\r\n"])
async def test_status_message_in_the_same_chunk_as_the_prompt(message):
    rig = await connected()
    rig.conn.rx(b"\r\nPassword: " + message)
    await rig.session.send_human(b"S3cret\r")
    assert rig.events(Direction.TX)[0].sensitive


@pytest.mark.parametrize(
    ("chunks", "hidden"),
    [
        ([b"\r\npynq login: root\r\nPassword: random: crng init done\r\n"], True),
        ([b"\r\nPassword: mmc0: new high speed SDHC card\r\n"], True),
        ([b"\r\nPassword: [   5.1] a: x\r\nrandom: crng init done\r\n"], True),
        ([b"\r\nPass", b"word: random: crng init done\r\n"], True),
        ([b"Password: a: b\r\n" + b"line\r\n" * 30], False),
        ([b"password: x\r\nroot@pynq:~# "], False),  # only text in the output
        ([b"root@pynq:~# grep password: /etc/x\r\n"], False),
    ],
)
async def test_message_received_together_with_the_prompt(chunks, hidden):
    rig = await connected()
    for chunk in chunks:
        rig.conn.rx(chunk)
    await rig.session.send_human(b"S3cret\r")
    assert rig.events(Direction.TX)[0].sensitive is hidden


async def test_masked_password_does_not_open_the_prompt_again():
    rig = await connected()
    rig.conn.rx(b"Password: ")
    await rig.session.send_human(b"pw")
    rig.conn.rx(b"**")
    await rig.session.send_human(b"\r")
    rig.conn.rx(b"\r\nWelcome\r\n")
    await rig.session.send_human(b"id\r")
    assert [e.data for e in rig.events(Direction.TX)] == [b"", b"id\r"]


async def test_long_lines_do_not_slow_down_receiving():
    rig = await connected()
    started = time.perf_counter()
    rig.conn.rx(b"\n" + b"@" * 4000 + b" password:")
    for _ in range(10):
        rig.conn.rx(b":")
    rig.conn.rx(b"pin" * 1300)
    assert time.perf_counter() - started < 0.3


async def test_ai_command_waits_for_a_slow_rejection_of_the_password():
    rig = await connected()
    rig.conn.rx(b"[sudo] password for xilinx: ")
    await rig.session.send_human(b"bad")
    task = ai(rig, wait_human=0.3)
    await rig.session.send_human(b"\r")
    rig.conn.rx(b"\r\n")
    rig.session._answered_at -= 5  # as if five seconds had passed
    rig.session._received_at -= 5
    await fails(task, "HUMAN_BUSY")
    assert rig.conn.written == [b"bad", b"\r"]


async def test_ai_command_waits_until_the_password_was_accepted():
    rig = await connected()
    rig.conn.rx(b"[sudo] password for xilinx: ")
    await rig.session.send_human(b"pw")
    task = ai(rig)
    await rig.session.send_human(b"\r")
    await asyncio.sleep(0.1)
    rig.conn.rx(b"\r\n")
    await asyncio.sleep(0.3)
    assert rig.conn.written == [b"pw", b"\r"]
    rig.conn.rx(b"root\r\n$ ")
    await asyncio.wait_for(task, 1)
    assert rig.tx()[-1] == (Source.AI, b"ls\r")


async def test_ai_command_is_not_used_as_the_next_password():
    rig = await connected()
    rig.conn.rx(b"[sudo] password for xilinx: ")
    await rig.session.send_human(b"pw")
    task = ai(rig, wait_human=0.4)
    await rig.session.send_human(b"\r")
    rig.conn.rx(b"\r\nSorry, try again.\r\n[sudo] password for xilinx: ")
    await fails(task, "HUMAN_BUSY")
    assert rig.conn.written == [b"pw", b"\r"]
    # Input meant for this prompt is still possible.
    await asyncio.wait_for(ai(rig, b"secret\r"), 1)
    assert rig.events(Direction.TX)[-1].sensitive


async def test_password_race_with_a_real_board():
    """The board behind a slow line still shows the old prompt when Enter was sent."""
    boards = []

    def prepare(conn):
        loop = asyncio.get_running_loop()
        board = FakeBoard(lambda data: loop.call_later(0.02, conn.rx, data))
        boards.append(board)

        async def write(data):
            board.feed(data)

        conn.write = write

    rig = Rig(prepare=prepare)
    await rig.session.connect()

    async def shows(text):
        async with asyncio.timeout(2):
            while not rig.session.text_tail().endswith(text):
                await asyncio.sleep(0.005)

    await shows("$ ")
    await rig.session.send_human(b"sudo whoami\r")
    await shows("petalinux: ")
    await rig.session.send_human(b"petalinux")
    task = ai(rig, b"echo AI-COMMAND\r")
    await rig.session.send_human(b"\r")
    await asyncio.wait_for(task, 2)
    assert rig.tx()[-1] == (Source.AI, b"echo AI-COMMAND\r")
    await shows("AI-COMMAND\r\npetalinux@pynq-z2:~$ ")
    await boards[0].aclose()


@pytest.mark.parametrize("reset", [True, False])
async def test_abandoned_password_does_not_hide_an_ai_command(reset):
    rig = await connected()
    rig.conn.rx(b"Password: ")
    await rig.session.send_human(b"ab" if reset else b"\x15")
    rig.conn.rx(b"\r\nLogin timed out\r\n# ")
    if reset:
        rig.session.reset_human_line()
    await asyncio.wait_for(ai(rig, b"rm -rf /data\r"), 1)
    assert rig.tx()[-1] == (Source.AI, b"rm -rf /data\r")


async def test_password_after_ctrl_u_stays_hidden():
    rig = await connected()
    rig.conn.rx(b"Password: ")
    for data in (b"ab\x15", b"S3c", b"ret\r"):
        await rig.session.send_human(data)
    assert all(e.sensitive for e in rig.events(Direction.TX))


# ---- stopping a running AI write


async def test_stop_ai_interrupts_a_started_write():
    rig = await connected()
    rig.conn.abort_write = lambda: rig.conn.aborted.set()
    rig.conn.gate.clear()
    task = ai(rig)
    await rig.conn.writing.wait()
    rig.session.stop_ai()
    rig.session.resume_ai()  # does not revive it
    error = await fails(task, "AI_STOPPED")
    assert "1 of 3 bytes" in error.message
    assert rig.conn.written == [] and rig.tx() == []
    assert rig.events(Direction.EVENT)[-1].error
    assert rig.session.human_line_pending  # half a command may be on the line


async def test_stop_ai_before_the_write_task_ran():
    rig = await connected()
    task = ai(rig)
    while rig.session._link.write_task is None:
        await asyncio.sleep(0)
    assert not rig.conn.writing.is_set()
    rig.session.stop_ai()
    await fails(task, "AI_STOPPED")
    assert rig.conn.written == []


async def test_stop_ai_leaves_a_human_write_alone():
    rig = await connected()
    rig.conn.abort_write = lambda: rig.conn.aborted.set()
    rig.conn.gate.clear()
    task = human(rig, b"ls\r")
    await rig.conn.writing.wait()
    rig.session.stop_ai()
    rig.conn.gate.set()
    await asyncio.wait_for(task, 1)
    assert rig.conn.written == [b"ls\r"]


# ---- terminal replies, serial settings, bookkeeping


async def test_terminal_reply():
    rig = await connected()
    rig.conn.rx(b"# ")
    await rig.session.send_terminal_reply(b"\x1b[24;80R")
    assert rig.tx() == [(Source.SYSTEM, b"\x1b[24;80R")]
    assert not rig.session.human_line_pending and rig.session.last_human_seq == 0
    rig.conn.rx(b"\r\nPassword: ")
    await rig.session.send_terminal_reply(b"\x1b[1;1R")
    await rig.session.disconnect()
    await rig.session.send_terminal_reply(b"\x1b[1;1R")
    assert len(rig.tx()) == 1


async def test_terminal_reply_queued_before_a_password_prompt_is_dropped():
    rig = await connected()
    rig.conn.gate.clear()
    first = human(rig, b"su\r")
    await rig.conn.writing.wait()
    reply = asyncio.create_task(rig.session.send_terminal_reply(b"\x1b[1;1R"))
    await settle()
    rig.conn.rx(b"Password: ")
    rig.conn.gate.set()
    await asyncio.wait_for(asyncio.gather(first, reply), 1)
    await asyncio.wait_for(rig.session.send_human(b"pw\r"), 1)  # the queue goes on
    assert rig.conn.written == [b"su\r", b"pw\r"]


async def test_last_human_seq():
    rig = await connected()
    assert rig.session.last_human_seq == 0
    await rig.session.send_human(b"a\r")
    seq = rig.session.stream.last_seq
    await rig.session.send_ai(b"b\r", summary="")
    assert rig.session.last_human_seq == seq
    rig.conn.rx(b"Password: ")
    await rig.session.send_human(b"pw\r")
    assert rig.session.last_human_seq == rig.events(Direction.TX)[-1].seq


async def test_update_serial():
    rig = await connected(config=SERIAL)
    faster = SerialConfig("com_fake", 921600)
    await rig.session.update_serial(faster)
    assert rig.conn.settings is faster and rig.session.config is faster
    assert rig.session.name == "com_fake 921600" and len(rig.conns) == 1
    rig.conn.fail = HongTermError("INVALID_ARGUMENT", "unsupported")
    await fails(rig.session.update_serial(SerialConfig("COM_FAKE", 7)), "INVALID_ARGUMENT")
    assert rig.session.config is faster
    await fails(rig.session.update_serial(SerialConfig("COM_OTHER")), "INVALID_ARGUMENT")
    await rig.session.disconnect()
    await rig.session.update_serial(SERIAL)
    assert rig.session.config is SERIAL
    demo = await connected()
    await fails(demo.session.update_serial(SERIAL), "INVALID_ARGUMENT")


# ---- text helpers


async def test_text_helpers():
    rig = await connected()
    for chunk in (b"boot\r\n\x1b[32mroot", b"\x1b[0m# lx\b \bs"):
        rig.conn.rx(chunk)
    assert rig.session.text_tail() == "boot\r\nroot# lx\b \bs"
    assert rig.session.text_tail(2) == "\bs"
    assert rig.session.text_tail(0) == ""
    assert rig.session.current_line() == "root# ls"
    rig.conn.rx(b"\r\x1b[K> ")
    assert rig.session.current_line() == "> "
    rig.conn.rx(b"\n" + b"y" * 300_000)
    assert len(rig.session.text_tail(10**6)) <= 131072
