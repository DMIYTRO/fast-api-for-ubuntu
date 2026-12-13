"""HTTP-ручки «Получить заказ»: перенос файлов заказов из сетевых папок во входную папку.

``POST /api/order-fetch`` запускает задачу в фоне (202 + снимок прогресса), ``GET`` возвращает
снимок текущей или последней задачи, а без задач — ``{"state": "idle"}``.
Логика переноса — в ``services/order_fetch.py``; здесь только транспорт.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from server.errors import APIError
from server.schemas import CheckOptions
from services.fetch_source_probe import unavailable_message
from services.order_fetch import FetchAlreadyRunning

logger = logging.getLogger("image_magic.order_fetch.api")

RUNNING_MESSAGE = "Получение заказов уже идёт"
DISABLED_MESSAGE = "Получение заказов недоступно: сервис не настроен."
AUTO_DISABLED_MESSAGE = "Таймер получения заказов недоступен: он отключён в настройках."
AUTO_OPTIONS_MESSAGE = "Для включения таймера передайте параметры проверки."


class AutoFetchRequest(BaseModel):
    enabled: bool
    # Параметры проверки, которую таймер запускает после каждого получения (как «Новая проверка»).
    options: CheckOptions | None = None


class AutoFetchIntervalRequest(BaseModel):
    interval_seconds: float


def _service(request: Request) -> Any:
    service = getattr(request.app.state, "order_fetch_service", None)
    if service is None:
        raise APIError(404, "order_fetch_disabled", DISABLED_MESSAGE)
    return service


def _auto_service(request: Request) -> Any:
    service = getattr(request.app.state, "auto_fetch_service", None)
    if service is None:
        raise APIError(404, "auto_fetch_disabled", AUTO_DISABLED_MESSAGE)
    return service


def source_availability(service: Any) -> dict[str, Any]:
    """``sources`` и ``source_message`` из кэша пробы: без ожидания сетевой папки."""
    status = getattr(service, "source_status", None)
    sources = list(status()) if callable(status) else []
    down = [item for item in sources if item.get("available") is False]
    return {
        "sources": sources,
        "source_message": " ".join(unavailable_message(item) for item in down),
    }


def create_order_fetch_router(
    *,
    protected: Callable[..., Any],
    prepare_auto_options: Callable[[Request, CheckOptions], dict[str, Any]] | None = None,
) -> APIRouter:
    """``prepare_auto_options`` проверяет параметры проверки таймера (профиль, папка) и
    возвращает их словарём; без него таймер принимает параметры как есть."""
    router = APIRouter()

    @router.post("/api/order-fetch", status_code=202, dependencies=[Depends(protected)])
    def start_order_fetch(request: Request) -> dict[str, Any]:
        service = _service(request)
        try:
            snapshot = service.start()
        except FetchAlreadyRunning as exc:
            raise APIError(409, "order_fetch_running", RUNNING_MESSAGE) from exc
        except Exception as exc:  # noqa: BLE001 — оператору нужна причина, а не 500 без текста
            logger.exception("order_fetch.start_failed")
            raise APIError(
                500, "order_fetch_failed", f"Не удалось запустить получение заказов: {exc}"
            ) from exc
        logger.info("order_fetch.started job_id=%s", (snapshot or {}).get("job_id"))
        return snapshot

    @router.get("/api/order-fetch", dependencies=[Depends(protected)])
    def order_fetch_status(request: Request) -> dict[str, Any]:
        service = _service(request)
        snapshot = service.status()
        data = dict(snapshot) if snapshot is not None else {"state": "idle"}
        data.update(source_availability(service))
        return data

    @router.get("/api/order-fetch/auto", dependencies=[Depends(protected)])
    def auto_fetch_status(request: Request) -> dict[str, Any]:
        data = dict(_auto_service(request).snapshot())
        fetch = getattr(request.app.state, "order_fetch_service", None)
        if fetch is not None:
            data.update(source_availability(fetch))
        return data

    @router.put("/api/order-fetch/auto", dependencies=[Depends(protected)])
    def auto_fetch_switch(request: Request, body: AutoFetchRequest) -> dict[str, Any]:
        service = _auto_service(request)
        if not body.enabled:
            logger.info("auto_fetch.switched enabled=false")
            return service.disable()
        if body.options is None:
            raise APIError(422, "auto_fetch_options_required", AUTO_OPTIONS_MESSAGE)
        options = (
            prepare_auto_options(request, body.options)
            if prepare_auto_options is not None
            else body.options.model_dump()
        )
        logger.info("auto_fetch.switched enabled=true")
        return service.enable(options)

    @router.put("/api/order-fetch/auto/interval", dependencies=[Depends(protected)])
    def auto_fetch_interval(request: Request, body: AutoFetchIntervalRequest) -> dict[str, Any]:
        service = _auto_service(request)
        try:
            return service.set_interval(body.interval_seconds)
        except ValueError as exc:
            raise APIError(422, "auto_fetch_invalid_interval", str(exc)) from exc

    return router
