"""PyMuPDF inspection in a separate process pool.

PyMuPDF holds the GIL inside MuPDF calls (``get_bboxlog``, ``get_cdrawings``,
``get_text``, ``get_image_info``).  A PDF with hundreds of thousands of vector
objects takes seconds to minutes, and run in a worker thread of the uvicorn
process it freezes the event loop.  The functions here have the signatures of
``core.pdf_inspector`` but run the real implementation in a spawned process.

Workers import only ``core.pdf_inspector`` (the submitted callables live
there), never ``services``/``server``/``control_panel``.

* ``IMAGE_MAGIC_PDF_INSPECT_PROCESSES`` — pool size (default 3); ``0`` runs
  in-process exactly as before.  Under pytest the default is in-process unless
  the variable is set explicitly.
* ``IMAGE_MAGIC_PDF_INSPECT_TIMEOUT_SECONDS`` — wait per call (default 180).
  On timeout the pool's processes are killed (the CPU is freed) and the pool
  is recreated; ``inspect_pdf`` then returns a ``PdfInspection`` with
  ``complex_pdf_message`` (a regular error, not a broken file), the other
  functions raise ``PdfInspectTimeout``.  A crashed pool is recreated and the
  call retried once.

``inspect_pdf`` results are memoized in the parent (LRU of ``CACHE_SIZE``)
by (realpath, size, mtime_ns, ctime_ns, scope), so repeated inspections of
an unchanged PDF do not walk its content again; timeouts are never cached.
``scope="geometry"`` reads only boxes/rotation/page count (see
``core.pdf_inspector.inspect_pdf``).
"""

from __future__ import annotations

import logging
import multiprocessing
import os
import sys
import threading
import types
from collections import OrderedDict
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from typing import Any, Callable

from core import pdf_inspector
from core.pdf_inspector import ICC_STRIP_COMPONENTS, ColorProfileScan, PdfInspection

logger = logging.getLogger("image_magic.pdf_worker")

DEFAULT_PROCESSES = 3
DEFAULT_TIMEOUT_SECONDS = 180.0

CACHE_SIZE = 64

_lock = threading.Lock()
_cache_lock = threading.Lock()
_cache: "OrderedDict[tuple[Any, ...], PdfInspection]" = OrderedDict()
_executor: ProcessPoolExecutor | None = None
_executor_size = 0


class PdfInspectTimeout(RuntimeError):
    """Разбор PDF в отдельном процессе не уложился в таймаут."""

    def __init__(self, path: str, timeout: float) -> None:
        super().__init__(complex_pdf_message(timeout))
        self.path = path
        self.timeout = timeout


def complex_pdf_message(timeout: float) -> str:
    return (
        f"PDF слишком сложный: разбор не уложился в {timeout:g} с — "
        "проверьте файл вручную или упростите макет"
    )


class _IsolatedSpawnProcess(multiprocessing.get_context("spawn").Process):
    """Spawn process that does not re-import the parent's ``__main__``.

    Plain spawn re-runs the main script in the child (``python control_panel.py``
    would import ``control_panel`` and touch the database).  The preparation
    data is read synchronously in ``Popen.__init__``, so ``__main__`` is hidden
    only for that moment.
    """

    @staticmethod
    def _Popen(process_obj):  # noqa: N802 - multiprocessing API
        from multiprocessing.popen_spawn_posix import Popen

        real_main = sys.modules.get("__main__")
        sys.modules["__main__"] = types.ModuleType("__main__")
        try:
            return Popen(process_obj)
        finally:
            if real_main is not None:
                sys.modules["__main__"] = real_main


class _IsolatedSpawnContext(type(multiprocessing.get_context("spawn"))):
    Process = _IsolatedSpawnProcess


_SPAWN_CONTEXT = _IsolatedSpawnContext()


def configured_processes() -> int:
    raw = os.environ.get("IMAGE_MAGIC_PDF_INSPECT_PROCESSES")
    if raw is None or not raw.strip():
        return 0 if "pytest" in sys.modules else DEFAULT_PROCESSES
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("pdf_worker.bad_processes value=%r", raw)
        return DEFAULT_PROCESSES


def configured_timeout() -> float:
    raw = os.environ.get("IMAGE_MAGIC_PDF_INSPECT_TIMEOUT_SECONDS")
    try:
        value = float(raw) if raw and raw.strip() else DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        value = DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


