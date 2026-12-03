import io
import zipfile
import tempfile
import unittest
import os
import time
from pathlib import Path
from unittest.mock import patch

from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

# ``control_panel`` exposes an application instance at import time.  Production
# requires this setting; the suite supplies an isolated hash before importing it.
os.environ.setdefault(
    "IMAGE_MAGIC_PASSWORD_HASH", PasswordHasher().hash("test-only-password")
)

import control_panel
from processing.models import FileCheck, OrderCheck, ParsedFilename
from server.models import FileResult, OrderAction, OrderResult
from server.settings import Settings
from services.batch_adapter import OrderArtifacts


class EmptyAdapter:
    def __init__(self, options):
        self.options = options

    def scan_and_inspect(self):
        return []

    def pending_files(self, _order):
        return []

    def decide(self, _order, _approved):
        return None

    def process_order(self, _order):
        raise AssertionError("empty adapter has no orders")


class OneOrderAdapter(EmptyAdapter):
    def __init__(self, options):
        super().__init__(options)
        self.input_dir = Path(options.input_path)
        self.source = self.input_dir / "sample-face.jpg"
        self.source.write_bytes(b"source-image")
        parsed = ParsedFilename(
            customer_id="42",
            order_id="1001",
            width_mm=90,
            height_mm=50,
            front_colors=4,
            back_colors=0,
            side="face",
        )
        self.order = OrderCheck(
            order_id="1001",
            customer_id="42",
            files=[
                FileCheck(
                    path=self.source,
                    parsed=parsed,
                    actual_width_mm=94,
                    actual_height_mm=54,
                    dpi=300,
                    dpi_x=300,
                    dpi_y=300,
                    actual_format="JPEG",
                    colorspace="CMYK",
                )
            ],
        )

    def scan_and_inspect(self):
        return [self.order]

    def process_order(self, _order):
        pdf = self.input_dir / "PDF" / "sample.pdf"
        preview = self.input_dir / "Previews" / "sample-face.png"
        pdf.parent.mkdir()
        preview.parent.mkdir()
        pdf.write_bytes(b"%PDF-test")
        preview.write_bytes(b"preview-image")
        return OrderArtifacts(pdf_path=pdf, preview_paths=[preview])


class PitStopOrderAdapter(OneOrderAdapter):
    pitstop_enabled = True

    def process_order(self, order):
        artifacts = super().process_order(order)
        report_dir = self.input_dir / "output_report" / "pitstop" / "check-api"
        report_dir.mkdir(parents=True)
        report_json = report_dir / "report.json"
        report_xml = report_dir / "report.xml"
        report_json.write_text('{"result":"ok"}', encoding="utf-8")
        report_xml.write_text("<result>ok</result>", encoding="utf-8")
        artifacts.current_pdf_revision = 1
        artifacts.current_pdf_sha256 = "a" * 64
        artifacts.pitstop = {
            "check_id": "check-api",
            "execution_status": "completed",
            "verdict": "passed",
            "checked_at": "2026-08-02T12:00:00+00:00",
            "checked_revision": 1,
            "profile": {"key": "digital", "name": "Test", "version": "1"},
            "pages": 1,
            "counts": {"errors": 0, "warnings": 0},
            "issues": [],
            "reports": {
                "json_url": str(report_json),
                "xml_url": str(report_xml),
            },
        }
        return artifacts


class DuplexPdfAdapter(OneOrderAdapter):
    def __init__(self, options):
        super().__init__(options)
        item = self.order.files[0]
        self.source = self.input_dir / "sample.pdf"
        self.source.write_bytes(b"source-pdf")
        item.path = self.source
        item.page_count = 2
        item.parsed = ParsedFilename(
            customer_id="42",
            order_id="1001",
            width_mm=90,
            height_mm=50,
            front_colors=4,
            back_colors=4,
            side="",
        )

    def process_order(self, order):
        pdf = self.input_dir / "PDF" / "sample.pdf"
        face = self.input_dir / "Previews" / "sample_face_preview.png"
        back = self.input_dir / "Previews" / "sample_back_preview.png"
        pdf.parent.mkdir(exist_ok=True)
        face.parent.mkdir(exist_ok=True)
        pdf.write_bytes(b"%PDF-test")
        face.write_bytes(b"face-preview")
        back.write_bytes(b"back-preview")
        return OrderArtifacts(pdf_path=pdf, preview_paths=[face, back])


