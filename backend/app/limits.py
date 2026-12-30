"""Request limits and detached work for the public account routes."""

import asyncio
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Callable, Coroutine

LOG = logging.getLogger("app.limits")


class Throttle:
    """Allows `limit` requests per key in each window. Kept in memory, so it is per process.

    It counts requests before anything is looked up, so it cannot depend on whether an account
    exists.
    """

    def __init__(
        self,
        limit: int,
        window_seconds: float,
        *,
        max_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._limit = limit
        self._window = window_seconds
        self._max_keys = max_keys
        self._clock = clock
        # Key to (window start, count), oldest window first.
        self._windows: OrderedDict[str, tuple[float, int]] = OrderedDict()

    def retry_after(self, key: str) -> int | None:
        """Count one request. Returns the seconds to wait if it is over the limit."""
        now = self._clock()
        while self._windows:
            oldest, (start, _) = next(iter(self._windows.items()))
            if now - start < self._window and len(self._windows) <= self._max_keys:
                break
            del self._windows[oldest]
        start, count = self._windows.get(key, (now, 0))
        if count >= self._limit:
            return max(1, math.ceil(start + self._window - now))
        self._windows[key] = (start, count + 1)
        return None


class Jobs:
    """Runs work after a response without tying it to that connection.

    Starlette's background tasks hold the connection, so a client that reuses it could time them.
    """

    def __init__(self, limit: int = 100):
        self._limit = limit
        self._running: set[asyncio.Task] = set()

    @property
    def full(self) -> bool:
        return len(self._running) >= self._limit

    def start(self, work: Coroutine) -> None:
        task = asyncio.create_task(work)
        self._running.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task) -> None:
        self._running.discard(task)
        if not task.cancelled() and (error := task.exception()):
            # The type only: messages and tracebacks can contain what the user sent.
            LOG.error("background work failed: %s", type(error).__name__)

    async def drain(self) -> None:
        while self._running:
            await asyncio.wait(self._running)
