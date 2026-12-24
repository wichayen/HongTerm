from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import serial

from hongterm.connections import factory, serial_conn
from hongterm.connections.fake_board import serve_fake_board
from hongterm.connections.serial_conn import SerialConnection
from hongterm.core.models import HongTermError, SerialConfig

PROMPT = b"petalinux@pynq-z2:~$ "


class Link:
    """A SerialConnection together with what its callbacks received."""

    def __init__(self, port: str, **settings: Any) -> None:
        self.data = b""
        self.closed: list[Exception | None] = []
        self.connection = SerialConnection(
            SerialConfig(port, **settings), self._on_data, self.closed.append
        )

    def _on_data(self, data: bytes) -> None:
        assert threading.current_thread() is threading.main_thread()
        self.data += data

    async def until(self, ready: Callable[[], bool], timeout: float = 3.0) -> None:
        async with asyncio.timeout(timeout):
            while not ready():
                await asyncio.sleep(0.005)


class FakePort:
    """Stands in for a pyserial port where a URL handler cannot produce the behaviour."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.unplugged = threading.Event()
        self.cancelled = threading.Event()
        self.block_writes = False
        self.write_delay = 0.0
        self.open_delay = 0.0

    def open(self) -> None:
        time.sleep(self.open_delay)
        self.calls.append("open")

    @property
    def in_waiting(self) -> int:
        return 0

    def read(self, size: int) -> bytes:
        if self.unplugged.wait(0.01):
            raise serial.SerialException("ClearCommError failed")
        return b""

    def write(self, data: bytes) -> int:
        self.calls.append(f"write {len(data)}")
        if self.block_writes:
            assert self.cancelled.wait(3)
            return 0
        time.sleep(self.write_delay)
        return len(data)

    def cancel_write(self) -> None:
        self.cancelled.set()

    def send_break(self, duration: float) -> None:
        self.calls.append("break")

    def close(self) -> None:
        self.calls.append("close")


@pytest.fixture
def fake_port(monkeypatch: pytest.MonkeyPatch) -> FakePort:
    port = FakePort()
    monkeypatch.setattr(serial_conn.serial, "serial_for_url", lambda *a, **k: port)
    return port


@pytest.fixture
async def board_url() -> AsyncIterator[str]:
    server = await serve_fake_board()
    yield f"socket://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    server.close()


def io_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("serial-")]


async def test_talks_to_fake_board_and_closes_cleanly(board_url: str) -> None:
    link = Link(board_url)
    await link.connection.open()
    await link.until(lambda: link.data.endswith(PROMPT))
    await link.connection.write(b"uname\r")
    await link.until(lambda: link.data.endswith(b"uname\r\nLinux\r\n" + PROMPT))
    await link.connection.write(b"flood 500\r")
    await link.until(lambda: link.data.endswith(b"flood line 500 of 500\r\n" + PROMPT))
    assert link.data.count(b"flood line ") == 500

    await link.connection.write(b"flood 100000\r")
    async with asyncio.timeout(1.5):
        await link.connection.close()
    size = len(link.data)
    await asyncio.sleep(0.05)
    assert len(link.data) == size
    await link.connection.close()
    assert link.closed == [None]
    await link.until(lambda: io_threads() == [])
    with pytest.raises(HongTermError) as error:
        await link.connection.write(b"x")
    assert error.value.code == "WRITE_FAILED"


async def test_loopback_is_binary_safe() -> None:
    link = Link("loop://", baudrate=921600)
    await link.connection.open()
    payload = bytes(range(256)) * 8
    await link.connection.write(payload)
    await link.until(lambda: len(link.data) >= len(payload))
    assert link.data == payload
    await link.connection.send_break()
    await link.connection.close()


async def test_remote_disconnect_keeps_last_data_and_reports_loss() -> None:
    async def hang_up(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(0.05)
        writer.write(b"last words")
        writer.close()

    server = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    link = Link(f"socket://127.0.0.1:{server.sockets[0].getsockname()[1]}")
    await link.connection.open()
    await link.until(lambda: bool(link.closed))
    assert link.data == b"last words"
    assert isinstance(link.closed[0], Exception)
    await link.connection.close()
    assert len(link.closed) == 1
    await link.until(lambda: io_threads() == [])
    server.close()


async def test_unplug_releases_the_port_before_reporting(fake_port: FakePort) -> None:
    link = Link("COM_FAKE")
    await link.connection.open()
    fake_port.unplugged.set()
    await link.until(lambda: bool(link.closed))
    assert fake_port.calls == ["open", "close"]
    assert "ClearCommError" in str(link.closed[0])


async def test_close_interrupts_a_blocked_write(fake_port: FakePort) -> None:
    fake_port.block_writes = True
    link = Link("COM_FAKE")
    await link.connection.open()
    writing = asyncio.create_task(link.connection.write(b"x"))
    await link.until(lambda: "write 1" in fake_port.calls)
    async with asyncio.timeout(1):
        await link.connection.close()
    with pytest.raises(HongTermError, match="interrupted"):
        await writing
    assert fake_port.calls[-1] == "close"


async def test_long_writes_are_split_and_break_is_sent(fake_port: FakePort) -> None:
    link = Link("COM_FAKE", baudrate=9600)
    await link.connection.open()
    await link.connection.write(b"x" * 500)
    await link.connection.send_break()
    await link.connection.close()
    assert fake_port.calls == ["open", *["write 48"] * 10, "write 20", "break", "close"]


async def test_abort_stops_a_long_write(fake_port: FakePort) -> None:
    fake_port.write_delay = 0.02
    link = Link("COM_FAKE", baudrate=9600)
    await link.connection.open()
    link.connection.abort_write()  # nothing is running
    writing = asyncio.create_task(link.connection.write(b"x" * 4000))
    await link.until(lambda: "write 48" in fake_port.calls)
    link.connection.abort_write()
    with pytest.raises(HongTermError, match=r"interrupted after \d+ of 4000 bytes"):
        await asyncio.wait_for(writing, 1)
    count = len(fake_port.calls)
    assert count < 20
    await link.connection.write(b"\x03")  # only the running write was stopped
    assert fake_port.calls[count:] == ["write 1"]
    await link.connection.close()


async def test_abort_releases_a_write_blocked_by_flow_control(fake_port: FakePort) -> None:
    fake_port.block_writes = True
    link = Link("COM_FAKE")
    await link.connection.open()
    writing = asyncio.create_task(link.connection.write(b"reboot\r"))
    await link.until(lambda: "write 7" in fake_port.calls)
    link.connection.abort_write()
    with pytest.raises(HongTermError, match="interrupted after 0 of 7 bytes"):
        await asyncio.wait_for(writing, 1)
    await link.connection.close()


async def test_small_pieces_are_collected_into_one_event(monkeypatch: pytest.MonkeyPatch) -> None:
    class Trickle(FakePort):
        """One byte per millisecond, as a UART delivers it."""

        started = 0.0
        taken = 0

        @property
        def in_waiting(self) -> int:
            due = int((time.perf_counter() - self.started) * 1000) if self.started else 0
            return max(min(due, 200) - self.taken, 0)

        def read(self, size: int) -> bytes:
            count = min(size, self.in_waiting)
            if not count:
                time.sleep(0.0005)
            self.taken += count
            return b"x" * count

    port = Trickle()
    link = Link("COM_FAKE")
    events: list[bytes] = []
    link.connection._on_data = events.append
    monkeypatch.setattr(serial_conn.serial, "serial_for_url", lambda *a, **k: port)
    await link.connection.open()
    port.started = time.perf_counter()
    await link.until(lambda: sum(map(len, events)) == 200)
    await link.connection.close()
    assert len(events) <= 50  # about 4 bytes at least, instead of 1 or 2


async def test_reconfigure_the_open_port() -> None:
    link = Link("loop://", baudrate=9600)
    await link.connection.open()
    port = link.connection._port
    await link.connection.reconfigure(SerialConfig("loop://", 57600, 7, "E", 2, "xonxoff"))
    assert (port.baudrate, port.bytesize, port.parity, port.stopbits) == (57600, 7, "E", 2)
    assert port.xonxoff
    for bad in (SerialConfig("loop://", 115200, parity="Z"), SerialConfig("loop://", flow="magic")):
        with pytest.raises(HongTermError) as error:
            await link.connection.reconfigure(bad)
        assert error.value.code == "INVALID_ARGUMENT"
    assert (port.baudrate, port.parity) == (57600, "E")  # nothing half applied
    await link.connection.close()


async def test_open_waits_for_a_cancelled_open(
    fake_port: FakePort, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_port.open_delay = 0.2
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(Link("COM_FAKE").connection.open(), 0.02)
    monkeypatch.setattr(serial_conn, "_RELEASE_WAIT", 0.01)
    with pytest.raises(HongTermError, match="still being released"):
        await Link("com_fake").connection.open()
    monkeypatch.setattr(serial_conn, "_RELEASE_WAIT", 2.0)
    link = Link("COM_FAKE")
    await link.connection.open()
    assert fake_port.calls == ["open", "close", "open"]
    await link.connection.close()


def test_blocked_driver_does_not_delay_the_exit() -> None:
    code = """
