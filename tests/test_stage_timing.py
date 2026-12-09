import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest

from processing.models import FileCheck, OrderCheck
from core import stage_timing
from services.batch_adapter import BatchProcessorAdapter, ProcessingOptions
from services.pitstop import (
    PitStopCheckResult,
    PitStopCounts,
    PitStopExecutionStatus,
    PitStopReport,
)


def test_stage_without_order_is_noop():
    with stage_timing.stage("merge"):
        pass
    assert stage_timing.current() is None


def test_nested_and_repeated_stages_accumulate_sum_and_count():
    timing = stage_timing.OrderTiming("run", "1")
    with stage_timing.bind(timing):
        with stage_timing.stage("outer"):
            with stage_timing.stage("inner"):
                time.sleep(0.01)
            with stage_timing.stage("inner"):
                time.sleep(0.01)
    snap = timing.snapshot()
    assert snap["inner"][1] == 2
    assert snap["outer"][1] == 1
    assert snap["outer"][0] >= snap["inner"][0] >= 0.02
    line = timing.format_line()
    assert "run_id=run order_id=1" in line and "inner_n=2" in line and "outer_n" not in line


def test_exception_inside_stage_is_recorded_and_reraised():
    timing = stage_timing.OrderTiming("run", "1")
    with stage_timing.bind(timing):
        with pytest.raises(ValueError, match="boom"):
            with stage_timing.stage("failing"):
                raise ValueError("boom")
    assert timing.snapshot()["failing"][1] == 1


def test_propagate_carries_timing_into_pool_threads_and_plain_threads_do_not():
    timing = stage_timing.OrderTiming("run", "1")

    def work(name):
        with stage_timing.stage(name):
            time.sleep(0.005)

    with stage_timing.bind(timing), ThreadPoolExecutor(2) as pool:
        pool.submit(stage_timing.propagate(work), "wrapped").result()
        pool.submit(work, "plain").result()
    snap = timing.snapshot()
    assert "wrapped" in snap and "plain" not in snap
    assert stage_timing.current() is None


def test_threads_have_independent_orders():
    results = {}

    def run(order_id):
        timing = stage_timing.OrderTiming("r", order_id)
        with stage_timing.bind(timing):
            with stage_timing.stage("s"):
                time.sleep(0.005)
        results[order_id] = timing.snapshot()

    threads = [threading.Thread(target=run, args=(str(i),)) for i in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert all(snap["s"][1] == 1 for snap in results.values())


def test_order_timing_emits_once_and_nested_does_not(caplog):
    with caplog.at_level(logging.INFO, logger="image_magic.timing"):
        with stage_timing.order_timing("run1", "77"):
            with stage_timing.order_timing(None, "77"):
                with stage_timing.stage("x"):
                    pass
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("order.stage_timing")]
    assert len(lines) == 1
    assert "run_id=run1" in lines[0] and "x=" in lines[0]


def test_logger_failure_never_breaks_processing(monkeypatch):
    class Broken:
        def info(self, *_a, **_k):
            raise RuntimeError("logger down")

    monkeypatch.setattr(stage_timing, "logger", Broken())
    with stage_timing.order_timing("r", "1"):
        with stage_timing.stage("a"):
            pass
    stage_timing.RunLockStats().emit("r")


def test_timed_lock_records_wait_and_hold():
    lock = threading.RLock()
    stats = stage_timing.RunLockStats()
    timing = stage_timing.OrderTiming("r", "1")
    with stage_timing.bind(timing):
        with stage_timing.timed_lock(lock, stats, "process_one"):
            time.sleep(0.01)
    snap = timing.snapshot()
    assert snap["process_one_hold"][0] >= 0.01 and "process_one_wait" in snap
    assert "process_one_hold_n=1" in stats.format_line("r")
    assert lock.acquire(blocking=False)  # released
    lock.release()


def test_timed_enter_records_wait_separately():
    class Gate:
        def __enter__(self):
            time.sleep(0.01)
            return "ticket"

        def __exit__(self, *exc):
            return False

    timing = stage_timing.OrderTiming("r", "1")
    with stage_timing.bind(timing):
        with stage_timing.timed_enter("gate_wait", Gate()) as ticket:
            assert ticket == "ticket"
    assert timing.snapshot()["gate_wait"][0] >= 0.01


class _Processor:
    def __init__(self):
        pass

    def generate_previews_for_files(self, files, preview_dir):
        return [(f, [], None) for f in files]

    def create_pdfs(self, orders):
        pdf = orders[0].files[0].path.parent / "PDF" / "o.pdf"
        pdf.parent.mkdir(parents=True, exist_ok=True)
        pdf.write_bytes(b"%PDF-test")
        return [(orders[0], pdf, None)]

    def generate_previews_for_all(self, pdf_paths, preview_dir, **_kw):
        return [(pdf_paths[0], [], None)]


class _PitStop:
    def check_pdf(self, pdf_path, *, profile_id):
        return PitStopCheckResult(
            status=PitStopExecutionStatus.COMPLETED,
            profile_id=profile_id,
            input_pdf=pdf_path,
            checked_at=datetime.now(UTC),
            input_sha256="a" * 64,
            report=PitStopReport(counts=PitStopCounts(), pages=1),
            job_id="j",
        )


def test_adapter_process_order_emits_stage_timing(tmp_path: Path, caplog):
    order = OrderCheck("100", "42", files=[FileCheck(path=tmp_path / "o-face.jpg")])
    adapter = BatchProcessorAdapter(
        ProcessingOptions(input_path=str(tmp_path), direction="digital"),
        processor_factory=lambda *_a, **_k: _Processor(),
        pitstop_service=_PitStop(),
    )
    with caplog.at_level(logging.INFO, logger="image_magic.timing"):
        adapter.process_order(order)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("order.stage_timing")]
    assert len(lines) == 1
    for name in ("build_pdf=", "previews=", "route_pdf=", "total="):
        assert name in lines[0]
    assert "order_id=100" in lines[0]
