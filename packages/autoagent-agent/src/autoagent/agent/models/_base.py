"""Shared Pydantic base model for AutoAgent Agent data contracts."""

from pydantic import BaseModel, ConfigDict


class Model(BaseModel):
    """Mutable data-only base model aligned with AutoAgent Core contracts."""

    model_config = ConfigDict(extra="forbid", validate_default=True)
