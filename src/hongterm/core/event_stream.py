"""Bounded, thread-safe history of one session, read through independent cursors."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable

from .models import Direction, EchoSpan, Event, ReadResult, Source

logger = logging.getLogger(__name__)

EventListener = Callable[[Event], None]


class EventStream:
    def __init__(self, session_id: str, max_events: int = 20000, max_bytes: int = 8_000_000) -> None:
        if max_events < 1 or max_bytes < 1:
            raise ValueError("max_events and max_bytes must be positive")
        self._session_id = session_id
        self._max_events = max_events
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._events: deque[Event] = deque()  # contiguous sequence numbers
        self._bytes = 0
        self._last_seq = 0
        self._listeners: list[EventListener] = []
        self._waiters: dict[asyncio.Future[None], int] = {}

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._last_seq

    def publish(
        self,
        source: Source,
        direction: Direction,
        data: bytes = b"",
        *,
        message: str = "",
        spans: Iterable[EchoSpan] = (),
        sensitive: bool = False,
        error: bool = False,
    ) -> Event:
        with self._lock:
            self._last_seq += 1
            event = Event(
                seq=self._last_seq,
                timestamp=time.time(),
                session_id=self._session_id,
                source=source,
                direction=direction,
                data=b"" if sensitive else bytes(data),
                message=message,
                spans=tuple(spans),
                sensitive=sensitive,
                error=error,
            )
            self._events.append(event)
            self._bytes += len(event.data)
            self._evict()
            ready = [fut for fut, cursor in self._waiters.items() if cursor < event.seq]
            for fut in ready:
                del self._waiters[fut]
            listeners = tuple(self._listeners)
        for fut in ready:
            _wake(fut)
        # Outside the lock, so a listener may read the stream or remove itself.
        for listener in listeners:
            try:
                listener(event)
            except Exception:
                logger.exception("Event listener failed")
        return event

    def _evict(self) -> None:
        # The newest event always stays, even when it alone exceeds max_bytes.
        while len(self._events) > 1 and (
            len(self._events) > self._max_events or self._bytes > self._max_bytes
        ):
            self._bytes -= len(self._events.popleft().data)

    def read(self, cursor: int = 0, limit: int = 1000) -> ReadResult:
        with self._lock:
            # A cursor from the future (e.g. from another session) must not hide new events.
            cursor = min(max(cursor, 0), self._last_seq)
            if limit < 1 or cursor == self._last_seq:
                return ReadResult((), cursor, 0)
            first_seq = self._events[0].seq
            start = max(cursor + 1 - first_seq, 0)
            stop = min(start + limit, len(self._events))
            events = tuple(self._events[i] for i in range(start, stop))
            return ReadResult(events, events[-1].seq, events[0].seq - cursor - 1)

    def add_listener(self, cb: EventListener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(cb)

        def remove() -> None:
            with self._lock:
                if cb in self._listeners:
                    self._listeners.remove(cb)

        return remove

    async def wait_beyond(self, cursor: int, timeout: float | None) -> bool:
        """True once an event with seq > cursor exists, False on timeout."""
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        with self._lock:
            if self._last_seq > cursor:
                return True
            self._waiters[fut] = cursor
        try:
            await asyncio.wait({fut}, timeout=timeout)
        finally:
            with self._lock:
                self._waiters.pop(fut, None)
        return self.last_seq > cursor


def _wake(fut: asyncio.Future[None]) -> None:
    def resolve() -> None:
        if not fut.done():
            fut.set_result(None)

    try:
        fut.get_loop().call_soon_threadsafe(resolve)
    except RuntimeError:
        logger.debug("Waiter's event loop is already closed")
