"""Interactive SSH shell with a PTY, and host-key checking that never trusts silently."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from pathlib import Path

import asyncssh
from asyncssh.public_key import get_default_public_key_algs

from hongterm.connections.base import Connection, HostKeyPrompt, OnClosed, OnData
from hongterm.core.models import HongTermError, SshConfig, describe

_CONNECT_TIMEOUT = 10
_LOGIN_TIMEOUT = 30
_KEEPALIVE_INTERVAL = 15
_CLOSE_TIMEOUT = 2.0
_BREAK_MS = 250


class KnownHosts:
    """Host keys accepted by the user, in OpenSSH known_hosts format."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def lookup(self, host: str, port: int) -> tuple[list[asyncssh.SSHKey], list[asyncssh.SSHKey]]:
        """Return (trusted, revoked). Raises OSError or ValueError when the file is unusable."""
        entries = asyncssh.import_known_hosts(self._read())
        trusted, _, revoked, *_ = entries.match(host, "", port)
        return list(trusted), list(revoked)

    def replace(self, host: str, port: int, key: asyncssh.SSHKey) -> None:
        """Make `key` the only entry written by us for this endpoint. Atomic."""
        name = f"[{host.lower()}]:{port}"
        kept = [line for line in self._read().splitlines() if line.split(None, 1)[:1] != [name]]
        kept.append(f"{name} {key.export_public_key('openssh').decode().strip()}")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_name(self._path.name + ".tmp")
        temporary.write_text("\n".join(kept) + "\n", encoding="utf-8")
        os.replace(temporary, self._path)

    def _read(self) -> str:
        try:
            return self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""


class _HostKeyCheck(asyncssh.SSHClient):
    """Accepts only `trusted` keys and remembers a rejected one so the user can be asked."""

    def __init__(self, trusted: Sequence[asyncssh.SSHKey]) -> None:
        self.trusted = trusted
        self.rejected: asyncssh.SSHKey | None = None

    def validate_host_public_key(
        self, host: str, addr: str, port: int, key: asyncssh.SSHKey
    ) -> bool:
        if key in self.trusted:
            return True
        self.rejected = key
        return False


class _ShellSession(asyncssh.SSHClientSession[bytes]):
    def __init__(self, owner: SshConnection) -> None:
        self._owner = owner
        self.writable = asyncio.Event()
        self.writable.set()

    def data_received(self, data: bytes, datatype: int | None) -> None:
        self._owner._received(data)

    def pause_writing(self) -> None:
        self.writable.clear()

    def resume_writing(self) -> None:
        self.writable.set()

    def connection_lost(self, exc: Exception | None) -> None:
        self.writable.set()
        self._owner._channel_closed(exc)


