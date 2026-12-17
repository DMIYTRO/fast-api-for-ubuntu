"""Головная карточка комплекта: чистые функции и лёгкие сводки заказов."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from processing.models import FileCheck, OrderCheck, ParsedFilename
from server.database import Database
from services.batch_adapter import OrderArtifacts, ProcessingOptions
from services.coordinator import RunCoordinator, RunNotFoundError
from services.kit_groups import (
    KIT_PAGE_FILTERS,
    build_kit_groups,
    filter_members,
    kit_members,
    kit_return_suggestions,
    return_head,
    order_format,
    page_slice,
    sorted_active_members,
    status_bucket,
)
from services.order_kits import kits_from_order_info
from services.repository import InMemoryRunRepository
from services.sql_repository import SqlRunRepository


def summary(order_id, status, *, customer="36056", width=90, height=50):
    return {
        "aggregate_id": f"{customer}:{order_id}",
        "order_id": order_id,
        "customer_id": customer,
        "status": status,
        "kit": None,
        "files": [{"name": f"{order_id}-face.pdf", "parsed": {"width_mm": width, "height_mm": height}}],
    }


KITS = kits_from_order_info([
    {"id": "100", "sets_array": [{"id": "101"}, {"id": "102"}, {"id": "103"}]},
    {"id": "200", "sets_array": [{"id": "201"}]},
    {"id": "300", "sets_array": [{"id": "301"}]},
])


class PureTests(unittest.TestCase):
    def test_groups_summary_order_and_grouped_ids(self):
        orders = [
            summary("100", "passed"),
            summary("101", "error"),
            summary("102", "accepted_for_print"),
            summary("200", "warning"),
            summary("201", "passed"),
            summary("300", "returned_for_rework"),
            summary("301", "accepted_for_print"),
            summary("900", "error"),  # вне комплекта
            summary("400", "error"),  # комплект не найден
        ]
        # Комплект 500 представлен одним заказом — не группа.
        kits = {**KITS, **kits_from_order_info([{"id": "500", "sets_array": [{"id": "501"}]}])}
        orders.append(summary("501", "error"))
        result = build_kit_groups(orders, kits, active_only=True)
        self.assertEqual([kit["main_id"] for kit in result["kits"]], ["100", "200"])
        first = result["kits"][0]
        self.assertEqual(first["size"], 4)
        self.assertEqual(first["present"], 3)
        self.assertTrue(first["incomplete"])
        self.assertEqual(first["missing_ids"], ["103"])
        self.assertEqual(first["customer_id"], "36056")
        self.assertEqual(first["format"], "90x50")
        self.assertEqual(first["status"], "error")
        self.assertEqual(first["counts"]["error"], 1)
        self.assertEqual(first["counts"]["passed"], 1)
        self.assertEqual(first["counts"]["accepted_for_print"], 1)
        self.assertEqual(first["active"], 2)
        self.assertNotIn("reviewed", first)
        second = result["kits"][1]
        self.assertFalse(second["incomplete"])
        self.assertEqual(second["missing_ids"], [])
        self.assertEqual(second["status"], "warning")
        self.assertEqual(
            set(result["grouped_order_ids"]),
            {"36056:100", "36056:101", "36056:102", "36056:200", "36056:201"},
        )
        everything = build_kit_groups(orders, kits, active_only=False)
        self.assertEqual([kit["main_id"] for kit in everything["kits"]], ["100", "200", "300"])
        self.assertEqual(everything["kits"][2]["status"], "returned_for_rework")
        self.assertIn("36056:301", everything["grouped_order_ids"])

    def test_cards_are_ordered_by_main_id_whatever_the_status(self):
        def main_ids(first_status):
            orders = [
                summary("200", "error"), summary("201", "passed"),
                summary("100", first_status), summary("101", first_status),
            ]
            return [kit["main_id"] for kit in build_kit_groups(orders, KITS)["kits"]]

        self.assertEqual(main_ids("passed"), ["100", "200"])
        self.assertEqual(main_ids("error"), ["100", "200"])

    def test_cancelled_orders_are_not_active(self):
        # Заказ 26331792, 04.12: все заказы комплекта отменены клиентом — головы нет.
        cancelled = [summary("100", "cancelled"), summary("101", "cancelled"), summary("102", "cancelled")]
        result = build_kit_groups(cancelled, KITS, active_only=True)
        self.assertEqual(result, {"kits": [], "grouped_order_ids": []})
        # Часть отменена: голова есть, но отменённых нет среди строк, статус и «Вернуть» — по живым.
        mixed = [summary("100", "cancelled"), summary("101", "warning"), summary("102", "cancelled")]
        kit = build_kit_groups(mixed, KITS)["kits"][0]
        self.assertEqual((kit["active"], kit["status"], kit["counts"]["cancelled"]), (1, "warning", 2))
        self.assertEqual(kit["return_head_id"], "36056:101")
        rows = sorted_active_members(kit_members(mixed, KITS, "100"), KITS)
        self.assertEqual([row["order_id"] for row in rows], ["101"])

    def test_members_sorting_filter_and_page(self):
        orders = [
            summary("100", "passed"),
            summary("101", "warning"),
            summary("102", "technical_error"),
            summary("103", "waiting_confirmation"),
        ]
        members = kit_members(orders, KITS, "100")
        rows = sorted_active_members(members, KITS)
        self.assertEqual([row["order_id"] for row in rows], ["100", "101", "102", "103"])
        self.assertEqual(rows[0], {
            "aggregate_id": "36056:100", "order_id": "100", "position": 1,
            "status": "passed",
        })
        self.assertEqual([row["order_id"] for row in filter_members(rows, "error")], ["102"])
        self.assertEqual([row["order_id"] for row in filter_members(rows, "warning")], ["101"])
        self.assertEqual(KIT_PAGE_FILTERS, {"all", "error", "warning"})
        page, total, pages = page_slice(rows, page=2, page_size=3)
        self.assertEqual(([row["order_id"] for row in page], total, pages), (["103"], 4, 2))
        self.assertIsNone(kit_members(orders, KITS, "200"))

    def test_kit_return_suggestions_merge_members(self):
        size = {"text": "Розмір макета з урахуванням доливок повинен бути 104х74мм", "category": "Общие",
                "signal": "size_exact_catalogue", "confidence": "high", "preselect": True}
        dpi = {"text": "Низьке розширення", "category": "Общие", "signal": "low_dpi",
               "confidence": "medium", "preselect": False}
        orders = [
            {**summary("101", "error"), "return_suggestions": [{**dpi, "evidence": "a.pdf: 150 dpi"}, {**size, "evidence": "b.pdf: 109x152"}]},
            {**summary("100", "passed"), "return_suggestions": [{**size, "evidence": "c.pdf"}]},
            {**summary("102", "returned_for_rework"), "return_suggestions": [{**dpi, "text": "Ушедший"}]},
            summary("200", "warning"),
        ]
        merged = kit_return_suggestions(orders[:3], KITS)
        self.assertEqual([item["text"] for item in merged], [size["text"], dpi["text"]])
        self.assertEqual(merged[0]["order_ids"], ["100", "101"])
        self.assertEqual(merged[0]["evidence"], "№ 100: c.pdf")
        # Зелёный главный не отмечает сам, красный 101 — отмечает.
        self.assertTrue(merged[0]["preselect"])
        self.assertFalse(merged[1]["preselect"])
        self.assertEqual(merged[1]["order_ids"], ["101"])

        green_only = kit_return_suggestions([orders[1], summary("101", "passed")], KITS)
        self.assertFalse(green_only[0]["preselect"])

        result = build_kit_groups(orders, KITS)["kits"][0]
        self.assertEqual(result["main_id"], "100")
        self.assertEqual(result["return_head_id"], "36056:100")
        self.assertEqual([item["text"] for item in result["return_suggestions"]], [size["text"], dpi["text"]])

    def test_return_head_without_active_main(self):
        orders = [summary("100", "returned_for_rework"), summary("102", "error"), summary("101", "warning")]
        self.assertEqual(return_head("100", orders, KITS)["order_id"], "101")
        self.assertEqual(return_head("100", [summary("102", "error"), summary("100", "error")], KITS)["order_id"], "100")
        self.assertIsNone(return_head("100", [summary("100", "accepted_for_print")], KITS))

    def test_helpers(self):
        self.assertEqual(status_bucket("failed"), "error")
        self.assertEqual(status_bucket("completed"), "passed")
        self.assertEqual(status_bucket("detected"), "processing")
        self.assertEqual(order_format({"files": [{"parsed": {"width_mm": 90.5, "height_mm": 50}}]}), "90.5x50")
        self.assertIsNone(order_format({"files": [{"parsed": None}]}))


# --------------------------------------------------------------- persistence


def kit_order(order_id: str, *, error: bool = False, size: int = 4) -> OrderCheck:
    parsed = ParsedFilename("36056", order_id, 90, 50, 4, 0, "face")
    item = FileCheck(
        path=Path(f"/orders/36056-{order_id}-90x50-face.pdf"), parsed=parsed,
        actual_width_mm=94, actual_height_mm=54, dpi=300, dpi_x=300, dpi_y=300,
        actual_format="PDF", colorspace="CMYK",
    )
    order = OrderCheck(order_id=order_id, customer_id="36056", files=[item])
    if error:
        order.errors.append("Ошибка")
    first = 1000
    members = [str(first + index) for index in range(size)]
    if order_id in members:
        order.kit = {
            "main_id": members[0], "member_ids": members,
            "position": members.index(order_id) + 1, "size": size,
        }
    return order


class KitAdapter:
    def __init__(self, orders):
        self.orders = orders
        self.total_orders = len(orders)

    def iter_inspect_orders(self):
        yield from self.orders

    def pending_files(self, _order):
        return []

    def decide(self, _order, _approved):
        return None

    def process_order(self, _order):
        return OrderArtifacts(pdf_path=None, preview_paths=[])


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)

    def coordinator(self, repository, orders):
        coordinator = RunCoordinator(repository, adapter_factory=lambda _options: KitAdapter(orders))
        self.addCleanup(coordinator.shutdown)
        run_id = coordinator.submit(ProcessingOptions(
            input_path="/orders", direction="digital", create_pdfs=False,
            generate_previews=False, copy_failures=False,
        ))["id"]
        run = coordinator.wait_for(run_id, {"completed", "failed"}, timeout=10)
        self.assertEqual(run["status"], "completed", run.get("error"))
        return coordinator, run_id

    def sql_repository(self, name="runs.sqlite3"):
        database = Database(f"sqlite:///{Path(self.temporary_directory.name) / name}")
        database.create_schema()
        self.addCleanup(database.dispose)
        return database, SqlRunRepository(database.session_factory, recover_interrupted=False)

    def test_sql_summaries_and_page_filters(self):
        _database, repository = self.sql_repository()
        orders = [kit_order("1000"), kit_order("1001", error=True), kit_order("1002"), kit_order("2000")]
        coordinator, run_id = self.coordinator(repository, orders)

        summaries = coordinator.order_summaries(run_id)
        self.assertEqual([item["aggregate_id"] for item in summaries],
                         ["36056:1000", "36056:1001", "36056:1002", "36056:2000"])
        self.assertEqual(summaries[0]["kit"]["main_id"], "1000")
        self.assertIsNone(summaries[3]["kit"])
        self.assertEqual(summaries[0]["files"][0]["parsed"]["width_mm"], 90)
        self.assertEqual(summaries[1]["status"], "error")
        with self.assertRaises(RunNotFoundError):
            coordinator.order_summaries("missing")

        page = coordinator.list_orders_page(
            run_id, page=1, page_size=10, status="all", search="",
            exclude_ids=["36056:1000", "36056:1001"],
        )
        self.assertEqual([item["order_id"] for item in page["items"]], ["1002", "2000"])
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["counts"]["all"], 4)
        self.assertEqual(page["counts"]["error"], 1)
        errors = coordinator.list_orders_page(
            run_id, page=1, page_size=10, status="error", search="",
            exclude_ids=["36056:1001"],
        )
        self.assertEqual((errors["total"], errors["counts"]["error"]), (0, 1))
        only = coordinator.list_orders_page(
            run_id, page=1, page_size=10, status="all", search="", only_ids=["36056:1002"],
        )
        self.assertEqual([item["order_id"] for item in only["items"]], ["1002"])

        self.assertNotIn("review", summaries[0])
        stored = repository.get_run(run_id)["orders"]
        by_id = {str(order["order_id"]): order for order in stored.values()}
        for item in summaries:
            self.assertEqual(item["return_suggestions"], by_id[item["order_id"]].get("return_suggestions") or [])

    def test_in_memory_summaries_and_exclude(self):
        repository = InMemoryRunRepository()
        coordinator, run_id = self.coordinator(repository, [kit_order("1000"), kit_order("1001")])
        page = coordinator.list_orders_page(
            run_id, page=1, page_size=10, status="all", search="", exclude_ids=["36056:1001"],
        )
        self.assertEqual([item["order_id"] for item in page["items"]], ["1000"])
        self.assertEqual(page["counts"]["all"], 2)
        summaries = coordinator.order_summaries(run_id)
        self.assertEqual([item["order_id"] for item in summaries], ["1000", "1001"])
        self.assertNotIn("review", summaries[1])
        self.assertFalse(hasattr(coordinator, "apply_review"))
        self.assertFalse(hasattr(repository, "save_order_extras_with_events"))


if __name__ == "__main__":
    unittest.main()
