from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from openai.types.batch_request_counts import BatchRequestCounts
import pytest

from agentflow_core.batch import provider_batch_recovery
from agentflow_core.batch.models import CompletionRequest
from agentflow_core.batch.provider_batch_recovery import (
    ProviderBatchRecoveryConflictError,
    _recoverable_metadata,
    verify_provider_batch_attachment,
)


@pytest.fixture(autouse=True)
def _admitted_credential(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    captured = AsyncMock(return_value={"api_key": "admitted-key"})
    monkeypatch.setattr(provider_batch_recovery, "captured_provider_batch_credentials", captured)
    return captured


def test_provider_item_count_prefers_provider_total_over_status_breakdown() -> None:
    assert provider_batch_recovery._provider_item_count({"num_requests": 3, "num_pending": 1, "num_completed": 2}) == 3


def _request(model: str) -> CompletionRequest:
    return CompletionRequest(
        operation="sentiment",
        execution_mode="provider_batch",
        model=model,
        items=[{"id": "item-1", "content": "hello"}],
    )


@pytest.mark.parametrize(
    ("provider", "correlation"),
    [("openai", "job-1"), ("xai", "agentflow_job-1"), ("google", "agentflow_job-1")],
)
async def test_recovery_verifies_provider_correlation_and_item_count(
    provider: str,
    correlation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        provider_batch_recovery,
        "poll_provider_batch",
        AsyncMock(
            return_value=SimpleNamespace(
                status="pending",
                provider_metadata={
                    "provider_status": "in_progress",
                    "provider_correlation_id": correlation,
                    "request_counts": {"total": 1},
                },
            )
        ),
    )

    verified = await verify_provider_batch_attachment(
        tenant_id="tenant-a",
        job_id="job-1",
        request=_request(f"{provider}/model-1"),
        submission={"provider": provider, "model": f"{provider}/model-1", "item_count": 1},
        provider_batch_id="batch-1",
    )

    assert verified == {
        "provider_status": "in_progress",
        "provider_correlation_id": correlation,
        "verified_item_count": 1,
    }


async def test_recovery_rejects_wrong_provider_correlation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        provider_batch_recovery,
        "poll_provider_batch",
        AsyncMock(
            return_value=SimpleNamespace(
                status="pending",
                provider_metadata={
                    "provider_status": "in_progress",
                    "provider_correlation_id": "another-job",
                    "request_counts": {"total": 1},
                },
            )
        ),
    )

    with pytest.raises(ProviderBatchRecoveryConflictError, match="correlation"):
        await verify_provider_batch_attachment(
            tenant_id="tenant-a",
            job_id="job-1",
            request=_request("openai/model-1"),
            submission={"provider": "openai", "model": "openai/model-1", "item_count": 1},
            provider_batch_id="batch-1",
        )


async def test_recovery_rejects_wrong_provider_item_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        provider_batch_recovery,
        "poll_provider_batch",
        AsyncMock(
            return_value=SimpleNamespace(
                status="pending",
                provider_metadata={
                    "provider_status": "in_progress",
                    "provider_correlation_id": "job-1",
                    "request_counts": {"total": 2},
                },
            )
        ),
    )

    with pytest.raises(ProviderBatchRecoveryConflictError, match="item count"):
        await verify_provider_batch_attachment(
            tenant_id="tenant-a",
            job_id="job-1",
            request=_request("openai/model-1"),
            submission={"provider": "openai", "model": "openai/model-1", "item_count": 1},
            provider_batch_id="batch-1",
        )


async def test_recovery_accepts_openai_batch_request_counts_object(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        provider_batch_recovery,
        "poll_provider_batch",
        AsyncMock(
            return_value=SimpleNamespace(
                status="pending",
                provider_metadata={
                    "provider_status": "in_progress",
                    "provider_correlation_id": "job-1",
                    "request_counts": BatchRequestCounts(completed=0, failed=0, total=1),
                },
            )
        ),
    )

    verified = await verify_provider_batch_attachment(
        tenant_id="tenant-a",
        job_id="job-1",
        request=_request("openai/model-1"),
        submission={"provider": "openai", "model": "openai/model-1", "item_count": 1},
        provider_batch_id="batch-1",
    )

    assert verified["verified_item_count"] == 1


