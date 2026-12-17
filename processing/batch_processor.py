from collections import defaultdict, deque
from copy import deepcopy
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
import logging
import os
from pathlib import Path
import shutil
import threading
import uuid

import pymupdf
from PIL import Image
from types import MappingProxyType
from typing import TYPE_CHECKING, Callable, Collection, Mapping, Optional, Sequence

if TYPE_CHECKING:  # services.__init__ imports this module; avoid a cycle
    from services.callas import CallasClient

from core import stage_timing
from core.inspector import inspect_file, inspect_raster
from core.pdf_dpi_visibility import DPI_EPSILON, low_resolution_images, small_visible_area
from core.pdf_inspector import MAX_SUPPORTED_PAGES, pages_text
from core.pdf_worker import inspect_pdf
from core.pdf_exporter import convert_image_to_pdf
from core.preview_cache import preview_extension
from core.preview_generator import generate_preview
from core.preview_cache import full_preview_cache_path, preview_work_dir
from core.resampler import canvas_image, resample_image, rotate_image
from core.share_tempdir import share_temp_dir, sweep_stale_temp_dirs
from core.tiff_repair import readable_tiff
from core.tool_runner import run_command
from config.profiles import DEFAULT_PROFILE, PrePressProfile
from .resample_policy import (
    METHOD_CANVAS,
    ResampleDecision,
    analyze_canvas,
    analyze_resample,
    analyze_size_without_stretch,
    canvas_change_text,
    is_shrink,
)
from .pdf_resize_policy import (
    METHOD_FILL,
    METHOD_REVEAL,
    METHOD_SHRINK,
    METHOD_STRETCH,
    PdfResizeLimits,
    box_insets_mm,
    page_min_dpi,
    plan_pdf_page_resize,
    worst_plan,
)
from .profile_rules import (
    RESOLUTION_MISSING_REASON,
    evaluate_metadata_rules,
    resolution_missing_message,
)

from .filename_parser import parse_filename
from .side_rotation import (
    direction_text,
    normalize_degrees,
    orientation as side_orientation,
    plan_side_rotation,
)
from .models import FileCheck, OrderCheck, has_page_rule_violation, make_size_fix
from .broken_file import (
    BROKEN_FILE_MESSAGE,
    broken_info,
    failure_detail,
    file_is_present,
    is_content_read_failure,
    pdf_content_failure,
    pdf_open_failure,
    raster_integrity_problem,
)


logger = logging.getLogger("image_magic.callas")
# Сколько заказов одновременно ждут полей Callas при осмотре (см. iter_inspect_orders).
AUTO_BLEED_ORDER_WINDOW = 4

#: Папки результатов под входной папкой: не могут быть папкой исходников (``strict_source_dirs``).
RESERVED_FOLDER_NAMES = frozenset(
    name.casefold() for name in ("PDF", "Previews", "Troubles", "Processed", "output_report", "Cancelled", "Deleted")
)
#: Предупреждение: несведённая прозрачность TIFF сведена на белый фон (заказ 26264275).
TRANSPARENCY_FLATTENED_MESSAGE = (
    "TIFF с несведённой прозрачностью: прозрачность сведена на белый фон (ImageMagick); "
    "проверьте превью"
)
#: Ошибка заказа, отменённого в Sborka (orderinfo ``status`` 14): он не проверяется.
CANCELLED_ORDER_MESSAGE = "заказ отменён клиентом в Сборке: проверка не выполнялась"
DUPLICATE_NAME_ERROR_PREFIX = "файл с таким же именем"
SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".pdf"}
REJECTED_EXTENSIONS = {".psd", ".bmp", ".heic", ".heif"}


# --- Классификация проверок файла: геометрия или содержимое --------------------------
#
# После принятого исправления Callas, которое только дорисовало вылеты (``bleed_only``,
# ``services/callas_bleed.py``), файл проверяется дважды: исправленный PDF даёт
# ГЕОМЕТРИЮ (то, что меняет исправление: размер страницы, боксы, число страниц,
# поворот, решение по размеру, целостность печатаемого файла), исходник клиента —
# СОДЕРЖИМОЕ (то, что принадлежит макету: разрешение, цвет, альфа/слои/страницы
# растра, вес файла, цветность в имени). Так однопиксельные полосы вылета с ~13 dpi
# не дают ошибку разрешения, а настоящая проблема макета клиента — даёт.
# Каждая проверка ниже обязана иметь здесь запись (``_report`` падает на неизвестной).
SCOPE_GEOMETRY = "geometry"
SCOPE_CONTENT = "content"
ALL_SCOPES = frozenset({SCOPE_GEOMETRY, SCOPE_CONTENT})
#: Запас на ошибку float при сравнении размера с допуском (94.9 − 94.0 = 0.9000000000000057).
SIZE_EPSILON_MM = 1e-6

CHECK_SCOPES: Mapping[str, str] = MappingProxyType({
    # PDF
    "pdf_structure": SCOPE_GEOMETRY,  # не открывается/зашифрован/нет страниц: печатается исправленный файл
    "pdf_page_size": SCOPE_GEOMETRY,  # размер страницы не совпадает с форматом + вылеты
    "pdf_page_size_tolerance": SCOPE_GEOMETRY,  # отклонение размера в пределах допуска
    "pdf_rotation": SCOPE_GEOMETRY,  # недопустимый /Rotate
    "pdf_size_correction": SCOPE_GEOMETRY,  # решение по размеру QuickFix (_record_pdf_resize)
    "pdf_effective_dpi": SCOPE_CONTENT,  # effective DPI растров на странице
    "pdf_rgb_image": SCOPE_CONTENT,  # RGB-растр без ICC
    "pdf_unknown_colorspace": SCOPE_CONTENT,  # неизвестная цветовая модель растра
    # Растр (TIFF/JPEG/PNG)
    "raster_alpha": SCOPE_CONTENT,  # альфа-канал TIFF
    "raster_layers": SCOPE_CONTENT,  # несведённые слои без известного числа
    "raster_pages": SCOPE_CONTENT,  # многостраничный TIFF / несколько кадров
    "raster_size": SCOPE_GEOMETRY,  # решение по размеру (коррекция, поворот, уменьшение DPI)
    "raster_metadata": SCOPE_CONTENT,  # вес файла, цветовая модель, DPI (profile_rules)
    "color_mode": SCOPE_CONTENT,  # цветность в имени файла
})
# Поля FileCheck, которые описывают содержимое: при ``bleed_only`` берутся из исходника.
CONTENT_FIELDS = (
    "dpi", "dpi_x", "dpi_y", "width_px", "height_px", "colorspace", "actual_format",
    "has_alpha", "has_unflattened_layers", "channels", "tiff_page_count", "tiff_layer_count",
    "pdf_colorspaces", "pdf_min_dpi", "pdf_content_type",
)


