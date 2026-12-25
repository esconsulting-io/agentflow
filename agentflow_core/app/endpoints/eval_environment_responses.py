"""Response models of the evaluation environment catalog."""

from datetime import datetime

from pydantic import BaseModel, Field


class EvaluationEnvironmentResponse(BaseModel):
    name: str
    mocked_tools: list[str] = Field(description="Exact tool names answered by this environment's fixture data.")
    live_tools: list[str] | None = Field(
        description="Unmocked tools allowed to execute live; null means every unmocked tool."
    )
    reference_datetime: datetime | None = Field(
        description="The fixed instant the environment's questions are asked at; null when they are asked now."
    )
    reference_timezone: str | None = Field(description="Fixed IANA business timezone; null when none is declared.")


class EvaluationEnvironmentListResponse(BaseModel):
    eval_environments: list[str]
    environments: list[EvaluationEnvironmentResponse] = Field(
        description="Every environment in eval_environments, in the same order, with its reference datetime."
    )
