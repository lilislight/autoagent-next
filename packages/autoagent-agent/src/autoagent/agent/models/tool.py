"""A Tool's observation before the framework assigns its call identity."""

from __future__ import annotations

from pydantic import Field, JsonValue

from ._base import StrictBool, StructuredContentModel
from .content import LLMContent


class ToolOutput(StructuredContentModel):
    """Explicit content, structured data, or a business error from a Tool.

    Return this for media or mixed content. Ordinary typed Python return values
    can be converted by the Tool layer. call_id is assigned from the call.
    """

    content: tuple[LLMContent, ...] = ()
    is_error: StrictBool = False
    tool_metadata: dict[str, JsonValue] = Field(default_factory=dict)


__all__ = ["ToolOutput"]
