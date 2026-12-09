"""Таймер «Получить заказ» (services/auto_fetch.py): когда цикл стартует, а когда ждёт."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from services.auto_fetch import AutoFetchService
from services.input_folder_state import count_source_files
from services.order_fetch import FetchAlreadyRunning

INTERVAL = 300.0
OPTIONS = {"input_path": "/work/Input", "direction": "digital"}


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeFetch:
    """Тот же интерфейс, что у OrderFetchService: start()/status()."""

    def __init__(self, world: "World") -> None:
        self.world = world
        self.snapshot: dict | None = None
        self.starts = 0
        self.error: Exception | None = None
        self.running = False

    def start(self) -> dict:
        if self.error is not None:
            raise self.error
        if self.running:
            raise FetchAlreadyRunning(self.snapshot)
        self.starts += 1
        self.running = True
        self.snapshot = {"job_id": f"job{self.starts}", "state": "copying", "result": None}
        return dict(self.snapshot)

    def status(self) -> dict | None:
        return dict(self.snapshot) if self.snapshot else None

    def finish(self, *, moved: int = 0, state: str = "done") -> None:
        self.world.files += moved
        self.running = False
        self.snapshot = {
            "job_id": self.snapshot["job_id"],
            "state": state,
            "result": {"moved": [{}] * moved, "copied": [], "failed": []},
        }


class World:
    """Общее состояние: файлы во входной папке и проверка в работе."""

    def __init__(self) -> None:
        self.files = 0
        self.unsettled = False
        self.runs: list[dict] = []
        self.submit_error: Exception | None = None
        self.count_error: Exception | None = None

    def submit(self, options: dict) -> dict:
        if self.submit_error is not None:
            raise self.submit_error
        run = {"id": f"run{len(self.runs) + 1}", "options": options}
        self.runs.append(run)
        self.unsettled = True
        return run

    def count(self, options: dict) -> int:
        if self.count_error is not None:
            raise self.count_error
        return self.files


@pytest.fixture
def env():
    world = World()
    clock = FakeClock()
    fetch = FakeFetch(world)
    service = AutoFetchService(
        fetch_service=fetch,
        submit_check=world.submit,
        count_files=world.count,
        run_unsettled=lambda: world.unsettled,
        interval_seconds=INTERVAL,
        clock=clock,
    )
    return service, fetch, world, clock


def close_batch(world: World) -> None:
    """Оператор принял/вернул все заказы: проверка закрыта, файлы перенесены."""
    world.unsettled = False
    world.files = 0


def test_off_by_default_and_never_fetches(env):
    service, fetch, _world, clock = env
    clock.advance(10_000)
    service.tick()
    assert service.snapshot()["state"] == "off"
    assert fetch.starts == 0


def test_enable_starts_first_cycle_at_once_and_checks_fetched_files(env):
    service, fetch, world, _clock = env
    snapshot = service.enable(OPTIONS)
    assert fetch.starts == 1
    assert snapshot["state"] == "fetching"

    fetch.finish(moved=3)
    service.tick()

    assert [run["options"] for run in world.runs] == [OPTIONS]
    snapshot = service.snapshot()
    assert snapshot["last_cycle"]["outcome"] == "check_started"
    assert snapshot["last_cycle"]["run_id"] == "run1"
    assert snapshot["last_cycle"]["moved"] == 3


def test_no_new_files_means_no_check_and_next_try_after_interval(env):
    service, fetch, world, clock = env
    service.enable(OPTIONS)
    fetch.finish(moved=0)
    service.tick()
    assert world.runs == []
    assert service.snapshot()["last_cycle"]["outcome"] == "no_new_files"

    clock.advance(INTERVAL - 1)
    service.tick()
    assert fetch.starts == 1
    assert service.snapshot()["state"] == "waiting_interval"
    assert service.snapshot()["next_due_in"] == pytest.approx(1.0)

    clock.advance(1)
    service.tick()
    assert fetch.starts == 2


def test_does_not_fetch_while_previous_batch_is_unsettled(env):
    service, fetch, world, clock = env
    service.enable(OPTIONS)
    fetch.finish(moved=2)
    service.tick()
    assert len(world.runs) == 1

    # Прошло 5 минут, но проверка идёт / ждёт решений: новая партия не берётся.
    clock.advance(INTERVAL + 1)
    service.tick()
    snapshot = service.snapshot()
    assert fetch.starts == 1
    assert snapshot["state"] == "blocked"
    assert snapshot["blocker"] == "run"


def test_files_left_in_folder_block_even_when_check_finished(env):
    service, fetch, world, clock = env
    service.enable(OPTIONS)
    fetch.finish(moved=2)
    service.tick()
    # Проверка завершилась, но решения по заказам не приняты — файлы лежат в папке.
    world.unsettled = False
    clock.advance(INTERVAL + 1)
    service.tick()
    snapshot = service.snapshot()
    assert fetch.starts == 1
    assert snapshot["blocker"] == "files"
    assert snapshot["pending_files"] == 2


def test_long_previous_batch_starts_right_after_it_is_closed(env):
    service, fetch, world, clock = env
    service.enable(OPTIONS)
    fetch.finish(moved=2)
    service.tick()

    clock.advance(20 * 60)  # партия обрабатывалась 20 минут
    service.tick()
    assert fetch.starts == 1

    close_batch(world)
    service.tick()  # срок давно вышел: цикл стартует сразу, без ещё 5 минут
    assert fetch.starts == 2


def test_short_previous_batch_also_starts_right_after_it_is_closed(env):
    service, fetch, world, clock = env
    service.enable(OPTIONS)
    fetch.finish(moved=2)
    service.tick()

    clock.advance(60)  # партию закрыли за минуту
    close_batch(world)
    service.tick()
    assert fetch.starts == 2  # пауза нужна только после пустой попытки


def test_timer_does_not_count_down_while_batch_is_processed(env):
    service, fetch, world, clock = env
    service.enable(OPTIONS)
    fetch.finish(moved=2)
    service.tick()

    clock.advance(30)
    service.tick()
    snapshot = service.snapshot()
    assert snapshot["state"] == "blocked"
    assert snapshot["blocker"] == "run"
    assert snapshot["next_due_in"] is None or snapshot["next_due_in"] == 0


def test_enable_while_batch_is_open_waits_and_fires_when_closed(env):
    service, fetch, world, clock = env
    world.files = 4
    snapshot = service.enable(OPTIONS)
    assert fetch.starts == 0
    assert snapshot["state"] == "blocked"
    assert snapshot["blocker"] == "files"

    close_batch(world)
    service.tick()
    assert fetch.starts == 1


def test_manual_fetch_in_progress_postpones_cycle(env):
    service, fetch, _world, clock = env
    fetch.running = True
    service.enable(OPTIONS)
    assert service.snapshot()["blocker"] == "manual_fetch"
    assert service.snapshot()["state"] == "blocked"

    fetch.running = False
    service.tick()
    assert fetch.starts == 1


def test_partial_fetch_leftovers_are_still_checked(env):
    service, fetch, world, _clock = env
    service.enable(OPTIONS)
    fetch.finish(moved=2, state="failed")
    service.tick()
    assert len(world.runs) == 1


def test_foreign_job_replacing_ours_still_checks_what_is_in_folder(env):
    service, fetch, world, _clock = env
    service.enable(OPTIONS)
    world.files = 1
    fetch.starts += 1  # оператор успел запустить свою задачу после нашей
    fetch.snapshot = {"job_id": "manual", "state": "copying", "result": None}
    service.tick()
    assert len(world.runs) == 1


def test_disable_in_the_middle_finishes_current_cycle(env):
    service, fetch, world, clock = env
    service.enable(OPTIONS)
    service.disable()
    fetch.finish(moved=2)
    service.tick()
    assert len(world.runs) == 1  # уже полученные файлы не остаются без проверки

    close_batch(world)
    clock.advance(INTERVAL * 3)
    service.tick()
    assert fetch.starts == 1  # выключен: новый цикл не стартует
    assert service.snapshot()["state"] == "off"


def test_check_submit_failure_is_retried_then_reported(env):
    service, fetch, world, _clock = env
    world.submit_error = RuntimeError("нет профиля")
    service.enable(OPTIONS)
    fetch.finish(moved=1)
    service.tick()
    service.tick()
    service.tick()
    snapshot = service.snapshot()
    assert world.runs == []
    assert snapshot["last_cycle"]["outcome"] == "submit_failed"
    assert "нет профиля" in snapshot["error"]
    assert snapshot["state"] != "starting_check"

    world.submit_error = None
    # Файлы остались в папке без проверки: таймер ждёт оператора, а не запускает смесь.
    service.tick()
    assert service.snapshot()["blocker"] in (None, "files")
    assert world.runs == []


def test_fetch_start_error_is_recorded_and_retried_next_interval(env):
    service, fetch, _world, clock = env
    fetch.error = OSError("не смонтировано")
    service.enable(OPTIONS)
    snapshot = service.snapshot()
    assert "не смонтировано" in snapshot["error"]
    assert snapshot["last_cycle"]["outcome"] == "fetch_start_failed"

    fetch.error = None
    service.tick()
    assert fetch.starts == 0
    clock.advance(INTERVAL)
    service.tick()
    assert fetch.starts == 1


def test_unreadable_folder_is_not_taken_for_empty(env):
    service, fetch, world, _clock = env
    world.count_error = OSError("нет доступа")
    snapshot = service.enable(OPTIONS)
    assert fetch.starts == 0
    assert snapshot["blocker"] == "folder_unreadable"
    assert "нет доступа" in snapshot["error"]


def test_reenable_with_new_options_keeps_schedule(env):
    service, fetch, world, clock = env
    service.enable(OPTIONS)
    fetch.finish(moved=1)
    service.tick()
    clock.advance(30)
    new = {**OPTIONS, "direction": "offset"}
    service.enable(new)
    assert fetch.starts == 1
    close_batch(world)
    clock.advance(INTERVAL)
    service.tick()
    fetch.finish(moved=1)
    service.tick()
    assert world.runs[-1]["options"] == new


def test_background_thread_runs_ticks_and_stops():
    world = World()
    fetch = FakeFetch(world)
    service = AutoFetchService(
        fetch_service=fetch,
        submit_check=world.submit,
        count_files=world.count,
        run_unsettled=lambda: world.unsettled,
        interval_seconds=INTERVAL,
        tick_seconds=0.05,
    )
    service.start()
    try:
        service.enable(OPTIONS)
        fetch.finish(moved=1)
        deadline = time.monotonic() + 3
        while not world.runs and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(world.runs) == 1
    finally:
        service.shutdown()
    assert not service._thread.is_alive()


# ------------------------------------------------------------- input_folder_state


def test_count_source_files_follows_scan_rules(tmp_path: Path):
    (tmp_path / "a-face.pdf").write_bytes(b"x")
    (tmp_path / "b.TIF").write_bytes(b"x")
    (tmp_path / "c.psd").write_bytes(b"x")  # неподдерживаемый формат тоже заказ с ошибкой
    (tmp_path / "notes.txt").write_bytes(b"x")
    (tmp_path / ".imfetch-1-a.pdf.part").write_bytes(b"x")
    (tmp_path / ".DS_Store").write_bytes(b"x")
    (tmp_path / "Processed").mkdir()
    (tmp_path / "Processed" / "done.pdf").write_bytes(b"x")
    (tmp_path / "CorelDRAW").mkdir()
    (tmp_path / "CorelDRAW" / "d.png").write_bytes(b"x")

    assert count_source_files(tmp_path, ()) == 3
    assert count_source_files(tmp_path, ("CorelDRAW",)) == 4
    assert count_source_files(tmp_path, ("CorelDRAW", "Processed")) == 4  # зарезервированная папка
    assert count_source_files(tmp_path, ("Missing",)) == 3


def test_count_source_files_missing_root_is_zero(tmp_path: Path):
    assert count_source_files(tmp_path / "nope", ()) == 0


def test_set_interval_shortens_running_countdown_and_validates(env):
    service, fetch, _world, clock = env
    service.enable(OPTIONS)
    fetch.finish(moved=0)
    service.tick()
    clock.advance(70)
    snapshot = service.set_interval(60)
    assert snapshot["interval_seconds"] == 60
    assert fetch.starts == 2  # пауза 60 с уже прошла — попытка сразу
    with pytest.raises(ValueError):
        service.set_interval(30)
    with pytest.raises(ValueError):
        service.set_interval(90_000)


def test_interval_survives_restart(tmp_path):
    state = tmp_path / "auto_fetch_state.json"
    make = lambda: AutoFetchService(
        fetch_service=None, submit_check=lambda o: {}, count_files=lambda o: 0,
        run_unsettled=lambda: False, interval_seconds=INTERVAL, state_path=state,
    )
    make().set_interval(420)
    assert make().interval_seconds == 420
    state.write_text("garbage")
    assert make().interval_seconds == INTERVAL


def _state_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("auto_fetch.state")]


def test_state_changes_are_logged_once_and_polls_stay_silent(env, caplog):
    import logging

    caplog.set_level(logging.INFO, logger="image_magic.auto_fetch")
    # другие тесты отключают propagate у image_magic: подписываемся напрямую
    target = logging.getLogger("image_magic.auto_fetch")
    target.addHandler(caplog.handler)
    propagate = target.propagate
    target.propagate = False  # иначе caplog.handler (и на корне) записал бы строку дважды
    try:
        _state_scenario(env, caplog)
    finally:
        target.removeHandler(caplog.handler)
        target.propagate = propagate


def _state_scenario(env, caplog):
    service, fetch, world, clock = env
    service.enable(OPTIONS)
    fetch.finish(moved=2)
    service.tick()  # check_started -> unsettled run
    clock.advance(INTERVAL + 1)
    service.tick()  # blocked: run
    service.tick()
    service.tick()
    for _ in range(20):  # опрос GET /api/order-fetch/auto
        service.snapshot()

    lines = _state_lines(caplog)
    assert lines[0].startswith("auto_fetch.state off -> fetching blocker=-")
    assert any("-> blocked blocker=run (was -)" in line for line in lines)
    assert sum("-> blocked blocker=run" in line for line in lines) == 1
    before = len(lines)

    world.unsettled = False
    world.files = 3
    service.tick()  # blocker run -> files
    lines = _state_lines(caplog)
    assert len(lines) == before + 1
    assert "blocked -> blocked blocker=files (was run) pending_files=3" in lines[-1]

    service.snapshot()
    service.tick()
    assert len(_state_lines(caplog)) == before + 1

    service.disable()
    assert "-> off blocker=-" in _state_lines(caplog)[-1]
