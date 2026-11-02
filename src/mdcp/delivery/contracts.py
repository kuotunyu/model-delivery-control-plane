from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Manifest(StrictModel):
    schema_version: Literal["mdcp.delivery-manifest.v1"]
    evidence_class: Literal["synthetic_test"]
    role: Literal["stable", "candidate"]
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_schema_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    release_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class Command(StrictModel):
    key: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=1, strict=True)
    action: Literal["submit", "shadow", "canary", "promote", "rollback", "evaluate"]
    release: Manifest | None = None


class Admission(StrictModel):
    event_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1, strict=True)
    release_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    kind: Literal["stable", "candidate", "shadow", "shadow_dropped"]


class Outcome(StrictModel):
    event_id: str = Field(min_length=1, max_length=128)
    outcome: Literal[
        "success", "http_error", "timeout", "transport_error", "invalid_response", "lease_expired"
    ]
    latency_ms: float = Field(ge=0, le=3600000, allow_inf_nan=False)
