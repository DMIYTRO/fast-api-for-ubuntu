"""HTTP-ручки раскладки линий сгиба заказа (редактор «Сгиб…»).

* ``POST /api/checks/{run_id}/orders/{order_id}/fold/preview`` — расчёт раскладки по
  телу ``{type, count, axis, lines_mm, back_mirrored}`` без сохранения → ``{fold_layout}``;
* ``PUT …/fold`` — сохранить правку, перерисовать превью заказа из баз, событие
  ``order.fold_layout`` → ``{order}``;
* ``DELETE …/fold`` — вернуть автоматическую раскладку, то же самое;
* ``GET …/fold/base?side=face|back`` — базовая картинка стороны (без разметки).

Логика — в ``services/fold_layout.py``; здесь только транспорт.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import APIRouter, Body, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from core.preview_cache import preview_media_type
from server.errors import APIError
from services.fold_layout import (
    NO_BASE_MESSAGE,
    FoldLayoutError,
    FoldLayoutService,
    OPERATOR_NAME,
    base_image_path,
)

#: (request, run_id, order_id) -> (run, order, проверенная входная папка запуска)
ResolveOrder = Callable[[Request, str, str], tuple[dict[str, Any], dict[str, Any], Path]]


def _service(request: Request) -> FoldLayoutService:
    return request.app.state.fold_layout_service


def _raise(error: FoldLayoutError) -> None:
    raise APIError(error.status_code, error.code, error.message) from error


def _session_tag(session: Any) -> str | None:
    value = str(getattr(session, "id", "") or "")
    return value[:8] or None


def create_fold_router(
    *, protected: Callable[..., Any], resolve_order: ResolveOrder,
) -> APIRouter:
    router = APIRouter()
    base = "/api/checks/{run_id}/orders/{order_id}/fold"

    @router.post(f"{base}/preview", dependencies=[Depends(protected)])
    def fold_preview(
        request: Request, run_id: str, order_id: str, body: Any = Body(default=None),
    ) -> dict[str, Any]:
        run, order, input_root = resolve_order(request, run_id, order_id)
        try:
            return _service(request).preview(run, order, input_root, body)
        except FoldLayoutError as exc:
            _raise(exc)
        raise AssertionError("unreachable")

    @router.put(base)
    async def save_fold(
        request: Request,
        run_id: str,
        order_id: str,
        body: Any = Body(default=None),
        session: Any = Depends(protected),
    ) -> dict[str, Any]:
        run, order, input_root = await run_in_threadpool(resolve_order, request, run_id, order_id)
        try:
            return await run_in_threadpool(
                _service(request).save, run, order, input_root, body,
                by=OPERATOR_NAME, session=_session_tag(session),
            )
        except FoldLayoutError as exc:
            _raise(exc)
        raise AssertionError("unreachable")

    @router.delete(base, dependencies=[Depends(protected)])
    async def reset_fold(request: Request, run_id: str, order_id: str) -> dict[str, Any]:
        run, order, input_root = await run_in_threadpool(resolve_order, request, run_id, order_id)
        try:
            return await run_in_threadpool(_service(request).reset, run, order, input_root)
        except FoldLayoutError as exc:
            _raise(exc)
        raise AssertionError("unreachable")

    @router.get(f"{base}/base", dependencies=[Depends(protected)])
    def fold_base(
        request: Request, run_id: str, order_id: str, side: Literal["face", "back"] = "face",
    ) -> FileResponse:
        _run, order, input_root = resolve_order(request, run_id, order_id)
        target = base_image_path(order, side, input_root)
        if target is None:
            raise APIError(404, "fold_base_not_found", NO_BASE_MESSAGE)
        return FileResponse(
            target,
            media_type=preview_media_type(target),
            headers={"Cache-Control": "private, no-cache, must-revalidate"},
        )

    return router
