import math
from dataclasses import dataclass
from enum import Enum

from config.profiles import (
    DEFAULT_AUTO_CORRECT_MAX_MM,
    DEFAULT_CORRECTION_CONFIRM_MAX_MM,
    DEFAULT_SHRINK_AUTO_MAX_MM,
    DEFAULT_SHRINK_CONFIRM_MAX_PCT,
)


class ResampleDecision(str, Enum):
    ACCEPT = "accept"
    AUTO_CORRECT = "auto_correct"
    ASK_CONFIRMATION = "ask_confirmation"
    REJECT = "reject"


@dataclass(frozen=True)
class ResamplePlan:
    decision: ResampleDecision
    target_mm: tuple[float, float]
    rotation_degrees: int
    scale: float
    crop_mm: tuple[float, float]
    effective_dpi: tuple[float, float]
    reason: str


def is_shrink(
    actual_mm: tuple[float, float], target_mm: tuple[float, float], tolerance_mm: float = 0.1
) -> bool:
    """Уменьшение: макет больше формата по обеим сторонам больше чем на погрешность.

    Сторона, равная формату с точностью до шума метаданных (605 × 400.00001 → 600 × 400),
    не превращает обрезку в уменьшение.
    """
    return min(actual_mm[i] - target_mm[i] for i in (0, 1)) > tolerance_mm


def shrink_verdict(
    actual_mm: tuple[float, float],
    target_mm: tuple[float, float],
    source_dpi: float,
    effective_dpi: float,
    min_dpi: float,
    shrink_auto_mm: float | None,
    shrink_confirm_pct: float | None = DEFAULT_SHRINK_CONFIRM_MAX_PCT,
) -> tuple[ResampleDecision, str] | None:
    """Решение по уменьшению (масштаб < 1) или ``None`` — правило не меняет план.

    Уменьшение проходит само, если макет больше формата не более чем на
    ``shrink_auto_mm`` (по большей из сторон) или уменьшение поднимает низкое разрешение
    источника (< ``min_dpi``) до ``min_dpi`` — крупный файл с неверным DPI в метаданных.
    Уменьшение больше ``shrink_confirm_pct`` процентов — отказ: это другой размер, а не
    погрешность (A3 вместо A4, комплект 26296412). Иначе — подтверждение оператора.
    У векторных страниц (DPI = inf) действуют только правила размера. ``None`` выключает
    соответствующее правило.
    """
    if shrink_auto_mm is None and shrink_confirm_pct is None:
        return None
    epsilon = 0.01
    if source_dpi + epsilon < min_dpi and effective_dpi + epsilon >= min_dpi:
        return (
            ResampleDecision.AUTO_CORRECT,
            f"уменьшение поднимает разрешение {source_dpi:.0f} → {effective_dpi:.0f} DPI",
        )
    reduction_pct = (1.0 - max(target_mm[i] / actual_mm[i] for i in (0, 1))) * 100.0
    if shrink_confirm_pct is not None and reduction_pct > shrink_confirm_pct + 1e-6:
        return (
            ResampleDecision.REJECT,
            f"макет больше формата: уменьшение на {reduction_pct:.0f}% больше предела "
            f"{shrink_confirm_pct:.0f}% — пришлите макет нужного размера",
        )
    if shrink_auto_mm is None:
        return None
    excess = max(actual_mm[i] - target_mm[i] for i in (0, 1))
    if excess > shrink_auto_mm + epsilon:
        return (
            ResampleDecision.ASK_CONFIRMATION,
            f"уменьшение на {excess:.1f} мм больше предела авто {shrink_auto_mm:.1f} мм: "
            "требуется подтверждение оператора",
        )
    return None


