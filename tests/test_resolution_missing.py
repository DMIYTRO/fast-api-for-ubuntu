"""Растр без физического разрешения в файле (заказ 26316564).

JPEG 1254×1254 px с JFIF ``units=0, density 1:1``: ImageMagick подставляет 72 DPI, и по нему
получались «размер 442.4×442.4 мм» и «разрешение 72 DPI» — обе цифры выдуманы. Теперь такой
файл — одна ошибка ``resolution_missing`` (пиксели вместо мм), без DPI и выдуманного размера.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from config.profiles import DEFAULT_PROFILE
from core.inspector import inspect_file, inspect_file_full, resolution_is_specified
from processing.batch_processor import BatchProcessor
from processing.models import FileCheck
from services.dto import file_check_to_dto
from services.forced_print import HARD_CODES
from services.issue_groups import normalize_local_message
from services.return_suggestions import suggest_return_reasons
from core.return_reasons import load_return_reasons

needs_magick = pytest.mark.skipif(not shutil.which("magick"), reason="нужен ImageMagick")


def _make(path: Path, *args: str) -> Path:
    subprocess.run(["magick", "-size", "100x100", "xc:red", *args, str(path)], check=True)
    return path


@pytest.mark.parametrize(
    "units, res, expected",
    [
        ("Undefined", 72.0, False),  # JFIF 1:1, PNG без pHYs
        ("Undefined", 1.0, False),
        ("PixelsPerInch", 72.0, True),  # 72 DPI указаны явно
        ("PixelsPerInch", 300.0, True),
        ("PixelsPerCentimeter", 28.346, True),
        ("Undefined", 300.0, True),  # плотность без единиц, но не заглушка
    ],
)
def test_resolution_is_specified(units, res, expected):
    assert resolution_is_specified(units, res, res) is expected


@needs_magick
@pytest.mark.parametrize(
    "name, args, specified",
    [
        ("jfif_aspect_only.jpg", ("-units", "Undefined", "-density", "1x1"), False),
        ("no_density.png", ("-strip",), False),
        ("explicit_72.jpg", ("-units", "PixelsPerInch", "-density", "72"), True),
        ("dpi_300.jpg", ("-units", "PixelsPerInch", "-density", "300"), True),
    ],
)
def test_inspector_flags_files_without_resolution(tmp_path, name, args, specified):
    path = _make(tmp_path / name, *args)
    assert inspect_file(str(path)).resolution_specified is specified
    assert inspect_file_full(str(path)).resolution_specified is specified


# --- проверка заказа ----------------------------------------------------------


def _raster(*, specified: bool, px=(1254, 1254), dpi=72.0) -> FileCheck:
    check = FileCheck(path=Path("02_KS_(150x150)_4-0_(32141-26316564)-face.jpeg"))
    check.parsed = SimpleNamespace(
        customer_id="32141", order_id="26316564", width_mm=150.0, height_mm=150.0,
        front_colors=4, back_colors=0, side="face",
    )
    check.width_px, check.height_px = px
    check.dpi = check.dpi_x = check.dpi_y = dpi
    check.actual_width_mm = check.actual_height_mm = round(px[0] / dpi * 25.4, 1)
    check.colorspace = "CMYK"
    check.resolution_specified = specified
    return check


def _validate(check: FileCheck) -> FileCheck:
    BatchProcessor(Path("in"), Path("out"), profile=DEFAULT_PROFILE, correction_policy="auto")._validate_file(check)
    return check


def test_file_without_resolution_gets_one_error_without_invented_numbers():
    check = _validate(_raster(specified=False))

    assert len(check.errors) == 1
    message = check.errors[0]
    assert message == (
        "в файле не указано разрешение (DPI): размер ≈159.3x159.3 мм (1254x1254 px при 200 DPI); "
        "ожидается 154.0x154.0 мм — пришлите макет нужного размера"
    )
    assert "442" not in message and "72" not in message
    assert check.assumed_dpi == 200.0
    assert check.resample_decision == "reject"
    assert check.needs_resample is False and check.size_fix is None
    assert not check.passed


def test_file_with_real_72_dpi_keeps_both_old_errors():
    check = _validate(_raster(specified=True))

    assert any(error.startswith("размер 442.4x442.4 мм") for error in check.errors)
    assert any(error.startswith("разрешение 72.0x72.0 DPI") for error in check.errors)


def test_message_is_a_known_hard_code():
    code, _label = normalize_local_message(_validate(_raster(specified=False)).errors[0])
    assert code == "resolution_missing"
    assert code in HARD_CODES


# --- DTO -----------------------------------------------------------------------


def test_dto_hides_placeholder_size_and_dpi():
    dto = file_check_to_dto(_validate(_raster(specified=False)))

    assert dto["resolution_specified"] is False
    assert dto["width_px"] == dto["height_px"] == 1254
    assert dto["assumed_dpi"] == 200.0 and dto["assumed_size_mm"] == [159.3, 159.3]
    for key in ("actual_width_mm", "actual_height_mm", "dpi", "dpi_x", "dpi_y"):
        assert dto[key] is None


def test_dto_of_an_ordinary_raster_is_unchanged():
    dto = file_check_to_dto(_validate(_raster(specified=True, px=(1819, 1819), dpi=300.0)))

    assert "resolution_specified" not in dto
    assert dto["dpi_x"] == 300.0 and dto["actual_width_mm"] == 154.0


# --- подсказки причин возврата ----------------------------------------------


def _suggestions(check: FileCheck):
    return suggest_return_reasons(
        {"order_id": "26316564", "errors": [], "files": [{"name": check.path.name, "errors": check.errors, "expected_mm": [154.0, 154.0]}]},
        load_return_reasons(),
    )


def test_file_without_resolution_preselects_size_mismatch_only():
    items = _suggestions(_validate(_raster(specified=False)))

    assert [item["signal"] for item in items] == ["size_mismatch"]
    assert items[0]["text"].startswith("Розмір макета не збігається з оформленим")
    assert items[0]["confidence"] == "high" and items[0]["preselect"] is True
    assert "размер ≈159.3x159.3 мм, ожидается 154x154 мм" in items[0]["evidence"]
    assert "442" not in items[0]["evidence"] and "72" not in items[0]["evidence"]


def test_rejected_size_beyond_correction_is_preselected():
    """Размер за пределами коррекции (26362200) отмечается сам, как и растр без DPI."""
    check = _validate(_raster(specified=True))
    items = {item["signal"]: item for item in _suggestions(check)}

    assert items["size_mismatch"]["preselect"] is True
    assert items["size_mismatch"]["confidence"] == "high"


def test_message_without_pixels_still_classified():
    from processing.profile_rules import resolution_missing_message

    message = resolution_missing_message(None, None, (154.0, 154.0), 200.0)
    assert message.startswith("в файле не указано разрешение (DPI): размер в пикселях не определён")
    assert normalize_local_message(message)[0] == "resolution_missing"
