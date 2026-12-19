"""Request/response schemas."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import Base64Bytes, BaseModel, Field, field_validator


class RunRequest(BaseModel):
    profile: str = Field(description="Name of a profile from profiles.yaml")
    prompt: str = Field(min_length=1, description="Instruction passed as the CLI prompt argument")
    input: str = Field(default="", description="Content piped to claude via stdin (e.g. a transcript)")
    model: str | None = Field(default=None, description="Override the profile model, if the profile allows it")
    json_schema: dict[str, Any] | None = Field(
        default=None, description="Optional JSON Schema; the structured result is returned in `structured`"
    )
    metadata: dict[str, Any] = Field(default_factory=dict, description="Free-form tags stored with the job")
    files: dict[str, Base64Bytes] = Field(
        default_factory=dict,
        description="Relative path -> base64 content, placed in the job's temp directory for the profile's file tools",
    )

    @field_validator("files")
    @classmethod
    def _safe_paths(cls, files: dict[str, bytes]) -> dict[str, bytes]:
        for path in files:
            # Dot names are refused too, so a caller can't plant .claude/ or .mcp.json settings.
            if "\\" in path or "\0" in path or any(not p or p.startswith(".") for p in path.split("/")):
                raise ValueError(f"unsafe file path {path!r}")
        return files


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0


JobStatus = Literal["queued", "running", "succeeded", "failed", "timeout", "rate_limited"]


class RunResponse(BaseModel):
    job_id: str
    status: JobStatus
    result: str | None = None
    structured: Any | None = None
    usage: Usage = Field(default_factory=Usage)
    cost_usd: float | None = None
    duration_ms: int | None = None
    num_turns: int | None = None
    session_id: str | None = None
    model: str | None = None
    rate_limits: list[dict[str, Any]] = Field(
        default_factory=list, description="Plan limit reports from the CLI (rate_limit_info), in order"
    )


class JobRecord(RunResponse):
    client: str
    profile: str
    error: str | None = None
    input_bytes: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None


class ErrorBody(BaseModel):
    job_id: str | None = None
    status: str
    error: str
