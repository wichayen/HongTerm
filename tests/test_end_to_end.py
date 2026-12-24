"""Everything except the GUI, for real: core thread, serial worker threads over socket://,
MCP over HTTP with the SDK client, and log files. The board and the AI client run on the
test's own event loop, so all traffic crosses threads as it does in the application."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import Implementation

from hongterm.connections import fake_board
from hongterm.connections.factory import make_factory
from hongterm.core.manager import ApprovalRequest, SessionManager
from hongterm.core.models import (
    AiMode,
    AiState,
    Direction,
    Event,
    HongTermError,
    SerialConfig,
    SessionState,
    Source,
)
from hongterm.core.runtime import CoreRuntime
from hongterm.core.session import Session
from hongterm.mcp_server.service import McpService
from hongterm.storage.secrets import SecretStore
from hongterm.storage.session_log import LogController
from hongterm.storage.settings import Settings

PROMPT = "petalinux@pynq-z2:~$ "
WAIT = 10.0


class Desk:
    """The human's side: opens sessions, types and answers approvals."""

    def __init__(self, tmp_path: Path, port: int) -> None:
        self.settings = Settings(mcp_port=0, log_dir=str(tmp_path / "logs"), log_raw=True)
        self.secrets = SecretStore.with_backend(None)
        self.logs = LogController(self.settings)
        self.config = SerialConfig(f"socket://127.0.0.1:{port}")
        self.manager = SessionManager(
            make_factory(None, tmp_path / "known_hosts"), approval_timeout=0.5
        )
        self.service = McpService(self.manager, self.settings, self.secrets, self.logs)
        self.runtime = CoreRuntime()
        self.answer: bool | None = None  # None = nobody clicks
        self.approvals: list[ApprovalRequest] = []
        self.activity: list[AiState] = []
        self.results: list[str] = []  # everything the AI was ever told
        self.manager.add_listener(self._on_change)

    def _on_change(self, kind: str, payload: Any) -> None:
        if kind == "ai_activity":
            self.activity.append(payload[0])
        elif kind == "approval":
            self.approvals.append(payload)
            if self.answer is not None:
                self.runtime.call(self.manager.resolve_approval, payload.id, self.answer)

    async def core[T](self, coro: Coroutine[Any, Any, T]) -> T:
        return await asyncio.wait_for(asyncio.wrap_future(self.runtime.submit(coro)), WAIT)

    async def open(self, mode: AiMode = AiMode.AUTO) -> Session:
        session = await self.core(self.manager.open(self.config))
        self.runtime.call(session.set_ai_mode, mode)
        await until(lambda: session.current_line() == PROMPT and session.ai_mode is mode)
        return session

    async def type(self, session: Session, keys: str) -> None:
        for key in keys:
            await self.core(session.send_human(key.encode()))

    @asynccontextmanager
    async def client(self) -> AsyncIterator[Client]:
        headers = {"Authorization": f"Bearer {self.secrets.mcp_token()}"}
        async with httpx2.AsyncClient(headers=headers, timeout=WAIT) as http:
            transport = streamable_http_client(self.service.url, http_client=http)
            info = Implementation(name="e2e-agent", version="1")
            async with Client(transport, client_info=info) as client:
                yield client

    async def call(self, client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
        result = await asyncio.wait_for(client.call_tool(tool, arguments), WAIT)
        self.results.append(repr(result))
        return result.structured_content

    async def code(self, client: Client, tool: str, **arguments: Any) -> str:
        return (await self.call(client, tool, **arguments))["error"]["code"]


async def until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(WAIT):
        while not condition():
            await asyncio.sleep(0.01)


def events(session: Session, direction: Direction) -> list[Event]:
    return [e for e in session.stream.read(0, 100_000).events if e.direction is direction]


def sent(session: Session, source: Source) -> bytes:
    return b"".join(e.data for e in events(session, Direction.TX) if e.source is source)


def echoed(session: Session, source: Source) -> bytes:
    return b"".join(
        e.data[span.start : span.end]
        for e in events(session, Direction.RX)
        for span in e.spans
        if span.source is source
    )


def received(session: Session) -> bytes:
    return b"".join(e.data for e in events(session, Direction.RX))


@pytest.fixture
async def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Desk]:
    monkeypatch.setenv("HONGTERM_HOME", str(tmp_path))
    monkeypatch.setitem(Session.send_ai.__kwdefaults__, "wait_human", 0.3)  # normally 10 s
    board = await fake_board.serve_fake_board()
    desk = Desk(tmp_path, board.sockets[0].getsockname()[1])
    desk.runtime.start()
    try:
        await desk.core(desk.service.start())
        yield desk
    finally:
        await desk.core(desk.service.stop())
        await desk.core(desk.manager.close_all())
        await asyncio.to_thread(desk.runtime.stop)
        await asyncio.to_thread(desk.logs.stop_all)
        board.close()
        await asyncio.wait_for(board.wait_closed(), WAIT)