import asyncio, time
from types import SimpleNamespace
from hongterm.connections import serial_conn
from hongterm.core.models import SerialConfig
port = SimpleNamespace(open=lambda: time.sleep(30), close=lambda: None)
serial_conn.serial.serial_for_url = lambda *a, **k: port
async def main():
    connection = serial_conn.SerialConnection(SerialConfig("COM_FAKE"), print, print)
    try:
        await asyncio.wait_for(connection.open(), 0.05)
    except TimeoutError:
        pass
asyncio.run(main())
"""
    source = Path(serial_conn.__file__).parents[2]
    subprocess.run([sys.executable, "-c", code], cwd=source, timeout=10, check=True)


async def test_cancelled_open_does_not_leak_the_port(fake_port: FakePort) -> None:
    fake_port.open_delay = 0.1
    link = Link("COM_FAKE")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(link.connection.open(), 0.02)
    await link.until(lambda: fake_port.calls == ["open", "close"])
    await link.until(lambda: io_threads() == [])
    assert link.closed == []


async def test_settings_are_applied_before_opening(monkeypatch: pytest.MonkeyPatch) -> None:
    ports: list[serial.SerialBase] = []
    create = serial.serial_for_url

    def spy(*args: Any, **kwargs: Any) -> serial.SerialBase:
        assert kwargs["do_not_open"] is True
        ports.append(create(*args, **kwargs))
        assert not ports[0].is_open
        return ports[0]

    monkeypatch.setattr(serial_conn.serial, "serial_for_url", spy)
    link = Link("loop://", baudrate=57600, bytesize=7, parity="E", stopbits=2, flow="rtscts")
    await link.connection.open()
    port = ports[0]
    assert (port.baudrate, port.bytesize, port.parity, port.stopbits) == (57600, 7, "E", 2)
    assert (port.rtscts, port.xonxoff, port.exclusive) == (True, False, True)
    await link.connection.close()


@pytest.mark.parametrize(
    "config",
    [
        {"port": "loop://", "flow": "magic"},
        {"port": "loop://", "parity": "Z"},
        {"port": "nosuch://x"},
        {"port": "COM_DOES_NOT_EXIST"},
    ],
)
async def test_open_failure(config: dict[str, Any]) -> None:
    link = Link(**config)
    with pytest.raises(HongTermError) as error:
        await link.connection.open()
    assert error.value.code == "CONNECT_FAILED"
    await link.connection.close()
    assert link.closed == []
    await link.until(lambda: io_threads() == [])


def test_ports_are_listed_in_natural_order(monkeypatch: pytest.MonkeyPatch) -> None:
    ports = [SimpleNamespace(device=d, description=n) for d, n in (("COM10", "b"), ("COM3", None))]
    monkeypatch.setattr(factory.list_ports, "comports", lambda: ports)
    assert factory.list_serial_ports() == [("COM3", ""), ("COM10", "b")]
