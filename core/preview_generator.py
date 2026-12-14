"""Ядро визуальной разметки и генерации превью изображений."""

import json
import logging
import os
import shutil
import tempfile
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from core.fold_geometry import SUPPORTED_FOLD_TYPES, FoldSpec, SheetLayout, sheet_layout
from core.preview_cache import (
    fold_base_meta_path,
    fold_base_path,
    jpeg_output_arguments,
    normalize_preview_format,
    preview_format_for_path,
    preview_work_dir,
)
from core.share_tempdir import share_temp_dir
from core.tool_runner import run_command


# A single compact preview is used by both the operator workspace and history.
PREVIEW_MAX_PIXELS = 480
PREVIEW_FULL_MAX_PIXELS = 1800
FOLD_BASE_META_VERSION = 1

logger = logging.getLogger("image_magic.preview")


def _optional_float_pair(value: object) -> tuple[float, float] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        value = (value.get("width_mm", value.get("width")), value.get("height_mm", value.get("height")))
    items = tuple(float(item) for item in value)  # type: ignore[union-attr]
    if len(items) != 2:
        raise ValueError("trim_mm must have two values")
    return items[0], items[1]


@dataclass(frozen=True)
class FoldOverlay:
    """Fold-guide settings for a single preview side.

    ``axis`` ``None`` means automatic (the lines divide the long side of the
    trim).  ``trim_mm`` is the finished (trim) format in any orientation;
    ``None`` means the whole picture.  ``lines_mm`` are operator positions in
    mm from the face trim edge along the axis.  ``draw=False`` (or an
    unconfirmed/unsupported type) keeps the ordinary frames but still marks
    the order as folded, so the editor base is saved.  ``span_mm`` is kept
    only for compatibility with stored overlays and is ignored.
    """

    fold_type: str
    count: int
    confirmed: bool = False
    side: str = "face"
    axis: str | None = None
    span_mm: float | None = None
    trim_mm: tuple[float, float] | None = None
    lines_mm: tuple[float, ...] | None = None
    back_mirrored: bool = True
    draw: bool = True

    @classmethod
    def from_value(cls, value: "FoldOverlay | Mapping[str, object] | None") -> "FoldOverlay | None":
        """Any overlay value of a folded order; ``None`` only without a fold."""
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            return None
        try:
            raw_count = value.get("count", value.get("fold_count", 0))
            lines = value.get("lines_mm")
            axis = value.get("axis")
            return cls(
                fold_type=str(value.get("type", value.get("fold_type", "")) or ""),
                count=int(raw_count) if raw_count is not None else 0,
                confirmed=bool(value.get("confirmed", False)),
                side=str(value.get("side", "face") or "face"),
                axis=str(axis) if axis is not None else None,
                span_mm=None,
                trim_mm=_optional_float_pair(value.get("trim_mm")),
                lines_mm=(
                    tuple(float(item) for item in lines)  # type: ignore[union-attr]
                    if lines is not None
                    else None
                ),
                back_mirrored=bool(value.get("back_mirrored", True)),
                draw=bool(value.get("draw", True)),
            )
        except (TypeError, ValueError):
            logger.warning("preview.fold_overlay_invalid value=%r", dict(value))
            return cls(fold_type="unknown", count=0, draw=False)

    def spec(self) -> FoldSpec | None:
        """Validated geometry spec, or ``None`` when the guides must not be drawn."""
        if not (self.confirmed and self.draw) or self.fold_type not in SUPPORTED_FOLD_TYPES:
            return None
        try:
            return FoldSpec(
                fold_type=self.fold_type,
                count=self.count,
                axis=self.axis,
                lines_mm=self.lines_mm,
                back_mirrored=self.back_mirrored,
            )
        except ValueError as exc:
            logger.warning("preview.fold_spec_invalid type=%s error=%s", self.fold_type, exc)
            return None

    @property
    def drawable(self) -> bool:
        return self.spec() is not None

    def to_dict(self) -> dict[str, object]:
        return {
            "type": self.fold_type,
            "count": self.count,
            "confirmed": self.confirmed,
            "side": self.side,
            "axis": self.axis,
            "trim_mm": list(self.trim_mm) if self.trim_mm is not None else None,
            "lines_mm": list(self.lines_mm) if self.lines_mm is not None else None,
            "back_mirrored": self.back_mirrored,
            "draw": self.draw,
        }


