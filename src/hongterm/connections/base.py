"""Transport abstraction: bytes in, bytes out, one close notification."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable

from hongterm.core.models import HongTermError, SerialConfig

# Called on the core event loop.
OnData = Callable[[bytes], None]
# Called at most once, on the core loop. None = closed by us or by a clean remote EOF;
# otherwise the reason the link was lost. Not called when open() itself raised.
OnClosed = Callable[[Exception | None], None]
# (host, port, key_type, sha256_fingerprint, changed) -> accept?
HostKeyPrompt = Callable[[str, int, str, str, bool], Awaitable[bool]]


class Connection(ABC):
    """All methods are called on the core event loop. Blocking I/O must use worker threads."""

    def __init__(self, on_data: OnData, on_closed: OnClosed) -> None:
        self._on_data = on_data
        self._on_closed = on_closed

    @abstractmethod
    async def open(self) -> None:
        """Connect, or raise HongTermError(CONNECT_FAILED | HOST_KEY_REJECTED)."""

    @abstractmethod
    async def write(self, data: bytes) -> None:
        """Return after all of `data` is handed to the OS. Callers never overlap calls.
        Raise HongTermError(WRITE_FAILED) on failure."""

    @abstractmethod
    async def close(self) -> None:
        """Idempotent. Releases the port before returning. No on_data call after it returns.
        A cancelled open() may leave its blocked driver behind; the next open() waits for it."""

    def abort_write(self) -> None:
        """Make the running write() stop early and raise, where bytes can still be held back."""

    async def reconfigure(self, config: SerialConfig) -> None:
        """Apply new line settings to the open port. The old ones stay when this raises."""
        raise HongTermError("INVALID_ARGUMENT", "This connection type has no line settings")

    async def resize(self, cols: int, rows: int) -> None:
        """Tell the remote side the terminal size, where the protocol supports it."""

    async def send_break(self) -> None:
        raise NotImplementedError
