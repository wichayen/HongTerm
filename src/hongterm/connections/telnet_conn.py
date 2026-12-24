"""Telnet client built on telnetlib3, which handles option negotiation and IAC escaping."""

from __future__ import annotations

import asyncio
import re
import socket
import struct
from typing import Any

import telnetlib3
from telnetlib3.telopt import BRK, IAC, LINEMODE, NAWS, SB, SE, XDISPLOC

from hongterm.connections.base import Connection, OnClosed, OnData
from hongterm.core.models import HongTermError, TelnetConfig, describe

_CONNECT_TIMEOUT = 10.0
_KEEPALIVE = (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3))
_BARE_CR = re.compile(rb"\r(?!\n)")


class _Client(telnetlib3.TelnetClient):
    """Plain character-at-a-time terminal."""

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        super().connection_made(transport)
        # With LINEMODE the server expects us to edit and echo lines locally.
        self.writer.always_wont |= {LINEMODE, XDISPLOC}
        # Otherwise received control characters are interpreted as editing commands.
        self.writer.slc_simulated = False

    def setup_gmcp(self) -> None:
        """Game protocol; not offered."""

    def setup_zmp(self) -> None:
        """Game protocol; not offered."""

    def set_size(self, cols: int, rows: int) -> None:
        self._extra.update(cols=cols, rows=rows)
        if self.writer.local_option.enabled(NAWS):
            size = struct.pack("!HH", cols, rows).replace(IAC, IAC + IAC)
            self.writer.send_iac(IAC + SB + NAWS + size + IAC + SE)


class TelnetConnection(Connection):
    def __init__(self, config: TelnetConfig, on_data: OnData, on_closed: OnClosed) -> None:
        super().__init__(on_data, on_closed)
        self._config = config
        self._size = (80, 24)
        self._client: _Client | None = None
        self._pump_task: asyncio.Task[None] | None = None
        self._closing = False
        self._closed_reported = False
        self._cr_pending = False  # the last received byte was CR; a NUL may follow

    async def open(self) -> None:
        cols, rows = self._size
        try:
            await telnetlib3.open_connection(
                self._config.host,
                self._config.port,
                client_factory=self._make_client,
                encoding=False,
                term="xterm-256color",
                cols=cols,
                rows=rows,
                send_environ=("TERM", "COLUMNS", "LINES"),
                compression=False,
                connect_timeout=_CONNECT_TIMEOUT,
                # Do not hold back the session for negotiation; it continues in the background.
                connect_maxwait=0.05,
            )
        except (OSError, ValueError, OverflowError) as exc:
            self._drop_transport()
            raise HongTermError(
                "CONNECT_FAILED", f"Cannot connect to {describe(self._config)}: {exc}"
            ) from exc
        except asyncio.CancelledError:
            self._drop_transport()
            raise
        self._configure_transport()
        self._pump_task = asyncio.create_task(self._pump())

    async def write(self, data: bytes) -> None:
        client, pump = self._require_open()
        client.writer.write(self._encode(data))
        # telnetlib3 does not wake drain() when the link drops, so watch the pump as well.
        drain = asyncio.ensure_future(client.writer.drain())
        try:
            await asyncio.wait({drain, pump}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not drain.done():
                drain.cancel()
        if pump.done() or drain.exception() is not None:
            raise HongTermError("WRITE_FAILED", "Telnet connection was closed")

    async def close(self) -> None:
        self._closing = True
        if self._pump_task is None:
            return
        self._drop_transport()
        await asyncio.wait({self._pump_task})

    async def resize(self, cols: int, rows: int) -> None:
        self._size = (cols, rows)
        if self._pump_task is not None and not self._pump_task.done():
            assert self._client is not None
            self._client.set_size(cols, rows)

    async def send_break(self) -> None:
        client, _ = self._require_open()
        client.writer.send_iac(IAC + BRK)

    # -- internals ---------------------------------------------------------------------

    def _make_client(self, **kwargs: Any) -> _Client:
        self._client = _Client(**kwargs)
        return self._client

    def _require_open(self) -> tuple[_Client, asyncio.Task[None]]:
        if self._client is None or self._pump_task is None or self._pump_task.done():
            raise HongTermError("WRITE_FAILED", "Telnet connection is not open")
        return self._client, self._pump_task

    def _configure_transport(self) -> None:
        assert self._client is not None
        transport = self._client.writer.transport
        if transport is None:  # the server already hung up; the pump reports it
            return
        transport.set_write_buffer_limits(high=0)  # drain() waits until the OS has everything
        # Without keepalive a powered-off board would look connected forever.
        sock = transport.get_extra_info("socket")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in _KEEPALIVE:
            if hasattr(socket, name):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)

    def _drop_transport(self) -> None:
        writer = self._client.writer if self._client is not None else None
        if writer is None or writer.transport is None:
            return
        transport = writer.transport
        writer.close()
        if transport.get_write_buffer_size():
            transport.abort()  # the peer stopped reading; a graceful close would never finish

    async def _pump(self) -> None:
        assert self._client is not None
        reason: Exception | None = None
        try:
            while data := await self._client.reader.read(65536):
                if self._closing:
                    break
                if data := self._decode(data):
                    self._on_data(data)
        except OSError as exc:
            reason = exc
        self._drop_transport()
        if not self._closed_reported:
            self._closed_reported = True
            self._on_closed(None if self._closing else reason)

    def _encode(self, data: bytes) -> bytes:
        """In NVT mode a lone CR travels as CR NUL, otherwise servers wait for the next byte."""
        assert self._client is not None
        return data if self._client.writer.outbinary else _BARE_CR.sub(b"\r\0", data)

    def _decode(self, data: bytes) -> bytes:
        """Undo CR NUL, which may be split across two reads."""
        assert self._client is not None
        if self._client.writer.inbinary:
            self._cr_pending = False
            return data
        if self._cr_pending and data.startswith(b"\0"):
            data = data[1:]
        self._cr_pending = data.endswith(b"\r")
        return data.replace(b"\r\0", b"\r")