def _get_executor(size: int) -> ProcessPoolExecutor:
    global _executor, _executor_size
    with _lock:
        if _executor is None or _executor_size != size:
            if _executor is not None:
                _executor.shutdown(wait=False, cancel_futures=True)
            _executor = ProcessPoolExecutor(
                max_workers=size, mp_context=_SPAWN_CONTEXT
            )
            _executor_size = size
        return _executor


def _discard_executor(executor: ProcessPoolExecutor, *, kill: bool) -> None:
    """Drop *executor* (if still current); with *kill*, terminate its processes."""
    global _executor, _executor_size
    with _lock:
        if _executor is executor:
            _executor = None
            _executor_size = 0
    if kill:
        processes = list((getattr(executor, "_processes", None) or {}).values())
        for process in processes:
            try:
                process.terminate()
            except Exception:  # noqa: BLE001
                pass
        for process in processes:
            try:
                process.join(2)
                if process.is_alive():
                    process.kill()
            except Exception:  # noqa: BLE001
                pass
    try:
        executor.shutdown(wait=False, cancel_futures=True)
    except Exception:  # noqa: BLE001
        pass


def shutdown_pool() -> None:
    """Stop the pool (app lifespan end); a later call creates a new one."""
    global _executor, _executor_size
    with _lock:
        executor, _executor, _executor_size = _executor, None, 0
    if executor is not None:
        _discard_executor(executor, kill=True)


def _run(func: Callable[..., Any], path: str | Path, *args: Any) -> Any:
    size = configured_processes()
    if size <= 0:
        return func(path, *args)
    timeout = configured_timeout()
    for attempt in (1, 2):
        executor = _get_executor(size)
        try:
            future = executor.submit(func, path, *args)
        except (BrokenProcessPool, RuntimeError):
            # RuntimeError: shut down by a concurrent timeout/shutdown.
            _discard_executor(executor, kill=False)
            if attempt == 2:
                raise
            continue
        try:
            return future.result(timeout=timeout)
        except FutureTimeout:
            logger.warning(
                "pdf_worker.timeout func=%s path=%s timeout=%s", func.__name__, path, timeout
            )
            _discard_executor(executor, kill=True)
            raise PdfInspectTimeout(str(path), timeout) from None
        except BrokenProcessPool:
            logger.warning(
                "pdf_worker.broken_pool func=%s path=%s attempt=%s", func.__name__, path, attempt
            )
            _discard_executor(executor, kill=True)
            if attempt == 2:
                raise
    raise AssertionError("unreachable")


def _cache_key(path: str | Path, scope: str) -> tuple[Any, ...] | None:
    try:
        real = os.path.realpath(path)
        stat = os.stat(real)
    except OSError:
        return None
    return (real, str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, scope)


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def inspect_pdf(path: str | Path, scope: str = pdf_inspector.SCOPE_FULL) -> PdfInspection:
    key = _cache_key(path, scope)
    if key is not None:
        with _cache_lock:
            cached = _cache.get(key)
            if cached is not None:
                _cache.move_to_end(key)
                return cached
    try:
        if scope == pdf_inspector.SCOPE_FULL:
            result = _run(pdf_inspector.inspect_pdf, path)
        else:
            result = _run(pdf_inspector.inspect_pdf, path, scope)
    except PdfInspectTimeout as exc:
        return PdfInspection(str(Path(path)), errors=(str(exc),))
    # Ключ — до разбора: файл, изменённый во время разбора, даст другой ключ в следующий раз.
    if key is not None and key == _cache_key(path, scope):
        with _cache_lock:
            _cache[key] = result
            _cache.move_to_end(key)
            while len(_cache) > CACHE_SIZE:
                _cache.popitem(last=False)
    return result


def find_rgb_pages(path: str | Path) -> tuple[int, ...]:
    return _run(pdf_inspector.find_rgb_pages, path)


def scan_color_profiles(
    path: str | Path, components: tuple[int, ...] = ICC_STRIP_COMPONENTS
) -> ColorProfileScan:
    return _run(pdf_inspector.scan_color_profiles, path, components)


def find_icc_pages(path: str | Path, components: tuple[int, ...] = ICC_STRIP_COMPONENTS) -> list[int]:
    return list(scan_color_profiles(path, components).icc_pages)


def find_lab_pages(path: str | Path) -> list[int]:
    return list(scan_color_profiles(path).lab_pages)
