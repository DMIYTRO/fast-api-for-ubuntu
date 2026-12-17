"""Operator order transitions independent from the HTTP transport."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
import hashlib

import pymupdf
import logging
import json
import os
import shutil

from core.share_tempdir import share_temp_dir
from pathlib import Path
from threading import Lock
from typing import Any, Mapping

from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from server.models import OrderAction, OrderResult, PdfRevision

from .coordinator import RunCoordinator
from .domain import validate_operator_transition
from .order_kits import KitResolver, candidate_main_ids, run_orders
from .sborka_status_guard import SborkaStatusGuard, StatusCheck, kit_member_refusal
from .file_lifecycle import FileConflictError, FileLifecycle, FileLifecycleError
from .callas_fix import read_state_for_run as read_callas_fix_state_for_run
from .check_policy import PolicySettings, apply_check_policy, stored_order_policy
from .resolution_relief import relief_for_pdf
from .print_readiness import (
    is_forced_build,
    needs_print_build,
    pitstop_ready,
    print_blockers,
    print_mode,
)
from .forced_print import (
    FORCED_PRINT_BUILD,
    PRINT_BUILD,
    ForcedPrintBuild,
    ForcedPrintBuildError,
    forced_build_assessment,
    print_build_assessment,
)
from .overprint import has_blocking_overprint, overprint_block
from .pdf_routing import completed_status, pdf_root_for, route_pdf
from .print_change_codes import (
    ChangeCode, callas_state_codes, color_codes, pdf_change_codes, printed_change_codes,
)
from .review_upload_policy import has_manual_fix, review_change_codes, review_issue_codes
from .review_upload_queue import enqueue_review_upload, print_path_has_review_hold
from .print_summary import kit_incomplete_message, pdf_in_print, print_summary
from .pdf_revision_validation import readable_pdf, validate_pdf_revision
from .broken_files import has_broken_files
from .return_preview import (
    custom_return_preview_path, prepare_return_preview_name, selected_custom_return_preview,
)
from config.profiles import get_profile

from .callas.renderer import dpi_for_longest_side, render_pdf_to_pngs
from .fold_layout import pdf_fold_overlay, render_pdf_fold_previews
from .pitstop.baseline import FixBaselinePolicy, apply_fix_baseline, is_original_check
from .layered_tiff_print import (
    ReviewedLayeredPdfError,
    build_reviewed_layered_print_pdf,
)


logger = logging.getLogger("image_magic.order_workflow")


@dataclass(frozen=True)
class OrderActionCommand:
    order_ids: tuple[str, ...]
    run_id: str | None = None
    comment: str | None = None
    design: bool = True
    design_cost: str = "0"
    conflict_strategy: str = "replace"
    confirm_failed_processing: bool = False
    # Оператор подтвердил печать заказов неполного комплекта (файлов части заказов
    # комплекта в Image Magic нет): Sborka всё равно отметит проведённым весь комплект.
    confirm_incomplete_kit: bool = False


#: Сколько помним возврат комплекта: позже подзаказы снова идут через Sborka
#: (клиент мог исправить и отправить комплект заново).
KIT_RETURN_MEMORY = timedelta(days=3)
#: Статусы заказа комплекта, которые возврат комплекта уже не меняет.
TERMINAL_KIT_STATUSES = frozenset({"returned_for_rework", "accepted_for_print"})


@dataclass
class _KitPrintStatus:
    main_id: str
    sender_ref: str | None
    confirmed: bool


class PrintBuildNeedsConfirmation(FileLifecycleError):
    """Итоговый PDF жёлтого заказа собран, но вышел красным (например, overprint):
    ревизия сохранена, печать — только по подтверждению оператора."""


class OrderWorkflowService:
    def __init__(
        self,
        coordinator: RunCoordinator,
        session_factory: Callable[[], Session],
        order_finder: Callable[
            [str, str | None], tuple[dict[str, Any], dict[str, Any]]
        ],
        *,
        lifecycle_factory: Callable[[Path], FileLifecycle] = FileLifecycle,
        prepress_sender: Callable[[str | list[str], str | None], dict[str, Any]] | None = None,
        rework_sender: Callable[[str, str, str, bool, str], dict[str, Any]] | None = None,
        preview_uploader: Callable[[list[Path]], list[str]] | None = None,
        review_upload_enabled: bool = False,
        reviewed_pdf_pitstop_service_factory: Callable[[Path, str], Any] | None = None,
        pdf_merger: Callable[[Any, Path, str], None] | None = None,
        pdf_page_extractor: Callable[[Path, int, Path, str], None] | None = None,
        # ``provider(pdf, run_id=...)``: принятое исправление собранного PDF этой проверки или ``None``.
        accepted_pdf_provider: Callable[..., Path | None] | None = None,
        pdf_color_converter: Callable[[Path, Path, str], Any] | None = None,
        pdf_prepress_checker: Callable[..., dict[str, Any]] | None = None,
        pitstop_fix_baseline: FixBaselinePolicy | None = None,
        kit_resolver: KitResolver | None = None,
        policy_settings: PolicySettings | None = None,
        # ``builder(run, order, output_dir)`` -> ``ForcedPrintBuild``: итоговый PDF красного
        # заказа с одним лишь низким разрешением, собранный при печати (services/forced_print.py).
        forced_print_builder: Callable[[dict[str, Any], dict[str, Any], Path], ForcedPrintBuild] | None = None,
        # Сколько итоговых PDF одного запроса «В печать» собирается одновременно. Каждая
        # сборка ~10 с (callas, PitStop, превью); по одному 88 заказов комплекта шли 15 мин
        # (запуск 5beedd75, 27.11). PitStop сам ограничен своим общим шлюзом.
        print_build_workers: int = 8,
        # Проверка статуса заказа в Sborka перед toprepress/touser
        # (services/sborka_status_guard.py); None — не проверять (тесты, без Sborka).
        sborka_status_guard: SborkaStatusGuard | None = None,
    ) -> None:
        self.sborka_status_guard = sborka_status_guard
        self.forced_print_builder = forced_print_builder
        self.print_build_workers = max(1, int(print_build_workers))
        # Политика проверки для заказов без записанной политики (services/check_policy.py);
        # по умолчанию — полная, как раньше.
        self.policy_settings = policy_settings or PolicySettings(
            input_check_policy="full", strict_source_dirs=()
        )
        # Комплекты Sborka (services/order_kits.py); None — заказы без комплектов.
        self.kit_resolver = kit_resolver
        self._kit_locks_guard = Lock()
        self._kit_locks: dict[tuple[str, str], Lock] = {}
        self.pdf_color_converter = pdf_color_converter
        # None — сравнение с исходной проверкой PitStop не подключено (тесты, CLI).
        self.pitstop_fix_baseline = pitstop_fix_baseline
        self.pdf_prepress_checker = pdf_prepress_checker
        self.coordinator = coordinator
        self.session_factory = session_factory
        self.order_finder = order_finder
        self.lifecycle_factory = lifecycle_factory
        self.prepress_sender = prepress_sender
        self.rework_sender = rework_sender
        self.preview_uploader = preview_uploader
        self.review_upload_enabled = review_upload_enabled
        self.reviewed_pdf_pitstop_service_factory = reviewed_pdf_pitstop_service_factory
        self.pdf_merger = pdf_merger
        self.pdf_page_extractor = pdf_page_extractor
        self.accepted_pdf_provider = accepted_pdf_provider
        self._action_locks_guard = Lock()
        self._action_locks: dict[int, tuple[Lock, str]] = {}
        self._background_guard = Lock()
        self._background_actions: set[tuple[str, str, str]] = set()
        self._background_executor: ThreadPoolExecutor | None = None

    @contextmanager
    def correction_guard(self, run_id: str, order: dict[str, Any]):
        """Serialize correction acceptance with print/return for the same order."""
        with self.order_guard(run_id, order, "correct"):
            yield

    @contextmanager
    def order_guard(
        self, run_id: str, order: dict[str, Any], action: str, *, require_stored: bool = True
    ):
        """Claim the order for ``action`` so print/return/fixes do not run meanwhile.

        ``require_stored=False`` — an order without a database row (in-memory
        repository) is not claimed instead of refused.
        """
        with self.session_factory() as session:
            query = select(OrderResult.id).where(
                OrderResult.run_id == run_id,
                OrderResult.order_id == str(order["order_id"]),
            )
            if order.get("customer_id") is not None:
                query = query.where(OrderResult.customer_id == str(order["customer_id"]))
            stored_id = session.scalar(query)
        if stored_id is None:
            if not require_stored:
                yield
                return
            raise FileLifecycleError("Заказ для исправления не найден.")
        if self._claim_action(stored_id, action) is not None:
            raise FileLifecycleError("Над заказом уже выполняется другое действие.")
        try:
            yield
        finally:
            self._release_action(stored_id)

    def recheck_pdf_revision(
        self,
        run: dict[str, Any],
        order: dict[str, Any],
        candidate: Path,
        *,
        callas_fix: bool = False,
        bleed_only: bool = False,
        prebuilt: ForcedPrintBuild | None = None,
        created_by_action: str | None = None,
        applied_change_codes: set[int] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, int, str]:
        """Validate a candidate before replacing the current PDF and its status.

        ``callas_fix`` — кандидат создан принятием исправления Callas: только тогда
        находки PitStop сравниваются с проверкой исходного PDF клиента (см.
        ``services/pitstop/baseline.py``). Ручная замена PDF и сборка из TIFF не
        сравниваются. ``bleed_only`` — исправление только дорисовало вылеты
        (``summary["bleed_only"]`` состояния исправления): сравниваются все действия
        PitStop, а не только ``IMAGE_MAGIC_PITSTOP_FIX_BASELINE_ACTIONS``.

        ``prebuilt`` — кандидат собран производственным путём при печати (сборка
        под ответственность оператора): перевод цвета и допечатные проверки уже сделаны
        сборкой и не повторяются. Такая ревизия регистрируется только целиком: если PitStop
        не завершил проверку или не построилось превью, ничего не сохраняется
        (``FileLifecycleError``), заказ остаётся прежним. ``created_by_action`` — кем
        создана ревизия (``pdf_revisions.created_by_action``).
        """
        direction = str(run["options"].get("direction") or "digital")
        captured_baseline, baseline = self._pitstop_baseline_for(order, callas_fix=callas_fix)
        conversion = None
        if prebuilt is not None:
            conversion = prebuilt.color_conversion
        elif self.pdf_color_converter is not None:
            from .callas.color_conversion import convert_rgb_to_cmyk

            conversion = convert_rgb_to_cmyk(
                candidate, self.pdf_color_converter, str(order.get("order_id") or "order")
            )
        revision_codes = set(applied_change_codes or ())
        if prebuilt is not None:
            revision_codes.update(prebuilt.change_codes)
        elif callas_fix:
            revision_codes.update(pdf_change_codes(order))
        revision_codes.update(color_codes(conversion))
        prepress = None
        if prebuilt is not None and prebuilt.prepress is not None:
            prepress = dict(prebuilt.prepress)
        elif prebuilt is None and self.pdf_prepress_checker is not None:
            # Повторяем допечатные проверки на кандидате (после исправления и перевода в CMYK):
            # число шрифтов, ppi, плашка K100 и overprint (от него зависит статус) пересчитываются заново.
            try:
                prepress = self.pdf_prepress_checker(
                    candidate, str(order.get("order_id") or "order"), order.get("prepress")
                )
            except Exception as exc:  # noqa: BLE001
                prepress = {"status": "failed", "error": str(exc).strip() or exc.__class__.__name__}
                if getattr(self.pdf_prepress_checker, "overprint_profile", None) or overprint_block(order.get("prepress")):
                    prepress["overprint"] = {"status": "failed", "error": prepress["error"]}
        elif overprint_block(order.get("prepress")):
            # Без проверяющего результат overprint прежнего PDF к новой ревизии не относится:
            # не переносить его ошибку (или «чисто») на непроверенный файл.
            prepress = {
                **dict(order["prepress"]),
                "overprint": {
                    "status": "failed",
                    "error": "PDF изменён, а повторная проверка callas не настроена",
                },
            }
        inspection = validate_pdf_revision(candidate, order, direction)
        failure_warning = None
        if conversion is not None:
            from .callas.color_conversion import color_failure_warning

            failure_warning = color_failure_warning(conversion)
        if failure_warning:
            inspection = replace(inspection, warnings=(*inspection.warnings, failure_warning))
        revision = int(order.get("current_pdf_revision") or 0) + 1
        pitstop = None
        if readable_pdf(inspection) and self.reviewed_pdf_pitstop_service_factory is not None:
            try:
                service = self.reviewed_pdf_pitstop_service_factory(
                    Path(run["options"]["input_path"]), direction
                )
                result = service.check_pdf(candidate, profile_id=direction)
                from .batch_adapter import _pitstop_result_to_dto
                pitstop = _pitstop_result_to_dto(result, checked_revision=revision)
            except Exception as exc:
                pitstop = {
                    "execution_status": "failed", "verdict": "error",
                    "technical_error": f"Повторная проверка PitStop: {type(exc).__name__}: {exc}",
                    "issues": [], "reports": {},
                }
        elif order.get("pitstop"):
            pitstop = {
                "execution_status": "failed", "verdict": "error",
                "technical_error": "Для повторной проверки исправленного PDF не настроен PitStop.",
                "issues": [], "reports": {},
            }
        if callas_fix and pitstop is not None and self.pitstop_fix_baseline is not None:
            # Только в памяти: отчёты PitStop не меняются, повторных запусков нет.
            pitstop = apply_fix_baseline(
                pitstop,
                baseline,
                self.pitstop_fix_baseline,
                profile_key=direction,
                all_actions=bleed_only,
            )
            logger.info(
                "order.pitstop_fix_baseline order_id=%s revision=%s bleed_only=%s "
                "status=%s verdict=%s->%s",
                order.get("order_id"),
                revision,
                bleed_only,
                pitstop.get("baseline_status") if pitstop else None,
                pitstop.get("verdict_raw") if pitstop else None,
                pitstop.get("verdict") if pitstop else None,
            )
        if pitstop is not None:
            # После сравнения с исходником: справочные находки политики не влияют на статус.
            policy = stored_order_policy(order, run["options"], self.policy_settings)
            # Ложные находки 1150 (градиентные «лесенки», разрешение выше нормы по матрице)
            # снимаются по изображениям того же PDF, который проверил PitStop.
            profile = get_profile(direction)
            relief = relief_for_pdf(candidate, profile.min_dpi, inspection, area_limit=profile.low_dpi_min_area_share)
            pitstop = apply_check_policy(pitstop, policy["key"], relief)
        if prebuilt is not None:
            if not readable_pdf(inspection):
                raise FileLifecycleError(
                    "Собранный итоговый PDF не читается: заказ не отправлен в печать. "
                    "Запустите проверку заново."
                )
            if pitstop is not None and pitstop.get("execution_status") != "completed":
                reason = str(pitstop.get("technical_error") or "проверка не завершена").strip()
                raise FileLifecycleError(
                    f"PitStop не проверил собранный итоговый PDF ({reason}). Заказ не отправлен "
                    "в печать и остался с ошибками; повторите «Провести в печать» позже."
                )
        # Сторона повёрнута при сборке (processing/side_rotation.py): исправление Callas этого
        # PDF и сборка при печати поворот сохраняют — заказ остаётся красным; ручная замена
        # PDF признак снимает.
        side_alignment = order.get("side_alignment") if isinstance(order.get("side_alignment"), dict) else None
        keeps_rotation = side_alignment is not None and (callas_fix or prebuilt is not None)
        status = completed_status(
            local_errors=not readable_pdf(inspection) or keeps_rotation,
            local_warnings=bool(inspection.errors or inspection.warnings),
            pitstop=pitstop,
            # Overprint — по проверке этой же ревизии (кандидата), не по прежнему PDF.
            prepress=prepress,
        )
        previews: list[str] = []
        if readable_pdf(inspection):
            preview_dir = Path(run["options"]["input_path"]) / "Previews" / "Final" / str(order.get("aggregate_id") or order["order_id"]) / f"r{revision:04d}"
            preview_dir.mkdir(parents=True, exist_ok=True)
            try:
                with pymupdf.open(candidate) as document:
                    page_count = document.page_count
                    longest = max(
                        (max(page.rect.width, page.rect.height) for page in document), default=1.0
                    )
                dpi = dpi_for_longest_side(longest, longest, 480)
                targets = [preview_dir / f"page-{index + 1}_preview.png" for index in range(page_count)]
                if targets:
                    self._render_revision_previews(
                        run, order, candidate, targets, dpi=dpi, longest_pt=longest
                    )
                previews = [str(target) for target in targets]
            except Exception as exc:
                if prebuilt is not None:
                    raise FileLifecycleError(
                        f"Не удалось построить превью собранного итогового PDF: {exc}. "
                        "Заказ не отправлен в печать."
                    ) from exc
                status = "error"
                inspection = replace(inspection, errors=(*inspection.errors, f"Превью исправленного PDF: {exc}"))
                previews = []
        previous = Path(str(order["pdf_path"])) if order.get("pdf_path") else None
        root = pdf_root_for(previous) if previous else Path(run["options"]["input_path"]) / "PDF"
        root.mkdir(parents=True, exist_ok=True)
        with share_temp_dir(prefix=".revision-", dir=root) as backup_dir:
            backup = Path(backup_dir) / "previous.pdf"
            if previous and previous.is_file():
                shutil.copy2(previous, backup)
            try:
                routed = route_pdf(candidate, status, pdf_dir=root, name=previous.name if previous else None)
            except OSError as exc:
                raise FileLifecycleError(f"Не удалось сохранить исправленный PDF: {exc}") from exc
            sha256 = hashlib.sha256(routed.read_bytes()).hexdigest()
            try:
                updated = self.coordinator.apply_pdf_revision(
                    run["id"], str(order.get("aggregate_id") or order["order_id"]),
                    status=status, pdf_path=str(routed), pitstop=pitstop,
                    current_pdf_revision=revision, current_pdf_sha256=sha256,
                    errors=list(inspection.errors), warnings=list(inspection.warnings),
                    preview_paths=previews,
                    color_conversion=conversion,
                    pdf_change_codes=sorted(revision_codes),
                    pdf_manual_fix=callas_fix or (prebuilt is not None and has_manual_fix(order)),
                    pdf_review_issue_codes=(
                        sorted(set(order.get("current_pdf_review_issue_codes") or ())
                               | set(review_issue_codes(order, applied_change_codes or set())))
                        if callas_fix else []
                    ),
                    prepress=prepress,
                    pitstop_baseline=captured_baseline,
                    invalidate_pitstop_baseline=not callas_fix,
                    **({"created_by_action": created_by_action} if created_by_action else {}),
                    **({"clear_side_alignment": True} if side_alignment is not None and not keeps_rotation else {}),
                )
            except Exception:
                # Storage did not commit the new status: restore its previous bytes.
                if previous and backup.is_file():
                    previous.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(backup, previous)
                if previous is None or routed != previous:
                    routed.unlink(missing_ok=True)
                raise
        return updated, pitstop, revision, sha256

    @staticmethod
    def _render_revision_previews(
        run: dict[str, Any],
        order: dict[str, Any],
        candidate: Path,
        targets: list[Path],
        *,
        dpi: int,
        longest_pt: float,
    ) -> None:
        """Превью страниц ревизии; у заказа со сгибом — с разметкой (и правкой оператора).

        Сгиб рисуется так же, как при проверке (``services/fold_layout.py``), и рядом
        кладётся база для редактора. Сбой разметки не мешает ревизии: тогда
        страницы рендерятся без неё, как у заказа без сгиба.
        """
        overlay = pdf_fold_overlay(order)
        if overlay is not None:
            try:
                profile = get_profile(str(run["options"].get("direction") or "digital"))
                render_pdf_fold_previews(
                    candidate, targets, overlay,
                    longest_pt=longest_pt, safe_zone_mm=profile.safe_zone_mm,
                )
                return
            except Exception:  # noqa: BLE001 — превью без разметки лучше, чем никакого
                logger.warning(
                    "order.revision_fold_preview_failed order_id=%s",
                    order.get("order_id"), exc_info=True,
                )
        render_pdf_to_pngs(candidate, dpi, targets)

    def _print_build_key(
        self, run: dict[str, Any], order: dict[str, Any], command: OrderActionCommand
    ) -> str | None:
        """Какая сборка при печати понадобится заказу (те же условия, что в ``_prepare``)."""
        if self.forced_print_builder is None:
            return None
        status = order.get("status")
        fix_state = (
            read_callas_fix_state_for_run(order["pdf_path"], run["id"])
            if order.get("pdf_path")
            else None
        )
        blockers = print_blockers(order, fix_state)
        if any(item["kind"] == "approval" for item in blockers):
            return None
        if status == "error":
            if (
                command.confirm_failed_processing
                and print_mode(blockers) == "forced"
                and is_forced_build(blockers)
            ):
                return FORCED_PRINT_BUILD
            return None
        if (
            status in {"passed", "warning"}
            and pitstop_ready(order)
            and order.get("pdf_kind") == "diagnostic"
            and needs_print_build(order)
            and (
                not blockers
                or (command.confirm_failed_processing and print_mode(blockers) == "forced")
            )
        ):
            return PRINT_BUILD
        return None

    @staticmethod
    def _stored_order_result(
        session: Any, run_id: str, order_id: str, customer_id: str | None
    ) -> OrderResult | None:
        stored = session.scalar(
            select(OrderResult)
            .where(
                OrderResult.run_id == run_id,
                OrderResult.order_id == order_id,
                OrderResult.customer_id == customer_id,
            )
            .order_by(desc(OrderResult.updated_at))
        )
        if stored is None and customer_id is not None:
            legacy_candidates = session.scalars(
                select(OrderResult).where(
                    OrderResult.run_id == run_id,
                    OrderResult.order_id == order_id,
                )
            ).all()
            if len(legacy_candidates) == 1 and legacy_candidates[0].customer_id is None:
                stored = legacy_candidates[0]
        return stored

    def _print_pdf_changed(
        self,
        run: dict[str, Any],
        order: dict[str, Any],
        command: OrderActionCommand,
        sha_cache: dict[tuple[str, int, int], str],
    ) -> bool:
        """PDF заказа уже не тот, что проверен (печать его перепроверит), и заказ уйдёт в печать
        без сборки: зелёный/жёлтый с готовым итоговым PDF или красный под подтверждение
        оператора (те же условия, что в ``_prepare``)."""
        pdf_path = order.get("pdf_path")
        expected = order.get("current_pdf_sha256")
        if not pdf_path or not expected:
            return False
        status = order.get("status")
        fix_state = read_callas_fix_state_for_run(pdf_path, run["id"])
        blockers = print_blockers(order, fix_state)
        if any(item["kind"] == "approval" for item in blockers):
            return False
        if status in {"passed", "warning"}:
            if not pitstop_ready(order) or order.get("pdf_kind") == "diagnostic":
                return False
        elif status == "error":
            if not (
                command.confirm_failed_processing
                and print_mode(blockers) == "forced"
                and not is_forced_build(blockers)
            ):
                return False
        else:
            return False
        path = Path(str(pdf_path))
        return path.is_file() and _cached_sha256(path, sha_cache) != expected

    def _start_print_builds(
        self,
        resolved_orders: list[tuple[str, dict[str, Any], dict[str, Any]]],
        command: OrderActionCommand,
        skip: set[tuple[str, str]],
        sha_cache: dict[tuple[str, int, int], str] | None = None,
    ) -> tuple[dict[tuple[str, str], tuple[int, str, Future]], ThreadPoolExecutor | None]:
        """Запустить сборки итоговых PDF пакета параллельно, заранее заняв заказы.

        Возвращает ``{(run_id, aggregate_id): (order_result_id, build_key, future)}``.
        Занятый здесь заказ освобождает ``_prepare`` (как и занятый им самим). Один заказ
        собирается в основном цикле, как раньше: параллелить нечего.

        Туда же идут перепроверки изменившегося PDF (``PDF_RECHECK``: новая ревизия с
        PitStop, как в цикле): PDF заказов, ждущих решения, перезаписывает более новая
        проверка тех же файлов, и печать из старой проверки перепроверяла их по одной,
        ~5 с на заказ (комплект 26410545 из 50 заказов, запуск 798b89a8, 17.12 — 4 мин).
        """
        sha_cache = {} if sha_cache is None else sha_cache
        candidates = []
        for order_ref, run, order in resolved_orders:
            aggregate_id = str(order.get("aggregate_id") or order_ref)
            key = (str(run.get("id") or ""), aggregate_id)
            if key in skip or self._order_in_progress(key[0], aggregate_id):
                continue
            build_key = self._print_build_key(run, order, command)
            if build_key is None and self._print_pdf_changed(run, order, command, sha_cache):
                build_key = PDF_RECHECK
            if build_key is not None:
                candidates.append((key, run, order, build_key))
        if len(candidates) < 2 or self.print_build_workers < 2:
            return {}, None
        claimed: list[tuple[tuple[str, str], int, dict[str, Any], dict[str, Any], str]] = []
        with self.session_factory() as session:
            for key, run, order, build_key in candidates:
                order_id = str(order.get("order_id") or order.get("id") or key[1])
                customer_id = order.get("customer_id")
                stored = self._stored_order_result(
                    session, run["id"], order_id, None if customer_id is None else str(customer_id)
                )
                if stored is None:
                    continue
                pending = session.scalar(
                    select(OrderAction.id).where(
                        OrderAction.order_result_id == stored.id,
                        OrderAction.status == "pending",
                    )
                )
                if pending is not None or self._claim_action(stored.id, "print") is not None:
                    continue
                claimed.append((key, stored.id, run, order, build_key))
        if len(claimed) < 2:
            for _key, stored_id, *_rest in claimed:
                self._release_action(stored_id)
            return {}, None
        executor = ThreadPoolExecutor(
            max_workers=min(self.print_build_workers, len(claimed)),
            thread_name_prefix="image-magic-print-build",
        )
        builds: dict[tuple[str, str], tuple[int, str, Future]] = {}
        for key, stored_id, run, order, build_key in claimed:
            future = (
                executor.submit(
                    self.recheck_pdf_revision, run, deepcopy(order), Path(str(order["pdf_path"]))
                )
                if build_key == PDF_RECHECK
                else executor.submit(
                    self._forced_print_build, run, deepcopy(order), created_by_action=build_key
                )
            )
            builds[key] = (stored_id, build_key, future)
        logger.info(
            "order.print_build.batch orders=%s rechecks=%s workers=%s",
            len(builds),
            sum(1 for _id, build_key, _future in builds.values() if build_key == PDF_RECHECK),
            min(self.print_build_workers, len(claimed)),
        )
        return builds, executor

    def _print_loop_order(
        self,
        resolved_orders: list[tuple[str, dict[str, Any], dict[str, Any]]],
        parallel_builds: Mapping[tuple[str, str], tuple[int, str, Future]],
        command: OrderActionCommand,
        kit_print: Mapping[str, _KitPrintStatus],
    ):
        """Порядок обхода заказов «В печать»: ``(позиция в запросе, заказ)``.

        Сначала заказы, чья печать — только перенос PDF (доли секунды), затем собираемые
        параллельно — по мере готовности их сборки, последними — собираемые в самом цикле
        (одна сборка, из слоёв TIFF). По порядку запроса перенос готовых заказов ждал
        чужих сборок: при 25 сборках из 50 заказов первый файл в Print — через 23 с
        (2026-11-28). Подзаказы ждут главного в этом же цикле, остальные заказы
        сохраняют порядок готовности.
        """
        quick: list[tuple[int, tuple[str, dict[str, Any], dict[str, Any]]]] = []
        slow: list[tuple[int, tuple[str, dict[str, Any], dict[str, Any]]]] = []
        built: dict[Future, tuple[int, tuple[str, dict[str, Any], dict[str, Any]]]] = {}
        for position, entry in enumerate(resolved_orders):
            order_ref, run, order = entry
            key = (str(run.get("id") or ""), str(order.get("aggregate_id") or order_ref))
            build = parallel_builds.get(key)
            if build is not None:
                built[build[2]] = (position, entry)
            elif (
                self._print_build_key(run, order, command) is not None
                or _needs_layered_print_build(order)
            ):
                slow.append((position, entry))
            else:
                quick.append((position, entry))

        def ready_orders():
            yield from quick
            for future in as_completed(built):
                yield built[future]
            yield from slow

        processed_senders: set[str] = set()
        waiting: dict[str, list[tuple[int, tuple[str, dict[str, Any], dict[str, Any]]]]] = {}
        for position, entry in ready_orders():
            order_ref = entry[0]
            kit = kit_print.get(order_ref)
            sender_ref = kit.sender_ref if kit is not None else None
            if sender_ref and order_ref != sender_ref and sender_ref not in processed_senders:
                waiting.setdefault(sender_ref, []).append((position, entry))
                continue
            yield position, entry
            if sender_ref == order_ref:
                processed_senders.add(order_ref)
                yield from waiting.pop(order_ref, [])

    @contextmanager
    def _parallel_print_builds(
        self,
        resolved_orders: list[tuple[str, dict[str, Any], dict[str, Any]]],
        command: OrderActionCommand,
        skip: set[tuple[str, str]],
        sha_cache: dict[tuple[str, int, int], str] | None = None,
    ):
        """Сборки пакета на время ``_prepare``; не взятые циклом — дождаться и освободить."""
        builds, executor = self._start_print_builds(resolved_orders, command, skip, sha_cache)
        try:
            yield builds
        finally:
            for stored_id, _build_key, future in builds.values():
                future.exception()
                self._release_action(stored_id)
            builds.clear()
            if executor is not None:
                executor.shutdown(wait=True)

    def _forced_print_build(
        self,
        run: dict[str, Any],
        order: dict[str, Any],
        *,
        created_by_action: str = FORCED_PRINT_BUILD,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, int, str, dict[str, Any]]:
        """Собрать итоговый PDF заказа с диагностическим PDF и одним лишь низким разрешением
        и зарегистрировать его новой ревизией с проверкой PitStop (как ``recheck_pdf_revision``).

        ``created_by_action``: ``forced_print_build`` — красный заказ по подтверждению
        оператора; ``print_build`` — жёлтый заказ (диагностический PDF не печатается).

        Возвращает ``(заказ, pitstop, ревизия, sha256, сведения для журнала)``. Любой сбой
        (сборка, PitStop, превью) — ``FileLifecycleError`` с текстом для оператора; тогда
        ревизия не сохраняется и диагностический PDF остаётся на месте.
        """
        assessment = (
            print_build_assessment(order)
            if created_by_action == PRINT_BUILD
            else forced_build_assessment(order)
        )
        if assessment is None or not assessment.eligible:
            raise FileLifecycleError(
                "Заказ нельзя собрать для печати: у него есть ошибки, при которых печать "
                "запрещена (число сторон и страниц, нечитаемый файл). Исправьте макет и повторите проверку."
            )
        if self.forced_print_builder is None:
            raise FileLifecycleError(
                "Сборка итогового PDF при печати не настроена (нет callas pdfToolbox): "
                "заказ не отправлен в печать."
            )
        previous = Path(str(order["pdf_path"])) if order.get("pdf_path") else None
        root = pdf_root_for(previous) if previous else Path(run["options"]["input_path"]) / "PDF"
        root.mkdir(parents=True, exist_ok=True)
        logger.info(
            "order.forced_print_build.start run_id=%s order_id=%s min_dpi=%s action=%s",
            run.get("id"), order.get("order_id"), assessment.min_dpi, created_by_action,
        )
        with share_temp_dir(prefix=".forced-build-", dir=root) as build_dir:
            try:
                build = self.forced_print_builder(run, order, Path(build_dir))
            except ForcedPrintBuildError as exc:
                raise FileLifecycleError(str(exc)) from exc
            except Exception as exc:
                logger.exception(
                    "order.forced_print_build_failed run_id=%s order_id=%s",
                    run.get("id"), order.get("order_id"),
                )
                raise FileLifecycleError(
                    f"Итоговый PDF не собран: {type(exc).__name__}: {exc}. "
                    "Заказ не отправлен в печать."
                ) from exc
            updated, pitstop, revision, sha256 = self.recheck_pdf_revision(
                run, order, Path(build.pdf_path),
                prebuilt=build, created_by_action=created_by_action,
            )
        info = {
            "created_by_action": created_by_action,
            "pdf_revision": revision,
            "pdf_sha256": sha256,
            "status_after_build": updated.get("status"),
            "pitstop_verdict": (pitstop or {}).get("verdict"),
            "min_dpi": assessment.min_dpi,
            "required_dpi": assessment.required_dpi,
            "low_dpi_count": len(assessment.low_dpi_messages),
            "color_conversion": (build.color_conversion or {}).get("status"),
            "low_dpi_errors": list(assessment.all_messages[:20]),
        }
        logger.warning(
            "order.forced_print_build.done run_id=%s order_id=%s revision=%s status=%s verdict=%s action=%s",
            run.get("id"), order.get("order_id"), revision, info["status_after_build"],
            info["pitstop_verdict"], created_by_action,
        )
        return updated, pitstop, revision, sha256, info

    def _pitstop_baseline_for(
        self, order: dict[str, Any], *, callas_fix: bool
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """(baseline to store now, baseline to compare with) for a PDF revision.

        The baseline is the PitStop check of the order's first PDF revision. It
        is captured once, on the first accepted Callas fix, and never replaced;
        chained fixes compare against it. After a revision that was not a
        Callas fix (manual replacement, reviewed TIFF) there is nothing to
        compare against: the PDF is no longer the client's original plus fixes.
        """
        if not callas_fix or self.pitstop_fix_baseline is None:
            return None, None
        if order.get("pitstop_baseline_invalid_since_revision") is not None:
            return None, None
        stored = order.get("pitstop_baseline")
        if stored:
            return None, stored
        current = order.get("pitstop")
        if is_original_check(current, order.get("current_pdf_revision")):
            captured = deepcopy(current)
            return captured, captured
        return None, None

    def _claim_action(self, order_result_id: int, action: str) -> str | None:
        """Claim an order without waiting; return the action already in progress."""
        with self._action_locks_guard:
            current = self._action_locks.get(order_result_id)
            if current is not None:
                return current[1]
            lock = Lock()
            lock.acquire()
            self._action_locks[order_result_id] = (lock, action)
            return None

    def _release_action(self, order_result_id: int) -> None:
        with self._action_locks_guard:
            current = self._action_locks.pop(order_result_id, None)
            if current is not None:
                current[0].release()

    @staticmethod
    def _store_action_failure(
        session: Any,
        action_record: OrderAction,
        item: Mapping[str, Any],
        *,
        run_id: str,
        action: str,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        """Сохранить в ``order_actions`` неудачу действия с тем, что видел оператор.

        ``cms_response_json["result"]`` — статус ответа (``review_required``, ``error``,
        ``rejected``, ``conflict``), код и сообщение: по ним карточка заказа после
        перезагрузки показывает то же, что сразу после нажатия. Уже сохранённые там
        сведения (PitStop, сборка PDF) и ``extra`` сохраняются рядом.
        """
        result: dict[str, Any] = {
            "status": item.get("status") or "error",
            "message": str(item.get("message") or ""),
        }
        if item.get("code"):
            result["code"] = item["code"]
        if item.get("generated_layered_file_ids"):
            result["generated_layered_file_ids"] = list(item["generated_layered_file_ids"])
        response: dict[str, Any] = {}
        if action_record.cms_response_json:
            try:
                stored = json.loads(action_record.cms_response_json)
            except (TypeError, ValueError):
                stored = None
            if isinstance(stored, dict):
                response.update(stored)
        response.update(extra or {})
        response["result"] = result
        action_record.status = "failed"
        action_record.cms_response_json = json.dumps(response, ensure_ascii=False)
        session.commit()
        logger.warning(
            "order.action_failed run_id=%s order_id=%s action=%s status=%s code=%s message=%s",
            run_id,
            item.get("order_id"),
            action,
            result["status"],
            result.get("code") or "-",
            result["message"],
        )

    @staticmethod
    def _busy_result(
        order_id: str, requested_action: str, active_action: str
    ) -> dict[str, Any]:
        if requested_action == active_action:
            return {
                "order_id": order_id,
                "status": "pending",
                "idempotent": True,
                "message": "Это действие над заказом уже выполняется.",
            }
        return {
            "order_id": order_id,
            "status": "conflict",
            "message": "Над заказом уже выполняется другое действие.",
        }

    @staticmethod
    def _terminal_status_for_action(action: str) -> str:
        return (
            "accepted_for_print"
            if action == "print"
            else "returned_for_rework"
        )

    @staticmethod
    def _invoke_lifecycle(
        method, order: dict[str, Any], conflict_strategy: str, **extra: Any
    ):
        try:
            return method(order, conflict_strategy=conflict_strategy, **extra)
        except TypeError as exc:
            if "before_pdf_move" in extra:
                raise
            if "conflict_strategy" not in str(exc) and not any(
                key in str(exc) for key in extra
            ):
                raise
            return method(order)

    @staticmethod
    def _check_review_hold(session: Session, path: Path) -> None:
        if print_path_has_review_hold(session, path):
            raise FileLifecycleError(
                f"PDF {path.name} готовится к фоновой выгрузке в «Сборку». Повторите действие чуть позже."
            )

    def _reserve_review_pdf(
        self, session: Session, action: OrderAction, target: Path,
        order: dict[str, Any], change_codes: list[int],
    ) -> None:
        """Hold the exact Print destination before its contents become visible to the mover."""
        target = target.resolve()
        self._check_review_hold(session, target)
        codes = review_change_codes(change_codes)
        if codes:
            issue_codes = sorted(
                set(order.get("current_pdf_review_issue_codes") or ())
                | set(review_issue_codes(order, codes))
            )
            revision_id = session.scalar(
                select(PdfRevision.id).where(
                    PdfRevision.order_result_id == action.order_result_id,
                    PdfRevision.revision_number == order.get("current_pdf_revision"),
                )
            )
            enqueue_review_upload(
                session,
                order_action_id=action.id,
                pdf_revision_id=revision_id,
                source_path=target,
                remote_name=target.name,
                sha256=order.get("current_pdf_sha256"),
                change_codes=codes,
                issue_codes=issue_codes,
            )
        # Release the DB transaction before SMB moves or network calls. The job
        # becomes visible to the upload worker only when the action is prepared.
        session.commit()

    @staticmethod
    def _return_preview_upload_paths(
        input_path: Path, transition: Any, preview_name: str
    ) -> list[Path]:
        """Find the previews after a return transition for one batch upload."""
        paths = [Path(path) for path in transition.preview_paths if Path(path).is_file()]
        matching = [path for path in paths if path.name == preview_name]
        if matching:
            return matching
        if preview_name:
            collage = input_path / "Previews" / "Return" / preview_name
            if not collage.is_file():
                raise FileLifecycleError(
                    f"Не найдено превью для загрузки: {preview_name}"
                )
            else:
                return [collage]
        raise FileLifecycleError("Не сформировано превью для возврата в Sborka.")

    @staticmethod
    def _remove_uploaded_previews(paths: list[Path]) -> None:
        """Remove local copies only after the remote action is committed."""
        for path in dict.fromkeys(paths):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                # The Sborka action has already completed at this point.  A
                # cleanup failure must not make a completed return retryable.
                logger.warning(
                    "preview.local_cleanup_failed file=%s error=%s", path.name, exc
                )

    def submit(self, command: OrderActionCommand, action: str) -> dict[str, list[dict[str, Any]]]:
        """Queue an operator action and return without waiting for FTP/HTTP I/O."""
        run_key = command.run_id or "active"
        keys = {(run_key, str(order_id), action) for order_id in command.order_ids}
        with self._background_guard:
            already_queued = keys & self._background_actions
            queued = keys - already_queued
            self._background_actions.update(queued)
            if queued and self._background_executor is None:
                self._background_executor = ThreadPoolExecutor(
                    max_workers=2, thread_name_prefix="image-magic-actions"
                )
            executor = self._background_executor

        if queued and executor is not None:
            future = executor.submit(self._run_background, command, action, queued)
            future.add_done_callback(self._log_background_failure)
        return {
            "items": [
                {
                    "order_id": str(order_id),
                    "status": "pending",
                    "message": (
                        "Действие уже выполняется в фоне."
                        if (run_key, str(order_id), action) in already_queued
                        else "Задача поставлена в очередь. Загрузка продолжается в фоне."
                    ),
                }
                for order_id in command.order_ids
            ]
        }

    def _run_background(
        self,
        command: OrderActionCommand,
        action: str,
        keys: set[tuple[str, str, str]],
    ) -> None:
        try:
            self.prepare(command, action)
        finally:
            with self._background_guard:
                self._background_actions.difference_update(keys)

    @staticmethod
    def _log_background_failure(future: Future[None]) -> None:
        try:
            future.result()
        except Exception as exc:
            logger.error(
                "order.background_action_failed error=%s",
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    def shutdown(self) -> None:
        """Finish queued actions during a graceful server shutdown."""
        with self._background_guard:
            executor, self._background_executor = self._background_executor, None
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=False)

    def prepare(
        self, command: OrderActionCommand, action: str
    ) -> dict[str, list[dict[str, Any]]]:
        """Отправить в печать или вернуть; заказы комплекта Sborka — как одна операция."""
        if self.kit_resolver is not None and action == "reject" and self.rework_sender is not None:
            return self._prepare_reject_with_kits(command)
        if action == "print":
            result = (
                self._prepare_print_with_kits(command)
                if self.kit_resolver is not None
                else self._prepare(command, action)
            )
            result["print_summary"] = print_summary(command.order_ids, result["items"])
            if result["print_summary"]["missing"]:
                logger.error(
                    "order.print_summary_missing run_id=%s missing=%s",
                    command.run_id, ",".join(result["print_summary"]["missing"]),
                )
            return result
        return self._prepare(command, action)

    @contextmanager
    def _kit_lock(self, run_id: str, main_id: str):
        """Обработать печать или возврат комплекта в одном запуске последовательно."""
        with self._kit_locks_guard:
            lock = self._kit_locks.setdefault((run_id, main_id), Lock())
        with lock:
            yield

    def _kit_of(self, order_ref: str, run_id: str | None, *, live: bool):
        """``(run, order, kit)``; kit — ``None`` вне комплекта или если заказ не найден."""
        try:
            run, order = self.order_finder(order_ref, run_id)
        except Exception:
            return None, None, None
        kits = self.kit_resolver.for_run(run, live=live) if self.kit_resolver else {}
        return run, order, kits.get(str(order.get("order_id") or order.get("id") or ""))

    @staticmethod
    def _order_ref(order: dict[str, Any]) -> str:
        return str(order.get("aggregate_id") or order.get("order_id") or order.get("id"))

    def _prepare_print_with_kits(self, command: OrderActionCommand) -> dict[str, list[dict[str, Any]]]:
        """Проверить комплект целиком, провести его в Sborka по главному."""
        resolved = [self._kit_of(ref, command.run_id, live=False) for ref in command.order_ids]
        keys = {
            (str(run["id"]), str(kit["main_id"]))
            for run, _, kit in resolved if kit is not None
        }
        with ExitStack() as locks:
            if self.prepress_sender is not None:
                for run_id, main_id in sorted(keys):
                    locks.enter_context(self._kit_lock(run_id, main_id))
                if keys:
                    # Другой запрос мог провести главный заказ, пока мы ждали блокировку.
                    resolved = [self._kit_of(ref, command.run_id, live=False) for ref in command.order_ids]
            return self._print_checked_kits(command, resolved)

    def _print_checked_kits(
        self,
        command: OrderActionCommand,
        resolved: list[tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]],
    ) -> dict[str, list[dict[str, Any]]]:
        allowed: list[str] = []
        blocked: list[dict[str, Any]] = []
        requested_by_kit: dict[tuple[str, str], dict[str, str]] = {}
        for order_ref, (run, order, kit) in zip(command.order_ids, resolved):
            if kit is not None:
                key = (str(run["id"]), str(kit["main_id"]))
                requested_by_kit.setdefault(key, {})[str(order["order_id"])] = order_ref
        kit_statuses: dict[tuple[str, str], _KitPrintStatus] = {}
        kit_print: dict[str, _KitPrintStatus] = {}
        gaps_by_kit: dict[tuple[str, str], tuple[dict[str, Any], set[str]]] = {}
        for order_ref, (run, order, kit) in zip(command.order_ids, resolved):
            if kit is None:
                allowed.append(order_ref)
                continue
            main_id = str(kit["main_id"])
            key = (str(run["id"]), main_id)
            mains = [item for item in run_orders(run) if str(item.get("order_id")) == main_id]
            if len(mains) > 1 and self.prepress_sender is not None:
                blocked.append({
                    "order_id": str(order["order_id"]),
                    "status": "rejected",
                    "code": "ambiguous_external_order_id",
                    "message": f"В проверке несколько заказов с номером главного заказа {main_id}.",
                })
                continue
            main = mains[0] if mains else None
            if main is not None and main.get("status") == "returned_for_rework":
                blocked.append({
                    "order_id": str(order.get("order_id")),
                    "status": "rejected",
                    "code": "kit_returned",
                    "message": (
                        f"Заказ входит в комплект {kit['main_id']}, который возвращён клиенту "
                        "на доработку; в печать не отправлен."
                    ),
                })
                continue
            if key not in gaps_by_kit:
                gaps_by_kit[key] = self._kit_print_gaps(run, kit, set(requested_by_kit[key]))
            info, already_printed = gaps_by_kit[key]
            if info["missing_ids"] or info["unselected_ids"]:
                blocked.append({
                    "order_id": str(order.get("order_id")),
                    "status": "rejected",
                    "code": "kit_incomplete",
                    "message": kit_incomplete_message(info),
                    "kit_incomplete": info,
                })
                continue
            if self.prepress_sender is not None:
                if key not in kit_statuses:
                    selected = requested_by_kit[key]
                    main_status = (main or {}).get("status")
                    confirmed = main_id in already_printed or main_status == "accepted_for_print"
                    sender_ref = selected.get(main_id)
                    if main_status == "cancelled":
                        # PDF отменённого главного не нужен. Запрос от его имени
                        # выполняется при переносе первого выбранного подзаказа.
                        confirmed = self._kit_print_confirmed(key[0], main_id)
                        active_ids = {
                            str(item["order_id"]) for item in run_orders(run)
                            if item.get("status") not in (*TERMINAL_KIT_STATUSES, "cancelled")
                        }
                        sender_ref = next((ref for oid, ref in selected.items() if oid in active_ids), None)
                    kit_statuses[key] = _KitPrintStatus(
                        main_id, None if confirmed else sender_ref, confirmed
                    )
                kit_print[order_ref] = kit_statuses[key]
            allowed.append(order_ref)
        for key, (info, _) in gaps_by_kit.items():
            if info["missing_ids"] or info["unselected_ids"]:
                logger.warning(
                    "order.kit_incomplete_print_refused run_id=%s main_id=%s missing=%s unselected=%s",
                    key[0], key[1], ",".join(info["missing_ids"]), ",".join(info["unselected_ids"]),
                )
        items = list(blocked)
        if allowed:
            items = self._prepare(
                replace(command, order_ids=tuple(allowed)), "print", kit_print=kit_print
            )["items"] + items
        return {"items": items}

    def _kit_print_confirmed(self, run_id: str, main_id: str) -> bool:
        with self.session_factory() as session:
            return session.scalar(
                select(OrderAction.id)
                .join(OrderResult, OrderResult.id == OrderAction.order_result_id)
                .where(
                    OrderResult.run_id == run_id,
                    OrderAction.action == "print",
                    OrderAction.status == "prepared",
                    OrderAction.cms_response_json.contains(f'"kit_main_id": "{main_id}"'),
                    OrderAction.cms_response_json.contains('"sent_as_kit_main": true'),
                )
                .limit(1)
            ) is not None

    def _kit_print_gaps(
        self, run: Mapping[str, Any], kit: Mapping[str, Any], requested: set[str]
    ) -> tuple[dict[str, Any], set[str]]:
        """Ожидаемое и фактическое количество заказов комплекта для «В печать».

        ``missing_ids`` — заказов нет в проверке (файл не дошёл) и они не в печати;
        ``unselected_ids`` — заказ есть в проверке, но не выбран в этом запросе и не в печати.
        Заказ, уже отправленный в печать (в этой или другой проверке), и заказ, отменённый
        клиентом, недостающим не считаются. Порядок — как в комплекте.
        """
        members = [str(member) for member in kit.get("member_ids") or []]
        statuses = {str(item.get("order_id")): item.get("status") for item in run_orders(run)}
        open_members = [
            member for member in members
            if member not in requested
            and statuses.get(member) not in ("accepted_for_print", "cancelled")
        ]
        printed: set[str] = set()
        if open_members:
            with self.session_factory() as session:
                printed = set(session.scalars(
                    select(OrderResult.order_id).where(
                        OrderResult.order_id.in_(open_members),
                        OrderResult.status == "accepted_for_print",
                    )
                ))
        gaps = [member for member in open_members if member not in printed]
        return {
            "main_id": str(kit["main_id"]),
            "size": int(kit.get("size") or len(members)),
            "present": sum(1 for member in members if member in statuses),
            "missing_ids": [member for member in gaps if member not in statuses],
            "unselected_ids": [member for member in gaps if member in statuses],
        }, printed

    def _prepare_reject_with_kits(self, command: OrderActionCommand) -> dict[str, list[dict[str, Any]]]:
        """Возврат: комплект — через главный заказ в Sborka, остальные — только локально.

        Sborka при возврате главного заказа возвращает весь комплект, а возврат подзаказа
        не подтверждает. Поэтому в Sborka уходит только главный заказ (с комментарием
        этого запроса и превью главного), а все остальные заказы комплекта из этого
        запуска переносятся в Troubles без запроса в Sborka. Если главный уже возвращён
        (например, старый рассинхрон), остальные просто догоняются локально.
        """
        plain: list[str] = []
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for order_ref in command.order_ids:
            run, order, kit = self._kit_of(order_ref, command.run_id, live=True)
            if kit is None:
                plain.append(order_ref)
                continue
            key = (str(run.get("id") or ""), str(kit["main_id"]))
            group = groups.setdefault(key, {"kit": kit, "refs": []})
            group["refs"].append(order_ref)
        items: list[dict[str, Any]] = []
        if plain:
            items.extend(self._prepare(replace(command, order_ids=tuple(plain)), "reject")["items"])
        for (run_id, main_id), group in groups.items():
            with self._kit_lock(run_id, main_id):
                items.extend(self._reject_kit(command, run_id, main_id, group["kit"], group["refs"]))
        return {"items": items}

    def _reject_kit(
        self,
        command: OrderActionCommand,
        run_id: str,
        main_id: str,
        kit: dict[str, Any],
        selected_refs: list[str],
    ) -> list[dict[str, Any]]:
        """Возврат комплекта (вызывается под блокировкой комплекта).

        1. Комплект уже возвращён (главный — в этом запуске или недавно у нас) — все
           заказы комплекта этого запуска возвращаются локально.
        2. Главный в запуске — в Sborka уходит главный, остальные — локально.
        3. Главного в запуске нет (придёт позже или уже в Troubles без записи) — в Sborka
           уходит номер главного с комментарием и превью выбранного заказа, остальные —
           локально. Заказы комплекта из следующих проверок догоняются по п. 1.
        Заказы, которые ещё проверяются, не трогаются: их догоняют после проверки.
        """
        run, _ = self.order_finder(selected_refs[0], command.run_id)  # свежее состояние
        by_id = {str(order.get("order_id")): order for order in run_orders(run)}
        selected_ids = [
            str((self._kit_of(ref, command.run_id, live=False)[1] or {}).get("order_id") or ref)
            for ref in selected_refs
        ]
        size = kit.get("size") or len(kit.get("member_ids") or [])
        members = [by_id[m] for m in kit.get("member_ids") or [] if m in by_id]
        main = by_id.get(main_id)
        items: list[dict[str, Any]] = []
        busy = {
            str(order.get("order_id")) for order in members
            if self._order_in_progress(run_id, self._order_ref(order))
        }
        kit_returned = (
            main is not None and main.get("status") == "returned_for_rework"
        ) or self._kit_returned_in_history(main_id)

        if not kit_returned:
            if main is not None:
                if main_id in busy:
                    return [self._kit_busy_item(order_id, main_id) for order_id in selected_ids]
                carrier, send_as = main, {}
            else:
                # Главного нет в проверке: возврат комплекта — по номеру главного заказа,
                # с превью и комментарием первого выбранного готового заказа.
                carrier = next(
                    (
                        by_id[order_id] for order_id in selected_ids
                        if order_id in by_id and order_id not in busy
                        and by_id[order_id].get("status") not in TERMINAL_KIT_STATUSES
                    ),
                    None,
                )
                if carrier is None:
                    return [self._kit_busy_item(order_id, main_id) for order_id in selected_ids]
                send_as = {str(carrier.get("order_id")): main_id}
            carrier_items = self._prepare(
                replace(command, order_ids=(self._order_ref(carrier),)), "reject", kit_send_as=send_as,
            )["items"]
            items.extend(carrier_items)
            if not any(item.get("status") == "prepared" for item in carrier_items):
                failed = next((item.get("message") for item in carrier_items if item.get("message")), "")
                items.extend(
                    {
                        "order_id": order_id,
                        "status": "rejected",
                        "code": "kit_main_failed",
                        "message": (
                            f"Комплект {main_id} не возвращён: не удалось вернуть главный заказ "
                            f"{carrier.get('order_id')}. {failed}"
                        ).strip(),
                    }
                    for order_id in selected_ids if order_id != str(carrier.get("order_id"))
                )
                return items
            logger.info(
                "order.kit_returned run_id=%s main_id=%s size=%s via=%s",
                run_id, main_id, size, carrier.get("order_id"),
            )
            run, _ = self.order_finder(selected_refs[0], command.run_id)
            by_id = {str(order.get("order_id")): order for order in run_orders(run)}
            members = [by_id[m] for m in kit.get("member_ids") or [] if m in by_id]
        else:
            logger.info("order.kit_already_returned run_id=%s main_id=%s", run_id, main_id)

        pending = [
            order for order in members
            if order.get("status") not in TERMINAL_KIT_STATUSES
            and str(order.get("order_id")) not in busy
        ]
        if pending:
            local = {str(order.get("order_id")): main_id for order in pending}
            items.extend(
                self._prepare(
                    replace(command, order_ids=tuple(self._order_ref(order) for order in pending)),
                    "reject",
                    kit_local=local,
                )["items"]
            )
        reported = {str(item.get("order_id")) for item in items}
        for order in members:
            order_id = str(order.get("order_id"))
            if order_id in reported:
                continue
            if order_id in busy:
                items.append(self._kit_busy_item(order_id, main_id))
            elif order.get("status") == "returned_for_rework" and order_id in selected_ids:
                items.append({"order_id": order_id, "status": "prepared", "idempotent": True})
            elif order.get("status") == "accepted_for_print":
                items.append({
                    "order_id": order_id,
                    "status": "rejected",
                    "code": "kit_member_printed",
                    "message": (
                        f"Заказ уже отправлен в печать, а Sborka вернула клиенту весь комплект "
                        f"{main_id}: проверьте этот заказ вручную."
                    ),
                })
        return items

    @staticmethod
    def _kit_busy_item(order_id: str, main_id: str) -> dict[str, Any]:
        return {
            "order_id": order_id,
            "status": "rejected",
            "code": "order_in_progress",
            "message": (
                f"Заказ комплекта {main_id} ещё проверяется: дождитесь окончания проверки и "
                "верните его снова — повторного запроса в Sborka не будет."
            ),
        }

    def _order_in_progress(self, run_id: str, order_ref: str) -> bool:
        probe = getattr(self.coordinator, "order_in_progress", None)
        return bool(probe(run_id, order_ref)) if probe is not None else False

    def _kit_returned_in_history(self, main_id: str) -> bool:
        """Комплект недавно возвращён у нас: главный в другой проверке или возврат
        «в составе комплекта» с этим главным (за ``KIT_RETURN_MEMORY``)."""
        since = datetime.now(timezone.utc).replace(tzinfo=None) - KIT_RETURN_MEMORY
        marker = f'"kit_main_id": "{main_id}"'
        with self.session_factory() as session:
            main_returned = session.scalar(
                select(OrderResult.id).where(
                    OrderResult.order_id == main_id,
                    OrderResult.status == "returned_for_rework",
                    OrderResult.updated_at >= since,
                ).limit(1)
            )
            if main_returned is not None:
                return True
            return session.scalar(
                select(OrderAction.id).where(
                    OrderAction.action == "reject",
                    OrderAction.status == "prepared",
                    OrderAction.created_at >= since,
                    OrderAction.cms_response_json.contains(marker),
                ).limit(1)
            ) is not None

    def _prepare(
        self,
        command: OrderActionCommand,
        action: str,
        kit_local: Mapping[str, str] | None = None,
        kit_send_as: Mapping[str, str] | None = None,
        print_notes: Mapping[str, Mapping[str, Any]] | None = None,
        kit_print: Mapping[str, _KitPrintStatus] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """``kit_local`` — заказы комплекта, возвращаемые без запроса в Sborka:
        {номер заказа: главный заказ, уже возвращённый в Sborka}. ``kit_send_as`` —
        {номер заказа: главный заказ}: возврат в Sborka уходит под номером главного
        (главного нет в проверке), превью и комментарий — этого заказа."""
        kit_local = kit_local or {}
        kit_send_as = kit_send_as or {}
        kit_print = kit_print or {}
        # {номер заказа: доп. поля ответа и истории действия} (подтверждённый неполный комплект).
        print_notes = print_notes or {}
        # (позиция заказа в запросе, итог): заказы печати обходятся не по порядку запроса
        # (``_print_loop_order``), а ответ остаётся в порядке запроса.
        results: list[tuple[int, dict[str, Any]]] = []
        current_identity = {"order_id": "", "aggregate_id": "", "include_aggregate_id": False}
        current_position = {"index": 0}

        def add_result(item: dict[str, Any]) -> None:
            item.setdefault("order_id", current_identity["order_id"])
            if current_identity["include_aggregate_id"]:
                item.setdefault("aggregate_id", current_identity["aggregate_id"])
            results.append((current_position["index"], item))

        batch_prepress_result = None
        # Заказы, отправленные в Sborka одним пакетным запросом; остальные — по одному.
        batch_order_ids: set[str] = set()
        resolved_orders = [
            (order_ref, *self.order_finder(order_ref, command.run_id))
            for order_ref in command.order_ids
        ]
        external_order_ids = [
            str(order.get("order_id") or order.get("id") or order_ref)
            for order_ref, _run, order in resolved_orders
        ]
        ambiguous_external_refs: set[tuple[str, str]] = set()
        for order_ref, run, order in resolved_orders:
            real_id = str(order.get("order_id") or order.get("id") or order_ref)
            run_orders = run.get("orders") or {}
            order_values = run_orders.values() if isinstance(run_orders, dict) else run_orders
            matching_order_identities = [
                str(candidate.get("aggregate_id") or candidate.get("order_id") or candidate.get("id") or "")
                for candidate in order_values
                if str(candidate.get("order_id") or candidate.get("id") or "") == real_id
            ]
            if len(set(matching_order_identities)) > 1:
                ambiguous_external_refs.add(
                    (str(run.get("id") or ""), str(order.get("aggregate_id") or order_ref))
                )
        selected_identities: dict[str, set[tuple[str, str]]] = {}
        for order_ref, run, order in resolved_orders:
            real_id = str(order.get("order_id") or order.get("id") or order_ref)
            selected_identities.setdefault(real_id, set()).add(
                (str(run.get("id") or ""), str(order.get("customer_id") or ""))
            )
        duplicate_external_ids = {
            order_id
            for order_id, identities in selected_identities.items()
            if len(identities) > 1
        }
        for order_ref, run, order in resolved_orders:
            real_id = str(order.get("order_id") or order.get("id") or order_ref)
            if real_id in duplicate_external_ids:
                ambiguous_external_refs.add(
                    (str(run.get("id") or ""), str(order.get("aggregate_id") or order_ref))
                )
        sends_to_external_service = (
            (action == "print" and self.prepress_sender is not None)
            or (action == "reject" and self.rework_sender is not None)
        )
        # Заказ, который Sborka уже приняла в препресс, напечатала, отправила или вернула,
        # не отправляется снова: повторный запрос сменил бы ему статус. Проверка — до
        # пакетной отправки и до сборок итоговых PDF.
        sborka_refusals = (
            self._sborka_status_refusals(
                action, resolved_orders,
                kit_print=kit_print, kit_local=kit_local, kit_send_as=kit_send_as,
            )
            if sends_to_external_service
            else {}
        )
        if (
            action == "print"
            and self.prepress_sender is not None
            and len(external_order_ids) > 1
            and not duplicate_external_ids
        ):
            # Send only orders that will really pass the local validation:
            # the external status change cannot be rolled back if a later
            # local check rejects an order.
            eligible_external_ids = [
                str(order.get("order_id") or order.get("id") or order_ref)
                for order_ref, _run, order in resolved_orders
                if order_ref not in kit_print
                and order_ref not in sborka_refusals
                and self._batch_print_eligible(order, command, run_id=str(_run["id"]))
            ]
            if len(eligible_external_ids) > 1:
                batch_prepress_result = self.prepress_sender(
                    eligible_external_ids, None
                )
                batch_order_ids = set(eligible_external_ids)
        build_skip = set(ambiguous_external_refs) if sends_to_external_service else set()
        build_skip.update(
            (str(run.get("id") or ""), str(order.get("aggregate_id") or order_ref))
            for order_ref, run, order in resolved_orders
            if order_ref in sborka_refusals
        )
        # SHA-256 PDF заказов: считается один раз на запрос (оценка перепроверок и цикл).
        sha_cache: dict[tuple[str, int, int], str] = {}
        with (
            self._parallel_print_builds(
                resolved_orders if action == "print" else [], command, build_skip, sha_cache
            ) as parallel_builds,
            self.session_factory() as session,
        ):
            loop_orders = (
                self._print_loop_order(resolved_orders, parallel_builds, command, kit_print)
                if action == "print"
                else enumerate(resolved_orders)
            )
            for position, (order_ref, run, order) in loop_orders:
                current_position["index"] = position
                order_id = str(order.get("order_id") or order.get("id") or order_ref)
                aggregate_id = str(order.get("aggregate_id") or order_ref)
                customer_id = order.get("customer_id")
                if customer_id is not None:
                    customer_id = str(customer_id)
                current_identity["order_id"] = order_id
                current_identity["aggregate_id"] = aggregate_id
                current_identity["include_aggregate_id"] = order_ref == aggregate_id and aggregate_id != order_id
                if self._order_in_progress(str(run.get("id") or ""), aggregate_id):
                    # Проверка ещё пишет результат этого заказа: перенос файлов сейчас
                    # перезаписался бы её итогом (возврат комплекта 26234881, 18.11).
                    add_result(
                        {
                            "order_id": order_id,
                            "status": "rejected",
                            "code": "order_in_progress",
                            "message": "Заказ ещё проверяется: дождитесь окончания обработки и повторите.",
                        }
                    )
                    continue
                if sends_to_external_service and (str(run.get("id") or ""), aggregate_id) in ambiguous_external_refs:
                    add_result(
                        {
                            "order_id": order_id,
                            "status": "rejected",
                            "code": "ambiguous_external_order_id",
                            "message": (
                                "Внешняя система не различает клиентов с одинаковым "
                                "номером заказа; действие не выполнено."
                            ),
                        }
                    )
                    continue
                order_status = order.get("status")
                print_kit = kit_print.get(order_ref)
                sborka_refusal = sborka_refusals.get(order_ref)
                if (
                    sborka_refusal is None
                    and print_kit is not None
                    and not print_kit.confirmed
                    and print_kit.sender_ref in sborka_refusals
                    and order_status != "accepted_for_print"
                ):
                    # Главный заказ комплекта не отправлен из-за статуса в Sborka.
                    sborka_refusal = kit_member_refusal(
                        action, order_id, sborka_refusals[print_kit.sender_ref],
                        print_kit.main_id, self.sborka_status_guard.allowed_statuses,
                    )
                if sborka_refusal is not None:
                    logger.warning(
                        "order.sborka_status_refused action=%s run_id=%s order_id=%s sborka_status=%s code=%s",
                        action, run.get("id"), order_id,
                        sborka_refusal.get("sborka_status"), sborka_refusal.get("code"),
                    )
                    add_result({**sborka_refusal, "order_id": order_id})
                    continue
                if (
                    print_kit is not None
                    and not print_kit.confirmed
                    and order_ref != print_kit.sender_ref
                    and order_status != "accepted_for_print"
                ):
                    add_result({
                        "status": "rejected",
                        "code": "kit_main_failed",
                        "message": (
                            f"Комплект {print_kit.main_id} не проведён в Сборке. "
                            "Проверьте результат отправки главного заказа."
                        ),
                    })
                    continue
                # Заказ, ждущий решения по коррекции, возвращается как есть и в идущей
                # проверке (комплект 26321285, 03.12: требовать «Применить»/«Отклонить»
                # для каждого заказа комплекта перед возвратом не нужно). Пока он ждёт,
                # проверка его не обрабатывает, а решение по вернутому заказу
                # RunCoordinator уже не примет («order is not waiting for confirmation»).
                fix_state = (
                    read_callas_fix_state_for_run(order["pdf_path"], run["id"])
                    if order.get("pdf_path")
                    else None
                )
                # Красный заказ уходит в печать только с явным подтверждением оператора
                # и только если готов итоговый PDF (см. print_readiness) либо его можно
                # собрать при печати (одно лишь низкое разрешение, services/forced_print.py).
                current_blockers = (
                    print_blockers(order, fix_state)
                    if action == "print" and order_status == "error"
                    else []
                )
                forced_print = (
                    action == "print"
                    and order_status == "error"
                    and command.confirm_failed_processing
                    and print_mode(current_blockers) == "forced"
                )
                forced_build = forced_print and is_forced_build(current_blockers)
                if (
                    action == "print"
                    and order_status
                    not in {"accepted_for_print", "returned_for_rework"}
                    and not (
                        (
                            order_status in {"passed", "warning"}
                            and pitstop_ready(order)
                        )
                        or forced_print
                    )
                ):
                    blockers = print_blockers(order, fix_state)
                    add_result(
                        {
                            "order_id": order_id,
                            "status": "rejected",
                            **(
                                {"code": "forced_print_confirmation"}
                                if blockers
                                and all(item["kind"] == "confirm" for item in blockers)
                                else {}
                            ),
                            "message": " ".join(item["message"] for item in blockers)
                            or "Заказ не прошёл проверку.",
                            "blockers": blockers,
                        }
                    )
                    continue
                # Жёлтый (зелёный) заказ с диагностическим PDF: сам файл не печатается.
                # Одно лишь низкое разрешение — итоговый PDF собирается при печати
                # (``print_build``), иначе печать заблокирована.
                print_build = False
                if (
                    action == "print"
                    and order_status in {"passed", "warning"}
                    and order.get("pdf_kind") == "diagnostic"
                ):
                    yellow_blockers = print_blockers(order, fix_state)
                    hard_blockers = [
                        item for item in yellow_blockers if item["kind"] not in {"approval", "confirm"}
                    ]
                    confirm_blockers = [item for item in yellow_blockers if item["kind"] == "confirm"]
                    if not hard_blockers and confirm_blockers and not command.confirm_failed_processing:
                        add_result(
                            {
                                "order_id": order_id,
                                "status": "rejected",
                                "code": "forced_print_confirmation",
                                "message": " ".join(item["message"] for item in confirm_blockers),
                                "blockers": confirm_blockers,
                            }
                        )
                        continue
                    if hard_blockers:
                        add_result(
                            {
                                "order_id": order_id,
                                "status": "rejected",
                                "code": hard_blockers[0]["code"],
                                "message": " ".join(item["message"] for item in hard_blockers),
                                "blockers": hard_blockers,
                            }
                        )
                        continue
                    print_build = needs_print_build(order)
                    if not print_build:  # pragma: no cover — print_blockers дал бы no_final_pdf
                        add_result({
                            "order_id": order_id, "status": "rejected", "code": "no_final_pdf",
                            "message": "Готового итогового PDF нет: диагностический PDF в печать не отправляется.",
                        })
                        continue
                builds_pdf = forced_build or print_build
                build_key = FORCED_PRINT_BUILD if forced_build else PRINT_BUILD
                if action == "print" and order.get("pdf_path"):
                    approval = [
                        item
                        for item in print_blockers(order, fix_state)
                        if item["kind"] == "approval"
                    ]
                    if approval:
                        add_result(
                            {
                                "order_id": order_id,
                                "status": "rejected",
                                "code": approval[0]["code"],
                                "message": " ".join(item["message"] for item in approval),
                                "blockers": approval,
                            }
                        )
                        continue
                stored = self._stored_order_result(session, run["id"], order_id, customer_id)
                if stored is None:
                    add_result({"order_id": order_id, "status": "not_found"})
                    continue
                prebuilt_build = parallel_builds.pop((str(run.get("id") or ""), aggregate_id), None)
                prebuilt_recheck = prebuilt_build is not None and prebuilt_build[1] == PDF_RECHECK
                if prebuilt_build is not None and (
                    prebuilt_build[0] != stored.id
                    or (builds_pdf if prebuilt_recheck else (prebuilt_build[1] != build_key or not builds_pdf))
                ):
                    # Условия разошлись с предварительной оценкой: заказ уже занят этим
                    # запросом, сборка (если была) зарегистрировала ревизию, печати нет.
                    prebuilt_build[2].exception()
                    self._release_action(prebuilt_build[0])
                    prebuilt_build = None
                    add_result({
                        "order_id": order_id, "status": "error", "code": "preparation_failed",
                        "message": "Состояние заказа изменилось во время сборки: повторите «В печать».",
                    })
                    continue
                active_action = (
                    None if prebuilt_build is not None else self._claim_action(stored.id, action)
                )
                if active_action is not None:
                    add_result(
                        self._busy_result(order_id, action, active_action)
                    )
                    continue
                try:
                    pending_action = session.scalar(
                        select(OrderAction)
                        .where(
                            OrderAction.order_result_id == stored.id,
                            OrderAction.status == "pending",
                        )
                        .order_by(desc(OrderAction.created_at), desc(OrderAction.id))
                    )
                    if pending_action is not None:
                        add_result(
                            self._busy_result(
                                order_id, action, pending_action.action
                            )
                        )
                        continue
                    expected_status = self._terminal_status_for_action(action)
                    if stored.status == "prepared" and order.get("status") == expected_status:
                        add_result(
                            {
                                "order_id": order_id,
                                "status": "prepared",
                                "idempotent": True,
                            }
                        )
                        continue
                    existing_action = session.scalar(
                        select(OrderAction)
                        .where(
                            OrderAction.order_result_id == stored.id,
                            OrderAction.action == action,
                            OrderAction.status == "prepared",
                        )
                        .order_by(desc(OrderAction.created_at), desc(OrderAction.id))
                    )
                    if (
                        existing_action is not None
                        and order.get("status") == expected_status
                    ):
                        add_result(
                            {
                                "order_id": order_id,
                                "status": "prepared",
                                "idempotent": True,
                            }
                        )
                        continue
                    try:
                        validate_operator_transition(
                            str(order.get("status", "")),
                            expected_status,
                            confirm_failed_processing=command.confirm_failed_processing,
                        )
                    except ValueError as exc:
                        add_result(
                            {
                                "order_id": order_id,
                                "status": "rejected",
                                "message": str(exc),
                            }
                        )
                        continue
                    previous_order = deepcopy(order)
                    return_preview_name = None
                    if (
                        action == "reject"
                        and self.rework_sender is not None
                        and order_id not in kit_local
                    ):
                        try:
                            if has_broken_files(previous_order):
                                # Битый файл (заказ 26328948): превью нет и не построить —
                                # в Sborka уходит только комментарий, если оператор не
                                # приложил своё превью.
                                custom = custom_return_preview_path(
                                    order_id, input_path=Path(run["options"]["input_path"])
                                )
                                return_preview_name = custom.name if custom is not None else ""
                            else:
                                return_preview_name = prepare_return_preview_name(
                                    order_id,
                                    input_path=Path(run["options"]["input_path"]),
                                    preview_paths=previous_order.get("preview_paths"),
                                    files=previous_order.get("files"),
                                )
                        except Exception as exc:
                            add_result(
                                {
                                    "order_id": order_id,
                                    "status": "error",
                                    "message": str(exc),
                                }
                            )
                            continue
                    action_record = OrderAction(
                        order_result_id=stored.id,
                        action=action,
                        comment=(
                            None
                            if order_id in batch_order_ids
                            else (command.comment or "").strip() or None
                        ),
                        status="pending",
                    )
                    session.add(action_record)
                    try:
                        session.commit()
                    except IntegrityError:
                        session.rollback()
                        pending_action = session.scalar(
                            select(OrderAction)
                            .where(
                                OrderAction.order_result_id == stored.id,
                                OrderAction.status == "pending",
                            )
                            .order_by(
                                desc(OrderAction.created_at), desc(OrderAction.id)
                            )
                        )
                        active = (
                            pending_action.action
                            if pending_action is not None
                            else "unknown"
                        )
                        add_result(self._busy_result(order_id, action, active))
                        continue
                    forced_build_info: dict[str, Any] | None = None
                    change_codes = None
                    forced_source_order = deepcopy(order) if builds_pdf else None
                    try:
                        transition_order = order
                        reviewed_pitstop = None
                        reviewed_revision = None
                        reviewed_sha256 = None
                        if builds_pdf:
                            # Итоговый PDF собирается и проверяется PitStop прямо сейчас;
                            # без завершённого PitStop ревизия не сохраняется и печати нет.
                            order, reviewed_pitstop, reviewed_revision, reviewed_sha256, forced_build_info = (
                                prebuilt_build[2].result()
                                if prebuilt_build is not None
                                else self._forced_print_build(run, order, created_by_action=build_key)
                            )
                            previous_order = deepcopy(order)
                            transition_order = order
                            if print_build and order.get("status") not in {"passed", "warning"}:
                                # Собранный PDF жёлтого заказа вышел красным: без подтверждения
                                # оператора не печатаем (ревизия сохранена, заказ теперь красный).
                                raise PrintBuildNeedsConfirmation(
                                    "Итоговый PDF собран, но содержит ошибки (статус «ошибка»"
                                    + (
                                        ", overprint"
                                        if has_blocking_overprint(order.get("prepress"))
                                        else ""
                                    )
                                    + "): заказ не отправлен в печать. Проверьте новую ревизию и "
                                    "отправьте её в печать с подтверждением под вашу ответственность."
                                )
                        elif action == "print":
                            input_root = Path(run["options"]["input_path"]).resolve()
                            current_pdf = Path(str(order.get("pdf_path") or ""))
                            if prebuilt_recheck or (
                                current_pdf.is_file()
                                and order.get("current_pdf_sha256")
                                and _cached_sha256(current_pdf, sha_cache) != order["current_pdf_sha256"]
                            ):
                                order, reviewed_pitstop, reviewed_revision, reviewed_sha256 = (
                                    prebuilt_build[2].result()  # перепроверка шла параллельно
                                    if prebuilt_recheck
                                    else self.recheck_pdf_revision(run, order, current_pdf)
                                )
                                previous_order = deepcopy(order)
                                transition_order = order
                                if order["status"] not in {"passed", "warning"}:
                                    raise FileLifecycleError("PDF изменился и не прошёл повторную проверку.")
                            accepted_callas_fix = False
                            accepted_bleed_only = False
                            # Готовый производственный PDF уже собран из сведённого TIFF и
                            # проверен PitStop: повторная сборка из слоёв при печати не нужна
                            # (решение оператора, заказ 26261792: +15 с на то же изображение).
                            reviewed_pdf = (
                                None
                                if _has_production_pdf(order)
                                else build_reviewed_layered_print_pdf(
                                    order,
                                    input_root,
                                    pdf_merger=self.pdf_merger,
                                    pdf_page_extractor=self.pdf_page_extractor,
                                )
                            )
                            if (
                                reviewed_pdf is None
                                and self.accepted_pdf_provider is not None
                                and order.get("pdf_path")
                            ):
                                # Принятое оператором исправление Callas идёт в печать
                                # тем же путём, что и PDF из просмотренных TIFF:
                                # проверка PDF, PitStop, новая ревизия.
                                accepted_bleed_only = _fix_is_bleed_only(
                                    read_callas_fix_state_for_run(order["pdf_path"], run["id"])
                                )
                                reviewed_pdf = self.accepted_pdf_provider(
                                    Path(str(order["pdf_path"])), run_id=run["id"]
                                )
                                accepted_callas_fix = reviewed_pdf is not None
                            if reviewed_pdf is not None:
                                applied_codes = (
                                    callas_state_codes(fix_state) if accepted_callas_fix
                                    else {ChangeCode.USE_TIFF_COMPOSITE}
                                )
                                order, reviewed_pitstop, reviewed_revision, reviewed_sha256 = self.recheck_pdf_revision(
                                    run, order, reviewed_pdf,
                                    callas_fix=accepted_callas_fix,
                                    bleed_only=accepted_callas_fix and accepted_bleed_only,
                                    applied_change_codes=applied_codes,
                                )
                                previous_order = deepcopy(order)
                                if order["status"] not in {"passed", "warning"}:
                                    raise FileLifecycleError(
                                        "Исправленный PDF содержит ошибки и не отправлен в печать."
                                    )
                                transition_order = order

                        review_options: dict[str, Any] = {}
                        if action == "print":
                            change_codes = printed_change_codes(transition_order)
                            published_sha = ((fix_state or {}).get("published") or {}).get("sha256")
                            published_matches = bool(published_sha) and published_sha == transition_order.get("current_pdf_sha256")
                            if published_matches:
                                change_codes = sorted(set(change_codes) | callas_state_codes(fix_state))
                            if self.review_upload_enabled:
                                # Older revisions have no manual flag. A published, accepted
                                # fix is also evidence when its digest matches the print PDF.
                                manual = has_manual_fix(transition_order) or (
                                    published_matches and (fix_state or {}).get("status") == "accepted"
                                )

                                def reserve_review_pdf(target: Path) -> None:
                                    self._reserve_review_pdf(
                                        session, action_record, target, transition_order,
                                        change_codes if manual else [],
                                    )

                                review_options["before_pdf_move"] = reserve_review_pdf
                        elif self.review_upload_enabled and transition_order.get("pdf_path"):
                            self._check_review_hold(session, Path(transition_order["pdf_path"]).resolve())

                        lifecycle = self.lifecycle_factory(
                            Path(run["options"]["input_path"])
                        )
                        transition = self._invoke_lifecycle(
                            lifecycle.accept_for_print
                            if action == "print"
                            else lifecycle.return_for_rework,
                            transition_order,
                            command.conflict_strategy,
                            **review_options,
                            **(
                                {"allow_failed": True}
                                if forced_print and transition_order.get("status") == "error"
                                else {}
                            ),
                        )
                    except ReviewedLayeredPdfError as exc:
                        item = {
                            "order_id": order_id,
                            "status": "review_required"
                            if exc.generated_file_ids
                            else "error",
                            "code": "layered_review_required"
                            if exc.generated_file_ids
                            else "layered_print_failed",
                            "message": str(exc),
                            **(
                                {"generated_layered_file_ids": exc.generated_file_ids}
                                if exc.generated_file_ids
                                else {}
                            ),
                        }
                        self._store_action_failure(
                            session, action_record, item, run_id=run["id"], action=action
                        )
                        add_result(item)
                        continue
                    except FileLifecycleError as exc:
                        failure_response: dict[str, Any] = {}
                        if reviewed_pitstop is not None:
                            failure_response["pitstop"] = reviewed_pitstop
                        if builds_pdf:
                            failure_response[build_key] = {
                                **(forced_build_info or {}),
                                "status": (
                                    "needs_confirmation"
                                    if isinstance(exc, PrintBuildNeedsConfirmation)
                                    else "failed"
                                ),
                                "message": str(exc),
                            }
                        conflict = None
                        if isinstance(exc, FileConflictError):
                            conflict = {
                                "source_path": str(exc.source),
                                "destination_path": str(exc.destination),
                                "suggested_name": self._suggested_conflict_name(
                                    exc.destination
                                ),
                            }
                        missing = (
                            [item for item in print_blockers(order) if item["code"] == "pdf_missing"]
                            if action == "print" and conflict is None
                            else []
                        )
                        item = (
                            {
                                "order_id": order_id,
                                "status": "conflict"
                                if conflict is not None
                                else "rejected"
                                if isinstance(exc, PrintBuildNeedsConfirmation)
                                else "error",
                                "message": missing[0]["message"] if missing else str(exc),
                                **({"code": "pdf_missing", "blockers": missing} if missing else {}),
                                **(
                                    {"code": "forced_print_build_failed"}
                                    if forced_build and not missing and conflict is None
                                    else {}
                                ),
                                **(
                                    (
                                        {
                                            "code": "forced_print_confirmation",
                                            "blockers": print_blockers(order),
                                            PRINT_BUILD: forced_build_info,
                                        }
                                        if isinstance(exc, PrintBuildNeedsConfirmation)
                                        else {"code": "print_build_failed"}
                                    )
                                    if print_build and not missing and conflict is None
                                    else {}
                                ),
                                **({"conflict": conflict} if conflict else {}),
                                **(
                                    {"pitstop": reviewed_pitstop}
                                    if reviewed_pitstop is not None
                                    else {}
                                ),
                            }
                        )
                        if conflict is not None:
                            item.setdefault("code", "file_conflict")
                        self._store_action_failure(
                            session,
                            action_record,
                            item,
                            run_id=run["id"],
                            action=action,
                            extra=failure_response,
                        )
                        add_result(item)
                        continue
                    except Exception as exc:
                        logger.exception(
                            "order.transition_preparation_failed run_id=%s order_id=%s",
                            run["id"],
                            order_id,
                        )
                        item = {
                            "order_id": order_id,
                            "status": "error",
                            "code": "preparation_failed",
                            "message": str(exc) or type(exc).__name__,
                        }
                        self._store_action_failure(
                            session, action_record, item, run_id=run["id"], action=action
                        )
                        add_result(item)
                        continue
                    # PDF проверен в Print сразу после переноса: дальше по цепочке его
                    # забирают через минуты, проверка в конце длинного запроса соврала бы.
                    print_verified = action == "print" and pdf_in_print(transition.pdf_path)
                    try:
                        upload_paths: list[Path] = []
                        self.coordinator.apply_file_transition(
                            run["id"],
                            aggregate_id,
                            status=expected_status,
                            source_paths=transition.source_paths,
                            pdf_path=transition.pdf_path,
                            preview_paths=transition.preview_paths,
                            pitstop=reviewed_pitstop,
                            current_pdf_revision=reviewed_revision,
                            current_pdf_sha256=reviewed_sha256,
                            confirm_failed_processing=command.confirm_failed_processing,
                            print_change_codes=change_codes,
                        )
                        prepress_result = None
                        if batch_prepress_result is not None and order_id in batch_order_ids:
                            prepress_result = batch_prepress_result
                        elif action == "print" and self.prepress_sender is not None:
                            if print_kit is None:
                                prepress_result = self.prepress_sender(order_id, command.comment)
                            elif print_kit.confirmed:
                                prepress_result = {
                                    "kit_main_id": print_kit.main_id,
                                    "printed_with_kit": True,
                                }
                            else:
                                response = self.prepress_sender(print_kit.main_id, command.comment)
                                print_kit.confirmed = True
                                prepress_result = {
                                    **response,
                                    "kit_main_id": print_kit.main_id,
                                    "sent_as_kit_main": True,
                                }
                        elif action == "reject" and order_id in kit_local:
                            # Sborka уже вернула этот заказ вместе с главным заказом комплекта.
                            prepress_result = {
                                "kit_main_id": kit_local[order_id],
                                "returned_with_kit": True,
                                "message": (
                                    f"Возвращён в составе комплекта {kit_local[order_id]}; "
                                    "запрос в Sborka не отправлялся."
                                ),
                            }
                        elif action == "reject" and self.rework_sender is not None:
                            input_path = Path(run["options"]["input_path"])
                            with selected_custom_return_preview(
                                order_id, input_path=input_path
                            ) as custom_preview:
                                if custom_preview is not None:
                                    return_preview_name = custom_preview.name
                                if self.preview_uploader is not None:
                                    upload_paths = (
                                        [custom_preview] if custom_preview is not None
                                        else [] if has_broken_files(previous_order)
                                        else self._return_preview_upload_paths(
                                            input_path, transition, return_preview_name or ""
                                        )
                                    )
                                    if upload_paths:
                                        self.preview_uploader(upload_paths)
                            prepress_result = self.rework_sender(
                                kit_send_as.get(order_id, order_id),
                                (command.comment or "").strip(),
                                return_preview_name or "",
                                command.design,
                                command.design_cost,
                            )
                        if order_id in kit_send_as and isinstance(prepress_result, dict):
                            prepress_result = {
                                **prepress_result,
                                "kit_main_id": kit_send_as[order_id],
                                "sent_as_kit_main": True,
                            }
                        action_record.status = "prepared"
                        stored_response = prepress_result
                        if forced_build_info is not None:
                            # Решение оператора видно в «Истории заказов» и журнале заказа.
                            base = (
                                prepress_result if isinstance(prepress_result, dict)
                                else {"prepress": prepress_result} if prepress_result is not None
                                else {}
                            )
                            stored_response = {**base, build_key: forced_build_info}
                        note = dict(print_notes.get(order_id) or {})
                        if note:
                            base = (
                                stored_response if isinstance(stored_response, dict)
                                else {"prepress": stored_response} if stored_response is not None
                                else {}
                            )
                            stored_response = {**base, **note}
                        if stored_response is not None:
                            action_record.cms_response_json = json.dumps(
                                stored_response, ensure_ascii=False
                            )
                        session.commit()
                        if print_build and forced_build_info is not None and forced_source_order is not None:
                            self._record_print_build(
                                run["id"], forced_source_order, aggregate_id, forced_build_info
                            )
                        elif forced_build_info is not None and forced_source_order is not None:
                            self._record_forced_print(
                                run["id"], forced_source_order, aggregate_id, build=forced_build_info
                            )
                        elif forced_print and previous_order.get("status") == "error":
                            self._record_forced_print(run["id"], previous_order, aggregate_id)
                        add_result(
                            {
                                "order_id": order_id,
                                "status": "prepared",
                                **(
                                    {
                                        "print_pdf": transition.pdf_path,
                                        "print_verified": print_verified,
                                    }
                                    if action == "print"
                                    else {}
                                ),
                                **note,
                                **({"prepress": prepress_result} if prepress_result else {}),
                                **(
                                    {build_key: forced_build_info}
                                    if forced_build_info is not None
                                    else {}
                                ),
                            }
                        )
                    except Exception as exc:
                        session.rollback()
                        try:
                            lifecycle.rollback(transition)
                            self.coordinator.restore_order_snapshot(
                                run["id"], aggregate_id, previous_order
                            )
                        except Exception:
                            logger.exception(
                                "order.transition_compensation_failed run_id=%s "
                                "order_id=%s",
                                run["id"],
                                order_id,
                            )
                        logger.exception(
                            "order.transition_persistence_failed run_id=%s order_id=%s",
                            run["id"],
                            order_id,
                        )
                        item = {
                            "order_id": order_id,
                            "status": "error",
                            "code": "transition_failed",
                            "message": str(exc) or type(exc).__name__,
                        }
                        action_record = session.get(OrderAction, action_record.id)
                        if action_record is not None:
                            self._store_action_failure(
                                session, action_record, item, run_id=run["id"], action=action
                            )
                        add_result(item)
                finally:
                    if prebuilt_build is not None:
                        prebuilt_build[2].exception()  # заказ занят, пока идёт его сборка
                    self._release_action(stored.id)
        return {"items": [item for _position, item in sorted(results, key=lambda pair: pair[0])]}

    def _sborka_status_refusals(
        self,
        action: str,
        resolved_orders: list[tuple[str, dict[str, Any], dict[str, Any]]],
        *,
        kit_print: Mapping[str, _KitPrintStatus],
        kit_local: Mapping[str, str],
        kit_send_as: Mapping[str, str],
    ) -> dict[str, dict[str, Any]]:
        """``{order_ref: отказ}`` — заказы, чей статус в Sborka не допускает запроса.

        Проверяются только заказы, по которым этот запрос пойдёт в Sborka: не уже
        проведённые у нас (идемпотентный повтор), не подзаказы комплекта, который
        проводит главный заказ, и не возвращаемые локально вместе с комплектом.
        """
        guard = self.sborka_status_guard
        if guard is None:
            return {}
        expected = self._terminal_status_for_action(action)
        checks: list[StatusCheck] = []
        for order_ref, _run, order in resolved_orders:
            order_id = str(order.get("order_id") or order.get("id") or order_ref)
            if order.get("status") == expected:
                continue
            lookup = set(candidate_main_ids(order))
            stored_kit = order.get("kit")
            if isinstance(stored_kit, Mapping) and stored_kit.get("main_id"):
                lookup.add(str(stored_kit["main_id"]))
            if action == "print":
                print_kit = kit_print.get(order_ref)
                if print_kit is not None:
                    if print_kit.confirmed or order_ref != print_kit.sender_ref:
                        continue
                    lookup.add(print_kit.main_id)
            else:
                if order_id in kit_local:
                    continue
                if order_id in kit_send_as:
                    lookup.add(str(kit_send_as[order_id]))
            lookup.discard(order_id)
            checks.append(StatusCheck(order_ref, order_id, tuple(sorted(lookup))))
        return guard.refusals(action, checks)

    def _record_forced_print(
        self,
        run_id: str,
        order: dict[str, Any],
        aggregate_id: str,
        *,
        build: dict[str, Any] | None = None,
    ) -> None:
        """Журнал и лог: красный заказ отправлен в печать по решению оператора.

        ``build`` — итоговый PDF собран при печати (``forced_print_build``): ``order`` —
        заказ до сборки (его ошибки), ревизия и хэш — собранного PDF.
        """
        revision = build.get("pdf_revision") if build else order.get("current_pdf_revision")
        sha256 = build.get("pdf_sha256") if build else order.get("current_pdf_sha256")
        logger.warning(
            "order.forced_print run_id=%s order_id=%s revision=%s sha256=%s build=%s",
            run_id,
            order.get("order_id"),
            revision,
            sha256,
            bool(build),
        )
        repository = getattr(self.coordinator, "repository", None)
        if repository is None:
            return
        errors = list(order.get("errors") or [])
        if build:
            errors = [*errors, *(build.get("low_dpi_errors") or [])]
        data: dict[str, Any] = {
            "aggregate_id": aggregate_id,
            "order_id": order.get("order_id"),
            "customer_id": order.get("customer_id"),
            "status": "error",
            "forced": True,
            "errors": errors[:20],
            "pdf_revision": revision,
            "pdf_sha256": sha256,
        }
        if build:
            data["build"] = True
            data["created_by_action"] = FORCED_PRINT_BUILD
            data[FORCED_PRINT_BUILD] = {
                key: value for key, value in build.items() if key != "low_dpi_errors"
            }
        try:
            repository.append_event(run_id, "order.forced_print", data)
        except Exception:
            logger.exception(
                "order.forced_print_record_failed run_id=%s order_id=%s",
                run_id,
                order.get("order_id"),
            )

    def _record_print_build(
        self, run_id: str, order: dict[str, Any], aggregate_id: str, build: dict[str, Any]
    ) -> None:
        """Журнал и лог: жёлтый заказ с диагностическим PDF напечатан собранным при печати
        итоговым PDF (``print_build``). ``order`` — заказ до сборки."""
        logger.info(
            "order.print_build run_id=%s order_id=%s revision=%s sha256=%s",
            run_id, order.get("order_id"), build.get("pdf_revision"), build.get("pdf_sha256"),
        )
        repository = getattr(self.coordinator, "repository", None)
        if repository is None:
            return
        errors = [*list(order.get("errors") or []), *(build.get("low_dpi_errors") or [])]
        data: dict[str, Any] = {
            "aggregate_id": aggregate_id,
            "order_id": order.get("order_id"),
            "customer_id": order.get("customer_id"),
            "status": order.get("status"),
            "errors": errors[:20],
            "pdf_revision": build.get("pdf_revision"),
            "pdf_sha256": build.get("pdf_sha256"),
            "created_by_action": PRINT_BUILD,
            PRINT_BUILD: {key: value for key, value in build.items() if key != "low_dpi_errors"},
        }
        try:
            repository.append_event(run_id, "order.print_build", data)
        except Exception:
            logger.exception(
                "order.print_build_record_failed run_id=%s order_id=%s", run_id, order.get("order_id")
            )

    @staticmethod
    def _batch_print_eligible(
        order: dict[str, Any], command: OrderActionCommand, *, run_id: str | None = None
    ) -> bool:
        """Mirror the per-order checks that must pass before an external send."""
        status = str(order.get("status") or "")
        if status in {"accepted_for_print", "returned_for_rework"}:
            return False
        fix_state = (
            read_callas_fix_state_for_run(order["pdf_path"], run_id) if order.get("pdf_path") else None
        )
        if status in {"passed", "warning"} and order.get("pdf_kind") == "diagnostic":
            # Итоговый PDF собирается при печати (или печать заблокирована): в Sborka —
            # отдельно, только после успешной сборки.
            return False
        if _needs_layered_print_build(order):
            # PDF соберётся при печати из слоёв TIFF и может не собраться: в Sborka —
            # отдельно, после сборки. Остальные заказы запроса пакет не теряют
            # (раньше один такой TIFF отключал пакет для всех: 200 запросов по одному).
            return False
        blockers = print_blockers(order, fix_state) if status == "error" else []
        if not (
            (status in {"passed", "warning"} and pitstop_ready(order))
            or (
                command.confirm_failed_processing
                and status == "error"
                and print_mode(blockers) == "forced"
                # Сборка при печати может не пройти (PitStop): такой заказ уходит в
                # Sborka отдельно, только после успешной сборки.
                and not is_forced_build(blockers)
            )
        ):
            return False
        try:
            validate_operator_transition(
                status,
                OrderWorkflowService._terminal_status_for_action("print"),
                confirm_failed_processing=command.confirm_failed_processing,
            )
        except ValueError:
            return False
        return True

    @staticmethod
    def _suggested_conflict_name(destination: Path) -> str:
        stem = destination.stem
        suffix = destination.suffix
        if suffix:
            return f"{stem} (новый){suffix}"
        return f"{stem} (новый)"


#: Ключ параллельной перепроверки изменившегося PDF в ``_start_print_builds``.
PDF_RECHECK = "pdf_recheck"


def _cached_sha256(path: Path, cache: dict[tuple[str, int, int], str]) -> str:
    """SHA-256 файла; повторно в том же запросе не читается, пока не изменились размер и mtime."""
    info = path.stat()
    key = (str(path), info.st_size, info.st_mtime_ns)
    digest = cache.get(key)
    if digest is None:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        cache[key] = digest
    return digest


def _has_production_pdf(order: dict[str, Any]) -> bool:
    """У заказа есть готовый итоговый PDF (не диагностический «как есть»)."""
    pdf_path = order.get("pdf_path")
    return bool(
        pdf_path
        and order.get("pdf_kind") != "diagnostic"
        and Path(str(pdf_path)).is_file()
    )


def _needs_layered_print_build(order: dict[str, Any]) -> bool:
    """«В печать» соберёт PDF из слоёв TIFF: у заказа TIFF со слоями и нет готового
    итогового PDF (с ним сборка из слоёв не нужна, см. ``build_reviewed_layered_print_pdf``)."""
    if _has_production_pdf(order):
        return False
    return any(
        file.get("has_unflattened_layers")
        and str(file.get("path") or "").lower().endswith((".tif", ".tiff"))
        for file in order.get("files") or []
    )


def _fix_is_bleed_only(state: dict[str, Any] | None) -> bool:
    """Исправление Callas только дорисовало вылеты (``summary["bleed_only"]``)."""
    summary = (state or {}).get("summary")
    return isinstance(summary, dict) and summary.get("bleed_only") is True
