"""Замер этапов через настоящий RunCoordinator (Stage 0.1) + журнал + накладные расходы."""

import logging
import re
import threading
import time
from pathlib import Path

import pytest

from core import stage_timing
from processing.models import FileCheck, OrderCheck, ParsedFilename
from server.logging_config import configure_logging, shutdown_logging
from server.settings import Settings
from services.batch_adapter import OrderArtifacts, ProcessingOptions
from services.coordinator import RunCoordinator
from services.repository import InMemoryRunRepository

OPTIONS = dict(
    input_path="/orders", direction="digital", create_pdfs=False,
    generate_previews=False, copy_failures=False,
)


def make_order(index):
    order_id = str(5000 + index)
    parsed = ParsedFilename("42", order_id, 90, 50, 4, 4, "face")
    check = FileCheck(
        path=Path(f"/orders/42-{order_id}-90x50-face.tif"), parsed=parsed,
        actual_width_mm=98, actual_height_mm=58, dpi=300, dpi_x=300, dpi_y=300,
        actual_format="TIFF", colorspace="CMYK", resample_decision="accept",
    )
    return OrderCheck(order_id=order_id, customer_id="42", files=[check])


class FakeAdapter:
    def __init__(self, orders, *, raising=(), stages=True):
        self.orders = orders
        self.total_orders = len(orders)
        self.raising = set(raising)
        self.stages = stages
        self.seen = {}  # order_id -> (thread name, stages visible on entry)

    def iter_inspect_orders(self):
        yield from self.orders

    def pending_files(self, _order):
        return []

    def decide(self, _order, _approved):
        return None

    def process_order(self, order):
        timing = stage_timing.current()
        self.seen[order.order_id] = (
            threading.current_thread().name,
            None if timing is None else set(timing.snapshot()),
        )
        if self.stages:
            with stage_timing.stage(f"fake_{order.order_id}"):
                time.sleep(0.005)
        if order.order_id in self.raising:
            raise RuntimeError("boom")
        return OrderArtifacts(pdf_path=None, preview_paths=[])


def run_check(adapter, **kwargs):
    coordinator = RunCoordinator(
        InMemoryRunRepository(), adapter_factory=lambda _o: adapter, **kwargs
    )
    try:
        run_id = coordinator.submit(ProcessingOptions(**OPTIONS))["id"]
        run = coordinator.wait_for(run_id, {"completed", "failed"}, timeout=15)
    finally:
        coordinator.shutdown()
    return run_id, run


def timing_records(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "image_magic.timing"]


def test_three_orders_emit_three_stage_lines_and_one_lock_line(caplog):
    caplog.set_level(logging.INFO, logger="image_magic.timing")
    orders = [make_order(i) for i in range(3)]
    run_id, run = run_check(FakeAdapter(orders))
    assert run["status"] == "completed"
    lines = timing_records(caplog)
    stage_lines = [m for m in lines if m.startswith("order.stage_timing")]
    assert len(stage_lines) == 3
    seen = set()
    for line in stage_lines:
        m = re.search(r"run_id=(\S+) order_id=(\S+) total=([\d.]+)", line)
        assert m and m.group(1) == run_id
        seen.add(m.group(2))
        assert f"fake_{m.group(2)}=" in line
        assert "process_one_wait=" in line and "process_one_hold=" in line
        assert "save_order_locked=" in line
    assert seen == {o.order_id for o in orders}
    lock_lines = [m for m in lines if m.startswith("run.lock_timing")]
    assert len(lock_lines) == 1 and f"run_id={run_id}" in lock_lines[0]
    assert "process_one_wait_n=3" in lock_lines[0]


