"""The load operator preserves legacy replies and waits for its own durable async result."""

from types import SimpleNamespace

import httpx
import pytest

from benchmarks.load import tenant as load_tenant


@pytest.mark.parametrize("mode", ["legacy", "async", "failed"])
def test_load_provisioning_tracks_accepted_operation_without_seeding_early(monkeypatch, mode):
    states, polls = [], []
    entry = {"tenant": "load-owned", "teardown": load_tenant.TEARDOWN_DATABASE}
    outcome = {
        "tenant": entry["tenant"],
        "database_created": True,
        "migrations_run": True,
        "data_seeded": True,
        "s3_bucket": None,
        "s3_bucket_created": False,
        "errors": [],
    }
    operation_id = "11111111-1111-4111-8111-111111111111"

    def respond(request):
        if request.url.path.endswith("/provisioning-status"):
            return httpx.Response(200, json={"database_exists": False, "provisioned": False})
        if request.method == "POST":
            assert request.headers["prefer"] == "respond-async"
            return (
                httpx.Response(200, json=outcome)
                if mode == "legacy"
                else httpx.Response(
                    202, json={"tenant": entry["tenant"], "operation_id": operation_id, "status": "queued"}
                )
            )
        polls.append(request)
        status = "failed" if mode == "failed" else "running" if len(polls) == 1 else "completed"
        assert [state for state, _ in states] == ["provisioning", "provisioning"]
        return httpx.Response(
            200,
            json={
                "tenant": entry["tenant"],
                "operation_id": operation_id,
                "status": status,
                "error_code": "fixture_failure",
                "result": outcome if status == "completed" else None,
            },
        )

    monkeypatch.setattr(load_tenant.time, "sleep", lambda _seconds: None)
    ledger = SimpleNamespace(write=lambda _entry, state, **fields: states.append((state, fields)))
    with httpx.Client(transport=httpx.MockTransport(respond), base_url="http://test") as client:
        if mode == "failed":
            with pytest.raises(SystemExit, match="fixture_failure"):
                load_tenant.provision(client, entry, ledger)
            assert states[-1] == ("provisioning", {"operation_id": operation_id})
        else:
            load_tenant.provision(client, entry, ledger)
            assert states[-1] == ("provisioned", {"s3_bucket": None})
    assert len(polls) == {"legacy": 0, "async": 2, "failed": 1}[mode]
