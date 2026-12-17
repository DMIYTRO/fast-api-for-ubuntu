import json
import os
from pathlib import Path
import threading
import time
import unittest
from unittest import mock

from processing.models import FileCheck, OrderCheck, ParsedFilename
from services.batch_adapter import OrderArtifacts, ProcessingOptions
from services import coordinator as coordinator_module
from services.coordinator import (
    AmbiguousOrderError,
    InvalidRunStateError,
    RunCoordinator,
    RunNotFoundError,
    _OrderPool,
    _order_worker_count,
    _stored_order_key,
)
from services.dto import order_check_to_dto
from services.repository import InMemoryRunRepository


def make_order(
    order_id: str, *, customer_id: str = "42", waiting: bool = False, warning: bool = False
):
    parsed = ParsedFilename(
        customer_id=customer_id,
        order_id=order_id,
        width_mm=90,
        height_mm=50,
        front_colors=4,
        back_colors=0,
        side="face",
    )
    item = FileCheck(
        path=Path(f"/orders/{order_id}-face.jpg"),
        parsed=parsed,
        actual_width_mm=92,
        actual_height_mm=52,
        dpi=300,
        dpi_x=300,
        dpi_y=300,
        actual_format="JPEG",
        colorspace="CMYK",
        resample_decision="ask_confirmation" if waiting else "accept",
    )
    if warning:
        item.warnings.append("проверить цвет")
    return OrderCheck(order_id=order_id, customer_id=customer_id, files=[item])


class FakeAdapter:
    def __init__(
        self,
        orders,
        *,
        calls=None,
        scan_error=None,
        processing_errors=None,
    ):
        self.orders = orders
        self.calls = calls if calls is not None else []
        self.scan_error = scan_error
        self.processing_errors = processing_errors or {}
        self.stage_entered = None

    def scan_and_inspect(self):
        self.calls.append("scan")
        if self.scan_error:
            raise self.scan_error
        return self.orders

    def pending_files(self, order):
        return [
            item
            for item in order.files
            if item.resample_decision == "ask_confirmation"
        ]

    def decide(self, order, approved):
        self.calls.append(("decide", order.order_id, approved))
        for item in self.pending_files(order):
            item.resample_confirmed = approved
            item.resample_decision = "auto_correct" if approved else "reject"
            item.needs_resample = approved
            if not approved:
                item.errors.append("коррекция отклонена")

    def process_order(self, order):
        if self.stage_entered:
            self.stage_entered.set()
        self.calls.append(("process", order.order_id))
        errors = self.processing_errors.get(order.order_id, [])
        return OrderArtifacts(
            pdf_path=Path(f"/out/{order.order_id}.pdf") if not errors else None,
            preview_paths=(
                [Path(f"/out/{order.order_id}-face.png")] if not errors else []
            ),
            errors=errors,
        )


class BlockingAdapter(FakeAdapter):
    def __init__(self, orders, block_order):
        super().__init__(orders)
        self.block_order = block_order
        self.processing_started = threading.Event()
        self.release_processing = threading.Event()

    def process_order(self, order):
        if order.order_id == self.block_order:
            self.processing_started.set()
            self.release_processing.wait(timeout=2)
        return super().process_order(order)


class ParallelBlockingAdapter(FakeAdapter):
    def __init__(self, orders):
        super().__init__(orders)
        self.processing_started = threading.Event()
        self.release_processing = threading.Event()
        self._started_order_ids = set()
        self._started_lock = threading.Lock()

    def process_order(self, order):
        with self._started_lock:
            self._started_order_ids.add(order.order_id)
            if len(self._started_order_ids) == 2:
                self.processing_started.set()
        self.release_processing.wait(timeout=2)
        return super().process_order(order)


class PitStopBlockingAdapter(FakeAdapter):
    pitstop_enabled = True

    def __init__(self, orders):
        super().__init__(orders)
        self.processing_started = threading.Event()
        self.release_processing = threading.Event()

    def process_order(self, order):
        self.processing_started.set()
        self.release_processing.wait(timeout=2)
        return OrderArtifacts(
            pdf_path=Path(f"/out/{order.order_id}.pdf"),
            preview_paths=[Path(f"/out/{order.order_id}.png")],
            pitstop={
                "check_id": "pitstop-1",
                "execution_status": "completed",
                "verdict": "error",
                "checked_revision": 1,
                "profile": {"key": "digital", "name": "Test", "version": None},
                "counts": {"errors": 1, "warnings": 0},
                "issues": [],
                "reports": {"json_url": None, "xml_url": None},
            },
            current_pdf_revision=1,
            current_pdf_sha256="a" * 64,
        )


class IncrementalBlockingAdapter(FakeAdapter):
    def __init__(self, orders):
        super().__init__(orders)
        self.second_inspection_started = threading.Event()
        self.release_second_inspection = threading.Event()
        self.total_orders = len(orders)

    def iter_inspect_orders(self):
        yield self.orders[0]
        self.second_inspection_started.set()
        self.release_second_inspection.wait(timeout=2)
        yield self.orders[1]