def analyze_resample(
    actual_mm: tuple[float, float],
    target_mm: tuple[float, float],
    dpi: tuple[float, float],
    min_dpi: float = 250.0,
    metadata_tolerance_mm: float = 0.1,
    auto_crop_mm: float = DEFAULT_AUTO_CORRECT_MAX_MM,
    confirm_crop_mm: float = DEFAULT_CORRECTION_CONFIRM_MAX_MM,
    allow_rotation: bool = True,
    shrink_auto_mm: float | None = DEFAULT_SHRINK_AUTO_MAX_MM,
    shrink_confirm_pct: float | None = DEFAULT_SHRINK_CONFIRM_MAX_PCT,
) -> ResamplePlan:
    """Choose the least destructive cover/crop plan, optionally rotating by 90 degrees.

    A downscale (``scale < 1``) that the crop limits would auto-correct stays automatic
    only when the artwork exceeds the target by at most ``shrink_auto_mm`` on each side,
    or when the source resolution is below ``min_dpi`` and the shrink brings it up to
    ``min_dpi`` (a large file with wrong DPI metadata). Otherwise it needs confirmation,
    and a shrink by more than ``shrink_confirm_pct`` percent is rejected (another format,
    not a deviation), even when the crop alone would only ask. ``None`` disables a rule.
    """
    candidates = []
    for rotation in ((0, 90) if allow_rotation else (0,)):
        source = actual_mm if rotation == 0 else (actual_mm[1], actual_mm[0])
        source_dpi = dpi if rotation == 0 else (dpi[1], dpi[0])
        scale = max(target_mm[0] / source[0], target_mm[1] / source[1])
        scaled = (source[0] * scale, source[1] * scale)
        crop = (max(0.0, scaled[0] - target_mm[0]), max(0.0, scaled[1] - target_mm[1]))
        effective = (source_dpi[0] / scale, source_dpi[1] / scale)
        candidates.append((max(crop), rotation != 0, rotation, source, scale, crop, effective))

    _, _, rotation, oriented, scale, crop, effective = min(candidates)
    crop_max = max(crop)
    size_delta = max(abs(oriented[i] - target_mm[i]) for i in (0, 1))

    epsilon = 0.01
    if min(effective) + epsilon < min_dpi:
        decision = ResampleDecision.REJECT
        reason = f"после коррекции эффективное разрешение {min(effective):.0f} DPI ниже {min_dpi:.0f} DPI"
    elif size_delta <= metadata_tolerance_mm + epsilon:
        decision = ResampleDecision.ACCEPT
        reason = f"отклонение до {metadata_tolerance_mm:.1f} мм принято как погрешность метаданных"
    elif crop_max <= auto_crop_mm + epsilon:
        decision = ResampleDecision.AUTO_CORRECT
        reason = "разрешена пропорциональная коррекция с минимальной центральной обрезкой"
    elif crop_max <= confirm_crop_mm + epsilon:
        decision = ResampleDecision.ASK_CONFIRMATION
        reason = (
            f"обрезка {crop_max:.1f} мм больше предела автоматической коррекции "
            f"{auto_crop_mm:.1f} мм: требуется подтверждение оператора"
        )
    else:
        decision = ResampleDecision.REJECT
        reason = (
            f"для приведения к размеру потребуется обрезка до {crop_max:.1f} мм; "
            f"максимум коррекции {confirm_crop_mm:.1f} мм — пришлите макет нужного размера"
        )

    if (
        decision in {ResampleDecision.AUTO_CORRECT, ResampleDecision.ASK_CONFIRMATION}
        and is_shrink(oriented, target_mm, metadata_tolerance_mm)
    ):
        verdict = shrink_verdict(
            oriented, target_mm, min(dpi), min(effective), min_dpi, shrink_auto_mm, shrink_confirm_pct
        )
        # Подтверждение по обрезке правило уменьшения только ужесточает (до отказа).
        if verdict is not None and (
            decision == ResampleDecision.AUTO_CORRECT or verdict[0] == ResampleDecision.REJECT
        ):
            decision, reason = verdict

    if rotation and decision == ResampleDecision.ACCEPT:
        decision = ResampleDecision.AUTO_CORRECT
        reason = "размер соответствует после поворота; требуется создать файл в целевой ориентации"

    return ResamplePlan(decision, target_mm, rotation, scale, crop, effective, reason)


