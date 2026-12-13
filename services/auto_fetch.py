"""Таймер «Получить заказ»: повторяет «получить файлы → запустить проверку» сам.

Цикл стартует, когда выполнены оба условия:

* прошлая партия закрыта: нет проверки в работе, в очереди или в ожидании решения
  оператора, нет ручного получения заказов, а во входной папке не осталось исходников
  (по заказам, которые приняты в печать, возвращены или отменены, файлы уже перенесены);
* пауза ``interval_seconds`` (5 минут) нужна только после цикла, который не запустил проверку
  (новых файлов нет, получение не стартовало): до следующей попытки. Пока идёт обработка
  партии, отсчёта нет — таймер стоит на нуле, а как только партия закрыта, цикл стартует сразу.

Условие по папке — главное: новая проверка сканирует всю входную папку, так что
оставшиеся там файлы прошлой партии смешались бы с новой. Поэтому таймер ничего не берёт,
пока оператор не закончил с прошлой партией, даже если её проверка давно завершена.

Цикл: получение заказов → если во входной папке появились файлы, одна проверка с
параметрами, которые оператор передал при включении. Файлы, оставшиеся после получения
(в том числе частичного или оборванного), проверяются в любом случае: иначе они блокировали
бы таймер без запущенной проверки. Выключение посреди цикла цикл не обрывает.

Состояние в памяти: после рестарта сервиса таймер выключен. Модуль не зависит от FastAPI;
транспорт — ``server/order_fetch_routes.py``, подключение — ``control_panel.create_app``.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from services.order_fetch import FetchAlreadyRunning

logger = logging.getLogger("image_magic.auto_fetch")

DEFAULT_INTERVAL_SECONDS = 300.0
# Пределы паузы, которую оператор выбирает в шапке (``set_interval``).
MIN_INTERVAL_SECONDS = 60.0
MAX_INTERVAL_SECONDS = 86400.0
DEFAULT_TICK_SECONDS = 3.0
SUBMIT_ATTEMPTS = 3

PHASE_IDLE = "idle"
PHASE_FETCHING = "fetching"
PHASE_SUBMIT = "submit"

FETCH_RUNNING_STATES = frozenset({"scanning", "copying"})

# Причины, по которым цикл не стартует (поле ``blocker`` снимка).
BLOCKER_RUN = "run"
BLOCKER_FILES = "files"
BLOCKER_MANUAL_FETCH = "manual_fetch"
BLOCKER_FOLDER = "folder_unreadable"
# Сетевая папка-источник (или назначение) не отвечает: таймер включён, повтор — через паузу.
BLOCKER_SOURCE = "source_unavailable"
SOURCE_UNAVAILABLE_STATE = "source_unavailable"


class AutoFetchService:
    """Фоновый поток-таймер; все внешние действия передаются зависимостями.

    ``fetch_service`` — ``OrderFetchService`` (``start()``/``status()``);
    ``submit_check(options)`` ставит проверку в очередь и возвращает запуск (dict с ``id``);
    ``count_files(options)`` — число исходников во входной папке проверки;
    ``run_unsettled()`` — есть ли проверка в работе или в ожидании решения.
    """

    def __init__(
        self,
        *,
        fetch_service: Any,
        submit_check: Callable[[dict[str, Any]], dict[str, Any]],
        count_files: Callable[[dict[str, Any]], int],
        run_unsettled: Callable[[], bool],
        source_status: Callable[[], list[dict[str, Any]]] | None = None,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        tick_seconds: float = DEFAULT_TICK_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        state_path: Path | None = None,
    ) -> None:
        self._fetch = fetch_service
        self._submit_check = submit_check
        self._count_files = count_files
        self._run_unsettled = run_unsettled
        self._source_status = source_status
        self.interval_seconds = max(0.0, float(interval_seconds))
        self._state_path = Path(state_path) if state_path else None
        saved = self._load_interval()
        if saved is not None:
            self.interval_seconds = saved
        self._tick_seconds = max(0.05, float(tick_seconds))
        self._clock = clock
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self._enabled = False
        self._options: dict[str, Any] | None = None
        self._phase = PHASE_IDLE
        self._last_started: float | None = None
        self._job_id: str | None = None
        self._submit_attempts = 0
        self._blocker: str | None = None
        self._pending_files: int | None = None
        self._error: str | None = None
        self._last_cycle: dict[str, Any] | None = None
        # Сетевая папка недоступна: блокер держится всю паузу до следующей попытки.
        self._source_down = False
        # (state, blocker) последней записанной в журнал строки ``auto_fetch.state``
        self._logged_state: tuple[str, str | None] = ("off", None)

    # ------------------------------------------------------------------ control

    def start(self) -> None:
        """Запускает поток-таймер (один раз; повторный вызов ничего не делает)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="order-auto-fetch", daemon=True
            )
            self._thread.start()

    def shutdown(self, timeout: float | None = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def enable(self, options: dict[str, Any]) -> dict[str, Any]:
        """Включает таймер с параметрами проверки; первый цикл — сразу, если партия закрыта.

        Повторное включение только обновляет параметры: расписание не сбрасывается.
        """
        with self._lock:
            was_enabled = self._enabled
            self._options = dict(options)
            self._enabled = True
            self._error = None
            if not was_enabled:
                self._last_started = None
                logger.info("auto_fetch.enabled interval=%ss", self.interval_seconds)
            self._tick_locked()
            self._log_state_locked()
            return self._snapshot_locked()

    def disable(self) -> dict[str, Any]:
        """Выключает таймер; цикл, который уже идёт, дорабатывает до конца."""
        with self._lock:
            if self._enabled:
                logger.info("auto_fetch.disabled phase=%s", self._phase)
            self._enabled = False
            self._blocker = None
            self._log_state_locked()
            return self._snapshot_locked()

    def set_interval(self, seconds: float) -> dict[str, Any]:
        """Меняет паузу между пустыми попытками; идущий отсчёт пересчитывается от прошлой попытки.

        Значение сохраняется в ``state_path`` и переживает рестарт (сам таймер — нет).
        """
        value = float(seconds)
        if not MIN_INTERVAL_SECONDS <= value <= MAX_INTERVAL_SECONDS:
            raise ValueError(
                f"Интервал таймера должен быть от {int(MIN_INTERVAL_SECONDS // 60)} мин "
                f"до {int(MAX_INTERVAL_SECONDS // 3600)} ч"
            )
        with self._lock:
            if value != self.interval_seconds:
                logger.info("auto_fetch.interval_changed %ss -> %ss", self.interval_seconds, value)
            self.interval_seconds = value
            self._save_interval(value)
            self._tick_locked()
            return self._snapshot_locked()

    def _load_interval(self) -> float | None:
        if self._state_path is None or not self._state_path.is_file():
            return None
        try:
            value = float(json.loads(self._state_path.read_text("utf-8"))["interval_seconds"])
        except Exception as exc:  # noqa: BLE001 — битый файл: берём интервал из настроек
            logger.warning("auto_fetch.state_unreadable path=%s error=%s", self._state_path, exc)
            return None
        if not MIN_INTERVAL_SECONDS <= value <= MAX_INTERVAL_SECONDS:
            return None
        return value

    def _save_interval(self, value: float) -> None:
        if self._state_path is None:
            return
        tmp = self._state_path.with_name(self._state_path.name + ".tmp")
        try:
            tmp.write_text(json.dumps({"interval_seconds": value}), "utf-8")
            os.replace(tmp, self._state_path)
        except OSError as exc:
            logger.warning("auto_fetch.state_save_failed path=%s error=%s", self._state_path, exc)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def tick(self) -> None:
        """Один шаг таймера (поток вызывает его каждые ``tick_seconds``; тесты — вручную)."""
        with self._lock:
            self._tick_locked()
            self._log_state_locked()

    def _log_state_locked(self) -> None:
        """Одна строка в журнал при смене состояния или причины паузы (не на каждый опрос)."""
        snapshot = self._snapshot_locked()
        key = (snapshot["state"], snapshot["blocker"])
        if key == self._logged_state:
            return
        old_state, old_blocker = self._logged_state
        self._logged_state = key
        due = snapshot["next_due_in"]
        logger.info(
            "auto_fetch.state %s -> %s blocker=%s (was %s) pending_files=%s next_due_in=%s",
            old_state,
            snapshot["state"],
            snapshot["blocker"] or "-",
            old_blocker or "-",
            snapshot["pending_files"],
            "-" if due is None else f"{due:.0f}s",
        )

    # -------------------------------------------------------------------- loop

    def _loop(self) -> None:
        while not self._stop.wait(self._tick_seconds):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 — сбой одного шага не должен убить таймер
                logger.exception("auto_fetch.tick_failed")

    def _tick_locked(self) -> None:
        if self._phase == PHASE_FETCHING:
            self._poll_fetch_locked()
            return
        if self._phase == PHASE_SUBMIT:
            self._try_submit_locked()
            return
        if not self._enabled or self._options is None:
            return
        now = self._clock()
        if self._last_started is not None and now < self._last_started + self.interval_seconds:
            self._blocker = BLOCKER_SOURCE if self._source_down else None
            return
        blocker = self._gate_locked()
        self._blocker = blocker
        if blocker == BLOCKER_SOURCE:
            # Повтор — через паузу, как после пустой попытки; таймер остаётся включённым.
            self._last_started = now
        elif blocker is None:
            self._begin_cycle_locked(now)

    # ------------------------------------------------------------------- cycle

    def _gate_locked(self) -> str | None:
        """Причина, по которой партию брать нельзя, или ``None``, если прошлая закрыта."""
        if self._run_unsettled():
            self._pending_files = None
            return BLOCKER_RUN
        try:
            files = int(self._count_files(self._options or {}))
        except Exception as exc:  # noqa: BLE001
            self._pending_files = None
            self._error = f"Не удалось прочитать рабочую папку: {exc}"
            logger.warning("auto_fetch.folder_unreadable error=%s", exc)
            return BLOCKER_FOLDER
        self._pending_files = files
        if files:
            return BLOCKER_FILES
        down = self._unavailable_sources()
        if down:
            self._source_down = True
            self._error = " ".join(down)
            return BLOCKER_SOURCE
        self._source_down = False
        self._error = None
        return None

    def _unavailable_sources(self) -> list[str]:
        """Сообщения о недоступных папках из кэша пробы (никогда не ждёт сеть)."""
        if self._source_status is None:
            return []
        from services.fetch_source_probe import unavailable_message

        try:
            sources = list(self._source_status() or [])
        except Exception:  # noqa: BLE001 — проба не должна ломать таймер
            logger.exception("auto_fetch.source_status_failed")
            return []
        return [unavailable_message(item) for item in sources if item.get("available") is False]

    def _begin_cycle_locked(self, now: float) -> None:
        try:
            snapshot = self._fetch.start()
        except FetchAlreadyRunning:
            # Оператор получает заказы вручную: его задача сама положит файлы в папку,
            # а следующий шаг таймера увидит их и подождёт решений.
            self._blocker = BLOCKER_MANUAL_FETCH
            return
        except Exception as exc:  # noqa: BLE001
            self._last_started = now
            self._error = f"Не удалось запустить получение заказов: {exc}"
            self._last_cycle = {"outcome": "fetch_start_failed", "error": str(exc)}
            logger.exception("auto_fetch.fetch_start_failed")
            return
        self._last_started = now
        self._blocker = None
        self._error = None
        self._job_id = (snapshot or {}).get("job_id")
        self._phase = PHASE_FETCHING
        logger.info("auto_fetch.cycle_started job_id=%s", self._job_id)
        # Конфигурационная ошибка заканчивает задачу сразу, в самом ответе start().
        if (snapshot or {}).get("state") not in FETCH_RUNNING_STATES:
            self._finish_fetch_locked(snapshot)

    def _poll_fetch_locked(self) -> None:
        snapshot = self._fetch.status()
        if (
            snapshot
            and snapshot.get("job_id") == self._job_id
            and snapshot.get("state") in FETCH_RUNNING_STATES
        ):
            return
        self._finish_fetch_locked(snapshot)

    def _finish_fetch_locked(self, snapshot: dict[str, Any] | None) -> None:
        mine = bool(snapshot) and snapshot.get("job_id") == self._job_id
        result = (snapshot or {}).get("result") or {} if mine else {}
        cycle: dict[str, Any] = {
            "fetch_job_id": self._job_id,
            "fetch_state": (snapshot or {}).get("state") if mine else None,
            "moved": len(result.get("moved") or []),
            "copied": len(result.get("copied") or []),
            "diverted": len(result.get("diverted") or []),
            "failed": len(result.get("failed") or []),
            "run_id": None,
            "outcome": "",
        }
        self._last_cycle = cycle
        if mine and snapshot.get("state") == "failed":
            cycle["error"] = snapshot.get("error") or snapshot.get("message") or ""
        if mine and snapshot.get("state") == SOURCE_UNAVAILABLE_STATE:
            # Задача ничего не получила: файлов в папке не прибавилось, повтор через паузу.
            message = snapshot.get("message") or "Сетевая папка недоступна"
            self._phase = PHASE_IDLE
            self._source_down = True
            self._blocker = BLOCKER_SOURCE
            self._error = message
            cycle["outcome"] = SOURCE_UNAVAILABLE_STATE
            cycle["error"] = message
            logger.warning("auto_fetch.source_unavailable job_id=%s %s", self._job_id, message)
            return
        self._source_down = False
        try:
            files = int(self._count_files(self._options or {}))
        except Exception as exc:  # noqa: BLE001
            self._phase = PHASE_IDLE
            self._error = f"Не удалось прочитать рабочую папку: {exc}"
            cycle["outcome"] = "folder_unreadable"
            logger.warning("auto_fetch.folder_unreadable error=%s", exc)
            return
        self._pending_files = files
        if not files:
            self._phase = PHASE_IDLE
            cycle["outcome"] = "no_new_files"
            logger.info("auto_fetch.no_new_files job_id=%s", self._job_id)
            return
        # Проверяем всё, что лежит в папке: после частичного получения оставшиеся файлы
        # иначе блокировали бы таймер без проверки, которая их закроет.
        self._phase = PHASE_SUBMIT
        self._submit_attempts = 0
        self._try_submit_locked()

    def _try_submit_locked(self) -> None:
        cycle = self._last_cycle if self._last_cycle is not None else {}
        try:
            run = self._submit_check(self._options or {})
        except Exception as exc:  # noqa: BLE001
            self._submit_attempts += 1
            self._error = f"Не удалось запустить проверку: {exc}"
            logger.warning(
                "auto_fetch.submit_failed attempt=%s error=%s", self._submit_attempts, exc
            )
            if self._submit_attempts >= SUBMIT_ATTEMPTS:
                self._phase = PHASE_IDLE
                cycle["outcome"] = "submit_failed"
                cycle["error"] = str(exc)
            return
        self._phase = PHASE_IDLE
        self._error = None
        self._blocker = None
        # Проверка пошла: пауза не нужна, следующий цикл ждёт только закрытия партии.
        self._last_started = None
        cycle["outcome"] = "check_started"
        cycle["run_id"] = (run or {}).get("id")
        logger.info("auto_fetch.check_started run_id=%s", cycle["run_id"])

    # ---------------------------------------------------------------- snapshot

    def _snapshot_locked(self) -> dict[str, Any]:
        if self._phase == PHASE_FETCHING:
            state = "fetching"
        elif self._phase == PHASE_SUBMIT:
            state = "starting_check"
        elif not self._enabled:
            state = "off"
        elif self._blocker is not None:
            state = "blocked"
        else:
            state = "waiting_interval"
        next_due_in: float | None = None
        if self._enabled and self._phase == PHASE_IDLE:
            if self._last_started is None:
                next_due_in = 0.0
            else:
                next_due_in = max(
                    0.0, self._last_started + self.interval_seconds - self._clock()
                )
        return {
            "enabled": self._enabled,
            "state": state,
            "interval_seconds": self.interval_seconds,
            "next_due_in": next_due_in,
            "blocker": self._blocker if self._enabled else None,
            "pending_files": self._pending_files,
            "error": self._error,
            "last_cycle": dict(self._last_cycle) if self._last_cycle else None,
        }
