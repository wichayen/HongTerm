import asyncio
import threading
import time

import pytest

from hongterm.core.event_stream import EventStream
from hongterm.core.models import Direction, Source


def rx(stream: EventStream, data: bytes = b"x"):
    return stream.publish(Source.DEVICE, Direction.RX, data)


def test_sequence_and_independent_cursors():
    stream = EventStream("s1")
    for i in range(5):
        rx(stream, bytes([i]))
    first = stream.read(0, limit=2)
    assert [e.seq for e in first.events] == [1, 2]
    assert (first.next_seq, first.dropped) == (2, 0)
    assert [e.seq for e in stream.read(first.next_seq).events] == [3, 4, 5]
    assert len(stream.read(0).events) == 5  # reading does not consume
    assert stream.last_seq == 5


def test_empty_and_out_of_range_cursors():
    stream = EventStream("s1")
    assert stream.read(0) == stream.read(-3) == stream.read(99)
    rx(stream)
    ahead = stream.read(99)
    assert (ahead.events, ahead.next_seq, ahead.dropped) == ((), 1, 0)
    assert stream.read(0, limit=0).next_seq == 0


def test_drop_accounting_by_count():
    stream = EventStream("s1", max_events=3)
    for _ in range(10):
        rx(stream)
    result = stream.read(2)
    assert result.dropped == 5
    assert result.events[0].seq == 2 + result.dropped + 1 == 8
    assert stream.read(8).dropped == 0


def test_drop_by_bytes_keeps_newest_event():
    stream = EventStream("s1", max_bytes=10)
    rx(stream, b"a" * 6)
    rx(stream, b"b" * 6)
    assert [e.seq for e in stream.read().events] == [2]
    rx(stream, b"c" * 50)
    assert [e.seq for e in stream.read().events] == [3]


def test_sensitive_event_never_keeps_data():
    event = EventStream("s1").publish(
        Source.HUMAN, Direction.TX, b"secret", message="[hidden input]", sensitive=True
    )
    assert event.data == b""


def test_listener_errors_and_removal_do_not_affect_others():
    stream = EventStream("s1")
    seen = []

    def once(event):
        seen.append(("once", event.seq))
        remove_once()

    def broken(event):
        raise ValueError("listener bug")

    remove_once = stream.add_listener(once)
    stream.add_listener(broken)
    remove = stream.add_listener(lambda e: seen.append(("last", stream.read().next_seq)))
    rx(stream)
    rx(stream)
    remove()
    remove()
    rx(stream)
    assert seen == [("once", 1), ("last", 1), ("last", 2)]


def test_concurrent_readers_account_for_every_event():
    stream = EventStream("s1", max_events=50)
    total = 5000
    problems: list[str] = []

    def reader() -> None:
        cursor = received = dropped = 0
        deadline = time.monotonic() + 10
        while cursor < total and time.monotonic() < deadline:
            result = stream.read(cursor, limit=7)
            if result.events and result.events[0].seq != cursor + result.dropped + 1:
                problems.append("gap not reported")
            received += len(result.events)
            dropped += result.dropped
            cursor = result.next_seq
        if received + dropped != total:
            problems.append(f"{received}+{dropped}")

    threads = [threading.Thread(target=reader) for _ in range(3)]
    for thread in threads:
        thread.start()
    for _ in range(total):
        rx(stream)
    for thread in threads:
        thread.join(12)
    assert problems == []


async def test_wait_beyond():
    stream = EventStream("s1")
    assert not await stream.wait_beyond(0, 0.01)
    waiter = asyncio.create_task(stream.wait_beyond(1, 2))
    await asyncio.sleep(0)
    rx(stream)
    await asyncio.sleep(0.01)
    assert not waiter.done()
    await asyncio.to_thread(rx, stream)
    assert await asyncio.wait_for(waiter, 1)
    assert await stream.wait_beyond(1, 0)


async def test_cancelled_waiter_is_forgotten():
    stream = EventStream("s1")
    waiter = asyncio.create_task(stream.wait_beyond(0, None))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not stream._waiters
    rx(stream)