#: Способ коррекции «без масштабирования» (``FileCheck.size_fix``, ``SIZE_FIX_METHODS``).
METHOD_CANVAS = "canvas"


def canvas_margins_mm(
    actual_mm: tuple[float, float], target_mm: tuple[float, float]
) -> tuple[float, float]:
    """Белые поля холста без масштабирования, мм в сумме по каждой стороне (≥ 0)."""
    return (
        max(0.0, target_mm[0] - actual_mm[0]),
        max(0.0, target_mm[1] - actual_mm[1]),
    )


def canvas_change_text(
    actual_mm: tuple[float, float], target_mm: tuple[float, float], separator: str = ": "
) -> str:
    """Пояснение «без масштабирования: белые поля … мм, обрезка … мм» (только ненулевые части).

    ``separator`` — между «без масштабирования» и частями (в пометке ``size_fix`` — запятая).
    """
    pad = canvas_margins_mm(actual_mm, target_mm)
    crop = (
        max(0.0, actual_mm[0] - target_mm[0]),
        max(0.0, actual_mm[1] - target_mm[1]),
    )
    parts = []
    if max(pad) > 0.005:
        parts.append(f"белые поля {pad[0]:.2f}x{pad[1]:.2f} мм")
    if max(crop) > 0.005:
        parts.append(f"обрезка {crop[0]:.2f}x{crop[1]:.2f} мм")
    return "без масштабирования" + separator + (", ".join(parts) or "размер не меняется")


def analyze_canvas(
    actual_mm: tuple[float, float],
    target_mm: tuple[float, float],
    dpi: tuple[float, float],
    *,
    min_dpi: float,
    metadata_tolerance_mm: float,
    auto_edge_mm: float,
    confirm_edge_mm: float,
) -> ResamplePlan:
    """План приведения к формату БЕЗ масштабирования (метки «без масштабирования» в имени).

    Масштаб всегда 1.0, поворота нет, эффективное разрешение равно исходному. По каждой
    стороне разница ``target - actual``: положительная — белые поля (холст больше),
    отрицательная — центральная обрезка; поля и обрезка делятся поровну на два края.
    До погрешности метаданных (по разнице стороны) — принять. Дальше решение по наибольшему
    изменению НА ОДНОМ КРАЮ (половина разницы): до ``auto_edge_mm`` — исправить
    автоматически, до ``confirm_edge_mm`` — с подтверждением оператора, иначе — отклонить.

    Правило уменьшения (``shrink_auto_mm``) здесь не действует: ничего не масштабируется.
    Низкое исходное DPI (< ``min_dpi``) не отклоняет план по размеру — холст не меняет
    разрешение, о низком DPI сообщает правило метаданных (``evaluate_metadata_rules``).
    ``min_dpi`` принимается для единообразия с ``analyze_resample``. Для страниц PDF
    передаётся ``dpi=(inf, inf)``.
    """
    del min_dpi  # см. docstring: DPI не участвует в решении по размеру холста
    delta = (target_mm[0] - actual_mm[0], target_mm[1] - actual_mm[1])
    crop = (max(0.0, -delta[0]), max(0.0, -delta[1]))
    amount = max(abs(delta[0]), abs(delta[1]))
    edge = amount / 2.0
    change = canvas_change_text(actual_mm, target_mm)

    epsilon = 0.01
    if amount <= metadata_tolerance_mm + epsilon:
        decision = ResampleDecision.ACCEPT
        reason = f"отклонение до {metadata_tolerance_mm:.1f} мм принято как погрешность метаданных"
    elif edge <= auto_edge_mm + epsilon:
        decision = ResampleDecision.AUTO_CORRECT
        reason = f"коррекция {change}"
    elif edge <= confirm_edge_mm + epsilon:
        decision = ResampleDecision.ASK_CONFIRMATION
        reason = (
            f"коррекция {change}; до {edge:.1f} мм с края больше предела автоматической "
            f"коррекции {auto_edge_mm:.1f} мм с края: требуется подтверждение оператора"
        )
    else:
        decision = ResampleDecision.REJECT
        reason = (
            f"для приведения к размеру {change}, до {edge:.1f} мм с края; "
            f"максимум коррекции {confirm_edge_mm:.1f} мм с каждого края — пришлите макет нужного размера"
        )

    return ResamplePlan(decision, target_mm, 0, 1.0, crop, (dpi[0], dpi[1]), reason)