class LatePostpressAdapter(FakeAdapter):
    """Sborka metadata is applied inside process_order, after order.detected."""

    def iter_inspect_orders(self):
        yield from self.orders

    def process_order(self, order):
        order.postpress = {"fold": {"type": "half-fold", "count": 1}}
        return super().process_order(order)


class RunCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.repository = InMemoryRunRepository()
        self.adapters = {}

        def factory(options):
            return self.adapters[options.input_path]

        self.coordinator = RunCoordinator(
            self.repository, adapter_factory=factory
        )

    def tearDown(self):
        self.coordinator.shutdown()

    def submit(self, name):
        return self.coordinator.submit(
            ProcessingOptions(input_path=name, direction="digital")
        )

    def test_waiting_order_does_not_block_other_orders(self):
        calls = []
        self.adapters["first"] = FakeAdapter(
            [make_order("needs-decision", waiting=True), make_order("ready")],
            calls=calls,
        )
        run_id = self.submit("first")["id"]
        run = self.coordinator.wait_for(
            run_id, {"waiting_confirmation"}, timeout=2
        )

        self.assertEqual(run["orders"]["needs-decision"]["status"], "waiting_confirmation")
        self.assertEqual(run["orders"]["ready"]["status"], "passed")
        self.assertIn(("process", "ready"), calls)
        self.assertNotIn(("process", "needs-decision"), calls)

        self.coordinator.confirm_correction(run_id, "needs-decision")
        completed = self.coordinator.wait_for(run_id, {"completed"}, timeout=2)
        self.assertEqual(completed["processed_orders"], 2)
        self.assertEqual(completed["orders"]["needs-decision"]["status"], "passed")

        event_types = [event.type for event in self.coordinator.events(run_id)]
        self.assertLess(
            event_types.index("order.waiting_confirmation"),
            event_types.index("order.completed"),
        )
        self.assertIn("order.correction_confirmed", event_types)
        self.assertEqual(event_types[-1], "run.completed")

    def test_has_unsettled_run_covers_waiting_confirmation_until_completed(self):
        # Таймер «Получить заказ»: запуск, ждущий решения, освобождает воркер
        # (_active_run_id = None), но партия ещё не закрыта.
        self.assertFalse(self.coordinator.has_unsettled_run())
        self.adapters["unsettled"] = FakeAdapter([make_order("waits", waiting=True)])
        run_id = self.submit("unsettled")["id"]
        self.coordinator.wait_for(run_id, {"waiting_confirmation"}, timeout=2)
        self.assertIsNone(self.coordinator.active_run_id())
        self.assertTrue(self.coordinator.has_unsettled_run())

        self.coordinator.confirm_correction(run_id, "waits")
        self.coordinator.wait_for(run_id, {"completed"}, timeout=2)
        self.assertFalse(self.coordinator.has_unsettled_run())

    def test_run_completes_when_other_orders_were_handed_off_while_waiting(self):
        # Run b6cd1d94… (2026-11-25): orders were sent to print / returned while
        # one waited for a correction; after the confirmation the run stayed
        # «running» forever (processed=5 total=14, scheduler.run_unsettled).
        self.adapters["handoff"] = FakeAdapter(
            [make_order("waits", waiting=True), make_order("printed"), make_order("returned")]
        )
        run_id = self.submit("handoff")["id"]
        self.coordinator.wait_for(run_id, {"waiting_confirmation"}, timeout=2)
        for order_id, status in (("printed", "accepted_for_print"), ("returned", "returned_for_rework")):
            self.coordinator.apply_file_transition(
                run_id, order_id, status=status, source_paths={}, pdf_path=None, preview_paths=[]
            )

        self.coordinator.confirm_correction(run_id, "waits")
        completed = self.coordinator.wait_for(run_id, {"completed"}, timeout=2)

        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["processed_orders"], 3)
        self.assertEqual(completed["orders"]["printed"]["status"], "accepted_for_print")
        self.assertEqual(completed["orders"]["returned"]["status"], "returned_for_rework")

    def test_later_check_cancelling_a_waiting_order_closes_the_old_run(self):
        # Run 798b89a8 (2026-12-17): заказы 26410647–49 ждали «Применить», потом клиент
        # их отменил; новая проверка удалила исходники, но старый запуск остался
        # waiting_confirmation и таймер «Получить заказ» стоял (blocker=run).
        self.adapters["old"] = FakeAdapter(
            [make_order("waits", waiting=True), make_order("other", waiting=True), make_order("ready")]
        )
        old_id = self.submit("old")["id"]
        self.coordinator.wait_for(old_id, {"waiting_confirmation"}, timeout=2)
        self.assertTrue(self.coordinator.has_unsettled_run())

        cancelled = make_order("waits")
        cancelled.sborka_cancelled = {"sborka_status": "14"}
        self.adapters["new"] = FakeAdapter([cancelled])
        self.submit("new")
        self.coordinator.wait_for(old_id, {"waiting_confirmation"}, timeout=2)
        time.sleep(0.3)

        old = self.coordinator.get_run(old_id)
        self.assertEqual(old["orders"]["waits"]["status"], "cancelled")
        self.assertEqual(old["orders"]["other"]["status"], "waiting_confirmation")
        self.assertEqual(old["status"], "waiting_confirmation")

        # Последний ждущий заказ тоже отменён: запуск закрывается.
        cancelled_other = make_order("other")
        cancelled_other.sborka_cancelled = {"sborka_status": "14"}
        self.adapters["new2"] = FakeAdapter([cancelled_other])
        new2_id = self.submit("new2")["id"]
        old = self.coordinator.wait_for(old_id, {"completed"}, timeout=3)
        self.coordinator.wait_for(new2_id, {"completed"}, timeout=3)
        self.assertEqual(old["orders"]["other"]["status"], "cancelled")
        self.assertEqual(old["orders"]["ready"]["status"], "passed")
        self.assertFalse(self.coordinator.has_unsettled_run())

    def test_returning_waiting_orders_completes_the_run(self):
        # Комплект 26321285 (03.12): заказы, ждущие решения по коррекции, вернули
        # на доработку без «Применить»/«Отклонить» — проверка должна завершиться.
        self.adapters["return-waiting"] = FakeAdapter(
            [make_order("waits-1", waiting=True), make_order("waits-2", waiting=True), make_order("ready")]
        )
        run_id = self.submit("return-waiting")["id"]
        self.coordinator.wait_for(run_id, {"waiting_confirmation"}, timeout=2)

        self.coordinator.apply_file_transition(
            run_id, "waits-1", status="returned_for_rework", source_paths={}, pdf_path=None, preview_paths=[]
        )
        self.assertEqual(self.coordinator.get_run(run_id)["status"], "waiting_confirmation")
        self.coordinator.apply_file_transition(
            run_id, "waits-2", status="returned_for_rework", source_paths={}, pdf_path=None, preview_paths=[]
        )

        run = self.coordinator.get_run(run_id)
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["processed_orders"], 3)
        self.assertFalse(self.coordinator.has_unsettled_run())
        with self.assertRaises(InvalidRunStateError):
            self.coordinator.confirm_correction(run_id, "waits-1")

    def test_cancel_keeps_handed_off_orders(self):
        self.adapters["cancel-handoff"] = FakeAdapter(
            [make_order("waits", waiting=True), make_order("printed")]
        )
        run_id = self.submit("cancel-handoff")["id"]
        self.coordinator.wait_for(run_id, {"waiting_confirmation"}, timeout=2)
        self.coordinator.apply_file_transition(
            run_id, "printed", status="accepted_for_print", source_paths={}, pdf_path=None,
            preview_paths=[],
        )

        self.coordinator.cancel(run_id)
        run = self.coordinator.wait_for(run_id, {"cancelled"}, timeout=2)

        self.assertEqual(run["orders"]["printed"]["status"], "accepted_for_print")
        self.assertEqual(run["orders"]["waits"]["status"], "cancelled")

    def test_late_postpress_reaches_order_completed_event_and_run_state(self):
        self.adapters["postpress"] = LatePostpressAdapter([make_order("100")])
        run_id = self.submit("postpress")["id"]
        self.coordinator.wait_for(run_id, {"completed"}, timeout=2)

        events = {event.type: event.data for event in self.coordinator.events(run_id)}
        self.assertNotIn("postpress", events["order.detected"]["order"])
        self.assertEqual(
            events["order.completed"]["order"]["postpress"]["fold"]["type"],
            "half-fold",
        )
        self.assertEqual(
            self.coordinator.get_run(run_id)["orders"]["100"]["postpress"]["fold"]["type"],
            "half-fold",
        )

    def test_first_order_events_are_persisted_before_second_inspection_finishes(self):
        adapter = IncrementalBlockingAdapter(
            [make_order("first"), make_order("second")]
        )
        self.adapters["incremental"] = adapter
        run_id = self.submit("incremental")["id"]

        self.assertTrue(adapter.second_inspection_started.wait(timeout=2))
        events_before_release = self.coordinator.events(run_id)
        detected_ids = [
            event.data["order_id"]
            for event in events_before_release
            if event.type == "order.detected"
        ]
        checked_ids = [
            event.data["order_id"]
            for event in events_before_release
            if event.type == "order.checked"
        ]
        self.assertEqual(detected_ids, ["first"])
        self.assertEqual(checked_ids, ["first"])
        self.assertEqual(
            self.coordinator.get_run(run_id)["orders"]["first"]["status"],
            "passed",
        )

        adapter.release_second_inspection.set()
        completed = self.coordinator.wait_for(run_id, {"completed"}, timeout=2)
        self.assertEqual(completed["total_orders"], 2)
        self.assertIn("second", completed["orders"])

    def test_bare_duplicate_order_number_is_not_resolved_by_first_dictionary_key(self):
        run = {
            "orders": {
                "1001": {"order_id": "1001", "customer_id": "10"},
                "20:1001": {
                    "aggregate_id": "20:1001",
                    "order_id": "1001",
                    "customer_id": "20",
                },
            }
        }
        self.assertEqual(_stored_order_key(run, "20:1001"), "20:1001")
        with self.assertRaises(AmbiguousOrderError):
            _stored_order_key(run, "1001")

    def test_duplicate_order_ids_have_distinct_sse_identity(self):
        orders = [
            make_order("same-order", customer_id="customer-a"),
            make_order("same-order", customer_id="customer-b"),
        ]
        self.adapters["duplicate-identities"] = FakeAdapter(orders)
        run_id = self.submit("duplicate-identities")["id"]
        completed = self.coordinator.wait_for(run_id, {"completed"}, timeout=2)

        self.assertEqual(
            {value["aggregate_id"] for value in completed["orders"].values()},
            {"customer-a:same-order", "customer-b:same-order"},
        )
        for event_type in (
            "order.detected",
            "order.checked",
            "order.completed",
            "pdf.created",
            "preview.created",
        ):
            matching = [
                event for event in self.coordinator.events(run_id)
                if event.type == event_type
            ]
            self.assertEqual(len(matching), 2, event_type)
            self.assertEqual(
                {event.data["aggregate_id"] for event in matching},
                {"customer-a:same-order", "customer-b:same-order"},
                event_type,
            )
            self.assertEqual({event.data["order_id"] for event in matching}, {"same-order"})
            self.assertEqual(
                {event.data["customer_id"] for event in matching},
                {"customer-a", "customer-b"},
            )

    def test_pitstop_order_never_becomes_terminal_green_before_final_result(self):
        adapter = PitStopBlockingAdapter([make_order("pitstop-order")])
        self.adapters["pitstop"] = adapter
        run_id = self.submit("pitstop")["id"]

        self.assertTrue(adapter.processing_started.wait(timeout=2))
        pending = self.coordinator.get_run(run_id)["orders"]["pitstop-order"]
        self.assertEqual(pending["source_status"], "passed")
        self.assertEqual(pending["status"], "processing")
        checked = next(
            event
            for event in self.coordinator.events(run_id)
            if event.type == "order.checked"
        )
        self.assertEqual(checked.data["status"], "processing")

        adapter.release_processing.set()
        completed = self.coordinator.wait_for(run_id, {"completed"}, timeout=2)
        final = completed["orders"]["pitstop-order"]
        self.assertEqual(final["status"], "warning")
        self.assertTrue(final["passed"])
        event_types = [event.type for event in self.coordinator.events(run_id)]
        self.assertIn("pitstop.check_completed", event_types)

    def test_independent_orders_process_in_parallel(self):
        adapter = ParallelBlockingAdapter([make_order("first"), make_order("second")])
        self.adapters["parallel"] = adapter

        run_id = self.submit("parallel")["id"]

        self.assertTrue(adapter.processing_started.wait(timeout=2))
        adapter.release_processing.set()
        completed = self.coordinator.wait_for(run_id, {"completed"}, timeout=2)
        self.assertEqual(completed["processed_orders"], 2)

        event_types = [event.type for event in self.coordinator.events(run_id)]
        self.assertEqual(event_types.count("order.completed"), 2)

    def test_rejection_completes_order_as_error_and_cannot_be_repeated(self):
        self.adapters["reject"] = FakeAdapter(
            [make_order("order-1", waiting=True)]
        )
        run_id = self.submit("reject")["id"]
        self.coordinator.wait_for(run_id, {"waiting_confirmation"}, timeout=2)
        self.coordinator.reject_correction(run_id, "order-1")
        completed = self.coordinator.wait_for(run_id, {"completed"}, timeout=2)

        self.assertEqual(completed["failed_orders"], 1)
        self.assertEqual(completed["orders"]["order-1"]["status"], "error")
        with self.assertRaises(InvalidRunStateError):
            self.coordinator.reject_correction(run_id, "order-1")

    def test_correction_policy_can_approve_without_waiting(self):
        calls = []
        self.adapters["auto"] = FakeAdapter(
            [make_order("order-1", waiting=True)], calls=calls
        )
        run = self.coordinator.submit(
            ProcessingOptions(
                input_path="auto",
                direction="digital",
                correction_policy="auto",
            )
        )
        completed = self.coordinator.wait_for(run["id"], {"completed"}, timeout=2)
        self.assertEqual(completed["orders"]["order-1"]["status"], "passed")
        self.assertIn(("decide", "order-1", True), calls)

    def test_correction_policy_can_reject_without_waiting(self):
        calls = []
        self.adapters["auto-reject"] = FakeAdapter(
            [make_order("order-1", waiting=True)], calls=calls
        )
        run = self.coordinator.submit(
            ProcessingOptions(
                input_path="auto-reject",
                direction="digital",
                correction_policy="reject",
            )
        )
        completed = self.coordinator.wait_for(run["id"], {"completed"}, timeout=2)
        self.assertEqual(completed["orders"]["order-1"]["status"], "error")
        self.assertIn(("decide", "order-1", False), calls)

    def test_auto_policy_keeps_over_limit_correction_waiting_for_operator(self):
        calls = []
        adapter = FakeAdapter([make_order("order-1", waiting=True)], calls=calls)
        # BatchProcessorAdapter: в «автоматическом» режиме малые коррекции уже
        # применены, а ожидающие подтверждения (выше предела) решает оператор.
        adapter.auto_approves_pending = False
        self.adapters["auto-over-limit"] = adapter
        run = self.coordinator.submit(
            ProcessingOptions(
                input_path="auto-over-limit",
                direction="digital",
                approve_corrections=True,
                correction_policy="auto",
            )
        )
        waiting = self.coordinator.wait_for(
            run["id"], {"waiting_confirmation"}, timeout=2
        )
        self.assertEqual(
            waiting["orders"]["order-1"]["status"], "waiting_confirmation"
        )
        self.assertNotIn(("decide", "order-1", True), calls)

    def test_waiting_run_releases_worker_for_next_run(self):
        self.adapters["blocking"] = FakeAdapter(
            [make_order("order-1", waiting=True)]
        )
        self.adapters["next"] = FakeAdapter([make_order("order-2")])
        first_id = self.submit("blocking")["id"]
        self.coordinator.wait_for(first_id, {"waiting_confirmation"}, timeout=2)
        second_id = self.submit("next")["id"]

        second = self.coordinator.wait_for(second_id, {"completed"}, timeout=2)
        self.assertEqual(second["orders"]["order-2"]["status"], "passed")
        self.assertEqual(
            self.coordinator.get_run(first_id)["status"], "waiting_confirmation"
        )
        self.coordinator.confirm_correction(first_id, "order-1")
        self.coordinator.wait_for(first_id, {"completed"}, timeout=2)

    def test_worker_failure_is_persisted_and_next_run_still_runs(self):
        self.adapters["broken"] = FakeAdapter(
            [], scan_error=RuntimeError("ImageMagick unavailable")
        )
        self.adapters["healthy"] = FakeAdapter([make_order("order-2")])
        broken_id = self.submit("broken")["id"]
        healthy_id = self.submit("healthy")["id"]

        broken = self.coordinator.wait_for(broken_id, {"failed"}, timeout=2)
        healthy = self.coordinator.wait_for(healthy_id, {"completed"}, timeout=2)
        self.assertIn("ImageMagick unavailable", broken["error"])
        self.assertEqual(healthy["status"], "completed")
        self.assertEqual(
            [event.type for event in self.coordinator.events(broken_id)][-1],
            "run.failed",
        )

    def test_stuck_order_times_out_run_and_next_run_completes(self):
        blocked = threading.Event()
        release = threading.Event()

        class HungAdapter(FakeAdapter):
            def process_order(self, order):
                blocked.set()
                release.wait()
                return super().process_order(order)

        self.coordinator.shutdown()
        self.coordinator = RunCoordinator(
            self.repository,
            adapter_factory=lambda options: self.adapters[options.input_path],
            order_timeout_seconds=0.05,
        )
        self.adapters["hung"] = HungAdapter([make_order("hung")])
        self.adapters["after-hung"] = FakeAdapter([make_order("healthy")])
        failed_id = self.submit("hung")["id"]
        self.assertTrue(blocked.wait(timeout=1))
        failed = self.coordinator.wait_for(failed_id, {"completed"}, timeout=1)
        order = failed["orders"]["hung"]
        self.assertEqual(order["status"], "error")
        self.assertIn("Превышено время", order["processing_errors"][0])
        self.assertEqual(failed["stage_label"], "Готово")

        healthy_id = self.submit("after-hung")["id"]
        healthy = self.coordinator.wait_for(healthy_id, {"completed"}, timeout=1)
        self.assertEqual(healthy["orders"]["healthy"]["status"], "passed")
        release.set()

    def test_stale_terminal_active_id_does_not_block_new_run(self):
        self.adapters["first"] = FakeAdapter([])
        first_id = self.submit("first")["id"]
        self.coordinator.wait_for(first_id, {"completed"}, timeout=2)
        # Reproduce a long-running process whose in-memory active pointer was
        # not updated after another process finalized the database row.
        self.coordinator._active_run_id = first_id
        self.adapters["second"] = FakeAdapter([make_order("order-2")])

        second_id = self.submit("second")["id"]
        completed = self.coordinator.wait_for(
            second_id, {"completed"}, timeout=2
        )

        self.assertEqual(completed["orders"]["order-2"]["status"], "passed")

    def test_cancel_queued_run_never_executes_it(self):
        self.adapters["blocking"] = FakeAdapter(
            [make_order("order-1", waiting=True)]
        )
        queued_calls = []
        self.adapters["queued"] = FakeAdapter(
            [make_order("order-2")], calls=queued_calls
        )
        first_id = self.submit("blocking")["id"]
        self.coordinator.wait_for(first_id, {"waiting_confirmation"}, timeout=2)
        queued_id = self.submit("queued")["id"]

        cancelled = self.coordinator.cancel(queued_id)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(queued_calls, [])

    def test_cancel_waiting_run_releases_next_run(self):
        self.adapters["waiting"] = FakeAdapter(
            [make_order("order-1", waiting=True)]
        )
        self.adapters["after-cancel"] = FakeAdapter([make_order("order-2")])
        first_id = self.submit("waiting")["id"]
        self.coordinator.wait_for(first_id, {"waiting_confirmation"}, timeout=2)
        second_id = self.submit("after-cancel")["id"]

        cancelled = self.coordinator.cancel(first_id)
        completed = self.coordinator.wait_for(second_id, {"completed"}, timeout=2)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(completed["status"], "completed")

    def test_processing_tool_error_is_an_order_error_not_a_run_failure(self):
        self.adapters["tool-error"] = FakeAdapter(
            [make_order("bad-pdf"), make_order("good")],
            processing_errors={"bad-pdf": ["PDF: Ghostscript failed"]},
        )
        run_id = self.submit("tool-error")["id"]
        completed = self.coordinator.wait_for(run_id, {"completed"}, timeout=2)

        self.assertEqual(completed["failed_orders"], 1)
        self.assertEqual(completed["passed_orders"], 1)
        self.assertIn(
            "Ghostscript",
            completed["orders"]["bad-pdf"]["processing_errors"][0],
        )

    def test_unexpected_order_exception_is_an_order_error_not_a_run_failure(self):
        """Проверка e1efbce1 (19.11): исключение одного заказа (исчезнувшая копия в
        PDF/Print) уронило всю проверку, остальные заказы остались без итога."""

        class Exploding(FakeAdapter):
            def process_order(self, order):
                if order.order_id == "26237531":
                    raise FileNotFoundError("PDF/Print/26237531.pdf исчез")
                return super().process_order(order)

        self.adapters["exploding"] = Exploding([make_order("26237531"), make_order("good")])
        run_id = self.submit("exploding")["id"]
        completed = self.coordinator.wait_for(run_id, {"completed", "failed"}, timeout=2)

        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["orders"]["26237531"]["status"], "error")
        self.assertIn("Сбой обработки заказа", completed["orders"]["26237531"]["processing_errors"][0])
        self.assertEqual(completed["orders"]["good"]["status"], "passed")

    def test_cancel_discards_a_confirmation_resume_already_in_queue(self):
        adapter = BlockingAdapter(
            [make_order("waiting", waiting=True), make_order("slow")],
            block_order="slow",
        )
        self.adapters["cancel-race"] = adapter
        run_id = self.submit("cancel-race")["id"]
        self.assertTrue(adapter.processing_started.wait(timeout=2))
        self.coordinator.confirm_correction(run_id, "waiting")
        self.coordinator.cancel(run_id)
        adapter.release_processing.set()

        cancelled = self.coordinator.wait_for(run_id, {"cancelled"}, timeout=2)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertNotIn(("process", "waiting"), adapter.calls)

    def test_orders_confirmed_while_another_resume_runs_are_all_processed(self):
        # Прод 2026-11-16: оператор подтвердил несколько заказов подряд, пока первый
        # подтверждённый ещё обрабатывался; остальные навсегда оставались в очереди
        # возобновлений, а проверка — «running» и активной, блокируя все следующие.
        adapter = BlockingAdapter(
            [make_order("a", waiting=True), make_order("b", waiting=True),
             make_order("c", waiting=True)],
            block_order="a",
        )
        self.adapters["confirm-burst"] = adapter
        run_id = self.submit("confirm-burst")["id"]
        self.coordinator.wait_for(run_id, {"waiting_confirmation"}, timeout=2)

        self.coordinator.confirm_correction(run_id, "a")
        self.assertTrue(adapter.processing_started.wait(timeout=2))
        self.coordinator.confirm_correction(run_id, "b")
        self.coordinator.confirm_correction(run_id, "c")
        adapter.release_processing.set()

        completed = self.coordinator.wait_for(run_id, {"completed"}, timeout=3)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["processed_orders"], 3)
        for order_id in ("a", "b", "c"):
            self.assertIn(("process", order_id), adapter.calls)

        self.adapters["next"] = FakeAdapter([make_order("next")])
        next_id = self.submit("next")["id"]
        self.assertEqual(
            self.coordinator.wait_for(next_id, {"completed"}, timeout=2)["status"], "completed"
        )

    def test_event_ids_are_replayable_for_sse(self):
        self.adapters["events"] = FakeAdapter([make_order("one")])
        run_id = self.submit("events")["id"]
        self.coordinator.wait_for(run_id, {"completed"}, timeout=2)
        events = self.coordinator.events(run_id)

        self.assertEqual([event.id for event in events], list(range(1, len(events) + 1)))
        replay = self.coordinator.events(run_id, after_id=events[-2].id)
        self.assertEqual([event.id for event in replay], [events[-1].id])
        self.assertIn(f"id: {events[0].id}\n", events[0].as_sse())
        self.assertIn(f"event: {events[0].type}\n", events[0].as_sse())


