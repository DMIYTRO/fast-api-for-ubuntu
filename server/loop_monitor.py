"""Event-loop lag monitor: makes freezes of the FastAPI event loop visible in the log.

An asyncio task sleeps ``interval`` and measures how late it wakes up. A lag above
``warn_seconds`` is logged as ``loop.lag`` (logger ``image_magic.loop_monitor``, so it
lands in logs/image-magic.log), aggregated to at most one line per ``report_every``
seconds with the max lag, the count and the names of non-idle threads (cheap: only
``threading.enumerate()``).
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from contextlib import suppress

logger = logging.getLogger("image_magic.loop_monitor")

REPORT_EVERY_SECONDS = 10.0


def _thread_names(limit: int = 20) -> str:
    names = sorted(t.name for t in threading.enumerate() if t is not threading.main_thread())
    extra = len(names) - limit
    text = ",".join(names[:limit])
    return f"{text},+{extra}" if extra > 0 else text


class LoopLagMonitor:
    def __init__(
        self,
        *,
        interval: float = 0.25,
        warn_seconds: float = 0.5,
        report_every: float = REPORT_EVERY_SECONDS,
        clock=time.monotonic,
    ) -> None:
        self.interval = interval
        self.warn_seconds = warn_seconds
        self.report_every = report_every
        self._clock = clock
        self._task: asyncio.Task | None = None
        self._pending_count = 0
        self._pending_max = 0.0
        self._last_report: float | None = None

    def start(self) -> asyncio.Task:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="image-magic-loop-monitor")
        return self._task

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        self._flush(force=True)

    def record(self, lag: float) -> None:
        if lag < self.warn_seconds:
            self._flush()
            return
        self._pending_count += 1
        self._pending_max = max(self._pending_max, lag)
        self._flush()

    def _flush(self, *, force: bool = False) -> None:
        if not self._pending_count:
            return
        now = self._clock()
        if not force and self._last_report is not None and now - self._last_report < self.report_every:
            return
        logger.warning(
            "loop.lag max_lag_seconds=%.3f count=%d window_seconds=%.0f threads=%s",
            self._pending_max,
            self._pending_count,
            self.report_every,
            _thread_names(),
        )
        self._last_report = now
        self._pending_count = 0
        self._pending_max = 0.0

    async def _run(self) -> None:
        while True:
            started = self._clock()
            await asyncio.sleep(self.interval)
            self.record(max(0.0, self._clock() - started - self.interval))


def start_loop_monitor(settings) -> LoopLagMonitor | None:
    """Start the monitor from settings; ``None`` when disabled."""
    if not getattr(settings, "loop_monitor_enabled", False):
        return None
    monitor = LoopLagMonitor(
        interval=settings.loop_monitor_interval_seconds,
        warn_seconds=settings.loop_lag_warn_seconds,
    )
    monitor.start()
    return monitor
