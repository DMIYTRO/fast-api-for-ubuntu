"""Ручки таймера «Получить заказ» и его подключение в create_app."""
from __future__ import annotations

from pathlib import Path

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

import control_panel  # noqa: E402  (pytest only: conftest isolates the database)
from server.settings import Settings
from services.order_fetch import FetchAlreadyRunning

PASSWORD = "correct horse"
PASSWORD_HASH = PasswordHasher().hash(PASSWORD)


class FakeFetchService:
    def __init__(self) -> None:
        self.snapshot: dict | None = None
        self.running = False
        self.starts = 0

    def start(self) -> dict:
        if self.running:
            raise FetchAlreadyRunning(self.snapshot)
        self.starts += 1
        self.running = True
        self.snapshot = {"job_id": f"job{self.starts}", "state": "copying", "result": None}
        return dict(self.snapshot)

    def status(self) -> dict | None:
        return self.snapshot

    def finish(self, folder: Path, names: list[str]) -> None:
        for name in names:
            (folder / name).write_bytes(b"x")
        self.running = False
        self.snapshot = {
            "job_id": self.snapshot["job_id"],
            "state": "done",
            "result": {"moved": [{"name": name} for name in names], "copied": [], "failed": []},
        }

    def cancel(self) -> bool:
        return False

    def wait(self, timeout: float | None = None) -> bool:
        return True


class EmptyAdapter:
    """Проверка без заказов: завершается сразу, файлы в папке остаются на месте."""

    def __init__(self, options) -> None:
        self.options = options

    def scan_and_inspect(self):
        return []

    def pending_files(self, _order):
        return []

    def decide(self, _order, _approved):
        return None

    def process_order(self, _order):
        raise AssertionError("empty adapter has no orders")


def make_settings(root: Path, **overrides) -> Settings:
    return Settings(
        database_url=f"sqlite:///{root / 'state.sqlite3'}",
        password_hash=PASSWORD_HASH,
        login_failure_delay_seconds=0,
        log_dir=root / "logs",
        log_heartbeat_seconds=10,
        **overrides,
    )


@pytest.fixture()
def make_client(tmp_path):
    contexts = []

    def factory(*, login: bool = True, **settings_overrides):
        fetch = FakeFetchService()
        app = control_panel.create_app(
            settings=make_settings(tmp_path, **settings_overrides),
            allowed_roots=(tmp_path,),
            default_input_dir=tmp_path,
            order_fetch_service=fetch,
            adapter_factory=lambda options: EmptyAdapter(options),
            initialize_schema=True,
        )
        context = TestClient(app)
        client = context.__enter__()
        contexts.append(context)
        if login:
            assert client.post("/api/auth/login", json={"password": PASSWORD}).status_code == 200
        return client, app, fetch

    yield factory
    for context in reversed(contexts):
        context.__exit__(None, None, None)


def enable_body(tmp_path: Path, **overrides) -> dict:
    return {"enabled": True, "options": {"input_path": str(tmp_path), "direction": "digital", **overrides}}


def test_requires_session(make_client):
    client, _app, fetch = make_client(login=False)
    assert client.get("/api/order-fetch/auto").status_code == 401
    assert client.put("/api/order-fetch/auto", json={"enabled": False}).status_code == 401
    assert fetch.starts == 0


def test_off_after_start_and_reports_interval(make_client):
    client, _app, fetch = make_client()
    body = client.get("/api/order-fetch/auto").json()
    assert body["enabled"] is False
    assert body["state"] == "off"
    assert body["interval_seconds"] == 300.0
    assert fetch.starts == 0


def test_enable_starts_first_fetch_and_disable_turns_off(make_client, tmp_path):
    client, _app, fetch = make_client()
    response = client.put("/api/order-fetch/auto", json=enable_body(tmp_path))
    assert response.status_code == 200
    assert response.json()["enabled"] is True
    assert response.json()["state"] == "fetching"
    assert fetch.starts == 1

    response = client.put("/api/order-fetch/auto", json={"enabled": False})
    assert response.status_code == 200
    assert response.json()["enabled"] is False
    assert client.get("/api/order-fetch/auto").json()["enabled"] is False


@pytest.mark.parametrize(
    ("overrides", "status", "code"),
    [
        ({"direction": "no-such-profile"}, 422, "unknown_profile"),
        ({"input_path": "/etc"}, 403, "folder_not_allowed"),
    ],
)
def test_enable_validates_check_options_like_manual_start(make_client, tmp_path, overrides, status, code):
    client, _app, fetch = make_client()
    response = client.put("/api/order-fetch/auto", json=enable_body(tmp_path, **overrides))
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert fetch.starts == 0
    assert client.get("/api/order-fetch/auto").json()["enabled"] is False


def test_enable_without_options_is_422(make_client):
    client, _app, _fetch = make_client()
    response = client.put("/api/order-fetch/auto", json={"enabled": True})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "auto_fetch_options_required"


def test_setting_off_removes_the_timer(make_client):
    client, app, _fetch = make_client(auto_fetch_enabled=False)
    assert app.state.auto_fetch_service is None
    assert client.get("/api/order-fetch/auto").status_code == 404


def test_full_cycle_through_real_check_and_closed_batch_gate(make_client, tmp_path):
    """Получение → проверка; пока файлы в папке или проверка идёт, новая партия не берётся."""
    client, app, fetch = make_client(auto_fetch_interval_seconds=0.0)
    service = app.state.auto_fetch_service
    coordinator = app.state.coordinator

    client.put("/api/order-fetch/auto", json=enable_body(tmp_path))
    fetch.finish(tmp_path, ["26000001-face.pdf", "26000001-back.pdf"])
    service.tick()

    last = service.snapshot()["last_cycle"]
    assert last["outcome"] == "check_started"
    run_id = last["run_id"]
    assert run_id
    coordinator.wait_for(run_id, timeout=5)
    assert client.get(f"/api/checks/{run_id}").json()["id"] == run_id

    # Проверка завершена, но заказы не приняты и не возвращены: файлы лежат в папке.
    service.tick()
    snapshot = service.snapshot()
    assert fetch.starts == 1
    assert snapshot["state"] == "blocked"
    assert snapshot["blocker"] == "files"
    assert snapshot["pending_files"] == 2

    # Оператор закрыл партию (файлы перенесены в Processed) — цикл стартует сразу.
    for path in tmp_path.glob("*.pdf"):
        path.unlink()
    service.tick()
    assert fetch.starts == 2


def test_interval_can_be_changed_and_is_validated(make_client):
    client, _app, _fetch = make_client()
    response = client.put("/api/order-fetch/auto/interval", json={"interval_seconds": 600})
    assert response.status_code == 200
    assert response.json()["interval_seconds"] == 600
    assert client.get("/api/order-fetch/auto").json()["interval_seconds"] == 600
    bad = client.put("/api/order-fetch/auto/interval", json={"interval_seconds": 5})
    assert bad.status_code == 422
