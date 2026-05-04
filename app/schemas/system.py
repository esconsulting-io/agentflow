from pydantic import BaseModel, Field


class RootResponse(BaseModel):
    status: str = Field(..., description="Application status.")
    message: str = Field(..., description="Human-readable service message.")
    version: str = Field(..., description="AgentFlow API version.")
    docs_url: str | None = Field(None, description="Swagger UI URL when public docs are enabled.")
    redoc_url: str | None = Field(None, description="ReDoc URL when public docs are enabled.")


class HealthResponse(BaseModel):
    status: str = Field(..., description="Liveness status: healthy, degraded, or unhealthy.")
    timestamp: str = Field(..., description="Server timestamp for the health sample.")
    checks: dict[str, str] = Field(default_factory=dict, description="Individual liveness checks.")


class ReadinessResponse(BaseModel):
    ready: bool = Field(..., description="Whether this replica should receive traffic.")
    reason: str | None = Field(None, description="Reason readiness failed, when not ready.")
