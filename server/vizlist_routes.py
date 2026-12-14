from typing import Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from server.errors import APIError
from services.vizlist.coordinator import VizList


class Source(BaseModel):
    name: str = Field(min_length=1)
    path: str
    destination: str
    type: Literal["ready", "pair"]
    enabled: bool = True
    group: str = ""


class Configuration(BaseModel):
    interval: int = Field(ge=5, le=3600)
    archive: str
    sources: list[Source]


class Selection(BaseModel):
    ids: list[str]
    force: list[str] = []
    replace: list[str] = []


def create_vizlist_router(service: VizList, protected) -> APIRouter:
    router = APIRouter(prefix="/api/vizlist", dependencies=[Depends(protected)])

    @router.get("/state")
    def state():
        return service.state()

    @router.post("/refresh")
    def refresh():
        service.refresh()
        return {"ok": True}

    @router.put("/settings")
    def save(config: Configuration):
        try:
            service.configure(config.model_dump())
        except (ValueError, OSError) as exc:
            raise APIError(422, "invalid_folder", str(exc)) from exc
        return {"ok": True}

    @router.get("/preview/{key}/{page}")
    def preview(key: str, page: int, plain: bool = Query(False), thumb: bool = Query(False)):
        item = service.items.get(key)
        if not item or not 1 <= page <= len(item.get("pages", [])):
            raise APIError(404, "preview_missing", "Превью недоступно.")
        suffix = "-plain" if plain else "-thumb" if thumb else ""
        path = service.work / key / f"{page}{suffix}.jpg"
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, no-cache"})

    @router.post("/print")
    def publish(batch: Selection, session=Depends(protected)):
        return {"results": service.send_many(batch.ids, session.id[:12], batch.force, batch.replace)}

    return router
