import asyncio
import threading

import pytest

from hongterm.connections.base import Connection
from hongterm.core.manager import SessionManager
from hongterm.core.models import (
    AiMode,
    AiState,
    DemoConfig,
    HongTermError,
    SerialConfig,
    SessionState,
    Source,
)
from hongterm.core.runtime import CoreRuntime


class StubConnection(Connection):
    open_error: Exception | None = None

    async def open(self):
        if self.open_error:
            raise self.open_error

    async def write(self, data):
        pass

    async def close(self):
        pass


def make_manager(**kw):
    conns: list[StubConnection] = []

    def factory(config, on_data, on_closed):
        conn = StubConnection(on_data, on_closed)
        if isinstance(config, SerialConfig) and config.port == "BAD":
            conn.open_error = HongTermError("CONNECT_FAILED", "no such port")
        conns.append(conn)
        return conn

    manager = SessionManager(factory, **kw)
    log: list[tuple[str, object]] = []
    manager.add_listener(lambda kind, payload: log.append((kind, payload)))
    return manager, conns, log


async def fails(awaitable, code: str) -> HongTermError:
    with pytest.raises(HongTermError) as info:
        await asyncio.wait_for(awaitable, 2)
    assert info.value.code == code
    return info.value


async def test_open_get_close():
    manager, _, log = make_manager(default_ai_mode=AiMode.READ_ONLY)
    session = await manager.open(DemoConfig(), name="board")
    assert manager.get(session.id) is session
    assert (session.name, session.ai_mode) == ("board", AiMode.READ_ONLY)
    await manager.close(session.id)
    assert manager.sessions() == []
    kinds = [kind for kind, _ in log if kind != "session_state"]
    assert kinds == ["session_added", "disconnect_requested", "session_removed"]
    assert log[-1] == ("session_removed", session.id)
    with pytest.raises(HongTermError, match="No session"):
        manager.get(session.id)
    await fails(manager.close(session.id), "NOT_FOUND")


async def test_failed_open_leaves_no_session():
    manager, _, log = make_manager()
    await fails(manager.open(SerialConfig("BAD")), "CONNECT_FAILED")
    assert manager.sessions() == []
    assert log[-1][0] == "session_removed"


async def test_serial_port_is_opened_once():
    manager, conns, _ = make_manager()
    first = await manager.open(SerialConfig("COMX"))
    error = await fails(manager.open(SerialConfig("\\\\.\\comx")), "ALREADY_OPEN")
    assert first.id in error.message
    assert len(conns) == 1
    conns[0]._on_closed(OSError("unplugged"))
    second = await manager.open(SerialConfig("COMX"))
    await fails(first.connect(), "ALREADY_OPEN")
    assert first.state is SessionState.CONNECTION_LOST
    await second.disconnect()
    await first.connect()


async def test_opened_by():
    manager, _, _ = make_manager()
    assert (await manager.open(DemoConfig())).opened_by is Source.HUMAN
    assert (await manager.open(DemoConfig(), source=Source.AI)).opened_by is Source.AI


async def test_reconnect_with_new_settings():
    manager, conns, _ = make_manager()
    session = await manager.open(SerialConfig("COMX"))
    await manager.reconnect(session.id)
    assert len(conns) == 2 and session.state is SessionState.CONNECTED
    await fails(manager.reconnect(session.id, config=SerialConfig("COMY")), "INVALID_ARGUMENT")
    assert session.state is SessionState.CONNECTED
    await manager.reconnect(session.id, config=SerialConfig("COMX", 9600))
    assert (session.config.baudrate, session.name) == (9600, "COMX 9600")


async def test_closed_session_cannot_reopen_its_port():
    manager, conns, log = make_manager()
    session = await manager.open(SerialConfig("COMX"))
    approval = await ask(manager, session)
    await manager.close(session.id)
    await fails(approval, "NOT_FOUND")
    assert "approval_done" in [kind for kind, _ in log]
    await fails(manager.reconnect(session.id), "NOT_FOUND")
    await fails(session.connect(), "NOT_FOUND")
    assert len(conns) == 1


async def test_reconnect_to_a_port_used_elsewhere_keeps_the_settings():
    manager, _, _ = make_manager()
    old = await manager.open(SerialConfig("COMX"))
    await old.disconnect()
    await manager.open(SerialConfig("COMX"))
    await fails(manager.reconnect(old.id, config=SerialConfig("COMX", 9600)), "ALREADY_OPEN")
    assert old.config.baudrate == 115200


async def test_disconnect_request_is_announced_in_every_state():
    manager, _, log = make_manager()
    session = await manager.open(DemoConfig())
    await manager.reconnect(session.id)
    requested = ("disconnect_requested", session)
    assert requested not in log
    await session.disconnect()
    await session.disconnect()
    assert log.count(requested) == 2


