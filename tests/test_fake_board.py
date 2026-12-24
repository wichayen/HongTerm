from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable

import pytest

from hongterm.connections.demo_conn import DemoConnection
from hongterm.connections.fake_board import FakeBoard, serve_fake_board
from hongterm.core.models import DemoConfig, HongTermError

PROMPT = b"petalinux@pynq-z2:~$ "


class Screen:
    def __init__(self) -> None:
        self.data = b""

    def __call__(self, data: bytes) -> None:
        self.data += data

    async def until(self, text: bytes, timeout: float = 3.0) -> bytes:
        """Return and consume everything up to and including `text`."""
        async with asyncio.timeout(timeout):
            while text not in self.data:
                await asyncio.sleep(0.002)
        end = self.data.index(text) + len(text)
        taken, self.data = self.data[:end], self.data[end:]
        return taken


@contextlib.asynccontextmanager
async def running_board(**options: bool) -> AsyncIterator[tuple[FakeBoard, Screen]]:
    screen = Screen()
    board = FakeBoard(screen, **options)
    try:
        yield board, screen
    finally:
        await board.aclose()


async def run(board: FakeBoard, screen: Screen, command: str) -> bytes:
    """Output of `command` without the echo and the next prompt."""
    board.feed(command.encode() + b"\r")
    await screen.until(command.encode() + b"\r\n")
    return (await screen.until(PROMPT)).removesuffix(PROMPT)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("whoami", b"petalinux\r\n"),
        ("uname -r -m", b"5.15.36-xilinx-v2022.2 armv7l\r\n"),
        ("python3 --version", b"Python 3.9.9\r\n"),
        ("true; echo MARK$?", b"MARK0\r\n"),
        ("nosuch; echo MARK$?", b"-sh: nosuch: command not found\r\nMARK127\r\n"),
        ("cat /missing; echo $?", b"cat: /missing: No such file or directory\r\n1\r\n"),
        ("false && echo a || echo b", b"b\r\n"),
        ("echo 'a; $?'\"b $?\" c\\;d # note", b"a; $?b 0 c;d\r\n"),
        ("echo -n x", b"x"),
        ("cd /etc && pwd; cd", b"/etc\r\n"),
        ("echo 'open", b"-sh: syntax error: unterminated quoted string\r\n"),
        ("ls | cat; echo no", b"-sh: '|' is not supported by the simulated shell\r\n"),
        ("clear", b"\x1b[H\x1b[2J\x1b[3J"),
        ("flood 0", b""),
        ("flood x", b"usage: flood N\r\n"),
    ],
)
async def test_command_output(command: str, expected: bytes) -> None:
    async with running_board() as (board, screen):
        await screen.until(PROMPT)
        assert await run(board, screen, command) == expected


async def test_descriptive_commands() -> None:
    async with running_board() as (board, screen):
        await screen.until(PROMPT)
        assert b"\x1b[1;34mproc\x1b[0m" in await run(board, screen, "ls /")
        assert b"xuartps" in await run(board, screen, "cat /proc/interrupts")
        assert b'NAME="PetaLinux"' in await run(board, screen, "cat /etc/os-release")
        assert b"Booting Linux" in await run(board, screen, "dmesg")
        assert b"load average" in await run(board, screen, "uptime")


async def test_flood_prints_every_line() -> None:
    async with running_board() as (board, screen):
        await screen.until(PROMPT)
        lines = (await run(board, screen, "flood 1234")).splitlines()
        assert len(lines) == 1234
        assert lines[-1] == b"flood line 1234 of 1234"


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        (b"echo ab\x7fc\r", b"ac"),
        (b"garbage\x15echo ok\r", b"ok"),
        (b"echo a\tb\r", b"ab"),
        ("echo ก้า\x7f\x7f\r".encode(), "ก".encode()),
        (b"echo a\x1b[1;5Db\r", b"ab"),
    ],
)
async def test_line_editing(keys: bytes, expected: bytes) -> None:
    async with running_board() as (board, screen):
        await screen.until(PROMPT)
        board.feed(keys)
        await screen.until(b"\r\n")
        assert await screen.until(b"\r\n") == expected + b"\r\n"


async def test_backspace_erases_on_screen_and_stops_at_prompt() -> None:
    async with running_board() as (board, screen):
        await screen.until(PROMPT)
        board.feed(b"a\x7f\x7f\r")
        assert await screen.until(PROMPT) == b"a\b \b\r\n" + PROMPT


