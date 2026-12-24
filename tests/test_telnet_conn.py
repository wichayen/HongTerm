from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable

import pytest
import telnetlib3

from hongterm.connections.telnet_conn import TelnetConnection
from hongterm.core.models import HongTermError, TelnetConfig

IAC, DONT, DO, WONT, WILL = (bytes((n,)) for n in (255, 254, 253, 252, 251))
SB, BRK, SE = (bytes((n,)) for n in (250, 243, 240))
BINARY, ECHO, SGA, TTYPE, NAWS, LINEMODE = (bytes((n,)) for n in (0, 1, 3, 24, 31, 34))
GMCP = b"\xc9"


async def until(ready: Callable[[], bool], timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not ready():
            await asyncio.sleep(0.005)


class Link:
    def __init__(self, port: int) -> None:
        self.data = b""
        self.closed: list[Exception | None] = []
        self.connection = TelnetConnection(
            TelnetConfig("127.0.0.1", port), self._on_data, self.closed.append
        )

    def _on_data(self, data: bytes) -> None:
        self.data += data


class RawServer:
    """Plain TCP peer, so tests see the exact bytes on the wire."""

    def __init__(self) -> None:
        self.received = b""
        self.writer: asyncio.StreamWriter | None = None

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        with contextlib.suppress(ConnectionError):
            while data := await reader.read(4096):
                self.received += data
        writer.close()

    def send(self, data: bytes) -> None:
        assert self.writer is not None
        self.writer.write(data)


@contextlib.asynccontextmanager
async def raw_link() -> AsyncIterator[tuple[RawServer, Link]]:
    peer = RawServer()
    server = await asyncio.start_server(peer.handle, "127.0.0.1", 0)
    link = Link(server.sockets[0].getsockname()[1])
    await link.connection.open()
    await until(lambda: peer.writer is not None)
    try:
        yield peer, link
    finally:
        await link.connection.close()
        server.close()


async def test_sends_nothing_unasked() -> None:
    async with raw_link() as (peer, link):
        await link.connection.write(b"a")
        await until(lambda: bool(peer.received))
        assert peer.received == b"a"


async def test_negotiation() -> None:
    async with raw_link() as (peer, link):
        peer.send(IAC + WILL + ECHO + IAC + WILL + SGA + IAC + DO + LINEMODE + b"hello")
        await until(lambda: link.data == b"hello")
        await until(lambda: peer.received.count(IAC) == 3)
        assert peer.received == IAC + DO + ECHO + IAC + DO + SGA + IAC + WONT + LINEMODE

        peer.received = b""
        peer.send(IAC + DO + TTYPE + IAC + SB + TTYPE + b"\x01" + IAC + SE + IAC + WILL + GMCP)
        await until(lambda: peer.received.endswith(IAC + DONT + GMCP))
        assert IAC + SB + TTYPE + b"\x00xterm-256color" + IAC + SE in peer.received
        assert link.data == b"hello"


async def test_window_size() -> None:
    async with raw_link() as (peer, link):
        await link.connection.resize(100, 40)
        await link.connection.write(b"-")
        await until(lambda: peer.received == b"-")  # not negotiated yet
        peer.send(IAC + DO + NAWS)
        await until(lambda: peer.received.endswith(SE))
        size = IAC + SB + NAWS + b"\0\x64\0\x28" + IAC + SE
        assert peer.received == b"-" + IAC + WILL + NAWS + size
        peer.received = b""
        await link.connection.resize(255, 50)
        await until(lambda: peer.received.endswith(SE))
        assert peer.received == IAC + SB + NAWS + b"\0" + IAC + IAC + b"\0\x32" + IAC + SE


async def test_carriage_return_and_iac_in_nvt_mode() -> None:
    async with raw_link() as (peer, link):
        await link.connection.write(b"a\rb\r\nc\xffd\r")
        await until(lambda: len(peer.received) >= 12)
        assert peer.received == b"a\r\0b\r\nc\xff\xffd\r\0"

        peer.send(b"1\r\n2\r")
        await until(lambda: link.data == b"1\r\n2\r")
        peer.send(b"\0" + b"3\r\x004\xff")
        await until(lambda: link.data.endswith(b"4"))
        peer.send(b"\xff\0")
        await until(lambda: link.data.endswith(b"\0"))
        assert link.data == b"1\r\n2\r3\r4\xff\0"


async def test_binary_mode_passes_everything() -> None:
    async with raw_link() as (peer, link):
        peer.send(IAC + WILL + BINARY + IAC + DO + BINARY)
        await until(lambda: len(peer.received) == 6)
        peer.received = b""
        payload = bytes(range(256)) + b"\r\0\r\n\xff\xff"
        on_wire = payload.replace(IAC, IAC + IAC)
        await link.connection.write(payload)
        await until(lambda: len(peer.received) >= len(on_wire))
        assert peer.received == on_wire
        peer.send(on_wire)
        await until(lambda: len(link.data) >= len(payload))
        assert link.data == payload


async def test_break() -> None:
    async with raw_link() as (peer, link):
        await link.connection.send_break()
        await until(lambda: len(peer.received) == 2)
        assert peer.received == IAC + BRK


async def test_remote_close_is_reported_once() -> None:
    async with raw_link() as (peer, link):
        peer.send(b"bye")
        assert peer.writer is not None
        peer.writer.close()
        await until(lambda: bool(link.closed))
        assert link.data == b"bye"
        assert link.closed == [None]
        with pytest.raises(HongTermError) as error:
            await link.connection.write(b"x")
        assert error.value.code == "WRITE_FAILED"
        await link.connection.close()
        await link.connection.close()
        assert link.closed == [None]


async def test_reset_is_reported_as_loss() -> None:
    async with raw_link() as (peer, link):
        assert peer.writer is not None
        peer.writer.transport.abort()
        await until(lambda: bool(link.closed))
        assert len(link.closed) == 1


async def test_close_interrupts_a_stalled_write() -> None:
    async def never_read(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.transport.pause_reading()  # type: ignore[attr-defined]
        await asyncio.sleep(2)
        writer.close()

    server = await asyncio.start_server(never_read, "127.0.0.1", 0, limit=1)
    link = Link(server.sockets[0].getsockname()[1])
    await link.connection.open()
    written = 0

    async def fill() -> None:  # Windows buffers a few whole sends before one has to wait
        nonlocal written
        while True:
            await link.connection.write(b"x" * 5_000_000)
            written += 1

    writing = asyncio.create_task(fill())
    await asyncio.sleep(0.1)
    before = written
    await asyncio.sleep(0.1)
    assert written == before
    assert not writing.done()
    async with asyncio.timeout(1):
        await link.connection.close()
        with pytest.raises(HongTermError):
            await writing
    server.close()


async def test_connection_refused() -> None:
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    link = Link(port)
    with pytest.raises(HongTermError) as error:
        await link.connection.open()
    assert error.value.code == "CONNECT_FAILED"
    await link.connection.close()
    assert link.closed == []


async def test_against_telnetlib3_server() -> None:
    sizes: list[tuple[int, int]] = []

    async def shell(reader: telnetlib3.TelnetReader, writer: telnetlib3.TelnetWriter) -> None:
        writer.set_ext_callback(telnetlib3.NAWS, lambda rows, cols: sizes.append((rows, cols)))
        writer.iac(telnetlib3.DO, telnetlib3.NAWS)
        writer.write(b"login: ")
        while data := await reader.read(100):
            writer.write(b"<" + data + b">")

    server = await telnetlib3.create_server(
        "127.0.0.1", 0, shell=shell, encoding=False, connect_maxwait=0.2
    )
    link = Link(server.sockets[0].getsockname()[1])
    await link.connection.open()
    await until(lambda: b"login: " in link.data)
    await link.connection.write(b"root")
    await until(lambda: link.data.replace(b"><", b"").endswith(b"<root>"))
    await link.connection.resize(132, 43)
    await until(lambda: (43, 132) in sizes)
    await link.connection.close()
    server.close()
