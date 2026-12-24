"""The MCP server over real HTTP on 127.0.0.1, against real sessions and the simulated board."""

from __future__ import annotations

import asyncio
import json
import socket
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import Implementation

from hongterm.connections.base import Connection
from hongterm.connections.demo_conn import DemoConnection
from hongterm.core.event_stream import EventStream
from hongterm.core.manager import SessionManager
from hongterm.core.models import (
    AiMode,
    AiState,
    ConnectionConfig,
    DemoConfig,
    Direction,
    HongTermError,
    SerialConfig,
    SessionState,
    Source,
    SshConfig,
    TelnetConfig,
)
from hongterm.core.runtime import CoreRuntime
from hongterm.core.session import Session
from hongterm.mcp_server.service import McpService
from hongterm.mcp_server.tools import _recent_output
from hongterm.storage.secrets import SecretStore
from hongterm.storage.session_log import LogController
from hongterm.storage.settings import Settings

PROMPT = "petalinux@pynq-z2:~$"


class ScriptedConnection(Connection):
    """Answers each write from inside write(), that is before the TX event is published."""

    def __init__(self, on_data, on_closed, answer: Callable[[bytes], bytes]) -> None:
        super().__init__(on_data, on_closed)
        self._answer = answer

    async def open(self) -> None:
        pass

    async def write(self, data: bytes) -> None:
        if reply := self._answer(data):
            self._on_data(reply)

    async def close(self) -> None:
        pass

    def lose(self) -> None:
        self._on_closed(OSError("cable unplugged"))


class Bench:
    """Service, manager and a human who answers approval requests."""

    def __init__(self, tmp_path: Path) -> None:
        self.settings = Settings(mcp_port=0, log_dir=str(tmp_path / "logs"))
        self.secrets = SecretStore.with_backend(None)
        self.logs = LogController(self.settings)
        self.opened: list[ConnectionConfig] = []
        self.script: Callable[[bytes], bytes] | None = None
        self.connection: Connection | None = None
        self.manager = SessionManager(self._connect, default_ai_mode=AiMode.AUTO, approval_timeout=2.0)
        self.allow: bool | None = True
        self.approvals: list[Any] = []
        self.activity: list[AiState] = []
        self.manager.add_listener(self._on_change)
        self.service = McpService(self.manager, self.settings, self.secrets, self.logs)

    def _connect(self, config, on_data, on_closed) -> Connection:
        # Never a real transport: a serial config gets a simulated board as well.
        self.opened.append(config)
        if self.script:
            self.connection = ScriptedConnection(on_data, on_closed, self.script)
        else:
            self.connection = DemoConnection(
                config if isinstance(config, DemoConfig) else DemoConfig(), on_data, on_closed
            )
        return self.connection

    def _on_change(self, kind: str, value: Any) -> None:
        if kind == "ai_activity":
            self.activity.append(value[0])
        if kind == "approval":
            self.approvals.append(value)
            if self.allow is not None:
                asyncio.get_running_loop().call_soon(self.manager.resolve_approval, value.id, self.allow)

    async def open_board(self) -> Session:
        session = await self.manager.open(DemoConfig())
        await until(lambda: session.current_line().strip() == PROMPT)
        return session

    async def open_script(self, script: Callable[[bytes], bytes]) -> Session:
        self.script = script
        return await self.manager.open(DemoConfig())

    @asynccontextmanager
    async def client(self, mode: str = "auto", token: str | None = None) -> AsyncIterator[Client]:
        headers = {"Authorization": f"Bearer {token or self.secrets.mcp_token()}"}
        async with httpx2.AsyncClient(headers=headers, timeout=10) as http:
            transport = streamable_http_client(self.service.url, http_client=http)
            info = Implementation(name="test-agent", version="1")
            async with Client(transport, mode=mode, client_info=info) as client:
                yield client

    async def post(self, **headers: str) -> httpx2.Response:
        base = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "raw", "version": "1"},
            },
        }
        async with httpx2.AsyncClient(timeout=5) as http:
            return await http.post(self.service.url, headers=base | headers, json=body)

    @property
    def bearer(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.secrets.mcp_token()}"}


