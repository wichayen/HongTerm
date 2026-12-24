"""The core thread: one asyncio loop for sessions and the MCP server."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
import time
from collections.abc import Callable, Coroutine
from typing import Any

logger = logging.getLogger(__name__)


class CoreRuntime:
    def __init__(self) -> None:
        self._lock = threading.Lock()  # guards _loop, so nothing is submitted after stop()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                raise RuntimeError("The core runtime was already started")
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(
                target=_run, args=(self._loop,), name="hongterm-core", daemon=True
            )
            self._thread.start()

    def submit(self, coro: Coroutine[Any, Any, Any]) -> concurrent.futures.Future[Any]:
        with self._lock:
            if self._loop is None:
                coro.close()
                raise RuntimeError("The core runtime is not running")
            return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def call(self, fn: Callable[..., object], *args: object) -> None:
        with self._lock:
            if self._loop is None:
                raise RuntimeError("The core runtime is not running")
            self._loop.call_soon_threadsafe(fn, *args)

    def stop(self, timeout: float = 5.0) -> None:
        """Idempotent. Close the sessions first: tasks are cancelled, not drained."""
        if threading.current_thread() is self._thread:
            raise RuntimeError("stop() would wait for its own thread")
        with self._lock:
            loop, self._loop = self._loop, None
        if loop is None or self._thread is None:
            return
        deadline = time.monotonic() + timeout
        shutdown = asyncio.run_coroutine_threadsafe(_shutdown(timeout), loop)
        try:
            shutdown.result(timeout)
        except concurrent.futures.TimeoutError:
            logger.warning("Core tasks did not finish within %.1f s", timeout)
        except Exception:
            logger.exception("Core shutdown failed")
        loop.call_soon_threadsafe(loop.stop)
        self._thread.join(max(deadline - time.monotonic(), 0.5))
        if self._thread.is_alive():
            logger.warning("The core thread is still blocked")


def _run(loop: asyncio.AbstractEventLoop) -> None:
    asyncio.set_event_loop(loop)
    try:
        loop.run_forever()
    finally:
        loop.close()


async def _shutdown(timeout: float) -> None:
    loop = asyncio.get_running_loop()
    tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await loop.shutdown_asyncgens()
    await loop.shutdown_default_executor(timeout)
