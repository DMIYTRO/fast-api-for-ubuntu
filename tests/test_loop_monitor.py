import asyncio
import logging
import time
from types import SimpleNamespace

from server.loop_monitor import LoopLagMonitor, start_loop_monitor


def test_blocked_loop_logs_lag_warning(caplog):
    async def scenario():
        monitor = LoopLagMonitor(interval=0.05, warn_seconds=0.5)
        monitor.start()
        await asyncio.sleep(0.1)
        time.sleep(1)  # freeze the loop
        await asyncio.sleep(0.2)
        await monitor.stop()

    with caplog.at_level(logging.WARNING, logger="image_magic.loop_monitor"):
        asyncio.run(scenario())
    lines = [r.getMessage() for r in caplog.records if "loop.lag" in r.getMessage()]
    assert len(lines) == 1
    assert "count=1" in lines[0]
    lag = float(lines[0].split("max_lag_seconds=")[1].split()[0])
    assert lag >= 0.8


def test_lag_reports_are_rate_limited(caplog):
    now = [0.0]
    monitor = LoopLagMonitor(warn_seconds=0.5, report_every=10, clock=lambda: now[0])
    with caplog.at_level(logging.WARNING, logger="image_magic.loop_monitor"):
        monitor.record(0.6)  # first: reported at once
        for lag in (0.7, 2.0, 0.9):
            now[0] += 1
            monitor.record(lag)
        now[0] += 10
        monitor.record(0.0)  # window elapsed: aggregate flushed
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2
    assert "count=3" in lines[1] and "max_lag_seconds=2.000" in lines[1]


def test_disabled_monitor_starts_nothing():
    async def scenario():
        before = len(asyncio.all_tasks())
        assert start_loop_monitor(SimpleNamespace(loop_monitor_enabled=False)) is None
        assert len(asyncio.all_tasks()) == before

    asyncio.run(scenario())
