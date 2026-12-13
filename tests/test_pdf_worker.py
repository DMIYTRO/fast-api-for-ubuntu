"""Разбор PDF в пуле процессов: тот же результат, сервер не замирает, таймаут."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pymupdf
import pytest

from core import pdf_inspector, pdf_worker
from processing.broken_file import pdf_content_failure


@pytest.fixture
def pool(monkeypatch):
    monkeypatch.setenv("IMAGE_MAGIC_PDF_INSPECT_PROCESSES", "1")
    monkeypatch.delenv("IMAGE_MAGIC_PDF_INSPECT_TIMEOUT_SECONDS", raising=False)
    yield
    pdf_worker.shutdown_pool()


def _small_pdf(path: Path) -> Path:
    document = pymupdf.open()
    page = document.new_page(width=255, height=255)
    page.draw_rect(pymupdf.Rect(10, 10, 100, 100), color=(1, 0, 0), fill=(0, 0, 1))
    page.insert_text((20, 150), "Hello")
    document.save(str(path))
    document.close()
    return path


def _heavy_pdf(path: Path, count: int = 400_000) -> Path:
    document = pymupdf.open()
    page = document.new_page(width=600, height=600)
    page.insert_text((10, 10), "x")  # creates a content stream
    ops = "\n".join(f"{i % 590} {(i // 590) % 590} 1 1 re f" for i in range(count))
    document.update_stream(page.get_contents()[0], ("0 0 1 rg\n" + ops).encode())
    document.save(str(path), deflate=True)
    document.close()
    return path


def test_pool_result_equals_local(pool, tmp_path):
    pdf = _small_pdf(tmp_path / "small.pdf")
    assert pdf_worker.inspect_pdf(pdf) == pdf_inspector.inspect_pdf(pdf)
    assert pdf_worker.find_rgb_pages(pdf) == pdf_inspector.find_rgb_pages(pdf)
    assert pdf_worker.scan_color_profiles(pdf) == pdf_inspector.scan_color_profiles(pdf)
    assert pdf_worker.find_icc_pages(pdf) == pdf_inspector.find_icc_pages(pdf)
    assert pdf_worker.find_lab_pages(pdf) == pdf_inspector.find_lab_pages(pdf)
    missing = tmp_path / "missing.pdf"
    assert pdf_worker.inspect_pdf(missing) == pdf_inspector.inspect_pdf(missing)


def _max_heartbeat_gap(work) -> float:
    gaps: list[float] = []
    stop = threading.Event()

    def beat():
        last = time.perf_counter()
        while not stop.is_set():
            time.sleep(0.01)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    beater = threading.Thread(target=beat)
    beater.start()
    try:
        worker = threading.Thread(target=work)
        worker.start()
        worker.join()
    finally:
        stop.set()
        beater.join()
    return max(gaps)


def test_heavy_pdf_does_not_block_parent_gil(pool, tmp_path):
    pdf = _heavy_pdf(tmp_path / "heavy.pdf")
    pdf_worker.inspect_pdf(_small_pdf(tmp_path / "warm.pdf"))  # spawn the worker first
    results = []
    gap = _max_heartbeat_gap(lambda: results.append(pdf_worker.inspect_pdf(pdf)))
    assert results and results[0].page_count == 1 and not results[0].errors
    assert gap < 0.15, gap


def test_timeout_returns_complex_error_and_pool_recovers(pool, monkeypatch, tmp_path):
    heavy = _heavy_pdf(tmp_path / "heavy.pdf")
    monkeypatch.setenv("IMAGE_MAGIC_PDF_INSPECT_TIMEOUT_SECONDS", "0.05")
    result = pdf_worker.inspect_pdf(heavy)
    assert result.errors and result.errors[0].startswith("PDF слишком сложный")
    assert pdf_content_failure(list(result.errors)) is None  # not a broken file
    with pytest.raises(pdf_worker.PdfInspectTimeout):
        pdf_worker.find_rgb_pages(heavy)

    monkeypatch.setenv("IMAGE_MAGIC_PDF_INSPECT_TIMEOUT_SECONDS", "60")
    small = _small_pdf(tmp_path / "small.pdf")
    assert pdf_worker.inspect_pdf(small) == pdf_inspector.inspect_pdf(small)


def test_processes_zero_runs_in_process(monkeypatch, tmp_path):
    monkeypatch.setenv("IMAGE_MAGIC_PDF_INSPECT_PROCESSES", "0")
    pdf = _small_pdf(tmp_path / "small.pdf")
    calls = []
    real = pdf_inspector.inspect_pdf
    monkeypatch.setattr(pdf_inspector, "inspect_pdf", lambda p: calls.append(p) or real(p))
    assert pdf_worker.inspect_pdf(pdf) == real(pdf)
    assert calls == [pdf]
    assert pdf_worker._executor is None
