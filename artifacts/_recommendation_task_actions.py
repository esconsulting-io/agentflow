from pydantic import BaseModel, ConfigDict, Field

from framework.artifacts.action_specs import EventAction


class RecommendationTaskCreatedSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_uuid: str = Field(min_length=1)
    task_name: str | None = None
    recommendation_title: str | None = None
    recommendation_type: str | None = None
    account_id: str | None = None
    account_name: str | None = None


RECOMMENDATION_TASK_CREATED_ACTIONS = {
    "task_created": EventAction(summary_schema=RecommendationTaskCreatedSummary),
}
