"""Versioned native metadata accepted from the OrcaSlicer hook."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)


class OrcaObjectLabel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=512)
    object_id: str = Field(min_length=1, max_length=64)
    copy_index: int = Field(ge=0, le=100_000)


class OrcaSourceContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str | None = Field(default=None, max_length=512)
    basename: str | None = Field(default=None, max_length=512)
    first_object_name: str | None = Field(default=None, max_length=512)
    object_count: int | None = Field(default=None, ge=0, le=100_000)
    instance_count: int | None = Field(default=None, ge=0, le=100_000)
    plate_name: str | None = Field(default=None, max_length=255)
    project_name: str | None = Field(default=None, max_length=255)
    object_labels: list[OrcaObjectLabel] = Field(default_factory=list, max_length=512)


class OrcaSlicerContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=64)
    version: str | None = Field(default=None, max_length=64)


class OrcaPrinterContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str | None = Field(default=None, max_length=128)
    preset: str | None = Field(default=None, max_length=255)


class OrcaFilamentContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str | None = Field(default=None, max_length=64)
    preset: str | None = Field(default=None, max_length=255)


class OrcaProcessContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preset: str | None = Field(default=None, max_length=255)


class OrcaPrintStatsContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    estimated_time_s: int | None = Field(default=None, ge=0)
    filament_weight_g: float | None = Field(default=None, ge=0)
    filament_length_mm: float | None = Field(default=None, ge=0)
    filament_cost: float | None = Field(default=None, ge=0)


class OrcaNativeContext(BaseModel):
    """One normalized source of truth for an Orca export."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    classification: Literal["single_object", "multi_object", "unknown"]
    source: OrcaSourceContext
    slicer: OrcaSlicerContext
    printer: OrcaPrinterContext
    filaments: list[OrcaFilamentContext] = Field(default_factory=list, max_length=32)
    process: OrcaProcessContext
    print_stats: OrcaPrintStatsContext
    field_sources: dict[str, str] = Field(default_factory=dict, max_length=128)

    @model_validator(mode="after")
    def validate_classification(self) -> "OrcaNativeContext":
        labelled_objects = {label.object_id for label in self.source.object_labels}
        if self.classification == "single_object":
            if not self.source.filename or self.source.object_count != 1:
                raise ValueError("single_object_requires_one_named_source")
            if len(labelled_objects) > 1:
                raise ValueError("single_object_has_multiple_object_labels")
        elif self.classification == "multi_object":
            if self.source.object_count is None or self.source.object_count < 2:
                raise ValueError("multi_object_requires_multiple_sources")
        return self


class OrcaPrinterContextV2(OrcaPrinterContext):
    extruder_count: int | None = Field(default=None, ge=1, le=16)


class OrcaFilamentContextV2(OrcaFilamentContext):
    color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    weight_g: float | None = Field(default=None, ge=0)
    length_mm: float | None = Field(default=None, ge=0)


class OrcaSubmitterContext(BaseModel):
    """Claimed by the sender, never authenticated."""

    model_config = ConfigDict(extra="forbid")

    app: str = Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")
    handoff_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    url: str | None = Field(default=None, pattern=r"^https?://[^\s]+$", max_length=2048)
    user_hint: str | None = Field(default=None, max_length=200)


OrcaRefKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
OrcaRefValue = (
    Annotated[StrictStr, StringConstraints(max_length=256)] | StrictInt | StrictBool
)


class OrcaNativeContextV2(OrcaNativeContext):
    version: Literal[2]  # pyright: ignore[reportIncompatibleVariableOverride]
    printer: OrcaPrinterContextV2
    filaments: list[OrcaFilamentContextV2] = Field(  # pyright: ignore[reportIncompatibleVariableOverride]
        default_factory=list, max_length=32
    )
    # Only model_id and file_id are interpreted; other keys are carried along.
    ref: dict[OrcaRefKey, OrcaRefValue] = Field(default_factory=dict, max_length=16)
    submitter: OrcaSubmitterContext | None = None
    requested_action: Literal["save", "print"] | None = None

    @field_validator("ref")
    @classmethod
    def validate_ref_pair(
        cls, value: dict[str, str | int | bool]
    ) -> dict[str, str | int | bool]:
        ids = [value[key] for key in ("model_id", "file_id") if key in value]
        if ids and (len(ids) != 2 or any(type(i) is not int or i < 1 for i in ids)):
            raise ValueError("orca_source_ref_invalid")
        return value


OrcaContext = Annotated[
    OrcaNativeContext | OrcaNativeContextV2, Field(discriminator="version")
]
ORCA_CONTEXT: TypeAdapter[OrcaNativeContext | OrcaNativeContextV2] = TypeAdapter(
    OrcaContext
)
