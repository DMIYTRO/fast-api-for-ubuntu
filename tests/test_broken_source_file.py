"""Битый файл клиента (заказ 26328948): распознавание, перенос в Troubles, возврат без превью."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import pytest

from config.return_reason_rules import RULES_BY_SIGNAL
from core.tool_runner import ExternalToolError
from processing.batch_processor import BatchProcessor
from processing.broken_file import (
    BROKEN_FILE_MESSAGE,
    failure_detail,
    is_content_read_failure,
)
from processing.filename_parser import parse_filename
from processing.models import FileCheck, OrderCheck
from server.database import Database
from server.models import CheckRun, OrderResult
from services import batch_adapter
from services.batch_adapter import BatchProcessorAdapter, ProcessingOptions
from services.broken_files import move_broken_order
from services.coordinator import RunCoordinator
from services.dto import order_check_to_dto
from services.file_lifecycle import FileLifecycle
from services.forced_print import assess_order
from services.issue_groups import normalize_local_message
from services.order_journal import build_order_journal
from services.order_workflow import OrderActionCommand, OrderWorkflowService
from services.print_readiness import print_blockers, print_mode
from services.repository import InMemoryRunRepository
from services.return_preview import prepare_return_preview_name
from services.return_suggestions import suggest_return_reasons

ORDER = "26328948"
STEM = f"05_NP(SRA3)_Bezlam_163_Raf_spro_(434x314)_4-4_L10_T10_(1353-{ORDER})"
FACE = f"{STEM}-face.tif"
BACK = f"{STEM}-back.tif"
TEMPLATE = Path(__file__).resolve().parents[1] / "Цифра - Загальне.html"


def _identify_error(path: Path) -> subprocess.CalledProcessError:
    return subprocess.CalledProcessError(
        1, ["magick", "identify", "-ping", str(path)],
        stderr="identify: Failed to read custom directory at offset 76636908.",
    )


def _write(path: Path, content: bytes = b"II*\x00tiff-bytes") -> Path:
    path.write_bytes(content)
    return path


def _file(path: Path, *, broken: bool = False) -> FileCheck:
    check = FileCheck(path=path, parsed=parse_filename(path))
    if broken:
        check.errors.append(BROKEN_FILE_MESSAGE)
        check.broken = {"reason": BROKEN_FILE_MESSAGE, "detail": "CalledProcessError: identify"}
    return check


def _broken_order(tmp_path: Path) -> OrderCheck:
    face = _file(_write(tmp_path / FACE), broken=True)
    back = _file(_write(tmp_path / BACK, b"II*\x00healthy-back"))
    return OrderCheck(order_id=ORDER, customer_id="1353", files=[face, back])


# --------------------------------------------------------------------- classification


@pytest.mark.parametrize(
    ("exc", "broken"),
    [
        (subprocess.CalledProcessError(1, ["magick", "identify", "x.tif"]), True),
        (subprocess.CalledProcessError(-9, ["magick", "identify", "x.tif"]), False),
        (subprocess.TimeoutExpired(["magick"], 300), False),
        (FileNotFoundError("x.tif"), False),
        (PermissionError(13, "denied"), False),
        (ExternalToolError("magick превысил лимит выполнения 300 с"), False),
        (ValueError("TIFF не содержит доступных изображений"), False),
    ],
)
def test_only_a_failed_read_by_the_tool_is_broken(exc, broken):
    assert is_content_read_failure(exc) is broken


def test_timeout_wrapped_in_tool_error_is_not_broken():
    try:
        try:
            raise subprocess.TimeoutExpired(["magick"], 1)
        except subprocess.TimeoutExpired as inner:
            raise ExternalToolError("magick превысил лимит") from inner
    except ExternalToolError as exc:
        assert not is_content_read_failure(exc)


def test_detail_keeps_stderr_and_is_truncated(tmp_path):
    detail = failure_detail(_identify_error(tmp_path / FACE))
    assert "Failed to read custom directory" in detail and "identify" in detail
    assert len(failure_detail("x" * 2000)) == 500


def _scan(tmp_path: Path) -> list[OrderCheck]:
    return list(BatchProcessor(tmp_path, tmp_path / "PDF").iter_inspect_orders())


def test_tool_failure_twice_marks_the_file_broken_without_command_text(tmp_path, monkeypatch, caplog):
    _write(tmp_path / FACE)
    calls = []

    def failing(self, check):
        calls.append(check.path.name)
        check.width_px = 123  # частично прочитанное не должно остаться
        raise _identify_error(check.path)

    monkeypatch.setattr(BatchProcessor, "_inspect_raster_file", failing)
    with caplog.at_level("ERROR"):
        (order,) = _scan(tmp_path)
    (check,) = order.files
    assert calls == [FACE, FACE]  # один повторный осмотр
    assert check.errors == [BROKEN_FILE_MESSAGE]
    assert check.broken["reason"] == BROKEN_FILE_MESSAGE
    assert "Failed to read custom directory" in check.broken["detail"]
    assert check.width_px is None
    assert not any("magick" in error or "exit status" in error for error in order.errors + check.errors)
    assert "file.broken" in caplog.text and ORDER in caplog.text


def test_transient_failure_is_not_broken(tmp_path, monkeypatch):
    _write(tmp_path / FACE)
    calls = []

    def flaky(self, check):
        calls.append(1)
        if len(calls) == 1:
            raise _identify_error(check.path)
        check.width_px = 4000

    monkeypatch.setattr(BatchProcessor, "_inspect_raster_file", flaky)
    (order,) = _scan(tmp_path)
    (check,) = order.files
    assert check.broken is None
    assert check.width_px == 4000
    assert not any("прочитать" in error or "битый" in error for error in check.errors)


@pytest.mark.parametrize(
    "exc",
    [subprocess.TimeoutExpired(["magick"], 300), FileNotFoundError("ImageMagick не найден"),
     ExternalToolError("magick превысил лимит выполнения 300 с")],
)
def test_timeouts_and_missing_tools_keep_the_old_message(tmp_path, monkeypatch, exc):
    _write(tmp_path / FACE)
    calls = []

    def failing(self, check):
        calls.append(1)
        raise exc

    monkeypatch.setattr(BatchProcessor, "_inspect_raster_file", failing)
    (order,) = _scan(tmp_path)
    (check,) = order.files
    assert calls == [1]
    assert check.broken is None
    assert check.errors[0].startswith("не удалось прочитать файл: ")


def test_empty_file_is_not_called_broken(tmp_path, monkeypatch):
    (tmp_path / FACE).write_bytes(b"")
    monkeypatch.setattr(
        BatchProcessor, "_inspect_raster_file",
        lambda self, check: (_ for _ in ()).throw(_identify_error(check.path)),
    )
    (order,) = _scan(tmp_path)
    assert order.files[0].broken is None
    assert order.files[0].errors[0].startswith("не удалось прочитать файл: ")


def test_unopenable_pdf_is_broken(tmp_path):
    name = f"{STEM}.pdf".replace("4-4", "4-0")
    (tmp_path / name).write_bytes(b"\x00" * 4096)
    (order,) = _scan(tmp_path)
    (check,) = order.files
    assert check.broken is not None, check.errors
    assert check.errors == [BROKEN_FILE_MESSAGE]
    assert "PDF cannot be opened" in check.broken["detail"]


@pytest.mark.skipif(shutil.which("magick") is None, reason="нужен ImageMagick")
def test_real_truncated_tiff_is_broken(tmp_path):
    source = tmp_path / "plain.tif"
    subprocess.run(
        ["magick", "-size", "300x200", "xc:cyan", "-colorspace", "CMYK", "-density", "300",
         "-units", "PixelsPerInch", "-compress", "none", str(source)],
        check=True, capture_output=True,
    )
    data = bytearray(source.read_bytes())
    cut = len(data) // 4
    data[cut:] = bytes(len(data) - cut)  # загрузка оборвалась: хвост из нулей
    (tmp_path / FACE).write_bytes(bytes(data))
    source.unlink()
    assert subprocess.run(["magick", "identify", str(tmp_path / FACE)], capture_output=True).returncode != 0

    (order,) = _scan(tmp_path)
    face = next(item for item in order.files if item.path.name == FACE)
    assert face.broken is not None
    assert face.errors == [BROKEN_FILE_MESSAGE]


# --------------------------------------------------------------------- move to Troubles


def test_whole_order_is_moved_to_troubles_with_reason_files(tmp_path):
    order = _broken_order(tmp_path)
    info = move_broken_order(order, tmp_path / "Troubles")

    target = tmp_path / "Troubles" / ORDER
    assert info == {
        "files": [{"name": FACE, "reason": BROKEN_FILE_MESSAGE}],
        "moved_to": f"Troubles/{ORDER}", "moved": True, "move_error": None,
    }
    assert order.broken_files is info
    assert [item.path for item in order.files] == [target / FACE, target / BACK]
    assert not (tmp_path / FACE).exists() and not (tmp_path / BACK).exists()
    assert BROKEN_FILE_MESSAGE in (target / f"{FACE}.error.txt").read_text(encoding="utf-8")
    assert "заказ возвращается целиком" in (target / f"{BACK}.error.txt").read_text(encoding="utf-8")
    assert BatchProcessor(tmp_path, tmp_path / "PDF").scan() == []


def test_identical_copy_already_in_troubles_only_drops_the_input_copy(tmp_path):
    order = _broken_order(tmp_path)
    target = tmp_path / "Troubles" / ORDER
    target.mkdir(parents=True)
    shutil.copy2(tmp_path / FACE, target / FACE)
    move_broken_order(order, tmp_path / "Troubles")
    assert order.files[0].path == target / FACE
    assert not (tmp_path / FACE).exists()
    assert sorted(path.name for path in target.iterdir() if not path.name.endswith(".txt")) == sorted([FACE, BACK])


def test_different_file_with_the_same_name_gets_a_numbered_name(tmp_path):
    order = _broken_order(tmp_path)
    target = tmp_path / "Troubles" / ORDER
    target.mkdir(parents=True)
    (target / FACE).write_bytes(b"older upload")
    move_broken_order(order, tmp_path / "Troubles")
    renamed = target / FACE.replace(".tif", " (2).tif")
    assert order.files[0].path == renamed and renamed.is_file()
    assert (target / FACE).read_bytes() == b"older upload"


def test_failed_move_is_recorded_rolled_back_and_not_raised(tmp_path, monkeypatch):
    order = _broken_order(tmp_path)
    real_move = shutil.move

    def move(source, destination):
        if Path(source).name == BACK:
            raise OSError(28, "No space left on device")
        return real_move(source, destination)

    monkeypatch.setattr("services.broken_files.shutil.move", move)
    info = move_broken_order(order, tmp_path / "Troubles")
    assert info["moved"] is False and "No space left" in info["move_error"]
    assert [item.path for item in order.files] == [tmp_path / FACE, tmp_path / BACK]
    assert (tmp_path / FACE).is_file() and (tmp_path / BACK).is_file()


# --------------------------------------------------------------------- adapter and DTO


class _PitStop:
    def __init__(self):
        self.calls = []

    def check_pdf(self, *args, **kwargs):
        self.calls.append(args)
        raise AssertionError("PitStop не должен запускаться")


def test_adapter_builds_nothing_and_moves_the_order(tmp_path, monkeypatch):
    pitstop = _PitStop()
    adapter = BatchProcessorAdapter(
        ProcessingOptions(input_path=str(tmp_path), direction="digital"), pitstop_service=pitstop,
    )
    for name in ("create_diagnostic_pdf", "generate_previews_for_files", "create_pdfs", "copy_failed_to_troubles"):
        monkeypatch.setattr(
            adapter.processor, name,
            lambda *a, _n=name, **k: (_ for _ in ()).throw(AssertionError(f"{_n} вызван")),
        )
    order = _broken_order(tmp_path)
    result = adapter.process_order(order)

    assert result.pdf_path is None and result.preview_paths == [] and result.errors == []
    assert pitstop.calls == []
    assert batch_adapter.completed_order_status(order, result) == "error"
    assert order.files[0].path == tmp_path / "Troubles" / ORDER / FACE

    dto = order_check_to_dto(order)
    assert dto["status"] == "error"
    assert dto["broken_files"]["moved"] is True
    assert dto["broken_files"]["files"] == [{"name": FACE, "reason": BROKEN_FILE_MESSAGE}]
    face, back = dto["files"]
    assert face["broken"] is True and face["broken_reason"] == BROKEN_FILE_MESSAGE
    assert face["path"] == str(tmp_path / "Troubles" / ORDER / FACE)
    assert "broken" not in back
    assert [(group["code"], group["files"]) for group in dto["issue_groups"]] == [("file_broken", [FACE])]


def test_coordinator_completes_the_order_and_frees_the_input_folder(tmp_path, monkeypatch):
    _write(tmp_path / FACE)
    _write(tmp_path / BACK, b"II*\x00healthy-back")

    def inspect(self, check):
        if check.path.name == FACE:
            raise _identify_error(check.path)
        check.width_px = 10

    monkeypatch.setattr(BatchProcessor, "_inspect_raster_file", inspect)
    adapter = BatchProcessorAdapter(ProcessingOptions(input_path=str(tmp_path), direction="digital"))
    monkeypatch.setattr(
        adapter.processor, "create_diagnostic_pdf",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("диагностический PDF")),
    )
    coordinator = RunCoordinator(InMemoryRunRepository(), adapter_factory=lambda _o: adapter)
    try:
        run_id = coordinator.submit(ProcessingOptions(input_path=str(tmp_path), direction="digital"))["id"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            run = coordinator.get_run(run_id)
            if run["status"] in {"completed", "failed"}:
                break
            time.sleep(0.02)
        assert run["status"] == "completed"
        order = next(iter(run["orders"].values()))
        assert order["status"] == "error"
        assert order["broken_files"]["moved"] is True
        assert {item["name"]: item.get("broken", False) for item in order["files"]} == {FACE: True, BACK: False}
        assert BatchProcessor(tmp_path, tmp_path / "PDF").scan() == []
        assert (tmp_path / "Troubles" / ORDER / FACE).is_file()
    finally:
        coordinator.shutdown()


# --------------------------------------------------------------------- codes


def test_issue_code_forced_print_and_return_reason(tmp_path):
    assert normalize_local_message(BROKEN_FILE_MESSAGE)[0] == "file_broken"
    assert normalize_local_message("не удалось прочитать файл: boom")[0] == "file_unreadable"

    dto = order_check_to_dto(_broken_order(tmp_path))
    assessment = assess_order(dto)
    assert not assessment.eligible and "file_broken" in assessment.blocking_codes
    assert print_mode(print_blockers(dto)) == "blocked"

    if not TEMPLATE.is_file():
        pytest.skip("справочник «Цифра - Загальне.html» отсутствует")
    from core.return_reasons import load_return_reasons

    items = suggest_return_reasons(dto, load_return_reasons(TEMPLATE))
    broken = next(item for item in items if item["signal"] == "file_unreadable")
    assert broken["text"] == RULES_BY_SIGNAL["file_unreadable"].text
    assert broken["text"].startswith("Битий файл")
    assert broken["preselect"] is True


def test_journal_shows_the_broken_file_and_the_move(tmp_path):
    order = _broken_order(tmp_path)
    move_broken_order(order, tmp_path / "Troubles")
    journal = build_order_journal(order_check_to_dto(order, status="error"))
    codes = {entry["code"] for entry in journal["entries"]}
    assert "local:file_broken" in codes
    moved = next(entry for entry in journal["entries"] if entry["code"] == "auto:broken_files_moved")
    assert moved["outcome"] == "moved" and moved["data"]["files"] == [FACE]


def test_return_preview_never_renders_a_broken_file(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "services.return_preview.create_source_preview",
        lambda *a, **k: calls.append(k) or (_ for _ in ()).throw(AssertionError("рендер")),
    )
    dto = order_check_to_dto(_broken_order(tmp_path).__class__(
        order_id=ORDER, customer_id="1353", files=[_file(_write(tmp_path / FACE), broken=True)],
    ))
    # Один битый face, сторон без него нет: превью не нужно.
    assert prepare_return_preview_name(ORDER, input_path=tmp_path, files=dto["files"]) == ""
    assert calls == []


def test_api_serves_sources_from_troubles_and_no_preview(tmp_path, monkeypatch):
    """Через приложение: SQL-хранилище, id файлов сохранены, исходник скачивается, превью — 404."""
    import os

    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient

    os.environ.setdefault("IMAGE_MAGIC_PASSWORD_HASH", PasswordHasher().hash("test-only-password"))
    import control_panel  # только в pytest: conftest подменяет базу до импорта
    from server.settings import Settings

    root = tmp_path / "input"
    root.mkdir()
    _write(root / FACE)
    _write(root / BACK, b"II*\x00healthy-back")

    def inspect(self, check):
        if check.path.name == FACE:
            raise _identify_error(check.path)
        raise ValueError("целый оборот в тесте не осматривается")

    monkeypatch.setattr(BatchProcessor, "_inspect_raster_file", inspect)
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'state.sqlite3'}",
        password_hash=PasswordHasher().hash("correct horse"),
        login_failure_delay_seconds=0, log_dir=tmp_path / "logs", log_heartbeat_seconds=10,
    )
    app = control_panel.create_app(
        settings=settings, allowed_roots=(tmp_path,), default_input_dir=root,
        adapter_factory=lambda options: BatchProcessorAdapter(options), initialize_schema=True,
    )
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"password": "correct horse"}).status_code == 200
        response = client.post("/api/checks", json={
            "input_path": str(root), "direction": "digital", "create_pdfs": True,
            "generate_previews": True, "copy_failures": True,
        })
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        client.app.state.coordinator.wait_for(run_id, timeout=10)
        detected = client.app.state.coordinator.repository.get_run(run_id)
        (order,) = client.get(f"/api/checks/{run_id}/orders").json()["items"]
        assert order["status"] == "error"
        assert order["broken_files"]["moved"] is True
        face = next(item for item in order["files"] if item["name"] == FACE)
        assert face["broken"] is True and face["broken_reason"] == BROKEN_FILE_MESSAGE
        assert face["path"] == str(root / "Troubles" / ORDER / FACE)
        assert "preview_url" not in face
        assert client.get(f"/api/files/{face['id']}/preview").status_code == 404
        download = client.get(f"/api/files/{face['id']}/source?download=1")
        assert download.status_code == 200 and download.content == b"II*\x00tiff-bytes"
        stored = next(iter(detected["orders"].values()))
        assert sorted(str(item["file_result_id"]) for item in stored["files"]) == sorted(
            str(item["id"]) for item in order["files"]
        )
        # Строки файлов не пересозданы при переносе: те же id, что при обнаружении заказа.
        assert sorted(int(item["id"]) for item in order["files"]) == [1, 2]
        # Копии в Troubles не задвоены копированием отказов (copy_failed_to_troubles).
        names = sorted(path.name for path in (root / "Troubles" / ORDER).iterdir())
        assert names == sorted([BACK, f"{BACK}.error.txt", FACE, f"{FACE}.error.txt"])


# --------------------------------------------------------------------- return


class BrokenOrderReturnTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.database = Database(f"sqlite:///{self.root / 'state.sqlite3'}")
        self.database.create_schema()
        order = _broken_order(self.root)
        move_broken_order(order, self.root / "Troubles")
        dto = order_check_to_dto(order, status="error")
        dto["aggregate_id"] = ORDER
        with self.database.session_factory() as session, session.begin():
            session.add(CheckRun(id="run-1", input_path=str(self.root), direction="digital", status="completed"))
            session.add(OrderResult(id=1, run_id="run-1", order_id=ORDER, status="error", passed=False))
        self.run = {"id": "run-1", "status": "completed", "options": {"input_path": str(self.root)},
                    "orders": {ORDER: dto}}
        self.sent: list[tuple[str, str, str]] = []
        self.uploaded: list[list[Path]] = []

    def tearDown(self):
        self.database.dispose()
        self.tmp.cleanup()

    def _service(self):
        run = self.run

        class Coordinator:
            def apply_file_transition(self, _run_id, aggregate_id, **values):
                order = run["orders"][aggregate_id]
                order["status"] = values["status"]
                for item in order["files"]:
                    item["path"] = values["source_paths"].get(item["path"], item["path"])

            def restore_order_snapshot(self, _run_id, aggregate_id, previous):
                run["orders"][aggregate_id] = dict(previous)

            def order_in_progress(self, *_args):
                return False

        def sender(order_id, comment, preview, _design, _cost):
            self.sent.append((order_id, comment, preview))
            return {"http_status": 200}

        return OrderWorkflowService(
            Coordinator(), self.database.session_factory,
            lambda order_ref, _run_id: (self.run, self.run["orders"][order_ref]),
            lifecycle_factory=FileLifecycle, rework_sender=sender,
            preview_uploader=lambda paths: self.uploaded.append(list(paths)) or [],
        )

    def test_return_sends_no_preview_and_keeps_files_in_troubles(self):
        result = self._service().prepare(
            OrderActionCommand((ORDER,), run_id="run-1", comment="Битий файл"), "reject"
        )
        (item,) = result["items"]
        self.assertEqual(item["status"], "prepared", item)
        self.assertEqual(self.sent, [(ORDER, "Битий файл", "")])
        self.assertEqual(self.uploaded, [])
        self.assertEqual(self.run["orders"][ORDER]["status"], "returned_for_rework")
        self.assertTrue((self.root / "Troubles" / ORDER / FACE).is_file())
        self.assertTrue((self.root / "Troubles" / ORDER / BACK).is_file())

    def test_custom_preview_is_still_sent(self):
        from services.return_preview import publish_custom_return_preview

        publish_custom_return_preview(
            ORDER, input_path=self.root, suffix=".png", content=b"\x89PNG\r\n\x1a\n custom"
        )
        result = self._service().prepare(
            OrderActionCommand((ORDER,), run_id="run-1", comment="x"), "reject"
        )
        self.assertEqual(result["items"][0]["status"], "prepared", result)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0][2].endswith(".png"))
        self.assertEqual(len(self.uploaded), 1)


# --------------------------------------------------------------------------- целостность JPEG/PNG/TIFF/PDF

from processing.broken_file import pdf_content_failure, raster_integrity_problem  # noqa: E402

_MAGICK = shutil.which("magick")
_needs_magick = pytest.mark.skipif(_MAGICK is None, reason="нужен ImageMagick")


def _raster(path: Path, *extra: str) -> Path:
    subprocess.run(
        [_MAGICK, "-size", "300x200", "plasma:fractal", "-seed", "3", *extra,
         "-density", "300", "-units", "PixelsPerInch", str(path)],
        check=True, capture_output=True,
    )
    return path


@_needs_magick
@pytest.mark.parametrize("suffix", [".jpg", ".png", ".tif"])
def test_intact_rasters_pass_the_integrity_check(tmp_path, suffix):
    assert raster_integrity_problem(_raster(tmp_path / f"ok{suffix}")) is None


@_needs_magick
@pytest.mark.parametrize("damage", ["truncate", "zero_tail"])
def test_truncated_jpeg_is_caught_although_imagemagick_reads_it(tmp_path, damage):
    path = _raster(tmp_path / "x.jpg", "-quality", "95")
    data = path.read_bytes()
    half = len(data) // 2
    path.write_bytes(data[:half] if damage == "truncate" else data[:half] + b"\0" * (len(data) - half))
    # ImageMagick декодирует такой JPEG с предупреждением и кодом 0 — низ картинки серый.
    assert subprocess.run([_MAGICK, str(path), "info:"], capture_output=True).returncode == 0
    assert "FFD9" in raster_integrity_problem(path)


@_needs_magick
def test_jpeg_with_data_after_the_end_marker_is_intact(tmp_path):
    path = _raster(tmp_path / "x.jpg")
    path.write_bytes(path.read_bytes() + b"\0" * 4096)  # дополнение после EOI
    assert raster_integrity_problem(path) is None


@_needs_magick
def test_truncated_and_zero_filled_png_are_caught(tmp_path):
    path = _raster(tmp_path / "x.png")
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2])
    assert raster_integrity_problem(path).startswith("PNG обрезан")
    path.write_bytes(data[: len(data) // 2] + b"\0" * (len(data) - len(data) // 2))
    assert raster_integrity_problem(path) is not None


@_needs_magick
def test_tiff_strip_beyond_the_end_of_file_is_caught(tmp_path):
    from PIL import Image

    path = tmp_path / "x.tif"
    # Pillow пишет каталог в начало файла: после обрезки он цел, ImageMagick -ping читает.
    Image.new("CMYK", (300, 200), (10, 20, 30, 0)).save(path, dpi=(300, 300))
    data = path.read_bytes()
    path.write_bytes(data[: len(data) - 1000])
    assert raster_integrity_problem(path).startswith("TIFF обрезан")


def test_unknown_files_are_not_judged(tmp_path):
    assert raster_integrity_problem(_write(tmp_path / "x.tif", b"not an image")) is None
    assert raster_integrity_problem(tmp_path / "missing.jpg") is None


def test_pdf_content_failure_rules():
    repaired = "PDF required structural repair while opening"
    page = "Page 1 cannot be inspected: code=8: could not parse color space (10 0 R)"
    assert pdf_content_failure(["PDF cannot be opened: Failed to open file"]).startswith("PDF cannot")
    assert pdf_content_failure([repaired, page]) == f"{repaired}; {page}"
    assert pdf_content_failure([repaired, "PDF contains no pages"]) is not None
    # Восстановленный, но читаемый PDF и страница без восстановления — не битые.
    assert pdf_content_failure([repaired]) is None
    assert pdf_content_failure([page]) is None
    assert pdf_content_failure([]) is None


@_needs_magick
def test_truncated_jpeg_order_is_broken_at_inspection(tmp_path):
    source = tmp_path / "05_NP_Glam10_350_mel_(90x50)_4-0_T100_(1-777)-face.jpg"
    _raster(source, "-quality", "95")
    data = source.read_bytes()
    source.write_bytes(data[: len(data) // 2])
    order = _scan(tmp_path)[0]
    check = order.files[0]
    assert check.errors == [BROKEN_FILE_MESSAGE]
    assert "FFD9" in check.broken["detail"]