async def until(condition: Callable[[], object], timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


async def ok(client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
    result = await asyncio.wait_for(client.call_tool(tool, arguments), 10)
    assert not result.is_error, result.content
    return result.structured_content


async def fails(client: Client, tool: str, **arguments: Any) -> str:
    result = await asyncio.wait_for(client.call_tool(tool, arguments), 10)
    assert result.is_error, result.structured_content
    assert json.loads(result.content[0].text) == result.structured_content
    assert result.structured_content["error"]["message"]
    return result.structured_content["error"]["code"]


@pytest.fixture
async def bench(tmp_path: Path) -> AsyncIterator[Bench]:
    bench = Bench(tmp_path)
    await bench.service.start()
    try:
        yield bench
    finally:
        await asyncio.wait_for(bench.service.stop(), 10)
        await bench.manager.close_all()
        await asyncio.to_thread(bench.logs.stop_all)


# --- HTTP ----------------------------------------------------------------------------------


async def test_requests_without_the_right_token_are_rejected(bench: Bench) -> None:
    token = bench.secrets.mcp_token()
    for value in (None, "", token, "Bearer", "Bearer wrong", f"Basic {token}", f"Bearer {token}x"):
        response = await bench.post(**({"Authorization": value} if value is not None else {}))
        assert response.status_code == 401
        assert token not in response.text
    assert bench.service.clients() == []
    assert bench.activity == []
    assert (await bench.post(**bench.bearer)).status_code == 200


async def test_rotated_token_takes_effect_at_once(bench: Bench) -> None:
    old = bench.bearer
    bench.secrets.rotate_mcp_token()
    assert (await bench.post(**old)).status_code == 401
    assert (await bench.post(**bench.bearer)).status_code == 200


async def test_host_and_origin_are_validated(bench: Bench) -> None:
    port = httpx2.URL(bench.service.url).port
    assert (await bench.post(**bench.bearer, Host="evil.example")).status_code == 421
    assert (await bench.post(**bench.bearer, Host=f"evil.example:{port}")).status_code == 421
    assert (await bench.post(**bench.bearer, Origin="http://evil.example")).status_code == 403
    assert (await bench.post(**bench.bearer, Origin=f"http://127.0.0.1:{port}")).status_code == 200


async def test_listens_on_loopback_only(bench: Bench) -> None:
    listener = bench.service._server.servers[0].sockets[0]
    assert listener.getsockname()[0] == "127.0.0.1"


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_client_is_seen_and_forgotten(bench: Bench, mode: str) -> None:
    async with bench.client(mode) as client:
        assert await ok(client, "list_sessions") == {"sessions": []}
        assert bench.service.clients() == ["test-agent"]
        assert bench.activity[-1] is AiState.IDLE
    await bench.service.stop()
    assert bench.service.clients() == []
    assert bench.activity[-1] is AiState.DISCONNECTED


async def test_wrong_token_fails_in_the_sdk_client(bench: Bench) -> None:
    with pytest.raises(BaseException) as error:  # the SDK may wrap it in an ExceptionGroup
        async with asyncio.timeout(5), bench.client(token="wrong") as client:
            await client.list_tools()
    assert not isinstance(error.value, TimeoutError)


async def test_restart_on_the_same_port_keeps_sessions(bench: Bench) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        await ok(client, "list_sessions")
        bench.settings.mcp_port = httpx2.URL(bench.service.url).port
        url = bench.service.url
        for _ in range(2):
            await bench.service.stop()
            assert not bench.service.running
            await bench.service.start()
            assert bench.service.running and bench.service.url == url
            async with bench.client("legacy") as again:
                assert len((await ok(again, "list_sessions"))["sessions"]) == 1
    assert session.state is SessionState.CONNECTED


async def test_start_and_stop_are_idempotent(bench: Bench) -> None:
    url = bench.service.url
    await bench.service.start()
    assert bench.service.url == url
    await asyncio.gather(bench.service.stop(), bench.service.stop())
    assert not bench.service.running
    with pytest.raises(httpx2.TransportError):
        async with httpx2.AsyncClient(timeout=0.3) as http:
            await http.get(url)


async def test_startup_failure_is_reported(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(self: Any, sockets: Any = None) -> None:
        raise OSError("no")

    await bench.service.stop()
    with monkeypatch.context() as patch:
        patch.setattr("uvicorn.Server.startup", broken)
        with pytest.raises(HongTermError) as error:
            await asyncio.wait_for(bench.service.start(), 5)
        assert error.value.code == "INTERNAL" and not bench.service.running
    await bench.service.start()
    assert bench.service.running


async def test_disconnected_client_releases_the_session(bench: Bench) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.3):
                await client.call_tool("run_command", {"session_id": session.id, "command": "sleep 30"})
        await until(lambda: bench.activity[-1] is AiState.IDLE)
        assert not (await ok(client, "list_sessions"))["sessions"][0]["command_running"]


async def test_core_runtime_thread_can_host_the_service(tmp_path: Path) -> None:
    runtime = CoreRuntime()
    runtime.start()
    try:
        async def build() -> Bench:
            bench = Bench(tmp_path)
            await bench.service.start()
            return bench

        bench = await asyncio.wait_for(asyncio.wrap_future(runtime.submit(build())), 5)
        async with bench.client() as client:
            assert await ok(client, "list_sessions") == {"sessions": []}
        await asyncio.wait_for(asyncio.wrap_future(runtime.submit(bench.service.stop())), 5)
    finally:
        await asyncio.to_thread(runtime.stop)


async def test_port_in_use_is_reported(bench: Bench, tmp_path: Path) -> None:
    with socket.create_server(("127.0.0.1", 0)) as other:
        bench.settings.mcp_port = other.getsockname()[1]
        await bench.service.stop()
        with pytest.raises(HongTermError) as error:
            await bench.service.start()
        assert error.value.code == "CONNECT_FAILED"
        assert str(bench.settings.mcp_port) in error.value.message
        assert not bench.service.running
    await bench.service.start()
    assert bench.service.running


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_stopping_ends_a_waiting_command(
    bench: Bench, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    session = await bench.open_board()
    async with bench.client(mode) as client:
        call = asyncio.create_task(fails(client, "run_command", session_id=session.id, command="sleep 30"))
        await until(lambda: AiState.WAITING in bench.activity)
        started = time.monotonic()
        await asyncio.wait_for(bench.service.stop(), 5)
        assert time.monotonic() - started < 2.5
        assert await call == "AI_STOPPED"
    assert session.state is SessionState.CONNECTED
    assert bench.activity[-1] is AiState.DISCONNECTED
    assert not [r for r in caplog.records if r.levelname == "ERROR" and "client" not in r.name]


async def drop_call(bench: Bench, tool: str, reached: Callable[[], object], **arguments: Any) -> None:
    """Call a tool over the 2025-06-18 protocol, whose calls survive their client, and vanish."""
    headers = bench.bearer | {"Accept": "application/json, text/event-stream"}
    hello = await bench.post(**bench.bearer)
    headers |= {"Mcp-Session-Id": hello.headers["mcp-session-id"], "MCP-Protocol-Version": "2025-06-18"}
    async with httpx2.AsyncClient(headers=headers, timeout=5) as http:
        ready = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        assert (await http.post(bench.service.url, json=ready)).status_code == 202
        call = {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }  # fmt: skip
        request = asyncio.create_task(http.post(bench.service.url, json=call))
        await until(reached)
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


async def test_approval_ends_with_the_client_that_asked(bench: Bench) -> None:
    session = await bench.open_board()
    session.set_ai_mode(AiMode.ASK)
    bench.allow = None
    done: list[object] = []
    bench.manager.add_listener(lambda kind, value: done.append(value) if kind == "approval_done" else None)
    await drop_call(
        bench, "run_command", lambda: bench.approvals, session_id=session.id, command="echo ghost"
    )
    await until(lambda: done, 1.0)
    await drop_call(bench, "connect_serial", lambda: len(bench.approvals) == 2, port="COM250")
    await until(lambda: len(done) == 2, 1.0)
    for request in bench.approvals:
        bench.manager.resolve_approval(request.id, True)
    await asyncio.sleep(0.1)
    assert "ghost" not in session.text_tail() and len(bench.opened) == 1


async def test_command_of_a_dead_client_can_be_abandoned(bench: Bench) -> None:
    session = await bench.open_board()
    await drop_call(
        bench, "run_command", lambda: AiState.WAITING in bench.activity,
        session_id=session.id, command="sleep 30", timeout=600,
    )  # fmt: skip
    async with bench.client() as client:
        busy = await client.call_tool("run_command", {"session_id": session.id, "command": "pwd"})
        error = busy.structured_content["error"]
        assert error["code"] == "AI_BUSY" and "sleep 30" in error["message"]
        assert " s in this session" in error["message"]
        call = asyncio.create_task(
            ok(client, "run_command", session_id=session.id, command="pwd", abandon_running=True)
        )
        await until(lambda: session.stream.read(0).events[-1].data == b"pwd\r")
        assert (await ok(client, "list_sessions"))["sessions"][0]["command_running"]
        await session.send_human(b"\x03pwd\r")
        assert "/home/petalinux" in (await call)["output"]
        assert not (await ok(client, "list_sessions"))["sessions"][0]["command_running"]


# --- run_command ---------------------------------------------------------------------------


async def test_run_command_on_the_board(bench: Bench) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        result = await ok(client, "run_command", session_id=session.id, command="uname -r")
        assert result["status"] == "completed" and result["completed_by"] == "prompt"
        assert result["output"] == "5.15.36-xilinx-v2022.2"
        assert result["transmitted"] and result["responded"] and not result["truncated"]
        assert "exit_code" not in result and "expect_found" not in result

        moved = await ok(client, "run_command", session_id=session.id, command="cd /proc")
        assert moved["completed_by"] == "changed_prompt" and moved["output"] == ""
        listing = await ok(client, "run_command", session_id=session.id, command="ls /")
        assert "proc" in listing["output"] and "\x1b" not in listing["output"]
        partial = await ok(client, "run_command", session_id=session.id, command="echo -n abc")
        assert partial["output"] == "abc"
    assert bench.activity[-1] is AiState.IDLE


async def test_human_input_during_a_command_is_reported(bench: Bench) -> None:
    session = await bench.open_board()

    async def run(command: str, human: bytes) -> dict[str, Any]:
        bench.activity.clear()
        call = asyncio.create_task(ok(client, "run_command", session_id=session.id, command=command, timeout=4))
        await until(lambda: AiState.WAITING in bench.activity)
        await session.send_human(human)
        return await call

    async with bench.client() as client:
        quiet = await ok(client, "run_command", session_id=session.id, command="true")
        assert not quiet["human_input"] and not quiet["interrupted"]
        stopped = await run("sleep 20", b"\x03")
        assert stopped["status"] == "completed" and stopped["human_input"] and stopped["interrupted"]
        # Text typed ahead stays behind the prompt.
        ahead = await run("sleep 0.3", b"ls")
        assert (ahead["status"], ahead["completed_by"]) == ("completed", "prompt")
        assert ahead["output"] == "" and ahead["human_input"] and not ahead["interrupted"]
        assert session.human_line_pending


async def test_edited_type_ahead_behind_a_short_prompt(bench: Bench) -> None:
    session = await bench.open_script(lambda data: b"")
    session._receive(b"# ")
    async with bench.client() as client:
        call = asyncio.create_task(
            ok(client, "run_command", session_id=session.id, command="sleep 1", timeout=3)
        )
        await until(lambda: AiState.WAITING in bench.activity)
        session._receive(b"sleep 1\r\n")
        await session.send_human(b"lx\x7fs")
        session._receive(b"lx\b \bs\r\n# ls")
        result = await call
    assert (result["status"], result["completed_by"]) == ("completed", "prompt")
    assert result["human_input"]


async def test_long_line_during_an_approval_does_not_block_the_loop(bench: Bench) -> None:
    session = await bench.open_script(lambda data: b"echo x\r\n" + b"a" * 50)
    session.set_ai_mode(AiMode.ASK)
    bench.allow = None
    async with bench.client() as client:
        call = asyncio.create_task(
            ok(client, "run_command", session_id=session.id, command="echo x", timeout=0.5)
        )
        await until(lambda: bench.approvals)
        for _ in range(16):
            session._receive(b"a" * 4096)
        started = time.perf_counter()
        bench.manager.resolve_approval(bench.approvals[0].id, True)
        assert (await call)["status"] == "timeout"
    assert time.perf_counter() - started < 2.5


async def test_reconnect_during_a_command_is_a_disconnect(bench: Bench) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        call = asyncio.create_task(ok(client, "run_command", session_id=session.id, command="sleep 30"))
        await until(lambda: AiState.WAITING in bench.activity)
        await session.reconnect()
        result = await call
    assert result["status"] == "disconnected" and result["completed_by"] is None


async def test_run_command_exit_code(bench: Bench) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        for command, code, output in (("true", 0, ""), ("cat /none", 1, "No such file"), ("nope", 127, "not found")):
            result = await ok(
                client, "run_command", session_id=session.id, command=command, capture_exit_code=True
            )
            assert result["exit_code"] == code
            assert output in result["output"] and "__HT_" not in result["output"]


async def test_run_command_timeout_then_continue(bench: Bench) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        result = await ok(
            client, "run_command", session_id=session.id, command="echo one; sleep 30", timeout=0.4
        )
        assert result["status"] == "timeout" and result["output"] == "one"
        await ok(client, "send_raw_data", session_id=session.id, hex_data="03")
        waited = await ok(
            client, "wait_for_text", session_id=session.id, text="$ ", cursor=result["next_cursor"], timeout=3
        )
        assert waited["status"] == "found" and "^C" in waited["output"]


async def test_run_command_expect_and_flood(bench: Bench) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        result = await ok(
            client, "run_command", session_id=session.id, command="echo ready; sleep 30", expect="ready"
        )
        assert result["status"] == "completed" and result["expect_found"] and result["output"] == "ready"
        await ok(client, "send_raw_data", session_id=session.id, hex_data="03")
        await until(lambda: session.current_line().strip() == PROMPT)
        flood = await ok(client, "run_command", session_id=session.id, command="flood 20000")
        assert flood["status"] == "completed" and flood["truncated"]
        assert "omitted" in flood["output"] and "line 20000" in flood["output"]
        page = await ok(
            client, "read_terminal", session_id=session.id, cursor=flood["start_cursor"], max_chars=5000
        )
        assert page["output"].startswith("flood 20000\nflood line 1 of")


async def test_response_published_before_the_tx_event(bench: Bench) -> None:
    session = await bench.open_script(lambda data: data + b"\nfast\r\n# ")
    async with bench.client() as client:
        result = await ok(client, "run_command", session_id=session.id, command="x")
        assert result["output"] == "fast\n#"  # the first prompt is a guess and stays visible
        assert (await ok(client, "run_command", session_id=session.id, command="y"))["completed_by"] == "prompt"
        sent = await ok(client, "send_command", session_id=session.id, text="z")
        found = await ok(client, "wait_for_text", session_id=session.id, text="fast", cursor=sent["cursor"])
        assert found["status"] == "found"


async def test_no_response_and_lost_connection(bench: Bench) -> None:
    session = await bench.open_script(lambda data: b"")
    async with bench.client() as client:
        silent = await ok(client, "run_command", session_id=session.id, command="x", timeout=0.1)
        assert silent["status"] == "timeout" and not silent["responded"] and silent["transmitted"]
        call = asyncio.create_task(ok(client, "run_command", session_id=session.id, command="x"))
        await until(lambda: bench.activity[-1] is AiState.WAITING)
        bench.connection.lose()
        assert (await call)["status"] == "disconnected"
        assert await fails(client, "run_command", session_id=session.id, command="x") == "NOT_CONNECTED"
    assert bench.activity[-1] is AiState.IDLE


async def test_only_one_run_command_per_session(bench: Bench) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        first = asyncio.create_task(
            ok(client, "run_command", session_id=session.id, command="sleep 30", timeout=0.5)
        )
        await until(lambda: AiState.WAITING in bench.activity)
        assert await fails(client, "run_command", session_id=session.id, command="ls") == "AI_BUSY"
        assert (await first)["status"] == "timeout"
        await ok(client, "send_raw_data", session_id=session.id, hex_data="03")
        await until(lambda: session.current_line().strip() == PROMPT)
        assert (await ok(client, "run_command", session_id=session.id, command="whoami"))["output"] == "petalinux"


async def test_new_call_ends_the_wait_of_an_earlier_one(bench: Bench) -> None:
    session = await bench.open_script(lambda data: b"")
    async with bench.client() as client:
        first = asyncio.create_task(fails(client, "run_command", session_id=session.id, command="boot"))
        await until(lambda: AiState.WAITING in bench.activity)
        second = await ok(
            client, "run_command", session_id=session.id, command="x", timeout=0.2, abandon_running=True
        )
        assert second["status"] == "timeout"
        assert await asyncio.wait_for(first, 1) == "AI_BUSY"


async def test_expect_is_checked_before_a_timeout_is_reported(bench: Bench) -> None:
    session = await bench.open_script(lambda data: b"READY\r\n")  # no echo
    async with bench.client() as client:
        result = await ok(
            client, "run_command", session_id=session.id, command="x", expect="READY", timeout=0.1
        )
    assert result["status"] == "completed" and result["expect_found"]


async def test_human_stops_the_ai(bench: Bench) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        for tool, arguments in (
            ("run_command", {"command": "sleep 30"}),
            ("wait_for_text", {"text": "never"}),
        ):
            bench.activity.clear()
            call = asyncio.create_task(fails(client, tool, session_id=session.id, **arguments))
            await until(lambda: AiState.WAITING in bench.activity)
            session.stop_ai()
            assert await call == "AI_STOPPED"
            assert await fails(client, "send_command", session_id=session.id, text="x") == "AI_STOPPED"
            assert bench.activity[-1] is AiState.IDLE
            session.resume_ai()


async def test_permission_errors(bench: Bench) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        session.set_ai_mode(AiMode.READ_ONLY)
        assert await fails(client, "run_command", session_id=session.id, command="ls") == "READ_ONLY"
        assert await fails(client, "disconnect", session_id=session.id) == "READ_ONLY"
        await ok(client, "read_terminal", session_id=session.id)
        session.set_ai_mode(AiMode.ASK)
        bench.allow = False
        assert await fails(client, "run_command", session_id=session.id, command="ls") == "DENIED"
        bench.allow = True
        result = await ok(client, "run_command", session_id=session.id, command="whoami")
        assert result["output"] == "petalinux"
        assert "whoami" in bench.approvals[-1].detail
    assert bench.activity[-1] is AiState.IDLE


async def test_prompt_changed_by_the_human_while_waiting_for_approval(bench: Bench) -> None:
    session = await bench.open_board()
    session.set_ai_mode(AiMode.ASK)
    bench.allow = None
    async with bench.client() as client:
        call = asyncio.create_task(ok(client, "run_command", session_id=session.id, command="pwd"))
        await until(lambda: bench.approvals)
        await session.send_human(b"cd /proc\r")
        await until(lambda: "/proc$" in session.current_line())
        await asyncio.sleep(0.3)
        bench.manager.resolve_approval(bench.approvals[0].id, True)
        result = await call
        assert result["output"] == "/proc" and result["completed_by"] == "prompt"


async def test_arguments_are_checked(bench: Bench) -> None:
    session = await bench.open_board()
    before = session.stream.last_seq
    bad: list[tuple[str, dict[str, Any]]] = [
        ("run_command", {"command": "a\nb"}),
        ("run_command", {"command": "  "}),
        ("run_command", {"command": "x" * 5000}),
        ("run_command", {"command": "x", "timeout": 0}),
        ("run_command", {}),
        ("send_command", {"text": "\x1b"}),
        ("send_command", {"text": "", "press_enter": False}),
        ("send_raw_data", {"hex_data": "zz"}),
        ("send_raw_data", {"hex_data": ""}),
        ("read_terminal", {"cursor": -1}),
        ("no_such_tool", {}),
    ]
    async with bench.client() as client:
        for tool, arguments in bad:
            assert await fails(client, tool, session_id=session.id, **arguments) == "INVALID_ARGUMENT", tool
        assert await fails(client, "run_command", session_id="nope", command="x") == "NOT_FOUND"
        assert await fails(client, "connect_serial", port="spy://COM1?file=x") == "INVALID_ARGUMENT"
    assert session.stream.last_seq == before
    assert len(bench.opened) == 1


async def test_unexpected_error_hides_its_text(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> list[Session]:
        raise RuntimeError("private detail")

    monkeypatch.setattr(bench.manager, "sessions", broken)
    async with bench.client() as client:
        result = await client.call_tool("list_sessions", {})
    assert result.structured_content["error"]["code"] == "INTERNAL"
    assert "private detail" not in result.content[0].text


# --- other tools ---------------------------------------------------------------------------


async def test_all_tools_are_described(bench: Bench) -> None:
    async with bench.client() as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert set(tools) == {
        "list_sessions", "get_session_info", "get_connection_status", "list_serial_ports",
        "list_profiles", "connect_serial", "connect_ssh", "connect_telnet", "disconnect",
        "run_command", "send_command", "send_raw_data", "read_terminal", "wait_for_text",
        "get_recent_output", "clear_terminal", "start_logging", "stop_logging", "get_log_info",
    }  # fmt: skip
    for name in ("run_command", "read_terminal", "wait_for_text", "get_recent_output"):
        assert "ntrusted" in tools[name].description
    for name in ("run_command", "send_command", "send_raw_data"):
        assert "HUMAN_BUSY" in tools[name].description
    assert not any("password" in tool.input_schema.get("properties", {}) for tool in tools.values())


async def test_reading_pages_and_clearing(bench: Bench) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        await ok(client, "run_command", session_id=session.id, command="flood 300")
        cursor, text, pages = 0, "", 0
        while True:
            page = await ok(client, "read_terminal", session_id=session.id, cursor=cursor, max_chars=2000)
            assert len(page["output"]) <= 2000 and page["dropped"] == 0
            text, cursor, pages = text + page["output"], page["next_cursor"], pages + 1
            if not page["more_available"]:
                break
        assert pages > 1 and "flood 300" in text and cursor == session.stream.last_seq
        everything = await ok(client, "read_terminal", session_id=session.id)
        assert {"source": "AI", "kind": "TX", "text": "flood 300"}.items() <= next(
            entry for entry in everything["inputs_and_notices"] if entry["kind"] == "TX"
        ).items()
        assert "flood" in (await ok(client, "get_recent_output", session_id=session.id))["output"]

        await ok(client, "clear_terminal", session_id=session.id)
        assert (await ok(client, "get_recent_output", session_id=session.id))["output"] == ""
        assert (await ok(client, "read_terminal", session_id=session.id))["output"] == ""
        await ok(client, "run_command", session_id=session.id, command="hostname")
        recent = (await ok(client, "get_recent_output", session_id=session.id))["output"]
        assert "pynq-z2" in recent and "flood" not in recent
        assert "flood" in (await ok(client, "read_terminal", session_id=session.id, cursor=0))["output"]


async def test_wait_for_text_shows_the_match_and_stops_there(bench: Bench) -> None:
    session = await bench.open_script(lambda data: b"")

    def publish(text: str) -> int:
        return session.stream.publish(Source.DEVICE, Direction.RX, text.encode()).seq

    publish("early\n")
    at = publish("READY\n")
    for number in range(300):
        publish(f"line {number} " + "." * 100 + "\n")
    big = publish("x" * 30_000 + "BIG" + "y" * 30_000)
    async with bench.client() as client:
        found = await ok(client, "wait_for_text", session_id=session.id, text="READY", cursor=0)
        assert (found["status"], found["next_cursor"], found["truncated"]) == ("found", at, False)
        assert found["output"] == "early\nREADY\n"
        found = await ok(client, "wait_for_text", session_id=session.id, text="BIG", cursor=at)
        assert "BIG" in found["output"] and found["truncated"] and found["next_cursor"] == big


async def test_recent_output_says_when_older_output_exists(bench: Bench) -> None:
    session = await bench.open_script(lambda data: b"")
    async with bench.client() as client:
        async def recent(max_chars: int) -> dict[str, Any]:
            return await ok(client, "get_recent_output", session_id=session.id, max_chars=max_chars)

        for number in range(3000):
            session.stream.publish(Source.DEVICE, Direction.RX, f"{number:04d}\r\n".encode())
        everything = await recent(100_000)
        assert everything["output"].startswith("0000\n0001") and not everything["truncated"]
        short = await recent(10)
        assert short["output"] == "2998\n2999\n" and short["truncated"]
        await ok(client, "clear_terminal", session_id=session.id)
        assert await recent(10) == {"output": "", "next_cursor": session.stream.last_seq, "truncated": False}
        for _ in range(3000):
            session._receive(b"." * 60 + b"\r\n")
        cut = await recent(100_000)
        assert len(cut["output"]) == 100_000 and cut["truncated"]

        session = await bench.manager.open(DemoConfig())
        session.stream = EventStream(session.id, max_events=50)
        for _ in range(100):
            session.stream.publish(Source.DEVICE, Direction.RX, b"x\r\n")
        assert (await recent(4000))["truncated"]  # the rest was dropped from the history


async def test_recent_output_never_starts_inside_an_escape_sequence(bench: Bench) -> None:
    session = await bench.open_script(lambda data: b"")
    for _ in range(300):
        session._receive(b"\x1b[38;5;196mX\x1b[0m" * 20)
    for max_chars in (1, 700, 1990, 2990, 5999):
        result = _recent_output(session, 0, max_chars)
        assert result["output"] == "X" * max_chars and result["truncated"]
    assert not _recent_output(session, 0, 6000)["truncated"]


async def test_hidden_input_is_not_returned(bench: Bench) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        asked = await ok(
            client, "run_command", session_id=session.id, command="sudo whoami", expect="password for"
        )
        await until(lambda: session.current_line().endswith("petalinux: "))
        await session.send_human(b"petalinux\r")
        await ok(client, "wait_for_text", session_id=session.id, text="root", cursor=asked["next_cursor"])
        page = await ok(client, "read_terminal", session_id=session.id, cursor=asked["next_cursor"])
    assert "[hidden input]" in [entry["text"] for entry in page["inputs_and_notices"]]


async def test_connect_serial_reuses_an_open_port(bench: Bench) -> None:
    async with bench.client() as client:
        bench.allow = False
        assert await fails(client, "connect_serial", port="COM250") == "DENIED"
        assert bench.opened == []
        bench.allow = True
        first = await ok(client, "connect_serial", port="COM250", baudrate=9600)
        assert first["state"] == "CONNECTED" and not first["already_open"]
        assert bench.opened == [SerialConfig("COM250", 9600)]
        asked = len(bench.approvals)
        again = await ok(client, "connect_serial", port="com250")
        assert again["already_open"] and again["session_id"] == first["session_id"]
        assert again["serial"]["baudrate"] == 9600 and len(bench.approvals) == asked

        closed = await ok(client, "disconnect", session_id=first["session_id"])
        assert closed["state"] == "DISCONNECTED" and len(bench.approvals) == asked + 1
        status = await ok(client, "get_connection_status", session_id=first["session_id"])
        assert not status["connected"]
        reopened = await ok(client, "connect_serial", port="COM250")
        assert reopened["session_id"] == first["session_id"] and len(bench.approvals) == asked + 2
        assert reopened["state"] == "CONNECTED"
    assert AiState.APPROVAL in bench.activity


async def test_connect_serial_settings_of_an_existing_session(bench: Bench) -> None:
    async with bench.client() as client:
        first = await ok(client, "connect_serial", port="COM250", baudrate=921600, parity="E")
        assert not (await ok(client, "connect_serial", port="COM250"))["settings_differ"]
        assert not (await ok(client, "connect_serial", port="COM250", baudrate=921600))["settings_differ"]
        other = await ok(client, "connect_serial", port="COM250", baudrate=9600)
        assert other["already_open"] and other["settings_differ"] and other["serial"]["baudrate"] == 921600

        await bench.manager.get(first["session_id"]).disconnect()
        again = await ok(client, "connect_serial", port="COM250", baudrate=9600)
        assert again["session_id"] == first["session_id"] and not again["already_open"]
        assert (again["serial"]["baudrate"], again["serial"]["parity"]) == (9600, "E")
        assert bench.opened[-1] == SerialConfig("COM250", 9600, parity="E")
        assert "9600 8E1" in bench.approvals[-1].detail


async def test_connect_serial_prefers_the_session_in_use(bench: Bench) -> None:
    old = await bench.manager.open(SerialConfig("COM250"))
    await old.disconnect()
    middle = await bench.manager.open(SerialConfig("COM250"))
    async with bench.client() as client:
        assert (await ok(client, "connect_serial", port="COM250"))["session_id"] == middle.id
        assert bench.approvals == []
        await middle.disconnect()
        assert (await ok(client, "connect_serial", port="COM250"))["session_id"] == middle.id


@pytest.mark.parametrize("known", [True, False])
async def test_port_opened_by_the_human_during_the_approval(bench: Bench, known: bool) -> None:
    if known:
        old = await bench.manager.open(SerialConfig("COM250"))
        await old.disconnect()
    bench.allow = None
    async with bench.client() as client:
        call = asyncio.create_task(ok(client, "connect_serial", port="COM250", baudrate=9600))
        await until(lambda: bench.approvals)
        session = await bench.manager.open(SerialConfig("COM250"))
        bench.manager.resolve_approval(bench.approvals[0].id, True)
        result = await call
    assert result["already_open"] and result["settings_differ"]
    assert result["session_id"] == session.id
    assert not known or old.config.baudrate == 115200


async def test_reconnect_approved_after_the_tab_was_closed(bench: Bench) -> None:
    session = await bench.manager.open(SerialConfig("COM250"))
    await session.disconnect()
    bench.allow = None
    async with bench.client() as client:
        call = asyncio.create_task(client.call_tool("connect_serial", {"port": "COM250"}))
        await until(lambda: bench.approvals)
        await bench.manager.close(session.id)
        bench.manager.resolve_approval(bench.approvals[0].id, True)
        assert (await call).is_error
    assert session.state is SessionState.DISCONNECTED and len(bench.opened) == 1


async def test_password_is_not_sent_to_the_former_host_of_a_profile(bench: Bench) -> None:
    profile = {"name": "lab", "type": "ssh", "host": "192.0.2.1", "username": "root"}
    bench.settings.profiles = [profile]
    bench.allow = None
    async with bench.client() as client:
        call = asyncio.create_task(fails(client, "connect_ssh", profile="lab"))
        await until(lambda: bench.approvals)
        bench.settings.profiles = [profile | {"host": "192.0.2.9"}]
        bench.secrets.set("ssh:lab:password", "for-the-new-host")
        bench.manager.resolve_approval(bench.approvals[0].id, True)
        assert await call == "INVALID_ARGUMENT"
    assert bench.opened == []


async def test_connect_ssh_and_telnet(bench: Bench) -> None:
    bench.settings.profiles = [
        {"name": "board", "type": "ssh", "host": "192.0.2.1", "username": "root"},
        {"name": "old", "type": "telnet", "host": "192.0.2.2"},
        {"name": "broken", "type": "ssh"},
    ]
    bench.secrets.set("ssh:board:password", "s3cret-value")
    async with bench.client() as client:
        profiles = (await ok(client, "list_profiles"))["profiles"]
        assert profiles == [
            {"name": "board", "kind": "ssh", "endpoint": "root@192.0.2.1:22"},
            {"name": "old", "kind": "telnet", "endpoint": "telnet 192.0.2.2:23"},
        ]
        result = await client.call_tool("connect_ssh", {"profile": "board"})
        assert not result.is_error and "s3cret-value" not in repr(result)
        assert "s3cret-value" not in repr(bench.approvals)
        assert bench.opened == [SshConfig("192.0.2.1", "root", password="s3cret-value")]
        assert await fails(client, "connect_ssh", profile="missing") == "NOT_FOUND"
        assert await fails(client, "connect_ssh", profile="old") == "INVALID_ARGUMENT"
        await ok(client, "connect_telnet", host="192.0.2.2")
        assert bench.opened[-1] == TelnetConfig("192.0.2.2", 23)
        assert await fails(client, "connect_telnet", host="a b") == "INVALID_ARGUMENT"


async def test_serial_ports_are_listed_without_opening(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bench.service._context, "list_ports", lambda: [("COM7", "USB")])
    async with bench.client() as client:
        assert await ok(client, "list_serial_ports") == {"ports": [{"port": "COM7", "description": "USB"}]}


async def test_logging_tools(bench: Bench, tmp_path: Path) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        started = await ok(client, "start_logging", session_id=session.id)
        assert Path(started["path"]).is_relative_to(tmp_path)
        assert (await ok(client, "get_log_info", session_id=session.id))["active"] is True
        await ok(client, "stop_logging", session_id=session.id)
        assert (await ok(client, "get_log_info", session_id=session.id))["active"] is False
        assert await fails(client, "start_logging", session_id="nope") == "NOT_FOUND"


async def test_ai_cannot_stop_the_log_of_the_human(bench: Bench) -> None:
    session = await bench.open_board()
    bench.logs.start(session)
    async with bench.client() as client:
        await ok(client, "start_logging", session_id=session.id)  # already running: changes nothing
        assert await fails(client, "stop_logging", session_id=session.id) == "DENIED"
        assert (await ok(client, "get_log_info", session_id=session.id))["started_by"] == "HUMAN"
        assert bench.logs.info(session.id)["active"]


async def test_logging_respects_the_permissions(bench: Bench) -> None:
    session = await bench.open_board()
    async with bench.client() as client:
        await ok(client, "start_logging", session_id=session.id)
        session.set_ai_mode(AiMode.READ_ONLY)
        assert await fails(client, "stop_logging", session_id=session.id) == "READ_ONLY"
        session.stop_ai()
        assert await fails(client, "stop_logging", session_id=session.id) == "AI_STOPPED"
        assert await fails(client, "start_logging", session_id=session.id) == "AI_STOPPED"
        assert bench.logs.info(session.id)["active"]
