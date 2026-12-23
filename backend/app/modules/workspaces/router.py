"""FastAPI routes for binding, switching, browsing, and unbinding local workspaces."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request

from ...core.workspaces import WorkspaceManager
from ..chat.schemas import ErrorBody
from .schemas import (
    ActivateWorkspaceRequest,
    BindWorkspaceRequest,
    MkdirWorkspaceRequest,
    RenameWorkspaceRequest,
    UnbindWorkspaceRequest,
    WorkspaceListResponse,
)

router = APIRouter(
    prefix="/api/v1/workspaces",
    tags=["Workspaces"],
    responses={code: {"model": ErrorBody} for code in (403, 404, 409, 422, 500)},
)


def _manager(request: Request) -> WorkspaceManager:
    return request.app.state.workspaces


@router.get("", response_model=WorkspaceListResponse)
async def list_workspaces(request: Request) -> dict:
    return _manager(request).list_public()


@router.post("")
async def bind_workspace(body: BindWorkspaceRequest, request: Request) -> dict:
    manager = _manager(request)
    slot = await manager.bind(
        body.path,
        body.name,
        create_if_missing=body.create_if_missing,
        activate=body.activate,
    )
    return {
        "bound_id": slot.entry.id,
        **manager.list_public(),
    }


@router.post("/activate", response_model=WorkspaceListResponse)
async def activate_workspace(body: ActivateWorkspaceRequest, request: Request) -> dict:
    manager = _manager(request)
    await manager.activate(body.workspace_id)
    return manager.list_public()


@router.post("/rename", response_model=WorkspaceListResponse)
async def rename_workspace(body: RenameWorkspaceRequest, request: Request) -> dict:
    manager = _manager(request)
    manager.rename(body.workspace_id, body.name)
    return manager.list_public()


@router.post("/unbind", response_model=WorkspaceListResponse)
async def unbind_workspace(body: UnbindWorkspaceRequest, request: Request) -> dict:
    manager = _manager(request)
    await manager.unbind(body.workspace_id)
    return manager.list_public()


@router.get("/browse")
async def browse_directories(
    request: Request,
    path: Annotated[str | None, Query(max_length=1024)] = None,
) -> dict:
    return _manager(request).browse_directories(path)


@router.post("/mkdir")
async def mkdir_in_directory(body: MkdirWorkspaceRequest, request: Request) -> dict:
    manager = _manager(request)
    created = manager.create_directory(body.parent_path, body.folder_name)
    return {
        "created": created,
        **manager.browse_directories(created),
    }
