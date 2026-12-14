"""Автоматические допечатные проверки итогового PDF через callas (без побочных эффектов).

* шрифты: профиль «Image Magic/Warn Fonts» (analyze); считаем уникальные шрифты
  (тип, имя, встроен ли), а не срабатывания по текстовым объектам;
* разрешение: стандартный профиль «List color and grayscale images not within 250 to 450 ppi»,
  фильтр max(v_ppi, h_ppi) > предела (500) с допуском 0.5; однобитные растры отдельно;
* плашка 100% K: цветоделения ``sep_process`` и доля площади (см. ``black_solid``);
* суммарное покрытие (``check_tac``, см. ``tac``) — только для проверки результата исправления;
* overprint: профиль «Image Magic/Overprint - any object» (analyze), см. ``overprint_report`` и
  ``services/overprint.py``. Единственная проверка, которая меняет статус заказа: overprint не
  только на технических красках — ошибка (``services.pdf_routing.completed_status``).

Результат — словарь для заказа (``order.prepress``): у каждой проверки ``status`` (``ok`` или
``failed`` с ``error``) и готовое сообщение оператору ``message``. Сбой проверки заказ не роняет.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from core import stage_timing
from services.callas.analysis import analysis_snapshot, run_analysis
from services.callas.black_solid import DEFAULT_MIN_SOLID_SIZE_MM, detect_black_solid
from services.callas.prepress_reports import fonts_report, high_ppi_report, overprint_report
from services.callas.tac import TAC_LIMIT_PERCENT, measure_tac
from services.issue_groups import plural_ru
from config.overprint import DEFAULT_OVERPRINT_IGNORE_SPOTS, DEFAULT_OVERPRINT_PROFILE

logger = logging.getLogger("image_magic.callas")

WARN_FONTS_PROFILE = "Image Magic/Warn Fonts"
PPI_PROFILE = "PDF analysis/List color and grayscale images not within 250 to 450 ppi"
OVERPRINT_PROFILE = DEFAULT_OVERPRINT_PROFILE

NOT_EMBEDDED_MESSAGE = "Шрифты не встроены, перевод невозможен, нужна проверка."
OUTLINED_MESSAGE = "Шрифты переведены в кривые"


def pages_text(pages: list[int]) -> str:
    return ", ".join(str(page) for page in pages)


def _failed(exc: Exception) -> dict[str, Any]:
    return {"status": "failed", "error": str(exc).strip() or exc.__class__.__name__}


class PrepressAnalyzer:
    def __init__(
        self,
        client: Any,
        *,
        high_ppi_limit: float = 500.0,
        black_solid_threshold: float = 0.25,
        black_solid_fix_threshold: float = 0.01,
        black_solid_min_size_mm: float = DEFAULT_MIN_SOLID_SIZE_MM,
        tac_limit: float = TAC_LIMIT_PERCENT,
        overprint_profile: str | None = OVERPRINT_PROFILE,
        overprint_ignore_spots: tuple[str, ...] | list[str] = DEFAULT_OVERPRINT_IGNORE_SPOTS,
        general_checks: bool = True,
    ) -> None:
        self.client = client
        # ``None``/пусто — проверка overprint выключена (IMAGE_MAGIC_CALLAS_OVERPRINT_ENABLED=false).
        self.overprint_profile = (overprint_profile or "").strip() or None
        self.overprint_ignore_spots = tuple(overprint_ignore_spots)
        # False — только overprint (IMAGE_MAGIC_CALLAS_PREPRESS_ENABLED=false при включённом overprint).
        self.general_checks = general_checks
        self.tac_limit = tac_limit
        self.high_ppi_limit = high_ppi_limit
        self.black_solid_threshold = black_solid_threshold
        # Кнопка «в составной чёрный» доступна уже при небольшой доле чистого K100 (не выше порога плашки).
        self.black_solid_fix_threshold = min(black_solid_fix_threshold, black_solid_threshold)
        # Плашка — сплошное поле не уже этого размера; текст и тонкие линии K100 не считаются.
        self.black_solid_min_size_mm = black_solid_min_size_mm

    # -------------------------------------------------------------- fonts
    def check_fonts(
        self, pdf: Path | str, label: str, previous: dict[str, Any] | None = None,
        *, snapshot: Path | None = None,
    ) -> dict[str, Any]:
        try:
            _result, root = run_analysis(self.client, pdf, WARN_FONTS_PROFILE, f"fonts-{label}", snapshot=snapshot)
            report = fonts_report(root)
        except Exception as exc:  # noqa: BLE001
            logger.warning("prepress.fonts_failed label=%s error=%s", label, exc)
            return _failed(exc)
        count, missing = report["count"], report["not_embedded"]
        before = previous or {}
        had_fonts = bool(before.get("count")) or bool(before.get("converted"))
        converted = count == 0 and had_fonts
        if count == 0:
            message = OUTLINED_MESSAGE if converted else None
        else:
            names = ", ".join(f"{item['name']} ({item['type']}{'' if item['embedded'] is not False else ', не встроен'})" for item in report["fonts"])
            message = f"Шрифтов: {count}: {names}."
            if missing:
                message += " " + NOT_EMBEDDED_MESSAGE
        return {"status": "ok", **report, "converted": converted, "message": message}

    # -------------------------------------------------------------- ppi
    def check_high_ppi(self, pdf: Path | str, label: str, *, snapshot: Path | None = None) -> dict[str, Any]:
        try:
            _result, root = run_analysis(self.client, pdf, PPI_PROFILE, f"ppi-{label}", snapshot=snapshot)
            report = high_ppi_report(root, self.high_ppi_limit)
        except Exception as exc:  # noqa: BLE001
            logger.warning("prepress.ppi_failed label=%s error=%s", label, exc)
            return _failed(exc)
        limit = int(self.high_ppi_limit)
        count = report["count"]
        message = None
        if count:
            message = (
                f"Растры выше {limit} ppi: {count} {plural_ru(count, 'объект', 'объекта', 'объектов')}, "
                f"стр. {pages_text(report['pages'])} (до {report['max_ppi']:g} ppi). "
                "Можно уменьшить до 300 ppi кнопкой «Уменьшить разрешение до 300 ppi» (результат нужно проверить по превью)."
            )
        bits = report["one_bit"]
        bit_message = None
        if bits["count"]:
            n = bits["count"]
            bit_message = (
                f"Однобитные растры выше {limit} ppi: {n} {plural_ru(n, 'объект', 'объекта', 'объектов')}, "
                f"стр. {pages_text(bits['pages'])}: для штриха это обычно норма, печать не блокируется."
            )
        return {"status": "ok", **report, "message": message, "one_bit_message": bit_message}

    # ------------------------------------------------------------- black
    def check_black_solid(self, pdf: Path | str, label: str) -> dict[str, Any]:
        if self.black_solid_threshold <= 0:
            return {"status": "skipped"}
        try:
            result = detect_black_solid(
                self.client, pdf, self.black_solid_threshold, f"k100-{label}",
                fix_threshold=self.black_solid_fix_threshold,
                min_size_mm=self.black_solid_min_size_mm,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("prepress.black_solid_failed label=%s error=%s", label, exc)
            return _failed(exc)
        message = None
        if result["detected"]:
            message = (
                f"Плашка 100% K: {result['share'] * 100:.0f}% площади, стр. {pages_text(result['pages'])}. "
                "Можно перевести в составной чёрный (C60 M40 Y40 K100)."
            )
        elif result["fix_available"]:
            message = (
                f"Есть чистый K100: {result['fix_share'] * 100:.1f}% площади, стр. {pages_text(result['fix_pages'])}. "
                "Можно перевести в составной чёрный (C60 M40 Y40 K100)."
            )
        elif result["manual_check"]:
            message = (
                f"Крупное чёрное поле, стр. {pages_text(result['manual_pages'])}, не является чистым K100 "
                "(составной или растровый чёрный): автоматический перевод не применим, "
                "при необходимости скорректируйте вручную."
            )
        return {**result, "message": message}

    # --------------------------------------------------------------- tac
    def check_tac(self, pdf: Path | str, label: str) -> dict[str, Any]:
        """Суммарное покрытие по цветоделениям; не входит в общий прогон заказа (только повторная проверка)."""
        try:
            return measure_tac(self.client, pdf, label, self.tac_limit)
        except Exception as exc:  # noqa: BLE001
            logger.warning("prepress.tac_failed label=%s error=%s", label, exc)
            return _failed(exc)

    # ---------------------------------------------------------- overprint
    def check_overprint(self, pdf: Path | str, label: str, *, snapshot: Path | None = None) -> dict[str, Any]:
        """Overprint на любом объекте; ``message`` — блокирующая ошибка, ``technical_message`` — справка."""
        if self.overprint_profile is None:
            return {"status": "skipped"}
        try:
            _result, root = run_analysis(self.client, pdf, self.overprint_profile, f"overprint-{label}", snapshot=snapshot)
            report = overprint_report(root, self.overprint_ignore_spots)
        except Exception as exc:  # noqa: BLE001
            logger.warning("prepress.overprint_failed label=%s error=%s", label, exc)
            return _failed(exc)
        message = None
        blocking = report["blocking_count"]
        if blocking:
            samples = "; ".join(report["samples"])
            message = (
                f"Overprint: {blocking} {plural_ru(blocking, 'объект', 'объекта', 'объектов')} с наложением "
                f"(стр. {pages_text(report['blocking_pages'])})"
                + (f": {samples}" if samples else "")
                + ". Уберите overprint в макете."
            )
        technical_message = None
        technical = report["technical_count"]
        if technical:
            names = ", ".join(report["technical_colorants"]) or "технические краски"
            technical_message = (
                f"Overprint на технических красках ({names}): {technical} "
                f"{plural_ru(technical, 'объект', 'объекта', 'объектов')}, стр. {pages_text(report['technical_pages'])}. "
                "Для белил, лака и контуров это норма, статус не меняется."
            )
        black_message = None
        black = report["black_count"]
        if black:
            samples = "; ".join(report["black_samples"])
            black_message = (
                f"Чёрный overprint: {black} {plural_ru(black, 'объект', 'объекта', 'объектов')}, "
                f"стр. {pages_text(report['black_pages'])}"
                + (f": {samples}" if samples else "")
                + ". Для чёрного 100 % это норма, статус не меняется."
            )
            logger.warning("prepress.overprint_black label=%s objects=%s pages=%s",
                                     label, black, report["black_pages"])
        return {
            "status": "ok", **report, "profile": self.overprint_profile,
            "message": message, "technical_message": technical_message, "black_message": black_message,
        }

    # -------------------------------------------------------------- all
    def __call__(self, pdf: Path | str, label: str, previous: dict[str, Any] | None = None) -> dict[str, Any]:
        """Независимые проверки идут параллельно (у каждой свой job_id).

        Проверки на ``run_analysis`` (шрифты, ppi, overprint) делят ОДИН локальный снимок
        PDF: он делается один раз на вызов и только читается, поэтому /tmp не держит
        по копии на каждую проверку. Если снимок не удалось сделать (например, квота),
        эти проверки возвращают ``{"status": "failed", ...}``, остальные идут как обычно.

        Результат собирается в прежнем порядке ключей: fonts, high_ppi, black_solid, затем
        overprint (если включён). Сбой одной проверки превращается в её
        ``{"status": "failed", ...}`` внутри самой проверки и не мешает остальным;
        непредвиденное исключение пробрасывается после завершения остальных проверок
        (первым по порядку, как при последовательном вызове).
        """
        previous = previous or {}
        with ExitStack() as stack:
            snapshot: Path | None = None
            snapshot_error: OSError | None = None
            if self.general_checks or self.overprint_profile is not None:
                try:
                    snapshot = stack.enter_context(analysis_snapshot(pdf))
                except OSError as exc:
                    snapshot_error = exc
                    logger.warning("prepress.snapshot_failed label=%s error=%s", label, exc)
            pool = stack.enter_context(
                ThreadPoolExecutor(max_workers=4, thread_name_prefix="prepress")
            )
            futures: dict[str, Any] = {}

            def timed(name: str, fn: Any) -> Any:
                # Замер этапа в потоке пула; замер заказа переносится propagate().
                def run(*args: Any, **kwargs: Any) -> Any:
                    with stage_timing.stage(f"prepress_{name}"):
                        return fn(*args, **kwargs)

                return stage_timing.propagate(run)

            def snapshot_failed(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
                return _failed(snapshot_error)

            def analysis_check(fn: Any) -> Any:
                return snapshot_failed if snapshot_error is not None else fn

            if self.general_checks:
                futures["fonts"] = pool.submit(
                    timed("fonts", analysis_check(self.check_fonts)), pdf, label, previous.get("fonts"),
                    snapshot=snapshot,
                )
                futures["high_ppi"] = pool.submit(
                    timed("high_ppi", analysis_check(self.check_high_ppi)), pdf, label, snapshot=snapshot
                )
                futures["black_solid"] = pool.submit(timed("black_solid", self.check_black_solid), pdf, label)
            if self.overprint_profile is not None:
                futures["overprint"] = pool.submit(
                    timed("overprint", analysis_check(self.check_overprint)), pdf, label, snapshot=snapshot
                )
            return {name: future.result() for name, future in futures.items()}