def _accepted_fix_state(content_path: Path, source: Path) -> Mapping[str, object] | None:
    """``summary`` исправления Callas, лежащего рядом с ``content_path``, для ``source``."""
    import json

    try:
        state = json.loads((Path(content_path).parent / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) or (state.get("source") or {}).get("name") != Path(source).name:
        return None
    summary = state.get("summary")
    return summary if isinstance(summary, dict) else None


def _fix_is_bleed_only(fix: Mapping[str, object] | None) -> bool:
    return isinstance(fix, Mapping) and fix.get("bleed_only") is True


def _report(
    check: FileCheck, kind: str, level: str, message: str, scopes: Collection[str] = ALL_SCOPES
) -> None:
    """Записать находку ``kind`` (см. ``CHECK_SCOPES``), если её область проверяется."""
    if CHECK_SCOPES[kind] not in scopes:
        return
    (check.errors if level == "error" else check.warnings).append(message)


def _is_pdf_content(item: FileCheck) -> bool:
    """Содержимое файла — PDF (исходный PDF или принятое исправление растра/PDF)."""
    return item.input_path.suffix.lower() == ".pdf"


def _inspect_source_guarded(check: FileCheck, inspect: Callable[[FileCheck], None]) -> None:
    """Осмотреть исходник клиента; нечитаемый по содержимому файл — битый.

    Сбой чтения, который похож на битый файл (``processing/broken_file.py``), проверяется
    повторным осмотром того же файла: прошёл — берётся его результат (сбой был временным),
    снова не прочитан — файл помечается ``broken`` с ошибкой ``BROKEN_FILE_MESSAGE`` без
    командной строки. Прочие сбои остаются «не удалось прочитать файл: …», как раньше.
    """
    snapshot = deepcopy(check)

    def attempt(target: FileCheck) -> tuple[BaseException | None, str | None]:
        try:
            inspect(target)
        except Exception as exc:  # noqa: BLE001 — сбой одного файла не роняет осмотр
            return exc, None
        if target.content_path is not None:
            return None, None  # принятое исправление — не исходник клиента
        if _is_pdf_content(target):
            return None, pdf_content_failure(target.errors)
        # ImageMagick читает обрезанный JPEG/PNG с кодом 0 (низ картинки серый).
        return None, raster_integrity_problem(target.path)

    exc, pdf_failure = attempt(check)
    if exc is None and pdf_failure is None:
        return
    looks_broken = (
        (exc is not None and is_content_read_failure(exc)) or (exc is None and pdf_failure is not None)
    ) and file_is_present(check.path)
    if not looks_broken:
        if exc is not None:
            check.errors.append(f"не удалось прочитать файл: {exc}")
        return
    retry = deepcopy(snapshot)
    retry_exc, retry_pdf_failure = attempt(retry)
    if retry_exc is None and retry_pdf_failure is None:
        logger.warning(
            "file.read_retry_succeeded file=%s first_error=%s",
            check.path.name, failure_detail(exc if exc is not None else str(pdf_failure)),
        )
        check.__dict__.update(retry.__dict__)
        return
    still_broken = (
        (retry_exc is not None and is_content_read_failure(retry_exc))
        or (retry_exc is None and retry_pdf_failure is not None)
    ) and file_is_present(check.path)
    if not still_broken:
        check.__dict__.update(retry.__dict__)
        if retry_exc is not None:
            check.errors.append(f"не удалось прочитать файл: {retry_exc}")
        return
    final = retry_exc if retry_exc is not None else retry_pdf_failure
    detail = failure_detail(final if final is not None else "")
    # Частично прочитанные сведения не нужны: файл остаётся как до осмотра + ошибка.
    check.__dict__.update(deepcopy(snapshot).__dict__)
    check.errors.append(BROKEN_FILE_MESSAGE)
    check.broken = broken_info(detail)
    logger.error(
        "file.broken order_id=%s file=%s detail=%s",
        check.parsed.order_id if check.parsed else "-", check.path.name, detail,
    )


def _is_canvas_correction(item: FileCheck) -> bool:
    """Коррекция растра без масштабирования (белые поля / обрезка в исходном DPI).

    Уменьшение высокого DPI (``downsampled_from_dpi``) — не коррекция размера и идёт
    обычным ресемплингом.
    """
    return bool(
        item.canvas_correction
        and item.needs_resample
        and item.resample_target_mm
        and item.downsampled_from_dpi is None
        and not _is_pdf_content(item)
    )


def _read_raster_facts(check: FileCheck, scopes: Collection[str] = ALL_SCOPES) -> bool:
    """Сведения о растре (одна инспекция ImageMagick); ``False`` — дальше не проверять."""
    raster = inspect_raster(str(check.path))
    structure = raster.tiff
    if structure is not None:
        check.tiff_page_count = structure.page_count
        check.has_unflattened_layers = structure.has_unflattened_layers
        check.tiff_layer_count = structure.layer_count
        check.has_alpha = structure.has_alpha
        check.channels = structure.channels
        if structure.has_alpha:
            # Несведённая прозрачность (лишний канал TIFF) сводится на белый фон при
            # сборке PDF (_flatten_for_pdf): заказ не красный, оператор предупреждён.
            _report(check, "raster_alpha", "warning", TRANSPARENCY_FLATTENED_MESSAGE, scopes)
        if structure.has_unflattened_layers and not structure.layer_count:
            _report(check, "raster_layers", "error",
                    "TIFF содержит несведённые слои, но ImageMagick не смог "
                    "определить их число; требуется ручное решение", scopes)
        if structure.page_count > 1:
            _report(check, "raster_pages", "error",
                    f"TIFF содержит {structure.page_count} страниц; "
                    "разрешён только одностраничный файл", scopes)
    elif raster.frame_count != 1:
        _report(check, "raster_pages", "error",
                f"файл содержит {raster.frame_count} страниц/изображений; разрешён только одностраничный файл",
                scopes)
        return False
    meta = raster.metadata
    check.actual_width_mm = meta.width_mm
    check.actual_height_mm = meta.height_mm
    check.width_px = meta.width_px
    check.height_px = meta.height_px
    check.dpi = meta.dpi
    check.dpi_x = meta.dpi_x
    check.dpi_y = meta.dpi_y
    check.resolution_specified = meta.resolution_specified
    check.actual_format = meta.format.upper()
    check.colorspace = meta.colorspace
    check.size_mb = meta.size_mb
    return True


def _flatten_for_pdf(item: FileCheck, source_image_path: str, flat_path: Path):
    """Видимые слои и прозрачность TIFF, сведённые во временный файл, как при сборке заказа.

    Сначала слои (сохранённый композит Photoshop), затем несведённая прозрачность —
    на белый фон (``transparency_flattened``). Исходник не меняется.
    """
    flattened = None
    if item.has_unflattened_layers and item.tiff_layer_count:
        from core.tiff_flatten import flatten_visible_tiff

        flattened = flatten_visible_tiff(item.path, flat_path)
        source_image_path = str(flat_path)
    if item.has_alpha and item.path.suffix.lower() in {".tif", ".tiff"}:
        from core.tiff_flatten import flatten_tiff_transparency

        opaque_path = flat_path.with_name(f"{flat_path.stem}-opaque{flat_path.suffix}")
        flatten_tiff_transparency(Path(source_image_path), opaque_path, item.colorspace)
        item.transparency_flattened = True
        source_image_path = str(opaque_path)
    if item.path.suffix.lower() in {".tif", ".tiff"} and readable_tiff(item.path):
        item.processing_actions.append({"kind": "repair_tiff"})
    return source_image_path, flattened


def _record_flatten(item: FileCheck, flattened) -> None:
    if flattened is None:
        return
    item.tiff_flattened = True
    item.tiff_visible_layer_count = flattened.visible_layer_count
    item.tiff_hidden_layer_count = flattened.hidden_layer_count
    item.tiff_flatten_strategy = flattened.strategy


def _convert_raster_page(
    item: FileCheck, source_image_path: str, page_path: Path, dpi_arg: str | float, strip_icc_cmyk: bool
) -> None:
    """Растр → одностраничный PDF ImageMagick: то же DPI, без перевода цвета."""
    strip_icc = strip_icc_cmyk and (item.colorspace or "").upper() == "CMYK"
    convert_image_to_pdf(
        source_image_path,
        str(page_path),
        dpi=dpi_arg,
        compression="none",
        ignore_tiff_layers=item.tiff_layer_count == 1,
        strip_icc=strip_icc,
    )
    if strip_icc and _raster_has_icc(source_image_path):
        item.processing_actions.append({"kind": "strip_icc"})


def _raster_has_icc(path: str) -> bool:
    if Path(path).suffix.lower() in {".tif", ".tiff"}:
        path = readable_tiff(path) or path
    try:
        with Image.open(path) as image:
            return bool(image.info.get("icc_profile"))
    except (OSError, Image.DecompressionBombError):
        return False


def build_raster_source_pdf(source: Path | str, target: Path | str, *, strip_icc_cmyk: bool = False) -> FileCheck:
    """Одностраничный PDF из растра заказа — ровно как растр попадает в PDF заказа.

    Сведение видимых слоев TIFF, DPI файла по осям, без пересэмплирования и без
    перевода цвета (``strip_icc_cmyk`` — только снятие тега ICC у CMYK, как
    ``IMAGE_MAGIC_STRIP_ICC_CMYK``). Нужен исправлению Callas растрового исходника
    (``PDF/CallasFix/<имя>.source/source.pdf``). Исходный растр не меняется.
    """
    source_path = Path(source)
    target_path = Path(target)
    check = FileCheck(path=source_path)
    if not _read_raster_facts(check):
        raise ValueError(check.errors[-1] if check.errors else "растр не прочитан")
    if check.errors:
        raise ValueError("; ".join(check.errors))
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with share_temp_dir(prefix=".raster-pdf-", dir=target_path.parent) as temporary_dir:
        image_path, flattened = _flatten_for_pdf(
            check, str(source_path), Path(temporary_dir) / "flattened.tif"
        )
        _convert_raster_page(check, image_path, target_path, f"{check.dpi_x}x{check.dpi_y}", strip_icc_cmyk)
        _record_flatten(check, flattened)
    return check


CALLAS_RENDER_UNAVAILABLE_MESSAGE = (
    "Рендер PDF выполняется только через callas pdfToolbox, но callas не настроен: "
    "задайте IMAGE_MAGIC_CALLAS_URL и IMAGE_MAGIC_CALLAS_TOKEN и перезапустите сервис. "
    "Ghostscript для PDF больше не используется."
)


class CallasRenderUnavailableError(RuntimeError):
    """callas pdfToolbox не настроен, а рендер PDF без него запрещён."""

    def __init__(self, message: str = CALLAS_RENDER_UNAVAILABLE_MESSAGE) -> None:
        super().__init__(message)


@dataclass(frozen=True)
class _LogicalPageRef:
    """A page in the final PDF and the source page it must represent."""

    source: FileCheck
    source_page_index: int
    expected_side: str
    expected_width_mm: float
    expected_height_mm: float
    # Поворот стороны для совмещения с другой стороной (±90°; размеры выше — уже после него).
    side_rotation_degrees: int = 0


def _swap_if_rotated(size: tuple[float, float], degrees: int) -> tuple[float, float]:
    return (size[1], size[0]) if degrees % 180 else size


def _resized(item: FileCheck, page) -> tuple[float, float]:
    """Ожидаемый размер страницы PDF в итоговом файле: после QuickFix — целевой."""
    plan = item.pdf_resize_plans.get(page.page_number) if item.needs_resample else None
    if plan is not None:
        return plan.target_mm
    return (page.width_mm, page.height_mm)


def _final_page_size(item: FileCheck, page) -> tuple[float, float]:
    """Итоговый размер страницы PDF до поворота стороны: цель QuickFix (в т. ч. ещё не
    подтверждённая) или размер с учётом ``/Rotate``."""
    plan = item.pdf_resize_plans.get(page.page_number)
    if plan is not None:
        return tuple(plan.target_mm)
    if page.rotation in {90, 270}:
        return (page.height_mm, page.width_mm)
    return (page.width_mm, page.height_mm)


def _pdf_page_sizes_mm(pdf_path: Path, expected_pages: int) -> list[tuple[float, float]] | None:
    """Размеры страниц итогового PDF по боксам (как у исходника); ``None`` — не прочитан."""
    try:
        inspection = inspect_pdf(pdf_path, scope="geometry")
    except Exception:  # noqa: BLE001 — тогда размер берётся из контрольного рендера
        logger.warning("pdf.final_size_inspect_failed pdf=%s", Path(pdf_path).name, exc_info=True)
        return None
    if inspection.errors or len(inspection.pages) != expected_pages:
        return None
    return [(page.width_mm, page.height_mm) for page in inspection.pages]


def _logical_side(item: FileCheck) -> str:
    """Return the production side, including a side-less 4-0 PDF."""
    return item.parsed.side or "face"


CALLAS_MERGE_UNAVAILABLE_MESSAGE = (
    "Склейка PDF невозможна: callas pdfToolbox не настроен. "
    "Задайте IMAGE_MAGIC_CALLAS_URL (и общий ресурс IMAGE_MAGIC_CALLAS_SHARE) "
    "и перезапустите службу; локальная склейка PyMuPDF отключена."
)




class BatchProcessor:
    # Тестовый шов: клиент рендера, если callas_client не передан. В production None.
    default_render_client: "CallasClient | None" = None

    def __init__(
        self,
        input_dir: Path,
        output_dir: Path,
        size_extra_mm: float | None = None,
        tolerance_mm: float | None = None,
        min_dpi: float | None = None,
        *,
        profile: PrePressProfile = DEFAULT_PROFILE,
        callas_client: "CallasClient | None" = None,
        callas_merge: bool = False,
        callas_render: bool = False,
        strip_icc_cmyk: bool = False,
        pdf_merger: "Callable[[Sequence[Path], Path, str], None] | None" = None,
        pdf_color_converter: "Callable[[Path, Path, str], object] | None" = None,
        pdf_prepress_checker: "Callable[..., dict[str, object]] | None" = None,
        correction_policy: str = "auto",
        pdf_resizer: "Callable[[Path, Path, dict[int, tuple[float, float]], float, str], object] | None" = None,
        auto_bleed: "Callable[[FileCheck, BatchProcessor], FileCheck | None] | None" = None,
        auto_bleed_max_concurrent: int = 2,
        strict_source_dirs: "Sequence[str]" = (),
        side_auto_rotate: bool = True,
        side_rotate_degrees: int = 90,
        pdf_rotator: "Callable[[Path, Path, dict[int, int], str], object] | None" = None,
    ):
        # Стороны разной ориентации: одна поворачивается на ±90° при сборке
        # (processing/side_rotation.py, IMAGE_MAGIC_SIDE_AUTO_ROTATE_ENABLED и
        # IMAGE_MAGIC_SIDE_ROTATE_DEGREES); PDF — через callas (services/callas/page_rotate.py),
        # без ``pdf_rotator`` сторона-PDF не поворачивается (прежняя ошибка заказа).
        self.side_auto_rotate = bool(side_auto_rotate)
        self.side_rotate_degrees = normalize_degrees(side_rotate_degrees)
        self.pdf_rotator = pdf_rotator
        # Подпапки входной папки, которые проверяются полностью и просматриваются наравне
        # с корнем (config/check_policies.py); вложенные папки не сканируются.
        self.strict_source_dirs: tuple[str, ...] = tuple(strict_source_dirs)
        # Поля вылета Callas при осмотре файла (services/callas_auto_bleed.py): хук
        # возвращает новую проверку файла из принятого исправления или None. Только
        # при correction_policy == "auto"; None — шаг не выполняется (CLI, тесты).
        self.auto_bleed = auto_bleed
        # Папки, где брошенные временные папки уже убраны (``_sweep_temp_dirs``).
        self._swept_temp_roots: set[str] = set()
        self.auto_bleed_max_concurrent = auto_bleed_max_concurrent
        # "auto" — малые коррекции применяются сами (CLI, тесты); "ask" и "reject" —
        # любая коррекция размера требует решения оператора (подтверждение или отказ).
        self.correction_policy = correction_policy
        # Коррекция размера PDF QuickFix callas (services/callas/page_resize.py); None —
        # PDF не масштабируется, несовпадение размера остаётся ошибкой.
        self.pdf_resizer = pdf_resizer
        # Допечатные проверки итогового PDF (шрифты, ppi, плашка K100); None — не проверяем.
        self.pdf_prepress_checker = pdf_prepress_checker
        # Перевод RGB → CMYK итогового PDF через callas; None — не конвертируем.
        self.pdf_color_converter = pdf_color_converter
        # Только CMYK-растры: убираем тег ICCBased без пересчёта значений.
        self.strip_icc_cmyk = bool(strip_icc_cmyk)
        self.callas_client = callas_client
        # Склейка PDF всегда идёт через callas pdfToolbox. Флаг ``callas_merge``
        # оставлен только для совместимости вызовов и больше ни на что не влияет.
        del callas_merge
        if pdf_merger is None and callas_client is not None:
            from services.callas.merger import make_callas_pdf_merger

            pdf_merger = make_callas_pdf_merger(callas_client)
        self.pdf_merger = pdf_merger
        # Все рендеры PDF (контрольный и превью) идут только через callas;
        # флаг callas_render оставлен для совместимости и ничего не выбирает.
        del callas_render
        self.render_client = callas_client if callas_client is not None else self.default_render_client
        self.callas_render = self.render_client is not None
        self.input_dir = input_dir
        self.output_dir = output_dir
        self.profile = profile
        # Необязательные аргументы оставлены для совместимости и точечных тестов.
        self.size_extra_mm = profile.size_extra_mm if size_extra_mm is None else size_extra_mm
        self.tolerance_mm = profile.size_tolerance_mm if tolerance_mm is None else tolerance_mm
        self.min_dpi = profile.min_dpi if min_dpi is None else min_dpi
        self.unparsed: list[FileCheck] = []
        self.unsupported: list[FileCheck] = []
        self.scanned_order_count = 0
        # Unparsed/unsupported files go to Troubles once per run and target
        # folder, however many failed orders call copy_failed_to_troubles
        # (the adapter calls it once per order from pool threads).
        self._troubles_extras_lock = threading.Lock()
        self._troubles_extras_claimed: set[Path] = set()
        # Optional hook called with the sorted order ids once filenames are
        # parsed and grouped, before the slow per-order inspection starts;
        # ``file_names`` maps each order id to its source file names.
        self.on_orders_grouped: Callable[..., None] | None = None
        # Optional hook: order ids -> {order_id: info} of orders cancelled in Sborka.
        # Called once after grouping; such orders are yielded first, uninspected.
        self.cancelled_orders: Callable[[list[str]], Mapping[str, Mapping[str, object]]] | None = None

    @staticmethod
    def _preview_worker_count(item_count: int) -> int:
        """Return a bounded, operator-configurable preview concurrency level."""
        configured = os.environ.get("IMAGE_MAGIC_PREVIEW_WORKERS", "2")
        try:
            requested = int(configured)
        except ValueError:
            requested = 2
        return max(1, min(item_count, requested, os.cpu_count() or 1))

    def scan(self) -> list[Path]:
        """Исходные файлы: корень входной папки и папки полной проверки (``strict_source_dirs``).

        Подпапки просматриваются без вложенности; отсутствующую папку из
        ``strict_source_dirs`` создаём (сбой создания не роняет проверку).
        """
        if not self.input_dir.is_dir():
            raise FileNotFoundError(f"Входная папка не найдена: {self.input_dir}")
        found = self._scan_folder(self.input_dir)
        for name in self.strict_source_dirs:
            if name.casefold() in RESERVED_FOLDER_NAMES:
                logger.warning("scan.strict_dir_reserved folder=%s", name)
                continue
            folder = self.input_dir / name
            try:
                folder.mkdir(exist_ok=True)
                found.extend(self._scan_folder(folder))
            except OSError as exc:
                logger.warning("scan.strict_dir_unavailable folder=%s error=%s", folder, exc)
        return sorted(found)

    @staticmethod
    def _scan_folder(folder: Path) -> list[Path]:
        wanted = SUPPORTED_EXTENSIONS | REJECTED_EXTENSIONS
        # os.scandir entries carry the file type from the directory listing, so
        # is_file() costs no extra stat per entry (matters on a network share);
        # the cheap suffix test runs first and spares even that for junk files.
        # Имена с точкой в начале — служебные (``.DS_Store``, ``._*`` macOS, временные
        # ``.imfetch-*.part`` «Получить заказ», services/order_fetch.py): не исходники.
        with os.scandir(folder) as entries:
            return [
                folder / entry.name
                for entry in entries
                if not entry.name.startswith(".")
                and Path(entry.name).suffix.lower() in wanted
                and entry.is_file()
            ]

    def source_folder_of(self, path: Path) -> str:
        """Подпапка входной папки, в которой лежит файл (``""`` — корень)."""
        return "" if path.parent == self.input_dir else path.parent.name

    @staticmethod
    def _flag_duplicate_names(checks: list[FileCheck]) -> None:
        """Файл с тем же именем в корне и в папке полной проверки — ошибка обоим.

        Иначе обе копии столкнулись бы по имени позже, в ``Processed`` и ``Troubles``.
        """
        by_name: dict[str, list[FileCheck]] = defaultdict(list)
        for check in checks:
            by_name[check.path.name.casefold()].append(check)
        for items in by_name.values():
            # Только копии из РАЗНЫХ папок: файлы одной папки сравнение не трогает.
            if len({item.source_folder for item in items}) < 2:
                continue
            for check in items:
                others = [item for item in items if item is not check]
                places = ", ".join(
                    f"папке {item.source_folder}" if item.source_folder else "корне входной папки"
                    for item in others
                )
                check.errors.append(
                    f"{DUPLICATE_NAME_ERROR_PREFIX} есть и в {places}: оставьте одну копию"
                )

    def inspect_orders(self) -> list[OrderCheck]:
        """Inspect all orders, preserving the legacy list-returning API."""
        return list(self.iter_inspect_orders())

    def iter_inspect_orders(self):
        """Yield validated orders as soon as each order has been inspected.

        Folder discovery and filename parsing are intentionally completed
        first: this preserves deterministic grouping, sorting, and the legacy
        ``unparsed``/``unsupported`` collections.  Expensive image inspection
        then proceeds in order, overlapping inspections with auto bleed
        corrections so callers can publish partial results.
        """
        grouped: dict[tuple[str, str], list[FileCheck]] = defaultdict(list)
        self.unparsed = []
        self.unsupported = []
        self.scanned_order_count = 0
        with self._troubles_extras_lock:
            self._troubles_extras_claimed = set()

        checks = [
            FileCheck(path=path, source_folder=self.source_folder_of(path))
            for path in self.scan()
        ]
        self._flag_duplicate_names(checks)
        for check in checks:
            path = check.path
            if path.suffix.lower() in REJECTED_EXTENSIONS:
                check.errors.append(
                    f"формат {path.suffix.lower().lstrip('.').upper()} исключён из обработки"
                )
                self.unsupported.append(check)
                continue
            try:
                check.parsed = parse_filename(path)
            except ValueError as exc:
                check.errors.append(str(exc))
                self.unparsed.append(check)
                continue
            grouped[(check.parsed.customer_id, check.parsed.order_id)].append(check)

        sorted_groups = sorted(grouped.items())
        self.scanned_order_count = len(sorted_groups)
        if self.on_orders_grouped is not None:
            try:
                file_names: dict[str, list[str]] = {}
                for (_c, oid), files in sorted_groups:
                    file_names.setdefault(oid, []).extend(item.path.name for item in files)
                self.on_orders_grouped(list(file_names), file_names=file_names)
            except Exception:
                logger.exception("orders_grouped hook failed")

        cancelled = self._cancelled_orders([oid for (_c, oid), _f in sorted_groups])
        if cancelled:
            # Отменённый в Sborka заказ не осматривается: выдаётся сразу, без проверки.
            remaining = []
            for (customer_id, order_id), files in sorted_groups:
                info = cancelled.get(order_id)
                if info is None:
                    remaining.append(((customer_id, order_id), files))
                    continue
                yield OrderCheck(
                    order_id=order_id,
                    customer_id=customer_id,
                    files=files,
                    errors=[CANCELLED_ORDER_MESSAGE],
                    sborka_cancelled=dict(info),
                )
            sorted_groups = remaining

        def finish(order_id: str, files: list[FileCheck]) -> OrderCheck:
            order = OrderCheck(
                order_id=order_id,
                customer_id=files[0].parsed.customer_id,
                files=files,
            )
            self._validate_order(order)
            self._skip_corrections_for_page_rule(order)
            return order

        def inspect(files: list[FileCheck]) -> None:
            for check in files:
                _inspect_source_guarded(check, self._inspect_source_file)

        if self.auto_bleed is None or self.correction_policy != "auto":
            for (_customer_id, order_id), files in sorted_groups:
                inspect(files)
                yield finish(order_id, files)
            return

        hook = self.auto_bleed

        def apply_auto_bleed(check: FileCheck) -> FileCheck:
            try:
                replacement = hook(check, self)
            except Exception:  # noqa: BLE001 — осмотр заказа не должен падать
                logger.exception("order.callas_auto_bleed_failed file=%s", check.path.name)
                return check
            return replacement if replacement is not None else check

        # Очередь на весь осмотр: файлы более ранних заказов попадают в пул первыми.
        # Пока выполняются исправления, основной поток осматривает следующие заказы.
        # Дополнительный поток перекрывает подготовку файлов с работой Callas;
        # общий семафор хука сохраняет настроенный лимит заданий Callas.
        window: deque[tuple[str, list[Future[FileCheck]]]] = deque()
        with ThreadPoolExecutor(
            max_workers=self.auto_bleed_max_concurrent + 1, thread_name_prefix="callas-auto-bleed"
        ) as pool:
            for (_customer_id, order_id), files in sorted_groups:
                inspect(files)
                window.append((order_id, [pool.submit(apply_auto_bleed, check) for check in files]))
                if len(window) >= AUTO_BLEED_ORDER_WINDOW:
                    ready_id, corrections = window.popleft()
                    yield finish(ready_id, [correction.result() for correction in corrections])
            for ready_id, corrections in window:
                yield finish(ready_id, [correction.result() for correction in corrections])

    def _cancelled_orders(self, order_ids: list[str]) -> Mapping[str, Mapping[str, object]]:
        hook = self.cancelled_orders
        if hook is None or not order_ids:
            return {}
        try:
            return dict(hook(order_ids) or {})
        except Exception:  # noqa: BLE001 — без ответа Sborka заказы проверяются как обычно
            logger.exception("cancelled_orders hook failed")
            return {}

    def inspect_order_files(self, paths: "Sequence[Path]") -> OrderCheck:
        """Осмотреть заново файлы одного заказа (без просмотра всей входной папки).

        Те же правила, что и ``iter_inspect_orders`` (разбор имени, осмотр файла, правила
        заказа и страниц), но без полей вылета Callas: принятые исправления исходников
        переносит вызывающий (``BatchProcessorAdapter.build_forced_print_pdf``).
        """
        checks = [
            FileCheck(path=Path(path), source_folder=self.source_folder_of(Path(path)))
            for path in paths
        ]
        if not checks:
            raise ValueError("у заказа нет файлов")
        self._flag_duplicate_names(checks)
        for check in checks:
            try:
                check.parsed = parse_filename(check.path)
            except ValueError as exc:
                raise ValueError(f"{check.path.name}: {exc}") from exc
            _inspect_source_guarded(check, self._inspect_source_file)
        keys = {(check.parsed.customer_id, check.parsed.order_id) for check in checks}
        if len(keys) != 1:
            raise ValueError("файлы относятся к разным заказам")
        order = OrderCheck(
            order_id=checks[0].parsed.order_id,
            customer_id=checks[0].parsed.customer_id,
            files=checks,
        )
        self._validate_order(order)
        self._skip_corrections_for_page_rule(order)
        return order

    def _inspect_source_file(self, check: FileCheck) -> None:
        """Осмотр файла по его содержимому: PDF или растр."""
        if _is_pdf_content(check):
            self._inspect_pdf_file(check)
        else:
            self._inspect_raster_file(check)

    def _inspect_raster_file(self, check: FileCheck, scopes: Collection[str] = ALL_SCOPES) -> None:
        """Read and validate a raster file (TIFF/JPEG/PNG).

        One cheap inspection per file (see core.inspector): TIFF structure,
        frame count and metadata share launches.
        """
        if _read_raster_facts(check, scopes):
            self._validate_file(check, scopes)

    def _inspect_pdf_file(self, check: FileCheck, scopes: Collection[str] = ALL_SCOPES) -> None:
        """Read and validate a PDF without routing it through ImageMagick.

        ``scopes`` — какие проверки записывать (``CHECK_SCOPES``); поля заполняются всегда.
        """
        inspection = inspect_pdf(check.input_path)
        check.actual_format = "PDF"
        check.page_count = inspection.page_count
        check.page_rule_violation = inspection.page_count > MAX_SUPPORTED_PAGES
        check.pdf_pages = inspection.pages
        check.pdf_content_type = (
            "mixed" if any(page.content_type == "mixed" for page in inspection.pages)
            else "raster" if any(page.content_type == "raster" for page in inspection.pages)
            else "vector" if inspection.pages else None
        )
        image_infos = [image for page in inspection.pages for image in page.images]
        check.pdf_colorspaces = tuple(sorted({
            image.colorspace_name or "unknown" for image in image_infos
        }))
        dpi_x_values = [
            image.effective_dpi_x
            for image in image_infos
            if image.effective_dpi_x is not None and getattr(image, "counts_for_resolution", True)
        ]
        dpi_y_values = [
            image.effective_dpi_y
            for image in image_infos
            if image.effective_dpi_y is not None and getattr(image, "counts_for_resolution", True)
        ]
        check.dpi_x = min(dpi_x_values) if dpi_x_values else None
        check.dpi_y = min(dpi_y_values) if dpi_y_values else None
        check.dpi = (
            min(check.dpi_x, check.dpi_y)
            if check.dpi_x is not None and check.dpi_y is not None
            else check.dpi_x or check.dpi_y
        )
        check.pdf_min_dpi = check.dpi
        check.colorspace = ", ".join(check.pdf_colorspaces) or None
        check.size_mb = check.input_path.stat().st_size / (1024 * 1024)
        for message in inspection.errors:
            _report(check, "pdf_structure", "error", message, scopes)
        for message in inspection.warnings:
            _report(check, "pdf_structure", "warning", message, scopes)

        if not inspection.pages:
            return

        first_page = inspection.pages[0]
        check.actual_width_mm = first_page.width_mm
        check.actual_height_mm = first_page.height_mm
        check.rotation_degrees = first_page.rotation

        expected = self._expected_mm(check)
        resize_plans = self._plan_pdf_resize(check, inspection.pages, expected)
        for page in inspection.pages:
            actual = (page.width_mm, page.height_mm)
            if resize_plans is not None:
                pass  # размер приводится QuickFix callas, решение записано ниже
            elif not self._dimensions_match(actual, expected) and not self._dimensions_match(
                actual, (expected[1], expected[0])
            ):
                # PDF не масштабируется и не обрезается автоматически (в отличие от
                # растровых файлов): подсказываем оператору, что делать.
                if CHECK_SCOPES["pdf_page_size"] in scopes:
                    check.pdf_size_mismatch = True
                _report(
                    check, "pdf_page_size", "error",
                    f"PDF страница {page.page_number} имеет размер "
                    f"{actual[0]:.1f}x{actual[1]:.1f} мм; ожидается "
                    f"{expected[0]:.1f}x{expected[1]:.1f} мм. Автоматическая коррекция "
                    "размера для PDF не выполняется: исправьте размер макета "
                    "(на карточке заказа доступен план Callas «Коррекция размера макета») "
                    "или пришлите PDF нужного размера",
                    scopes,
                )
            elif self._pdf_page_deviation(actual, expected) > self.profile.metadata_tolerance_mm + SIZE_EPSILON_MM:
                _report(
                    check, "pdf_page_size_tolerance", "warning",
                    f"PDF страница {page.page_number} имеет размер "
                    f"{actual[0]:.1f}x{actual[1]:.1f} мм, ожидается "
                    f"{expected[0]:.1f}x{expected[1]:.1f} мм: отклонение в пределах допуска "
                    f"{self.tolerance_mm:.1f} мм принято без коррекции "
                    "(для PDF коррекция размера не выполняется)",
                    scopes,
                )
            if page.rotation not in {0, 90, 180, 270}:
                _report(
                    check, "pdf_rotation", "error",
                    f"PDF страница {page.page_number} имеет недопустимый поворот "
                    f"{page.rotation}°",
                    scopes,
                )

            low_images = low_resolution_images(page, self.min_dpi)
            low_is_error = SCOPE_CONTENT in scopes and not small_visible_area(
                check.input_path, page, low_images, self.profile.low_dpi_min_area_share,
            )
            for image in page.images:
                dpi_values = [
                    dpi for dpi in (image.effective_dpi_x, image.effective_dpi_y)
                    if dpi is not None and getattr(image, "counts_for_resolution", True)
                ]
                # DPI из точек PDF бывает 299.99999999999994 при точных 300: шум = граница.
                if (
                    low_is_error and dpi_values
                    and min(dpi_values) + DPI_EPSILON < self.min_dpi
                ):
                    _report(
                        check, "pdf_effective_dpi", "error",
                        f"PDF страница {page.page_number}: effective DPI "
                        f"{min(dpi_values):.1f}; требуется не менее {self.min_dpi:.0f}",
                        scopes,
                    )
                colorspace = image.colorspace_name or "unknown"
                if "RGB" in colorspace and "ICCBased" not in colorspace:
                    _report(
                        check, "pdf_rgb_image", "warning",
                        f"PDF страница {page.page_number}: растровое изображение "
                        "имеет RGB colorspace",
                        scopes,
                    )
                elif colorspace == "unknown":
                    _report(
                        check, "pdf_unknown_colorspace", "error",
                        f"PDF страница {page.page_number}: неизвестная цветовая модель",
                        scopes,
                    )
        if resize_plans is not None and CHECK_SCOPES["pdf_size_correction"] in scopes:
            self._record_pdf_resize(check, resize_plans)

    def _plan_pdf_resize(
        self, check: FileCheck, pages: Sequence[object], expected: tuple[float, float]
    ) -> "dict[int, object] | None":
        """Планы QuickFix по страницам, если PDF нужно привести к формату; иначе None.

        Способы и пороги — ``processing/pdf_resize_policy.py`` (показать скрытые вылеты,
        пропорциональное заполнение как у растра, малое вытягивание). План строится для
        всех страниц, потому что QuickFix выставляет боксы каждой; страницы с /Rotate
        не трогаем. Файл с меткой «без масштабирования» в имени
        (``PrePressProfile.is_no_scale_name``) получает только ``canvas``: белые поля и/или
        центральная обрезка без масштаба, без показа скрытых вылетов и вытягивания.
        """
        check.no_scale = self._is_no_scale(check)
        if self.pdf_resizer is None or not pages:
            return None
        mismatched = [
            page for page in pages
            if not self._dimensions_match((page.width_mm, page.height_mm), expected)
            and not self._dimensions_match((page.width_mm, page.height_mm), (expected[1], expected[0]))
        ]
        if not mismatched or any(page.rotation for page in pages):
            return None
        limits = PdfResizeLimits(
            min_dpi=self.min_dpi,
            metadata_tolerance_mm=self.profile.metadata_tolerance_mm,
            auto_mm=self.profile.auto_crop_mm,
            confirm_mm=self.profile.confirm_crop_mm,
            canvas_auto_edge_mm=self.profile.canvas_auto_edge_mm,
            canvas_confirm_edge_mm=self.profile.canvas_confirm_edge_mm,
            stretch_auto_pct=self.profile.pdf_stretch_auto_pct,
            stretch_confirm_pct=self.profile.pdf_stretch_confirm_pct,
            shrink_auto_mm=self.profile.shrink_auto_mm,
            shrink_confirm_pct=self.profile.shrink_confirm_pct,
        )
        return {
            page.page_number: plan_pdf_page_resize(
                (page.width_mm, page.height_mm),
                expected,
                page_min_dpi(page.images),
                limits,
                getattr(page, "hidden_margins_mm", ()),
                no_scale=check.no_scale,
                client_boxes=self._client_boxes(page),
                bleed_mm=self._bleed_mm(check),
            )
            for page in pages
        }

    @staticmethod
    def _client_boxes(page: object) -> "dict[str, tuple[float, float, float, float]]":
        """Отступы BleedBox / TrimBox / CropBox страницы от MediaBox, мм (``box_insets_mm``)."""
        mediabox = getattr(page, "mediabox", None)
        if not mediabox:
            return {}
        boxes = {}
        for name, attribute in (("BleedBox", "bleedbox"), ("TrimBox", "trimbox"), ("CropBox", "cropbox")):
            box = getattr(page, attribute, None)
            if box:
                boxes[name] = box_insets_mm(tuple(mediabox), tuple(box))
        return boxes

    def _client_boxes_conflict(self, check: FileCheck, plans: "dict[int, object]") -> bool:
        """CropBox / BleedBox / TrimBox не согласуются с обрезкой по рамке клиента.

        Каждая заданная (отличная от MediaBox) рамка сравнивается по краям с линией
        обрезки; TrimBox может также отступать от неё внутрь на вылет.
        """
        tolerance = self.profile.metadata_tolerance_mm + SIZE_EPSILON_MM
        bleed = self._bleed_mm(check)
        for page in check.pdf_pages:
            plan = plans.get(page.page_number)
            if not getattr(plan, "client_box", None):
                continue
            cut = [-edge for edge in plan.edges_mm]
            for name, insets in self._client_boxes(page).items():
                if all(abs(inset) <= tolerance for inset in insets):
                    continue
                offsets = (0.0, bleed) if name == "TrimBox" else (0.0,)
                if not any(
                    all(abs(inset - edge - offset) <= tolerance for inset, edge in zip(insets, cut))
                    for offset in offsets
                ):
                    return True
        return False

    def _record_pdf_resize(self, check: FileCheck, plans: "dict[int, object]") -> None:
        plan = worst_plan(plans.values())
        if plan.decision == ResampleDecision.ACCEPT:
            return
        worst_page = next(number for number, value in plans.items() if value is plan)
        decision = plan.decision
        reason = plan.reason
        if self.correction_policy in {"ask", "reject"} and decision == ResampleDecision.AUTO_CORRECT:
            decision = ResampleDecision.ASK_CONFIRMATION
            reason = "коррекция размера PDF требует подтверждения пользователя"
        check.resample_decision = decision.value
        check.resample_reason = reason
        check.resample_scale = max(plan.scale)
        check.resample_crop_mm = plan.crop_mm
        check.resample_effective_dpi = (
            None if any(value == float("inf") for value in plan.effective_dpi) else plan.effective_dpi
        )
        page = next(p for p in check.pdf_pages if p.page_number == worst_page)
        actual = (page.width_mm, page.height_mm)
        target = plan.target_mm
        if decision == ResampleDecision.REJECT:
            check.pdf_size_mismatch = True
            check.errors.append(
                f"PDF: размер {actual[0]:.1f}x{actual[1]:.1f} мм; ожидается "
                f"{target[0]:.1f}x{target[1]:.1f} мм: {plan.reason}"
            )
            return
        check.pdf_resize_plans = dict(plans)
        check.resample_target_mm = target
        if decision == ResampleDecision.AUTO_CORRECT:
            # Вместо строки предупреждения — пометка коррекции (интерфейс показывает её значком).
            check.needs_resample = True
            check.size_fix = self._pdf_size_fix(check, auto=True)
            # Лист больше формата сам по себе не ошибка (26383176): обрезку по рамке
            # клиента отмечаем, только когда рамки PDF противоречат друг другу.
            if check.no_scale and self._client_boxes_conflict(check, plans):
                check.pdf_size_mismatch = True
        else:
            details = self._pdf_resize_details(plans)
            change = f"{actual[0]:.1f}x{actual[1]:.1f} → {target[0]:.1f}x{target[1]:.1f} мм"
            check.warnings.append(f"PDF: требуется подтверждение коррекции {change}; {details}")

    @classmethod
    def _pdf_resize_details(cls, plans: "Mapping[int, object]") -> str:
        """Пояснения по всем страницам, которые меняются (у многостраничного — с номером)."""
        changed = [
            (number, plan) for number, plan in sorted(plans.items())
            if plan.decision != ResampleDecision.ACCEPT
        ]
        prefix = len(plans) > 1
        return "; ".join(
            (f"стр. {number}: " if prefix else "") + cls._pdf_resize_detail(plan)
            for number, plan in changed
        )

    @classmethod
    def _pdf_size_fix(cls, check: FileCheck, *, auto: bool) -> "dict[str, object] | None":
        """Пометка ``size_fix`` по планам QuickFix: способ и размеры — худшей страницы."""
        plans = check.pdf_resize_plans
        if not plans:
            return None
        plan = worst_plan(plans.values())
        number = next(key for key, value in plans.items() if value is plan)
        page = next((p for p in check.pdf_pages if p.page_number == number), None)
        actual = (
            (page.width_mm, page.height_mm) if page is not None
            else (check.actual_width_mm or 0.0, check.actual_height_mm or 0.0)
        )
        target = plan.target_mm
        detail = (
            f"PDF {actual[0]:.1f}x{actual[1]:.1f} → {target[0]:.1f}x{target[1]:.1f} мм "
            f"(callas): {cls._pdf_resize_details(plans)}"
        )
        if not auto:
            detail += "; подтверждено оператором"
        return make_size_fix(plan.method, auto, actual, target, detail)

    @staticmethod
    def _pdf_resize_detail(plan) -> str:
        if plan.method == METHOD_CANVAS and getattr(plan, "edges_mm", None) is not None:
            return plan.reason
        if plan.method == METHOD_CANVAS:
            # enlarge_mm у canvas — сдвиг краёв MediaBox со знаком (+ поле, − обрезка).
            pad = tuple(max(value, 0.0) for value in plan.enlarge_mm)
            cut = tuple(max(-value, 0.0) for value in plan.enlarge_mm)
            parts = []
            if max(pad) > 0.005:
                parts.append(f"белые поля {pad[0]:.2f}/{pad[1]:.2f} мм с каждой стороны")
            if max(cut) > 0.005:
                parts.append(f"обрезка {cut[0]:.2f}/{cut[1]:.2f} мм с каждой стороны")
            return "без масштабирования: " + (", ".join(parts) or "размер не меняется")
        if plan.method == METHOD_REVEAL:
            return (
                f"показаны скрытые вылеты: +{plan.enlarge_mm[0]:.2f}/{plan.enlarge_mm[1]:.2f} мм "
                "с каждой стороны, без масштабирования"
            )
        if plan.method == METHOD_STRETCH:
            return (
                f"вытягивание {plan.scale[0] * 100:.1f}% × {plan.scale[1] * 100:.1f}%, "
                f"искажение пропорций {plan.distortion_pct:.2f}%"
            )
        crop = f"обрезка {plan.crop_mm[0]:.2f}x{plan.crop_mm[1]:.2f} мм"
        if plan.method == METHOD_SHRINK:
            return f"пропорциональное уменьшение до {plan.scale[0] * 100:.1f}%, {crop}"
        if plan.scale[0] > 1.0005:
            return f"пропорциональное увеличение до {plan.scale[0] * 100:.1f}%, {crop}"
        return f"пропорции сохранены, {crop}"

    @staticmethod
    def _pdf_page_deviation(
        actual: tuple[float, float], expected: tuple[float, float]
    ) -> float:
        """Наименьшее отклонение размера страницы PDF в любой из двух ориентаций."""
        return min(
            max(abs(a - e) for a, e in zip(actual, target))
            for target in (expected, (expected[1], expected[0]))
        )

    @staticmethod
    def _pdf_pages(item: FileCheck) -> tuple[object, ...]:
        return item.pdf_pages if item.page_count is not None else ()

    def _validate_file(self, check: FileCheck, scopes: Collection[str] = ALL_SCOPES) -> None:
        if CHECK_SCOPES["raster_size"] in scopes:
            correction_has_enough_dpi = self._validate_raster_size(check)
        else:
            correction_has_enough_dpi = False
        self._validate_raster_content(check, correction_has_enough_dpi, scopes)

    def _is_no_scale(self, check: FileCheck) -> bool:
        """Метка «без масштабирования» в имени или формат изделия без доливок."""
        parsed = check.parsed
        return self.profile.is_no_scale(
            check.path.name,
            getattr(parsed, "width_mm", None),
            getattr(parsed, "height_mm", None),
        )

    def _bleed_mm(self, check: FileCheck) -> float:
        """Вылет с одной стороны для файла: 0 у формата без доливок."""
        parsed = check.parsed
        return self.profile.bleed_for_format_mm(
            check.path.name,
            getattr(parsed, "width_mm", None),
            getattr(parsed, "height_mm", None),
            self.size_extra_mm / 2.0,
        )

    def _expected_mm(self, check: FileCheck) -> tuple[float, float]:
        """Ожидаемый размер с вылетами; эталон по метке в имени ((SRA3), (SRA3P)) — как есть."""
        parsed = check.parsed
        expected = self.profile.expected_size_mm(
            check.path.name, parsed.width_mm, parsed.height_mm, self.size_extra_mm
        )
        check.expected_mm = expected
        return expected

    def _validate_raster_size(self, check: FileCheck) -> bool:
        """Решение по размеру растра (геометрия); ``True`` — у коррекции хватает DPI."""
        parsed = check.parsed
        expected = self._expected_mm(check)
        if not check.resolution_specified:
            # Без разрешения в файле размер в мм неизвестен (72 DPI — заглушка): коррекцию
            # не считаем, ошибку пишет ``_validate_raster_content`` (``resolution_missing``).
            check.resample_decision = ResampleDecision.REJECT.value
            check.resample_reason = RESOLUTION_MISSING_REASON
            return False
        actual = (check.actual_width_mm, check.actual_height_mm)
        # The order of dimensions in the filename defines the format, not the
        # visual top of the artwork. Accept both orientations without rotating.
        # A possible face/back mismatch is handled later at order level.
        source_dpi = (check.dpi_x or 0.0, check.dpi_y or 0.0)
        # Метка «без масштабирования» в имени ((SRA3), (SRA3P), (BAN)): только белые поля
        # или центральная обрезка в исходном разрешении, без поворота.
        check.no_scale = self._is_no_scale(check)
        if check.no_scale:
            plans = [
                analyze_canvas(
                    actual,
                    target,
                    source_dpi,
                    min_dpi=self.min_dpi,
                    metadata_tolerance_mm=self.profile.metadata_tolerance_mm,
                    auto_edge_mm=self.profile.canvas_auto_edge_mm,
                    confirm_edge_mm=self.profile.canvas_confirm_edge_mm,
                )
                for target in (expected, (expected[1], expected[0]))
            ]
        else:
            # Без растяжения и ужатия: лишнее обрезается, недостающее — белое поле;
            # масштаба нет (уменьшение ради низкого DPI убрано 2026-12-07).
            plans = [
                analyze_size_without_stretch(
                    actual,
                    target,
                    source_dpi,
                    min_dpi=self.min_dpi,
                    metadata_tolerance_mm=self.profile.metadata_tolerance_mm,
                    auto_crop_mm=self.profile.auto_crop_mm,
                    confirm_crop_mm=self.profile.confirm_crop_mm,
                    canvas_auto_edge_mm=self.profile.auto_crop_mm,
                    canvas_confirm_edge_mm=self.profile.confirm_crop_mm,
                    shrink_auto_mm=self.profile.shrink_auto_mm,
                    shrink_confirm_pct=self.profile.shrink_confirm_pct,
                )
                for target in (expected, (expected[1], expected[0]))
            ]
        decision_rank = {
            ResampleDecision.ACCEPT: 0,
            ResampleDecision.AUTO_CORRECT: 1,
            ResampleDecision.ASK_CONFIRMATION: 2,
            ResampleDecision.REJECT: 3,
        }
        # Холст (метка или план без масштаба): при равном решении — меньшее изменение размера.
        plan = min(
            plans,
            key=lambda value: (
                decision_rank[value.decision],
                max(abs(value.target_mm[i] - actual[i]) for i in (0, 1)),
            ),
        )
        canvas = check.no_scale or plan.scale >= 1.0 - 1e-9
        check.canvas_correction = canvas and plan.decision != ResampleDecision.ACCEPT
        expected = plan.target_mm
        check.resample_decision = plan.decision.value
        check.resample_reason = plan.reason
        check.resample_scale = plan.scale
        check.resample_crop_mm = plan.crop_mm
        check.resample_effective_dpi = plan.effective_dpi
        check.rotation_degrees = plan.rotation_degrees

        if (
            self.correction_policy in {"ask", "reject"}
            and plan.decision == ResampleDecision.AUTO_CORRECT
        ):
            # Режим не «автоматический»: даже малую коррекцию не применяем молча.
            plan = replace(
                plan,
                decision=ResampleDecision.ASK_CONFIRMATION,
                reason=(
                    f"коррекция {canvas_change_text(actual, expected)} требует подтверждения пользователя"
                    if canvas
                    else "пропорциональная коррекция требует подтверждения пользователя"
                ),
            )
            check.resample_decision = plan.decision.value
            check.resample_reason = plan.reason

        crop_text = (
            canvas_change_text(actual, expected)
            if canvas
            else f"обрезка {plan.crop_mm[0]:.2f}x{plan.crop_mm[1]:.2f} мм"
        )
        rotation_text = f", поворот на {plan.rotation_degrees}°" if plan.rotation_degrees else ""
        if plan.decision == ResampleDecision.AUTO_CORRECT:
            check.needs_resample = True
            check.resample_target_mm = expected
            # Вместо строки предупреждения — пометка коррекции (интерфейс показывает её значком).
            check.size_fix = self._raster_size_fix(check, auto=True)
        elif plan.decision == ResampleDecision.ASK_CONFIRMATION:
            check.resample_target_mm = expected
            check.warnings.append(
                f"требуется подтверждение коррекции {actual[0]:.1f}x{actual[1]:.1f} → "
                f"{expected[0]:.1f}x{expected[1]:.1f} мм; {crop_text}{rotation_text}"
            )
        elif plan.decision == ResampleDecision.REJECT:
            check.errors.append(
                f"размер {actual[0]:.1f}x{actual[1]:.1f} мм; ожидается "
                f"{expected[0]:.1f}x{expected[1]:.1f} мм: {plan.reason}"
            )

        if plan.rotation_degrees and plan.decision != ResampleDecision.REJECT:
            check.warnings.append(
                f"{parsed.side} будет автоматически повёрнут на {plan.rotation_degrees}°; "
                "проверьте ориентацию и совмещение лица и оборота"
            )

        self._plan_high_dpi_downsample(check, plan)

        return (
            plan.decision in {ResampleDecision.AUTO_CORRECT, ResampleDecision.ASK_CONFIRMATION}
            and min(plan.effective_dpi) >= self.min_dpi
        )

    def _validate_raster_content(
        self, check: FileCheck, correction_has_enough_dpi: bool, scopes: Collection[str] = ALL_SCOPES
    ) -> None:
        """Проверки содержимого растра: вес, цветовая модель, DPI, цветность в имени."""
        parsed = check.parsed
        metadata_rules = evaluate_metadata_rules(
            profile=self.profile,
            size_mb=check.size_mb,
            colorspace=check.colorspace,
            dpi_x=check.dpi_x,
            dpi_y=check.dpi_y,
            correction_has_enough_dpi=correction_has_enough_dpi,
            resolution_specified=check.resolution_specified,
        )
        if not check.resolution_specified:
            expected = self._expected_mm(check)
            check.assumed_dpi = self.profile.unspecified_raster_dpi
            _report(
                check, "raster_metadata", "error",
                resolution_missing_message(
                    check.width_px, check.height_px, expected, self.profile.unspecified_raster_dpi
                ),
                scopes,
            )
        for message in metadata_rules.errors:
            _report(check, "raster_metadata", "error", message, scopes)
        for message in metadata_rules.warnings:
            _report(check, "raster_metadata", "warning", message, scopes)

        color_mode = (parsed.front_colors, parsed.back_colors)
        if color_mode not in self.profile.allowed_color_modes:
            allowed = ", ".join(
                f"{front}-{back}" for front, back in sorted(self.profile.allowed_color_modes)
            )
            _report(
                check, "color_mode", "error",
                f"цветность {color_mode[0]}-{color_mode[1]} не поддерживается; разрешены: {allowed}",
                scopes,
            )

    def _plan_high_dpi_downsample(self, check: FileCheck, plan) -> None:
        """Уменьшить растр с верным размером, но разрешением выше ``profile.max_dpi``.

        Это не обрезка: цель — тот же размер в мм при целевом DPI профиля, поэтому
        политика коррекции размера не применяется. И не замечание: высокое разрешение —
        не дефект макета, заказ от него не желтеет (заказ 26297631, 30.11: 1160 DPI
        показывался жёлтым под «Низкое разрешение»). Уменьшение видно в параметрах файла
        («Уменьшено с N DPI», ``downsampled_from_dpi``) и в журнале (``auto:dpi_downsample``).
        """
        if not self.profile.downsample_high_dpi or plan.decision != ResampleDecision.ACCEPT:
            return
        if _is_pdf_content(check):
            return
        source_dpi = max(check.dpi_x or 0.0, check.dpi_y or 0.0)
        if source_dpi <= self.profile.max_dpi + DPI_EPSILON:
            return
        check.needs_resample = True
        check.resample_target_mm = plan.target_mm
        check.downsampled_from_dpi = source_dpi

    def _dimensions_match(self, actual: tuple[float, float], expected: tuple[float, float]) -> bool:
        return all(abs(a - e) <= self.tolerance_mm + SIZE_EPSILON_MM for a, e in zip(actual, expected))

    @staticmethod
    def _raster_size_fix(check: FileCheck, *, auto: bool) -> "dict[str, object] | None":
        """Пометка ``size_fix`` растра: уменьшение (масштаб < 1) или заполнение с обрезкой."""
        target = check.resample_target_mm
        if target is None or check.actual_width_mm is None or check.actual_height_mm is None:
            return None
        actual = (check.actual_width_mm, check.actual_height_mm)
        if check.canvas_correction:
            # Без масштабирования: белые поля и/или центральная обрезка, без поворота.
            detail = (
                f"{actual[0]:.1f}x{actual[1]:.1f} → {target[0]:.1f}x{target[1]:.1f} мм: "
                f"{canvas_change_text(actual, target, separator=', ')}"
            )
            if not auto:
                detail += "; подтверждено оператором"
            return make_size_fix(METHOD_CANVAS, auto, actual, target, detail)
        scale = check.resample_scale
        method = METHOD_SHRINK if is_shrink(actual, target) else METHOD_FILL
        crop = check.resample_crop_mm
        if method == METHOD_SHRINK:
            how = f"пропорциональное уменьшение до {scale * 100:.1f}%"
        elif scale > 1.0005:
            how = f"пропорциональное увеличение до {scale * 100:.1f}%"
        else:
            how = "пропорции сохранены"
        detail = (
            f"{actual[0]:.1f}x{actual[1]:.1f} → {target[0]:.1f}x{target[1]:.1f} мм: "
            f"{how}, обрезка {crop[0]:.2f}x{crop[1]:.2f} мм"
        )
        if check.rotation_degrees:
            detail += f", поворот на {check.rotation_degrees}°"
        if not auto:
            detail += "; подтверждено оператором"
        return make_size_fix(method, auto, actual, target, detail)

    @staticmethod
    def confirm_resample(check: FileCheck, approved: bool) -> None:
        if check.resample_decision != ResampleDecision.ASK_CONFIRMATION.value:
            return
        check.resample_confirmed = approved
        if approved:
            check.resample_decision = ResampleDecision.AUTO_CORRECT.value
            check.needs_resample = True
            # Пометка вместо строки «коррекция размера подтверждена пользователем».
            confirmed = (
                BatchProcessor._pdf_size_fix(check, auto=False)
                if check.pdf_resize_plans
                else BatchProcessor._raster_size_fix(check, auto=False)
            )
            check.size_fix = confirmed or check.size_fix
        else:
            check.resample_decision = ResampleDecision.REJECT.value
            check.errors.append("пользователь отказался от предложенной коррекции размера")

    def reinspect_pdf_file(
        self,
        item: FileCheck,
        content_path: Path | None,
        *,
        fix: Mapping[str, object] | None = None,
    ) -> FileCheck:
        """Новая проверка файла заказа по содержимому ``content_path``.

        ``content_path`` — исправленный PDF (принятое исправление Callas исходного PDF
        или растра) или ``None`` (снова сам исходник, PDF или растр). Возвращается новый
        ``FileCheck`` с тем же путём и разобранным именем; к нему применяются все
        обычные правила (размер, боксы, DPI, цвет, политика коррекции). Исходный
        ``item`` не меняется.

        ``fix`` — сведения о принятом исправлении (``bleed_only``); без него читаются
        из ``state.json`` рядом с ``content_path``. Если исправление только дорисовало
        вылеты, геометрия берётся из исправленного PDF, содержимое — из исходника
        (``CHECK_SCOPES``); иначе всё проверяется по исправленному PDF.
        """
        if content_path is not None and Path(content_path).suffix.lower() != ".pdf":
            raise ValueError("исправленный файл стороны должен быть PDF")
        check = FileCheck(
            path=item.path,
            parsed=item.parsed,
            content_path=content_path,
            source_folder=item.source_folder,
        )
        # Копия с тем же именем в другой папке остаётся ошибкой и после замены содержимого.
        check.errors.extend(
            error for error in item.errors if error.startswith(DUPLICATE_NAME_ERROR_PREFIX)
        )
        if content_path is None:
            _inspect_source_guarded(check, self._inspect_source_file)
            return check
        try:
            if _fix_is_bleed_only(fix if fix is not None else _accepted_fix_state(content_path, item.path)):
                self._inspect_bleed_only_fix(check)
            else:
                self._inspect_pdf_file(check)
        except Exception as exc:
            check.errors.append(f"не удалось прочитать файл: {exc}")
        return check

    def _inspect_bleed_only_fix(self, check: FileCheck) -> None:
        """Геометрия — из исправленного PDF, содержимое — из исходника клиента.

        Исходный PDF проверяется обычной проверкой PDF, растр — обычной проверкой
        растра; из них берутся только находки ``SCOPE_CONTENT`` и поля
        ``CONTENT_FIELDS``. Полосы вылета, дорисованные callas, в содержимое не входят.
        """
        self._inspect_pdf_file(check, {SCOPE_GEOMETRY})
        source = FileCheck(path=check.path, parsed=check.parsed)
        if source.path.suffix.lower() == ".pdf":
            self._inspect_pdf_file(source, {SCOPE_CONTENT})
        else:
            self._inspect_raster_file(source, {SCOPE_CONTENT})
        for name in CONTENT_FIELDS:
            setattr(check, name, getattr(source, name))
        check.errors.extend(source.errors)
        check.warnings.extend(source.warnings)

    def revalidate_order(self, order: OrderCheck) -> None:
        """Пересчитать проверки уровня заказа после замены файла (ориентация, стороны…).

        До сборки PDF ошибки и предупреждения заказа даёт только ``_validate_order``,
        поэтому они строятся заново, а не дописываются.
        """
        order.errors.clear()
        order.warnings.clear()
        order.page_rule_violation = False
        self._validate_order(order)
        self._skip_corrections_for_page_rule(order)

    def _validate_order(self, order: OrderCheck) -> None:
        self._clear_side_rotation(order)
        sides: dict[str, list[FileCheck]] = defaultdict(list)
        for item in order.files:
            # A two-page PDF is a complete duplex order.  Its page indices
            # define face/back; filename side suffixes are not needed.
            if item.page_count == 2:
                sides["complete_pdf"].append(item)
            else:
                sides[item.parsed.side].append(item)

        duplex_files = [item for item in order.files if item.page_count == 2]
        BatchProcessor._validate_page_total(order)

        color_modes = {(item.parsed.front_colors, item.parsed.back_colors) for item in order.files}
        if len(color_modes) != 1:
            order.errors.append("у файлов заказа не совпадает цветность в имени")
            return

        _, back_colors = next(iter(color_modes))
        if duplex_files:
            expected_pages = 2 if back_colors > 0 else 1
            if back_colors == 0:
                order.page_rule_violation = True
                order.errors.append("двухстраничный PDF недопустим для односторонней печати")
            if duplex_files[0].page_count != expected_pages:
                order.page_rule_violation = True
                order.errors.append(
                    f"для цветности с оборотом требуется {expected_pages} логические страницы"
                )
            # A complete PDF does not need a filename side and must not be
            # forced through the legacy face/back checks below.
            if len(order.files) == 1:
                self._validate_side_orientation(order)
                return

        if back_colors == 0 and len(order.files) > 1:
            order.errors.append(
                "для односторонней печати разрешён только один входной файл"
            )

        if back_colors > 0 and not duplex_files and not sides["face"]:
            # Без лица заказ не напечатать: жёсткая ошибка, как нарушение правила страниц
            # (заказ 26262655 с диагностическим PDF был жёлтым).
            order.page_rule_violation = True
            order.errors.append("не найден обязательный файл face")
        if len(sides["face"]) > 1:
            order.errors.append("найдено несколько файлов face")
        if len(sides["back"]) > 1:
            order.errors.append("найдено несколько файлов back")

        declared_sizes = {(item.parsed.width_mm, item.parsed.height_mm) for item in order.files}
        if len(declared_sizes) != 1:
            order.errors.append("у файлов заказа не совпадает размер в имени")

        customer_ids = {item.parsed.customer_id for item in order.files}
        if len(customer_ids) != 1:
            order.errors.append("у файлов заказа не совпадает номер клиента")

        actual_formats = {item.actual_format for item in order.files if item.actual_format}
        if len(actual_formats) > 1:
            order.warnings.append(
                "стороны заказа имеют разные форматы: " + ", ".join(sorted(actual_formats))
            )

        if back_colors > 0 and not sides["back"] and not duplex_files:
            # Двусторонний заказ без оборота тоже не напечатать: жёсткая ошибка.
            order.page_rule_violation = True
            order.errors.append("для двусторонней печати не найден файл back")
        if back_colors == 0 and sides["back"]:
            order.errors.append("для односторонней печати найден лишний файл back")

        # Последней: решение о повороте зависит от всех прочих ошибок заказа и файлов.
        self._validate_side_orientation(order)

    def _side_sizes(self, order: OrderCheck) -> list[tuple[str, FileCheck, int | None, tuple[float, float]]]:
        """Итоговые размеры сторон: (сторона, файл, страница PDF или None, (ш, в) мм).

        Размер — после запланированной коррекции (цель ресэмпла / план QuickFix страницы),
        иначе фактический с учётом ``/Rotate``. Двухстраничный PDF даёт обе стороны.
        """
        result: list[tuple[str, FileCheck, int | None, tuple[float, float]]] = []
        for item in order.files:
            if item.actual_width_mm is None or item.actual_height_mm is None or item.parsed is None:
                continue
            if _is_pdf_content(item) and item.pdf_pages:
                pages = item.pdf_pages if item.page_count == 2 else item.pdf_pages[:1]
                for index, page in enumerate(pages):
                    side = ("face" if index == 0 else "back") if item.page_count == 2 else _logical_side(item)
                    result.append((side, item, page.page_number, _final_page_size(item, page)))
                continue
            if item.resample_target_mm:
                size = (float(item.resample_target_mm[0]), float(item.resample_target_mm[1]))
            elif item.rotation_degrees in {90, 270}:
                size = (item.actual_height_mm, item.actual_width_mm)
            else:
                size = (item.actual_width_mm, item.actual_height_mm)
            result.append((_logical_side(item), item, None, size))
        return result

    def _validate_side_orientation(self, order: OrderCheck) -> None:
        """Стороны разной ориентации: повернуть одну на ±90° или прежняя ошибка заказа.

        Поворот (``processing/side_rotation.py``) только у двустороннего заказа ровно из
        лица и оборота без других ошибок, без метки «без масштабирования» и при включённой
        настройке; у стороны-PDF — только если настроен поворот callas. Иначе — ошибка
        «ориентация сторон не совпадает», как раньше (диагностический PDF «как есть»).
        """
        sizes = self._side_sizes(order)
        orientations = {self._orientation(*size) for _side, _item, _page, size in sizes}
        if len(orientations) <= 1:
            return
        plan = self._side_rotation_plan(order, sizes)
        if plan is None:
            details = ", ".join(
                f"{side}={self._orientation(*size)}" for side, _item, _page, size in sizes
            )
            order.errors.append(f"ориентация сторон не совпадает: {details}")
            return
        side, item, page, _size = next(entry for entry in sizes if entry[0] == plan["side"])
        degrees = int(plan["degrees"])
        item.side_rotation_degrees = degrees
        if page is not None:
            item.pdf_page_rotations = {page: degrees}
        order.side_alignment = {
            **plan,
            "file": item.path.name,
            "page": page,
            "direction": direction_text(degrees),
        }

    def _side_rotation_plan(
        self, order: OrderCheck, sizes: list[tuple[str, FileCheck, int | None, tuple[float, float]]]
    ) -> dict[str, object] | None:
        if not self.side_auto_rotate:
            return None
        if order.errors or has_page_rule_violation(order) or any(item.errors for item in order.files):
            return None
        if any(item.no_scale for item in order.files):
            return None  # листовые раскладки (SRA3, BAN): только холст, без поворота
        if any(item.parsed is None or item.parsed.back_colors <= 0 for item in order.files):
            return None
        by_side = {side: size for side, _item, _page, size in sizes}
        if len(sizes) != 2 or set(by_side) != {"face", "back"}:
            return None
        parsed = order.files[0].parsed
        plan = plan_side_rotation(
            by_side["face"], by_side["back"], (parsed.width_mm, parsed.height_mm),
            self.side_rotate_degrees,
        )
        if plan is None:
            return None
        target = next(item for side, item, _page, _size in sizes if side == plan["side"])
        if _is_pdf_content(target) and self.pdf_rotator is None:
            return None
        return plan

    @staticmethod
    def _clear_side_rotation(order: OrderCheck) -> None:
        order.side_alignment = None
        for item in order.files:
            item.side_rotation_degrees = 0
            item.pdf_page_rotations = {}

    def settle_side_alignment(self, order: OrderCheck) -> None:
        """Запланированный поворот стороны больше неприменим (оператор отклонил коррекцию,
        файл получил ошибку): проверки уровня заказа пересчитываются, и заказ получает
        прежнюю ошибку «ориентация сторон не совпадает»."""
        if order.side_alignment is None:
            return
        if (
            order.errors
            or has_page_rule_violation(order)
            or any(item.errors for item in order.files)
        ):
            self.revalidate_order(order)

    @staticmethod
    def _skip_corrections_for_page_rule(order: OrderCheck) -> None:
        """Заказ с нарушением правила страниц возвращается в любом случае: коррекцию его
        файлов не спрашивать (заказ 26237111 ждал решения по TIFF, а проверка упала —
        заказ застрял в ожидании)."""
        broken = any(item.broken for item in order.files)
        if not broken and not has_page_rule_violation(order):
            return
        # Заказ с битым файлом (processing/broken_file.py) тоже возвращается целиком.
        reason = "битого файла" if broken else "числа страниц"
        for item in order.files:
            if item.resample_decision == ResampleDecision.ASK_CONFIRMATION.value:
                item.resample_decision = ResampleDecision.REJECT.value
                item.warnings.append(
                    f"коррекция размера не предлагается: заказ возвращается из-за {reason}"
                )

    @staticmethod
    def _validate_page_total(order: OrderCheck) -> None:
        """Страниц во всех файлах заказа не больше, чем сторон печати: 2 для 4-4, 1 для 4-0.

        Больше — грубое нарушение техтребований и жёсткая ошибка (``page_rule_violation``):
        заказ красный, только возврат на доработку. Заказ 26237111: «…_1.pdf» на 2 страницы
        и ещё «…_1-back.tif» — 3 страницы для двусторонней печати. Один файл с лишними
        страницами отмечают проверки самого файла (больше 2 страниц, 2 страницы для 4-0).
        """
        if len(order.files) < 2:
            return
        two_sided = any(
            item.parsed is not None and item.parsed.back_colors > 0 for item in order.files
        )
        allowed = 2 if two_sided else 1
        pages = [(item, item.page_count or 1) for item in order.files]
        total = sum(count for _item, count in pages)
        if total <= allowed:
            return
        order.page_rule_violation = True
        listed = ", ".join(f"«{item.path.name}» — {pages_text(count)}" for item, count in pages)
        sides = "лицо и оборот" if two_sided else "одна сторона"
        order.errors.append(
            f"в заказе {pages_text(total)}, а для "
            f"{'двусторонней' if two_sided else 'односторонней'} печати допускается {allowed} "
            f"({sides}): {listed}. Грубое нарушение техтребований — верните заказ на доработку"
        )

    @staticmethod
    def _orientation(width_mm: float, height_mm: float) -> str:
        return side_orientation(width_mm, height_mm)

    def create_pdfs(self, orders: list[OrderCheck]) -> list[tuple[OrderCheck, Path, str | None]]:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._sweep_temp_dirs(self.output_dir)
        results = []
        for order in orders:
            if not order.passed:
                continue
            ordered_files = self._ordered_files_for_creation(order)
            output_path = self.output_dir / f"{self._output_stem(order, ordered_files)}.pdf"
            try:
                self._build_production_pdf(order, ordered_files, output_path)
                results.append((order, output_path, None))
            except Exception as exc:
                results.append((order, output_path, str(exc)))
        return results

    def create_forced_print_pdf(self, order: OrderCheck, output_dir: Path) -> Path:
        """Итоговый PDF красного заказа с одним лишь низким разрешением (печать под
        ответственность оператора, ``services/forced_print.py``).

        Тот же производственный путь, что и ``create_pdfs`` (подготовка страниц, склейка
        callas, RGB → CMYK / снятие ICC, допечатные проверки, контроль итогового PDF), но
        без проверки ``order.passed``. Разрешение не повышается: растр ниже нормы не
        пересэмплируется (такой заказ сюда не допускается). Ошибка сборки — исключение.
        """
        for item in order.files:
            dpi = [value for value in (item.dpi_x, item.dpi_y) if value]
            if (
                not _is_pdf_content(item)
                and item.needs_resample
                and dpi
                and min(dpi) + DPI_EPSILON < self.min_dpi
            ):
                raise ValueError(
                    f"{item.path.name}: коррекция размера подняла бы разрешение "
                    f"{min(dpi):.0f} DPI до {self.profile.target_dpi:.0f} DPI; "
                    "увеличение разрешения при сборке запрещено"
                )
        output_dir.mkdir(parents=True, exist_ok=True)
        self._sweep_temp_dirs(output_dir)
        ordered_files = self._ordered_files_for_creation(order)
        output_path = output_dir / f"{self._output_stem(order, ordered_files)}.pdf"
        self._build_production_pdf(order, ordered_files, output_path)
        return output_path

    def _build_production_pdf(
        self, order: OrderCheck, ordered_files: list[FileCheck], output_path: Path
    ) -> None:
        """Производственная сборка PDF заказа в ``output_path``; сбой — исключение."""
        # Уборка папки на SMB не роняет заказ: PDF к этому моменту уже опубликован.
        with share_temp_dir(
            prefix=f".{order.order_id}_",
            dir=output_path.parent,
        ) as temporary_dir:
            page_refs = self._build_page_refs(ordered_files)
            with stage_timing.stage("prepare_pages"):
                page_pdfs = self._prepare_page_pdfs(
                    page_refs,
                    Path(temporary_dir),
                )

            temporary_output = Path(temporary_dir) / "combined.pdf"
            with stage_timing.stage("merge"):
                self._merge_page_pdfs(page_pdfs, temporary_output, order)
            actions = []
            if self.callas_client is not None and any(item.pdf_pages for item in ordered_files):
                from services.callas.registration_black import correct_registration

                with stage_timing.stage("registration_black"):
                    actions = correct_registration(temporary_output, self.callas_client, order.order_id)
            with stage_timing.stage("rgb_to_cmyk"):
                self._convert_rgb_to_cmyk(temporary_output, order)
            with stage_timing.stage("prepress_total"):
                self._check_prepress(temporary_output, order)
            with stage_timing.stage("validate_pdf"):
                self._validate_created_pdf(
                    temporary_output,
                    page_refs,
                    Path(temporary_dir) / "validation",
                )
            temporary_output.replace(output_path)
            for action in actions:
                page_refs[action["page"] - 1].source.processing_actions.append(action)

    def _sweep_temp_dirs(self, root: Path) -> None:
        """Убрать брошенные временные папки (старше часа) в ``root`` — раз за процессор."""
        key = str(root)
        if key in self._swept_temp_roots:
            return
        self._swept_temp_roots.add(key)
        sweep_stale_temp_dirs(root)

    def create_diagnostic_pdf(
        self, order: OrderCheck, output_dir: Path
    ) -> tuple[Path | None, str | None]:
        """Build an "as is" PDF for an order that failed local inspection.

        No resampling, no correction, no size validation: every readable
        page is included so PitStop/Callas can still report on the artwork.
        Returns ``(path, note)``; ``path`` is ``None`` when nothing could be
        read, ``note`` lists skipped files (or the reason nothing was built).
        """
        ordered_files, skipped = self._diagnostic_files(order)
        output_dir.mkdir(parents=True, exist_ok=True)
        self._sweep_temp_dirs(output_dir)
        output_path = output_dir / f"{self._output_stem(order, ordered_files)}.pdf"
        with share_temp_dir(
            prefix=f".{order.order_id}_diag_", dir=output_dir
        ) as temporary_dir:
            page_pdfs: list[str] = []
            page_sources: list[FileCheck] = []  # файл каждой страницы склеенного PDF
            for page_number, item in enumerate(ordered_files, start=1):
                try:
                    if _is_pdf_content(item):
                        with pymupdf.open(item.input_path) as document:
                            if document.page_count == 0:
                                raise ValueError("в PDF нет страниц")
                            page_count = document.page_count
                        if str(item.input_path) not in page_pdfs:
                            page_pdfs.append(str(item.input_path))
                            page_sources.extend([item] * page_count)
                        continue
                    if item.dpi_x and item.dpi_y:
                        dpi_arg: str | float = f"{item.dpi_x}x{item.dpi_y}"
                    else:
                        dpi_arg = item.dpi or 300.0
                    page_path = Path(temporary_dir) / f"{page_number}.pdf"
                    source_path, flattened = _flatten_for_pdf(
                        item, str(item.path), Path(temporary_dir) / f"flat-{page_number}.tif"
                    )
                    convert_image_to_pdf(
                        str(source_path),
                        str(page_path),
                        dpi=dpi_arg,
                        compression="none",
                        ignore_tiff_layers=item.tiff_layer_count == 1,
                    )
                    if flattened is not None:
                        item.tiff_flattened = True
                        item.tiff_visible_layer_count = flattened.visible_layer_count
                        item.tiff_hidden_layer_count = flattened.hidden_layer_count
                        item.tiff_flatten_strategy = flattened.strategy
                    page_pdfs.append(str(page_path))
                    page_sources.append(item)
                except Exception as exc:
                    skipped.append(f"{item.path.name}: {exc}")
            if not page_pdfs:
                return None, "ни один файл заказа не удалось прочитать: " + "; ".join(skipped)
            combined = Path(temporary_dir) / "combined.pdf"
            with stage_timing.stage("merge"):
                self._merge_page_pdfs(page_pdfs, combined, order)
            actions = []
            if self.callas_client is not None and any(item.pdf_pages for item in page_sources):
                from services.callas.registration_black import correct_registration

                # Метки All/Registration переводятся в K и в PDF «как есть»: иначе
                # заказ с другой ошибкой получал ещё и «Spot color All» от PitStop.
                with stage_timing.stage("registration_black"):
                    actions = correct_registration(combined, self.callas_client, order.order_id)
            self._render_pdf_pages(combined, Path(temporary_dir) / "validation")
            with stage_timing.stage("prepress_overprint"):
                self._check_diagnostic_overprint(combined, order)
            combined.replace(output_path)
            for action in actions:
                page_sources[action["page"] - 1].processing_actions.append(action)
        note = (
            "в диагностический PDF не вошли: " + "; ".join(skipped) if skipped else None
        )
        return output_path, note

    def _cleanup_callas_job(self, job_id: str, client=None) -> None:
        client = client if client is not None else self.callas_client
        assert client is not None
        try:
            client.delete(job_id)
        except Exception:
            pass
        shutil.rmtree(client.job_dir(job_id), ignore_errors=True)

    def _merge_page_pdfs(self, page_pdfs, temporary_output: Path, order: OrderCheck) -> None:
        """Merge page PDFs via callas pdfToolbox; there is no local fallback."""
        if self.pdf_merger is None:
            raise RuntimeError(CALLAS_MERGE_UNAVAILABLE_MESSAGE)
        self.pdf_merger([Path(item) for item in page_pdfs], temporary_output, order.order_id)
        if not temporary_output.is_file() or temporary_output.stat().st_size == 0:
            raise RuntimeError(
                "callas pdfToolbox не вернул объединённый PDF для заказа "
                f"{order.order_id}. Проверьте журнал службы callas и повторите проверку."
            )

    def _check_prepress(self, pdf_path: Path, order: OrderCheck) -> None:
        """Шрифты, растры выше предела ppi, плашка K100, overprint; сбой проверки заказ не роняет."""
        if self.pdf_prepress_checker is None:
            return
        try:
            order.prepress = self.pdf_prepress_checker(pdf_path, order.order_id, order.prepress)
        except Exception as exc:  # noqa: BLE001
            logger.warning("prepress.failed order_id=%s error=%s", order.order_id, exc)
            error = str(exc).strip() or exc.__class__.__name__
            order.prepress = {"status": "failed", "error": error}
            if getattr(self.pdf_prepress_checker, "overprint_profile", None):
                # Проверка overprint тоже не выполнена: заказ не зелёный (см. services/overprint.py).
                order.prepress["overprint"] = {"status": "failed", "error": error}

    def _check_diagnostic_overprint(self, pdf_path: Path, order: OrderCheck) -> None:
        """Диагностический PDF тоже проверяется на overprint (только эта проверка: от неё
        зависит статус; шрифты/ppi/K100 для заказа «как есть» не считаются). Сбой не роняет заказ."""
        check = getattr(self.pdf_prepress_checker, "check_overprint", None)
        if not callable(check):
            return
        try:
            result = check(pdf_path, order.order_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("prepress.overprint_failed order_id=%s error=%s", order.order_id, exc)
            result = {"status": "failed", "error": str(exc).strip() or exc.__class__.__name__}
        if result.get("status") == "skipped":
            return
        prepress = dict(order.prepress) if isinstance(order.prepress, dict) else {}
        prepress["overprint"] = result
        order.prepress = prepress

    def _convert_rgb_to_cmyk(self, pdf_path: Path, order: OrderCheck) -> None:
        """RGB → CMYK (или снятие ICC) итогового PDF; при успехе снимает предупреждения про RGB."""
        if self.pdf_color_converter is None:
            return
        from services.callas.color_conversion import (
            STATUS_CONVERTED,
            color_failure_warning,
            convert_rgb_to_cmyk,
            rgb_warning,
        )

        record = convert_rgb_to_cmyk(pdf_path, self.pdf_color_converter, order.order_id)
        if record is None:
            return
        order.color_conversion = record
        if record["status"] == STATUS_CONVERTED:
            # Локальных предупреждений про ICC-профиль у проверок нет (его находит только
            # PitStop, он идёт уже по результату), поэтому снимаем лишь предупреждения про RGB.
            if record.get("reason") != "icc":
                order.warnings[:] = [text for text in order.warnings if not rgb_warning(text)]
                for item in order.files:
                    item.warnings[:] = [text for text in item.warnings if not rgb_warning(text)]
        else:
            warning = color_failure_warning(record)
            if warning:
                order.warnings.append(warning)

    def _render_pdf_with_callas(
        self,
        pdf_path: Path,
        render_dpi: float,
        target_dir: Path,
        *,
        expected_pages: int | None = None,
    ) -> list[Path]:
        from services.callas import deterministic_job_id

        client = self.render_client
        if client is None:
            raise CallasRenderUnavailableError()

        # Уникальный job_id на операцию: см. комментарий в _merge_page_pdfs.
        # Хеш PDF сюда не входит: из-за случайной части он ничего не определял,
        # а чтение всего файла стоило секунды на больших PDF.
        job_id = deterministic_job_id(
            f"render-{pdf_path.stem}",
            str(int(render_dpi)),
            uuid.uuid4().hex[:12],
        )
        logger.info("callas.render.start pdf=%s job_id=%s dpi=%d", pdf_path.name, job_id, int(render_dpi))
        try:
            kwargs = {"expected_pages": expected_pages} if expected_pages is not None else {}
            pages = client.render(pdf_path, int(render_dpi), job_id=job_id, **kwargs)
            logger.info("callas.render.done pdf=%s job_id=%s pages=%d", pdf_path.name, job_id, len(pages))
            target_dir.mkdir(parents=True, exist_ok=True)
            copied = []
            for number, page in enumerate(pages, start=1):
                target = target_dir / f"page-{number:03d}.png"
                shutil.copyfile(page, target)
                copied.append(target)
            return copied
        finally:
            self._cleanup_callas_job(job_id, client)

    @classmethod
    def _diagnostic_files(cls, order: OrderCheck) -> tuple[list[FileCheck], list[str]]:
        """Файлы диагностического PDF и пропущенные (с причиной).

        Двухстраничный PDF — полный заказ: если рядом лежат ещё файлы сторон, заказ
        красный (``_validate_page_total``), а для просмотра лишние файлы не приклеиваются
        к PDF (иначе 2 + 1 = 3 страницы, заказ 26237111); их превью есть у самих файлов.
        """
        duplex = [item for item in order.files if item.page_count == 2]
        if len(duplex) == 1 and len(order.files) > 1:
            skipped = [
                f"{item.path.name}: лишний файл стороны при двухстраничном PDF"
                for item in order.files if item is not duplex[0]
            ]
            return duplex, skipped
        return cls._ordered_files_for_creation(order), []

    @staticmethod
    def _ordered_files_for_creation(order: OrderCheck) -> list[FileCheck]:
        """Order inputs by production side, while supporting complete PDFs."""
        if len(order.files) == 1 and order.files[0].page_count == 2:
            return list(order.files)
        return sorted(order.files, key=lambda item: 0 if _logical_side(item) == "face" else 1)

    @staticmethod
    def _output_stem(order: OrderCheck, ordered_files: list[FileCheck]) -> str:
        """Choose a stable name even when a one-page PDF has no side suffix."""
        if len(ordered_files) == 1:
            return ordered_files[0].path.stem
        face = next((item for item in ordered_files if _logical_side(item) == "face"), None)
        return (face or ordered_files[0]).path.stem

    @staticmethod
    def _build_page_refs(ordered_files: list[FileCheck]) -> list[_LogicalPageRef]:
        refs: list[_LogicalPageRef] = []
        if len(ordered_files) == 1 and ordered_files[0].page_count == 2:
            item = ordered_files[0]
            for index, page in enumerate(item.pdf_pages):
                rotation = item.pdf_page_rotations.get(page.page_number, 0)
                width_mm, height_mm = _swap_if_rotated(_resized(item, page), rotation)
                refs.append(
                    _LogicalPageRef(
                        source=item,
                        source_page_index=index,
                        expected_side="face" if index == 0 else "back",
                        expected_width_mm=width_mm,
                        expected_height_mm=height_mm,
                        side_rotation_degrees=rotation,
                    )
                )
            return refs

        for item in ordered_files:
            if item.page_count == 1 and item.pdf_pages:
                page = item.pdf_pages[0]
                width_mm, height_mm = _resized(item, page)
                rotation = item.pdf_page_rotations.get(page.page_number, 0)
                page_index = 0
            else:
                width_mm, height_mm = item.actual_width_mm, item.actual_height_mm
                rotation = item.side_rotation_degrees
                page_index = 0
            if width_mm is None or height_mm is None:
                raise ValueError(f"не удалось определить размер страницы: {item.path.name}")
            width_mm, height_mm = _swap_if_rotated((width_mm, height_mm), rotation)
            refs.append(
                _LogicalPageRef(
                    source=item,
                    source_page_index=page_index,
                    expected_side=_logical_side(item),
                    expected_width_mm=width_mm,
                    expected_height_mm=height_mm,
                    side_rotation_degrees=rotation,
                )
            )
        return refs

    def _prepare_page_pdfs(self, page_refs: list[_LogicalPageRef], temporary_dir: Path) -> list[str]:
        """Create page PDFs for rasters and keep incoming PDFs untouched."""
        page_pdfs: list[str] = []
        converted: dict[Path, str] = {}
        for page_number, ref in enumerate(page_refs, start=1):
            item = ref.source
            if _is_pdf_content(item):
                # Исходный PDF или принятое исправление Callas (в т. ч. растра).
                pdf_path = converted.get(item.path)
                if pdf_path is None:
                    pdf_path = self._resize_pdf_if_needed(item, page_number, temporary_dir)
                    pdf_path = self._rotate_pdf_if_needed(item, pdf_path, page_number, temporary_dir)
                    converted[item.path] = pdf_path
                if pdf_path not in page_pdfs:
                    page_pdfs.append(pdf_path)
                continue

            source_image_path, flattened = _flatten_for_pdf(
                item, str(item.path), temporary_dir / f"flattened_{page_number}.tif"
            )
            dpi_arg = f"{item.dpi_x}x{item.dpi_y}"
            canvas = _is_canvas_correction(item)
            if canvas:
                # Без масштабирования: белые поля / обрезка в исходном разрешении.
                resampled_path = temporary_dir / (
                    f"canvas_{page_number}_{ref.expected_side}{item.path.suffix}"
                )
                canvas_image(
                    source_image_path,
                    str(resampled_path),
                    target_width_mm=item.resample_target_mm[0],
                    target_height_mm=item.resample_target_mm[1],
                    source_dpi=(float(item.dpi_x), float(item.dpi_y)),
                    ignore_tiff_layers=item.tiff_layer_count == 1,
                )
                source_image_path = str(resampled_path)
            elif item.needs_resample and item.resample_target_mm:
                resampled_path = temporary_dir / (
                    f"resampled_{page_number}_{ref.expected_side}{item.path.suffix}"
                )
                resample_image(
                    source_image_path,
                    str(resampled_path),
                    target_width_mm=item.resample_target_mm[0],
                    target_height_mm=item.resample_target_mm[1],
                    target_dpi=self.profile.target_dpi,
                    rotation_degrees=item.rotation_degrees,
                    ignore_tiff_layers=item.tiff_layer_count == 1,
                )
                source_image_path = str(resampled_path)
                dpi_arg = str(self.profile.target_dpi)

            if item.side_rotation_degrees:
                # Поворот на ±90° после коррекции размера в собственной ориентации стороны:
                # пиксели только переставляются (без ресэмпла), DPI по осям меняются местами.
                rotated_path = temporary_dir / f"rotated_{page_number}_{ref.expected_side}.tif"
                resampled_dpi = item.needs_resample and item.resample_target_mm and not canvas
                if not resampled_dpi:
                    dpi_arg = f"{item.dpi_y}x{item.dpi_x}"
                rotate_image(
                    source_image_path,
                    str(rotated_path),
                    item.side_rotation_degrees,
                    density=dpi_arg,
                    ignore_tiff_layers=item.tiff_layer_count == 1,
                )
                source_image_path = str(rotated_path)

            page_path = temporary_dir / f"{page_number}_{ref.expected_side}.pdf"
            _convert_raster_page(item, source_image_path, page_path, dpi_arg, self.strip_icc_cmyk)
            if canvas:
                item.processing_actions.append({
                    "kind": "size_correction", "method": METHOD_CANVAS,
                    "target_mm": list(item.resample_target_mm),
                    "dpi": [item.dpi_x, item.dpi_y],
                })
            elif item.needs_resample and item.resample_target_mm:
                if item.downsampled_from_dpi is not None:
                    item.processing_actions.append({
                        "kind": "dpi_downsample", "from_dpi": item.downsampled_from_dpi,
                        "target_dpi": self.profile.target_dpi,
                        "target_mm": list(item.resample_target_mm),
                    })
                else:
                    item.processing_actions.append({
                        "kind": "size_correction", "target_mm": list(item.resample_target_mm),
                        "target_dpi": self.profile.target_dpi, "rotation_degrees": item.rotation_degrees,
                    })
            if item.side_rotation_degrees:
                item.processing_actions.append({
                    "kind": "side_rotation", "degrees": item.side_rotation_degrees,
                    "side": ref.expected_side, "method": "imagemagick",
                })
            _record_flatten(item, flattened)
            converted[item.path] = str(page_path)
            page_pdfs.append(str(page_path))
        return page_pdfs

    def _resize_pdf_if_needed(self, item: FileCheck, page_number: int, temporary_dir: Path) -> str:
        """Исходный PDF или его копия, приведённая к формату QuickFix callas."""
        if not (item.needs_resample and item.pdf_resize_plans):
            return str(item.input_path)
        if self.pdf_resizer is None:
            raise ValueError("коррекция размера PDF запланирована, но callas QuickFix не настроен")
        resized = temporary_dir / f"resized_{page_number}_{item.path.stem}.pdf"
        plans = dict(item.pdf_resize_plans)
        self.pdf_resizer(item.input_path, resized, plans, self._bleed_mm(item), item.path.stem)
        item.processing_actions.append({
            "kind": "size_correction",
            "method": "callas_quickfix",
            "target_mm": list(item.resample_target_mm or ()),
            "pages": [
                {
                    "page": number,
                    "method": plan.method,
                    "scale": [round(value, 5) for value in plan.scale],
                    "crop_mm": list(plan.crop_mm),
                    "enlarge_mm": list(plan.enlarge_mm),
                    **(
                        {"edges_mm": list(plan.edges_mm), "client_box": plan.client_box}
                        if getattr(plan, "edges_mm", None) is not None else {}
                    ),
                }
                for number, plan in sorted(plans.items())
            ],
        })
        return str(resized)

    def _rotate_pdf_if_needed(
        self, item: FileCheck, pdf_path: str, page_number: int, temporary_dir: Path
    ) -> str:
        """Копия PDF с повёрнутой страницей стороны (callas, поворот «запечён», без /Rotate)."""
        if not item.pdf_page_rotations:
            return pdf_path
        if self.pdf_rotator is None:
            raise ValueError("поворот стороны PDF запланирован, но поворот callas не настроен")
        rotated = temporary_dir / f"rotated_{page_number}_{item.path.stem}.pdf"
        rotations = dict(item.pdf_page_rotations)
        self.pdf_rotator(Path(pdf_path), rotated, rotations, item.path.stem)
        for page, degrees in sorted(rotations.items()):
            item.processing_actions.append({
                "kind": "side_rotation", "degrees": degrees, "page": page,
                "side": ("face" if page == 1 else "back") if item.page_count == 2 else _logical_side(item),
                "method": "callas",
            })
        return str(rotated)

    def _render_pdf_pages(self, pdf_path: Path, validation_dir: Path) -> list[Path]:
        """Контрольный рендер callas: доказывает, что PDF открывается; возвращает PNG страниц."""
        if not pdf_path.is_file() or pdf_path.stat().st_size == 0:
            raise ValueError("итоговый PDF не создан или файл пуст.")
        try:
            with stage_timing.stage("control_render"):
                return self._render_pdf_with_callas(pdf_path, 72, validation_dir)
        except CallasRenderUnavailableError:
            raise
        except Exception as exc:
            raise ValueError(f"итоговый PDF повреждён или не открывается в callas: {exc}") from exc

    def _validate_created_pdf(
        self,
        pdf_path: Path,
        page_refs: list[_LogicalPageRef],
        validation_dir: Path,
    ) -> None:
        """Render the final PDF and verify readability, page count, order and page sizes.

        Размер страницы берётся из боксов итогового PDF (``inspect_pdf``) — тем же способом,
        что и ожидаемый размер исходника. Пиксели контрольного рендера 72 DPI — только
        запасной вариант: callas округляет страницу вниз и теряет ещё до 1 px (до ~0.7 мм),
        а ``/Rotate`` в рендере меняет ориентацию (заказы 26242148, 26241885).
        """
        rendered_pages = self._render_pdf_pages(pdf_path, validation_dir)
        if len(rendered_pages) != len(page_refs):
            raise ValueError(
                f"в итоговом PDF {len(rendered_pages)} страниц; ожидалось {len(page_refs)}"
            )
        box_sizes = _pdf_page_sizes_mm(pdf_path, len(page_refs))
        final_sizes: list[tuple[float, float]] = []

        for page_number, (rendered_page, ref) in enumerate(zip(rendered_pages, page_refs), start=1):
            source = ref.source
            expected = (ref.expected_width_mm, ref.expected_height_mm)
            if source.needs_resample and source.resample_target_mm and not _is_pdf_content(source):
                expected = _swap_if_rotated(tuple(source.resample_target_mm), ref.side_rotation_degrees)
            if box_sizes is not None:
                actual = box_sizes[page_number - 1]
                validation_tolerance = max(self.tolerance_mm, 0.6)
            else:
                page_meta = inspect_file(str(rendered_page))
                # Контрольный рендер callas выполняется при 72 DPI: 1 px = 1 pt.
                width_px = getattr(page_meta, "width_px", None)
                height_px = getattr(page_meta, "height_px", None)
                if width_px and height_px:
                    actual = (width_px * 25.4 / 72.0, height_px * 25.4 / 72.0)
                else:
                    actual = (page_meta.width_mm, page_meta.height_mm)
                # Округление вниз плюс до 1 px потери рендера callas: два шага по 0.35 мм.
                validation_tolerance = max(self.tolerance_mm, 0.75)
            # 50×90 и 90×50 равноправны (поворот /Rotate меняет ориентацию, не размер).
            if not any(
                all(abs(a - e) <= validation_tolerance for a, e in zip(actual, candidate))
                for candidate in (expected, (expected[1], expected[0]))
            ):
                raise ValueError(
                    f"страница {page_number} ({ref.expected_side}) имеет размер "
                    f"{actual[0]:.1f}x{actual[1]:.1f} мм; ожидалось "
                    f"{expected[0]:.1f}x{expected[1]:.1f} мм"
                )

            final_sizes.append(tuple(actual))
            expected_side = "face" if page_number == 1 else "back"
            if ref.expected_side != expected_side:
                raise ValueError(
                    f"нарушен порядок страниц: страница {page_number} должна быть {expected_side}"
                )
        if any(ref.side_rotation_degrees for ref in page_refs):
            # Сторона повёрнута ради совмещения: все страницы итогового PDF одной ориентации.
            orientations = [self._orientation(*size) for size in final_sizes]
            if len(set(orientations)) > 1:
                listed = ", ".join(
                    f"стр. {number} {size[0]:.1f}x{size[1]:.1f} мм"
                    for number, size in enumerate(final_sizes, start=1)
                )
                raise ValueError(
                    "после автоматического поворота стороны страницы итогового PDF "
                    f"разной ориентации: {listed}"
                )

    def copy_failed_to_troubles(
        self,
        orders: list[OrderCheck],
        troubles_dir: Path,
    ) -> list[tuple[Path, Path, str | None]]:
        """Copy rejected inputs and a readable reason file without changing originals.

        Files of the given failed *orders* are copied on every call.  The
        unparsed/unsupported files of the run are copied by the first call for
        a given *troubles_dir* only (thread-safe), not once per failed order.
        """
        rejected: list[tuple[FileCheck, list[str], str]] = []
        for order in orders:
            if order.passed:
                continue
            order_reasons = [f"Ошибка заказа: {message}" for message in order.errors]
            for item in order.files:
                rejected.append((item, item.errors + order_reasons, order.order_id))

        with self._troubles_extras_lock:
            claim_extras = troubles_dir not in self._troubles_extras_claimed
            if claim_extras:
                self._troubles_extras_claimed.add(troubles_dir)
        if claim_extras:
            for item in self.unparsed:
                rejected.append((item, item.errors, "UNPARSED"))

            for item in self.unsupported:
                rejected.append((item, item.errors, "UNSUPPORTED"))

        results = []
        for item, reasons, group_name in rejected:
            target_dir = troubles_dir / group_name
            target_path = target_dir / item.path.name
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item.path, target_path)
                reason_path = target_dir / f"{item.path.name}.error.txt"
                reason_text = "\n".join(f"- {reason}" for reason in reasons)
                reason_path.write_text(
                    f"Файл: {item.path.name}\nСтатус: НЕ ОБРАБОТАН\nПричины:\n{reason_text}\n",
                    encoding="utf-8",
                )
                results.append((item.path, target_path, None))
            except Exception as exc:
                results.append((item.path, target_path, str(exc)))
        return results

    def copy_pdf_failure_to_troubles(
        self,
        order: OrderCheck,
        troubles_dir: Path,
        reason: str,
    ) -> list[tuple[Path, Path, str | None]]:
        """Route an order that passed input checks but failed PDF creation."""
        results = []
        target_dir = troubles_dir / order.order_id
        for item in order.files:
            target_path = target_dir / item.path.name
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item.path, target_path)
                reason_path = target_dir / f"{item.path.name}.error.txt"
                reason_path.write_text(
                    f"Файл: {item.path.name}\nСтатус: PDF НЕ СОЗДАН\nПричина:\n- {reason}\n",
                    encoding="utf-8",
                )
                results.append((item.path, target_path, None))
            except Exception as exc:
                results.append((item.path, target_path, str(exc)))
        return results

    def generate_pdf_previews(
        self,
        pdf_path: Path,
        preview_dir: Path,
        render_dpi: float = 150.0,
        safe_zone_mm: float | None = None,
        bleed_mm: float | None = None,
        page_names: Optional[list[str]] = None,
        fold_overlay: Mapping[str, object] | None = None,
    ) -> list[Path]:
        """Render PDF previews with standard frames or confirmed fold guides."""
        safe_zone_mm = self.profile.safe_zone_mm if safe_zone_mm is None else safe_zone_mm
        # Линия реза на превью исторически имеет толщину 1 мм; это не вылет.
        bleed_mm = 1.0 if bleed_mm is None else bleed_mm

        preview_dir.mkdir(parents=True, exist_ok=True)
        created_previews: list[Path] = []

        with share_temp_dir(
            prefix=f".preview_{pdf_path.stem}_", dir=preview_work_dir(preview_dir / ".preview")
        ) as temp_dir:
            temp_path = Path(temp_dir)
            self._render_pdf_with_callas(pdf_path, render_dpi, temp_path)

            rendered_pages = sorted(temp_path.glob("page-*.png"))
            if not rendered_pages:
                raise ValueError("не удалось извлечь страницы из PDF")

            total_pages = len(rendered_pages)
            for idx, rendered_page in enumerate(rendered_pages, start=1):
                meta = inspect_file(str(rendered_page))
                if page_names and idx <= len(page_names):
                    base_name = page_names[idx - 1]
                    preview_filename = f"{base_name}_preview{preview_extension()}"
                elif total_pages == 1:
                    preview_filename = f"{pdf_path.stem}_preview{preview_extension()}"
                else:
                    preview_filename = f"{pdf_path.stem}_page{idx}_preview{preview_extension()}"

                output_preview_path = preview_dir / preview_filename
                page_overlay = self._overlay_for_page(fold_overlay, idx)
                generate_preview(
                    input_path=str(rendered_page),
                    output_preview_path=str(output_preview_path),
                    dpi=meta.dpi or render_dpi,
                    w_px=meta.width_px,
                    h_px=meta.height_px,
                    safe_zone_mm=safe_zone_mm,
                    bleed_mm=bleed_mm,
                    fold_overlay=page_overlay,
                    full_preview_path=str(full_preview_cache_path(output_preview_path)),
                )
                created_previews.append(output_preview_path)

        return created_previews

    def generate_previews_for_all(
        self,
        pdf_paths: list[Path],
        preview_dir: Path,
        pdf_page_names_map: Optional[dict[Path, list[str]]] = None,
        fold_overlays_by_pdf: Optional[dict[Path, Mapping[str, object]]] = None,
    ) -> list[tuple[Path, list[Path], str | None]]:
        """Генерирует превью с рамками для всех передаваемых PDF файлов."""
        results = []
        pdf_map = pdf_page_names_map or {}
        overlays_map = fold_overlays_by_pdf or {}
        def create_one(pdf_path: Path) -> tuple[Path, list[Path], str | None]:
            try:
                previews = self.generate_pdf_previews(
                    pdf_path,
                    preview_dir,
                    page_names=pdf_map.get(pdf_path),
                    fold_overlay=overlays_map.get(pdf_path),
                )
                return pdf_path, previews, None
            except Exception as exc:
                return pdf_path, [], str(exc)

        with ThreadPoolExecutor(
            max_workers=self._preview_worker_count(len(pdf_paths)),
            thread_name_prefix="image-magic-preview",
        ) as executor:
            # executor.map preserves the input order, which is part of the
            # API consumed by the adapter and UI.
            results.extend(executor.map(create_one, pdf_paths))
        return results

    def generate_previews_for_files(
        self,
        files: list[FileCheck],
        preview_dir: Path,
        fold_overlays_by_file: Optional[dict[Path, Mapping[str, object]]] = None,
    ) -> list[tuple[FileCheck, list[Path], str | None]]:
        """Generate previews directly from every available source file.

        Unlike ``generate_previews_for_all``, this method deliberately does
        not depend on a successfully assembled production PDF.  A source file
        can therefore still be reviewed when it fails prepress validation.
        """
        overlays_map = fold_overlays_by_file or {}

        def create_one(file_check: FileCheck) -> tuple[FileCheck, list[Path], str | None]:
            try:
                overlay = self._overlay_for_file(overlays_map.get(file_check.path), file_check)
                if _is_pdf_content(file_check):
                    page_count = file_check.page_count or 1
                    if page_count == 2 and file_check.parsed.back_colors > 0:
                        # One two-page PDF is a complete duplex layout.  Give
                        # its previews semantic names so every downstream
                        # consumer (the UI and Sborka return collage) can
                        # distinguish the face from the back.
                        page_names = [
                            f"{file_check.path.stem}_face",
                            f"{file_check.path.stem}_back",
                        ]
                        if overlay is not None:
                            overlay["page_sides"] = {1: "face", 2: "back"}
                    elif page_count == 1:
                        page_names = [file_check.path.stem]
                    else:
                        page_names = [
                            f"{file_check.path.stem}_page{page_number}"
                            for page_number in range(1, page_count + 1)
                        ]
                    previews = self.generate_pdf_previews(
                        file_check.input_path,
                        preview_dir,
                        page_names=page_names,
                        fold_overlay=overlay,
                    )
                else:
                    meta = inspect_file(str(file_check.path))
                    preview_path = preview_dir / f"{file_check.path.stem}_preview{preview_extension()}"
                    generate_preview(
                        input_path=str(file_check.path),
                        output_preview_path=str(preview_path),
                        dpi=meta.dpi or 300.0,
                        w_px=meta.width_px,
                        h_px=meta.height_px,
                        safe_zone_mm=self.profile.safe_zone_mm,
                        bleed_mm=1.0,
                        fold_overlay=overlay,
                        full_preview_path=str(full_preview_cache_path(preview_path)),
                    )
                    previews = [preview_path]
                return file_check, previews, None
            except Exception as exc:
                return file_check, [], str(exc)

        results: list[tuple[FileCheck, list[Path], str | None]] = []
        with ThreadPoolExecutor(
            max_workers=self._preview_worker_count(len(files)),
            thread_name_prefix="image-magic-preview",
        ) as executor:
            results.extend(executor.map(create_one, files))
        return results

    @staticmethod
    def _overlay_for_page(
        overlay: Mapping[str, object] | None,
        page_number: int,
    ) -> dict[str, object] | None:
        """Return a page-specific overlay without mutating caller-owned data."""
        if overlay is None:
            return None
        resolved = dict(overlay)
        resolved.pop("span_mm", None)
        page_sides = resolved.pop("page_sides", None)
        if isinstance(page_sides, Mapping):
            side = page_sides.get(page_number, page_sides.get(str(page_number)))
            if side is not None:
                resolved["side"] = side
        return resolved

    @staticmethod
    def _overlay_for_file(
        overlay: Mapping[str, object] | None,
        file_check: FileCheck,
    ) -> dict[str, object] | None:
        resolved = BatchProcessor._overlay_for_page(overlay, 1)
        if resolved is None:
            return None
        # The axis stays automatic unless the caller set it; the trim is the
        # finished format from the file name (any orientation: the renderer
        # picks the one closest to the picture).  ``span_mm`` is obsolete.
        resolved.pop("span_mm", None)
        if file_check.parsed:
            resolved.setdefault("side", file_check.parsed.side or "face")
            if file_check.parsed.width_mm and file_check.parsed.height_mm:
                resolved.setdefault(
                    "trim_mm",
                    [float(file_check.parsed.width_mm), float(file_check.parsed.height_mm)],
                )
        return resolved
