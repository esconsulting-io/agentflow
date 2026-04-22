"""
AgentFlow SDK Batch

Batch processing and synchronous completions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentflow.client import Client
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@dataclass
class BatchStatus:
    """Batch job status."""

    id: str
    status: str
    progress: dict[str, Any] = field(default_factory=dict)
    created_at: str | None = None
    completed_at: str | None = None
    error: str | None = None

    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> BatchStatus:
        return cls(
            id=data.get("id") or data.get("batch_id", ""),
            status=data.get("status", ""),
            progress=data.get("progress") or {},
            created_at=data.get("created_at"),
            completed_at=data.get("completed_at"),
            error=data.get("error"),
        )


class Batch:
    """
    SDK interface for batch processing and synchronous completions.

    Batch jobs process multiple items asynchronously. Completion methods
    (label, extract, summarize, enrich, run) are synchronous single-item operations.

    Example:
        import agentflow as af

        af.Client(endpoint="http://localhost:8000")

        # Submit a batch job
        batch = await af.Batch.submit({"items": [...], "operation": "label"})
        print(batch.status)

        # Poll for completion
        await batch.refresh()
        results = await batch.get_output()

        # Synchronous completions
        labels = await af.Batch.label({"text": "Great product!", "labels": ["pos", "neg"]})
        extracted = await af.Batch.extract({"text": "...", "schema": {...}})
        summary = await af.Batch.summarize({"text": "..."})
    """

    def __init__(self, info: BatchStatus, client: Client | None = None):
        self.info = info
        self._client = client or Client.get_instance()

    @property
    def id(self) -> str:
        return self.info.id

    @property
    def status(self) -> str:
        return self.info.status

    @property
    def progress(self) -> dict[str, Any]:
        return self.info.progress

    # === Class Methods: Batch Operations ===

    @classmethod
    async def submit(
        cls,
        payload: dict[str, Any],
        client: Client | None = None,
    ) -> Batch:
        """
        Submit a new batch job.

        Args:
            payload: Batch job configuration
            client: HTTP client (uses global client if not provided)

        Returns:
            Batch instance
        """
        client = client or Client.get_instance()
        response = await client.post("/api/v1/batches", payload)
        logger.info(f"Submitted batch job '{response.get('id', response.get('batch_id', ''))}'")
        return cls(BatchStatus.from_api_response(response), client)

    @classmethod
    async def get(
        cls,
        batch_id: str,
        client: Client | None = None,
    ) -> Batch:
        """
        Get a batch job by ID.

        Args:
            batch_id: Batch ID
            client: HTTP client (uses global client if not provided)

        Returns:
            Batch instance
        """
        client = client or Client.get_instance()
        response = await client.get(f"/api/v1/batches/{batch_id}")
        return cls(BatchStatus.from_api_response(response), client)

    # === Class Methods: Synchronous Completions ===

    @classmethod
    async def label(
        cls,
        payload: dict[str, Any],
        client: Client | None = None,
    ) -> dict[str, Any]:
        """
        Classify/label content synchronously.

        Args:
            payload: Classification request
            client: HTTP client (uses global client if not provided)

        Returns:
            Classification result
        """
        client = client or Client.get_instance()
        return await client.post("/api/v1/completions/label", payload)

    @classmethod
    async def extract(
        cls,
        payload: dict[str, Any],
        client: Client | None = None,
    ) -> dict[str, Any]:
        """
        Extract structured data synchronously.

        Args:
            payload: Extraction request
            client: HTTP client (uses global client if not provided)

        Returns:
            Extraction result
        """
        client = client or Client.get_instance()
        return await client.post("/api/v1/completions/extract", payload)

    @classmethod
    async def summarize(
        cls,
        payload: dict[str, Any],
        client: Client | None = None,
    ) -> dict[str, Any]:
        """
        Summarize content synchronously.

        Args:
            payload: Summarization request
            client: HTTP client (uses global client if not provided)

        Returns:
            Summary result
        """
        client = client or Client.get_instance()
        return await client.post("/api/v1/completions/summarize", payload)

    @classmethod
    async def enrich(
        cls,
        payload: dict[str, Any],
        client: Client | None = None,
    ) -> dict[str, Any]:
        """
        Enrich content synchronously.

        Args:
            payload: Enrichment request
            client: HTTP client (uses global client if not provided)

        Returns:
            Enrichment result
        """
        client = client or Client.get_instance()
        return await client.post("/api/v1/completions/enrich", payload)

    @classmethod
    async def run(
        cls,
        payload: dict[str, Any],
        client: Client | None = None,
    ) -> dict[str, Any]:
        """
        Run a generic completion synchronously.

        Args:
            payload: Completion request
            client: HTTP client (uses global client if not provided)

        Returns:
            Completion result
        """
        client = client or Client.get_instance()
        return await client.post("/api/v1/completions/run", payload)

    # === Instance Methods ===

    async def refresh(self) -> Batch:
        """
        Refresh batch status from the server.

        Returns:
            Updated Batch (self)
        """
        response = await self._client.get(f"/api/v1/batches/{self.id}")
        self.info = BatchStatus.from_api_response(response)
        return self

    async def get_output(self) -> dict[str, Any]:
        """
        Get batch job results.

        Returns:
            Batch output data
        """
        return await self._client.get(f"/api/v1/batches/{self.id}/output")

    async def cancel(self) -> bool:
        """
        Cancel this batch job.

        Returns:
            True if cancelled
        """
        await self._client.post(f"/api/v1/batches/{self.id}/cancel")
        self.info.status = "cancelled"
        logger.info(f"Cancelled batch '{self.id}'")
        return True

    def __repr__(self) -> str:
        return f"Batch(id='{self.id}', status='{self.status}')"

    def __str__(self) -> str:
        return f"Batch: {self.id} ({self.status})"