class SleepingAdapter(FakeAdapter):
    """Every order takes a fixed time; selected orders block until released."""

    def __init__(self, orders, *, seconds, hang=(), release=None):
        super().__init__(orders)
        self.seconds = seconds
        self.hang = set(hang)
        self.release = release or threading.Event()
        self.hung_threads = {}
        self.hung_returned = threading.Event()

    def process_order(self, order):
        if order.order_id in self.hang:
            self.hung_threads[order.order_id] = threading.current_thread()
            self.release.wait(timeout=10)
            result = super().process_order(order)
            self.hung_returned.set()
            return result
        time.sleep(self.seconds)
        return super().process_order(order)


class OrderTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.repository = InMemoryRunRepository()
        self.adapters = {}
        self.coordinators = []

    def tearDown(self):
        for adapter in self.adapters.values():
            if isinstance(adapter, SleepingAdapter):
                adapter.release.set()
        for coordinator in self.coordinators:
            coordinator.shutdown()

    def make_coordinator(self, *, workers, timeout):
        coordinator = RunCoordinator(
            self.repository,
            adapter_factory=lambda options: self.adapters[options.input_path],
            order_timeout_seconds=timeout,
            order_workers=workers,
        )
        self.coordinators.append(coordinator)
        return coordinator

    def submit(self, coordinator, name):
        return coordinator.submit(
            ProcessingOptions(input_path=name, direction="digital")
        )["id"]

    def test_queued_orders_never_time_out_for_waiting(self):
        # 10 orders x 0.05 s on one worker = 0.5 s of queue time, which is
        # longer than the 0.2 s timeout; each order alone is well within it.
        orders = [make_order(f"queued-{index}") for index in range(10)]
        self.adapters["queue"] = SleepingAdapter(orders, seconds=0.05)
        coordinator = self.make_coordinator(workers=1, timeout=0.2)
        run_id = self.submit(coordinator, "queue")

        completed = coordinator.wait_for(run_id, {"completed"}, timeout=10)

        self.assertEqual(completed["status"], "completed")
        self.assertEqual(
            {order["status"] for order in completed["orders"].values()}, {"passed"}
        )
        self.assertEqual(completed["passed_orders"], 10)
        self.assertEqual(completed["processed_orders"], 10)
        self.assertEqual(completed["failed_orders"], 0)

    def test_stuck_order_times_out_alone_and_queued_orders_still_run(self):
        orders = [make_order(name) for name in ("first", "hung", "second", "third")]
        adapter = SleepingAdapter(orders, seconds=0.01, hang={"hung"})
        self.adapters["stuck"] = adapter
        # One worker: the remaining orders can only run if the stuck worker
        # is replaced.
        coordinator = self.make_coordinator(workers=1, timeout=0.2)
        run_id = self.submit(coordinator, "stuck")

        completed = coordinator.wait_for(run_id, {"completed"}, timeout=10)

        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["orders"]["hung"]["status"], "error")
        self.assertRegex(
            completed["orders"]["hung"]["processing_errors"][0],
            r"^Превышено время обработки",
        )
        for name in ("first", "second", "third"):
            self.assertEqual(completed["orders"][name]["status"], "passed", name)
        self.assertEqual(completed["processed_orders"], 4)
        self.assertEqual(completed["failed_orders"], 1)
        self.assertEqual(completed["passed_orders"], 3)
        self.assertNotIn(("process", "hung"), adapter.calls)

    def test_late_result_does_not_overwrite_timeout_error(self):
        hold_second = threading.Event()

        class Adapter(SleepingAdapter):
            def process_order(self, order):
                if order.order_id == "second":
                    hold_second.wait(timeout=10)
                return super().process_order(order)

        adapter = Adapter(
            [make_order("hung"), make_order("second")], seconds=0, hang={"hung"}
        )
        self.adapters["late"] = adapter
        # One worker: "second" waits in the queue (no timeout while queued),
        # then runs on the replacement worker and holds the run active while
        # the late result of "hung" arrives.
        coordinator = self.make_coordinator(workers=1, timeout=1.0)
        run_id = self.submit(coordinator, "late")

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if coordinator.get_run(run_id)["orders"].get("hung", {}).get("status") == "error":
                break
            time.sleep(0.02)
        self.assertEqual(coordinator.get_run(run_id)["status"], "running")

        # The run is still active (second is held) when the late result lands.
        adapter.release.set()
        self.assertTrue(adapter.hung_returned.wait(timeout=5))
        adapter.hung_threads["hung"].join(timeout=5)
        self.assertFalse(adapter.hung_threads["hung"].is_alive())

        during = coordinator.get_run(run_id)["orders"]["hung"]
        self.assertEqual(during["status"], "error")
        self.assertIn("Превышено время обработки", during["processing_errors"][0])
        hold_second.set()
        completed = coordinator.wait_for(run_id, {"completed"}, timeout=5)
        self.assertEqual(completed["orders"]["hung"]["status"], "error")
        self.assertEqual(completed["orders"]["second"]["status"], "passed")
        hung_events = [
            event for event in coordinator.events(run_id)
            if event.data.get("order_id") == "hung"
            and event.type in {"order.completed", "pdf.created"}
        ]
        self.assertEqual(
            [(event.type, event.data["status"]) for event in hung_events],
            [("order.completed", "error")],
        )

    def test_orders_are_marked_when_no_worker_is_left(self):
        adapter = SleepingAdapter(
            [make_order("hung"), make_order("waiting-for-worker")],
            seconds=0,
            hang={"hung"},
        )
        self.adapters["no-workers"] = adapter
        with mock.patch.object(coordinator_module, "MAX_ABANDONED_ORDER_THREADS", 0):
            coordinator = self.make_coordinator(workers=1, timeout=0.2)
            run_id = self.submit(coordinator, "no-workers")
            completed = coordinator.wait_for(run_id, {"completed"}, timeout=10)

        self.assertEqual(completed["status"], "completed")
        self.assertIn(
            "Превышено время", completed["orders"]["hung"]["processing_errors"][0]
        )
        starved = completed["orders"]["waiting-for-worker"]
        self.assertEqual(starved["status"], "error")
        self.assertIn("Заказ не запущен", starved["processing_errors"][0])


