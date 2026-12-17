"""Ручки головной карточки комплекта: /kit-groups, страница комплекта, exclude_kits."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

os.environ.setdefault("IMAGE_MAGIC_PASSWORD_HASH", PasswordHasher().hash("test-only-password"))

import control_panel  # noqa: E402  (pytest only: conftest isolates the database)
from server.models import CheckRun  # noqa: E402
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
        self.assertEqual(kit["active"], 3)
        self.assertNotIn("reviewed", kit)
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
        self.assertNotIn("review", excluded["items"][0])
        legacy = self.client.get(self.url("/orders")).json()
        self.assertEqual(len(legacy["items"]), 6)
        self.assertNotIn("counts", legacy)

    def test_kit_orders_page(self):
        response = self.client.get(self.url("/kit-groups/1000/orders?page=1&page_size=2"))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual([row["order_id"] for row in body["members"]], ["1000", "1001", "1002"])
        self.assertEqual(body["members"][0], {
            "aggregate_id": "36056:1000", "order_id": "1000", "position": 1,
            "status": "passed",
        })
        self.assertEqual([item["order_id"] for item in body["items"]], ["1000", "1001"])
        self.assertIn("files", body["items"][0])
        self.assertNotIn("review", body["items"][0])
        self.assertEqual((body["page"], body["page_size"], body["total"], body["total_pages"]), (1, 2, 3, 2))
        second = self.client.get(self.url("/kit-groups/1000/orders?page=2&page_size=2")).json()
        self.assertEqual([item["order_id"] for item in second["items"]], ["1002"])
        warnings = self.client.get(self.url("/kit-groups/1000/orders?filter=warning")).json()
        self.assertEqual([item["order_id"] for item in warnings["items"]], ["1002"])
        self.assertEqual(warnings["total"], 1)
        self.assertEqual(len(warnings["members"]), 3)
        for bad_filter in ("bad", "unreviewed"):
            bad = self.client.get(self.url(f"/kit-groups/1000/orders?filter={bad_filter}"))
            self.assertEqual(bad.status_code, 422, bad_filter)
            self.assertEqual(bad.json()["error"]["code"], "invalid_kit_filter")
        self.assertEqual(self.client.get(self.url("/kit-groups/1000/orders?page_size=101")).status_code, 422)
        missing = self.client.get(self.url("/kit-groups/2000/orders"))
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["error"]["code"], "kit_not_found")

    def test_review_marks_removed(self):
        response = self.client.put(self.url("/review"), json={
            "order_ids": ["36056:1000"], "reviewed": True,
        })
        self.assertIn(response.status_code, (404, 405))
        # Отметка, оставшаяся в конверте старого запуска, наружу не отдаётся.
        repository = self.client.app.state.coordinator.repository
        run = repository.get_run(self.run_id)
        run["orders"]["1000"]["review"] = {"by": "abcd", "at": "2026-11-29T10:00:00+00:00"}
        repository.save_run(run)
        with repository._session_factory() as session:
            envelope = session.get(CheckRun, self.run_id).options_json
        self.assertIn('"review"', envelope)
        self.assertNotIn("review", repository.get_run(self.run_id)["orders"]["1000"])
        order = self.client.get(self.url("/orders/36056:1000"))
        self.assertEqual(order.status_code, 200, order.text)
        self.assertNotIn("review", order.json())
        page = self.client.get(self.url("/orders?page=1&page_size=10")).json()
        self.assertTrue(all("review" not in item for item in page["items"]))
        kit_page = self.client.get(self.url("/kit-groups/1000/orders")).json()
        self.assertTrue(all("review" not in item for item in kit_page["items"]))
        self.assertTrue(all("reviewed" not in row for row in kit_page["members"]))
        kit = self.client.get(self.url("/kit-groups")).json()["kits"][0]
        self.assertNotIn("reviewed", kit)
        self.assertEqual(
            self.client.get(self.url("/kit-groups/1000/orders?filter=unreviewed")).status_code, 422
        )

    def test_routes_are_protected(self):
        self.client.post("/api/auth/logout")
        self.client.cookies.clear()
        for method, path in (
            ("get", "/kit-groups"), ("get", "/kit-groups/1000/orders"),
        ):
            self.assertEqual(getattr(self.client, method)(self.url(path)).status_code, 401)


if __name__ == "__main__":
    unittest.main()


class SettledOnlyRouteTests(KitRoutesTests):
    """settled_only в ручках (сохранённый запуск, SQL): заказы «в обработке» не грузятся."""

    def _mark_processing(self, order_id: str) -> None:
        from sqlalchemy import update

        from server.models import OrderResult

        repository = self.client.app.state.coordinator.repository
        with repository._session_factory() as session:
            session.execute(
                update(OrderResult)
                .where(OrderResult.run_id == self.run_id, OrderResult.order_id == order_id)
                .values(status="processing")
            )
            session.commit()

    def test_orders_settled_only(self):
        self._mark_processing("2000")
        body = self.client.get(self.url(
            "/orders?page=1&page_size=10&active_only=true&settled_only=true"
        )).json()
        self.assertNotIn("2000", [item["order_id"] for item in body["items"]])
        self.assertEqual((body["total"], body["pending_count"], body["orders_total"]), (5, 1, 6))
        plain = self.client.get(self.url("/orders?page=1&page_size=10&active_only=true")).json()
        self.assertEqual((plain["total"], plain["pending_count"]), (6, 1))

    def test_kit_groups_settled_only(self):
        self._mark_processing("1001")
        body = self.client.get(self.url("/kit-groups?active_only=true&settled_only=true")).json()
        kit = next(kit for kit in body["kits"] if kit["main_id"] == "1000")
        self.assertEqual((kit["pending"], kit["counts"]["error"]), (1, 0))
        self.assertEqual(body["pending_kits"], 1)
        # Счётчик «В обработке» учитывает и заказы комплектов.
        page = self.client.get(self.url(
            "/orders?page=1&page_size=10&active_only=true&exclude_kits=true&settled_only=true"
        )).json()
        self.assertEqual(page["pending_count"], 1)
        self.assertIn("36056:1001", body["grouped_order_ids"])
        members = self.client.get(self.url("/kit-groups/1000/orders?settled_only=true")).json()
        self.assertEqual(sorted(row["order_id"] for row in members["members"]), ["1000", "1002"])
        self.assertEqual(sorted(item["order_id"] for item in members["items"]), ["1000", "1002"])