def fold_layout_for_image(
    overlay: FoldOverlay | Mapping[str, object] | None,
    w_px: int,
    h_px: int,
    dpi: float,
    safe_zone_mm: float = 4.0,
) -> SheetLayout | None:
    """Fold layout (mm) of one picture, or ``None`` when no guides are drawn."""
    resolved = FoldOverlay.from_value(overlay)
    if resolved is None:
        return None
    spec = resolved.spec()
    if spec is None or not dpi or dpi <= 0 or w_px <= 0 or h_px <= 0:
        return None
    sheet = (w_px / dpi * 25.4, h_px / dpi * 25.4)
    try:
        return sheet_layout(sheet, resolved.trim_mm, spec, resolved.side, safe_zone_mm)
    except ValueError as exc:
        logger.warning("preview.fold_layout_failed side=%s error=%s", resolved.side, exc)
        return None


def _markup_arguments(
    w_px: int,
    h_px: int,
    dpi: float,
    safe_zone_mm: float,
    line_mm: float,
    overlay: FoldOverlay | None,
) -> tuple[list[str], SheetLayout | None]:
    """ImageMagick drawing options: fold guides when drawable, else the frames."""
    px_per_mm = dpi / 25.4
    border_px = max(1, round(line_mm * px_per_mm))
    layout = fold_layout_for_image(overlay, w_px, h_px, dpi, safe_zone_mm) if overlay else None
    if layout is not None:
        scale_x = w_px / layout.sheet_mm[0]
        scale_y = h_px / layout.sheet_mm[1]
        # Fold guides intentionally replace, rather than supplement, the old
        # cut/safe-zone frames.
        args = [
            "-stroke", "#00ff00",
            "-strokewidth", str(max(1, round(border_px * 0.5))),
            "-fill", "none",
        ]
        for x0, y0, x1, y1 in layout.safe_boxes_mm:
            args.extend([
                "-draw",
                f"rectangle {x0 * scale_x:.2f},{y0 * scale_y:.2f} "
                f"{x1 * scale_x:.2f},{y1 * scale_y:.2f}",
            ])
        args.extend([
            "-stroke", "#ff00ff",
            "-strokewidth", str(max(2, border_px)),
            "-fill", "none",
        ])
        for position in layout.lines_mm:
            if layout.axis == "width":
                x = position * scale_x
                args.extend(["-draw", f"line {x:.2f},0 {x:.2f},{h_px}"])
            else:
                y = position * scale_y
                args.extend(["-draw", f"line 0,{y:.2f} {w_px},{y:.2f}"])
        return args, layout

    safe_px = round(safe_zone_mm * px_per_mm)
    half_b = border_px / 2.0
    return [
        "-stroke", "#28a745",
        "-strokewidth", str(border_px),
        "-fill", "none",
        "-draw", f"rectangle {half_b},{half_b} {w_px - half_b},{h_px - half_b}",
        "-stroke", "#dc3545",
        "-strokewidth", str(max(2, round(border_px * 0.4))),
        "-fill", "none",
        "-draw", f"rectangle {safe_px},{safe_px} {w_px - safe_px},{h_px - safe_px}",
    ], None


