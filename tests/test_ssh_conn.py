from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import asyncssh
import pytest

from hongterm.connections.factory import make_factory
from hongterm.connections.ssh_conn import KnownHosts, SshConnection
from hongterm.core.models import HongTermError, SshConfig

USER, PASSWORD = "tester", "test-only-password"
HOST_KEY = asyncssh.generate_private_key("ssh-ed25519")
OTHER_KEY = asyncssh.generate_private_key("ssh-ed25519")
ECDSA_KEY = asyncssh.generate_private_key("ecdsa-sha2-nistp256")
CLIENT_KEY = asyncssh.generate_private_key("ssh-ed25519")


async def until(ready: Callable[[], bool], timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not ready():
            await asyncio.sleep(0.005)


class Shell(asyncssh.SSHServerSession[bytes]):
    def __init__(self, seen: Seen) -> None:
        self._seen = seen

    def connection_made(self, chan: asyncssh.SSHServerChannel[bytes]) -> None:
        self._chan = chan

    def pty_requested(self, term_type: str, term_size: Any, term_modes: Any) -> bool:
        self._seen.ptys.append((term_type, *term_size[:2]))
        return self._seen.allow_pty

    def shell_requested(self) -> bool:
        return True

    def session_started(self) -> None:
        self._chan.write(b"ready$ ")

    def data_received(self, data: bytes, datatype: Any) -> None:
        self._seen.input += data
        if data == b"exit":
            self._chan.write(b"bye")
            self._chan.exit(0)
        elif data == b"stall":
            self._chan.pause_reading()
        else:
            self._chan.write(data)

    def terminal_size_changed(self, width: int, height: int, *_: int) -> None:
        self._seen.sizes.append((width, height))

    def break_received(self, msec: int) -> bool:
        self._seen.breaks += 1
        return True


class Server(asyncssh.SSHServer):
    def __init__(self, seen: Seen) -> None:
        self._seen = seen

    def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
        self._seen.connections.append(conn)

    def password_auth_supported(self) -> bool:
        return True

    def validate_password(self, username: str, password: str) -> bool:
        self._seen.passwords += 1
        return (username, password) == (USER, PASSWORD)

    def public_key_auth_supported(self) -> bool:
        return True

    def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
        return username == USER and key == CLIENT_KEY.convert_to_public()

    def session_requested(self) -> Shell:
        return Shell(self._seen)


class Seen:
    """What the test server observed."""

    def __init__(self) -> None:
        self.input = b""
        self.ptys: list[tuple[str, int, int]] = []
        self.sizes: list[tuple[int, int]] = []
        self.connections: list[asyncssh.SSHServerConnection] = []
        self.breaks = 0
        self.passwords = 0
        self.allow_pty = True


@contextlib.asynccontextmanager
async def ssh_server(*keys: asyncssh.SSHKey) -> AsyncIterator[tuple[int, Seen]]:
    seen = Seen()
    acceptor = await asyncssh.create_server(
        lambda: Server(seen),
        "127.0.0.1",
        0,
        server_host_keys=list(keys) or [HOST_KEY],
        encoding=None,
    )
    try:
        yield acceptor.get_port(), seen
    finally:
        acceptor.close()
        for connection in seen.connections:
            connection.abort()
        await acceptor.wait_closed()


class Link:
    def __init__(self, port: int, path: Path, *, accept: bool | None = True, **config: Any) -> None:
        self.data = b""
        self.closed: list[Exception | None] = []
        self.asked: list[tuple[str, int, str, str, bool]] = []

        async def prompt(*question: Any) -> bool:
            self.asked.append(question)
            return bool(accept)

        settings = {"password": PASSWORD} | config
        create = make_factory(None if accept is None else prompt, path)
        connection = create(
            SshConfig("127.0.0.1", USER, port, **settings), self._on_data, self.closed.append
        )
        assert isinstance(connection, SshConnection)
        self.connection = connection

    def _on_data(self, data: bytes) -> None:
        self.data += data

    async def expect_failure(self, code: str) -> str:
        with pytest.raises(HongTermError) as error:
            await self.connection.open()
        assert error.value.code == code
        assert PASSWORD not in error.value.message
        assert self.closed == []
        return error.value.message


@pytest.fixture
def known(tmp_path: Path) -> Path:
    return tmp_path / "sub" / "known_hosts"


async def test_shell_round_trip(known: Path) -> None:
    async with ssh_server() as (port, seen):
        link = Link(port, known)
        await link.connection.resize(100, 30)
        await link.connection.open()
        await until(lambda: link.data == b"ready$ ")
        assert seen.ptys == [("xterm-256color", 100, 30)]
        fingerprint = HOST_KEY.get_fingerprint()
        assert link.asked == [("127.0.0.1", port, "ssh-ed25519", fingerprint, False)]

        payload = bytes(range(256)) * 40
        await link.connection.write(payload)
        await until(lambda: len(link.data) >= 7 + len(payload))
        assert link.data == b"ready$ " + payload
        await link.connection.resize(132, 43)
        await link.connection.send_break()
        await until(lambda: seen.sizes == [(132, 43)] and seen.breaks == 1)

        await link.connection.close()
        await link.connection.close()
        assert link.closed == [None]
        with pytest.raises(HongTermError) as error:
            await link.connection.write(b"x")
        assert error.value.code == "WRITE_FAILED"


async def test_accepted_key_is_remembered(known: Path) -> None:
    async with ssh_server() as (port, _):
        for expected_questions in (1, 0):
            link = Link(port, known)
            await link.connection.open()
            await link.connection.close()
            assert len(link.asked) == expected_questions


@pytest.mark.parametrize("accept", [None, False])
async def test_unknown_key_is_rejected(known: Path, accept: bool | None) -> None:
    async with ssh_server() as (port, seen):
        message = await Link(port, known, accept=accept).expect_failure("HOST_KEY_REJECTED")
        assert HOST_KEY.get_fingerprint() in message
        assert seen.passwords == 0
        assert not known.exists()


@pytest.mark.parametrize("new_key", [OTHER_KEY, ECDSA_KEY], ids=["same-type", "other-type"])
async def test_changed_key(known: Path, new_key: asyncssh.SSHKey) -> None:
    async with ssh_server(new_key) as (port, seen):
        KnownHosts(known).replace("127.0.0.1", port, HOST_KEY.convert_to_public())
        before = known.read_text()

        assert "CHANGED" in await Link(port, known, accept=None).expect_failure("HOST_KEY_REJECTED")
        link = Link(port, known, accept=False)
        await link.expect_failure("HOST_KEY_REJECTED")
        assert link.asked[0][-1] is True
        assert known.read_text() == before
        assert seen.passwords == 0

        link = Link(port, known)
        await link.connection.open()
        await link.connection.close()
        assert KnownHosts(known).lookup("127.0.0.1", port)[0] == [new_key.convert_to_public()]


async def test_additional_server_key_is_not_a_change(known: Path) -> None:
    async with ssh_server(HOST_KEY, ECDSA_KEY) as (port, _):
        KnownHosts(known).replace("127.0.0.1", port, ECDSA_KEY.convert_to_public())
        link = Link(port, known, accept=None)
        await link.connection.open()
        await link.connection.close()


async def test_revoked_key_cannot_be_accepted(known: Path) -> None:
    async with ssh_server() as (port, _):
        known.parent.mkdir()
        public = HOST_KEY.export_public_key().decode()
        known.write_text(f"@revoked [127.0.0.1]:{port} {public}")
        link = Link(port, known)
        assert "revoked" in await link.expect_failure("HOST_KEY_REJECTED")
        assert link.asked == []


async def test_damaged_known_hosts_fails_closed(known: Path) -> None:
    async with ssh_server() as (port, _):
        known.parent.mkdir()
        known.write_text("garbage\n")
        link = Link(port, known)
        await link.expect_failure("HOST_KEY_REJECTED")
        assert link.asked == []


def test_replacing_a_key_keeps_other_hosts(known: Path) -> None:
    store = KnownHosts(known)
    first, second = HOST_KEY.convert_to_public(), OTHER_KEY.convert_to_public()
    store.replace("Board", 22, first)
    store.replace("board", 2222, first)
    store.replace("board", 22, second)
    assert store.lookup("board", 22)[0] == [second]
    assert store.lookup("BOARD", 2222)[0] == [first]
    assert store.lookup("other", 22)[0] == []


async def test_wrong_password(known: Path) -> None:
    async with ssh_server() as (port, _):
        link = Link(port, known, password="wrong-secret")
        assert "wrong-secret" not in await link.expect_failure("CONNECT_FAILED")


async def test_key_authentication(known: Path, tmp_path: Path) -> None:
    key_path = tmp_path / "id"
    # PKCS#8, because encrypted OpenSSH-format keys need the optional bcrypt package.
    CLIENT_KEY.write_private_key(key_path, "pkcs8-pem", passphrase="phrase")
    async with ssh_server() as (port, seen):
        settings = {"key_path": str(key_path), "password": ""}
        link = Link(port, known, passphrase="phrase", **settings)
        await link.connection.open()
        await link.connection.close()
        assert seen.passwords == 0
        await Link(port, known, passphrase="bad", **settings).expect_failure("CONNECT_FAILED")
        await Link(port, known, key_path=str(tmp_path / "no")).expect_failure("CONNECT_FAILED")


async def test_refused_pty_and_refused_connection(known: Path) -> None:
    async with ssh_server() as (port, seen):
        seen.allow_pty = False
        await Link(port, known).expect_failure("CONNECT_FAILED")
    await Link(port, known).expect_failure("CONNECT_FAILED")


async def test_shell_exit_is_a_clean_close(known: Path) -> None:
    async with ssh_server() as (port, _):
        link = Link(port, known)
        await link.connection.open()
        await link.connection.write(b"exit")
        await until(lambda: bool(link.closed))
        assert link.closed == [None]
        assert link.data.endswith(b"bye")
        await link.connection.close()
        assert link.closed == [None]


async def test_lost_link_reports_the_reason(known: Path) -> None:
    async with ssh_server() as (port, seen):
        link = Link(port, known)
        await link.connection.open()
        seen.connections[-1].abort()
        await until(lambda: bool(link.closed))
        assert isinstance(link.closed[0], Exception)
        await link.connection.close()
        assert len(link.closed) == 1


async def test_close_interrupts_a_stalled_write(known: Path) -> None:
    async with ssh_server() as (port, seen):
        link = Link(port, known)
        await link.connection.open()
        await link.connection.write(b"stall")
        await until(lambda: seen.input == b"stall")
        writing = asyncio.create_task(link.connection.write(b"x" * 8_000_000))
        await asyncio.sleep(0.1)
        assert not writing.done()
        await link.connection.close()
        with pytest.raises(HongTermError):
            await writing
        assert link.closed == [None]
