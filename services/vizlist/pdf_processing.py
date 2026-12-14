"""Проверка рабочих копий PDF для Визлиста. Разметка существует только на JPEG."""

from __future__ import annotations

import tempfile
import logging
import subprocess
from pathlib import Path

from PIL import Image

from config.profiles import get_profile
from core.pdf_worker import inspect_pdf
from core.preview_generator import PREVIEW_FULL_MAX_PIXELS, fold_layout_for_image, generate_preview
from processing.side_rotation import SQUARE, orientation, plan_side_rotation
from server.settings import DEFAULT_PDF_RESIZE_PROFILE
from services.callas.client import CallasClient
from services.callas.errors import CallasError
from services.callas.merger import make_callas_pdf_merger
from services.callas.page_rotate import CallasPdfRotator, PdfRotateError
from services.fold_layout import fold_overlay
from services.postpress import normalize_postpress

logger = logging.getLogger(__name__)
PROFILE = get_profile("offset")
Size = tuple[float, float]


class InvalidPdf(Exception):
    """Причина блокировки передачи, которую можно показать оператору."""


def _sizes(path: Path, expected_count: int) -> list[Size]:
    info = inspect_pdf(path, scope="geometry")
    if info.page_count and info.page_count != expected_count:
        raise InvalidPdf(
            f"{path.name}: страниц {info.page_count}, ожидалось {expected_count}."
        )
    if info.errors or len(info.pages) != expected_count:
        raise InvalidPdf(f"Не удалось прочитать PDF {path.name}. Проверьте файл.")
    return [
        (p.height_mm, p.width_mm) if p.rotation % 180 else (p.width_mm, p.height_mm)
        for p in info.pages
    ]


def _close(actual: Size, expected: Size, tolerance: float = PROFILE.size_tolerance_mm) -> bool:
    # Учитываем погрешность перевода координат MediaBox из пунктов PDF.
    return all(abs(a - b) <= tolerance + 0.0001 for a, b in zip(actual, expected))


def _merge(
    item: dict, paths: list[Path], work: Path, client: CallasClient | None, trim: Size
) -> tuple[Path, list[Size], str]:
    sizes = [_sizes(path, 1)[0] for path in paths]
    if client is None:
        raise InvalidPdf("Для объединения сторон требуется подключение к Callas.")
    label = str(item.get("order_id", "vizlist"))
    plan = plan_side_rotation(*sizes, trim, degrees=item.get("side_rotate_degrees", 90))
    message = ""
    if plan:
        index = 0 if plan["side"] == "face" else 1
        target = work / "rotated.pdf"
        rotate = CallasPdfRotator(client, item.get("callas_pdf_resize_profile") or DEFAULT_PDF_RESIZE_PROFILE)
        rotate(paths[index], target, {1: plan["degrees"]}, label)
        paths[index] = target
        sizes[index] = sizes[index][::-1]
        side = "Лицо повёрнуто" if index == 0 else "Оборот повёрнут"
        message = f"{side} автоматически на {plan['degrees']:+d}°. Проверьте ориентацию."

    output = work / "merged.pdf"
    make_callas_pdf_merger(client)(paths, output, label)
    result = _sizes(output, 2)
    if not all(_close(a, b, 0.1) for a, b in zip(result, sizes)):
        raise InvalidPdf("После объединения изменились размеры страниц. Проверьте результат Callas.")
    return output, result, message


