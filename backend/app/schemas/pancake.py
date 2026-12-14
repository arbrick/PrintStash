"""PancakeSlicer integration settings, status and handoff schemas."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import PancakeImportMode


class PancakeStatus(BaseModel):
    configured: bool
    printer: str | None = None
    process: str | None = None
    import_mode: PancakeImportMode
    reachable: bool | None = None
    checked_at: datetime | None = None
    error: str | None = None


class PancakeConfig(PancakeStatus):
    url: str | None = None
    has_token: bool


class PancakeConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str | None = Field(default=None, max_length=2048)
    token: str | None = Field(default=None, max_length=512)
    printer: str | None = Field(default=None, max_length=255)
    process: str | None = Field(default=None, max_length=255)
    import_mode: PancakeImportMode | None = None


class OpenInPancakeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    printer: str | None = Field(default=None, max_length=255)
    process: str | None = Field(default=None, max_length=255)
    import_mode: PancakeImportMode | None = None
    new_project: bool = False


class OpenInPancakeResponse(BaseModel):
    open_url: str
    handoff_id: str
    expires: str | None = None
