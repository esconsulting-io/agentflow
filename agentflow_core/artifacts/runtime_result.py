from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class RuntimeResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    language: Literal["javascript", "typescript"]
    status: Literal["success"]
    execution_time: float = Field(ge=0)
    result: JsonValue
