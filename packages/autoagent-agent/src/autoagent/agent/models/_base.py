"""Base model for AutoAgent Agent data contracts."""

from pydantic import BaseModel, ConfigDict


class Model(BaseModel):
    """Shallow-immutable contract model with strict extra-field rejection."""

    model_config = ConfigDict(frozen=True, extra="forbid")