async def test_ai_uses_the_session_the_human_opened(desk: Desk) -> None:
    session = await desk.open()
    async with desk.client() as ai:
        (listed,) = (await desk.call(ai, "list_sessions"))["sessions"]
        assert (listed["session_id"], listed["state"]) == (session.id, "CONNECTED")
        await desk.type(session, "whoami\r")
        await until(lambda: received(session).endswith(b"petalinux\r\n" + PROMPT.encode()))
        result = await desk.call(
            ai, "run_command", session_id=session.id, command="uname -m", capture_exit_code=True
        )
    assert (result["status"], result["output"], result["exit_code"]) == ("completed", "armv7l", 0)

    assert sent(session, Source.HUMAN) == b"whoami\r"
    assert sent(session, Source.AI).startswith(b"uname -m")
    assert echoed(session, Source.HUMAN).strip() == b"whoami"
    assert echoed(session, Source.AI).strip() == sent(session, Source.AI).strip()


async def test_two_consumers_read_the_same_events(desk: Desk) -> None:
    session = await desk.open()
    async with desk.client() as ai:
        await desk.call(ai, "run_command", session_id=session.id, command="hostname")
        pages = [await desk.call(ai, "read_terminal", session_id=session.id) for _ in range(2)]
    assert pages[0] == pages[1] and "pynq-z2" in pages[0]["output"]
    slow: list[Event] = []
    while batch := session.stream.read(slow[-1].seq if slow else 0, 1).events:
        slow += batch
    assert tuple(slow) == session.stream.read(0, 100_000).events
    assert [event.seq for event in slow] == list(range(1, len(slow) + 1))


async def test_the_same_port_is_not_opened_twice(desk: Desk) -> None:
    session = await desk.open()
    with pytest.raises(HongTermError, match=session.id) as error:
        await desk.core(desk.manager.open(desk.config))
    assert error.value.code == "ALREADY_OPEN"
    assert desk.manager.sessions() == [session] and session.state is SessionState.CONNECTED


async def test_ai_does_not_append_to_a_half_typed_line(desk: Desk) -> None:
    session = await desk.open()
    await desk.type(session, "echo mi")
    async with desk.client() as ai:
        assert await desk.code(ai, "run_command", session_id=session.id, command="pwd") == "HUMAN_BUSY"
        assert sent(session, Source.AI) == b""
        await desk.type(session, "ne\r")
        await until(lambda: session.current_line() == PROMPT and b"\nmine\r\n" in received(session))
        result = await desk.call(ai, "run_command", session_id=session.id, command="pwd")
    assert result["output"] == "/home/petalinux"


async def test_ctrl_v_enter_does_not_free_the_line(desk: Desk) -> None:
    session = await desk.open()
    await desk.type(session, "echo a\x16\r")
    async with desk.client() as ai:
        assert await desk.code(ai, "run_command", session_id=session.id, command="pwd") == "HUMAN_BUSY"
    assert sent(session, Source.AI) == b""


