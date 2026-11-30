"""HTTP-ручки головной карточки комплекта.

* ``GET /api/checks/{run_id}/kit-groups?active_only=true`` — сводки комплектов запуска
  (≥ 2 заказов комплекта в запуске) и ``grouped_order_ids``;
* ``GET /api/checks/{run_id}/kit-groups/{main_id}/orders?page&page_size&filter`` —
  страница активных заказов комплекта (полные DTO) и лёгкий список всех его активных
  заказов ``members``;
* ``PUT /api/checks/{run_id}/review`` — пакетно отметить заказы просмотренными или снять
  отметку (``{"order_ids": [...], "reviewed": true}``), событие ``order.review`` на
  каждый изменённый заказ.

Логика — в ``services/kit_groups.py``; состав комплектов — ``KitResolver.for_run``
(тот же кэш, что у ``GET /api/checks/{id}/kits``).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool

from server.errors import APIError
from services.coordinator import AmbiguousOrderError, RunNotFoundError
from services.kit_groups import (
    KIT_PAGE_FILTERS,
    REVIEW_MAX_IDS,
    filter_members,
    kit_members,
    load_kit_groups,
    page_slice,
    sorted_active_members,
)
from services.order_kits import KitResolver

#: (run, orders) -> публичные DTO заказов (как в ``GET /api/checks/{id}/orders``).
DecorateOrders = Callable[[dict[str, Any]], list[dict[str, Any]]]

_NO_RESOLVER = KitResolver(None)


def _coordinator(request: Request) -> Any:
    return request.app.state.coordinator


def _resolver(request: Request) -> KitResolver:
    workflow = getattr(request.app.state, "order_workflow", None)
    return getattr(workflow, "kit_resolver", None) or _NO_RESOLVER


def _run_not_found(exc: Exception) -> APIError:
    return APIError(404, "run_not_found", "Запуск проверки не найден.")


def resolve_kit_groups(
    request: Request, run_id: str, *, active_only: bool = True, live: bool = True,
) -> tuple[list[dict[str, Any]], Mapping[str, Mapping[str, Any]], dict[str, Any]]:
    """(лёгкие заказы, комплекты по номеру заказа, ``build_kit_groups``) запуска.

    Блокирующий вызов (может спросить Sborka через ``KitResolver``): из async-ручек —
    через ``run_in_threadpool``. ``live=False`` — без запросов в Sborka (сохранённые
    комплекты и кэш): для списка заказов, который во время проверки обновляется часто.
    """
    coordinator = _coordinator(request)
    try:
        return load_kit_groups(
            lambda: coordinator.order_summaries(run_id),
            run_id,
            lambda run: _resolver(request).for_run(run, live=live),
            active_only=active_only,
        )
    except RunNotFoundError as exc:
        raise _run_not_found(exc) from exc


def _session_tag(session: Any) -> str | None:
    value = str(getattr(session, "id", "") or "")
    return value[:8] or None


def create_kit_router(
    *, protected: Callable[..., Any], decorate_orders: DecorateOrders,
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/checks/{run_id}/kit-groups", dependencies=[Depends(protected)])
    async def kit_groups(
        request: Request, run_id: str, active_only: bool = Query(default=True),
    ) -> dict[str, Any]:
        _orders, _kits, groups = await run_in_threadpool(
            resolve_kit_groups, request, run_id, active_only=active_only
        )
        return groups

    @router.get(
        "/api/checks/{run_id}/kit-groups/{main_id}/orders",
        dependencies=[Depends(protected)],
    )
    async def kit_orders(
        request: Request,
        run_id: str,
        main_id: str,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
        filter: str = Query(default="all"),  # noqa: A002 (имя параметра — контракт API)
    ) -> dict[str, Any]:
        if filter not in KIT_PAGE_FILTERS:
            raise APIError(422, "invalid_kit_filter", "Фильтр заказов комплекта не распознан.")
        orders, kits, _groups = await run_in_threadpool(
            resolve_kit_groups, request, run_id, active_only=False
        )
        members = kit_members(orders, kits, main_id)
        if members is None:
            raise APIError(404, "kit_not_found", "Комплект не найден в этой проверке.")
        rows = sorted_active_members(members, kits)
        page_rows, total, total_pages = page_slice(
            filter_members(rows, filter), page=page, page_size=page_size
        )
        items: list[dict[str, Any]] = []
        if page_rows:
            wanted = [str(row["aggregate_id"]) for row in page_rows]
            try:
                result = await run_in_threadpool(
                    lambda: _coordinator(request).list_orders_page(
                        run_id, page=1, page_size=len(wanted), status="all",
                        search="", active_only=False, only_ids=wanted,
                    )
                )
            except RunNotFoundError as exc:
                raise _run_not_found(exc) from exc
            stored = result["run"]
            decorated = decorate_orders({
                "id": run_id,
                "status": stored.get("status"),
                "options": stored.get("options") or {},
                "orders": stored.get("orders") or {},
            })
            by_id = {
                str(order.get("aggregate_id") or ""): order for order in decorated
            }
            items = [by_id[value] for value in wanted if value in by_id]
        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
            "members": rows,
        }

    @router.put("/api/checks/{run_id}/review")
    async def review_orders(
        request: Request,
        run_id: str,
        body: Any = Body(default=None),
        session: Any = Depends(protected),
    ) -> dict[str, Any]:
        order_ids = body.get("order_ids") if isinstance(body, dict) else None
        reviewed = body.get("reviewed") if isinstance(body, dict) else None
        if (
            not isinstance(order_ids, list)
            or not order_ids
            or not all(isinstance(value, str) and value for value in order_ids)
            or not isinstance(reviewed, bool)
        ):
            raise APIError(
                422, "invalid_review",
                "Передайте order_ids (список заказов) и reviewed (true или false).",
            )
        if len(order_ids) > REVIEW_MAX_IDS:
            raise APIError(
                422, "invalid_review",
                f"За один раз можно отметить не больше {REVIEW_MAX_IDS} заказов.",
            )
        review = (
            {"by": _session_tag(session), "at": datetime.now(timezone.utc).isoformat()}
            if reviewed else None
        )
        coordinator = _coordinator(request)
        try:
            updated = await run_in_threadpool(
                coordinator.apply_review, run_id, order_ids, review=review
            )
        except AmbiguousOrderError as exc:
            raise APIError(
                409, "ambiguous_order", "Номер заказа неоднозначен; используйте aggregate_id."
            ) from exc
        except RunNotFoundError as exc:
            if not coordinator.run_exists(run_id):
                raise _run_not_found(exc) from exc
            raise APIError(404, "order_not_found", "Заказ не найден.") from exc
        return {"updated": updated}

    return router