class SshConnection(Connection):
    def __init__(
        self,
        config: SshConfig,
        on_data: OnData,
        on_closed: OnClosed,
        *,
        host_key_prompt: HostKeyPrompt | None,
        known_hosts_path: Path,
    ) -> None:
        super().__init__(on_data, on_closed)
        self._config = config
        self._prompt = host_key_prompt
        self._known_hosts = KnownHosts(known_hosts_path)
        self._size = (80, 24)
        self._conn: asyncssh.SSHClientConnection | None = None
        self._channel: asyncssh.SSHClientChannel[bytes] | None = None
        self._session: _ShellSession | None = None
        self._closing = False
        self._ended = False

    async def open(self) -> None:
        try:
            self._conn = await self._connect_verified()
            self._channel, self._session = await self._conn.create_session(
                lambda: _ShellSession(self),
                request_pty="force",
                term_type="xterm-256color",
                term_size=self._size,
                encoding=None,
            )
        except (OSError, ValueError, asyncssh.Error) as exc:
            self._abort()
            raise HongTermError("CONNECT_FAILED", self._explain(exc)) from exc
        except BaseException:
            self._abort()
            raise
        self._channel.set_write_buffer_limits(high=0)  # writable = everything was sent

    async def write(self, data: bytes) -> None:
        if self._channel is None or self._session is None or self._ended:
            raise HongTermError("WRITE_FAILED", "SSH session is not open")
        try:
            self._channel.write(data)
        except OSError as exc:
            raise HongTermError("WRITE_FAILED", f"SSH write failed: {exc}") from exc
        await self._session.writable.wait()
        if self._ended:
            raise HongTermError("WRITE_FAILED", "SSH session was closed")

    async def close(self) -> None:
        self._closing = True
        if self._conn is None:
            return
        self._conn.close()
        try:
            await asyncio.wait_for(self._conn.wait_closed(), _CLOSE_TIMEOUT)
        except TimeoutError:
            self._conn.abort()
        self._channel_closed(None)

    async def resize(self, cols: int, rows: int) -> None:
        self._size = (cols, rows)
        if self._channel is not None and not self._ended:
            self._channel.change_terminal_size(cols, rows)

    async def send_break(self) -> None:
        if self._channel is None or self._ended:
            raise HongTermError("WRITE_FAILED", "SSH session is not open")
        self._channel.send_break(_BREAK_MS)

    # -- session callbacks -------------------------------------------------------------

    def _received(self, data: bytes) -> None:
        if not self._closing:
            self._on_data(data)

    def _channel_closed(self, reason: Exception | None) -> None:
        if self._ended:
            return
        self._ended = True
        if self._conn is not None:
            self._conn.close()  # a shell that exited leaves the transport open
        self._on_closed(None if self._closing else reason)

    # -- connecting --------------------------------------------------------------------

    async def _connect_verified(self) -> asyncssh.SSHClientConnection:
        trusted, revoked = self._load_known_keys()
        check = _HostKeyCheck(trusted)
        try:
            return await self._connect(check)
        except asyncssh.HostKeyNotVerifiable:
            if check.rejected is None:
                raise
        key = check.rejected
        if key in revoked:
            raise HongTermError("HOST_KEY_REJECTED", f"Host key of {self._config.host} is revoked")
        await self._ask(key, changed=bool(trusted))
        self._known_hosts.replace(self._config.host, self._config.port, key)
        # Only the key the user has seen is acceptable now, whoever answers this time.
        try:
            return await self._connect(_HostKeyCheck([key]))
        except asyncssh.HostKeyNotVerifiable as exc:
            raise HongTermError(
                "HOST_KEY_REJECTED", "The server presented a different host key after approval"
            ) from exc

    def _load_known_keys(self) -> tuple[list[asyncssh.SSHKey], list[asyncssh.SSHKey]]:
        try:
            return self._known_hosts.lookup(self._config.host, self._config.port)
        except (OSError, ValueError) as exc:
            # Treating a damaged file as empty would turn a changed key into a merely unknown one.
            raise HongTermError(
                "HOST_KEY_REJECTED", f"The known hosts file cannot be read: {exc}"
            ) from exc

    async def _ask(self, key: asyncssh.SSHKey, *, changed: bool) -> None:
        cfg = self._config
        state = "has CHANGED" if changed else "is unknown"
        accepted = self._prompt is not None and await self._prompt(
            cfg.host, cfg.port, key.get_algorithm(), key.get_fingerprint(), changed
        )
        if not accepted:
            raise HongTermError(
                "HOST_KEY_REJECTED",
                f"Host key of {cfg.host}:{cfg.port} {state} and was not accepted "
                f"({key.get_fingerprint()})",
            )

    async def _connect(self, check: _HostKeyCheck) -> asyncssh.SSHClientConnection:
        cfg = self._config
        explicit = bool(cfg.key_path or cfg.password)
        # With nothing configured, fall back to the user's default keys and agent. Otherwise
        # offer only what was configured, so unrelated keys do not use up the login attempts.
        auth: dict[str, object] = (
            {"client_keys": [cfg.key_path] if cfg.key_path else None, "agent_path": None}
            if explicit
            else {}
        )
        return await asyncssh.connect(
            cfg.host,
            cfg.port,
            username=cfg.username,
            password=cfg.password or None,
            passphrase=cfg.passphrase or None,
            config=None,
            client_factory=lambda: check,
            # Empty, not None: every key then goes through _HostKeyCheck. Giving asyncssh the
            # known keys would make a changed key type fail negotiation instead of being reported.
            known_hosts=asyncssh.import_known_hosts(""),
            server_host_key_algs=_preferred_algorithms(check.trusted),
            connect_timeout=_CONNECT_TIMEOUT,
            login_timeout=_LOGIN_TIMEOUT,
            keepalive_interval=_KEEPALIVE_INTERVAL,
            **auth,
        )

    def _abort(self) -> None:
        self._ended = True
        if self._conn is not None:
            self._conn.abort()

    def _explain(self, exc: Exception) -> str:
        target = describe(self._config)
        if isinstance(exc, asyncssh.PermissionDenied):
            return f"Login to {target} was refused"
        if isinstance(exc, TimeoutError):
            return f"Connection to {target} timed out"
        return f"Cannot connect to {target}: {exc}"


def _preferred_algorithms(trusted: Sequence[asyncssh.SSHKey]) -> list[str]:
    """Default algorithms, those of already trusted keys first, as OpenSSH does.

    Without the reordering, a server that gained a second key type would look changed.
    """
    defaults = get_default_public_key_algs()
    known = {alg for key in trusted for alg in key.sig_algorithms}
    return [alg.decode() for alg in sorted(defaults, key=lambda alg: alg not in known)]
