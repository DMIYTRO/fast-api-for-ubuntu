"""HTTP-ручка архива исходных файлов клиента.

``GET /api/checks/{run_id}/orders/{order_id}/sources.zip`` — ZIP всех исходных файлов
заказа; для заказа комплекта — всего комплекта, архив называется номером главного заказа
(логика — ``services/source_archive.py``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from server.errors import APIError
from services.order_kits import KitResolver, run_orders
from services.source_archive import iter_zip, plan_source_archive

#: (request, run_id, order_id) -> (run, order, входная папка запуска)
ResolveOrder = Callable[[Request, str, str], tuple[dict[str, Any], dict[str, Any], Path]]
#: (run, запись файла) -> путь файла внутри входной папки или ``None``
ResolveFile = Callable[[dict[str, Any], dict[str, Any]], "Path | None"]
#: (запись файла, путь) -> имя файла клиента
DownloadName = Callable[[dict[str, Any], Path], str]

_NO_RESOLVER = KitResolver(None)


def create_source_archive_router(
    *,
    protected: Callable[..., Any],
    resolve_order: ResolveOrder,
    resolve_file: ResolveFile,
    download_name: DownloadName,
) -> APIRouter:
    router = APIRouter()

    @router.get(
        "/api/checks/{run_id}/orders/{order_id}/sources.zip",
        dependencies=[Depends(protected)],
    )
    async def sources_archive(request: Request, run_id: str, order_id: str) -> StreamingResponse:
        run, order, _root = await run_in_threadpool(resolve_order, request, run_id, order_id)
        workflow = getattr(request.app.state, "order_workflow", None)
        resolver = getattr(workflow, "kit_resolver", None) or _NO_RESOLVER
        # Состав комплекта может спросить Sborka (кэш на запуск): не в потоке событий.
        kits = await run_in_threadpool(resolver.for_run, run)
        plan = await run_in_threadpool(
            lambda: plan_source_archive(
                run_orders(run), order, kits,
                resolve_file=lambda item: resolve_file(run, item),
                download_name=download_name,
            )
        )
        if not plan.entries:
            raise APIError(404, "file_not_found", "Исходные файлы заказа не найдены.")
        disposition = f"attachment; filename*=UTF-8''{quote(plan.name, safe='')}"
        return StreamingResponse(
            iter_zip(plan.entries),
            media_type="application/zip",
            headers={"Content-Disposition": disposition, "Cache-Control": "no-store"},
        )

    return router
