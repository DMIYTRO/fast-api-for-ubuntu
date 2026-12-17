"""Статус заказа в Sborka перед «В печать» / «Вернуть»: повтор запроса не меняет статус
уже напечатанного, отправленного или переданного в препресс заказа."""

from __future__ import annotations

import unittest
from pathlib import Path

from services.order_kits import KitResolver, kits_from_order_info
from services.order_workflow import OrderActionCommand, OrderWorkflowService
from services.sborka_integration import SborkaIntegrationError
from services.sborka_status_guard import (
    BLOCKED_CODE,
    UNAVAILABLE_CODE,
    SborkaStatusGuard,
    StatusCheck,
    blocked_message,
    statuses_from_order_info,
)
from tests.test_order_kits import (
    MAIN, PLAIN, SECOND, THIRD, Coordinator, Lifecycle, _KitRunFixture, _PrintLifecycle,
)


class FakeSborka:
    """orderinfo как в Sborka: подзаказ — только в ``sets_array`` главного."""

    def __init__(self, statuses: dict[str, str], kits: dict[str, list[str]] | None = None):
        self.statuses = statuses
        self.kits = kits or {}
        self.calls: list[list[str]] = []
        self.fail = 0

    def __call__(self, ids):
        self.calls.append(list(ids))
        if self.fail:
            self.fail -= 1
            raise SborkaIntegrationError("Sborka не отвечает")
        members = {member for group in self.kits.values() for member in group}
        records = []
        for order_id in ids:
            if order_id in members or order_id not in self.statuses:
                continue
            record = {"id": order_id, "status": self.statuses[order_id]}
            if order_id in self.kits:
                record["sets_array"] = [
                    {"id": member, "status": self.statuses.get(member, self.statuses[order_id])}
                    for member in self.kits[order_id]
                ]
            records.append(record)
        return records


def test_statuses_include_kit_members_and_prefer_own_record():
    records = [
        {"id": "1", "status": "3", "sets_array": [{"id": "2", "status": "3"}, {"id": "9", "status": "5"}]},
        {"id": "9", "status": "1"},
    ]
    assert statuses_from_order_info(records) == {"1": "3", "2": "3", "9": "1"}


def test_guard_allows_only_waiting_orders_and_skips_unknown_ones():
    sborka = FakeSborka({"10": "1", "11": "3", "12": "12", "13": "99"})
    guard = SborkaStatusGuard(sborka)
    checks = [StatusCheck(key, key) for key in ("10", "11", "12", "13", "404")]

    refusals = guard.refusals("print", checks)

    assert set(refusals) == {"11", "12", "13"}
    assert sborka.calls == [["10", "11", "12", "13", "404"]]  # один запрос на всех
    assert refusals["11"]["code"] == BLOCKED_CODE
    assert refusals["11"]["sborka_status"] == "3"
    assert "проверен и передан в препресс (статус 3)" in refusals["11"]["message"]
    assert "выполнен (статус 12)" in refusals["12"]["message"]
    assert "в статусе 99" in refusals["13"]["message"]  # незнакомый код тоже блокирует


def test_guard_retries_once_then_refuses_when_sborka_is_down():
    sborka = FakeSborka({"10": "1"})
    sborka.fail = 1
    guard = SborkaStatusGuard(sborka, sleep=lambda _s: None)
    assert guard.refusals("print", [StatusCheck("10", "10")]) == {}
    assert len(sborka.calls) == 2

    sborka.fail = 2
    refusal = guard.refusals("reject", [StatusCheck("10", "10")])["10"]
    assert refusal["code"] == UNAVAILABLE_CODE
    assert refusal["sborka_status"] is None
    assert "на доработку не возвращён" in refusal["message"]


def test_allowed_statuses_are_configurable():
    guard = SborkaStatusGuard(FakeSborka({"10": "4"}), allowed_statuses={"1", "4"})
    assert guard.refusals("print", [StatusCheck("10", "10")]) == {}
    assert "1 «ждёт проверки препресса», 4" in blocked_message("print", "3", {"4", "1"})


