"""
Batch processing models.

Shared Pydantic models for batch job management across the application.
"""
from typing import Any

from pydantic import BaseModel, Field


class JobStatusResponse(BaseModel):
    """Response model for batch job status."""
    
    job_id: str = Field(..., description="Unique job identifier")
    status: str = Field(..., description="Job status: queued, processing, completed, failed, cancelled")
    progress: dict[str, Any] = Field(..., description="Progress information with processed/total/percent")
    created_by_user_id: str | None = Field(None, description="User who created the job")
    created_at: str | None = Field(None, description="ISO timestamp when job was created")
    started_at: str | None = Field(None, description="ISO timestamp when processing started")
    completed_at: str | None = Field(None, description="ISO timestamp when job completed")
    error: str | None = Field(None, description="Error message if job failed")
    metadata: dict[str, Any] | None = Field(None, description="Job metadata and configuration")


class JobResultsResponse(BaseModel):
    """Response model for batch job results."""
    
    job_id: str = Field(..., description="Unique job identifier")
    status: str = Field(..., description="Job status")
    offset: int = Field(..., description="Result offset for pagination")
    limit: int = Field(..., description="Maximum results returned")
    results: list[dict[str, Any]] = Field(..., description="Job results")


class OperationJobResponse(BaseModel):
    """Response model when submitting a batch job."""
    
    job_id: str = Field(..., description="Unique job identifier")
    status: str = Field(default="queued", description="Initial job status")
    total_items: int = Field(..., description="Total number of items to process")


__all__ = [
    "JobStatusResponse",
    "JobResultsResponse",
    "OperationJobResponse",
]