def _magick_env(scratch: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["TMPDIR"] = str(scratch)
    env["MAGICK_TMPDIR"] = str(scratch)
    env["MAGICK_TEMPORARY_PATH"] = str(scratch)
    return env


def _temp_target(target: Path) -> Path:
    """Hidden temp file beside ``target`` with the same suffix (format)."""
    return target.with_name(f".{target.stem}.tmp-{uuid.uuid4().hex[:12]}{target.suffix}")


def _render_atomic(command: list[str], target: Path, env: dict[str, str]) -> None:
    """Run ``command + [temp]`` and move the result over ``target`` atomically."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = _temp_target(target)
    try:
        run_command([*command, str(temp)], check=True, env=env)
        os.replace(temp, target)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _write_json_atomic(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex[:12]}")
    try:
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _scaled_size(w_px: int, h_px: int, limit: int) -> tuple[int, int]:
    """Size after ImageMagick ``-resize {limit}x{limit}>`` (never enlarges)."""
    longest = max(w_px, h_px)
    if longest <= limit:
        return w_px, h_px
    scale = limit / longest
    return max(1, int(w_px * scale + 0.5)), max(1, int(h_px * scale + 0.5))


def read_fold_base(preview_path: str | Path) -> dict[str, object] | None:
    """Sidecar of a preview's editor base, or ``None`` when there is no base."""
    meta_path = fold_base_meta_path(preview_path)
    base_path = fold_base_path(preview_path)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or not base_path.is_file():
        return None
    return meta


def _base_meta(
    *,
    preview_path: Path,
    full_preview_path: str | None,
    output_format: str,
    w_px: int,
    h_px: int,
    dpi: float,
    source_w_px: int,
    source_h_px: int,
    source_dpi: float,
    safe_zone_mm: float,
    line_mm: float,
    overlay: FoldOverlay,
    layout: SheetLayout | None,
) -> dict[str, object]:
    return {
        "version": FOLD_BASE_META_VERSION,
        "sheet_mm": [round(w_px / dpi * 25.4, 3), round(h_px / dpi * 25.4, 3)],
        "dpi": dpi,
        "width_px": w_px,
        "height_px": h_px,
        "source_dpi": source_dpi,
        "source_width_px": source_w_px,
        "source_height_px": source_h_px,
        "safe_zone_mm": safe_zone_mm,
        "line_mm": line_mm,
        "side": "back" if overlay.side.casefold() == "back" else "face",
        "trim_mm": list(overlay.trim_mm) if overlay.trim_mm is not None else None,
        "preview_format": output_format,
        "preview_path": str(preview_path),
        "full_preview_path": full_preview_path,
        "fold": overlay.to_dict(),
        "layout": layout.to_dict() if layout is not None else None,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def generate_preview(
    input_path: str,
    output_preview_path: str,
    dpi: float,
    w_px: int,
    h_px: int,
    safe_zone_mm: float = 4.0,
    bleed_mm: float = 1.0,
    fold_overlay: FoldOverlay | Mapping[str, object] | None = None,
    full_preview_path: str | None = None,
    preview_format: str | None = None,
    jpeg_quality: int | None = None,
    *,
    scratch_dir: Path | None = None,
) -> str:
    """Render a preview with either regular frames or confirmed fold guides.

    The output format follows the suffix of ``output_preview_path`` (``.jpg`` /
    ``.jpeg`` -> JPEG, anything else -> PNG as before).  Callers choose the
    suffix with ``core.preview_cache.preview_extension()``.  ``preview_format``
    (``'jpeg'`` | ``'png'``) is an optional assertion: when given and the suffix
    disagrees, ``ValueError`` is raised instead of silently writing a mislabeled
    file.  JPEG uses quality ``jpeg_quality`` (default 95 or
    ``IMAGE_MAGIC_PREVIEW_JPEG_QUALITY``), 4:4:4 sampling and a white background.
    """
    output_format = preview_format_for_path(output_preview_path) or "png"
    if preview_format is not None and normalize_preview_format(preview_format) != output_format:
        raise ValueError(
            f"Формат превью {preview_format!r} не совпадает с расширением {output_preview_path!r}."
        )
    if full_preview_path and (preview_format_for_path(full_preview_path) or "png") != output_format:
        raise ValueError(
            "Миниатюра и детальное превью должны иметь одинаковый формат: "
            f"{output_preview_path!r}, {full_preview_path!r}."
        )
    magick_cmd = shutil.which("magick")
    if not magick_cmd:
        raise FileNotFoundError("Утилита ImageMagick (`magick`) не найдена в системе.")

    os.makedirs(os.path.dirname(os.path.abspath(output_preview_path)), exist_ok=True)

    overlay = FoldOverlay.from_value(fold_overlay)
    output_options = jpeg_output_arguments(jpeg_quality) if output_format == "jpeg" else []
    if Path(input_path).suffix.lower() in (".tif", ".tiff") and not input_path.endswith("]"):
        # Слоёный TIFF Photoshop ImageMagick читает как кадр на слой и пишет
        # «_preview-0 … -19» вместо одного превью (заказ 26321058, 03.12): берём
        # только первый кадр — сведённое изображение.
        input_path = f"{input_path}[0]"
    # Vizlist works on isolated local copies outside the main input share.
    work_root = scratch_dir if scratch_dir is not None else preview_work_dir(Path(output_preview_path))
    with tempfile.TemporaryDirectory(prefix="magick-preview_", dir=work_root) as temp_scratch:
        env = _magick_env(Path(temp_scratch))
        source, src_w, src_h, src_dpi = input_path, w_px, h_px, dpi
        base: Path | None = None
        if overlay is not None:
            # A folded order keeps an unmarked base so the guides can be
            # redrawn later; the previews are then drawn from that base.
            base = _save_fold_base(
                magick_cmd, input_path, Path(output_preview_path), output_options, env
            )
            if base is not None:
                src_w, src_h = _scaled_size(w_px, h_px, PREVIEW_FULL_MAX_PIXELS)
                src_dpi = dpi * src_w / w_px if w_px else dpi
                source = str(base)
        markup, layout = _markup_arguments(src_w, src_h, src_dpi, safe_zone_mm, bleed_mm, overlay)
        if base is not None and overlay is not None:
            try:
                _write_json_atomic(
                    fold_base_meta_path(output_preview_path),
                    _base_meta(
                        preview_path=Path(output_preview_path),
                        full_preview_path=full_preview_path,
                        output_format=output_format,
                        w_px=src_w,
                        h_px=src_h,
                        dpi=src_dpi,
                        source_w_px=w_px,
                        source_h_px=h_px,
                        source_dpi=dpi,
                        safe_zone_mm=safe_zone_mm,
                        line_mm=bleed_mm,
                        overlay=overlay,
                        layout=layout,
                    ),
                )
            except Exception as exc:  # the preview itself must still be produced
                logger.warning(
                    "preview.fold_base_meta_failed preview=%s error=%s", output_preview_path, exc
                )
        cmd = [magick_cmd, source, *markup]
        # Keep the old output path as the compact, API-compatible rendition.
        thumbnail_cmd = [
            *cmd, "-resize", f"{PREVIEW_MAX_PIXELS}x{PREVIEW_MAX_PIXELS}>",
            *output_options, output_preview_path,
        ]
        run_command(thumbnail_cmd, check=True, env=env)
        if full_preview_path:
            full_target = Path(full_preview_path)
            full_target.parent.mkdir(parents=True, exist_ok=True)
            full_cmd = [
                *cmd,
                "-resize",
                f"{PREVIEW_FULL_MAX_PIXELS}x{PREVIEW_FULL_MAX_PIXELS}>",
                *output_options,
                str(full_target),
            ]
            run_command(full_cmd, check=True, env=env)
    return output_preview_path


def _save_fold_base(
    magick_cmd: str,
    input_path: str,
    preview_path: Path,
    output_options: list[str],
    env: dict[str, str],
) -> Path | None:
    """Write the unmarked editor base; ``None`` (logged) when that fails."""
    target = fold_base_path(preview_path)
    try:
        _render_atomic(
            [
                magick_cmd, input_path,
                "-resize", f"{PREVIEW_FULL_MAX_PIXELS}x{PREVIEW_FULL_MAX_PIXELS}>",
                *output_options,
            ],
            target,
            env,
        )
        return target
    except Exception as exc:
        logger.warning("preview.fold_base_failed preview=%s error=%s", preview_path, exc)
        return None


def rebake_fold_preview(
    preview_path: str | Path,
    overlay: FoldOverlay | Mapping[str, object] | None,
    jpeg_quality: int | None = None,
) -> bool:
    """Redraw a preview (thumbnail and detailed rendition) from its fold base.

    The side always comes from the base sidecar; the trim format from
    ``overlay.trim_mm`` or, when absent, from the sidecar.  ``overlay``
    ``None`` / ``draw=False`` / an unsupported type gives the ordinary
    cut/safe-zone frames.  Every file is replaced atomically.  Returns
    ``False`` when the preview has no base.
    """
    preview = Path(preview_path)
    meta = read_fold_base(preview)
    if meta is None:
        return False
    magick_cmd = shutil.which("magick")
    if not magick_cmd:
        raise FileNotFoundError("Утилита ImageMagick (`magick`) не найдена в системе.")
    side = str(meta.get("side") or "face")
    stored_trim = meta.get("trim_mm")
    resolved = FoldOverlay.from_value(overlay)
    if resolved is None:
        resolved = FoldOverlay(fold_type="", count=0, draw=False)
    trim = resolved.trim_mm or (_optional_float_pair(stored_trim) if stored_trim else None)
    resolved = replace(resolved, side=side, trim_mm=trim)

    w_px, h_px = int(meta["width_px"]), int(meta["height_px"])  # type: ignore[arg-type]
    dpi = float(meta["dpi"])  # type: ignore[arg-type]
    safe_zone_mm = float(meta.get("safe_zone_mm", 4.0))  # type: ignore[arg-type]
    line_mm = float(meta.get("line_mm", 1.0))  # type: ignore[arg-type]
    output_format = preview_format_for_path(preview) or "png"
    output_options = jpeg_output_arguments(jpeg_quality) if output_format == "jpeg" else []
    markup, layout = _markup_arguments(w_px, h_px, dpi, safe_zone_mm, line_mm, resolved)
    cmd = [magick_cmd, str(fold_base_path(preview)), *markup]
    full_value = meta.get("full_preview_path")
    with share_temp_dir(prefix=".preview_fold_", dir=preview_work_dir(preview)) as temp_scratch:
        env = _magick_env(Path(temp_scratch))
        _render_atomic(
            [*cmd, "-resize", f"{PREVIEW_MAX_PIXELS}x{PREVIEW_MAX_PIXELS}>", *output_options],
            preview,
            env,
        )
        if full_value:
            _render_atomic(
                [
                    *cmd, "-resize",
                    f"{PREVIEW_FULL_MAX_PIXELS}x{PREVIEW_FULL_MAX_PIXELS}>",
                    *output_options,
                ],
                Path(str(full_value)),
                env,
            )
    meta.update({
        "trim_mm": list(trim) if trim is not None else None,
        "fold": resolved.to_dict(),
        "layout": layout.to_dict() if layout is not None else None,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })
    _write_json_atomic(fold_base_meta_path(preview), meta)
    return True
