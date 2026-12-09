"""Замер времени этапов заказа (только измерение, поведение не меняется).

Как это устроено
----------------
* ``OrderTiming`` копит по этапам сумму секунд и число вызовов (``time.monotonic``).
* Текущий ``OrderTiming`` лежит в ``threading.local``: заказ обрабатывается целиком в
  одном потоке пула, поэтому ``stage("merge")`` в любом месте стека вызовов находит
  «свой» заказ без передачи объекта по всем сигнатурам. Вне заказа (CLI, тесты, поток
  без привязки) ``stage`` ничего не делает.
* Если работа заказа уходит во вложенный поток (пул prepress-анализов), функцию
  оборачивают ``propagate(fn)``: она захватывает текущий замер в потоке-родителе и
  привязывает его в потоке-исполнителе. ``OrderTiming`` потокобезопасен.
* Этапы вложены и перекрываются (``pitstop_total`` включает ``pitstop_check``,
  ``previews`` включает ``callas_slot_wait``), поэтому суммы этапов не обязаны равняться
  ``total``.
* Любой сбой замера и логирования глотается: исключения этапа пробрасываются как есть.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator

logger = logging.getLogger("image_magic.timing")

_local = threading.local()


class OrderTiming:
    def __init__(self, run_id: str | None, order_id: str) -> None:
        self.run_id = run_id
        self.order_id = order_id
        self.started = time.monotonic()
        self._lock = threading.Lock()
        self._stages: dict[str, list[float]] = {}

    def add(self, name: str, seconds: float) -> None:
        try:
            with self._lock:
                entry = self._stages.setdefault(name, [0.0, 0])
                entry[0] += seconds
                entry[1] += 1
        except Exception:  # noqa: BLE001 — замер не должен ломать обработку
            pass

    def snapshot(self) -> dict[str, tuple[float, int]]:
        with self._lock:
            return {name: (entry[0], int(entry[1])) for name, entry in self._stages.items()}

    def total(self) -> float:
        return time.monotonic() - self.started

    def format_line(self) -> str:
        parts = [
            "order.stage_timing",
            f"run_id={self.run_id or '-'}",
            f"order_id={self.order_id}",
            f"total={self.total():.3f}",
        ]
        for name, (seconds, count) in self.snapshot().items():
            parts.append(f"{name}={seconds:.3f}")
            if count > 1:
                parts.append(f"{name}_n={count}")
        return " ".join(parts)


def current() -> OrderTiming | None:
    return getattr(_local, "timing", None)


@contextmanager
def bind(timing: OrderTiming | None) -> Iterator[OrderTiming | None]:
    previous = getattr(_local, "timing", None)
    _local.timing = timing
    try:
        yield timing
    finally:
        _local.timing = previous


@contextmanager
def stage(name: str) -> Iterator[None]:
    """Замерить блок; без текущего заказа — ничего не делает."""
    timing = current()
    if timing is None:
        yield
        return
    started = time.monotonic()
    try:
        yield
    finally:
        timing.add(name, time.monotonic() - started)


def record(name: str, seconds: float) -> None:
    """Добавить уже измеренное время в текущий заказ (если он есть)."""
    timing = current()
    if timing is not None:
        timing.add(name, seconds)


def propagate(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Обернуть функцию для вложенного потока: замер заказа переедет вместе с ней."""
    timing = current()
    if timing is None:
        return fn

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with bind(timing):
            return fn(*args, **kwargs)

    return wrapper


class timed_enter:  # noqa: N801 — используется как функция-контекст
    """Обернуть контекстный менеджер: время входа (ожидание) пишется отдельным этапом."""

    def __init__(self, name: str, manager: Any) -> None:
        self._name = name
        self._manager = manager

    def __enter__(self) -> Any:
        started = time.monotonic()
        try:
            return self._manager.__enter__()
        finally:
            record(self._name, time.monotonic() - started)

    def __exit__(self, *exc: Any) -> Any:
        return self._manager.__exit__(*exc)


def emit(timing: OrderTiming) -> None:
    try:
        logger.info(timing.format_line())
    except Exception:  # noqa: BLE001
        pass


@contextmanager
def order_timing(run_id: str | None, order_id: str) -> Iterator[OrderTiming | None]:
    """Замер заказа. Вложенный вызов использует внешний замер и ничего не пишет:
    строку ``order.stage_timing`` выводит тот, кто его создал."""
    existing = current()
    if existing is not None:
        yield existing
        return
    try:
        timing = OrderTiming(run_id, order_id)
    except Exception:  # noqa: BLE001
        yield None
        return
    with bind(timing):
        try:
            yield timing
        finally:
            emit(timing)


class RunLockStats:
    """Ожидание и удержание ``RunCoordinator._lock`` по прогону (сумма, число, максимум)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._kinds: dict[str, list[float]] = {}

    def add(self, kind: str, seconds: float) -> None:
        try:
            with self._lock:
                entry = self._kinds.setdefault(kind, [0.0, 0, 0.0])
                entry[0] += seconds
                entry[1] += 1
                entry[2] = max(entry[2], seconds)
        except Exception:  # noqa: BLE001
            pass

    def format_line(self, run_id: str) -> str:
        parts = ["run.lock_timing", f"run_id={run_id}"]
        with self._lock:
            for kind, (total, count, peak) in self._kinds.items():
                parts.append(f"{kind}={total:.3f} {kind}_n={int(count)} {kind}_max={peak:.3f}")
        return " ".join(parts)

    def emit(self, run_id: str) -> None:
        try:
            logger.info(self.format_line(run_id))
        except Exception:  # noqa: BLE001
            pass


class timed_lock:  # noqa: N801
    """``with timed_lock(lock, stats, "kind"):`` — ждёт и держит замок, как обычный ``with``.

    Ожидание/удержание пишутся в ``stats`` (на прогон) и в текущий заказ как
    ``<kind>_wait`` / ``<kind>_hold``. Сбой замера не влияет на захват и освобождение.
    """

    def __init__(self, lock: Any, stats: RunLockStats | None, kind: str) -> None:
        self._lock = lock
        self._stats = stats
        self._kind = kind
        self._acquired_at = 0.0

    def __enter__(self) -> "timed_lock":
        started = time.monotonic()
        self._lock.acquire()
        self._acquired_at = time.monotonic()
        try:
            waited = self._acquired_at - started
            if self._stats is not None:
                self._stats.add(f"{self._kind}_wait", waited)
            record(f"{self._kind}_wait", waited)
        except Exception:  # noqa: BLE001
            pass
        return self

    def __exit__(self, *exc: Any) -> None:
        try:
            held = time.monotonic() - self._acquired_at
            if self._stats is not None:
                self._stats.add(f"{self._kind}_hold", held)
            record(f"{self._kind}_hold", held)
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._lock.release()
