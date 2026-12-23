"""Request and response schemas for multi-workspace management endpoints."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class WorkspaceItem(BaseModel):
    id: str
    name: str
    path: str
    is_default: bool
    active: bool
    exists: bool
    available: bool
    loaded: bool
    busy: bool
    scheduled_jobs: int = 0
    last_used_at: float = 0.0


class WorkspaceListResponse(BaseModel):
    active_id: str
    workspaces: list[WorkspaceItem]


class BindWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=1024)
    name: str = Field(default="", max_length=80)
    create_if_missing: StrictBool = False
    activate: StrictBool = True


class ActivateWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(min_length=1, max_length=64)


class RenameWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80)


class UnbindWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(min_length=1, max_length=64)


class MkdirWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parent_path: str = Field(min_length=1, max_length=1024)
    folder_name: str = Field(min_length=1, max_length=120)
