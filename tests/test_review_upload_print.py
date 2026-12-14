"""Connect the print workflow to Sborka review delivery without a network call."""

import json
from pathlib import Path

from sqlalchemy import select

from server.models import OrderAction, ReviewPdfUpload
from services.review_upload_queue import claim_review_upload, print_path_has_review_hold
from tests.test_callas_fix_api import CallasFixApiTests, RealPdfAdapter


class FontFindingAdapter(RealPdfAdapter):
    def process_order(self, order):
        order.prepress = {"fonts": {"status": "ok", "count": 1, "not_embedded": 0}}
        return super().process_order(order)


class AutomaticCmykAdapter(RealPdfAdapter):
    def process_order(self, order):
        order.color_conversion = {"status": "converted", "reason": "rgb"}
        return super().process_order(order)


class ReviewUploadPrintTests(CallasFixApiTests):
    adapter_class = FontFindingAdapter

    def setUp(self):
        super().setUp()
        self.workflow = self.client.app.state.order_workflow
        self.workflow.review_upload_enabled = True

    def prepare_print(self, run_id, **options):
        response = self.client.post(
            "/api/orders/prepare-print", json={"run_id": run_id, "order_ids": ["1001"], **options}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["items"][0]

    def test_finding_alone_does_not_queue_a_pdf(self):
        run_id = self.make_run()
        item = self.prepare_print(run_id)
        self.assertEqual(item["status"], "prepared", item)
        with self.workflow.session_factory() as session:
            self.assertIsNone(session.scalar(select(ReviewPdfUpload)))

    def test_accepted_font_fix_queues_final_name_and_input_finding_once(self):
        run_id = self.make_run()
        started = self.client.post(self.url(run_id), json={"plan": "fonts_to_outlines"})
        self.assertEqual(started.status_code, 202, started.text)
        accepted = self.client.post(self.url(run_id, "/decision"), json={"decision": "accept"})
        self.assertEqual(accepted.status_code, 200, accepted.text)
        print_dir = self.root / "PDF" / "Print"
        print_dir.mkdir(exist_ok=True)
        (print_dir / "sample.pdf").write_bytes(b"already exists")

        result = self.prepare_print(run_id, conflict_strategy="rename")
        self.assertEqual(result["status"], "prepared", result)
        self.assertEqual(self.prepare_print(run_id)["idempotent"], True)
        with self.workflow.session_factory() as session:
            upload, = session.scalars(select(ReviewPdfUpload)).all()
            self.assertEqual(upload.remote_name, Path(result["print_pdf"]).name)
            self.assertEqual(upload.remote_name, "sample (1).pdf")
            self.assertEqual(upload.source_path, result["print_pdf"])
            self.assertEqual(json.loads(upload.change_codes_json), [501])
            self.assertEqual(json.loads(upload.issue_codes_json), ["prepress:fonts"])
            self.assertIsNotNone(upload.pdf_revision_id)
            self.assertTrue(print_path_has_review_hold(session, Path(upload.source_path)))
            self.assertEqual(session.get(OrderAction, upload.order_action_id).status, "prepared")

    def test_automatic_color_conversion_without_operator_fix_skips_upload(self):
        self.adapter_class = AutomaticCmykAdapter
        run_id = self.make_run()
        result = self.prepare_print(run_id)
        self.assertEqual(result["status"], "prepared", result)
        with self.workflow.session_factory() as session:
            self.assertIsNone(session.scalar(select(ReviewPdfUpload)))

    def test_failed_print_leaves_no_claimable_upload_and_releases_hold(self):
        run_id = self.make_run()
        self.client.post(self.url(run_id), json={"plan": "size_correction"})
        accepted = self.client.post(self.url(run_id, "/decision"), json={"decision": "accept"})
        self.assertEqual(accepted.status_code, 200, accepted.text)

        def fail_send(_order, _comment):
            raise RuntimeError("Sborka unavailable")

        self.workflow.prepress_sender = fail_send
        result = self.prepare_print(run_id)
        self.assertEqual(result["status"], "error", result)
        with self.workflow.session_factory() as session:
            self.assertIsNone(claim_review_upload(session, capture=True))
            self.assertFalse(print_path_has_review_hold(session, self.root / "PDF" / "Print" / "sample.pdf"))

    def test_rejected_fix_with_automatic_conversion_skips_upload(self):
        self.adapter_class = AutomaticCmykAdapter
        run_id = self.make_run()
        started = self.client.post(self.url(run_id), json={"plan": "size_correction"})
        self.assertEqual(started.status_code, 202, started.text)
        rejected = self.client.post(self.url(run_id, "/decision"), json={"decision": "reject"})
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(self.prepare_print(run_id)["status"], "prepared")
        with self.workflow.session_factory() as session:
            self.assertIsNone(session.scalar(select(ReviewPdfUpload)))


def test_manual_source_fix_excludes_auto_bleed_and_replaced_pdf():
    from services.review_upload_policy import has_manual_fix

    fix = {"status": "accepted", "auto": True}
    order = {"files": [{"callas_source_fix": fix}]}
    assert not has_manual_fix(order)
    fix.pop("auto")
    assert has_manual_fix(order)
    order["current_pdf_manual_fix"] = False
    assert not has_manual_fix(order)


def test_size_fix_requires_confirmation_and_applied_action():
    from services.review_upload_policy import has_manual_fix

    file = {"processing_actions": [{"kind": "size_correction"}]}
    order = {"files": [file]}
    assert not has_manual_fix(order)
    file["resample_confirmed"] = True
    assert has_manual_fix(order)
    file["processing_actions"] = []
    assert not has_manual_fix(order)
