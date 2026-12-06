"""Stable codes for changes embodied in a printed order."""

from enum import IntEnum
from typing import Any


class ChangeCode(IntEnum):
    RGB_TO_CMYK = 101
    REMOVE_PDF_ICC = 102
    REMOVE_RASTER_ICC = 103
    BLACK_TO_RICH = 104
    REDUCE_TAC = 105

    CALLAS_CORRECT_SIZE = 201
    ADD_BLEED = 202
    REVEAL_BLEED = 203
    SCALE = 204
    STRETCH_PDF = 205
    CROP = 206
    ADD_WHITE_MARGINS = 207
    CHANGE_PDF_PAGE_BOX = 208

    ROTATE_FOR_SIZE = 301
    ROTATE_SIDE = 302

    DOWNSAMPLE_RASTER = 401
    DOWNSAMPLE_PDF_IMAGES = 402

    FONTS_TO_OUTLINES = 501
    REMOVE_CLIPPING = 502

    FLATTEN_TIFF_LAYERS = 601
    FLATTEN_TRANSPARENCY = 602
    REPAIR_TIFF = 603
    USE_TIFF_COMPOSITE = 604

    EDIT_FOLD = 701
    RESET_FOLD = 702


CALLAS_CODES = {
    "size_correction": ChangeCode.CALLAS_CORRECT_SIZE,
    "black_to_rich": ChangeCode.BLACK_TO_RICH,
    "reduce_tac": ChangeCode.REDUCE_TAC,
    "downsample_images": ChangeCode.DOWNSAMPLE_PDF_IMAGES,
    "fonts_to_outlines": ChangeCode.FONTS_TO_OUTLINES,
    "remove_clipping": ChangeCode.REMOVE_CLIPPING,
}

FILE_ACTION_CODES = {
    "strip_icc": ChangeCode.REMOVE_RASTER_ICC,
    "side_rotation": ChangeCode.ROTATE_SIDE,
    "dpi_downsample": ChangeCode.DOWNSAMPLE_RASTER,
    "repair_tiff": ChangeCode.REPAIR_TIFF,
}


def color_codes(conversion: dict[str, Any] | None) -> set[int]:
    conversion = conversion or {}
    if conversion.get("status") != "converted":
        return set()
    codes = set()
    if conversion.get("reason") == "rgb" or conversion.get("from") == "RGB":
        codes.add(ChangeCode.RGB_TO_CMYK)
    if conversion.get("icc_removed") is True:
        codes.add(ChangeCode.REMOVE_PDF_ICC)
    return codes


def callas_codes(plan: str | None, summary: dict[str, Any]) -> set[int]:
    codes = set(summary.get("raster_change_codes") or ())
    if plan in CALLAS_CODES:
        code = CALLAS_CODES[plan]
        if plan == "size_correction" and summary.get("bleed_only") is True:
            code = ChangeCode.ADD_BLEED
        codes.add(code)
    if summary.get("rgb_converted"):
        codes.add(ChangeCode.RGB_TO_CMYK)
        if summary["rgb_converted"].get("icc_removed"):
            codes.add(ChangeCode.REMOVE_PDF_ICC)
    return codes


def callas_state_codes(state: dict[str, Any] | None) -> set[int]:
    state = state or {}
    plan = state.get("plan")
    return callas_codes(plan.get("key") if isinstance(plan, dict) else plan, state.get("summary") or {})


def _size_codes(action: dict[str, Any], file: dict[str, Any]) -> set[int]:
    codes = set()
    if action.get("rotation_degrees"):
        codes.add(ChangeCode.ROTATE_FOR_SIZE)
    for page in action.get("pages") or [action]:
        method = page.get("method") or (file.get("size_fix") or {}).get("method")
        if method == "reveal":
            codes.add(ChangeCode.REVEAL_BLEED)
            continue
        if method == "stretch":
            codes.add(ChangeCode.STRETCH_PDF)
        elif method in {"fill", "shrink"} or (not method and action.get("target_dpi")):
            scale = page.get("scale", file.get("resample_scale"))
            scales = scale if isinstance(scale, (list, tuple)) else [scale]
            if any(value is not None and abs(value - 1) > 0.00001 for value in scales):
                codes.add(ChangeCode.SCALE)
        crop = page.get("crop_mm", file.get("resample_crop_mm")) or ()
        if any(value > 0 for value in crop):
            codes.add(ChangeCode.CROP)
        if method == "canvas":
            if action.get("pages"):
                if any(page.get("enlarge_mm") or ()):
                    codes.add(ChangeCode.CHANGE_PDF_PAGE_BOX)
                continue
            before = [file.get("actual_width_mm"), file.get("actual_height_mm")]
            target = action.get("target_mm") or ()
            enlarge = page.get("enlarge_mm")
            if enlarge is None:
                enlarge = [new - old for old, new in zip(before, target) if old is not None]
            if any(value > 0 for value in enlarge):
                codes.add(ChangeCode.ADD_WHITE_MARGINS)
    return codes


def file_change_codes(file: dict[str, Any]) -> set[int]:
    codes = set()
    if file.get("tiff_flattened") is True:
        codes.add(ChangeCode.FLATTEN_TIFF_LAYERS)
    if file.get("transparency_flattened") is True:
        codes.add(ChangeCode.FLATTEN_TRANSPARENCY)
    fix = file.get("callas_source_fix") or {}
    if fix.get("status") == "accepted":
        codes.update(callas_codes(fix.get("plan"), fix))
    for action in file.get("processing_actions") or ():
        kind = action.get("kind")
        if kind == "size_correction":
            codes.update(_size_codes(action, file))
        elif kind in FILE_ACTION_CODES:
            codes.add(FILE_ACTION_CODES[kind])
    return codes


def pdf_change_codes(order: dict[str, Any]) -> set[int]:
    """Use the current revision's codes, falling back to persisted build facts."""
    existing = order.get("current_pdf_change_codes")
    if existing is not None:
        return set(existing)
    codes = color_codes(order.get("color_conversion"))
    for file in order.get("files") or ():
        codes.update(file_change_codes(file))
    return codes


def printed_change_codes(order: dict[str, Any]) -> list[int]:
    codes = pdf_change_codes(order)
    if order.get("fold_override"):
        codes.add(ChangeCode.EDIT_FOLD)
    elif order.get("fold_layout_version"):
        codes.add(ChangeCode.RESET_FOLD)
    return sorted(map(int, codes))