def test_raising_adapter_still_ends_as_error_and_emits_its_line(caplog):
    caplog.set_level(logging.INFO, logger="image_magic.timing")
    orders = [make_order(i) for i in range(3)]
    bad = orders[1].order_id
    _, run = run_check(FakeAdapter(orders, raising={bad}))
    assert run["status"] == "completed"
    assert run["orders"][bad]["status"] == "error"
    assert "Сбой обработки заказа: boom" in str(run["orders"][bad])
    assert all(
        run["orders"][o.order_id]["status"] != "error" for o in orders if o.order_id != bad
    )
    stage_lines = [m for m in timing_records(caplog) if m.startswith("order.stage_timing")]
    assert len(stage_lines) == 3
    assert any(f"order_id={bad} " in m and f"fake_{bad}=" in m for m in stage_lines)
    assert stage_timing.current() is None


def test_reused_worker_thread_does_not_carry_previous_stages():
    orders = [make_order(i) for i in range(6)]
    adapter = FakeAdapter(orders)
    run_check(adapter, order_workers=1)
    assert len(adapter.seen) == 6
    threads = [t for t, _ in adapter.seen.values()]
    for _, visible in adapter.seen.values():
        # на входе заказ видит только свой (пустой или с замком/осмотром) замер, но не чужие fake_*
        assert visible is not None
        assert not any(name.startswith("fake_") for name in visible)
    assert len(set(threads)) < len(threads) or len(set(threads)) == 1, "потоки не переиспользовались"


def test_reused_thread_direct_bind_restores_previous():
    results = []

    def work(order_id):
        t = stage_timing.OrderTiming("r", order_id)
        with stage_timing.bind(t):
            with stage_timing.stage(f"s{order_id}"):
                pass
        results.append((order_id, set(t.snapshot()), stage_timing.current()))

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(1) as pool:
        for i in range(3):
            pool.submit(work, str(i)).result()
    assert [(o, s) for o, s, _ in results] == [("0", {"s0"}), ("1", {"s1"}), ("2", {"s2"})]
    assert all(cur is None for *_, cur in results)


def test_timing_lines_reach_image_magic_log_file(tmp_path, caplog):
    settings = Settings(
        database_url="sqlite://", password_hash=None, log_dir=tmp_path / "logs",
        log_max_bytes=1_000_000, log_backup_count=1,
    )
    try:
        log_path = configure_logging(settings)
        orders = [make_order(i) for i in range(2)]
        run_id, _ = run_check(FakeAdapter(orders))
        for handler in logging.getLogger("image_magic").handlers:
            handler.flush()
        text = log_path.read_text(encoding="utf-8")
    finally:
        shutdown_logging()
    assert text.count("order.stage_timing") == 2
    assert text.count("run.lock_timing") == 1
    assert "image_magic.timing" in text and f"run_id={run_id}" in text


def test_configure_logging_twice_does_not_duplicate_lines(tmp_path):
    settings = Settings(
        database_url="sqlite://", password_hash=None, log_dir=tmp_path / "logs",
        log_max_bytes=1_000_000, log_backup_count=1,
    )
    try:
        configure_logging(settings)
        log_path = configure_logging(settings)
        logging.getLogger("services.pitstop").info("pitstop-dup-check")
        logging.getLogger("image_magic.timing").info("timing-dup-check")
        for name in ("image_magic", "services.pitstop"):
            for h in logging.getLogger(name).handlers:
                h.flush()
        text = log_path.read_text(encoding="utf-8")
    finally:
        shutdown_logging()
    assert text.count("pitstop-dup-check") == 1
    assert text.count("timing-dup-check") == 1


def test_stage_overhead_microbenchmark(capsys):
    n = 100_000

    def loop():
        started = time.perf_counter()
        for _ in range(n):
            with stage_timing.stage("bench"):
                pass
        return (time.perf_counter() - started) / n * 1e6

    unbound = loop()
    timing = stage_timing.OrderTiming("r", "1")
    with stage_timing.bind(timing):
        bound = loop()
    assert timing.snapshot()["bench"][1] == n
    with capsys.disabled():
        print(f"\nstage() overhead: unbound={unbound:.2f} us/call, bound={bound:.2f} us/call")
    assert unbound < 50 and bound < 100  # очень мягкий предел
