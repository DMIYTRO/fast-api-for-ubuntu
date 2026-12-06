from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
from threading import Event, Lock
import unittest

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from server.database import Database
from server.models import CheckRun, OrderAction, OrderResult
from services.file_lifecycle import FileLifecycle, FileTransition
from services.order_workflow import OrderActionCommand, OrderWorkflowService


class BlockingLifecycle:
    entered = Event()
    release = Event()
    calls: list[str] = []
    kwargs: list[dict] = []
    calls_guard = Lock()

    def __init__(self, _input_dir: Path) -> None:
        pass

    @classmethod
    def reset(cls) -> None:
        cls.entered.clear()
        cls.release.clear()
        cls.calls = []
        cls.kwargs = []

    @classmethod
    def _transition(cls, action: str) -> FileTransition:
        with cls.calls_guard:
            cls.calls.append(action)
        cls.entered.set()
        if not cls.release.wait(timeout=2):
            raise AssertionError("test did not release lifecycle")
        return FileTransition(
            {"/input/source.jpg": f"/input/{action}/source.jpg"},
            f"/input/{action}/order.pdf",
            [f"/input/{action}/preview.png"],
        )

    def accept_for_print(self, _order, **kwargs):
        kwargs.pop("conflict_strategy", None)
        with self.calls_guard:
            type(self).kwargs.append(kwargs)
        return self._transition("print")

    def return_for_rework(self, _order):
        return self._transition("reject")

    def rollback(self, _transition):
        raise AssertionError("rollback should not be needed")


class BrokenLifecycle:
    def __init__(self, _input_dir: Path) -> None:
        raise OSError("cannot initialize lifecycle")


class RollbackLifecycle(BlockingLifecycle):
    def rollback(self, _transition):
        return None


class FakeCoordinator:
    def __init__(self, order):
        self.order = order
        self.transitions = []

    def apply_file_transition(self, _run_id, _order_id, **values):
        self.transitions.append(values["status"])
        self.order["status"] = values["status"]
        if values.get("print_change_codes") is not None:
            self.order["print_change_codes"] = values["print_change_codes"]

    def restore_order_snapshot(self, _run_id, _order_id, previous):
        self.order.clear()
        self.order.update(previous)


class OrderWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Database(
            f"sqlite:///{Path(self.temporary_directory.name) / 'state.sqlite3'}"
        )
        self.database.create_schema()
        with self.database.session_factory() as session, session.begin():
            session.add(
                CheckRun(
                    id="run-1",
                    input_path=self.temporary_directory.name,
                    direction="digital",
                    status="completed",
                )
            )
            session.add(
                OrderResult(
                    id=1,
                    run_id="run-1",
                    order_id="1001",
                    status="passed",
                    passed=True,
                )
            )
        self.order = {
            "order_id": "1001",
            "status": "passed",
            "passed": True,
            "files": [{"path": "/input/source.jpg"}],
            "pdf_path": "/input/order.pdf",
            "preview_paths": ["/input/preview.png"],
        }
        self.run = {
            "id": "run-1",
            "options": {"input_path": self.temporary_directory.name},
        }
        self.coordinator = FakeCoordinator(self.order)
        self.service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda _order_id, _run_id: (self.run, self.order),
            lifecycle_factory=BlockingLifecycle,
        )
        self.command = OrderActionCommand(("1001",), run_id="run-1")
        BlockingLifecycle.reset()

    def tearDown(self):
        BlockingLifecycle.release.set()
        self.database.dispose()
        self.temporary_directory.cleanup()

    def _start_prepare(self, action: str):
        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(self.service.prepare, self.command, action)
        self.assertTrue(BlockingLifecycle.entered.wait(timeout=2))
        return executor, future

    def test_repeated_action_is_idempotent_while_first_move_is_pending(self):
        executor, first = self._start_prepare("print")
        try:
            repeated = self.service.prepare(self.command, "print")
            self.assertEqual(
                repeated["items"],
                [
                    {
                        "order_id": "1001",
                        "status": "pending",
                        "idempotent": True,
                        "message": "Это действие над заказом уже выполняется.",
                    }
                ],
            )
            self.assertEqual(BlockingLifecycle.calls, ["print"])
        finally:
            BlockingLifecycle.release.set()
            self.assertEqual(first.result(timeout=2)["items"][0]["status"], "prepared")
            executor.shutdown()

    def test_submit_returns_before_background_file_processing_finishes(self):
        result = self.service.submit(self.command, "reject")

        self.assertEqual(result["items"][0]["status"], "pending")
        self.assertTrue(BlockingLifecycle.entered.wait(timeout=2))
        self.assertEqual(BlockingLifecycle.calls, ["reject"])

        BlockingLifecycle.release.set()
        self.service.shutdown()
        self.assertEqual(self.coordinator.transitions, ["returned_for_rework"])

    def test_conflicting_action_does_not_start_a_second_move(self):
        executor, first = self._start_prepare("print")
        try:
            conflicting = self.service.prepare(self.command, "reject")
            self.assertEqual(conflicting["items"][0]["status"], "conflict")
            self.assertIn("другое действие", conflicting["items"][0]["message"])
            self.assertEqual(BlockingLifecycle.calls, ["print"])
        finally:
            BlockingLifecycle.release.set()
            first.result(timeout=2)
            executor.shutdown()
        self.assertEqual(self.coordinator.transitions, ["accepted_for_print"])

    def test_conflict_is_visible_across_two_service_instances(self):
        executor, first = self._start_prepare("print")
        second_service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda _order_id, _run_id: (self.run, self.order),
            lifecycle_factory=BlockingLifecycle,
        )
        try:
            conflicting = second_service.prepare(self.command, "reject")
            self.assertEqual(conflicting["items"][0]["status"], "conflict")
            self.assertEqual(BlockingLifecycle.calls, ["print"])
        finally:
            BlockingLifecycle.release.set()
            first.result(timeout=2)
            executor.shutdown()

    def test_completed_print_can_be_followed_by_rework(self):
        BlockingLifecycle.release.set()
        printed = self.service.prepare(self.command, "print")
        returned = self.service.prepare(self.command, "reject")

        self.assertEqual(printed["items"][0]["status"], "prepared")
        self.assertEqual(returned["items"][0]["status"], "prepared")
        self.assertEqual(BlockingLifecycle.calls, ["print", "reject"])
        self.assertEqual(
            self.coordinator.transitions,
            ["accepted_for_print", "returned_for_rework"],
        )

    def test_print_is_rejected_after_rework_without_moving_files(self):
        BlockingLifecycle.release.set()
        self.service.prepare(self.command, "print")
        self.service.prepare(self.command, "reject")
        BlockingLifecycle.release.set()

        repeated = self.service.prepare(self.command, "print")

        self.assertEqual(repeated["items"][0]["status"], "rejected")
        self.assertIn("недопустимый переход", repeated["items"][0]["message"])
        self.assertEqual(BlockingLifecycle.calls, ["print", "reject"])

    def _make_red_order_with_final_pdf(self):
        pdf = Path(self.temporary_directory.name) / "order.pdf"
        pdf.write_bytes(b"%PDF-final")
        self.order.update(
            status="error",
            passed=False,
            pdf_path=str(pdf),
            pdf_kind="production",
            current_pdf_revision=1,
            errors=["превью не создано"],
            pitstop={"execution_status": "completed", "verdict": "passed", "checked_revision": 1},
        )
        return pdf

    def _confirmed(self):
        return OrderActionCommand(("1001",), run_id="run-1", confirm_failed_processing=True)

    def test_yellow_order_is_printable_even_with_pitstop_error_verdict(self):
        BlockingLifecycle.release.set()
        self.order.update(
            status="warning",
            current_pdf_revision=1,
            pitstop={"execution_status": "completed", "verdict": "error", "checked_revision": 1},
        )

        result = self.service.prepare(self.command, "print")

        self.assertEqual(result["items"][0]["status"], "prepared")
        self.assertEqual(self.coordinator.transitions, ["accepted_for_print"])

    def test_yellow_order_with_unfinished_pitstop_stays_blocked(self):
        self.order.update(
            status="warning",
            current_pdf_revision=1,
            pitstop={"execution_status": "failed", "verdict": "error", "checked_revision": 1},
        )

        result = self.service.prepare(self.command, "print")

        self.assertEqual(result["items"][0]["status"], "rejected")
        self.assertEqual(BlockingLifecycle.calls, [])

    def test_red_order_needs_explicit_confirmation_even_with_final_pdf(self):
        self._make_red_order_with_final_pdf()

        rejected = self.service.prepare(self.command, "print")["items"][0]

        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["code"], "forced_print_confirmation")
        self.assertIn("Заказ с ошибками", rejected["message"])
        self.assertEqual(BlockingLifecycle.calls, [])
        self.assertEqual(self.coordinator.transitions, [])

    def test_confirmed_red_order_with_final_pdf_is_sent_and_recorded(self):
        self._make_red_order_with_final_pdf()
        BlockingLifecycle.release.set()
        events = []

        class Repository:
            def append_event(self, run_id, kind, data):
                events.append((run_id, kind, data))

        self.coordinator.repository = Repository()

        confirmed = self.service.prepare(self._confirmed(), "print")["items"][0]

        self.assertEqual(confirmed["status"], "prepared")
        self.assertEqual(BlockingLifecycle.calls, ["print"])
        self.assertEqual(BlockingLifecycle.kwargs, [{"allow_failed": True}])
        self.assertEqual(self.coordinator.transitions, ["accepted_for_print"])
        self.assertEqual(len(events), 1)
        run_id, kind, data = events[0]
        self.assertEqual((run_id, kind), ("run-1", "order.forced_print"))
        self.assertTrue(data["forced"])
        self.assertEqual(data["order_id"], "1001")
        self.assertEqual(data["pdf_revision"], 1)

    def test_confirmation_does_not_unlock_red_order_without_pdf(self):
        self.order.update(status="error", passed=False, pdf_path=None)
        self.order.pop("current_pdf_revision", None)

        rejected = self.service.prepare(self._confirmed(), "print")["items"][0]

        self.assertEqual(rejected["status"], "rejected")
        self.assertIn("Готового итогового PDF нет", rejected["message"])
        self.assertEqual(BlockingLifecycle.calls, [])

    def test_confirmation_does_not_unlock_diagnostic_pdf(self):
        self._make_red_order_with_final_pdf()
        self.order["pdf_kind"] = "diagnostic"

        rejected = self.service.prepare(self._confirmed(), "print")["items"][0]

        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(BlockingLifecycle.calls, [])

    def test_confirmation_does_not_unlock_missing_or_unchecked_pdf(self):
        pdf = self._make_red_order_with_final_pdf()
        for patch in (
            {"pitstop": {"execution_status": "failed", "verdict": "error", "checked_revision": 1}},
            {"pitstop": {"execution_status": "completed", "verdict": "passed", "checked_revision": 1}, "current_pdf_revision": 2},
            {"pitstop": None, "pitstop_skipped_reason": "PitStop не запускался"},
            {"pitstop": None, "pitstop_skipped_reason": None, "current_pdf_revision": None},
        ):
            with self.subTest(patch=patch):
                self._make_red_order_with_final_pdf()
                self.order.update(patch)
                rejected = self.service.prepare(self._confirmed(), "print")["items"][0]
                self.assertEqual(rejected["status"], "rejected", rejected)
        pdf.unlink()
        self._make_red_order_with_final_pdf()
        Path(self.order["pdf_path"]).unlink()
        rejected = self.service.prepare(self._confirmed(), "print")["items"][0]
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(BlockingLifecycle.calls, [])
        self.assertEqual(self.coordinator.transitions, [])

    def test_reject_is_rejected_after_rework_without_moving_files(self):
        self.order["status"] = "returned_for_rework"

        rejected = self.service.prepare(self.command, "reject")

        self.assertEqual(rejected["items"][0]["status"], "rejected")
        self.assertIn("недопустимый переход", rejected["items"][0]["message"])
        self.assertEqual(BlockingLifecycle.calls, [])
        self.assertEqual(self.coordinator.transitions, [])

    def test_rework_sends_individual_options_and_preview_name_stub(self):
        sent: list[tuple[str, str, str, bool, str]] = []
        preview_path = Path(self.temporary_directory.name) / "preview.png"
        preview_path.write_bytes(b"preview")
        self.order["preview_paths"] = [str(preview_path)]
        service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda _order_id, _run_id: (self.run, self.order),
            lifecycle_factory=BlockingLifecycle,
            rework_sender=lambda order_id, comment, preview, design, cost: (
                sent.append((order_id, comment, preview, design, cost))
                or {"http_status": 200, "preview_priem": preview}
            ),
        )
        BlockingLifecycle.release.set()

        result = service.prepare(
            OrderActionCommand(
                ("1001",), run_id="run-1", comment="Неверный размер.", design=False
            ),
            "reject",
        )

        self.assertEqual(result["items"][0]["status"], "prepared")
        self.assertEqual(
            sent, [("1001", "Неверный размер.", "preview.png", False, "0")]
        )

    def test_rework_uses_preview_from_processed_preview_folder(self):
        sent: list[str] = []
        self.order["preview_paths"] = []
        preview_dir = Path(self.temporary_directory.name) / "Previews" / "Processed"
        preview_dir.mkdir(parents=True)
        preview_name = "01_KS_(777-1001)_preview.png"
        (preview_dir / preview_name).write_bytes(b"preview")
        service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda _order_id, _run_id: (self.run, self.order),
            lifecycle_factory=BlockingLifecycle,
            rework_sender=lambda _order, _comment, preview, _design, _cost: (
                sent.append(preview) or {"http_status": 200}
            ),
        )
        BlockingLifecycle.release.set()

        result = service.prepare(self.command, "reject")

        self.assertEqual(result["items"][0]["status"], "prepared")
        self.assertEqual(sent, [preview_name])

    def test_rework_continues_without_a_preview(self):
        sent: list[str] = []
        self.order["preview_paths"] = []
        service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda _order_id, _run_id: (self.run, self.order),
            lifecycle_factory=BlockingLifecycle,
            rework_sender=lambda _order, _comment, preview, _design, _cost: (
                sent.append(preview) or {"http_status": 200}
            ),
        )
        BlockingLifecycle.release.set()

        result = service.prepare(self.command, "reject")

        self.assertEqual(result["items"][0]["status"], "prepared")
        self.assertEqual(sent, [""])

    def test_uploaded_previews_are_removed_only_by_the_cleanup_step(self):
        preview = Path(self.temporary_directory.name) / "uploaded_preview.png"
        preview.write_bytes(b"preview")

        OrderWorkflowService._remove_uploaded_previews([preview])

        self.assertFalse(preview.exists())

    def test_lifecycle_initialization_failure_marks_action_failed_and_retries(self):
        broken_service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda _order_id, _run_id: (self.run, self.order),
            lifecycle_factory=BrokenLifecycle,
        )

        failed = broken_service.prepare(self.command, "print")

        self.assertEqual(failed["items"][0]["status"], "error")
        with self.database.session_factory() as session:
            action = session.scalar(select(OrderAction))
            self.assertEqual(action.status, "failed")

        BlockingLifecycle.release.set()
        retried = self.service.prepare(self.command, "print")

        self.assertEqual(retried["items"][0]["status"], "prepared")
        self.assertEqual(BlockingLifecycle.calls, ["print"])

    def test_print_conflict_exposes_destination_and_suggested_name(self):
        source = Path(self.temporary_directory.name) / "source.jpg"
        pdf = Path(self.temporary_directory.name) / "PDF" / "source.pdf"
        preview = Path(self.temporary_directory.name) / "Previews" / "source.png"
        conflicted_path = Path(self.temporary_directory.name) / "Processed" / "source.jpg"
        source.write_bytes(b"source")
        pdf.parent.mkdir(parents=True)
        preview.parent.mkdir(parents=True)
        conflicted_path.parent.mkdir(parents=True)
        pdf.write_bytes(b"pdf")
        preview.write_bytes(b"preview")
        conflicted_path.write_bytes(b"existing")
        self.order["files"][0]["path"] = str(source)
        self.order["pdf_path"] = str(pdf)
        self.order["preview_paths"] = [str(preview)]

        service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda _order_id, _run_id: (self.run, self.order),
            lifecycle_factory=FileLifecycle,
        )

        result = service.prepare(
            OrderActionCommand(("1001",), run_id="run-1", conflict_strategy="fail"),
            "print",
        )

        self.assertEqual(result["items"][0]["status"], "conflict")
        self.assertEqual(
            result["items"][0]["conflict"]["destination_path"],
            str(conflicted_path.resolve()),
        )
        self.assertIn("(новый)", result["items"][0]["conflict"]["suggested_name"])

    def test_print_replaces_existing_files_by_default(self):
        source = Path(self.temporary_directory.name) / "source.jpg"
        pdf = Path(self.temporary_directory.name) / "PDF" / "source.pdf"
        preview = Path(self.temporary_directory.name) / "Previews" / "source.png"
        old = Path(self.temporary_directory.name) / "Processed" / "source.jpg"
        source.write_bytes(b"new")
        pdf.parent.mkdir(parents=True)
        preview.parent.mkdir(parents=True)
        old.parent.mkdir(parents=True)
        pdf.write_bytes(b"pdf")
        preview.write_bytes(b"preview")
        old.write_bytes(b"old")
        self.order["files"][0]["path"] = str(source)
        self.order["pdf_path"] = str(pdf)
        self.order["preview_paths"] = [str(preview)]
        service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda _order_id, _run_id: (self.run, self.order),
            lifecycle_factory=FileLifecycle,
        )

        result = service.prepare(self.command, "print")

        self.assertNotEqual(result["items"][0]["status"], "conflict")
        self.assertEqual(old.read_bytes(), b"new")

    def test_print_sends_order_to_prepress_and_stores_response(self):
        BlockingLifecycle.release.set()
        calls = []
        service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda _order_id, _run_id: (self.run, self.order),
            lifecycle_factory=BlockingLifecycle,
            prepress_sender=lambda order_id, comment: (
                calls.append((order_id, comment))
                or {"http_status": 200, "response": {"ok": True}}
            ),
        )

        result = service.prepare(
            OrderActionCommand(("1001",), run_id="run-1", comment="Проверено"),
            "print",
        )

        self.assertEqual(calls, [("1001", "Проверено")])
        self.assertEqual(result["items"][0]["prepress"]["http_status"], 200)
        with self.database.session_factory() as session:
            action = session.scalar(select(OrderAction))
            self.assertIn('"ok": true', action.cms_response_json)

    def test_unique_composite_request_still_sends_bare_order_id(self):
        BlockingLifecycle.release.set()
        self.order.update(aggregate_id="42:1001", customer_id="42")
        with self.database.session_factory() as session, session.begin():
            session.get(OrderResult, 1).customer_id = "42"
        calls = []
        service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda _order_ref, _run_id: (self.run, self.order),
            lifecycle_factory=BlockingLifecycle,
            prepress_sender=lambda order_id, comment: (
                calls.append((order_id, comment)) or {"http_status": 200}
            ),
        )

        result = service.prepare(
            OrderActionCommand(("42:1001",), run_id="run-1"), "print"
        )

        self.assertEqual(calls, [("1001", None)])
        self.assertEqual(result["items"][0]["order_id"], "1001")
        self.assertEqual(result["items"][0]["aggregate_id"], "42:1001")
        self.assertEqual(result["items"][0]["status"], "prepared")

    def test_multiple_prints_use_one_prepress_request_without_comment(self):
        BlockingLifecycle.release.set()
        self.order["order_id"] = "1001"
        second_order = dict(self.order, order_id="1002")
        with self.database.session_factory() as session, session.begin():
            session.add(
                OrderResult(
                    id=2,
                    run_id="run-1",
                    order_id="1002",
                    status="passed",
                    passed=True,
                )
            )
        calls = []
        original_finder = lambda order_id, _run_id: (
            self.run,
            second_order if order_id == "1002" else self.order,
        )
        service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            original_finder,
            lifecycle_factory=BlockingLifecycle,
            prepress_sender=lambda order_ids, comment: (
                calls.append((order_ids, comment))
                or {"http_status": 200, "response": {"ok": True}}
            ),
        )

        result = service.prepare(
            OrderActionCommand(("1001", "1002"), run_id="run-1", comment="не использовать"),
            "print",
        )

        self.assertEqual(calls, [(["1001", "1002"], None)])
        self.assertEqual([item["status"] for item in result["items"]], ["prepared", "prepared"])

    def test_layered_tiff_with_production_pdf_stays_in_batch_print(self):
        # Один TIFF со слоями раньше отключал пакетную отправку для всего запроса
        # (200 заказов — 200 запросов в Sborka по одному). С готовым итоговым PDF
        # такой заказ печатается как обычный и идёт в общий пакет.
        BlockingLifecycle.release.set()
        pdf = Path(self.temporary_directory.name) / "layered.pdf"
        pdf.write_bytes(b"%PDF-1.4\n")
        layered = dict(
            self.order,
            order_id="1002",
            files=[{"path": "/input/poster-face.tif", "has_unflattened_layers": True}],
            pdf_path=str(pdf),
            pdf_kind="production",
        )
        orders = {"1001": dict(self.order, order_id="1001"), "1002": layered}
        with self.database.session_factory() as session, session.begin():
            session.add(
                OrderResult(id=2, run_id="run-1", order_id="1002", status="passed", passed=True)
            )
        calls = []
        service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda order_id, _run_id: (self.run, orders[order_id]),
            lifecycle_factory=BlockingLifecycle,
            prepress_sender=lambda order_ids, comment: (
                calls.append((order_ids, comment))
                or {"http_status": 200, "response": {"ok": True}}
            ),
        )

        result = service.prepare(
            OrderActionCommand(("1001", "1002"), run_id="run-1"), "print"
        )

        self.assertEqual(calls, [(["1001", "1002"], None)])
        self.assertEqual([item["status"] for item in result["items"]], ["prepared", "prepared"])

    def test_layered_tiff_without_production_pdf_is_left_out_of_batch(self):
        # Без готового PDF печать соберёт PDF из слоёв и может не собрать: такой заказ
        # уходит в Sborka отдельно, после сборки, а остальные — пакетом.
        command = OrderActionCommand(("1001", "1002"), run_id="run-1")
        layered = dict(
            self.order,
            files=[{"path": "/input/poster-face.tif", "has_unflattened_layers": True}],
            pdf_path="/input/missing.pdf",
        )
        self.assertFalse(
            OrderWorkflowService._batch_print_eligible(layered, command, run_id="run-1")
        )
        self.assertTrue(
            OrderWorkflowService._batch_print_eligible(dict(self.order), command, run_id="run-1")
        )

    def test_batch_print_does_not_send_orders_rejected_locally(self):
        BlockingLifecycle.release.set()
        self.order["order_id"] = "1001"
        orders = {
            "1001": self.order,
            "1002": dict(self.order, order_id="1002"),
            "1003": dict(self.order, order_id="1003", status="error"),
        }
        with self.database.session_factory() as session, session.begin():
            for index, order_id in ((2, "1002"), (3, "1003")):
                session.add(
                    OrderResult(
                        id=index,
                        run_id="run-1",
                        order_id=order_id,
                        status=orders[order_id]["status"],
                        passed=index == 2,
                    )
                )
        calls = []
        service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda order_id, _run_id: (self.run, orders[order_id]),
            lifecycle_factory=BlockingLifecycle,
            prepress_sender=lambda order_ids, comment: (
                calls.append((order_ids, comment))
                or {"http_status": 200, "response": {"ok": True}}
            ),
        )

        result = service.prepare(
            OrderActionCommand(("1001", "1002", "1003"), run_id="run-1"),
            "print",
        )

        self.assertEqual(calls, [(["1001", "1002"], None)])
        self.assertEqual(
            [item["status"] for item in result["items"]],
            ["prepared", "prepared", "rejected"],
        )

    def test_composite_print_for_customer_collision_never_calls_legacy_sender(self):
        calls = []
        first = dict(
            self.order,
            order_id="1001",
            aggregate_id="10:1001",
            customer_id="10",
        )
        second = dict(
            self.order,
            order_id="1001",
            aggregate_id="20:1001",
            customer_id="20",
        )
        self.run["orders"] = {"1001": first, "20:1001": second}
        with self.database.session_factory() as session, session.begin():
            session.query(OrderResult).delete()
            session.add_all(
                [
                    OrderResult(id=1, run_id="run-1", order_id="1001", customer_id="10", status="passed", passed=True),
                    OrderResult(id=2, run_id="run-1", order_id="1001", customer_id="20", status="passed", passed=True),
                ]
            )

        def forbidden_lifecycle(_path):
            raise AssertionError("ambiguous external action must not transition files")

        service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda order_ref, _run_id: (
                self.run,
                {"10:1001": first, "20:1001": second}[order_ref],
            ),
            lifecycle_factory=forbidden_lifecycle,
            prepress_sender=lambda *args: calls.append(args),
        )
        result = service.prepare(
            OrderActionCommand(("20:1001",), run_id="run-1"), "print"
        )

        self.assertEqual(calls, [])
        self.assertEqual(result["items"][0]["status"], "rejected")
        self.assertEqual(result["items"][0]["code"], "ambiguous_external_order_id")
        self.assertEqual(result["items"][0]["aggregate_id"], "20:1001")
        with self.database.session_factory() as session:
            self.assertEqual(session.scalars(select(OrderAction)).all(), [])

    def test_composite_reject_for_customer_collision_never_calls_rework_sender(self):
        calls = []
        first = dict(
            self.order,
            order_id="1001",
            aggregate_id="10:1001",
            customer_id="10",
        )
        second = dict(
            self.order,
            order_id="1001",
            aggregate_id="20:1001",
            customer_id="20",
        )
        self.run["orders"] = {"1001": first, "20:1001": second}
        with self.database.session_factory() as session, session.begin():
            session.query(OrderResult).delete()
            session.add_all(
                [
                    OrderResult(id=1, run_id="run-1", order_id="1001", customer_id="10", status="passed", passed=True),
                    OrderResult(id=2, run_id="run-1", order_id="1001", customer_id="20", status="passed", passed=True),
                ]
            )

        def forbidden_lifecycle(_path):
            raise AssertionError("ambiguous external action must not transition files")

        service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda order_ref, _run_id: (
                self.run,
                {"10:1001": first, "20:1001": second}[order_ref],
            ),
            lifecycle_factory=forbidden_lifecycle,
            rework_sender=lambda *args: calls.append(args),
        )
        result = service.prepare(
            OrderActionCommand(("20:1001",), run_id="run-1"), "reject"
        )

        self.assertEqual(calls, [])
        self.assertEqual(result["items"][0]["status"], "rejected")
        self.assertEqual(result["items"][0]["code"], "ambiguous_external_order_id")
        self.assertEqual(result["items"][0]["aggregate_id"], "20:1001")
        with self.database.session_factory() as session:
            self.assertEqual(session.scalars(select(OrderAction)).all(), [])

    def test_prepress_failure_rolls_back_local_print_transition(self):
        BlockingLifecycle.release.set()
        service = OrderWorkflowService(
            self.coordinator,
            self.database.session_factory,
            lambda _order_id, _run_id: (self.run, self.order),
            lifecycle_factory=RollbackLifecycle,
            prepress_sender=lambda _order_id, _comment: (_ for _ in ()).throw(
                RuntimeError("sborka unavailable")
            ),
        )

        result = service.prepare(self.command, "print")

        self.assertEqual(result["items"][0]["status"], "error")
        self.assertEqual(self.order["status"], "passed")
        self.assertNotIn("print_change_codes", self.order)
        with self.database.session_factory() as session:
            action = session.scalar(select(OrderAction))
            self.assertEqual(action.status, "failed")

    def test_database_rejects_two_pending_actions_even_for_different_actions(self):
        with self.database.session_factory() as session:
            session.add(
                OrderAction(order_result_id=1, action="print", status="pending")
            )
            session.commit()
            session.add(
                OrderAction(order_result_id=1, action="reject", status="pending")
            )
            with self.assertRaises(IntegrityError):
                session.commit()
            session.rollback()
            actions = list(session.scalars(select(OrderAction)))
            self.assertEqual([(item.action, item.status) for item in actions], [
                ("print", "pending")
            ])


if __name__ == "__main__":
    unittest.main()
