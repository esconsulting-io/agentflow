"""SDK schema consumers retain saved intent and resolved budget fields."""

from fastapi import FastAPI

from agentflow_core.app.endpoints import budget


def test_budget_openapi_keeps_saved_and_effective_caps_separate():
    app = FastAPI()
    app.include_router(budget.router)
    schema = app.openapi()
    operation = schema["paths"]["/admin/budget"]["get"]
    reference = operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    response = schema["components"]["schemas"][reference.rsplit("/", 1)[1]]
    resolved_fields = {"tenant_cap_usd", "tenant_cap_usd_exact", "primary_budget", "policy_lock_version"}
    assert resolved_fields <= set(response["properties"])
    assert response["properties"]["monthly_budget_usd"]["anyOf"] == [{"type": "number"}, {"type": "null"}]
    assert "monthly_budget_usd" not in response["required"]
    user = schema["components"]["schemas"]["UserBudgetResponse"]
    assert "monthly_budget_usd" in user["required"]
    assert {"user_id", "monthly_budget_usd", "user_cap_usd", "tenant_cap_usd"} <= set(user["properties"])
