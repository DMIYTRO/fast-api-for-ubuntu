"""Раскладка сгиба: чистые функции, DTO ``fold_layout``, ручки …/fold, событие и журнал.

Превью и базы рисует настоящий ImageMagick (как в test_preview_generator.py); callas,
Sborka и PitStop не участвуют (рендер PDF — фейковый callas из conftest).
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fitz
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from PIL import Image

os.environ.setdefault("IMAGE_MAGIC_PASSWORD_HASH", PasswordHasher().hash("test-only-password"))

import control_panel  # noqa: E402  (pytest only: conftest isolates the database)
from core.preview_cache import fold_base_meta_path, fold_base_path  # noqa: E402
from core.preview_generator import generate_preview  # noqa: E402
from processing.batch_processor import BatchProcessor  # noqa: E402
from processing.models import FileCheck, OrderCheck, ParsedFilename  # noqa: E402
from server.settings import Settings  # noqa: E402
from services.batch_adapter import BatchProcessorAdapter, OrderArtifacts, ProcessingOptions  # noqa: E402
from services.dto import order_check_to_dto  # noqa: E402
from services.fold_layout import (  # noqa: E402
    CANCELLED_MESSAGE,
    IN_PROGRESS_MESSAGE,
    NO_BASE_MESSAGE,
    PRINTED_MESSAGE,
    RETURNED_MESSAGE,
    WAITING_MESSAGE,
    FoldLayoutError,
    build_fold_layout,
    edit_block_reason,
    fold_label,
    fold_overlay,
    parse_fold_request,
    pdf_fold_overlay,
    render_pdf_fold_previews,
    side_bases,
    side_preview_paths,
)
from services.order_journal import build_order_journal  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("magick") is None, reason="ImageMagick is required")

C_FOLD = {"fold": {"type": "c-fold", "count": 2, "operation": "Сгиб", "label": "Сгиб: намотка · 2", "needs_confirmation": False}}
DPI = 25.4  # 1 px = 1 мм: раскладка без округления пикселей
MM = 72 / 25.4


def write_image(path: Path, width_mm: float, height_mm: float, color: str = "#88aadd") -> tuple[int, int]:
    width_px = round(width_mm / 25.4 * DPI)
    height_px = round(height_mm / 25.4 * DPI)
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (width_px, height_px), color).save(path, dpi=(DPI, DPI))
    return width_px, height_px


def make_base(preview: Path, *, sheet_mm, trim_mm, side: str, fold: dict | None = None) -> Path:
    """Сайдкар и база без ImageMagick (только для чистых тестов DTO)."""
    base = fold_base_path(preview)
    base.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (40, 30), "white").save(base)
    preview.write_bytes(base.read_bytes())
    fold_base_meta_path(preview).write_text(json.dumps({
        "version": 1, "sheet_mm": list(sheet_mm), "trim_mm": list(trim_mm), "side": side,
        "safe_zone_mm": 4.0, "line_mm": 1.0, "dpi": DPI, "width_px": 40, "height_px": 30,
        "fold": fold or {}, "layout": None,
    }), encoding="utf-8")
    return preview


def stored_order(tmp_path: Path, *, postpress=C_FOLD, status="passed", trim=(297, 210), duplex=True) -> dict:
    files = [{"name": "o-face.png", "parsed": {"side": "face", "width_mm": trim[0], "height_mm": trim[1], "back_colors": 4 if duplex else 0},
              "preview_path": str(tmp_path / "Previews" / "o-face_preview.png")}]
    if duplex:
        files.append({"name": "o-back.png", "parsed": {"side": "back", "width_mm": trim[0], "height_mm": trim[1], "back_colors": 4},
                      "preview_path": str(tmp_path / "Previews" / "o-back_preview.png")})
    order = {"aggregate_id": "42:1001", "order_id": "1001", "customer_id": "42", "status": status,
             "files": files, "preview_paths": [item["preview_path"] for item in files]}
    if postpress is not None:
        order["postpress"] = postpress
    return order


# ----------------------------------------------------------------- pure functions


def test_fold_overlay_and_override():
    assert fold_overlay(None) is None
    assert fold_overlay({"operations": []}) is None
    auto = fold_overlay(C_FOLD)
    assert auto == {"type": "c-fold", "count": 2, "confirmed": True, "draw": True, "axis": None, "lines_mm": None, "back_mirrored": True}
    unknown = {"fold": {"type": "unknown", "count": None, "needs_confirmation": True, "label": "Сгиб: 2 окошко"}}
    assert fold_overlay(unknown)["draw"] is False
    settled = fold_overlay(unknown, {"type": "gate-fold", "count": 7, "axis": "height", "lines_mm": None, "back_mirrored": False})
    assert settled["draw"] is True and settled["count"] == 2 and settled["axis"] == "height"
    assert settled["back_mirrored"] is False


def test_labels():
    assert fold_label("c-fold", 2, "Сгиб") == "Сгиб: намотка · 2"
    assert fold_label("crease", 3, "Биг") == "Биговка · 3"
    assert fold_label("unknown", 0, "Сгиб", "Сгиб: 2 окошко") == "Сгиб: 2 окошко"


def test_edit_block_reasons():
    assert edit_block_reason({"status": "passed"}, run_status="completed") is None
    assert edit_block_reason({"status": "processing"}, run_status="running") == IN_PROGRESS_MESSAGE
    assert edit_block_reason({"status": "passed"}, run_status="running", in_progress=True) == IN_PROGRESS_MESSAGE
    assert edit_block_reason({"status": "waiting_confirmation"}, run_status="waiting_confirmation") == WAITING_MESSAGE
    # Прогон завершён: подтвердить коррекцию уже нельзя, превью можно править для возврата.
    assert edit_block_reason({"status": "waiting_confirmation"}, run_status="failed") is None
    assert edit_block_reason({"status": "accepted_for_print"}, run_status="completed") == PRINTED_MESSAGE
    assert edit_block_reason({"status": "returned_for_rework"}, run_status="completed") == RETURNED_MESSAGE
    assert edit_block_reason({"status": "cancelled"}, run_status="completed") == CANCELLED_MESSAGE


def test_side_previews_follow_the_viewer():
    duplex_pdf = {"files": [{"page_count": 2, "preview_paths": ["/p/a_face_preview.png", "/p/a_back_preview.png"]}]}
    assert side_preview_paths(duplex_pdf) == {"face": "/p/a_face_preview.png", "back": "/p/a_back_preview.png"}
    fallback = {"preview_paths": ["/p/x-face_preview.png", "/p/x-back_preview.png"],
                "files": [{"parsed": {"side": "face"}}, {"parsed": {"side": "back"}}]}
    assert side_preview_paths(fallback) == {"face": "/p/x-face_preview.png", "back": "/p/x-back_preview.png"}
    single = {"preview_paths": ["/p/one_preview.png"], "files": [{"parsed": {"side": None}}]}
    assert side_preview_paths(single) == {"face": "/p/one_preview.png"}


def test_dto_landscape_c_fold_with_bases(tmp_path: Path):
    order = stored_order(tmp_path)
    make_base(Path(order["files"][0]["preview_path"]), sheet_mm=(301, 214), trim_mm=(297, 210), side="face")
    make_base(Path(order["files"][1]["preview_path"]), sheet_mm=(301, 214), trim_mm=(297, 210), side="back")
    layout = build_fold_layout(order, run_id="run-1", run_status="completed", input_root=tmp_path)
    assert layout["type"] == "c-fold" and layout["count"] == 2
    assert layout["label"] == "Сгиб: намотка · 2" and layout["operation"] == "Сгиб"
    assert layout["axis"] == "width" and layout["axis_override"] is None
    assert layout["source"] == "auto" and layout["version"] == "0"
    assert layout["editable"] is True and layout["edit_blocked_reason"] is None
    assert layout["drawable"] is True and layout["needs_confirmation"] is False
    face, back = layout["sides"]["face"], layout["sides"]["back"]
    assert face["sheet_mm"] == [301.0, 214.0]
    assert face["trim_box_mm"] == [2.0, 2.0, 299.0, 212.0]
    assert face["lines_mm"] == [99.0, 198.0]
    assert face["panels_mm"] == [[2.0, 99.0], [99.0, 198.0], [198.0, 299.0]]
    # Оборот зеркальный: 297 − 196 = 101, 297 − 97 = 200 (+2 мм вылета).
    assert back["lines_mm"] == [103.0, 202.0]
    assert face["base_url"] == "/api/checks/run-1/orders/42%3A1001/fold/base?side=face"


def test_dto_portrait_and_override(tmp_path: Path):
    order = stored_order(tmp_path, trim=(210, 297), duplex=False)
    make_base(Path(order["files"][0]["preview_path"]), sheet_mm=(214, 301), trim_mm=(210, 297), side="face")
    layout = build_fold_layout(order, run_id="r", run_status="completed", input_root=tmp_path)
    assert layout["axis"] == "height"
    assert layout["sides"]["face"]["lines_mm"] == [99.0, 198.0]
    assert set(layout["sides"]) == {"face"}
    order["fold_override"] = {"type": "z-fold", "count": 2, "axis": "width", "lines_mm": None,
                              "back_mirrored": True, "by": "оператор", "at": "2026-11-29T10:00:00+00:00", "version": 3}
    layout = build_fold_layout(order, run_id="r", run_status="completed", input_root=tmp_path)
    assert layout["source"] == "operator" and layout["axis"] == "width" and layout["axis_override"] == "width"
    assert layout["version"] == "3" and layout["changed_by"] == "оператор"
    assert layout["label"] == "Сгиб: гармошка · 2"
    assert layout["sides"]["face"]["lines_mm"] == [72.0, 142.0]


def test_dto_without_base_and_unknown_type(tmp_path: Path):
    assert build_fold_layout(stored_order(tmp_path, postpress=None), run_id="r") is None
    order = stored_order(tmp_path)
    layout = build_fold_layout(order, run_id="r", run_status="completed", input_root=tmp_path)
    assert layout["sides"] == {} and layout["editable"] is False
    assert layout["edit_blocked_reason"] == NO_BASE_MESSAGE
    unknown = stored_order(tmp_path, postpress={"fold": {"type": "unknown", "count": None, "operation": "Сгиб",
                                                          "label": "Сгиб: 2 окошко", "needs_confirmation": True}})
    make_base(Path(unknown["files"][0]["preview_path"]), sheet_mm=(301, 214), trim_mm=(297, 210), side="face")
    layout = build_fold_layout(unknown, run_id="r", run_status="completed", input_root=tmp_path)
    assert layout["type"] == "unknown" and layout["needs_confirmation"] is True and layout["drawable"] is False
    assert layout["label"] == "Сгиб: 2 окошко" and layout["editable"] is True
    face = layout["sides"]["face"]
    assert face["lines_mm"] == [] and face["panels_mm"] == [[2.0, 299.0]] and face["trim_box_mm"] == [2.0, 2.0, 299.0, 212.0]
    crease = stored_order(tmp_path, postpress={"fold": {"type": "crease", "count": 3, "operation": "Биг", "label": "Биг: 3", "needs_confirmation": False}})
    layout = build_fold_layout(crease, run_id="r", run_status="completed", input_root=tmp_path)
    assert layout["label"] == "Биговка · 3" and layout["operation"] == "Биг"


def test_parse_request_validates_lines(tmp_path: Path):
    order = stored_order(tmp_path)
    make_base(Path(order["files"][0]["preview_path"]), sheet_mm=(301, 214), trim_mm=(297, 210), side="face")
    bases = side_bases(order, tmp_path)
    spec = parse_fold_request({"type": "c-fold", "count": 2, "axis": "height", "lines_mm": [68, 138], "back_mirrored": True}, bases)
    assert spec.lines_mm == (68.0, 138.0) and spec.axis == "height"
    for body, text in (
        ({"type": "nope", "count": 2}, "Неизвестный тип"),
        ({"type": "c-fold", "count": 0}, "от 1 до 10"),
        ({"type": "c-fold", "count": 2, "lines_mm": [10]}, "нужно линий: 2"),
        ({"type": "c-fold", "count": 2, "axis": "height", "lines_mm": [68, 300]}, "выходит за обрезной формат"),
        ({"type": "c-fold", "count": 2, "lines_mm": [100, 102]}, "уже 5 мм"),
        ({"type": "c-fold", "count": 2, "axis": "diagonal"}, "Неизвестная ось"),
        ({"type": ""}, "Выберите тип"),
    ):
        with pytest.raises(FoldLayoutError) as caught:
            parse_fold_request(body, bases)
        assert caught.value.status_code == 422 and text in caught.value.message, (body, caught.value.message)


def test_dto_keeps_override_and_pdf_overlay():
    parsed = ParsedFilename("42", "1001", 210, 297, 4, 4, "face")
    order = OrderCheck("1001", "42", files=[FileCheck(path=Path("/x/o-face.pdf"), parsed=parsed)], postpress=dict(C_FOLD))
    order.fold_override = {"type": "c-fold", "count": 2, "axis": "width", "version": 1}
    assert order_check_to_dto(order)["fold_override"]["axis"] == "width"
    stored = {"postpress": C_FOLD, "fold_override": order.fold_override,
              "files": [{"page_count": 2, "parsed": {"side": "face", "width_mm": 210, "height_mm": 297}}]}
    overlay = pdf_fold_overlay(stored)
    assert overlay["axis"] == "width" and overlay["trim_mm"] == [210.0, 297.0]
    assert overlay["page_sides"] == {1: "face", 2: "back"}


# --------------------------------------------------------------- adapter re-generation


class RecordingProcessor:
    def __init__(self, *_args, **_kwargs):
        self.overlays = None

    def generate_previews_for_files(self, files, preview_dir, fold_overlays_by_file=None):
        self.overlays = fold_overlays_by_file
        return [(item, [], None) for item in files]

    def copy_failed_to_troubles(self, *_args):
        return []


def test_adapter_uses_the_operator_override(tmp_path: Path):
    parsed = ParsedFilename("42", "1001", 297, 210, 4, 0, "face")
    source = FileCheck(path=tmp_path / "o-face.png", parsed=parsed)
    source.errors.append("недостаточное разрешение")
    order = OrderCheck("1001", "42", files=[source], postpress=dict(C_FOLD))
    order.fold_override = {"type": "z-fold", "count": 3, "axis": "height", "lines_mm": None, "back_mirrored": False}
    processor = RecordingProcessor()
    adapter = BatchProcessorAdapter(
        ProcessingOptions(input_path=str(tmp_path), direction="digital", create_pdfs=False),
        processor_factory=lambda *_a, **_k: processor,
    )
    adapter.process_order(order)
    overlay = processor.overlays[source.path]
    assert overlay["type"] == "z-fold" and overlay["count"] == 3
    assert overlay["axis"] == "height" and overlay["back_mirrored"] is False
    assert overlay["trim_mm"] == [297.0, 210.0]


def test_revision_previews_get_fold_markup_and_base(tmp_path: Path):
    pdf = tmp_path / "rev.pdf"
    document = fitz.open()
    for _ in range(2):
        document.new_page(width=301 * MM, height=214 * MM)
    document.save(pdf)
    document.close()
    stored = {"postpress": C_FOLD, "fold_override": {"type": "c-fold", "count": 2, "axis": "height"},
              "files": [{"page_count": 2, "parsed": {"side": "face", "width_mm": 297, "height_mm": 210}}]}
    targets = [tmp_path / "Previews" / "Final" / "42:1001" / "r0002" / f"page-{n}_preview.png" for n in (1, 2)]
    render_pdf_fold_previews(pdf, targets, pdf_fold_overlay(stored), longest_pt=301 * MM)
    for number, target in enumerate(targets, start=1):
        assert target.is_file() and fold_base_path(target).is_file()
        meta = json.loads(fold_base_meta_path(target).read_text(encoding="utf-8"))
        assert meta["side"] == ("face" if number == 1 else "back")
        assert meta["layout"]["axis"] == "height"


# ----------------------------------------------------------------------- HTTP


class FoldAdapter:
    """Заказ 42:1001: лицо и оборот 297×210 (лист 301×214), превью со сгибом и базами."""

    postpress = C_FOLD
    with_bases = True

    def __init__(self, options):
        self.options = options
        self.input_dir = Path(options.input_path)
        files = []
        for side in ("face", "back"):
            source = self.input_dir / f"o-{side}.png"
            write_image(source, 301, 214)
            files.append(FileCheck(
                path=source, parsed=ParsedFilename("42", "1001", 297, 210, 4, 4, side),
                actual_width_mm=301, actual_height_mm=214, dpi=DPI, dpi_x=DPI, dpi_y=DPI,
                actual_format="PNG", colorspace="sRGB",
            ))
        self.order = OrderCheck("1001", "42", files=files, postpress=dict(self.postpress) if self.postpress else None)

    def scan_and_inspect(self):
        return [self.order]

    def pending_files(self, _order):
        return []

    def decide(self, _order, _approved):
        return None

    def process_order(self, order):
        overlays = BatchProcessorAdapter._fold_overlays_for_files(order, order.fold_override)
        previews = []
        for item in order.files:
            target = self.input_dir / "Previews" / f"{item.path.stem}_preview.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            overlay = BatchProcessor._overlay_for_file(overlays.get(item.path), item) if self.with_bases else None
            with Image.open(item.path) as image:
                width, height = image.size
            generate_preview(
                str(item.path), str(target), DPI, width, height,
                fold_overlay=overlay,
                full_preview_path=str(self.input_dir / ".full" / target.name),
            )
            previews.append(target)
        return OrderArtifacts(pdf_path=None, preview_paths=previews)


class FoldApiTests(unittest.TestCase):
    adapter_class = FoldAdapter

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
        self.input = input_dir
        app = control_panel.create_app(
            settings=settings,
            allowed_roots=(self.root,),
            default_input_dir=input_dir,
            adapter_factory=lambda options: self.adapter_class(options),
            initialize_schema=True,
        )
        self.context = TestClient(app)
        self.client = self.context.__enter__()
        self.client.post("/api/auth/login", json={"password": "correct horse"})
        response = self.client.post("/api/checks", json={
            "input_path": str(input_dir), "direction": "digital",
            "create_pdfs": False, "generate_previews": True, "copy_failures": False,
        })
        self.assertEqual(response.status_code, 202, response.text)
        self.run_id = response.json()["id"]
        run = self.client.app.state.coordinator.wait_for(self.run_id, timeout=10)
        self.assertEqual(run["status"], "completed", run.get("error"))

    def tearDown(self) -> None:
        self.context.__exit__(None, None, None)
        self.temporary_directory.cleanup()

    def url(self, suffix: str = "") -> str:
        return f"/api/checks/{self.run_id}/orders/42:1001/fold{suffix}"

    def order(self) -> dict:
        return self.client.get(f"/api/checks/{self.run_id}/orders").json()["items"][0]

    def events(self, kind: str) -> list:
        return [event for event in self.client.app.state.coordinator.events(self.run_id) if event.type == kind]

    def test_layout_base_preview_save_reset_and_journal(self):
        layout = self.order()["fold_layout"]
        self.assertEqual(layout["source"], "auto")
        self.assertTrue(layout["editable"], layout["edit_blocked_reason"])
        self.assertEqual(set(layout["sides"]), {"face", "back"})
        self.assertEqual(layout["sides"]["face"]["axis"], "width")
        self.assertEqual(layout["sides"]["face"]["lines_mm"], [99.0, 198.0])
        self.assertEqual(self.client.get(f"/api/checks/{self.run_id}/orders/42:1001").json()["fold_layout"]["version"], "0")

        base = self.client.get(layout["sides"]["back"]["base_url"])
        self.assertEqual(base.status_code, 200)
        self.assertEqual(base.headers["content-type"], "image/png")
        self.assertEqual(self.client.get(self.url("/base?side=top")).status_code, 422)

        preview = self.client.post(self.url("/preview"), json={"type": "c-fold", "count": 2, "axis": "height", "lines_mm": None, "back_mirrored": True})
        self.assertEqual(preview.status_code, 200, preview.text)
        computed = preview.json()["fold_layout"]
        self.assertEqual(computed["source"], "operator")
        self.assertEqual(computed["sides"]["face"]["axis"], "height")
        self.assertEqual(computed["sides"]["face"]["lines_mm"], [70.0, 140.0])
        self.assertEqual(self.order()["fold_layout"]["source"], "auto")  # не сохранено

        preview_file = self.input / "Previews" / "o-face_preview.png"
        before = preview_file.read_bytes()
        saved = self.client.put(self.url(), json={"type": "c-fold", "count": 2, "axis": "height", "lines_mm": [68, 140], "back_mirrored": True})
        self.assertEqual(saved.status_code, 200, saved.text)
        order = saved.json()["order"]
        self.assertEqual(order["fold_override"]["lines_mm"], [68.0, 140.0])
        self.assertEqual(order["fold_layout"]["source"], "operator")
        self.assertEqual(order["fold_layout"]["version"], "1")
        self.assertEqual(order["fold_layout"]["changed_by"], "оператор")
        self.assertEqual(order["fold_layout"]["sides"]["face"]["lines_mm"], [70.0, 142.0])
        self.assertTrue(order["files"][0]["thumbnail_url"])
        self.assertNotEqual(preview_file.read_bytes(), before)
        meta = json.loads(fold_base_meta_path(preview_file).read_text(encoding="utf-8"))
        self.assertEqual(meta["layout"]["axis"], "height")
        self.assertEqual(meta["layout"]["lines_mm"], [70.0, 142.0])
        self.assertEqual(self.order()["fold_layout"]["source"], "operator")

        [event] = self.events("order.fold_layout")
        self.assertEqual(event.data["run_id"], self.run_id)
        self.assertEqual(event.data["aggregate_id"], "42:1001")
        self.assertEqual(event.data["order_id"], "1001")
        self.assertEqual(event.data["customer_id"], "42")
        self.assertEqual(event.data["order"]["fold_layout"]["version"], "1")
        self.assertEqual(event.data["fold"]["after"]["axis"], "height")

        reset = self.client.delete(self.url())
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertNotIn("fold_override", reset.json()["order"])
        self.assertEqual(reset.json()["order"]["fold_layout"]["source"], "auto")
        self.assertEqual(reset.json()["order"]["fold_layout"]["version"], "2")
        meta = json.loads(fold_base_meta_path(preview_file).read_text(encoding="utf-8"))
        self.assertEqual(meta["layout"]["axis"], "width")

        journal = self.client.get(f"/api/checks/{self.run_id}/orders/42:1001/journal").json()
        entries = [item for item in journal["entries"] if item["code"] == "fold_layout_changed"]
        self.assertEqual([item["title"] for item in entries], [
            "Сгиб: намотка · 2, горизонтально (оператор)",
            "Сгиб: возвращён автоматический",
        ])
        self.assertEqual(entries[0]["kind"], "operator_change")
        self.assertEqual(entries[0]["source"], "operator")
        self.assertIn("линии вручную: 68; 140 мм", entries[0]["detail"])
        self.assertEqual(entries[0]["data"]["before"]["auto"], True)

    def test_invalid_body_and_blocked_orders(self):
        bad = self.client.put(self.url(), json={"type": "c-fold", "count": 2, "lines_mm": [1, 2]})
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(bad.json()["error"]["code"], "invalid_fold")
        self.assertIn("уже 5 мм", bad.json()["error"]["message"])
        self.assertEqual(self.client.put(self.url(), json={"type": "spiral", "count": 2}).status_code, 422)
        self.assertEqual(self.client.post(self.url("/preview"), json=[1]).status_code, 422)
        self.assertEqual(self.events("order.fold_layout"), [])

        with patch.object(self.client.app.state.coordinator, "order_in_progress", return_value=True):
            busy = self.client.put(self.url(), json={"type": "z-fold", "count": 2})
        self.assertEqual(busy.status_code, 409)
        self.assertEqual(busy.json()["error"], {"code": "fold_not_editable", "message": IN_PROGRESS_MESSAGE})

        repository = self.client.app.state.coordinator.repository
        run = repository.get_run(self.run_id)
        key = next(iter(run["orders"]))
        run["orders"][key]["status"] = "returned_for_rework"
        repository.save_run(run)
        self.assertEqual(self.order()["fold_layout"]["edit_blocked_reason"], RETURNED_MESSAGE)
        refused = self.client.delete(self.url())
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json()["error"]["message"], RETURNED_MESSAGE)


class NoBaseAdapter(FoldAdapter):
    with_bases = False


class FoldWithoutBaseTests(FoldApiTests):
    adapter_class = NoBaseAdapter

    def test_layout_base_preview_save_reset_and_journal(self):
        layout = self.order()["fold_layout"]
        self.assertFalse(layout["editable"])
        self.assertEqual(layout["edit_blocked_reason"], NO_BASE_MESSAGE)
        self.assertEqual(layout["sides"], {})
        refused = self.client.put(self.url(), json={"type": "z-fold", "count": 2})
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json()["error"]["code"], "fold_not_editable")
        self.assertEqual(self.client.get(self.url("/base?side=face")).status_code, 404)

    def test_invalid_body_and_blocked_orders(self):
        pass


class NoFoldAdapter(FoldAdapter):
    postpress = None


class NoFoldTests(FoldApiTests):
    adapter_class = NoFoldAdapter

    def test_layout_base_preview_save_reset_and_journal(self):
        self.assertNotIn("fold_layout", self.order())
        refused = self.client.put(self.url(), json={"type": "z-fold", "count": 2})
        self.assertEqual(refused.status_code, 409)
        self.assertIn("нет сгиба", refused.json()["error"]["message"])

    def test_invalid_body_and_blocked_orders(self):
        pass


def test_journal_entry_from_event():
    order = {"order_id": "1", "aggregate_id": "4:1", "status": "passed", "files": []}
    event = {"id": 7, "type": "order.fold_layout", "created_at": "2026-11-29T10:00:00+00:00", "data": {
        "aggregate_id": "4:1", "order_id": "1",
        "fold": {"action": "saved", "before": {"label": "Сгиб: намотка · 2", "auto": True},
                 "after": {"label": "Биговка · 3", "type": "crease", "count": 3, "axis": "width", "back_mirrored": False, "version": 1}},
    }}
    journal = build_order_journal(order, events=[event])
    [entry] = [item for item in journal["entries"] if item["code"] == "fold_layout_changed"]
    assert entry["title"] == "Биговка · 3, вертикально (оператор)"
    assert "оборот не зеркальный" in entry["detail"] and "было: Сгиб: намотка · 2" in entry["detail"]
    assert entry["outcome"] == "applied" and entry["data"]["version"] == 1
