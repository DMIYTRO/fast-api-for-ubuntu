"""GET /api/files/{id}/preview: составной id run:cust:order:idx читает один прогон, не всю историю."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

os.environ.setdefault(
    "IMAGE_MAGIC_PASSWORD_HASH", PasswordHasher().hash("test-only-password")
)

import control_panel
from server.settings import Settings
from tests.test_preview_formats_api import JpegPreviewAdapter


class CompositePreviewIdTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(dir=control_panel.PROJECT_DIR)
        self.root = Path(self.tmp.name)
        settings = Settings(
            database_url=f"sqlite:///{self.root / 'state.sqlite3'}",
            password_hash=PasswordHasher().hash("correct horse"),
            login_failure_delay_seconds=0,
            log_dir=self.root / "logs",
            log_heartbeat_seconds=10,
        )
        app = control_panel.create_app(
            settings=settings,
            allowed_roots=(self.root,),
            default_input_dir=self.root,
            adapter_factory=lambda options: JpegPreviewAdapter(options),
            initialize_schema=True,
        )
        self.context = TestClient(app)
        self.client = self.context.__enter__()
        self.client.post("/api/auth/login", json={"password": "correct horse"})
        self.run_id = self.client.post(
            "/api/checks",
            json={"input_path": str(self.root), "direction": "digital",
                  "create_pdfs": True, "generate_previews": True, "copy_failures": False},
        ).json()["id"]
        self.coordinator = self.client.app.state.coordinator
        self.coordinator.wait_for(self.run_id, timeout=2)
        self.order = self.client.get(f"/api/checks/{self.run_id}/orders").json()["items"][0]
        self.file = self.order["files"][0]

    def tearDown(self) -> None:
        self.context.__exit__(None, None, None)
        self.tmp.cleanup()

    def _spy(self) -> list[str]:
        calls: list[str] = []
        for name in ("list_runs",):
            original = getattr(self.coordinator, name)

            def wrapper(*a, _o=original, _n=name, **k):
                calls.append(_n)
                return _o(*a, **k)

            setattr(self.coordinator, name, wrapper)
        original_repo = self.coordinator.repository.list_runs

        def repo_wrapper(*a, **k):
            calls.append("repo.list_runs")
            return original_repo(*a, **k)

        self.coordinator.repository.list_runs = repo_wrapper
        return calls

    def _composite(self, key: str, index: int = 0, run_id: str | None = None) -> str:
        return f"{run_id or self.run_id}:{key}:{index}"

    def test_numeric_id_unchanged(self) -> None:
        response = self.client.get(f"/api/files/{self.file['id']}/preview")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"preview-image")

    def test_composite_id_resolves_one_run_without_scanning(self) -> None:
        numeric = self.client.get(f"/api/files/{self.file['id']}/preview").content
        calls = self._spy()
        for key in (self.order["aggregate_id"], self.order["order_id"]):
            response = self.client.get(f"/api/files/{self._composite(key)}/preview")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, numeric)
        self.assertEqual(calls, [])

    def test_unknown_composite_ids_are_404_without_scanning(self) -> None:
        calls = self._spy()
        for file_id in (
            self._composite(self.order["aggregate_id"], 99),
            self._composite("nope:123"),
            self._composite(self.order["aggregate_id"], run_id="f" * 32),
            "garbage:id",
            "abc",
        ):
            response = self.client.get(f"/api/files/{file_id}/preview")
            self.assertEqual(response.status_code, 404, file_id)
        self.assertEqual(calls, [])

    # ---- source / download: тот же поиск, что у preview

    def test_source_composite_matches_numeric_and_download(self) -> None:
        numeric = self.client.get(f"/api/files/{self.file['id']}/source")
        self.assertEqual(numeric.status_code, 200)
        calls = self._spy()
        for key in (self.order["aggregate_id"], self.order["order_id"]):
            file_id = self._composite(key)
            plain = self.client.get(f"/api/files/{file_id}/source")
            self.assertEqual(plain.status_code, 200)
            self.assertEqual(plain.content, numeric.content)
            download = self.client.get(f"/api/files/{file_id}/source?download=1")
            self.assertEqual(download.status_code, 200)
            self.assertIn("attachment", download.headers["content-disposition"])
            self.assertIn("sample-face.jpg", download.headers["content-disposition"])
        for file_id in (self._composite(self.order["aggregate_id"], 7), self._composite("x:y")):
            self.assertEqual(self.client.get(f"/api/files/{file_id}/source").status_code, 404)
            self.assertEqual(
                self.client.get(f"/api/files/{file_id}/source?download=1").status_code, 404
            )
        self.assertEqual(calls, [])

    def test_customer_prefixed_form_and_bad_indexes(self) -> None:
        # Форма `${runId}:${customer}:${order}:${index}` (aggregate_id) и `run:order:idx`.
        calls = self._spy()
        self.assertIn(":", self.order["aggregate_id"])
        for index, expected in ((0, 200), (1, 404), (-1, 404), (10**9, 404)):
            response = self.client.get(
                f"/api/files/{self._composite(self.order['aggregate_id'], index)}/preview"
            )
            self.assertEqual(response.status_code, expected, index)
        for tail in ("x", "", "1.5", "0x1", "-0"):
            response = self.client.get(
                f"/api/files/{self.run_id}:{self.order['aggregate_id']}:{tail}/preview"
            )
            self.assertEqual(response.status_code, 404, tail)
        self.assertEqual(calls, [])

    def test_backend_decorated_form_resolves(self) -> None:
        # Форма из _order_file_id (_decorate_order): run:order_id:index для файла без id.
        order = control_panel._orders_from_run(self.coordinator.get_run(self.run_id))[0]
        built = control_panel._order_file_id(self.run_id, {**order}, 0, {})
        self.assertEqual(built, f"{self.run_id}:{order['order_id']}:0")
        response = self.client.get(f"/api/files/{built}/preview")
        self.assertEqual(response.status_code, 200)

    def test_unknown_id_with_many_runs_is_fast_and_never_lists(self) -> None:
        import time

        runs = {
            f"r{i:04d}": {"id": f"r{i:04d}", "created_at": str(i), "options": {"input_path": "/x"},
                          "orders": {"1": {"order_id": "1", "files": [{"name": "a"}]}}}
            for i in range(300)
        }

        class FakeCoordinator:
            repository = object()

            def list_runs(self):
                raise AssertionError("list_runs must not be called")

            def get_run(self, run_id):
                if run_id not in runs:
                    raise control_panel.RunNotFoundError(run_id)
                return runs[run_id]

        started = time.monotonic()
        for file_id in ("r9999:1:0", "r0005:1:5", "r0005:2:0"):
            with self.assertRaises(control_panel.APIError) as caught:
                control_panel._find_file(FakeCoordinator(), file_id)
            self.assertEqual(caught.exception.status_code, 404)
        self.assertLess(time.monotonic() - started, 1.0)

    def test_active_run_files_without_ids_resolve_from_memory(self) -> None:
        # Прогон ещё в памяти, у файлов нет id/file_result_id: составной id ищет заказ в памяти.
        run = self.coordinator.get_run(self.run_id)
        order = next(iter(run["orders"].values()))
        for entry in order["files"]:
            entry.pop("id", None)
            entry.pop("file_result_id", None)

        class MemoryCoordinator:
            repository = object()

            def list_runs(self):
                raise AssertionError("no scan")

            def get_run(self, run_id):
                if run_id != run["id"]:
                    raise control_panel.RunNotFoundError(run_id)
                return run

        key = order.get("aggregate_id") or f"{order['customer_id']}:{order['order_id']}"
        found_run, item = control_panel._find_file(MemoryCoordinator(), f"{run['id']}:{key}:0")
        self.assertIs(found_run, run)
        self.assertEqual(item["name"], order["files"][0]["name"])
        _, item = control_panel._find_file(MemoryCoordinator(), f"{run['id']}:{order['order_id']}:0")
        self.assertEqual(item["name"], order["files"][0]["name"])

    def test_order_id_with_colon(self) -> None:
        run = {"id": "r1", "options": {"input_path": "/x"},
               "orders": {"k": {"order_id": "a:b", "customer_id": "9", "aggregate_id": "9:a:b",
                                "files": [{"name": "f"}]}}}

        class C:
            repository = object()

            def get_run(self, run_id):
                return run

        for file_id in ("r1:9:a:b:0", "r1:a:b:0"):
            self.assertEqual(control_panel._find_file(C(), file_id)[1]["name"], "f", file_id)
        with self.assertRaises(control_panel.APIError):
            control_panel._find_file(C(), "r1:9:a:0")


if __name__ == "__main__":
    unittest.main()
