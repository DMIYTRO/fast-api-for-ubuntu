"""Shared metadata rules used by every processing entry point."""

from __future__ import annotations

from dataclasses import dataclass, field

from config.profiles import PrePressProfile


#: Причина отказа по размеру растра без физического разрешения в файле.
RESOLUTION_MISSING_REASON = "в файле не указано разрешение, размер в мм определить нельзя"


def assumed_size_mm(
    width_px: int | None, height_px: int | None, assumed_dpi: float | None
) -> tuple[float, float] | None:
    """Размер растра без разрешения при ``assumed_dpi`` (как в программах оператора), мм."""
    if not width_px or not height_px or not assumed_dpi or assumed_dpi <= 0:
        return None
    return (round(width_px / assumed_dpi * 25.4, 1), round(height_px / assumed_dpi * 25.4, 1))


def resolution_missing_message(
    width_px: int | None,
    height_px: int | None,
    expected_mm: tuple[float, float],
    assumed_dpi: float | None = None,
) -> str:
    """Ошибка растра без разрешения (код ``resolution_missing``).

    Размер в мм — пересчёт пикселей при ``assumed_dpi`` (``PrePressProfile.unspecified_raster_dpi``),
    а не подставленные ImageMagick 72 DPI. Формат ``ожидается W.Hx… мм`` читают подсказки
    причин возврата и разбор ошибок.
    """
    size = assumed_size_mm(width_px, height_px, assumed_dpi)
    if size is not None:
        actual = (
            f"размер ≈{size[0]:.1f}x{size[1]:.1f} мм ({width_px}x{height_px} px "
            f"при {assumed_dpi:.0f} DPI)"
        )
    elif width_px and height_px:
        actual = f"изображение {width_px}x{height_px} px"
    else:
        actual = "размер в пикселях не определён"
    return (
        f"в файле не указано разрешение (DPI): {actual}; "
        f"ожидается {expected_mm[0]:.1f}x{expected_mm[1]:.1f} мм — пришлите макет нужного размера"
    )


@dataclass(frozen=True)
class MetadataRuleResult:
    errors: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)


def evaluate_metadata_rules(
    *,
    profile: PrePressProfile,
    size_mb: float,
    colorspace: str | None,
    dpi_x: float | None,
    dpi_y: float | None,
    correction_has_enough_dpi: bool = False,
    resolution_specified: bool = True,
) -> MetadataRuleResult:
    errors: list[str] = []
    warnings: list[str] = []
    if size_mb > profile.max_file_size_mb:
        errors.append(
            f"размер файла {size_mb:.2f} МБ превышает лимит "
            f"{profile.max_file_size_mb:.0f} МБ"
        )
    allowed = {value.upper() for value in profile.allowed_colorspaces}
    if (colorspace or "").upper() not in allowed:
        warnings.append(
            f"цветовая модель {colorspace or 'не определена'} не входит в профиль "
            f"{profile.name} ({', '.join(profile.allowed_colorspaces)}); "
            "файл будет сохранён без преобразования цветовой модели"
        )
    minimum_dpi = min(
        dpi_x if dpi_x is not None else 0.0,
        dpi_y if dpi_y is not None else 0.0,
    )
    # Без разрешения в файле DPI неизвестен (72 — заглушка): об этом пишет проверка размера.
    if (
        resolution_specified
        and minimum_dpi + 0.01 < profile.min_dpi
        and not correction_has_enough_dpi
    ):
        actual = (
            f"{dpi_x:.1f}x{dpi_y:.1f}"
            if dpi_x is not None and dpi_y is not None
            else "не определено"
        )
        errors.append(
            f"разрешение {actual} DPI; по обеим осям требуется не меньше "
            f"{profile.min_dpi:.0f} DPI"
        )
    return MetadataRuleResult(tuple(errors), tuple(warnings))