class StatusGuardWorkflowTests(_KitRunFixture, unittest.TestCase):
    """Комплект MAIN+SECOND+THIRD и обычный PLAIN; PDF — в ``PDF/Print``."""

    def setUp(self):
        super().setUp()
        kits = kits_from_order_info(
            [{"id": MAIN, "sets_array": [{"id": SECOND}, {"id": THIRD}]}]
        )
        for order in self.run["orders"].values():
            if order["order_id"] in kits:
                order["kit"] = kits[order["order_id"]]
        _PrintLifecycle.root = Path(self.tmp.name)
        self.sborka = FakeSborka(
            {MAIN: "1", PLAIN: "1", "26234425": "1"}, kits={MAIN: [SECOND, THIRD]}
        )
        self.reworked: list[str] = []

    def _add_plain(self, order_id: str):
        from server.models import OrderResult

        with self.database.session_factory() as session, session.begin():
            session.add(OrderResult(run_id="run-1", order_id=order_id, status="warning", passed=True))
        self.run["orders"][order_id] = {**self.run["orders"][PLAIN], "order_id": order_id, "aggregate_id": order_id}

    def _service(self, **kwargs):
        def finder(order_ref, _run_id):
            return self.run, self.run["orders"][order_ref]

        def rework(order_id, comment, _preview, _design, _cost):
            self.reworked.append(order_id)
            return {"http_status": 200, "response": {"raw": "ok"}}

        return OrderWorkflowService(
            Coordinator(self.run),
            self.database.session_factory,
            finder,
            lifecycle_factory=_PrintLifecycle,
            prepress_sender=self._print_sender,
            rework_sender=rework,
            kit_resolver=KitResolver(lambda ids: []),
            sborka_status_guard=SborkaStatusGuard(self.sborka, sleep=lambda _s: None),
            **kwargs,
        )

    def _print_sender(self, order_id, comment):
        self.sent.append((order_id, comment))
        return {"http_status": 200}

    def _items(self, result):
        return {item["order_id"]: item for item in result["items"]}

    def test_printed_order_is_not_sent_again(self):
        self.sborka.statuses[PLAIN] = "12"

        result = self._service().prepare(OrderActionCommand((PLAIN,), run_id="run-1"), "print")

        item = self._items(result)[PLAIN]
        self.assertEqual((item["status"], item["code"], item["sborka_status"]), ("rejected", BLOCKED_CODE, "12"))
        self.assertEqual(self.sent, [])
        self.assertEqual(Lifecycle.calls, [])  # PDF не перенесён в Print
        self.assertEqual(self._status(PLAIN), "warning")
        self.assertEqual(result["print_summary"]["not_sent"][0]["code"], BLOCKED_CODE)

    def test_waiting_order_is_sent(self):
        result = self._service().prepare(OrderActionCommand((PLAIN,), run_id="run-1"), "print")

        self.assertEqual(self._items(result)[PLAIN]["status"], "prepared")
        self.assertEqual(self.sent, [(PLAIN, None)])

    def test_batch_excludes_blocked_orders(self):
        self._add_plain("26234425")
        self._add_plain("26234426")
        self.sborka.statuses["26234426"] = "3"
        sent_batches = []

        def sender(order_ids, comment):
            sent_batches.append(order_ids)
            return {"http_status": 200}

        service = self._service()
        service.prepress_sender = sender
        result = service.prepare(
            OrderActionCommand((PLAIN, "26234425", "26234426"), run_id="run-1"), "print"
        )

        self.assertEqual(sent_batches, [[PLAIN, "26234425"]])
        self.assertEqual(self._items(result)["26234426"]["code"], BLOCKED_CODE)
        self.assertEqual(self._status("26234426"), "warning")

    def test_local_retry_of_printed_order_does_not_ask_sborka(self):
        service = self._service()
        service.prepare(OrderActionCommand((PLAIN,), run_id="run-1"), "print")
        self.sborka.statuses[PLAIN] = "3"  # Sborka уже приняла заказ
        calls = len(self.sborka.calls)

        retry = service.prepare(OrderActionCommand((PLAIN,), run_id="run-1"), "print")

        self.assertTrue(self._items(retry)[PLAIN].get("idempotent"))
        self.assertEqual(len(self.sborka.calls), calls)

    def test_returned_order_is_not_returned_again(self):
        self.sborka.statuses[PLAIN] = "2"

        result = self._service().prepare(OrderActionCommand((PLAIN,), run_id="run-1"), "reject")

        item = self._items(result)[PLAIN]
        self.assertEqual(item["code"], BLOCKED_CODE)
        self.assertIn("возвращён клиенту на доработку (статус 2)", item["message"])
        self.assertEqual(self.reworked, [])
        self.assertEqual(self._status(PLAIN), "warning")

    def test_order_in_prepress_cannot_be_returned(self):
        self.sborka.statuses[PLAIN] = "3"

        result = self._service().prepare(OrderActionCommand((PLAIN,), run_id="run-1"), "reject")

        self.assertEqual(self._items(result)[PLAIN]["code"], BLOCKED_CODE)
        self.assertEqual(self.reworked, [])

    def test_sborka_down_blocks_send(self):
        self.sborka.fail = 2

        result = self._service().prepare(OrderActionCommand((PLAIN,), run_id="run-1"), "print")

        self.assertEqual(self._items(result)[PLAIN]["code"], UNAVAILABLE_CODE)
        self.assertEqual(self.sent, [])

    def test_kit_already_in_prepress_refuses_every_member(self):
        self.sborka.statuses.update({MAIN: "3"})

        result = self._service().prepare(
            OrderActionCommand((MAIN, SECOND, THIRD), run_id="run-1"), "print"
        )

        items = self._items(result)
        self.assertEqual({item["code"] for item in items.values()}, {BLOCKED_CODE})
        self.assertIn(f"главный заказ комплекта {MAIN} в Sborka уже проверен", items[SECOND]["message"])
        self.assertEqual(self.sent, [])
        self.assertEqual(Lifecycle.calls, [])

    def test_kit_member_status_comes_from_main_sets_array(self):
        """Главный отменён: комплект проводит подзаказ, его статус — из ``sets_array``."""
        self.run["orders"][MAIN]["status"] = "cancelled"
        self.sborka.statuses.update({MAIN: "14", SECOND: "5", THIRD: "5"})

        result = self._service().prepare(OrderActionCommand((SECOND, THIRD), run_id="run-1"), "print")

        items = self._items(result)
        self.assertEqual(items[SECOND]["sborka_status"], "5")
        self.assertEqual(items[THIRD]["code"], BLOCKED_CODE)
        self.assertIn(MAIN, self.sborka.calls[0])
        self.assertEqual(self.sent, [])

    def test_kit_return_checks_only_the_order_sent_to_sborka(self):
        self.sborka.statuses.update({MAIN: "1", SECOND: "2", THIRD: "2"})

        result = self._service().prepare(OrderActionCommand((SECOND,), run_id="run-1"), "reject")

        self.assertEqual(self.reworked, [MAIN])
        self.assertTrue(all(item["status"] == "prepared" for item in result["items"]))
        self.assertEqual(self.sborka.calls, [[MAIN]])  # подзаказы возвращены локально

    def test_kit_return_blocked_by_main_status(self):
        self.sborka.statuses.update({MAIN: "12"})

        result = self._service().prepare(OrderActionCommand((MAIN, SECOND), run_id="run-1"), "reject")

        items = self._items(result)
        self.assertEqual(items[MAIN]["code"], BLOCKED_CODE)
        self.assertEqual(items[SECOND]["code"], "kit_main_failed")
        self.assertIn("выполнен (статус 12)", items[SECOND]["message"])
        self.assertEqual(self.reworked, [])
        self.assertEqual(self._status(SECOND), "warning")
