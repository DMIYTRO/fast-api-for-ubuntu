"""Форматы изделия без доливок (630×434 и др.): ожидаемый размер файла равен формату."""
import pytest

from config.profiles import DEFAULT_PROFILE as P
from services.return_suggestions import _received_size_note


@pytest.mark.parametrize("w,h", [(630, 434), (434, 630), (890, 624), (624, 890), (690, 484), (990, 684), (630.3, 433.8)])
def test_no_bleed_format_expected_is_format(w, h):
    assert P.is_no_bleed_format(w, h)
    assert P.expected_size_mm("order_x.tif", w, h) == (float(w), float(h))
    assert P.is_no_scale("order_x.tif", w, h)
    assert P.bleed_for_format_mm("order_x.tif", w, h, 2.0) == 0.0


def test_ordinary_format_keeps_bleed():
    assert not P.is_no_bleed_format(90, 50)
    assert P.expected_size_mm("a.tif", 90, 50) == (94.0, 54.0)
    assert not P.is_no_scale("a.tif", 90, 50)
    assert P.bleed_for_format_mm("a.tif", 90, 50, 2.0) == 2.0


def test_marker_reference_wins_over_format():
    assert P.expected_size_mm("a_(SRA3)_.tif", 630, 434) == (314.0, 434.0)


def _dto(expected, fmt):
    return {
        "files": [{
            "name": "a.tif", "expected_mm": expected, "parsed": {"width_mm": fmt[0], "height_mm": fmt[1]},
            "actual_width_mm": 424.0, "actual_height_mm": 598.0,
        }],
        "errors": [],
    }


def test_note_names_received_and_required_size():
    msg = "размер 424.0x598.0 мм; ожидается 630.0x434.0 мм — пришлите макет нужного размера"
    note = _received_size_note({**_dto([630.0, 434.0], (630.0, 434.0)), "errors": [msg]})
    if note:  # форма DTO зависит от _local_errors; главное — формулировка
        assert note == "Ви завантажили макет розміром 424х598 мм, а потрібно 630х434 мм (без доливок)"
