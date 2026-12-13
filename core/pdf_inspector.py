"""Read-only inspection of incoming PDF files.

This module deliberately does not normalize, rasterize, recolor, or save the
document being inspected.  It reports facts which the order-processing layer
can later compare with the order rules.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pymupdf


MAX_SUPPORTED_PAGES = 2


def pages_text(count: int) -> str:
    """«1 страница», «3 страницы», «15 страниц»."""
    tail = count % 100
    if 11 <= tail <= 14:
        word = "страниц"
    elif count % 10 == 1:
        word = "страница"
    elif 2 <= count % 10 <= 4:
        word = "страницы"
    else:
        word = "страниц"
    return f"{count} {word}"


POINTS_PER_INCH = 72.0
MM_PER_INCH = 25.4


@dataclass(frozen=True)
class PdfImageInfo:
    page_number: int
    width_px: int
    height_px: int
    colorspace: int | None
    colorspace_name: str | None
    bits_per_component: int | None
    bbox: tuple[float, float, float, float]
    xref: int | None
    has_mask: bool
    xres: int | None
    yres: int | None
    effective_dpi_x: float | None
    effective_dpi_y: float | None
    # Матрица изображения (a, b, c, d, e, f) из MuPDF; по ней считается разрешение.
    transform: tuple[float, float, float, float, float, float] | None = None
    # Градиентная «лесенка» (CorelDRAW X7 пишет градиент inline-картинкой 256×1): по одной
    # из осей один-два пикселя, разрешение не определено — в проверке DPI не участвует.
    is_gradient_ramp: bool = False
    # Рамка изображения пересекает страницу с положительной площадью.
    visible: bool = True

    @property
    def counts_for_resolution(self) -> bool:
        """Участвует ли изображение в проверке разрешения (не градиент и видно на странице)."""
        return self.visible and not self.is_gradient_ramp


def union_area_share(
    boxes: "list[tuple[float, float, float, float]]",
    page_rect: tuple[float, float, float, float],
) -> float:
    """Доля страницы, закрытая объединением прямоугольников (обрезаются по странице)."""
    px0, py0, px1, py1 = page_rect
    page_area = (px1 - px0) * (py1 - py0)
    if page_area <= 0:
        return 1.0
    clipped = [
        (max(b[0], px0), max(b[1], py0), min(b[2], px1), min(b[3], py1)) for b in boxes
    ]
    clipped = [b for b in clipped if b[2] > b[0] and b[3] > b[1]]
    if not clipped:
        return 0.0
    xs = sorted({v for b in clipped for v in (b[0], b[2])})
    covered = 0.0
    for left, right in zip(xs, xs[1:]):
        spans = sorted(
            (b[1], b[3]) for b in clipped if b[0] <= left and b[2] >= right
        )
        top = bottom = None
        length = 0.0
        for start, end in spans:
            if top is None:
                top, bottom = start, end
            elif start > bottom:
                length += bottom - top
                top, bottom = start, end
            else:
                bottom = max(bottom, end)
        if top is not None:
            length += bottom - top
        covered += length * (right - left)
    return min(1.0, covered / page_area)


@dataclass(frozen=True)
class PdfPageInfo:
    page_number: int
    width_mm: float
    height_mm: float
    mediabox: tuple[float, float, float, float]
    cropbox: tuple[float, float, float, float]
    trimbox: tuple[float, float, float, float]
    bleedbox: tuple[float, float, float, float]
    artbox: tuple[float, float, float, float]
    rotation: int
    images: tuple[PdfImageInfo, ...]
    content_type: str
    # Фоновые объекты (заливка, изображение, градиент), закрывающие всю страницу и
    # выходящие за её край: (запас по ширине, запас по высоте) в мм — наименьший
    # выход объекта за левый/правый и верхний/нижний край MediaBox. По ним коррекция
    # размера решает, можно ли показать скрытые вылеты, раздвинув страницу.
    hidden_margins_mm: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True)
class PdfInspection:
    path: str
    page_count: int = 0
    pages: tuple[PdfPageInfo, ...] = ()
    encrypted: bool = False
    repaired: bool = False
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def is_valid(self) -> bool:
        return not self.errors


def _rect_tuple(rect: Any) -> tuple[float, float, float, float]:
    return tuple(float(value) for value in (rect.x0, rect.y0, rect.x1, rect.y1))


def _mm(value_pt: float) -> float:
    return value_pt * MM_PER_INCH / POINTS_PER_INCH


def _effective_dpi(pixels: int, extent_pt: float) -> float | None:
    if pixels <= 0 or extent_pt <= 0:
        return None
    return pixels * POINTS_PER_INCH / extent_pt


RAMP_MAX_PIXELS = 2
_MIN_AXIS_PT = 1e-6


def _matrix_dpi(
    width: int, height: int, transform: Any
) -> tuple[float, float] | None:
    """dpi по осям изображения из его матрицы: ``px * 72 / длина образа оси``.

    В отличие от рамки (bbox) верно для повёрнутых и скошенных изображений: у картинки
    2481×3508 px, повёрнутой на 90° при 300 ppi, рамка даёт 212, матрица — 300.
    """
    try:
        a, b, c, d = (float(transform[i]) for i in range(4))
    except (TypeError, ValueError, IndexError):
        return None
    horizontal = math.hypot(a, b)
    vertical = math.hypot(c, d)
    if width <= 0 or height <= 0 or horizontal <= _MIN_AXIS_PT or vertical <= _MIN_AXIS_PT:
        return None
    return width * POINTS_PER_INCH / horizontal, height * POINTS_PER_INCH / vertical


def _image_info(
    page_number: int, raw: dict[str, Any], page_rect: tuple[float, float, float, float] | None = None
) -> PdfImageInfo:
    bbox = tuple(float(value) for value in raw["bbox"])
    bbox_width = bbox[2] - bbox[0]
    bbox_height = bbox[3] - bbox[1]
    width = int(raw.get("width", 0))
    height = int(raw.get("height", 0))
    matrix = _matrix_dpi(width, height, raw.get("transform"))
    if matrix is not None:
        dpi_x, dpi_y = matrix
        transform = tuple(float(raw["transform"][i]) for i in range(6))
    else:
        dpi_x, dpi_y = _effective_dpi(width, bbox_width), _effective_dpi(height, bbox_height)
        transform = None
    visible = True
    if page_rect is not None:
        visible = (
            min(bbox[2], page_rect[2]) - max(bbox[0], page_rect[0]) > 0
            and min(bbox[3], page_rect[3]) - max(bbox[1], page_rect[1]) > 0
        )
    return PdfImageInfo(
        page_number=page_number,
        width_px=width,
        height_px=height,
        colorspace=raw.get("colorspace"),
        colorspace_name=raw.get("cs-name"),
        bits_per_component=raw.get("bpc"),
        bbox=bbox,
        xref=raw.get("xref"),
        has_mask=bool(raw.get("has-mask", False)),
        xres=raw.get("xres"),
        yres=raw.get("yres"),
        effective_dpi_x=dpi_x,
        effective_dpi_y=dpi_y,
        transform=transform,
        is_gradient_ramp=0 < min(width, height) <= RAMP_MAX_PIXELS,
        visible=visible,
    )


_TEXT_LOG_KINDS = frozenset({"fill-text", "stroke-text", "ignore-text"})
_VECTOR_LOG_KINDS = frozenset({"fill-path", "stroke-path", "fill-shade"}) | _TEXT_LOG_KINDS


def _page_content_type(
    page: pymupdf.Page,
    images: tuple[PdfImageInfo, ...],
    log: list[tuple[str, Any]] | None = None,
) -> str:
    # Только для показа (DTO ``pdf_content_type``), решений не принимает. При готовом
    # get_bboxlog() ответ берётся из него (текст и контуры — его «*-text»/«*-path»,
    # градиент — «fill-shade»), без повторных проходов get_text/get_cdrawings.
    # Текст — ещё и по дешёвому get_text("blocks"): MuPDF не пишет в журнал текст,
    # целиком срезанный клипом, а get_text его видит (заказ 26356542).
    if not images:
        return "vector"
    if log is not None:
        has_vector = any(kind in _VECTOR_LOG_KINDS for kind, _rect in log) or any(
            block[6] == 0 for block in page.get_text("blocks")
        )
        if images and has_vector:
            return "mixed"
        return "raster" if images else "vector"
    # get_image_info() reports displayed images only.  Drawings and text are
    # the observable vector/text content; PDF resource streams alone are not
    # treated as vector content.
    # Only a boolean answer is needed, so use the cheap "blocks" extraction
    # (block[6] is the block type, 0 = text) and short-circuit before the
    # drawings scan; "rawdict" and get_drawings() are very slow on large PDFs.
    has_text = any(block[6] == 0 for block in page.get_text("blocks"))
    has_vector = has_text or bool(page.get_cdrawings())
    if images and has_vector:
        return "mixed"
    if images:
        return "raster"
    return "vector"


_BACKGROUND_KINDS = {"fill-path", "fill-image", "fill-shade"}
_HIDDEN_EPSILON_MM = 0.05


_NO_LOG = object()


def _hidden_margins(page: pymupdf.Page, log: Any = _NO_LOG) -> tuple[tuple[float, float], ...]:
    """Запасы фоновых объектов за краем страницы (см. ``PdfPageInfo.hidden_margins_mm``).

    ``log`` — уже прочитанный ``page.get_bboxlog()`` (``None`` — прочитать не удалось).
    """
    # Координаты bboxlog отсчитываются от CropBox; при CropBox ≠ MediaBox не гадаем.
    if page.cropbox != page.mediabox:
        return ()
    if log is _NO_LOG:
        log = _safe_bboxlog(page)
    if log is None:
        return ()
    width, height = page.rect.width, page.rect.height
    margins: set[tuple[float, float]] = set()
    for kind, rect in log:
        if kind not in _BACKGROUND_KINDS:
            continue
        x0, y0, x1, y1 = rect
        hx = _mm(min(-x0, x1 - width))
        hy = _mm(min(-y0, y1 - height))
        if hx >= -_HIDDEN_EPSILON_MM and hy >= -_HIDDEN_EPSILON_MM and max(hx, hy) > _HIDDEN_EPSILON_MM:
            margins.add((round(max(hx, 0.0), 3), round(max(hy, 0.0), 3)))
    return tuple(sorted(margins, reverse=True))


def _safe_bboxlog(page: pymupdf.Page) -> list[tuple[str, Any]] | None:
    try:
        return page.get_bboxlog()
    except Exception:  # noqa: BLE001 — без журнала каждый потребитель ведёт себя как раньше
        return None


SCOPE_FULL = "full"
SCOPE_GEOMETRY = "geometry"
INSPECT_SCOPES = frozenset({SCOPE_FULL, SCOPE_GEOMETRY})


def _inspect_page(page: pymupdf.Page, page_number: int, scope: str = SCOPE_FULL) -> PdfPageInfo:
    mediabox = _rect_tuple(page.mediabox)
    if scope == SCOPE_GEOMETRY:
        # Только боксы и /Rotate: содержимое страницы не разбирается (images пусты,
        # content_type "unknown", hidden_margins_mm пусты — не для решений по содержимому).
        images: tuple[PdfImageInfo, ...] = ()
        content_type = "unknown"
        hidden: tuple[tuple[float, float], ...] = ()
    else:
        # Один проход get_bboxlog() на страницу — общий для изображений, вылетов и типа.
        log = _safe_bboxlog(page)
        images = tuple(
            _image_info(page_number, raw, (0.0, 0.0, float(page.rect.width), float(page.rect.height)))
            for raw in displayed_images(page, log=log if log is not None else _NO_LOG)
        )
        content_type = _page_content_type(page, images, log)
        hidden = _hidden_margins(page, log)
    return PdfPageInfo(
        page_number=page_number,
        width_mm=_mm(page.mediabox.width),
        height_mm=_mm(page.mediabox.height),
        mediabox=mediabox,
        cropbox=_rect_tuple(page.cropbox),
        trimbox=_rect_tuple(page.trimbox),
        bleedbox=_rect_tuple(page.bleedbox),
        artbox=_rect_tuple(page.artbox),
        rotation=int(page.rotation),
        images=images,
        content_type=content_type,
        hidden_margins_mm=hidden,
    )


def inspect_pdf(path: str | Path, scope: str = SCOPE_FULL) -> PdfInspection:
    """Inspect *path* without modifying it.

    ``scope="geometry"`` reads only page count, boxes and rotation (no content
    walk): page ``images`` are empty, ``content_type`` is ``"unknown"`` and
    ``hidden_margins_mm`` is empty.

    Errors are returned in ``PdfInspection.errors`` so callers can present a
    useful diagnostic and route the source to Troubles.  The function does
    not infer 4-0 / 4-4 rules and does not use filename conventions.
    """

    if scope not in INSPECT_SCOPES:
        raise ValueError(f"unknown inspect scope: {scope!r}")
    source = Path(path)
    errors: list[str] = []
    warnings: list[str] = []
    if not source.exists():
        return PdfInspection(str(source), errors=("PDF file does not exist",))
    if not source.is_file():
        return PdfInspection(str(source), errors=("PDF path is not a file",))
    if source.stat().st_size == 0:
        return PdfInspection(str(source), errors=("PDF file is empty",))

    try:
        document = pymupdf.open(str(source))
    except Exception as exc:
        return PdfInspection(
            str(source),
            errors=(f"PDF cannot be opened: {exc}",),
        )

    try:
        encrypted = bool(document.is_encrypted)
        repaired = bool(document.is_repaired)
        page_count = document.page_count
        if encrypted:
            errors.append("Encrypted PDF files are not supported")
        if repaired:
            errors.append("PDF required structural repair while opening")
        if page_count == 0:
            errors.append("PDF contains no pages")
        elif page_count > MAX_SUPPORTED_PAGES:
            errors.append(
                f"PDF содержит {pages_text(page_count)}; допускается не более "
                f"{MAX_SUPPORTED_PAGES} (лицо и оборот) — пришлите каждую сторону "
                "отдельной страницей одного заказа"
            )

        pages: list[PdfPageInfo] = []
        if not encrypted:
            for index in range(page_count):
                try:
                    pages.append(_inspect_page(document[index], index + 1, scope))
                except Exception as exc:
                    errors.append(f"Page {index + 1} cannot be inspected: {exc}")
        return PdfInspection(
            path=str(source),
            page_count=page_count,
            pages=tuple(pages),
            encrypted=encrypted,
            repaired=repaired,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )
    finally:
        document.close()


def expected_page_count_error(actual_page_count: int, expected_page_count: int) -> str | None:
    """Return a diagnostic when a document has the wrong page count.

    This intentionally accepts counts, not filenames or order models.  The
    order layer can use it for its own 4-0 / 4-4 policy.
    """

    if actual_page_count != expected_page_count:
        return (
            f"PDF contains {actual_page_count} pages; expected "
            f"{expected_page_count}"
        )
    return None


# --------------------------------------------------------------------------- shadings
# MuPDF отдаёт в get_image_info() не только изображения, но и градиенты (оператор ``sh`` и
# заливка узором-градиентом): «картинку» без xref в DeviceRGB, по пикселю на пункт, то есть
# 72 dpi. Из-за этого CMYK-градиент давал ложные «effective DPI 72; требуется не менее 250»
# и «растровое изображение имеет RGB colorspace» (проверено на 312 файлах прода, 2026-11-22).
# Настоящее изображение без xref (inline ``BI … EI``) в get_bboxlog() — «fill-image» с той же
# рамкой, градиент — «fill-shade» с бесконечной рамкой; по этому и отличаем.
_IMAGE_LOG_KINDS = frozenset({"fill-image", "fill-imgmask"})
_IMAGE_BBOX_TOLERANCE_PT = 0.5


def displayed_images(page: pymupdf.Page, *, log: Any = _NO_LOG) -> list[dict[str, Any]]:
    """``page.get_image_info(xrefs=True)`` без псевдо-изображений градиентов (см. выше).

    ``log`` — уже прочитанный ``page.get_bboxlog()``, чтобы не проходить страницу ещё раз
    (``None`` — прочитать не удалось: изображения остаются как есть).
    """
    infos = page.get_image_info(xrefs=True)
    if all(raw.get("xref") for raw in infos):
        return infos
    if log is _NO_LOG:
        log = _safe_bboxlog(page)
    if log is None:  # без журнала оставляем как было (консервативно)
        return infos
    image_rects = [tuple(rect) for kind, rect in log if kind in _IMAGE_LOG_KINDS]

    def drawn_as_image(bbox: Any) -> bool:
        return any(
            all(abs(float(bbox[i]) - float(rect[i])) <= _IMAGE_BBOX_TOLERANCE_PT for i in range(4))
            for rect in image_rects
        )

    return [raw for raw in infos if raw.get("xref") or drawn_as_image(raw.get("bbox") or ())]


_REF_VALUE = re.compile(r"^(\d+)\s+0\s+R$")
_NAMED_REF = re.compile(r"/[^\s/<>\[\]()]+\s*(\d+)\s+0\s+R")
_MAX_RESOURCE_DEPTH = 8


def _resolve(document: pymupdf.Document, kind: str, value: str) -> str:
    if kind == "xref":
        match = _REF_VALUE.match(value.strip())
        if match:
            return document.xref_object(int(match.group(1)), compressed=True)
    return value


def _colorspace_is_rgb(document: pymupdf.Document, value: str, depth: int = 0) -> bool:
    """DeviceRGB, CalRGB, ICCBased с N 3 и Indexed по ним. Separation/DeviceN — нет (плашки)."""
    if depth > 4:
        return False
    value = value.strip()
    match = _REF_VALUE.match(value)
    if match:
        value = document.xref_object(int(match.group(1)), compressed=True).strip()
    if value.startswith("/"):
        return value.split()[0] in ("/DeviceRGB", "/CalRGB", "/RGB")
    if not value.startswith("["):
        return False
    inner = value[1:].lstrip()
    if inner.startswith("/CalRGB"):
        return True
    if inner.startswith("/ICCBased"):
        ref = re.match(r"/ICCBased\s*(\d+)\s+0\s+R", inner)
        if not ref:
            return False
        kind, n = document.xref_get_key(int(ref.group(1)), "N")
        return kind == "int" and n.strip() == "3"
    if inner.startswith("/Indexed") or inner.startswith("/I "):
        base = re.match(r"/(?:Indexed|I)\s*(/\w+|\d+\s+0\s+R|\[[^\]]*\])", inner)
        return bool(base) and _colorspace_is_rgb(document, base.group(1), depth + 1)
    return False


def _has_rgb_shading(document: pymupdf.Document, page: pymupdf.Page) -> bool:
    """Есть ли на странице (с формами и узорами) градиент в RGB; см. ``displayed_images``."""
    seen: set[int] = set()

    def shading_is_rgb(shading_xref: int) -> bool:
        kind, value = document.xref_get_key(shading_xref, "ColorSpace")
        return kind != "null" and _colorspace_is_rgb(document, value)

    def walk(owner: int, depth: int) -> bool:
        if owner in seen or depth > _MAX_RESOURCE_DEPTH:
            return False
        seen.add(owner)
        for key in ("Shading", "Pattern", "XObject"):
            kind, value = document.xref_get_key(owner, f"Resources/{key}")
            if kind in ("null", "none"):
                continue
            for ref in _NAMED_REF.findall(_resolve(document, kind, value)):
                xref = int(ref)
                if key == "Shading":
                    if shading_is_rgb(xref):
                        return True
                elif key == "Pattern":
                    pattern_type = document.xref_get_key(xref, "PatternType")[1].strip()
                    if pattern_type == "2":
                        shading_kind, shading = document.xref_get_key(xref, "Shading")
                        match = _REF_VALUE.match(shading.strip()) if shading_kind == "xref" else None
                        if match and shading_is_rgb(int(match.group(1))):
                            return True
                        if shading_kind == "dict" and re.search(r"/ColorSpace\s*/(?:DeviceRGB|CalRGB)\b", shading):
                            return True
                    elif walk(xref, depth + 1):  # узор-плитка со своими ресурсами
                        return True
                elif document.xref_get_key(xref, "Subtype")[1].strip() == "/Form" and walk(xref, depth + 1):
                    return True
        return False

    try:
        return walk(page.xref, 0)
    except Exception:  # noqa: BLE001 — нестандартные ресурсы не должны ломать проверку цвета
        return False


_RGB_OPERATOR = re.compile(
    rb"(?:(?:^|\s)-?[\d.]+\s+-?[\d.]+\s+-?[\d.]+\s+(?:rg|RG)(?=\s|$)|/DeviceRGB\s+(?:cs|CS)(?=\s|$))"
)


def find_rgb_pages(path: str | Path) -> tuple[int, ...]:
    """Номера страниц (с 1), где есть RGB: растры с 3 компонентами и векторные/текстовые операторы цвета DeviceRGB в потоке страницы.

    Только чтение. Lab (тоже 3 компоненты) не считается RGB. Операторы цвета внутри Form
    XObject не просматриваются. Градиенты MuPDF показывает как RGB-«картинки» без xref; они
    не считаются изображениями (``displayed_images``), а их цвет проверяется по ресурсам
    (``_has_rgb_shading``): CMYK/DeviceN-градиент больше не даёт ложный RGB.
    """
    found: list[int] = []
    with pymupdf.open(str(path)) as document:
        for index in range(document.page_count):
            page = document[index]
            has_rgb = False
            for raw in displayed_images(page):
                name = str(raw.get("cs-name") or "").lower()
                if raw.get("colorspace") == 3 and "lab" not in name:
                    has_rgb = True
                    break
            if not has_rgb:
                # get_cdrawings() пересчитывает CMYK в RGB-тройки, поэтому смотрим
                # операторы цвета DeviceRGB прямо в потоке содержимого страницы.
                has_rgb = bool(_RGB_OPERATOR.search(page.read_contents()))
            if not has_rgb:
                has_rgb = _has_rgb_shading(document, page)
            if has_rgb:
                found.append(index + 1)
    return tuple(found)


# --------------------------------------------------------------------------- ICC / Lab
_REF = re.compile(r"(\d+)\s+0\s+R")
_ICC_REF = re.compile(r"/ICCBased\s+(\d+)\s+0\s+R")
_PARENT_REF = re.compile(r"/Parent\s+\d+\s+0\s+R")
_LAB = re.compile(r"/Lab(?![A-Za-z0-9])")
#: Числа компонентов ICC-профилей, которые снимает перевод в CMYK: CMYK (4) и Gray (1).
#: ICC-RGB (3) сюда не входит: RGB обрабатывает основная ветка конвертации.
ICC_STRIP_COMPONENTS = (4, 1)
_MAX_COLOR_OBJECTS = 20000


@dataclass(frozen=True)
class ColorProfileScan:
    """Страницы (с 1) с ICC-профилем CMYK/Gray и с цветовым пространством Lab."""

    icc_pages: tuple[int, ...] = ()
    lab_pages: tuple[int, ...] = ()


def _page_resources(document: pymupdf.Document, page_xref: int) -> str:
    """Текст словаря Resources страницы (с учётом наследования от родителей); пусто, если нет."""
    xref = page_xref
    for _ in range(32):
        kind, value = document.xref_get_key(xref, "Resources")
        if kind in ("dict", "xref") and value.strip():
            return value
        parent_kind, parent = document.xref_get_key(xref, "Parent")
        match = _REF.search(parent) if parent_kind == "xref" else None
        if not match:
            return ""
        xref = int(match.group(1))
    return ""


def _scan_page_colors(
    document: pymupdf.Document, page_xref: int, components: tuple[int, ...], cache: dict[int, int | None]
) -> tuple[bool, bool]:
    """(есть ICC с нужным числом компонентов, есть Lab) среди ресурсов страницы."""
    has_icc = has_lab = False
    queue = [_page_resources(document, page_xref)]
    seen: set[int] = set()
    while queue and len(seen) < _MAX_COLOR_OBJECTS:
        text = queue.pop()
        if _LAB.search(text):
            has_lab = True
        icc_refs = {int(number) for number in _ICC_REF.findall(text)}
        for xref in icc_refs:
            if xref not in cache:
                try:
                    kind, value = document.xref_get_key(xref, "N")
                    cache[xref] = int(value) if kind == "int" else None
                except Exception:  # noqa: BLE001
                    cache[xref] = None
            if cache[xref] in components:
                has_icc = True
        for match in _REF.finditer(_PARENT_REF.sub("", text)):
            xref = int(match.group(1))
            if xref in seen or xref in icc_refs:
                continue
            seen.add(xref)
            try:
                queue.append(document.xref_object(xref, compressed=True))
            except Exception:  # noqa: BLE001
                continue
    return has_icc, has_lab


def scan_color_profiles(
    path: str | Path, components: tuple[int, ...] = ICC_STRIP_COMPONENTS
) -> ColorProfileScan:
    """Один проход по ресурсам страниц: где ICCBased с *components* компонентами и где Lab.

    Только чтение. Обходятся словари ресурсов, изображения, Form XObject, паттерны и шейдинги
    (по ссылкам, без ``/Parent``); содержимое страниц не разбирается.
    """
    icc: list[int] = []
    lab: list[int] = []
    with pymupdf.open(str(path)) as document:
        cache: dict[int, int | None] = {}
        for index in range(document.page_count):
            has_icc, has_lab = _scan_page_colors(document, document[index].xref, components, cache)
            if has_icc:
                icc.append(index + 1)
            if has_lab:
                lab.append(index + 1)
    return ColorProfileScan(tuple(icc), tuple(lab))


def find_icc_pages(path: str | Path, components: tuple[int, ...] = ICC_STRIP_COMPONENTS) -> list[int]:
    """Номера страниц (с 1) с ICC-профилем CMYK (N=4) или Gray (N=1) в ресурсах."""
    return list(scan_color_profiles(path, components).icc_pages)


def find_lab_pages(path: str | Path) -> list[int]:
    """Номера страниц (с 1) с цветовым пространством Lab в ресурсах."""
    return list(scan_color_profiles(path).lab_pages)
