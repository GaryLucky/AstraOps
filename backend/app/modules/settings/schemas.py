"""Request and response schemas for Skills management endpoints."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from backend.app.agent.engines.skills import SkillListing, SkillRecord, SkillSource


class SkillRoots(BaseModel):
    builtin: str | None
    workspace: str | None
    global_dir: str | None

    def to_public(self) -> dict[str, str | None]:
        return {
            "builtin": self.builtin,
            "workspace": self.workspace,
            "global": self.global_dir,
        }


class SkillListingItem(BaseModel):
    name: str
    description: str
    source: SkillSource
    path: str
    editable: bool
    enabled: bool
    effective: bool
    shadowed_by: SkillSource | None = None

    @classmethod
    def from_listing(cls, item: SkillListing) -> SkillListingItem:
        return cls(
            name=item.name,
            description=item.description,
            source=item.source,
            path=str(item.path),
            editable=item.editable,
            enabled=item.enabled,
            effective=item.effective,
            shadowed_by=item.shadowed_by,
        )


class SkillDetailResponse(SkillListingItem):
    body: str

    @classmethod
    def from_record_and_listing(cls, rec: SkillRecord, listing: SkillListing) -> SkillDetailResponse:
        return cls(
            name=rec.name,
            description=rec.description,
            body=rec.body,
            source=rec.source,
            path=str(rec.path),
            editable=listing.editable,
            enabled=listing.enabled,
            effective=listing.effective,
            shadowed_by=listing.shadowed_by,
        )


class SaveSkillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    name: str
    description: str
    body: str
    overwrite: StrictBool = True


class DeleteSkillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    name: str


class SetSkillEnabledRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: SkillSource
    name: str
    enabled: StrictBool


class CopySkillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    from_source: SkillSource
    to_source: str
    overwrite: StrictBool = False


class EmptyActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DeleteMemoryRecordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str


class CronJobItem(BaseModel):
    id: str
    cron: str
    cron_readable: str
    prompt: str
    recurring: bool
    durable: bool
    thread_id: str
    thread_title: str
    last_fired_minute: str
    next_fire_at: str | None
    pending_delivery: bool
    queued_in_ingress: bool
    status: Literal["active", "pending_delivery", "paused"]


class CreateCronJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cron: str = Field(min_length=5, max_length=120)
    prompt: str = Field(min_length=1, max_length=8000)
    recurring: StrictBool = True
    thread_id: str = Field(default="default", min_length=1, max_length=80)


class CancelCronJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(min_length=1, max_length=64)