class OrderPoolTests(unittest.TestCase):
    def test_abandoned_worker_is_replaced(self):
        release = threading.Event()
        ran = []
        pool = _OrderPool(1, name="test-pool")
        try:
            pool.submit("stuck", lambda: release.wait(timeout=5))
            pool.submit("next", lambda: ran.append("next"))
            kind, key, _started = pool.events.get(timeout=2)
            self.assertEqual((kind, key), ("started", "stuck"))
            self.assertTrue(pool.abandon("stuck"))
            self.assertEqual(pool.events.get(timeout=2)[:2], ("started", "next"))
            self.assertEqual(pool.events.get(timeout=2), ("done", "next", None))
            self.assertEqual(ran, ["next"])
        finally:
            release.set()
            pool.shutdown()


class OrderWorkerCountTests(unittest.TestCase):
    def count(self, value, cpus=4):
        environment = {} if value is None else {"IMAGE_MAGIC_ORDER_WORKERS": value}
        with mock.patch.dict(os.environ, environment, clear=False), \
                mock.patch.object(coordinator_module.os, "cpu_count", return_value=cpus):
            if value is None:
                os.environ.pop("IMAGE_MAGIC_ORDER_WORKERS", None)
            return _order_worker_count()

    def test_default_is_cpu_count(self):
        self.assertEqual(self.count(None, cpus=4), 4)
        self.assertEqual(self.count("", cpus=6), 6)

    def test_configured_value_may_exceed_cpu_count_up_to_bound(self):
        self.assertEqual(self.count("16", cpus=4), 16)
        self.assertEqual(self.count("500", cpus=4), coordinator_module.MAX_ORDER_WORKERS)
        self.assertEqual(self.count("0", cpus=4), 1)
        self.assertEqual(self.count("many", cpus=4), 4)


