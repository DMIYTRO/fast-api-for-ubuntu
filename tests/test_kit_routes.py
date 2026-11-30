"""Ручки головной карточки комплекта: /kit-groups, страница комплекта, /review, exclude_kits."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

os.environ.setdefault("IMAGE_MAGIC_PASSWORD_HASH", PasswordHasher().hash("test-only-password"))

import control_panel  # noqa: E402  (pytest only: conftest isolates the database)
from server.settings import Settings  # noqa: E402
from services.order_kits import KitResolver  # noqa: E402
from tests.test_kit_groups import KitAdapter, kit_order  # noqa: E402


def run_orders():
    # Комплект 1000 (4 заказа, 1003 нет в запуске), одиночный 2000, комплект 3000 без
    # сохранённого состава (найдётся через KitResolver), 3001 — его подзаказ.
    orders = [
        kit_order("1000"),
        kit_order("1001", error=True),
        kit_order("1002"),
        kit_order("2000"),
        kit_order("3000"),
        kit_order("3001"),
    ]
    orders[2].warnings.append("Предупреждение")
    return orders


class KitRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(dir=control_panel.PROJECT_DIR)
        self.root = Path(self.temporary_directory.name)
        settings = Settings(
            database_url=f"sqlite:///{self.root / 'state.sqlite3'}",
            password_hash=PasswordHasher().hash("correct horse"),
            login_failure_delay_seconds=0,
            log_dir=self.root / "logs",
            log_heartbeat_seconds=10,
        )
        input_dir = self.root / "input"
        input_dir.mkdir()
        app = control_panel.create_app(
            settings=settings,
            allowed_roots=(self.root,),
            default_input_dir=input_dir,
            adapter_factory=lambda _options: KitAdapter(run_orders()),
            initialize_schema=True,
        )
        self.context = TestClient(app)
        self.client = self.context.__enter__()
        self.requested: list[list[str]] = []

        def fetcher(ids):
            self.requested.append(list(ids))
            return [{"id": "3000", "sets_array": [{"id": "3001"}]}] if "3000" in ids else []

        app.state.order_workflow.kit_resolver = KitResolver(fetcher)
        self.client.post("/api/auth/login", json={"password": "correct horse"})
        response = self.client.post("/api/checks", json={
            "input_path": str(input_dir), "direction": "digital",
            "create_pdfs": False, "generate_previews": False, "copy_failures": False,
        })
        self.assertEqual(response.status_code, 202, response.text)
        self.run_id = response.json()["id"]
        run = app.state.coordinator.wait_for(self.run_id, timeout=10)
        self.assertEqual(run["status"], "completed", run.get("error"))

    def tearDown(self) -> None:
        self.context.__exit__(None, None, None)
        self.temporary_directory.cleanup()

    def url(self, suffix: str) -> str:
        return f"/api/checks/{self.run_id}{suffix}"

    def test_kit_groups_summary(self):
        response = self.client.get(self.url("/kit-groups?active_only=true"))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual([kit["main_id"] for kit in body["kits"]], ["1000", "3000"])
        kit = body["kits"][0]
        self.assertEqual(kit["size"], 4)
        self.assertEqual(kit["present"], 3)
        self.assertTrue(kit["incomplete"])
        self.assertEqual(kit["missing_ids"], ["1003"])
        self.assertEqual(kit["customer_id"], "36056")
        self.assertEqual(kit["format"], "90x50")
        self.assertEqual(kit["status"], "error")
        self.assertEqual((kit["counts"]["error"], kit["counts"]["warning"], kit["counts"]["passed"]), (1, 1, 1))
        self.assertEqual((kit["active"], kit["reviewed"]), (3, 0))
        self.assertEqual(body["kits"][1]["size"], 2)
        self.assertFalse(body["kits"][1]["incomplete"])
        self.assertEqual(
            set(body["grouped_order_ids"]),
            {"36056:1000", "36056:1001", "36056:1002", "36056:3000", "36056:3001"},
        )
        # Состав живого комплекта спрошен один раз (кэш KitResolver).
        self.client.get(self.url("/kit-groups"))
        self.assertEqual(len(self.requested), 1)
        self.assertEqual(self.client.get("/api/checks/missing/kit-groups").status_code, 404)

    def test_orders_exclude_kits_keeps_counts(self):
        plain = self.client.get(self.url("/orders?page=1&page_size=10&active_only=true")).json()
        self.assertEqual(plain["total"], 6)
        # Список заказов не спрашивает Sborka: живой комплект 3000 ещё неизвестен.
        before = self.client.get(
            self.url("/orders?page=1&page_size=10&active_only=true&exclude_kits=true")
        ).json()
        self.assertEqual(self.requested, [])
        self.assertEqual(sorted(item["order_id"] for item in before["items"]), ["2000", "3000", "3001"])
        # GET …/kit-groups узнаёт состав у Sborka и кэширует его для списка.
        self.client.get(self.url("/kit-groups"))
        excluded = self.client.get(
            self.url("/orders?page=1&page_size=10&active_only=true&exclude_kits=true")
        ).json()
        self.assertEqual([item["order_id"] for item in excluded["items"]], ["2000"])
        self.assertEqual((excluded["total"], excluded["total_pages"]), (1, 1))
        self.assertEqual(excluded["counts"], plain["counts"])
        self.assertIsNone(excluded["items"][0]["review"])
        legacy = self.client.get(self.url("/orders")).json()
        self.assertEqual(len(legacy["items"]), 6)
        self.assertNotIn("counts", legacy)

    def test_kit_orders_page(self):
        response = self.client.get(self.url("/kit-groups/1000/orders?page=1&page_size=2"))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual([row["order_id"] for row in body["members"]], ["1001", "1002", "1000"])
        self.assertEqual(body["members"][0], {
            "aggregate_id": "36056:1001", "order_id": "1001", "position": 2,
            "status": "error", "reviewed": False,
        })
        self.assertEqual([item["order_id"] for item in body["items"]], ["1001", "1002"])
        self.assertIn("files", body["items"][0])
        self.assertIsNone(body["items"][0]["review"])
        self.assertEqual((body["page"], body["page_size"], body["total"], body["total_pages"]), (1, 2, 3, 2))
        second = self.client.get(self.url("/kit-groups/1000/orders?page=2&page_size=2")).json()
        self.assertEqual([item["order_id"] for item in second["items"]], ["1000"])
        warnings = self.client.get(self.url("/kit-groups/1000/orders?filter=warning")).json()
        self.assertEqual([item["order_id"] for item in warnings["items"]], ["1002"])
        self.assertEqual(warnings["total"], 1)
        self.assertEqual(len(warnings["members"]), 3)
        self.assertEqual(self.client.get(self.url("/kit-groups/1000/orders?filter=bad")).status_code, 422)
        self.assertEqual(self.client.get(self.url("/kit-groups/1000/orders?page_size=101")).status_code, 422)
        missing = self.client.get(self.url("/kit-groups/2000/orders"))
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["error"]["code"], "kit_not_found")

    def test_review_batch(self):
        response = self.client.put(self.url("/review"), json={
            "order_ids": ["36056:1000", "36056:1001"], "reviewed": True,
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"updated": [
            {"aggregate_id": "36056:1000", "reviewed": True},
            {"aggregate_id": "36056:1001", "reviewed": True},
        ]})
        events = [
            event for event in self.client.app.state.coordinator.events(self.run_id)
            if event.type == "order.review"
        ]
        self.assertEqual([event.data["aggregate_id"] for event in events], ["36056:1000", "36056:1001"])
        self.assertTrue(all(event.data["reviewed"] for event in events))
        order = self.client.get(self.url("/orders/36056:1000")).json()
        self.assertTrue(order["review"]["by"])
        self.assertTrue(order["review"]["at"])
        kit = self.client.get(self.url("/kit-groups")).json()["kits"][0]
        self.assertEqual(kit["reviewed"], 2)
        unreviewed = self.client.get(self.url("/kit-groups/1000/orders?filter=unreviewed")).json()
        self.assertEqual([item["order_id"] for item in unreviewed["items"]], ["1002"])

        cleared = self.client.put(self.url("/review"), json={"order_ids": ["36056:1000"], "reviewed": False})
        self.assertEqual(cleared.json(), {"updated": [{"aggregate_id": "36056:1000", "reviewed": False}]})
        self.assertIsNone(self.client.get(self.url("/orders/36056:1000")).json()["review"])

        for body in ({}, {"order_ids": [], "reviewed": True}, {"order_ids": ["36056:1000"]},
                     {"order_ids": ["x"] * 501, "reviewed": True}):
            bad = self.client.put(self.url("/review"), json=body)
            self.assertEqual(bad.status_code, 422, body)
            self.assertEqual(bad.json()["error"]["code"], "invalid_review")
        unknown = self.client.put(self.url("/review"), json={"order_ids": ["36056:9999"], "reviewed": True})
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(unknown.json()["error"]["code"], "order_not_found")
        no_run = self.client.put("/api/checks/missing/review", json={"order_ids": ["1"], "reviewed": True})
        self.assertEqual(no_run.json()["error"]["code"], "run_not_found")

    def test_routes_are_protected(self):
        self.client.post("/api/auth/logout")
        self.client.cookies.clear()
        for method, path in (
            ("get", "/kit-groups"), ("get", "/kit-groups/1000/orders"),
        ):
            self.assertEqual(getattr(self.client, method)(self.url(path)).status_code, 401)
        self.assertEqual(
            self.client.put(self.url("/review"), json={"order_ids": ["36056:1000"], "reviewed": True}).status_code,
            401,
        )


if __name__ == "__main__":
    unittest.main()