async def test_half_typed_line_blocks_ai_after_a_reconnect(desk: Desk) -> None:
    session = await desk.open()
    await desk.type(session, "echo rm -rf /data/")
    await desk.core(desk.manager.reconnect(session.id))
    await until(lambda: session.current_line() == PROMPT)
    async with desk.client() as ai:
        assert await desk.code(ai, "run_command", session_id=session.id, command="pwd") == "HUMAN_BUSY"
        desk.runtime.call(session.reset_human_line)  # the user confirms that the line is empty
        await until(lambda: not session.human_line_pending)
        result = await desk.call(ai, "run_command", session_id=session.id, command="pwd")
    assert result["output"] == "/home/petalinux"


async def test_ai_command_does_not_become_a_password(desk: Desk) -> None:
    session = await desk.open()
    await desk.type(session, "sudo whoami\r")
    await until(lambda: session.current_line().startswith("[sudo] password"))
    await desk.type(session, "wrong")
    async with desk.client() as ai:
        queued = asyncio.create_task(
            desk.code(ai, "run_command", session_id=session.id, command="uname")
        )
        await until(lambda: AiState.SENDING in desk.activity)
        await desk.type(session, "\r")
        assert await queued == "HUMAN_BUSY"
        assert sent(session, Source.AI) == b""
        await until(lambda: session.current_line().startswith("[sudo] password"))
        await desk.type(session, "petalinux\r")
        await until(lambda: session.current_line() == PROMPT)
        await asyncio.sleep(0.3)  # AI waits for 0.2 s of silence after a password
        result = await desk.call(ai, "run_command", session_id=session.id, command="whoami")
    assert result["output"] == "petalinux" and sent(session, Source.AI) == b"whoami\r"
    assert sent(session, Source.HUMAN) == b"sudo whoami\r"


async def test_ai_cannot_stop_the_log_of_the_human(desk: Desk) -> None:
    session = await desk.open()
    await asyncio.to_thread(desk.logs.start, session)
    async with desk.client() as ai:
        assert await desk.code(ai, "stop_logging", session_id=session.id) == "DENIED"
    assert desk.logs.info(session.id)["active"]


async def test_ask_mode_approve_deny_and_timeout(desk: Desk) -> None:
    session = await desk.open(AiMode.ASK)
    command = {"session_id": session.id, "command": "whoami"}
    async with desk.client() as ai:
        desk.answer = False
        assert await desk.code(ai, "run_command", **command) == "DENIED"
        desk.answer = None
        assert await desk.code(ai, "run_command", **command) == "APPROVAL_TIMEOUT"
        assert sent(session, Source.AI) == b""
        desk.answer = True
        desk.activity.clear()
        assert (await desk.call(ai, "run_command", **command))["output"] == "petalinux"
    assert [request.detail for request in desk.approvals] == ["whoami\\r"] * 3
    assert sent(session, Source.AI) == b"whoami\r"
    shown = [s for s in desk.activity if s is not AiState.IDLE]
    assert shown[-3:] == [AiState.APPROVAL, AiState.SENDING, AiState.WAITING]


async def test_read_only_mode(desk: Desk) -> None:
    session = await desk.open(AiMode.READ_ONLY)
    async with desk.client() as ai:
        for tool, arguments in (
            ("run_command", {"command": "ls"}),
            ("send_command", {"text": "ls"}),
            ("send_raw_data", {"hex_data": "03"}),
            ("disconnect", {}),
        ):
            assert await desk.code(ai, tool, session_id=session.id, **arguments) == "READ_ONLY"
        page = await desk.call(ai, "read_terminal", session_id=session.id)
    assert PROMPT.strip() in page["output"]
    assert sent(session, Source.AI) == b"" and desk.approvals == []


