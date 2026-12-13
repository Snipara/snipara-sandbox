"""Versioned, provider-independent repository validation contract."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

SCHEMA = "snipara.sandbox.validation.v1"


class ValidationRequirements(BaseModel):
    """Capabilities already installed in an image; never installation requests."""

    model_config = ConfigDict(extra="forbid", strict=True)
    python_modules: list[str] = Field(default_factory=list, max_length=32)
    node_modules: list[str] = Field(default_factory=list, max_length=32)
    commands: list[str] = Field(default_factory=list, max_length=32)

    @field_validator("python_modules", "node_modules", "commands")
    @classmethod
    def bounded_names(cls, values: list[str], info: ValidationInfo) -> list[str]:
        patterns = {
            "python_modules": r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*",
            "node_modules": r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*",
            "commands": r"[A-Za-z0-9][A-Za-z0-9._+-]*",
        }
        if any(
            len(value) > 128 or not re.fullmatch(patterns[info.field_name], value)
            for value in values
        ):
            raise ValueError(
                "expected a bounded module or command name, without paths or arguments"
            )
        return list(dict.fromkeys(values))


class ValidationRequest(BaseModel):
    """A deterministic command in an explicit, disposable project snapshot."""

    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["snipara.sandbox.validation.v1"] = SCHEMA
    workspace: str
    argv: list[str] = Field(min_length=1, max_length=128)
    image: str = Field(min_length=1, max_length=512)
    profile: Literal["python", "node", "mixed", "rust"] = "python"
    cwd: str = "."
    timeout_seconds: int = Field(default=120, ge=1, le=900)
    cpus: float = Field(default=2.0, ge=0.01, le=8)
    memory_mb: int = Field(default=2048, ge=64, le=8192)
    pids: int = Field(default=128, ge=16, le=512)
    disk_mb: int = Field(default=2048, ge=16, le=4096)
    artifacts: list[str] = Field(default_factory=list, max_length=32)
    requirements: ValidationRequirements = Field(default_factory=ValidationRequirements)
    # Workspace-relative files or directories left out of the snapshot, on top of the fixed policy.
    exclude: list[str] = Field(default_factory=list, max_length=64)

    def identity_payload(self) -> dict[str, object]:
        """Keep pre-capability v1 request/choice hashes valid for empty requirements."""
        payload = self.model_dump()
        if not any(payload["requirements"].values()):
            payload.pop("requirements")
        if not payload["exclude"]:
            payload.pop("exclude")  # requests written before this field keep their hash
        return payload

    @field_validator("exclude")
    @classmethod
    def safe_exclude(cls, value: list[str]) -> list[str]:
        paths = [safe_relative_path(item, allow_dot=False) for item in value]
        if len(set(paths)) != len(paths):
            raise ValueError("exclude entries must be distinct")
        return sorted(paths)

    @field_validator("workspace")
    @classmethod
    def absolute_workspace(cls, value: str) -> str:
        if not Path(value).is_absolute():
            raise ValueError("workspace must be absolute")
        return value

    @field_validator("image")
    @classmethod
    def image_reference(cls, value: str) -> str:
        if value.startswith("-") or any(c.isspace() for c in value):
            raise ValueError("invalid image reference")
        return value

    @field_validator("cwd")
    @classmethod
    def safe_cwd(cls, value: str) -> str:
        return safe_relative_path(value)

    @field_validator("artifacts")
    @classmethod
    def safe_artifacts(cls, values: list[str]) -> list[str]:
        return [safe_relative_path(value, allow_dot=False) for value in values]

    @field_validator("argv")
    @classmethod
    def bounded_argv(cls, values: list[str]) -> list[str]:
        if any(not value or "\x00" in value or len(value) > 4096 for value in values):
            raise ValueError("argv contains an empty, oversized or NUL argument")
        if sum(map(len, values)) > 16384:
            raise ValueError("argv is too large")
        return values


def safe_relative_path(value: str, *, allow_dot: bool = True) -> str:
    """Reject traversal and portable path ambiguities before any filesystem I/O."""
    path = PurePosixPath(value)
    if (
        not value
        or "\\" in value
        or ":" in value
        or "\x00" in value
        or path.is_absolute()
        or ".." in path.parts
        or (not allow_dot and value == ".")
    ):
        raise ValueError("expected a safe relative path")
    return path.as_posix()
