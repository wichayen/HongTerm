"""Serial port (or any pyserial URL) driven by one reader thread and one writer thread."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from concurrent.futures import Future
from queue import SimpleQueue
from typing import Any

import serial

from hongterm.connections.base import Connection, OnClosed, OnData
from hongterm.core.models import HongTermError, SerialConfig, endpoint_key

_READ_TIMEOUT = 0.1  # upper bound on how long close() waits for the reader
_WRITE_TIMEOUT = 5.0  # per chunk, reached only when flow control blocks the line
_CHUNK_SECONDS = 0.05  # long writes are split so that they can be interrupted
_MAX_READ = 4096
_COLLECT_SECONDS = 0.005  # gathers a burst into one event; also delays the echo of a key
_RELEASE_WAIT = 5.0  # how long open() waits for an earlier, cancelled open()
_BREAK_SECONDS = 0.25
_FLOW_MODES = ("none", "rtscts", "xonxoff")


# Ports that a cancelled open() may still hold, by endpoint. Core loop only.
_releasing: dict[str, Future[None]] = {}


class _Worker:
    """Runs jobs in order on one daemon thread, so a blocked driver cannot delay the exit."""

    def __init__(self) -> None:
        self._jobs: SimpleQueue[tuple[Callable[[], None], Future[None]] | None] = SimpleQueue()
        threading.Thread(target=self._run, name="serial-io", daemon=True).start()

    def submit(self, job: Callable[[], None]) -> Future[None]:
        future: Future[None] = Future()
        self._jobs.put((job, future))
        return future

    def stop(self) -> None:
        """Ends the thread after the jobs already submitted."""
        self._jobs.put(None)

    def _run(self) -> None:
        while (item := self._jobs.get()) is not None:
            job, future = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                job()
            except BaseException as exc:
                future.set_exception(exc)
            else:
                future.set_result(None)


class SerialConnection(Connection):
    def __init__(self, config: SerialConfig, on_data: OnData, on_closed: OnClosed) -> None:
        super().__init__(on_data, on_closed)
        self._config = config
        self._port: serial.SerialBase | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._reader: threading.Thread | None = None
        # One thread runs open, write, break and release, so they can never overlap.
        self._io: _Worker | None = None
        self._stop = threading.Event()
        self._pending: Future[None] | None = None
        self._write_abort = threading.Event()  # replaced for every write
        self._abort_task: asyncio.Task[None] | None = None
        self._release_task: asyncio.Task[None] | None = None
        self._loss_task: asyncio.Task[None] | None = None
        self._opened = False
        self._closed_reported = False

    async def open(self) -> None:
        self._loop = asyncio.get_running_loop()
        await self._wait_released()
        self._io = _Worker()
        opening = self._io.submit(self._open_port)
        try:
            await asyncio.wrap_future(opening)
        except asyncio.CancelledError:
            # The worker may still be inside open(); it runs the release right after it.
            self._stop.set()
            _releasing[endpoint_key(self._config)] = self._io.submit(self._release_port)
            self._io.stop()
            raise
        except Exception as exc:
            self._io.stop()
            raise HongTermError(
                "CONNECT_FAILED", f"Cannot open {self._config.port}: {exc}"
            ) from exc
        self._opened = True
        self._reader = threading.Thread(target=self._read_loop, name="serial-read", daemon=True)
        self._reader.start()

    async def write(self, data: bytes) -> None:
        abort = self._write_abort = threading.Event()
        await self._run_io(lambda: self._write_chunks(data, abort))

    def abort_write(self) -> None:
        if self._pending is not None and not self._pending.done():
            self._write_abort.set()
            self._abort_task = asyncio.create_task(self._interrupt(self._pending))

    async def reconfigure(self, config: SerialConfig) -> None:
        try:
            await self._run_io(lambda: self._apply_settings(config))
        except HongTermError as exc:
            raise HongTermError(
                "INVALID_ARGUMENT", f"Cannot change the line settings: {exc.__cause__ or exc}"
            ) from exc
        self._config = config

    async def send_break(self) -> None:
        await self._run_io(self._break)

    async def close(self) -> None:
        if self._opened:
            await self._shut_down(None)

    # -- core loop -----------------------------------------------------------------

    async def _wait_released(self) -> None:
        key = endpoint_key(self._config)
        release = _releasing.get(key)
        if release is None:
            return
        await asyncio.wait({asyncio.wrap_future(release)}, timeout=_RELEASE_WAIT)
        if not release.done():
            raise HongTermError(
                "CONNECT_FAILED",
                f"{self._config.port} is still being released after a cancelled attempt; "
                "try again later",
            )
        _releasing.pop(key, None)

    async def _run_io(self, job: Callable[[], None]) -> None:
        if self._io is None or not self._opened or self._stop.is_set():
            raise HongTermError("WRITE_FAILED", f"{self._config.port} is not open")
        self._pending = self._io.submit(job)
        try:
            await asyncio.wrap_future(self._pending)
        except Exception as exc:
            raise HongTermError(
                "WRITE_FAILED", f"Write to {self._config.port} failed: {exc}"
            ) from exc

    async def _shut_down(self, reason: Exception | None) -> None:
        self._stop.set()
        if self._release_task is None:
            self._release_task = asyncio.create_task(self._release())
        # Shielded: a cancelled caller must not leave the port half released.
        await asyncio.shield(self._release_task)
        if not self._closed_reported:
            self._closed_reported = True
            self._on_closed(reason)

    async def _release(self) -> None:
        assert self._io is not None
        if self._pending is not None:
            await self._interrupt(self._pending)
        await asyncio.wrap_future(self._io.submit(self._release_port))
        self._io.stop()

    async def _interrupt(self, job: Future[None]) -> None:
        # Repeated because a cancel issued just before the write starts has no effect.
        while not job.done():
            self._cancel_write()
            await asyncio.sleep(0.02)

    def _cancel_write(self) -> None:
        cancel = getattr(self._port, "cancel_write", None)  # absent on socket://
        if cancel is not None:
            cancel()

    def _deliver(self, data: bytes) -> None:
        if not self._stop.is_set():
            self._on_data(data)

    def _lost(self, reason: Exception) -> None:
        if not self._stop.is_set():
            self._loss_task = asyncio.create_task(self._shut_down(reason))

    # -- reader thread ---------------------------------------------------------------

    def _read_loop(self) -> None:
        reason: Exception | None = None
        while reason is None and not self._stop.is_set():
            data, reason = self._read_available()
            if data:
                self._post(self._deliver, data)
        if reason is not None:
            self._post(self._lost, reason)

    def _read_available(self) -> tuple[bytes, Exception | None]:
        """Wait for data, then take what is already buffered. Data read before a failure is kept."""
        port = self._port
        assert port is not None
        data = bytearray()
        try:
            data += port.read(1)
            if data:
                self._stop.wait(_COLLECT_SECONDS)
            while data and len(data) < _MAX_READ and (waiting := port.in_waiting):
                data += port.read(min(waiting, _MAX_READ - len(data)))
        except Exception as exc:  # drivers raise many types when the adapter is unplugged
            return bytes(data), exc
        return bytes(data), None

    def _post(self, callback: Callable[..., None], arg: object) -> None:
        assert self._loop is not None
        try:
            self._loop.call_soon_threadsafe(callback, arg)
        except RuntimeError:  # the loop was closed without close(); nobody is listening
            self._stop.set()

    # -- I/O thread --------------------------------------------------------------------

    def _open_port(self) -> None:
        cfg = self._config
        # DTR and RTS stay at pyserial's default (asserted). They are then applied together with
        # the other settings while opening; setting them afterwards would pulse the lines, which
        # resets many boards.
        self._port = serial.serial_for_url(
            cfg.port,
            do_not_open=True,
            **_line_settings(cfg),
            timeout=_READ_TIMEOUT,
            write_timeout=_WRITE_TIMEOUT,
            exclusive=True,
        )
        if "://" in cfg.port:
            # pyserial flushes the input at the end of open(). A network console may already have
            # sent its greeting by then, and it would be lost.
            self._port.reset_input_buffer = lambda: None
        self._port.open()

    def _apply_settings(self, config: SerialConfig) -> None:
        assert self._port is not None
        previous = self._port.get_settings()
        try:
            self._port.apply_settings(_line_settings(config))
        except Exception:
            with contextlib.suppress(Exception):  # a lost port is reported by the reader
                self._port.apply_settings(previous)
            raise

    def _write_chunks(self, data: bytes, abort: threading.Event) -> None:
        assert self._port is not None
        size = max(1, int(self._config.baudrate / 10 * _CHUNK_SECONDS))
        sent = 0
        while sent < len(data):
            chunk = data[sent : sent + size]
            stopped = self._stop.is_set() or abort.is_set()
            written = 0 if stopped else self._port.write(chunk) or 0
            sent += written
            if written != len(chunk):
                raise serial.SerialException(f"interrupted after {sent} of {len(data)} bytes")

    def _break(self) -> None:
        assert self._port is not None
        self._port.send_break(_BREAK_SECONDS)

    def _release_port(self) -> None:
        # The reader must be gone first: closing the handle under a pending read is not safe.
        if self._reader is not None:
            self._reader.join()
        if self._port is not None:
            with contextlib.suppress(OSError):  # an unplugged adapter may refuse even this
                self._port.close()


def _line_settings(config: SerialConfig) -> dict[str, Any]:
    if config.flow not in _FLOW_MODES:
        raise ValueError(f"unknown flow control: {config.flow!r}")
    return {
        "baudrate": config.baudrate,
        "bytesize": config.bytesize,
        "parity": config.parity,
        "stopbits": config.stopbits,
        "rtscts": config.flow == "rtscts",
        "xonxoff": config.flow == "xonxoff",
    }
