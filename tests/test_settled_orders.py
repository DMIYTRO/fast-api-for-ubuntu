"""settled_only: во время проверки список заказов и комплекты — только обработанные."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from server.database import Database
from services.coordinator import _orders_page_from_run
from services.domain import PENDING_ORDER_STATUSES, is_pending_order_status
from services.kit_groups import build_kit_groups
from services.sql_repository import SqlRunRepository
from tests.test_kit_groups import KITS, summary
from tests.test_sql_run_repository import sample_run

STATUSES = (
    "detected", "processing", "correction_confirmed", "passed", "warning", "error",
    "waiting_confirmation", "accepted_for_print",
)


def run_with_statuses():
    run = sample_run()
    template = next(iter(run["orders"].values()))
    run["orders"] = {
        status: {**deepcopy(template), "order_id": status, "aggregate_id": f"c:{status}", "status": status}
        for status in STATUSES
    }
    return run


class SettledOnlyAssertions:
    def page(self, **kwargs):  # pragma: no cover - overridden
        raise NotImplementedError

    def test_settled_only_hides_pending_but_counts_them(self):
        result = self.page(settled_only=True)
        self.assertEqual(
            sorted(item["order_id"] for item in result["items"]),
            ["error", "passed", "waiting_confirmation", "warning"],
        )
        self.assertEqual(result["total"], 4)
        self.assertEqual(result["counts"]["all"], 4)
        self.assertEqual(result["counts"]["waiting_confirmation"], 1)
        self.assertEqual(result["pending_count"], 3)
        self.assertEqual(result["orders_total"], 7)

    def test_without_flag_everything_as_before(self):
        result = self.page()
        self.assertEqual(result["total"], 7)
        self.assertEqual(result["counts"]["all"], 7)
        self.assertEqual(result["pending_count"], 3)

    def test_status_filter_and_exclude_ids_combine(self):
        result = self.page(settled_only=True, status="error")
        self.assertEqual([item["order_id"] for item in result["items"]], ["error"])
        result = self.page(settled_only=True, exclude_ids=["c:passed", "c:detected"])
        self.assertEqual(result["total"], 3)


class InMemoryTests(SettledOnlyAssertions, unittest.TestCase):
    def page(self, *, status="all", **kwargs):
        return _orders_page_from_run(
            run_with_statuses(), page=1, page_size=10, status=status, search="", **kwargs,
        )


class SqlTests(SettledOnlyAssertions, unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Database(f"sqlite:///{Path(self.temporary_directory.name) / 'runs.sqlite3'}")
        self.database.create_schema()
        self.repository = SqlRunRepository(self.database.session_factory, recover_interrupted=False)
        run = run_with_statuses()
        for order in run["orders"].values():
            order["customer_id"] = "c"
        self.repository.create_run(run)

    def tearDown(self):
        self.database.dispose()
        self.temporary_directory.cleanup()

    def page(self, *, status="all", **kwargs):
        return self.repository.list_orders_page(
            "run-1", page=1, page_size=10, status=status, search="", **kwargs,
        )


class KitGroupTests(unittest.TestCase):
    def test_kit_with_pending_member_is_shown_with_pending_count(self):
        orders = [
            summary("100", "passed"), summary("101", "processing"),
            summary("200", "warning"), summary("201", "waiting_confirmation"),
            summary("300", "detected"), summary("301", "error"),
        ]
        result = build_kit_groups(orders, KITS, settled_only=True)
        by_main = {kit["main_id"]: kit for kit in result["kits"]}
        self.assertEqual(set(by_main), {"100", "200", "300"})
        self.assertEqual(result["pending_kits"], 2)
        self.assertEqual(by_main["100"]["pending"], 1)
        self.assertEqual(by_main["100"]["status"], "passed")
        self.assertEqual(by_main["100"]["counts"]["processing"], 0)
        self.assertEqual(by_main["200"]["pending"], 0)
        # Ошибка обработанного заказа видна, заказ в обработке её не прячет.
        self.assertEqual((by_main["300"]["status"], by_main["300"]["counts"]["error"]), ("error", 1))
        self.assertIn("36056:101", result["grouped_order_ids"])
        everything = build_kit_groups(orders, KITS)
        self.assertNotIn("pending", everything["kits"][0])
        self.assertNotIn("pending_kits", everything)

    def test_kit_of_only_pending_orders(self):
        result = build_kit_groups([summary("100", "detected"), summary("101", "processing")], KITS, settled_only=True)
        self.assertEqual((result["kits"][0]["status"], result["kits"][0]["pending"]), ("processing", 2))

    def test_pending_statuses(self):
        self.assertTrue(is_pending_order_status(None))
        self.assertFalse(is_pending_order_status("waiting_confirmation"))
        self.assertNotIn("cancelled", PENDING_ORDER_STATUSES)
