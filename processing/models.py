from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

#: Способы коррекции размера в пометке ``FileCheck.size_fix`` (лестница по порядку).
#: ``canvas`` — без масштабирования: белые поля и/или центральная обрезка (файлы с меткой
#: «без масштабирования» в имени, ``PrePressProfile.no_scale_name_markers``).
SIZE_FIX_METHODS = ("reveal", "bleed", "stretch", "shrink", "fill", "canvas")


def make_size_fix(
    method: str,
    auto: bool,
    from_mm: Sequence[float],
    to_mm: Sequence[float],
    detail: str,
) -> dict[str, object]:
    """Пометка коррекции размера для ``FileCheck.size_fix`` (JSON-совместимая).

    ``auto`` — коррекция применена автоматически; ``False`` — подтверждена оператором
    или принята вручную.
    """
    if method not in SIZE_FIX_METHODS:
        raise ValueError(f"неизвестный способ коррекции размера: {method!r}")
    return {
        "method": method,
        "auto": bool(auto),
        "from_mm": [round(float(value), 2) for value in from_mm],
        "to_mm": [round(float(value), 2) for value in to_mm],
        "detail": str(detail),
    }


@dataclass(frozen=True)
class ParsedFilename:
    customer_id: str
    order_id: str
    width_mm: float
    height_mm: float
    front_colors: int
    back_colors: int
    side: str


@dataclass
class FileCheck:
    path: Path
    parsed: Optional[ParsedFilename] = None
    actual_width_mm: Optional[float] = None
    actual_height_mm: Optional[float] = None
    dpi: Optional[float] = None
    dpi_x: Optional[float] = None
    dpi_y: Optional[float] = None
    # False — в растре нет физического разрешения (ImageMagick подставил 72 DPI): ``dpi*`` и
    # ``actual_*_mm`` — заглушка, размер в мм определить нельзя (``core.inspector``).
    resolution_specified: bool = True
    # DPI, при котором для текста ошибки и карточки пересчитан размер растра без разрешения
    # (``PrePressProfile.unspecified_raster_dpi``); None — разрешение в файле есть.
    assumed_dpi: Optional[float] = None
    width_px: Optional[int] = None
    height_px: Optional[int] = None
    actual_format: Optional[str] = None
    colorspace: Optional[str] = None
    has_alpha: Optional[bool] = None
    has_unflattened_layers: Optional[bool] = None
    channels: Optional[str] = None
    tiff_page_count: Optional[int] = None
    tiff_layer_count: Optional[int] = None
    tiff_flattened: bool = False
    tiff_visible_layer_count: Optional[int] = None
    tiff_hidden_layer_count: Optional[int] = None
    tiff_flatten_strategy: Optional[str] = None
    # Несведённая прозрачность TIFF сведена на белый фон при сборке (ImageMagick).
    transparency_flattened: bool = False
    size_mb: float = 0.0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    processing_actions: list[dict[str, object]] = field(default_factory=list)
    needs_resample: bool = False
    resample_target_mm: Optional[tuple[float, float]] = None
    resample_decision: str = "accept"
    resample_reason: Optional[str] = None
    resample_scale: float = 1.0
    resample_crop_mm: tuple[float, float] = (0.0, 0.0)
    resample_effective_dpi: Optional[tuple[float, float]] = None
    resample_confirmed: Optional[bool] = None
    # Исходное DPI растра, который будет уменьшен до целевого (размер был верным).
    downsampled_from_dpi: Optional[float] = None
    # Имя файла содержит метку «без масштабирования» (``PrePressProfile.is_no_scale_name``):
    # коррекция размера — только белые поля и/или центральная обрезка (способ ``canvas``).
    no_scale: bool = False
    # Размер растра исправлен холстом (обрезка или белые поля, без масштаба, исходный DPI):
    # так для файла с меткой «без масштабирования» и для любого файла без исключения
    # «низкое разрешение» (``analyze_size_without_stretch``).
    canvas_correction: bool = False
    # Ожидаемый размер файла с вылетами, мм (``PrePressProfile.expected_size_mm``): формат из
    # имени + вылеты или эталон по метке ((SRA3) 314×434, (SRA3P) 324×471).
    expected_mm: Optional[tuple[float, float]] = None
    # Нарушено правило числа страниц PDF (больше 2): заказ остаётся красным при любом
    # итоге PitStop (``has_page_rule_violation``).
    page_rule_violation: bool = False
    rotation_degrees: int = 0
    orientation_verified: bool = False
    # PDF-specific facts.  These are optional so existing image workflows and
    # direct FileCheck callers stay compatible.
    page_count: Optional[int] = None
    pdf_pages: tuple[object, ...] = ()
    pdf_colorspaces: tuple[str, ...] = ()
    pdf_min_dpi: Optional[float] = None
    pdf_content_type: Optional[str] = None
    # Коррекция размера PDF (callas QuickFix): номер страницы → PdfPagePlan
    # (способ, формат с вылетами в ориентации страницы). Пусто — PDF не меняется.
    pdf_resize_plans: dict[int, object] = field(default_factory=dict)
    # Принятое оператором исправление Callas исходного PDF: содержимое читается из
    # ``content_path`` (копия ``fixed.pdf`` в ``PDF/CallasFix/<имя>.source/``), а имя,
    # сторона, перемещения и идентификатор файла остаются за исходным ``path``.
    # ``callas_source_fix`` — сведения о принятом исправлении (план, подпись исходника).
    content_path: Optional[Path] = None
    callas_source_fix: Optional[dict[str, object]] = None
    # Пометка коррекции размера (``make_size_fix``): способ лестницы, авто/подтверждено,
    # размер до и после, пояснение. Заменяет строки предупреждений о коррекции.
    size_fix: Optional[dict[str, object]] = None
    # Подпапка входной папки, из которой взят файл ("" — корень), например "CorelDRAW":
    # от неё зависит политика проверки (config/check_policies.py).
    source_folder: str = ""
    # Формат страницы PDF не принят проверкой геометрии.
    pdf_size_mismatch: bool = False
    # Автоматический поворот стороны для совмещения лица и оборота (processing/side_rotation.py):
    # растр — ``side_rotation_degrees`` (±90, ImageMagick без ресэмпла), PDF — по страницам
    # ``pdf_page_rotations`` {номер страницы: ±90} (callas, поворот «запекается», без /Rotate);
    # у PDF ``side_rotation_degrees`` повторяет поворот его повёрнутой страницы.
    side_rotation_degrees: int = 0
    pdf_page_rotations: dict[int, int] = field(default_factory=dict)
    # Битый файл (processing/broken_file.py): инструмент не прочитал его содержимое.
    # {"reason": текст оператору, "detail": техническая подробность}; None — файл читается.
    broken: Optional[dict[str, object]] = None

    @property
    def input_path(self) -> Path:
        """Файл, из которого читается содержимое: исправленный PDF или сам исходник."""
        return self.content_path or self.path

    @property
    def passed(self) -> bool:
        return not self.errors and self.resample_decision != "ask_confirmation"

    @property
    def size_beyond_correction(self) -> bool:
        """Размер файла за пределами коррекции («максимум коррекции … пришлите макет»).

        Такой заказ красный, даже если собран диагностический PDF: файл не того размера.
        """
        return self.resample_decision == "reject" and "максимум коррекции" in (self.resample_reason or "")


