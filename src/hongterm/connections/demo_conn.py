"""Connection to the in-process simulated board."""

from __future__ import annotations

from hongterm.connections.base import Connection, OnClosed, OnData
from hongterm.connections.fake_board import FakeBoard
from hongterm.core.models import DemoConfig, HongTermError


class DemoConnection(Connection):
    def __init__(self, config: DemoConfig, on_data: OnData, on_closed: OnClosed) -> None:
        super().__init__(on_data, on_closed)
        self._config = config
        self._board: FakeBoard | None = None

    async def open(self) -> None:
        self._board = FakeBoard(self._on_data, require_login=self._config.require_login)

    async def write(self, data: bytes) -> None:
        if self._board is None:
            raise HongTermError("WRITE_FAILED", "Demo board is not connected")
        self._board.feed(data)

    async def close(self) -> None:
        board, self._board = self._board, None
        if board is not None:
            await board.aclose()
            self._on_closed(None)
