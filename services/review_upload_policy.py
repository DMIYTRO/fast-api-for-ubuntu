"""Identify content changes that qualify a printed PDF for Sborka review."""

from typing import Any

from .print_change_codes import ChangeCode, callas_codes


REVIEW_CODES = frozenset(ChangeCode) - {ChangeCode.EDIT_FOLD, ChangeCode.RESET_FOLD}
SIZE_ISSUES = {"size_mismatch", "pdf_page_size", "size_confirmation_required"}
ISSUES_BY_CHANGE = {
    ChangeCode.RGB_TO_CMYK: {"pdf_rgb_raster", "colorspace_not_allowed"},
    ChangeCode.CALLAS_CORRECT_SIZE: SIZE_ISSUES,
    ChangeCode.ADD_BLEED: SIZE_ISSUES,
    ChangeCode.REVEAL_BLEED: SIZE_ISSUES,
    ChangeCode.SCALE: SIZE_ISSUES,
    ChangeCode.STRETCH_PDF: SIZE_ISSUES,
    ChangeCode.CROP: SIZE_ISSUES,
    ChangeCode.ADD_WHITE_MARGINS: SIZE_ISSUES,
    ChangeCode.CHANGE_PDF_PAGE_BOX: SIZE_ISSUES,
    ChangeCode.ROTATE_SIDE: {"orientation_mismatch", "side_rotated"},
    ChangeCode.FLATTEN_TIFF_LAYERS: {"tiff_layers"},
    ChangeCode.FLATTEN_TRANSPARENCY: {"tiff_alpha", "tiff_transparency_flattened"},
    ChangeCode.REMOVE_CLIPPING: {"action:2079"},
    ChangeCode.REDUCE_TAC: {"action:1153"},
}


def has_manual_fix(order: dict[str, Any]) -> bool:
    """A replacement revision supersedes any decisions about the original files."""
    if "current_pdf_manual_fix" in order:
        return order["current_pdf_manual_fix"] is True
    for file in order.get("files") or ():
        fix = file.get("callas_source_fix") or {}
        if fix.get("status") == "accepted" and not fix.get("auto"):
            return True
        if file.get("resample_confirmed") is True and any(
            action.get("kind") == "size_correction"
            for action in file.get("processing_actions") or ()
        ):
            return True
    return False


def review_change_codes(codes: list[int]) -> list[int]:
    return sorted(set(codes).intersection(REVIEW_CODES))


def review_issue_codes(order: dict[str, Any], codes: list[int] | set[int]) -> list[str]:
    """Link actual findings to matching corrections, without inferring an error from a fix."""
    findings = {
        item.get("code")
        for item in order.get("issue_groups") or ()
        if isinstance(item, dict)
    }
    prepress = order.get("prepress") or {}
    issues: set[str] = set()
    for file in order.get("files") or ():
        fix = file.get("callas_source_fix") or {}
        if fix.get("status") == "accepted" and callas_codes(fix.get("plan"), fix).intersection(codes):
            issues.update(fix.get("review_issue_codes") or ())
    for code in review_change_codes(list(codes)):
        issues.update(findings & ISSUES_BY_CHANGE.get(code, set()))
    if ChangeCode.FONTS_TO_OUTLINES in codes and (prepress.get("fonts") or {}).get("count"):
        issues.add("prepress:fonts")
    if ChangeCode.DOWNSAMPLE_PDF_IMAGES in codes and (prepress.get("high_ppi") or {}).get("count"):
        issues.add("prepress:high_ppi")
    return sorted(issues)