class CheapReadTests(unittest.TestCase):
    def setUp(self):
        self.repository = InMemoryRunRepository()
        self.release = threading.Event()
        self.started = threading.Event()
        release, started = self.release, self.started

        class Holding(FakeAdapter):
            def process_order(self, order):
                started.set()
                release.wait(timeout=5)
                return super().process_order(order)

        self.adapter = Holding([make_order("one"), make_order("two")])
        self.coordinator = RunCoordinator(
            self.repository, adapter_factory=lambda options: self.adapter
        )

    def tearDown(self):
        self.release.set()
        self.coordinator.shutdown()

    def test_active_run_reads_do_not_touch_the_repository_aggregate(self):
        run_id = self.coordinator.submit(
            ProcessingOptions(input_path="hold", direction="digital")
        )["id"]
        self.assertTrue(self.started.wait(timeout=2))
        with mock.patch.object(
            self.repository, "get_run", side_effect=AssertionError("full load")
        ):
            self.assertEqual(self.coordinator.active_run_id(), run_id)
            self.assertEqual(self.coordinator._active_run_id, run_id)
            summary = self.coordinator.get_active_run_summary()
            self.assertEqual(summary["status"], "running")
            self.assertEqual(summary["orders"], {})
            self.assertEqual(self.coordinator.get_run_summary(run_id)["id"], run_id)
            self.assertEqual(
                set(self.coordinator.get_active_run()["orders"]), {"one", "two"}
            )
            self.assertTrue(self.coordinator.events(run_id))
            page = self.coordinator.list_orders_page(
                run_id, page=1, page_size=10, status="all", search=""
            )
            self.assertEqual(page["total"], 2)
        self.release.set()
        self.coordinator.wait_for(run_id, {"completed"}, timeout=2)
        self.assertIsNone(self.coordinator.active_run_id())
        self.assertIsNone(self.coordinator.get_active_run_summary())

    def test_events_limit_and_missing_run(self):
        self.release.set()
        run_id = self.coordinator.submit(
            ProcessingOptions(input_path="hold", direction="digital")
        )["id"]
        self.coordinator.wait_for(run_id, {"completed"}, timeout=2)
        with mock.patch.object(
            self.repository, "get_run", side_effect=AssertionError("full load")
        ):
            every = self.coordinator.events(run_id)
            limited = self.coordinator.events(run_id, after_id=every[0].id, limit=2)
        self.assertEqual([event.id for event in limited], [every[1].id, every[2].id])
        self.assertEqual(
            [event.id for event in self.repository.list_events(run_id, 0, limit=3)],
            [event.id for event in every[:3]],
        )
        with self.assertRaises(RunNotFoundError):
            self.coordinator.events("missing-run")


class DtoTests(unittest.TestCase):
    def test_order_and_file_dto_are_json_safe(self):
        dto = order_check_to_dto(make_order("123", warning=True))
        encoded = json.dumps(dto)
        self.assertIn("/orders/123-face.jpg", encoded)
        self.assertEqual(dto["files"][0]["resample_crop_mm"], [0.0, 0.0])
        self.assertEqual(dto["status"], "warning")


if __name__ == "__main__":
    unittest.main()