class LayeredTiffAdapter(OneOrderAdapter):
    def __init__(self, options):
        super().__init__(options)
        self.source = self.input_dir / "sample-face.tif"
        self.source.write_bytes(b"original-layered-tiff")
        item = self.order.files[0]
        item.path = self.source
        item.actual_format = "TIFF"
        item.has_unflattened_layers = True


class OutsideTiffAdapter(LayeredTiffAdapter):
    def __init__(self, options):
        super().__init__(options)
        outside = self.input_dir.parent / "outside.tif"
        outside.write_bytes(b"outside")
        self.order.files[0].path = outside


class ControlPanelTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory(
            dir=control_panel.PROJECT_DIR
        )
        self.root = Path(self.temporary_directory.name)
        settings = Settings(
            database_url=f"sqlite:///{self.root / 'state.sqlite3'}",
            password_hash=PasswordHasher().hash("correct horse"),
            login_failure_delay_seconds=0,
            log_dir=self.root / "logs",
            log_heartbeat_seconds=10,
        )
        self.adapter_type = EmptyAdapter
        app = control_panel.create_app(
            settings=settings,
            allowed_roots=(self.root,),
            default_input_dir=self.root,
            adapter_factory=lambda options: self.adapter_type(options),
            initialize_schema=True,
        )
        self.client_context = TestClient(app)
        self.client = self.client_context.__enter__()

    def tearDown(self):
        self.client_context.__exit__(None, None, None)
        self.temporary_directory.cleanup()
        # ``OutsideTiffAdapter`` writes next to the temporary input folder,
        # i.e. into the project directory; do not leave it behind.
        (Path(control_panel.PROJECT_DIR) / "outside.tif").unlink(missing_ok=True)

    def login(self):
        response = self.client.post(
            "/api/auth/login", json={"password": "correct horse"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["authenticated"])

    def test_order_action_feed_is_authenticated_and_persistent(self):
        url = "/api/checks/run-actions/orders/42:1001/actions"
        self.assertEqual(self.client.get(url).status_code, 401)
        self.login()
        repository = self.client.app.state.coordinator.repository
        order = {"aggregate_id": "42:1001", "order_id": "1001", "customer_id": "42", "status": "passed", "files": []}
        repository.create_run({"id": "run-actions", "status": "completed", "options": {}, "orders": {"42:1001": order}})
        repository.append_event("run-actions", "order.completed", {"aggregate_id": "42:1001", "order_id": "1001", "order": order})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["schema_version"], 1)
        self.assertEqual(response.json()["items"][0]["kind"], "order.completed")
        self.assertEqual(self.client.get(url).json(), response.json())
        self.assertEqual(self.client.get(url.replace("42:1001", "99:1001")).status_code, 404)

    def test_spa_is_public_but_api_and_files_require_authentication(self):
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn("PrePress Flow", home.text)

        for path in ("/api/config", "/api/checks", "/api/files/missing/source"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 401, path)
            self.assertEqual(
                response.json()["error"]["code"], "authentication_required"
            )

    def test_login_logout_and_config(self):
        wrong = self.client.post("/api/auth/login", json={"password": "wrong"})
        self.assertEqual(wrong.status_code, 401)
        self.assertNotIn("wrong", wrong.text)

        self.login()
        config = self.client.get("/api/config")
        self.assertEqual(config.status_code, 200)
        self.assertTrue(config.json()["profiles"])
        self.assertTrue(config.json()["return_reasons"])
        self.assertEqual(config.json()["auto_correct_max_mm"], 4.0)
        self.assertEqual(config.json()["correction_confirm_max_mm"], 10.0)

        logout = self.client.post("/api/auth/logout")
        self.assertEqual(logout.status_code, 204)
        self.assertEqual(self.client.get("/api/config").status_code, 401)

    def test_two_page_pdf_serves_individual_face_and_back_previews(self):
        self.login()
        self.adapter_type = DuplexPdfAdapter
        response = self.client.post(
            "/api/checks",
            json={
                "input_path": str(self.root),
                "direction": "digital",
                "create_pdfs": True,
                "generate_previews": True,
                "copy_failures": False,
            },
        )
        self.assertEqual(response.status_code, 202)
        run_id = response.json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)

        order = self.client.get(f"/api/checks/{run_id}/orders").json()["items"][0]
        file = order["files"][0]
        self.assertEqual(len(file["preview_paths"]), 2)
        self.assertEqual(
            self.client.get(f"/api/files/{file['id']}/preview?page=1").content,
            b"face-preview",
        )
        self.assertEqual(
            self.client.get(f"/api/files/{file['id']}/preview?page=2").content,
            b"back-preview",
        )

    def test_source_file_download_is_attachment_named_after_the_client_file(self):
        self.adapter_type = OneOrderAdapter
        self.login()
        response = self.client.post(
            "/api/checks",
            json={"input_path": str(self.root), "direction": "digital",
                  "create_pdfs": True, "generate_previews": True,
                  "copy_failures": False},
        )
        run_id = response.json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)
        file_result = self.client.get(f"/api/checks/{run_id}/orders").json()["items"][0]["files"][0]

        plain = self.client.get(file_result["source_url"])
        self.assertEqual(plain.content, b"source-image")
        self.assertNotIn("attachment", plain.headers.get("content-disposition", ""))

        download = self.client.get(f"{file_result['source_url']}?download=1")
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content, b"source-image")
        self.assertEqual(
            download.headers["content-disposition"], 'attachment; filename="sample-face.jpg"'
        )

        self.client.post("/api/auth/logout")
        self.assertEqual(
            self.client.get(f"{file_result['source_url']}?download=1").status_code, 401
        )

    def test_sources_zip_streams_the_order_files_named_after_the_order(self):
        self.adapter_type = OneOrderAdapter
        self.login()
        response = self.client.post(
            "/api/checks",
            json={"input_path": str(self.root), "direction": "digital",
                  "create_pdfs": True, "generate_previews": True,
                  "copy_failures": False},
        )
        run_id = response.json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)
        order = self.client.get(f"/api/checks/{run_id}/orders").json()["items"][0]

        url = f"/api/checks/{run_id}/orders/{order['aggregate_id']}/sources.zip"
        archive = self.client.get(url)
        self.assertEqual(archive.status_code, 200)
        self.assertEqual(archive.headers["content-type"], "application/zip")
        self.assertIn(
            f"filename*=UTF-8''{order['order_id']}.zip", archive.headers["content-disposition"]
        )
        with zipfile.ZipFile(io.BytesIO(archive.content)) as bundle:
            self.assertEqual(bundle.namelist(), ["sample-face.jpg"])
            self.assertEqual(bundle.read("sample-face.jpg"), b"source-image")

        missing = self.client.get(f"/api/checks/{run_id}/orders/no-such-order/sources.zip")
        self.assertEqual(missing.status_code, 404)

        self.client.post("/api/auth/logout")
        self.assertEqual(self.client.get(url).status_code, 401)

    def test_source_download_name_prefers_client_name_and_keeps_cyrillic(self):
        item = {"name": "26306361 макет (face).pdf", "path": "/x/Processed/other (2).pdf"}
        self.assertEqual(
            control_panel._source_download_name(item, Path("/x/Processed/other (2).pdf")),
            "26306361 макет (face).pdf",
        )
        self.assertEqual(
            control_panel._source_download_name(
                {"name": "../../etc/passwd"}, Path("/x/real.pdf")
            ),
            "passwd",
        )
        self.assertEqual(
            control_panel._source_download_name({}, Path("/x/real.pdf")), "real.pdf"
        )

    def test_thumbnail_and_full_preview_urls_use_stable_file_id_and_external_cache(self):
        self.adapter_type = OneOrderAdapter
        self.login()
        response = self.client.post(
            "/api/checks",
            json={"input_path": str(self.root), "direction": "digital",
                  "create_pdfs": True, "generate_previews": True,
                  "copy_failures": False},
        )
        run_id = response.json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)
        file_result = self.client.get(f"/api/checks/{run_id}/orders").json()["items"][0]["files"][0]
        self.assertTrue(file_result["thumbnail_url"].endswith("?size=thumbnail"))
        self.assertTrue(file_result["full_preview_url"].endswith("?size=full"))
        self.assertTrue(file_result["id"].isdigit())
        with patch.dict(os.environ, {
            "IMAGE_MAGIC_INPUT_DIR": str(self.root),
            "IMAGE_MAGIC_PREVIEW_CACHE_DIR": str(self.root / ".preview-cache"),
        }), patch("core.preview_cache._is_external_mount", return_value=True):
            from core.preview_cache import full_preview_cache_path
            rendition = full_preview_cache_path(self.root / "Previews" / "sample-face.png")
            rendition.parent.mkdir(parents=True, exist_ok=True)
            rendition.write_bytes(b"full-resolution-preview")
            self.assertEqual(
                self.client.get(file_result["thumbnail_url"]).content, b"preview-image"
            )
            full_response = self.client.get(file_result["full_preview_url"])
            self.assertEqual(full_response.content, b"full-resolution-preview")
            self.assertIn("no-cache", full_response.headers["cache-control"])
            self.assertIn("etag", full_response.headers)
            self.assertEqual(
                self.client.get(f"/api/files/{file_result['id']}/preview?size=large").content,
                b"full-resolution-preview",
            )
            self.assertEqual(
                self.client.get(f"/api/files/{file_result['id']}/preview?size=small").content,
                b"preview-image",
            )

    def test_run_kits_endpoint_uses_the_kit_resolver(self):
        from services.order_kits import KitResolver

        self.adapter_type = OneOrderAdapter
        self.login()
        run_id = self.client.post(
            "/api/checks",
            json={"input_path": str(self.root), "direction": "digital", "copy_failures": False},
        ).json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)
        self.assertEqual(self.client.get(f"/api/checks/{run_id}/kits").json(), {"kits": {}})

        requested = []
        self.client.app.state.order_workflow.kit_resolver = KitResolver(
            lambda ids: requested.append(list(ids)) or [{"id": ids[0], "sets_array": [{"id": "999"}]}]
        )
        kits = self.client.get(f"/api/checks/{run_id}/kits").json()["kits"]

        self.assertEqual(len(requested), 1)
        (order_id, kit), = kits.items()
        self.assertEqual(kit["main_id"], order_id)
        self.assertEqual(kit["size"], 2)
        self.assertEqual(self.client.get("/api/checks/missing/kits").status_code, 404)

    def test_dashboard_can_fetch_lightweight_run_summary_and_paginated_orders(self):
        self.adapter_type = OneOrderAdapter
        self.login()
        response = self.client.post(
            "/api/checks",
            json={
                "input_path": str(self.root), "direction": "digital",
                "create_pdfs": True, "generate_previews": True,
                "copy_failures": False,
            },
        )
        run_id = response.json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)

        summary = self.client.get(
            f"/api/checks/{run_id}?include_orders=false"
        ).json()
        self.assertEqual(summary["orders"], {})

        page = self.client.get(
            f"/api/checks/{run_id}/orders?page=1&page_size=10&status=all&active_only=true"
        ).json()
        self.assertEqual(page["page"], 1)
        self.assertEqual(page["page_size"], 10)
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["items"][0]["order_id"], "1001")
        self.assertEqual(page["counts"]["all"], 1)
        invalid = self.client.get(
            f"/api/checks/{run_id}/orders?page_size=20"
        )
        self.assertEqual(invalid.status_code, 422)

    def test_http_journal_does_not_store_passwords(self):
        secret = "do-not-write-this-password"
        response = self.client.post(
            "/api/auth/login", json={"password": secret}
        )
        self.assertEqual(response.status_code, 401)

        log_path = self.client.app.state.log_path
        journal = log_path.read_text(encoding="utf-8")
        self.assertIn("path=/api/auth/login", journal)
        self.assertIn("status=401", journal)
        self.assertNotIn(secret, journal)
        self.assertTrue((log_path.parent / "image-magic-fault.log").is_file())

    def test_path_outside_allowed_root_is_rejected(self):
        self.login()
        with tempfile.TemporaryDirectory() as outside:
            response = self.client.get("/api/folders", params={"path": outside})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "folder_not_allowed")

    def test_empty_run_persists_and_exports_report(self):
        self.login()
        response = self.client.post(
            "/api/checks",
            json={
                "input_path": str(self.root),
                "direction": "digital",
                "create_pdfs": False,
                "generate_previews": False,
                "copy_failures": False,
            },
        )
        self.assertEqual(response.status_code, 202)
        run_id = response.json()["id"]
        result = self.client.app.state.coordinator.wait_for(run_id, timeout=2)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["total_orders"], 0)

        detail = self.client.get(f"/api/checks/{run_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["status"], "completed")
        self.assertEqual(
            self.client.get(f"/api/checks/{run_id}/orders").json()["items"], []
        )

        report = self.client.get(f"/runs/{run_id}/report")
        self.assertEqual(report.status_code, 200)
        self.assertIn("Отчёт Image Magic", report.text)
        exported = self.client.get(f"/api/checks/{run_id}/export.json")
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(exported.json()["id"], run_id)

    def test_sse_replays_persisted_events(self):
        self.login()
        response = self.client.post(
            "/api/checks",
            json={
                "input_path": str(self.root),
                "direction": "digital",
                "create_pdfs": False,
                "generate_previews": False,
                "copy_failures": False,
            },
        )
        run_id = response.json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)
        with self.client.stream(
            "GET",
            f"/api/checks/{run_id}/events",
            headers={"Last-Event-ID": "0"},
        ) as stream:
            body = "".join(stream.iter_text())
        self.assertIn("event: run.started", body)
        self.assertIn("event: run.completed", body)

    def test_order_files_and_prepared_actions_round_trip_through_api(self):
        self.adapter_type = OneOrderAdapter
        self.login()
        response = self.client.post(
            "/api/checks",
            json={
                "input_path": str(self.root),
                "direction": "digital",
                "create_pdfs": True,
                "generate_previews": True,
                "copy_failures": False,
            },
        )
        run_id = response.json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)

        orders = self.client.get(f"/api/checks/{run_id}/orders").json()["items"]
        self.assertEqual(len(orders), 1)
        order = orders[0]
        self.assertEqual(order["order_id"], "1001")
        self.assertTrue(order["pdf_url"])
        file_result = order["files"][0]
        self.assertEqual(file_result["side"], "face")
        self.assertEqual(file_result["format"], "JPEG")
        self.assertEqual(
            self.client.get(file_result["source_url"]).content, b"source-image"
        )
        self.assertEqual(
            self.client.get(file_result["preview_url"]).content, b"preview-image"
        )
        for pdf_url in (
            order["pdf_url"],
            f"/api/orders/42:1001/pdf?run_id={run_id}",
        ):
            with self.subTest(pdf_url=pdf_url):
                pdf = self.client.get(pdf_url)
                self.assertEqual(pdf.content, b"%PDF-test")
                self.assertEqual(pdf.headers["content-type"], "application/pdf")
                self.assertEqual(
                    pdf.headers["content-disposition"], 'inline; filename="sample-face.pdf"'
                )

        prepared = self.client.post(
            "/api/orders/prepare-print",
            json={"run_id": run_id, "order_ids": ["1001"]},
        )
        self.assertEqual(
            prepared.json()["items"],
            [{
                "order_id": "1001",
                "status": "prepared",
                "print_pdf": str(self.root / "PDF" / "Print" / "sample.pdf"),
                "print_verified": True,
            }],
        )
        summary = prepared.json()["print_summary"]
        self.assertEqual((summary["requested"], summary["sent"], summary["in_print"]), (1, 1, 1))
        self.assertEqual(summary["missing"], [])
        refreshed = self.client.get(
            f"/api/checks/{run_id}/orders"
        ).json()["items"][0]
        self.assertEqual(refreshed["action_result"]["status"], "prepared")
        self.assertEqual(refreshed["status"], "accepted_for_print")
        self.assertTrue((self.root / "Processed" / "sample-face.jpg").is_file())
        self.assertTrue((self.root / "PDF" / "Print" / "sample.pdf").is_file())
        self.assertTrue(
            (self.root / "Previews" / "Processed" / "sample-face.png").is_file()
        )
        self.assertEqual(
            self.client.get(refreshed["files"][0]["source_url"]).content,
            b"source-image",
        )
        self.assertEqual(
            self.client.get(refreshed["pdf_url"]).content,
            b"%PDF-test",
        )

        repeated = self.client.post(
            "/api/orders/prepare-print",
            json={"run_id": run_id, "order_ids": ["1001"]},
        )
        self.assertEqual(
            repeated.json()["items"],
            [{"order_id": "1001", "status": "prepared", "idempotent": True}],
        )
        self.assertTrue((self.root / "Processed" / "sample-face.jpg").is_file())
        self.assertFalse((self.root / "Troubles" / "1001").exists())

        return_without_comment = self.client.post(
            "/api/orders/prepare-reject",
            json={"run_id": run_id, "order_ids": ["1001"]},
        )
        self.assertEqual(return_without_comment.status_code, 200)
        # The reject endpoint deliberately runs the transition synchronously
        # (see ``prepare_reject`` in control_panel.py): the dashboard needs
        # the final result, not a queued ``pending`` placeholder.
        self.assertEqual(
            return_without_comment.json()["items"],
            [{"order_id": "1001", "status": "prepared"}],
        )
        deadline = time.monotonic() + 2
        history = self.client.get("/api/order-history", params={"action": "reject"})
        while not history.json()["items"] and time.monotonic() < deadline:
            time.sleep(0.02)
            history = self.client.get("/api/order-history", params={"action": "reject"})
        self.assertEqual(history.status_code, 200)
        item = history.json()["items"][0]
        self.assertEqual(item["order_id"], "1001")
        self.assertEqual(item["action"], "reject")
        self.assertNotIn("pdf_url", item)
        self.assertEqual(self.client.get(item["previews"][0]["url"]).content, b"preview-image")

    def test_layered_tiff_export_is_separate_and_scoped_to_order(self):
        from core.inspector import TiffStructure

        self.adapter_type = LayeredTiffAdapter
        self.login()
        response = self.client.post(
            "/api/checks",
            json={
                "input_path": str(self.root), "direction": "digital",
                "create_pdfs": True, "generate_previews": True,
                "copy_failures": False,
            },
        )
        run_id = response.json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)
        order = self.client.get(f"/api/checks/{run_id}/orders").json()["items"][0]
        file = order["files"][0]
        production_pdf = self.root / "PDF" / "sample.pdf"
        original_tiff = (self.root / "sample-face.tif").read_bytes()
        original_pdf = production_pdf.read_bytes()
        with patch(
            "control_panel.inspect_tiff_structure",
            return_value=TiffStructure(1, True, False, "cmyk  4.0"),
        ), patch("control_panel.shutil.which", return_value="/usr/bin/magick"), patch(
            "control_panel.run_command",
            side_effect=lambda command, **_kwargs: self._write_test_pdf(command[-1]),
        ) as run_command:
            result = self.client.post(file["layered_tiff_export_url"])
        self.assertEqual(result.status_code, 200)
        # The export runs as a background task: the POST answers ``processing``
        # and the status endpoint reports ``completed`` once the files exist.
        self.assertEqual(result.json()["status"], "processing")
        started = self.client.get(file["layered_tiff_export_url"]).json()
        self.assertEqual(started["status"], "completed")
        self.assertIn("-define", run_command.call_args.args[0])
        command = run_command.call_args.args[0]
        self.assertLess(command.index("-define"), command.index(str(self.root / "sample-face.tif")))
        self.assertEqual((self.root / "PDF" / "sample-face_layered-composite.pdf").read_bytes()[:5], b"%PDF-")
        self.assertEqual((self.root / "sample-face.tif").read_bytes(), original_tiff)
        self.assertEqual(production_pdf.read_bytes(), original_pdf)
        self.assertEqual(self.client.get(started["pdf_url"]).status_code, 200)
        preview = self.client.get(started["preview_url"])
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.headers["content-type"], "image/png")
        self.assertTrue(preview.content.startswith(b"\x89PNG\r\n\x1a\n"))
        refreshed = self.client.get(file["layered_tiff_export_url"]).json()
        self.assertEqual(refreshed["status"], "completed")
        self.assertEqual(refreshed["preview_url"], started["preview_url"])

    @staticmethod
    def _write_test_pdf(path):
        import pymupdf

        document = pymupdf.open()
        document.new_page()
        document.save(path)
        document.close()

    def test_layered_tiff_export_rejects_source_outside_order_folder(self):
        from core.inspector import TiffStructure

        self.adapter_type = OutsideTiffAdapter
        self.login()
        response = self.client.post(
            "/api/checks",
            json={
                "input_path": str(self.root), "direction": "digital",
                "create_pdfs": True, "generate_previews": True,
                "copy_failures": False,
            },
        )
        run_id = response.json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)
        order = self.client.get(f"/api/checks/{run_id}/orders").json()["items"][0]
        file = order["files"][0]
        with patch(
            "control_panel.inspect_tiff_structure",
            return_value=TiffStructure(1, True, False, "cmyk  4.0"),
        ):
            result = self.client.post(file["layered_tiff_export_url"])
        self.assertEqual(result.status_code, 403)

    def test_operator_can_upload_small_return_preview(self):
        self.adapter_type = OneOrderAdapter
        self.login()
        run_id = self.client.post(
            "/api/checks",
            json={"input_path": str(self.root), "direction": "digital"},
        ).json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)

        response = self.client.post(
            f"/api/checks/{run_id}/orders/1001/return-preview",
            content=b"\x89PNG\r\n\x1a\npreview",
            headers={"content-type": "image/png"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["filename"], "1001_return-preview.png")
        self.assertEqual(
            self.client.get(response.json()["url"]).content,
            b"\x89PNG\r\n\x1a\npreview",
        )
        order = self.client.get(f"/api/checks/{run_id}/orders").json()["items"][0]
        self.assertEqual(order["custom_preview_url"], response.json()["url"])

        for content, suffix, mime in (
            (b"\xff\xd8\xffreplacement", ".jpg", "image/jpeg"),
            (b"\x89PNG\r\n\x1a\nreplacement", ".png", "image/png"),
        ):
            with self.subTest(suffix=suffix):
                upload = self.client.post(response.json()["url"], content=content)
                self.assertEqual(upload.status_code, 200)
                self.assertEqual(upload.json()["filename"], f"1001_return-preview{suffix}")
                preview = self.client.get(response.json()["url"])
                self.assertEqual(preview.content, content)
                self.assertEqual(preview.headers["content-type"], mime)

        too_large = self.client.post(
            f"/api/checks/{run_id}/orders/1001/return-preview",
            content=b"\x89PNG\r\n\x1a\n" + b"x" * (1024 * 1024),
            headers={"content-type": "image/png"},
        )
        self.assertEqual(too_large.status_code, 413)

    def test_pitstop_report_paths_are_replaced_with_protected_api_urls(self):
        self.adapter_type = PitStopOrderAdapter
        self.login()
        response = self.client.post(
            "/api/checks",
            json={"input_path": str(self.root), "direction": "digital"},
        )
        run_id = response.json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)

        order = self.client.get(
            f"/api/checks/{run_id}/orders"
        ).json()["items"][0]
        reports = order["pitstop"]["reports"]
        self.assertEqual(
            reports["json_url"], "/api/pitstop-checks/check-api/reports/json"
        )
        self.assertNotIn(str(self.root), str(reports))
        self.assertEqual(self.client.get(reports["json_url"]).json(), {"result": "ok"})
        xml = self.client.get(reports["xml_url"])
        self.assertEqual(xml.status_code, 200)
        self.assertIn("<result>ok</result>", xml.text)

    def test_order_history_filters_status_and_omits_unavailable_previews(self):
        self.adapter_type = OneOrderAdapter
        self.login()
        response = self.client.post(
            "/api/checks",
            json={
                "input_path": str(self.root),
                "direction": "digital",
                "create_pdfs": True,
                "generate_previews": True,
                "copy_failures": False,
            },
        )
        run_id = response.json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)
        prepared = self.client.post(
            "/api/orders/prepare-print",
            json={"run_id": run_id, "order_ids": ["1001"]},
        )
        self.assertEqual(prepared.status_code, 200)

        with self.client.app.state.database.session_factory() as session:
            order = session.scalar(select(OrderResult).where(OrderResult.run_id == run_id))
            self.assertIsNotNone(order)
            session.add(OrderAction(order_result_id=order.id, action="reject", status="failed"))
            session.commit()

        default_history = self.client.get("/api/order-history")
        self.assertEqual(default_history.status_code, 200)
        self.assertEqual(default_history.json()["total"], 1)
        prepared_item = default_history.json()["items"][0]
        self.assertEqual(prepared_item["status"], "prepared")
        self.assertEqual(
            self.client.get(prepared_item["previews"][0]["url"]).content,
            b"preview-image",
        )
        self.assertNotIn("thumbnail_url", prepared_item["previews"][0])

        failed_history = self.client.get("/api/order-history", params={"status": "failed"})
        self.assertEqual(failed_history.status_code, 200)
        self.assertEqual(failed_history.json()["total"], 1)
        self.assertEqual(failed_history.json()["items"][0]["status"], "failed")
        all_history = self.client.get("/api/order-history", params={"status": "all"})
        self.assertEqual(all_history.status_code, 200)
        self.assertEqual(all_history.json()["total"], 2)
        self.assertEqual(
            {item["status"] for item in all_history.json()["items"]},
            {"prepared", "failed"},
        )

        with self.client.app.state.database.session_factory() as session:
            file = session.scalar(select(FileResult).where(FileResult.order_result_id == order.id))
            self.assertIsNotNone(file)
            file.preview_path = str(self.root / "Previews" / "missing.png")
            session.commit()
        self.assertEqual(self.client.get("/api/order-history").json()["items"][0]["previews"], [])

        with tempfile.TemporaryDirectory() as outside:
            outside_preview = Path(outside) / "preview.png"
            outside_preview.write_bytes(b"outside-preview")
            with self.client.app.state.database.session_factory() as session:
                file = session.scalar(select(FileResult).where(FileResult.order_result_id == order.id))
                self.assertIsNotNone(file)
                file.preview_path = str(outside_preview)
                session.commit()
            self.assertEqual(
                self.client.get("/api/order-history").json()["items"][0]["previews"],
                [],
            )

    def test_rework_history_uses_the_uploaded_return_preview(self):
        self.adapter_type = OneOrderAdapter
        self.login()
        response = self.client.post(
            "/api/checks",
            json={
                "input_path": str(self.root), "direction": "digital",
                "create_pdfs": True, "generate_previews": True,
                "copy_failures": False,
            },
        )
        run_id = response.json()["id"]
        self.client.app.state.coordinator.wait_for(run_id, timeout=2)

        return_preview = self.root / "Previews" / "Return" / "1001_return-preview.png"
        return_preview.parent.mkdir(parents=True)
        return_preview.write_bytes(b"uploaded-return-preview")
        with self.client.app.state.database.session_factory() as session:
            order = session.scalar(select(OrderResult).where(OrderResult.run_id == run_id))
            self.assertIsNotNone(order)
            session.add(OrderAction(order_result_id=order.id, action="reject", status="prepared"))
            session.commit()

        history = self.client.get("/api/order-history", params={"action": "reject"})
        self.assertEqual(history.status_code, 200)
        preview = history.json()["items"][0]["previews"][0]
        self.assertEqual(preview["side"], "return")
        self.assertEqual(self.client.get(preview["url"]).content, b"uploaded-return-preview")

    def test_rework_history_uses_customer_preview_for_duplicate_order_numbers(self):
        self.login()
        run_id = "run-colliding-previews"
        repository = self.client.app.state.coordinator.repository
        repository.create_run({
            "id": run_id,
            "status": "completed",
            "options": {"input_path": str(self.root), "direction": "digital"},
            "orders": {
                f"{customer_id}:1001": {
                    "aggregate_id": f"{customer_id}:1001",
                    "order_id": "1001",
                    "customer_id": customer_id,
                    "status": "passed",
                    "files": [],
                }
                for customer_id in ("42", "99")
            },
        })
        uploads = {}
        for customer_id, content in (("42", b"first"), ("99", b"second")):
            upload = self.client.post(
                f"/api/checks/{run_id}/orders/{customer_id}:1001/return-preview",
                content=b"\x89PNG\r\n\x1a\n" + content,
            )
            self.assertEqual(upload.status_code, 200)
            uploads[customer_id] = self.client.get(upload.json()["url"]).content

        custom = self.root / "Previews" / "Custom"
        (custom / "1001_return-preview.png").write_bytes(b"ambiguous legacy preview")
        with self.client.app.state.database.session_factory() as session:
            for order in session.scalars(select(OrderResult).where(OrderResult.run_id == run_id)):
                session.add(OrderAction(order_result_id=order.id, action="reject", status="prepared"))
            session.commit()

        history = self.client.get("/api/order-history", params={"action": "reject"})
        self.assertEqual(history.status_code, 200)
        by_customer = {item["customer_id"]: item for item in history.json()["items"]}
        for customer_id, content in uploads.items():
            preview = by_customer[customer_id]["previews"][0]
            self.assertEqual(preview["side"], "return")
            self.assertEqual(self.client.get(preview["url"]).content, content)

        (custom / "99:1001_return-preview.png").unlink()
        missing = self.client.get(by_customer["99"]["previews"][0]["url"])
        self.assertEqual(missing.status_code, 404)


if __name__ == "__main__":
    unittest.main()
