"""HTTP-ручки проводника (``services/file_explorer.py``).

``GET /api/files-explorer?path=`` — содержимое папки внутри входной папки,
``POST /api/files-explorer/delete`` — перенос входящих файлов в ``Deleted/``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Sequence

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from server.errors import APIError
from services.file_explorer import ExplorerError, delete_files, list_folder

BUSY_MESSAGE = "Идёт проверка: дождитесь её окончания и повторите удаление."
UNAVAILABLE_MESSAGE = "Входная папка недоступна."


class DeleteFilesRequest(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=500)


def create_file_explorer_router(
    *,
    protected: Callable[..., Any],
    strict_dirs: Sequence[str],
    is_busy: Callable[[], bool],
) -> APIRouter:
    router = APIRouter()

    def root_of(request: Request) -> Path:
        return Path(request.app.state.default_input_dir).resolve()

    @router.get("/api/files-explorer", dependencies=[Depends(protected)])
    def explore(request: Request, path: str = "") -> dict[str, Any]:
        try:
            return list_folder(root_of(request), path, strict_dirs)
        except ExplorerError as exc:
            raise APIError(404, "explorer_path_invalid", str(exc)) from exc
        except OSError as exc:
            raise APIError(503, "explorer_unavailable", UNAVAILABLE_MESSAGE) from exc

    @router.post("/api/files-explorer/delete", dependencies=[Depends(protected)])
    def delete(request: Request, body: DeleteFilesRequest) -> dict[str, Any]:
        if is_busy():
            raise APIError(409, "explorer_busy", BUSY_MESSAGE)
        return delete_files(root_of(request), body.paths, strict_dirs)

    return router