def _preview(pdf: Path, work: Path, number: int, size: Size, trim: Size, overlay: dict | None) -> bool:
    """Рендер MediaBox в отдельном процессе, обрез и линии сгиба поверх копии."""
    dpi = PREVIEW_FULL_MAX_PIXELS * 25.4 / max(size)
    rendered = subprocess.run(
        [
            "gs", "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-dAutoRotatePages=/None",
            "-sDEVICE=png16m", "-dTextAlphaBits=4", "-dGraphicsAlphaBits=4",
            f"-dFirstPage={number}", f"-dLastPage={number}", f"-r{dpi:.6f}",
            "-sOutputFile=%stdout", "-f", str(pdf),
        ],
        capture_output=True, check=True, timeout=90,
    )
    with tempfile.TemporaryDirectory(dir=work, prefix="preview-") as directory:
        scratch = Path(directory)
        source = scratch / "page.png"
        source.write_bytes(rendered.stdout)
        with Image.open(source) as image:
            image.save(work / f"{number}-plain.jpg", quality=95, subsampling=0)
            w, h = image.size
        if (size[0] > size[1]) != (trim[0] > trim[1]):
            trim = trim[::-1]
        if overlay:
            overlay = {**overlay, "trim_mm": trim, "side": "face" if number == 1 else "back"}
        generate_preview(
            input_path=str(source),
            output_preview_path=str(work / f"{number}-thumb.jpg"),
            full_preview_path=str(work / f"{number}.jpg"),
            dpi=dpi, w_px=w, h_px=h,
            safe_zone_mm=PROFILE.safe_zone_mm,
            fold_overlay=overlay,
            scratch_dir=scratch,
        )
        return fold_layout_for_image(overlay, w, h, dpi, PROFILE.safe_zone_mm) is not None


def process(item: dict, work: Path, client: CallasClient | None) -> dict:
    """Один готовый PDF либо две локальные копии в порядке Face, Back."""
    result = {"status": "error", "message": "", "rotated": False, "pages": [], "output": ""}
    try:
        work.mkdir(parents=True, exist_ok=True)
        paths = [Path(path).absolute() for path in item["paths"]]
        trim = (float(item["width_mm"]), float(item["height_mm"]))
        front, back = map(int, item["colors"].split("-"))
        if not 1 <= front <= 6 or not 0 <= back <= 6:
            raise InvalidPdf("Поддерживается от одной до шести красок на лице и до шести на обороте.")
        if len(paths) == 1:
            output = paths[0]
            sizes = _sizes(output, 2 if back else 1)
        elif len(paths) == 2 and back:
            output, sizes, result["message"] = _merge(item, paths, work, client, trim)
            result["rotated"] = bool(result["message"])
        else:
            raise InvalidPdf("Количество файлов не соответствует сторонности заказа.")

        expected = PROFILE.expected_size_mm(item["filename"], *trim)
        postpress = item.get("postpress")
        overlay = fold_overlay(normalize_postpress(postpress) if isinstance(postpress, str) else postpress)
        for number, size in enumerate(sizes, start=1):
            result["fold_guides"] = _preview(output, work, number, size, trim, overlay)
            result["pages"].append({"width_mm": round(size[0], 2), "height_mm": round(size[1], 2)})

        directions = {orientation(*size) for size in sizes} - {SQUARE}
        if len(directions) > 1:
            raise InvalidPdf("Лицо и оборот имеют разную ориентацию. Исправьте исходный PDF.")
        messages = []
        for number, size in enumerate(sizes, start=1):
            if not (_close(size, expected) or _close(size, expected[::-1])):
                messages.append(
                    f"Страница {number}: {size[0]:.2f}×{size[1]:.2f} мм, "
                    f"ожидается {expected[0]:g}×{expected[1]:g} мм."
                )
        if len(sizes) == 2 and not _close(*sizes):
            messages.append("Размеры лица и оборота различаются.")
        result.update(
            status="size" if messages else "ready",
            message=" ".join(filter(None, [result["message"], *messages])),
            output=str(output.absolute()),
        )
    except (InvalidPdf, PdfRotateError, CallasError) as exc:
        result["message"] = str(exc)
    except (subprocess.SubprocessError, FileNotFoundError) as exc:
        logger.warning("vizlist.preview_failed type=%s", type(exc).__name__)
        result["message"] = "Не удалось создать превью. Проверьте PDF и доступность Ghostscript и ImageMagick."
    except Exception as exc:
        logger.warning("vizlist.processing_failed type=%s", type(exc).__name__)
        result["message"] = "Не удалось обработать PDF. Проверьте файлы и соединение с Callas."
    return result
