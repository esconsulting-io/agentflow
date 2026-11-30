"""Retained legacy jobs become explicit failures before any product or replay work."""

from types import SimpleNamespace

import pytest

from scripts.eval.local_runner import EvalJob, execute_job


@pytest.mark.parametrize("config", [{}, {"engine": "legacy"}])
def test_legacy_queued_job_records_migration_refusal(config):
    writes = []
    client = SimpleNamespace(patch_job=lambda job_id, **fields: writes.append((job_id, fields)))
    job = EvalJob(id="retained", batch_id="batch", dataset_id="legacy", model="model", tag="saved", config=config)

    execute_job(client, job)

    [(job_id, result)] = writes
    assert job_id == job.id
    assert (result["status"], result["phase"]) == ("failed", "done")
    assert result["progress"]["code"] == "legacy_eval_migration_required"
    assert "Create a Product run" in result["error_message"]
    assert "Historical reports remain readable" in result["error_message"]
