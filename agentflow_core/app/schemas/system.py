from pydantic import BaseModel, Field


class RootResponse(BaseModel):
    status: str = Field(..., description="Application status.")
    message: str = Field(..., description="Human-readable service message.")
    version: str = Field(..., description="AgentFlow API version.")
    docs_url: str | None = Field(None, description="Swagger UI URL when public docs are enabled.")
    redoc_url: str | None = Field(None, description="ReDoc URL when public docs are enabled.")


class HealthResponse(BaseModel):
    status: str = Field(..., description="Liveness status. Constant 'healthy' while the process serves requests.")


class ReadinessResponse(BaseModel):
    ready: bool = Field(..., description="Whether this replica should receive traffic.")
    reason: str | None = Field(None, description="Reason readiness failed, when not ready.")
    sandbox: dict[str, bool | float | str] | None = Field(
        None,
        description="Customer toolkit sandbox readiness details, when required.",
    )
    tenants: dict[str, dict[str, bool | int | str]] | None = Field(
        None,
        description="Configured startup tenant readiness details, when tenant pre-warm is enabled.",
    )