@dataclass
class OrderCheck:
    order_id: str
    customer_id: str
    files: list[FileCheck] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # Enriched from Sborka orderinfo when that optional integration is enabled.
    postpress: dict[str, object] | None = None
    # Полный комментарий заказчика (``comment_client`` записи orderinfo Sborka), строки
    # сохранены; None — комментария нет или Sborka не ответила.
    customer_comment: str | None = None
    # Поле ``filename`` записи orderinfo Sborka (имя без расширения, проверенное).
    sborka_filename: str | None = None
    # Схема постпечатки, загруженная заказчиком (services/customer_preview.py):
    # {"file", "source_url", "last_modified", "size"}; None — схемы нет.
    customer_preview: dict[str, object] | None = None
    # Комплект Sborka (``services/order_kits.py``): main_id, member_ids, position, size.
    kit: dict[str, object] | None = None
    # Заказ отменён в Sborka (orderinfo ``status`` 14): не проверяется, исходники
    # переносятся в ``Cancelled/<заказ>/`` (services/sborka_cancel.py).
    # {"sborka_status": "14", "moved_to": "...", "move_error": "..."}.
    sborka_cancelled: dict[str, object] | None = None
    # В заказе битый файл (services/broken_files.py): все исходники заказа перенесены в
    # ``Troubles/<заказ>/`` при проверке. {"files": [{"name", "reason"}], "moved_to",
    # "moved", "move_error"}; None — битых файлов нет.
    broken_files: dict[str, object] | None = None
    # Нарушено правило числа страниц на уровне заказа (лишний двухстраничный PDF и т. п.).
    page_rule_violation: bool = False
    # Итог автоматического перевода RGB → CMYK итогового PDF (None — не требовался).
    color_conversion: dict[str, object] | None = None
    # Допечатные проверки callas итогового PDF: шрифты, ppi, плашка K100 (services/callas/prepress.py).
    prepress: dict[str, object] | None = None
    # Политика проверки заказа {"key", "label", "reason"} (services/check_policy.py).
    check_policy: dict[str, str] | None = None
    # Стороны разной ориентации: одна сторона повёрнута на ±90° при сборке итогового PDF
    # (processing/side_rotation.py) — {"side", "degrees", "from", "to", "reason", "file",
    # "page"}. Заказ собирается, но остаётся красным (``completed_order_status``).
    side_alignment: dict[str, object] | None = None
    # Раскладка сгиба, заданная оператором (services/fold_layout.py): {type, count, axis,
    # lines_mm, back_mirrored, by, at, version}; None — автоматическая.
    fold_override: dict[str, object] | None = None

    @property
    def aggregate_id(self) -> str:
        return f"{self.customer_id}:{self.order_id}"

    @property
    def passed(self) -> bool:
        return not self.errors and all(item.passed for item in self.files)


def has_page_rule_violation(order: "OrderCheck") -> bool:
    """Заказ нарушает правило «PDF — 1 или 2 страницы» или в двустороннем заказе нет
    лица/оборота: это жёсткая ошибка.

    Заказ остаётся красным после сборки диагностического PDF.
    """
    return bool(
        getattr(order, "page_rule_violation", False)
        or any(getattr(item, "page_rule_violation", False) for item in order.files)
    )