async def test_close_all_prevents_a_queued_reconnect():
    manager, conns, _ = make_manager()
    first = await manager.open(SerialConfig("COMX"))
    await manager.open(SerialConfig("COMY"))
    release = asyncio.Event()
    conns[1].close = release.wait
    closing = asyncio.create_task(manager.close_all())
    await asyncio.sleep(0)
    reconnect = asyncio.create_task(manager.reconnect(first.id))
    await fails(reconnect, "NOT_FOUND")
    release.set()
    await asyncio.wait_for(closing, 2)
    assert manager.sessions() == [] and len(conns) == 2
    assert first.state is SessionState.DISCONNECTED


async def test_close_all():
    manager, _, _ = make_manager()
    sessions = [await manager.open(DemoConfig()) for _ in range(3)]
    await manager.close_all()
    assert manager.sessions() == []
    assert {s.state for s in sessions} == {SessionState.DISCONNECTED}


async def ask(manager, session=None):
    task = asyncio.create_task(manager.request_approval(session, "Open COM3", "COM3 115200"))
    await asyncio.sleep(0)
    return task


@pytest.mark.parametrize("allow", [True, False])
async def test_approval_answer(allow):
    manager, _, log = make_manager()
    task = await ask(manager)
    kind, request = log[-1]
    assert (kind, request.summary, request.session_id) == ("approval", "Open COM3", "")
    manager.resolve_approval("unknown", True)
    manager.resolve_approval(request.id, allow)
    manager.resolve_approval(request.id, not allow)  # a second click changes nothing
    if allow:
        await asyncio.wait_for(task, 1)
    else:
        await fails(task, "DENIED")
    assert log[-1] == ("approval_done", request.id)


async def test_approval_timeout_and_cancel():
    manager, _, log = make_manager(approval_timeout=0.02)
    await fails(await ask(manager), "APPROVAL_TIMEOUT")
    task = await ask(manager)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert log[-1][0] == "approval_done"
    assert not manager._approvals


async def test_approval_without_a_user_interface_is_denied():
    manager = SessionManager(lambda *a: StubConnection(*a[1:]))
    await fails(manager.request_approval(None, "x", "y"), "DENIED")


async def test_stop_wins_over_a_simultaneous_allow():
    manager, _, log = make_manager()
    session = await manager.open(DemoConfig())
    task = await ask(manager, session)
    manager.resolve_approval(log[-1][1].id, True)
    session.stop_ai()
    await fails(task, "AI_STOPPED")
    await fails(manager.request_approval(session, "x", "y"), "AI_STOPPED")


async def test_ai_write_goes_through_manager_approval():
    manager, _, log = make_manager()
    session = await manager.open(DemoConfig())
    task = asyncio.create_task(session.send_ai(b"ls\r", summary="Run ls"))
    await asyncio.sleep(0.01)
    request = log[-1][1]
    assert (request.session_id, request.detail) == (session.id, "ls\\r")
    manager.resolve_approval(request.id, True)
    assert await asyncio.wait_for(task, 1) == session.stream.last_seq


async def test_broken_listener_is_isolated():
    manager = SessionManager(lambda *a: StubConnection(*a[1:]))
    seen = []
    manager.add_listener(lambda kind, payload: 1 / 0)
    remove = manager.add_listener(lambda kind, payload: seen.append((kind, payload)))
    manager.set_ai_activity(AiState.WAITING, "ls")
    remove()
    manager.set_ai_activity(AiState.IDLE)
    assert seen == [("ai_activity", (AiState.WAITING, "ls"))]


# ---- runtime


def test_runtime_runs_and_cancels_on_stop():
    runtime = CoreRuntime()
    runtime.start()
    cancelled, called = threading.Event(), threading.Event()

    async def forever():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def thread_name():
        return threading.current_thread().name

    try:
        assert runtime.submit(thread_name()).result(2) == "hongterm-core"
        runtime.call(called.set)
        assert called.wait(2)
        pending = runtime.submit(forever())
        assert runtime.submit(asyncio.sleep(0, "x")).result(2) == "x"
    finally:
        runtime.stop(2)
    assert cancelled.is_set() and pending.cancelled()
    assert not runtime._thread.is_alive()
    runtime.stop()
    with pytest.raises(RuntimeError):
        runtime.submit(forever())
    with pytest.raises(RuntimeError):
        runtime.call(print)


def test_runtime_stop_survives_a_stubborn_task():
    runtime = CoreRuntime()
    runtime.start()
    release = threading.Event()
    started = threading.Event()

    async def stubborn():
        started.set()
        while not release.is_set():
            try:
                await asyncio.sleep(0.02)
            except asyncio.CancelledError:
                pass

    runtime.submit(stubborn())
    assert started.wait(2)
    runtime.stop(0.1)
    release.set()
    assert not runtime._thread.is_alive()