def low_dpi_rescue(
    actual_mm: tuple[float, float],
    target_mm: tuple[float, float],
    source_dpi: float,
    min_dpi: float,
    metadata_tolerance_mm: float,
) -> bool:
    """Единственный случай, когда большой макет уменьшают масштабом, а не обрезают.

    Макет больше формата по обеим сторонам, его разрешение ниже ``min_dpi``, а
    пропорциональное уменьшение до формата поднимает разрешение до ``min_dpi`` (макет
    визитки с 150 вместо 300 точек на дюйм): без масштаба такой файл остался бы
    низкого разрешения. Векторные страницы (``source_dpi`` = inf) сюда не попадают.
    """
    if not is_shrink(actual_mm, target_mm, metadata_tolerance_mm):
        return False
    if not math.isfinite(source_dpi) or source_dpi <= 0:
        return False
    scale = max(target_mm[0] / actual_mm[0], target_mm[1] / actual_mm[1])
    epsilon = 0.01
    return source_dpi + epsilon < min_dpi and source_dpi / scale + epsilon >= min_dpi


def analyze_size_without_stretch(
    actual_mm: tuple[float, float],
    target_mm: tuple[float, float],
    dpi: tuple[float, float],
    *,
    min_dpi: float,
    metadata_tolerance_mm: float,
    auto_crop_mm: float,
    confirm_crop_mm: float,
    canvas_auto_edge_mm: float,
    canvas_confirm_edge_mm: float,
    shrink_auto_mm: float | None,
    shrink_confirm_pct: float | None,
) -> ResamplePlan:
    """План приведения к формату без растяжения и без ужатия макета.

    Лишнее обрезается по центру, недостающее добавляется белым полем (``analyze_canvas``,
    масштаб 1.0, пределы ``canvas_*_edge_mm`` на один край; обычные файлы передают сюда
    ``auto_crop_mm`` / ``confirm_crop_mm`` профиля). Исключение — ``low_dpi_rescue``: макет больше
    формата с низким разрешением уменьшается пропорционально (``analyze_resample``, масштаб
    < 1), потому что только так он набирает ``min_dpi``. Увеличение масштабом не применяется.
    Способ по плану: ``plan.scale < 1`` — уменьшение, иначе холст.
    """
    if low_dpi_rescue(actual_mm, target_mm, min(dpi), min_dpi, metadata_tolerance_mm):
        scaled = analyze_resample(
            actual_mm, target_mm, dpi,
            min_dpi=min_dpi,
            metadata_tolerance_mm=metadata_tolerance_mm,
            auto_crop_mm=auto_crop_mm,
            confirm_crop_mm=confirm_crop_mm,
            allow_rotation=False,
            shrink_auto_mm=shrink_auto_mm,
            shrink_confirm_pct=shrink_confirm_pct,
        )
        if scaled.decision in {ResampleDecision.AUTO_CORRECT, ResampleDecision.ASK_CONFIRMATION}:
            return scaled
    return analyze_canvas(
        actual_mm, target_mm, dpi,
        min_dpi=min_dpi,
        metadata_tolerance_mm=metadata_tolerance_mm,
        auto_edge_mm=canvas_auto_edge_mm,
        confirm_edge_mm=canvas_confirm_edge_mm,
    )