async def test_recovery_rejects_anthropic_until_results_prove_job_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        provider_batch_recovery,
        "poll_provider_batch",
        AsyncMock(
            return_value=SimpleNamespace(
                status="pending",
                provider_metadata={
                    "provider_status": "in_progress",
                    "provider_correlation_id": None,
                    "request_counts": {"processing": 1, "succeeded": 0, "errored": 0},
                },
            )
        ),
    )

    with pytest.raises(ProviderBatchRecoveryConflictError, match="correlation"):
        await verify_provider_batch_attachment(
            tenant_id="tenant-a",
            job_id="job-1",
            request=_request("anthropic/claude-sonnet-4-6"),
            submission={
                "provider": "anthropic",
                "model": "anthropic/claude-sonnet-4-6",
                "item_count": 1,
            },
            provider_batch_id="msgbatch_1",
        )


async def test_recovery_polls_with_the_admitted_credential_and_refuses_a_rotated_one(
    _admitted_credential: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.batch.provider_batches import ProviderBatchCredentialUnavailableError

    poll = AsyncMock(
        return_value=SimpleNamespace(
            status="pending",
            provider_metadata={
                "provider_status": "in_progress",
                "provider_correlation_id": "job-1",
                "request_counts": {"total": 1},
            },
        )
    )
    monkeypatch.setattr(provider_batch_recovery, "poll_provider_batch", poll)
    submission = {"provider": "openai", "model": "openai/model-1", "item_count": 1}

    await verify_provider_batch_attachment(
        tenant_id="tenant-a",
        job_id="job-1",
        request=_request("openai/model-1"),
        submission=submission,
        provider_batch_id="batch-1",
    )
    assert poll.await_args.kwargs["credential_params"] == {"api_key": "admitted-key"}
    assert _admitted_credential.await_args.kwargs == {
        "tenant_id": "tenant-a",
        "provider_metadata": {"model": "openai/model-1", "submission": submission},
    }

    poll.reset_mock()
    _admitted_credential.side_effect = ProviderBatchCredentialUnavailableError("credential rotated")
    with pytest.raises(ProviderBatchRecoveryConflictError, match="credential rotated"):
        await verify_provider_batch_attachment(
            tenant_id="tenant-a",
            job_id="job-1",
            request=_request("openai/model-1"),
            submission=submission,
            provider_batch_id="batch-1",
        )
    poll.assert_not_awaited()


def _job(status: str, *, reason: str | None = None, attached: str | None = None) -> dict:
    metadata: dict = {"config": {}}
    if attached is not None:
        metadata["provider_batch"] = {"provider_batch_id": attached}
    return {"status": status, "abandonment_reason": reason, "metadata": metadata}


@pytest.mark.parametrize("status", ["submission_unknown", "failed"])
def test_ambiguous_submission_jobs_are_recoverable(status: str) -> None:
    row = _job(status, reason="provider_submission_outcome_unknown")
    assert _recoverable_metadata(row, "batch-1") == {"config": {}}


def test_attaching_the_same_batch_again_is_idempotent_and_a_different_one_conflicts() -> None:
    row = _job("submitted", attached="batch-1")
    assert _recoverable_metadata(row, "batch-1") is None
    with pytest.raises(ProviderBatchRecoveryConflictError, match="different ID"):
        _recoverable_metadata(row, "batch-2")


@pytest.mark.parametrize(
    "row",
    [
        _job("failed", reason="provider_rejected"),
        _job("running", reason="provider_submission_outcome_unknown"),
        _job("submitted"),
    ],
)
def test_jobs_not_awaiting_ambiguous_submission_recovery_conflict(row: dict) -> None:
    with pytest.raises(ProviderBatchRecoveryConflictError, match="not awaiting"):
        _recoverable_metadata(row, "batch-1")


def test_only_the_verified_attach_read_locks_the_job_row() -> None:
    assert "FOR UPDATE" not in provider_batch_recovery._JOB_ROW_SQL
    assert provider_batch_recovery._LOCKED_JOB_ROW_SQL.rstrip().endswith("FOR UPDATE")
    assert provider_batch_recovery._LOCKED_JOB_ROW_SQL.startswith(provider_batch_recovery._JOB_ROW_SQL)