async def test_stop_ai_aborts_a_waiting_command(desk: Desk) -> None:
    session = await desk.open()
    async with desk.client() as ai:
        waiting = asyncio.create_task(
            desk.code(ai, "run_command", session_id=session.id, command="sleep 60", timeout=60)
        )
        await until(lambda: b"sleep 60\r\n" in received(session))
        desk.runtime.call(session.stop_ai)
        assert await asyncio.wait_for(waiting, 2) == "AI_STOPPED"
        assert await desk.code(ai, "send_command", session_id=session.id, text="ls") == "AI_STOPPED"
        await desk.type(session, "\x03")  # the human still controls the terminal
        await until(lambda: session.current_line() == PROMPT)
        desk.runtime.call(session.resume_ai)
        await until(lambda: not session.ai_stopped)
        assert (await desk.call(ai, "run_command", session_id=session.id, command="whoami"))["output"]


async def test_sudo_password_is_recorded_nowhere(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    password = "Zx9-hunter2"
    monkeypatch.setattr(fake_board, "_PASSWORD", password)
    session = await desk.open()
    async with desk.client() as ai:
        path = Path((await desk.call(ai, "start_logging", session_id=session.id))["path"])
        waiting = asyncio.create_task(
            desk.call(ai, "run_command", session_id=session.id, command="sudo whoami")
        )
        await until(lambda: session.current_line().startswith("[sudo] password"))
        await desk.type(session, password + "\r")
        assert (await waiting)["output"].endswith("root")
        await desk.call(ai, "read_terminal", session_id=session.id)
        await desk.call(ai, "get_recent_output", session_id=session.id)
        await desk.call(ai, "get_session_info", session_id=session.id)
        await desk.call(ai, "stop_logging", session_id=session.id)
    await until(lambda: desk.logs.info(session.id)["finished"])

    (hidden,) = [e for e in events(session, Direction.TX) if e.sensitive]
    assert hidden.source is Source.HUMAN and hidden.data == b""
    files = [file.read_bytes() for file in path.parent.iterdir()]
    assert len(files) == 2 and b"[hidden input]" in path.read_bytes()
    everything = [repr(session.stream.read(0, 100_000)), *map(repr, files), *desk.results]
    assert not [text for text in everything if password in text]
    # The recorded keys must not spell it out one by one either.
    typed = sent(session, Source.HUMAN) + sent(session, Source.AI)
    assert typed == b"sudo whoami\r"


async def test_stopping_mcp_keeps_the_terminal(desk: Desk) -> None:
    session = await desk.open()
    async with desk.client() as ai:
        await desk.call(ai, "list_sessions")
        await desk.core(desk.service.stop())
    assert not desk.service.running and session.state is SessionState.CONNECTED
    await desk.type(session, "echo still here\r")
    await until(lambda: b"\nstill here\r\n" in received(session))
    await desk.core(desk.service.start())
    async with desk.client() as ai:
        assert len((await desk.call(ai, "list_sessions"))["sessions"]) == 1


async def test_flood_arrives_complete_and_in_order(desk: Desk) -> None:
    count = 8000
    session = await desk.open()
    path = desk.logs.start(session)
    async with desk.client() as ai:
        result = await desk.call(ai, "run_command", session_id=session.id, command=f"flood {count}")
        assert result["status"] == "completed" and result["dropped"] == 0
        assert result["truncated"] and "characters omitted" in result["output"]
        text, cursor, more = "", 0, True
        while more:
            page = await desk.call(
                ai, "read_terminal", session_id=session.id, cursor=cursor, max_chars=100_000
            )
            assert page["dropped"] == 0 and not page["truncated"]
            text, cursor, more = text + page["output"], page["next_cursor"], page["more_available"]
    await asyncio.to_thread(desk.logs.stop, session.id)
    await until(lambda: desk.logs.info(session.id)["finished"])
    expected = list(range(1, count + 1))
    for name, content in (
        ("stream", received(session).decode()),
        ("log", path.read_text(encoding="utf-8")),
        ("ai", text),
    ):
        lines = re.findall(rf"flood line (\d+) of {count}\b", content)
        assert [int(number) for number in lines] == expected, name