async def test_history() -> None:
    async with running_board() as (board, screen):
        await screen.until(PROMPT)
        await run(board, screen, "echo one")
        await run(board, screen, "echo two")
        board.feed(b"\x1b[A\x1b[A\x1b[A\x1b[B\x1bOA\r")
        await screen.until(b"\r\n")
        assert await screen.until(b"\r\n") == b"one\r\n"


async def test_ctrl_c_at_prompt_and_in_command() -> None:
    async with running_board() as (board, screen):
        await screen.until(PROMPT)
        board.feed(b"half\x03")
        assert await screen.until(PROMPT) == b"half^C\r\n" + PROMPT
        board.feed(b"sleep 60\r")
        await screen.until(b"\r\n")
        board.feed(b"\x03")
        assert await screen.until(PROMPT) == b"^C\r\n" + PROMPT
        assert await run(board, screen, "echo $?") == b"130\r\n"
        board.feed(b"sleep 60\r\x03echo next\r")
        await screen.until(b"next\r\nnext\r\n")


async def test_login_hides_password_and_retries() -> None:
    async with running_board(require_login=True) as (board, screen):
        await screen.until(b"pynq-z2 login: ")
        board.feed(b"petalinux\r")
        await screen.until(b"Password: ")
        board.feed(b"wrong\r")
        assert await screen.until(b"login: ") == (
            b"\r\n\r\nLogin incorrect\r\n"
            b"\r\nPetaLinux 2022.2_release_S10071807 pynq-z2 ttyPS0\r\n\r\npynq-z2 login: "
        )
        board.feed(b"petalinux\rpetalinux\r")
        assert (await screen.until(PROMPT)).endswith(b"Password: \r\n" + PROMPT)
        board.feed(b"exit\r")
        await screen.until(b"login: ")


async def test_sudo() -> None:
    async with running_board() as (board, screen):
        await screen.until(PROMPT)
        board.feed(b"sudo whoami\r")
        await screen.until(b"[sudo] password for petalinux: ")
        board.feed(b"bad\r")
        assert await screen.until(b"petalinux: ") == (
            b"\r\nSorry, try again.\r\n[sudo] password for petalinux: "
        )
        board.feed(b"petalinux\r")
        assert await screen.until(PROMPT) == b"\r\nroot\r\n" + PROMPT
        board.feed(b"sudo whoami\ra\rb\rc\r")
        await screen.until(b"3 incorrect password attempts\r\n" + PROMPT)
        assert await run(board, screen, "echo $?; whoami") == b"1\r\npetalinux\r\n"


async def test_printk_arrives_after_the_prompt() -> None:
    async with running_board() as (board, screen):
        await screen.until(PROMPT)
        assert await run(board, screen, "printk 0.02 dma error") == b""
        assert (await screen.until(b"\r\n")).endswith(b"] dma error\r\n")
        assert b"dma error" in await run(board, screen, "dmesg")


async def test_no_output_after_close() -> None:
    async with running_board() as (board, screen):
        await screen.until(PROMPT)
        board.feed(b"printk 0.01 late\rflood 100000\r")
        await screen.until(b"flood line 1 ")
        await board.aclose()
        size = len(screen.data)
        board.feed(b"echo x\r")
        await asyncio.sleep(0.05)
        assert len(screen.data) == size


async def test_tcp_server() -> None:
    server = await serve_fake_board()
    try:
        reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
        async with asyncio.timeout(3):
            await reader.readuntil(PROMPT)
            writer.write(b"echo hi\r")
            assert await reader.readuntil(PROMPT) == b"echo hi\r\nhi\r\n" + PROMPT
        writer.close()
    finally:
        server.close()


async def test_tcp_server_refuses_other_interfaces() -> None:
    with pytest.raises(ValueError, match="127.0.0.1"):
        await serve_fake_board("0.0.0.0")


async def test_demo_connection() -> None:
    screen = Screen()
    closed: list[Exception | None] = []
    on_closed: Callable[[Exception | None], None] = closed.append
    connection = DemoConnection(DemoConfig(), screen, on_closed)
    with pytest.raises(HongTermError, match="not connected"):
        await connection.write(b"x")
    await connection.open()
    await screen.until(PROMPT)
    await connection.write(b"whoami\r")
    await screen.until(b"petalinux\r\n")
    await connection.close()
    await connection.close()
    assert closed == [None]
    with pytest.raises(HongTermError):
        await connection.write(b"x")
