"""Schedule cooperative wakeups for actual monotonic deadlines."""

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from math import ceil

NS_PER_SECOND = 1_000_000_000
_LOOP_RESOLUTION = time.get_clock_info("monotonic").resolution


def duration_ns(seconds: float) -> int:
    whole = int(seconds)
    return whole * NS_PER_SECOND + ceil((seconds - whole) * NS_PER_SECOND)


@asynccontextmanager
async def deadline_timeout(deadline_ns: int) -> AsyncIterator[Callable[[], None]]:
    loop = asyncio.get_running_loop()
    timer = asyncio.timeout(None)
    handle: asyncio.TimerHandle

    def wake() -> None:
        nonlocal handle
        remaining_ns = deadline_ns - time.perf_counter_ns()
        if remaining_ns <= 0:
            timer.reschedule(loop.time())
        else:
            # asyncio may run a callback within one loop clock tick of its
            # deadline. Leave room for that tick when a wakeup was early.
            handle = loop.call_later(
                remaining_ns / NS_PER_SECOND + _LOOP_RESOLUTION, wake
            )

    def stop_if_due() -> None:
        if time.perf_counter_ns() >= deadline_ns:
            handle.cancel()
            if not timer.expired():
                # A wakeup may already have queued the timeout cancellation.
                timer.reschedule(None)

    async with timer:
        delay = max(0, deadline_ns - time.perf_counter_ns()) / NS_PER_SECOND
        handle = loop.call_later(delay, wake)
        try:
            yield stop_if_due
        finally:
            handle.cancel()
