"""The dashboard's real SQLite queue delivers one product run; it never runs a second judge."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.app.endpoints import evals
from agentflow_core.batch.job_store import get_status
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.database.connection import get_database, set_current_tenant
from agentflow_core.evals.judge_input import JUDGE_INSTRUCTIONS
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.identity.principal import DelegatedActor
from agentflow_core.job_control.job_metadata import parse_metadata_dict
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.workers.batch_worker import _request_payload_from_job
from scripts.eval import local_runner, product_queue
from scripts.eval.product import ProductEvalClient
from tests.fixtures.prerequisites import require_env
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.real_api]


class LocalProvider(MockLLMService):
    def __init__(self):
        super().__init__()
        self.calls = []

    def _get_intelligent_response(self, messages, tools):
        text = "\n".join(str(m.get("content")) for m in messages if m.get("role") == "user")
        if JUDGE_INSTRUCTIONS.splitlines()[0] in text:
            self.calls.append("judge")
            return json.dumps(
                {"verdict": "pass", "reason": "42", "turns": [{"turn": 1, "verdict": "pass", "reason": "42"}]}
            ), None
        self.calls.append("candidate")
        return "42", None


async def test_queue_product_lifecycle_binary_result_and_lost_acceptance_recovery(
    funded_processing_tenant, monkeypatch, tmp_path
):
    checkout = require_env("EVAL_PRODUCT_DASHBOARD_CHECKOUT", "this real_api test drives the paired dashboard checkout")
    assert (Path(checkout) / "tests/helpers/product-dashboard-server.mjs").is_file()
    process = subprocess.Popen(
        ["node", "tests/helpers/product-dashboard-server.mjs"],
        cwd=checkout,
        stdout=subprocess.PIPE,
        stderr=(tmp_path / "dashboard.log").open("w"),
        text=True,
    )
    try:
        line = await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), timeout=20)
        dashboard_origin = "http://127.0.0.1:" + str(json.loads(line)["port"])
        monkeypatch.setenv("EVALS_API_TOKEN", "fixture-dashboard")
        monkeypatch.setenv("EVAL_M2M_TOKEN", "fixture-human-token")
        monkeypatch.delenv("EVAL_PRODUCT_TOKEN", raising=False)
        monkeypatch.setenv("EVAL_PRODUCT_API_ORIGIN", "http://127.0.0.1:8001")
        register_runtime_catalog_modules()
        registry = DatabaseBackedRegistry(cache_enabled=False)
        monkeypatch.setattr(shared_registry.agent_registry_slot, "value", registry)
        await registry.ensure_tenant_ready()
        db = await get_database()
        context, _, _ = funded_processing_tenant
        tenant = os.environ["TENANT"]
        principal = authenticated_principal_fixture(
            user_id=canonical_test_user_id("product-dashboard-" + uuid4().hex),
            tenant_name=tenant,
            runtime_budget_context=context,
        )
        principal = authenticated_principal_fixture(
            identity=principal.identity,
            credential_identity=authenticated_principal_fixture(
                user_id="svc|dashboard-worker", principal_type="machine", tenant_name=tenant
            ).identity,
            delegated_actor=DelegatedActor(identity=principal.identity),
            tenant_name=tenant,
            runtime_budget_context=context,
        )
        monkeypatch.setenv("EVAL_M2M_TENANT", tenant)
        monkeypatch.setenv("EVAL_M2M_USER_ID", principal.user_id)
        provider = LocalProvider()
        monkeypatch.setitem(ServiceRegistry._services, "llm_service", provider)
        agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
        app = FastAPI()
        app.include_router(evals.router, prefix="/api/v1")

        def authenticate():
            set_current_tenant(tenant)
            return principal

        app.dependency_overrides[evals.get_current_principal] = authenticate
        loop = asyncio.get_running_loop()
        requests = []
        lose_acceptance = [True]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://product") as api:
            questions = await api.post(
                "/api/v1/evals/question-sets",
                json={
                    "name": "Dashboard fixture",
                    "questions": [{"turns": [{"question": "6 x 7?", "expected_answer": "42"}]}],
                },
            )
            assert questions.status_code == 201, questions.text

            async def forward(request):
                requests.append((request.method, request.url.path))
                assert request.headers["Authorization"] == "Bearer fixture-human-token"
                assert "X-Tenant-ID" not in request.headers and "X-User-ID" not in request.headers
                response = await api.request(
                    request.method, request.url.path, content=request.content, headers=dict(request.headers)
                )
                if (
                    request.method == "POST"
                    and request.url.path.endswith("/evals/runs")
                    and response.status_code == 202
                ):
                    run = await EvaluationRunService.get_run(run_id=response.json()["id"])
                    if run.status == "queued":
                        job = await get_status(run.active_job_id)
                        metadata = parse_metadata_dict(job["metadata"])
                        await evals.process_evaluation_run_job(
                            job_id=job["id"],
                            request_payload=_request_payload_from_job(job, metadata),
                            budget_context=metadata["budget_context"],
                            tenant_id=tenant,
                            user_id=principal.user_id,
                        )
                    if lose_acceptance[0]:
                        lose_acceptance[0] = False
                        raise httpx.ReadError("Fixture lost acceptance", request=request)
                return httpx.Response(
                    response.status_code, content=response.content, headers=response.headers, request=request
                )

            transport = httpx.MockTransport(
                lambda request: asyncio.run_coroutine_threadsafe(forward(request), loop).result(timeout=60)
            )
            monkeypatch.setattr(
                product_queue,
                "ProductEvalClient",
                lambda origin, token: ProductEvalClient(origin, token, transport=transport),
            )
            async with httpx.AsyncClient(base_url=dashboard_origin) as dashboard_api:
                queued = await dashboard_api.post(
                    "/api/eval-runner/product-jobs",
                    headers={"Idempotency-Key": str(uuid4())},
                    json={
                        "api_origin": "http://127.0.0.1:8001",
                        "auth_mode": "m2m",
                        "agent_id": agent.id,
                        "question_set_ids": [questions.json()["id"]],
                        "model_id": "openai/gpt-5.4-mini",
                        "judge_model_id": "openai/gpt-5.4-mini",
                        "max_cost_usd": "0.25",
                        "consent_model_calls": True,
                    },
                )
                assert queued.status_code == 201, queued.text
                job_id = queued.json()["job_id"]
                dashboard = local_runner.DashboardClient(dashboard_origin + "/api")
                job = await asyncio.to_thread(dashboard.claim_job)
                assert job.id == job_id
                await asyncio.to_thread(local_runner.execute_job, dashboard, job)
                interrupted = (await dashboard_api.get("/api/eval-runner/product-execution?id=" + job_id)).json()
                assert interrupted["state"] == "dispatching" and interrupted["product_run_id"] is None
                recovery = await dashboard_api.post("/api/eval-runner/product-recover?id=" + job_id)
                assert recovery.status_code == 200, recovery.text
                original_principal = principal
                principal = authenticated_principal_fixture(
                    user_id=canonical_test_user_id("other-dashboard-human"),
                    tenant_name=tenant,
                    runtime_budget_context=context,
                )
                wrong_actor_job = await asyncio.to_thread(dashboard.claim_job)
                await asyncio.to_thread(local_runner.execute_job, dashboard, wrong_actor_job)
                assert requests.count(("POST", "/api/v1/evals/runs")) == 1
                principal = original_principal
                assert (await dashboard_api.post("/api/eval-runner/product-recover?id=" + job_id)).status_code == 200
                recovered_job = await asyncio.to_thread(dashboard.claim_job)
                await asyncio.to_thread(local_runner.execute_job, dashboard, recovered_job)
                result = (await dashboard_api.get("/api/eval-runner/product-execution?id=" + job_id)).json()
                assert result["state"] == "completed", result
                assert result["result"]["questions"][0]["verdict"] == "pass"
                assert provider.calls == ["candidate", "judge"]
                assert requests.count(("POST", "/api/v1/evals/runs/preflight")) == 1
                assert requests.count(("POST", "/api/v1/evals/runs")) == 2
                serialized = json.dumps(result)
                assert "fixture-human-token" not in serialized and "6 x 7?" not in serialized
                (tmp_path / "binary-result.json").write_text(serialized)
                no_auth = await dashboard_api.post(
                    "/api/eval-runner/product-jobs",
                    json={**json.loads(queued.request.content), "auth_mode": "user"},
                    headers={"Content-Type": "application/json", "Idempotency-Key": str(uuid4())},
                )
                assert no_auth.status_code == 201, no_auth.text
                no_auth_id = no_auth.json()["job_id"]
                for name in ("EVAL_PRODUCT_TOKEN", "EVAL_AUTH_TOKEN", "BEARER_TOKEN", "EVAL_M2M_TOKEN"):
                    monkeypatch.delenv(name, raising=False)
                before = list(requests)
                no_auth_job = await asyncio.to_thread(dashboard.claim_job)
                await asyncio.to_thread(local_runner.execute_job, dashboard, no_auth_job)
                assert requests == before
                no_auth_detail = (await dashboard_api.get("/api/eval-runner/product-execution?id=" + no_auth_id)).json()
                assert no_auth_detail["state"] == "pending" and no_auth_detail["product_run_id"] is None
                assert (
                    await dashboard_api.delete("/api/eval-runner/batches?id=" + no_auth.json()["batch_id"])
                ).status_code == 200
                cancelled_job = await asyncio.to_thread(dashboard.claim_job)
                await asyncio.to_thread(local_runner.execute_job, dashboard, cancelled_job)
                cancelled = (await dashboard_api.get("/api/eval-runner/product-execution?id=" + no_auth_id)).json()
                assert cancelled["state"] == "cancelled" and cancelled["product_run_id"] is None
                assert requests == before and provider.calls == ["candidate", "judge"]
    finally:
        process.terminate()
        await asyncio.to_thread(process.wait, timeout=10)
