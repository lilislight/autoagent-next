"""Skill metadata model and unified Skill resource-access protocol."""

from __future__ import annotations

import math
from typing import Protocol

from pydantic import Field, JsonValue, field_validator

from autoagent.agent.models import Model


def _check_serializable(value: JsonValue) -> None:
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Non-finite number is not JSON-compatible: {value!r}")
    elif isinstance(value, list):
        for item in value:
            _check_serializable(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            _check_serializable(item)


class SkillMetadata(Model):
    """Serializable Skill metadata parsed from SKILL.md YAML frontmatter."""

    name: str
    description: str
    license: str | None = None
    compatibility: str | None = None
    allowed_tools: str | None = None
    metadata: dict[str, str] = Field(default_factory=dict)
    extensions: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("name", "description")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must be a non-blank string")
        return value

    @field_validator("*")
    @classmethod
    def _json_serializable(cls, value: JsonValue) -> JsonValue:
        _check_serializable(value)
        return value


class Skill(Protocol):
    """Unified synchronous knowledge and resource-access contract for a Skill."""

    @property
    def metadata(self) -> SkillMetadata: ...

    @property
    def name(self) -> str: ...

    @property
    def description(self) -> str: ...

    @property
    def location(self) -> str: ...

    def read(self) -> str: ...

    def list_resources(self) -> list[str]: ...

    def read_text(self, path: str) -> str: ...

    def read_bytes(self, path: str) -> bytes: ...
