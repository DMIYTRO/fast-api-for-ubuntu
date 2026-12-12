"""Разрешение изображений PDF: матрица, градиентные «лесенки», невидимые, снятие 1150."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pymupdf
import pytest

from config.check_policies import POLICY_BASIC, POLICY_FULL
from core.pdf_inspector import inspect_pdf
from processing.batch_processor import BatchProcessor
from processing.models import FileCheck, ParsedFilename
from services.check_policy import apply_check_policy, restore_pre_policy
from services.pdf_revision_validation import validate_pdf_revision
from services.resolution_relief import relief_data, relief_for_pdf, relief_reason
from tests.test_pdf_batch_validation import _processor

PAGE_W, PAGE_H = 300.0, 400.0
RAMP_MATRIX = "100 20 -30 150 100 100"
ORDER_FILE = Path(
    "/mnt/shared/inputFolders/01_KS(K)_(SRA3)_Bezlam_300_whiteBack_300_(434x314)_4-0_L264_T132_(274-26294257)_1.pdf"
)


def _pdf_with_content(path: Path, content: bytes, *, xobjects: dict[str, int] | None = None) -> Path:
    document = pymupdf.open()
    page = document.new_page(width=PAGE_W, height=PAGE_H)
    stream = document.get_new_xref()
    document.update_object(stream, "<<>>")
    document.update_stream(stream, content)
    document.xref_set_key(page.xref, "Contents", f"{stream} 0 R")
    if xobjects:
        refs = " ".join(f"/{name} {xref} 0 R" for name, xref in xobjects.items())
        document.xref_set_key(page.xref, "Resources", f"<</XObject<<{refs}>>>>")
    document.save(str(path))
    document.close()
    return path


def ramp_pdf(path: Path, matrix: str = RAMP_MATRIX) -> Path:
    data = bytes(range(256)) * 4
    content = f"q {matrix} cm BI /W 256 /H 1 /CS /CMYK /BPC 8 ID ".encode() + data + b" EI Q\n"
    return _pdf_with_content(path, content)


def raster_pdf(path: Path, *, px: int, rect: tuple[float, float, float, float], rotate: int = 0) -> Path:
    document = pymupdf.open()
    page = document.new_page(width=PAGE_W, height=PAGE_H)
    pixmap = pymupdf.Pixmap(pymupdf.csCMYK, pymupdf.IRect(0, 0, px, px), False)
    pixmap.clear_with(40)
    page.insert_image(pymupdf.Rect(*rect), pixmap=pixmap, rotate=rotate)
    document.save(str(path))
    document.close()
    return path


def only_image(path: Path):
    inspection = inspect_pdf(path)
    (image,) = inspection.pages[0].images
    return inspection, image


def check_of(tmp_path: Path, pdf: Path) -> FileCheck:
    target = tmp_path / "job_(100x50)_4-0_(1-207).pdf"
    target.write_bytes(pdf.read_bytes())
    check = FileCheck(path=target, parsed=ParsedFilename("1", "207", 100.0, 50.0, 4, 0, ""))
    _processor(tmp_path)._inspect_pdf_file(check)
    return check


def dpi_errors(check: FileCheck) -> list[str]:
    return [e for e in check.errors if "effective DPI" in e]


# --- inspector -------------------------------------------------------------


def test_ramp_is_kept_in_inspection_but_flagged(tmp_path):
    _, image = only_image(ramp_pdf(tmp_path / "ramp.pdf"))
    assert image.is_gradient_ramp and image.visible
    assert not image.counts_for_resolution
    assert (image.width_px, image.height_px) == (256, 1)
    assert image.colorspace_name  # цвет по-прежнему проверяется


def test_ramp_gives_no_dpi_error(tmp_path):
    check = check_of(tmp_path, ramp_pdf(tmp_path / "ramp.pdf"))
    assert dpi_errors(check) == []
    assert check.dpi is None  # лесенка не участвует и в итоговом dpi


def test_ramp_does_not_hide_a_real_low_dpi_image_next_to_it(tmp_path):
    ramp = ramp_pdf(tmp_path / "ramp.pdf")
    # добавить настоящую картинку 100 ppi на ту же страницу
    with pymupdf.open(str(ramp)) as document:
        pixmap = pymupdf.Pixmap(pymupdf.csCMYK, pymupdf.IRect(0, 0, 417, 417), False)
        pixmap.clear_with(10)
        document[0].insert_image(pymupdf.Rect(0, 0, 300, 300), pixmap=pixmap)
        document.save(str(tmp_path / "both.pdf"))
    check = check_of(tmp_path, tmp_path / "both.pdf")
    assert len(dpi_errors(check)) == 1 and "100.1" in dpi_errors(check)[0]


def test_rotated_90_image_uses_matrix_not_bbox(tmp_path):
    # 2481×3508-подобная геометрия: 300 ppi, повёрнута на 90°, рамка перепутана осями.
    width_pt, height_pt = 144.0, 72.0  # 600 × 300 px при 300 ppi → 200 px на сторону для квадрата
    path = _pdf_with_content(tmp_path / "rot.pdf", b"")
    with pymupdf.open(str(path)) as document:
        pixmap = pymupdf.Pixmap(pymupdf.csCMYK, pymupdf.IRect(0, 0, 600, 300), False)
        pixmap.clear_with(30)
        document[0].insert_image(pymupdf.Rect(10, 10, 10 + height_pt, 10 + width_pt), pixmap=pixmap, rotate=90)
        document.save(str(tmp_path / "rot2.pdf"))
    _, image = only_image(tmp_path / "rot2.pdf")
    assert image.effective_dpi_x == pytest.approx(300.0, rel=1e-3)
    assert image.effective_dpi_y == pytest.approx(300.0, rel=1e-3)
    assert dpi_errors(check_of(tmp_path, tmp_path / "rot2.pdf")) == []


def test_real_100_ppi_image_still_fails_with_unchanged_message(tmp_path):
    pdf = raster_pdf(tmp_path / "low.pdf", px=417, rect=(0, 0, 300, 300))
    errors = dpi_errors(check_of(tmp_path, pdf))
    assert errors == ["PDF страница 1: effective DPI 100.1; требуется не менее 250"]


def test_small_low_dpi_image_is_not_an_error(tmp_path):
    # 200×200 pt = 33% страницы: меньше порога 60% — не ошибка.
    pdf = raster_pdf(tmp_path / "small.pdf", px=278, rect=(0, 0, 200, 200))
    assert dpi_errors(check_of(tmp_path, pdf)) == []


def test_full_page_low_dpi_image_is_always_an_error(tmp_path):
    pdf = raster_pdf(tmp_path / "full.pdf", px=100, rect=(0, 0, 300, 400))
    assert len(dpi_errors(check_of(tmp_path, pdf))) == 1


def test_image_fully_off_page_is_not_checked(tmp_path):
    pdf = raster_pdf(tmp_path / "off.pdf", px=50, rect=(400, 500, 472, 572))
    _, image = only_image(pdf)
    assert not image.visible
    assert dpi_errors(check_of(tmp_path, pdf)) == []


def test_partially_visible_image_is_still_checked(tmp_path):
    pdf = raster_pdf(tmp_path / "edge.pdf", px=50, rect=(0, 100, 400, 550))
    _, image = only_image(pdf)
    assert image.visible
    assert len(dpi_errors(check_of(tmp_path, pdf))) == 1


def test_revision_validation_skips_ramp_and_offpage(tmp_path):
    for name, pdf in (
        ("ramp", ramp_pdf(tmp_path / "r.pdf")),
        ("off", raster_pdf(tmp_path / "o.pdf", px=50, rect=(400, 500, 472, 572))),
    ):
        inspection = validate_pdf_revision(pdf, {"files": []}, "digital")
        assert not [e for e in inspection.errors if "effective DPI" in e], name
    low = validate_pdf_revision(raster_pdf(tmp_path / "l.pdf", px=100, rect=(0, 0, 72, 72)), {"files": []}, "digital")
    assert not any("effective DPI" in e for e in low.errors)
    large = validate_pdf_revision(raster_pdf(tmp_path / "big.pdf", px=100, rect=(0, 0, 300, 300)), {}, "digital")
    assert any("effective DPI" in e for e in large.errors)


@pytest.mark.skipif(not ORDER_FILE.is_file(), reason="production order file not available")
def test_real_order_26294257_has_no_dpi_errors(tmp_path):
    assert dpi_errors(check_of(tmp_path, ORDER_FILE)) == []


# --- PitStop 1150 relief ---------------------------------------------------


def location(page_pdf_bbox, page=1):
    x0, y0, x1, y1 = page_pdf_bbox
    return {"page": page, "bbox": {"min_x": x0, "min_y": y0, "max_x": x1, "max_y": y1}, "units": "pt"}


def pitstop_dto(issue_locations, occurrences=None, action_id="1150"):
    counts = {"errors": 1, "warnings": 0, "critical_failures": 0, "noncritical_failures": 0,
              "fixes": 0, "informations": 0, "signoffs": 0}
    return {
        "execution_status": "completed",
        "verdict": "error",
        "counts": counts,
        "issues": [{
            "severity": "error",
            "action_id": action_id,
            "message": "Image resolution is 158 x 0 ppi - color or grayscale image is less than 275 ppi",
            "occurrences": len(issue_locations) if occurrences is None else occurrences,
            "locations": issue_locations,
        }],
    }


def pdf_box_of(image):
    left, top, right, bottom = image.bbox
    return (left, PAGE_H - bottom, right, PAGE_H - top)


@pytest.fixture
def ramp_data(tmp_path):
    inspection, image = only_image(ramp_pdf(tmp_path / "ramp.pdf"))
    return relief_data(inspection, 250.0), pdf_box_of(image)


@pytest.mark.parametrize("policy", [POLICY_FULL, POLICY_BASIC])
def test_relief_demotes_ramp_finding_and_recomputes_verdict(ramp_data, policy):
    data, box = ramp_data
    shifted = tuple(v + 0.6 for v in box)  # в пределах допуска 1 pt
    result = apply_check_policy(pitstop_dto([location(shifted)]), policy, data)
    issue = result["issues"][0]
    assert issue["severity"] == "information"
    assert issue["policy_demoted"] is True and issue["policy_original_severity"] == "error"
    assert issue["resolution_relief"] == "gradient_ramp"
    assert result["counts"]["errors"] == 0 and result["counts"]["informations"] == 1
    assert result["verdict"] != "error"
    assert result["counts_before_policy"]["errors"] == 1 and result["verdict_before_policy"] == "error"


def test_relief_without_data_changes_nothing(ramp_data):
    _, box = ramp_data
    result = apply_check_policy(pitstop_dto([location(box)]), POLICY_FULL, None)
    assert result["issues"][0]["severity"] == "error" and result["verdict"] == "error"


def test_unmatched_location_keeps_severity(ramp_data):
    data, box = ramp_data
    far = (box[0] + 50, box[1], box[2] + 50, box[3])
    result = apply_check_policy(pitstop_dto([location(box), location(far)]), POLICY_FULL, data)
    assert result["issues"][0]["severity"] == "error"
    assert "resolution_relief" not in result["issues"][0]


def test_wrong_page_does_not_match(ramp_data):
    data, box = ramp_data
    assert relief_reason(pitstop_dto([location(box, page=2)])["issues"][0], data) is None


def test_more_occurrences_than_locations_keeps_severity(ramp_data):
    data, box = ramp_data
    result = apply_check_policy(pitstop_dto([location(box)], occurrences=120), POLICY_FULL, data)
    assert result["issues"][0]["severity"] == "error" and result["verdict"] == "error"


def test_other_action_is_not_relieved(ramp_data):
    data, box = ramp_data
    result = apply_check_policy(pitstop_dto([location(box)], action_id="1148"), POLICY_FULL, data)
    assert result["issues"][0]["severity"] == "error"


def test_restore_pre_policy_undoes_relief(ramp_data):
    data, box = ramp_data
    raw = pitstop_dto([location(box)])
    relieved = apply_check_policy(raw, POLICY_FULL, data)
    restored = restore_pre_policy(relieved)
    assert restored["issues"][0]["severity"] == "error"
    assert "resolution_relief" not in restored["issues"][0]
    assert restored["counts"]["errors"] == 1 and restored["verdict"] == "error"
    # повторное применение идемпотентно
    again = apply_check_policy(relieved, POLICY_FULL, data)
    assert again["counts"] == relieved["counts"] and again["verdict"] == relieved["verdict"]
    assert deepcopy(raw)["issues"][0]["severity"] == "error"  # вход не меняется


def test_image_above_min_dpi_by_matrix_is_relieved_but_low_is_not(tmp_path):
    good, good_image = only_image(raster_pdf(tmp_path / "g.pdf", px=300, rect=(0, 0, 72, 72)))  # 300 ppi
    low, low_image = only_image(raster_pdf(tmp_path / "l.pdf", px=260, rect=(0, 0, 72, 72)))  # 260 ppi, >=250
    bad, bad_image = only_image(raster_pdf(tmp_path / "b.pdf", px=100, rect=(0, 0, 300, 300)))
    assert relief_reason(pitstop_dto([location(pdf_box_of(good_image))])["issues"][0], relief_data(good, 250.0)) == "above_min_dpi"
    assert relief_reason(pitstop_dto([location(pdf_box_of(low_image))])["issues"][0], relief_data(low, 250.0)) == "above_min_dpi"
    assert relief_reason(pitstop_dto([location(pdf_box_of(bad_image))])["issues"][0], relief_data(bad, 250.0)) is None


def test_relief_for_pdf_reads_the_file_and_survives_failure(tmp_path):
    pdf = ramp_pdf(tmp_path / "ramp.pdf")
    data = relief_for_pdf(pdf, 250.0)
    assert data is not None and data.images[0].reason == "gradient_ramp"
    assert relief_for_pdf(tmp_path / "missing.pdf", 250.0) is None


def test_rotated_page_is_not_matched(tmp_path):
    pdf = ramp_pdf(tmp_path / "ramp.pdf")
    with pymupdf.open(str(pdf)) as document:
        document[0].set_rotation(90)
        document.save(str(tmp_path / "rot.pdf"))
    assert relief_data(inspect_pdf(tmp_path / "rot.pdf"), 250.0) is None


def covered_pdf(path: Path, visible_width: float) -> Path:
    with pymupdf.open() as doc:
        page = doc.new_page(width=300, height=400)
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 80), False)
        pix.clear_with(64)
        ref = page.insert_image(page.rect, pixmap=pix)
        doc.xref_set_key(ref, "ColorSpace", "/DeviceRGB")
        page.draw_rect((visible_width, 0, 300, 400), color=None, fill=(1, 1, 1))
        doc.save(path)
    return path


@pytest.mark.parametrize("width,allowed", [(30, True), (177, True), (183, False), (295, False)])
def test_visible_area_consistent_across_checks(tmp_path, width, allowed):
    path = covered_pdf(tmp_path / "covered.pdf", width)
    before = path.read_bytes()
    check = check_of(tmp_path, path)
    assert bool(dpi_errors(check)) is not allowed
    assert any("RGB" in w for w in check.warnings)
    revision = validate_pdf_revision(path, {}, "digital")
    assert any("effective DPI" in e for e in revision.errors) is not allowed
    issue = pitstop_dto([location(pdf_box_of(revision.pages[0].images[0]))])["issues"][0]
    assert relief_reason(issue, relief_data(revision, 250)) == ("small_visible_area" if allowed else None)
    assert path.read_bytes() == before


def test_exact_sixty_percent_and_union_of_tiles(tmp_path):
    path = tmp_path / "tiles.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=300, height=400)
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 30, 40), False)
        pix.clear_with(80)
        for x in (0, 90):
            page.insert_image((x, 0, x + 90, 400), pixmap=pix, keep_proportion=False)
        doc.save(path)
        page.insert_image((180, 0, 270, 400), pixmap=pix, keep_proportion=False)
        doc.save(tmp_path / "more.pdf")
    assert not dpi_errors(check_of(tmp_path, path))
    assert len(dpi_errors(check_of(tmp_path, tmp_path / "more.pdf"))) == 3


def test_unavailable_renderer_keeps_error(tmp_path, monkeypatch):
    path = covered_pdf(tmp_path / "covered.pdf", 15)

    def fail(*args, **kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr("core.pdf_dpi_visibility.subprocess.run", fail)
    assert dpi_errors(check_of(tmp_path, path))


@pytest.mark.parametrize("width,allowed", [(10, True), (90, False)])
def test_soft_mask_visibility(tmp_path, width, allowed):
    path = tmp_path / "masked.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=300, height=400)
        rgba = bytes([0, 0, 0, 255]) * width + bytes(4 * (100 - width))
        pix = pymupdf.Pixmap(pymupdf.csRGB, 100, 100, rgba * 100, True)
        page.insert_image(page.rect, stream=pix.tobytes("png"), keep_proportion=False)
        doc.save(path)
    assert bool(dpi_errors(check_of(tmp_path, path))) is not allowed


def test_small_image_with_different_cropbox(tmp_path):
    source = raster_pdf(tmp_path / "source.pdf", px=50, rect=(60, 60, 132, 132))
    path = tmp_path / "cropped.pdf"
    with pymupdf.open(source) as doc:
        doc[0].set_cropbox(pymupdf.Rect(50, 50, 250, 350))
        doc.save(path)
    assert not dpi_errors(check_of(tmp_path, path))


def test_clip_path_reduces_visible_footprint(tmp_path):
    source = raster_pdf(tmp_path / "source.pdf", px=50, rect=(0, 0, 300, 300))
    path = tmp_path / "clipped.pdf"
    with pymupdf.open(source) as doc:
        stream = doc[0].get_contents()[0]
        doc.update_stream(stream, b"q 0 0 50 400 re W n\n" + doc.xref_stream(stream) + b"\nQ")
        doc.save(path)
    assert not dpi_errors(check_of(tmp_path, path))
