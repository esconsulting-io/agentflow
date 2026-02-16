"""
AgentFlow SDK - Complete Workflow

A comprehensive example showing a real-world agent setup with tools and sub-agents.
This example builds a customer support system with specialized agents.
"""

import asyncio
import os
import uuid

import httpx


async def main():
    base_url = os.getenv("AGENTFLOW_ENDPOINT", "http://localhost:8000")
    token = os.getenv("AGENTFLOW_TOKEN")
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    client = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=120.0)

    async def api_get(path: str, *, params: dict | None = None):
        r = await client.get(path, params=params)
        r.raise_for_status()
        return r.json()

    async def api_post(path: str, payload: dict | None = None):
        r = await client.post(path, json=payload)
        r.raise_for_status()
        return r.json()

    async def api_delete(path: str):
        r = await client.delete(path)
        r.raise_for_status()
        return r.json()

    def _extract_content(events: list[dict]) -> str:
        return "".join(
            e.get("content", "")
            for e in events
            if e.get("type") == "content" and isinstance(e.get("content"), str)
        )

    agents = await api_get("/agents")
    master = next((a for a in agents if a.get("name") == "MainAgent"), None) or next(
        (a for a in agents if a.get("id")), None
    )
    if not master:
        raise RuntimeError("No agents found. Is the server seeded/started?")
    master_id = master["id"]

    print("=" * 70)
    print("BUILDING A CUSTOMER SUPPORT SYSTEM (REAL ROUTES)")
    print("=" * 70)

    # STEP 1: Create main support agent as a dynamic sub-agent
    run_id = uuid.uuid4().hex[:8]
    diag_name = f"run_diagnostics_{run_id}"
    lookup_name = f"lookup_account_{run_id}"

    support = await api_post(
        f"/agent/{master_id}/subagents",
        {
            "name": f"SupportHub-{run_id}",
            "description": "Main customer support coordinator",
            "system_prompt": "You route tech issues to TechSupport and billing to BillingSupport.",
            "enable_planning": True,
            "llm_config": {"model": "openai/gpt-4o-mini", "temperature": 0.3},
        },
    )
    support_id = support["id"]
    print(f"  ✓ Created SupportHub (ID: {support_id})")

    # STEP 2: Create specialized sub-agents
    tech = await api_post(
        f"/agent/{support_id}/subagents",
        {
            "name": f"TechSupport-{run_id}",
            "description": "Technical support specialist",
            "system_prompt": "You troubleshoot technical issues step-by-step.",
        },
    )
    tech_id = tech["id"]
    print(f"  ✓ Created TechSupport (ID: {tech_id})")

    billing = await api_post(
        f"/agent/{support_id}/subagents",
        {
            "name": f"BillingSupport-{run_id}",
            "description": "Billing support specialist",
            "system_prompt": "You answer billing and subscription questions accurately.",
        },
    )
    billing_id = billing["id"]
    print(f"  ✓ Created BillingSupport (ID: {billing_id})")

    # STEP 3: Register tools (real route: POST /agent/{id}/tools)
    diag = await api_post(
        f"/agent/{tech_id}/tools",
        {
            "name": diag_name,
            "description": "Run diagnostics on a customer device",
            "function_code": """
async def __DIAG_NAME__(device_id: str, check_type: str = "full") -> dict:
    return {"device_id": device_id, "status": "healthy", "check_type": check_type}
""".strip().replace("__DIAG_NAME__", diag_name),
            "tags": ["diagnostics"],
            "group": "Support",
        },
    )
    diag_id = diag["tool_id"]

    lookup = await api_post(
        f"/agent/{billing_id}/tools",
        {
            "name": lookup_name,
            "description": "Look up customer billing info",
            "function_code": """
async def __LOOKUP_NAME__(customer_id: str) -> dict:
    return {"customer_id": customer_id, "plan": "Professional", "next_billing": "2024-02-01"}
""".strip().replace("__LOOKUP_NAME__", lookup_name),
            "tags": ["billing"],
            "group": "Support",
            "require_approval": True,
        },
    )
    lookup_id = lookup["tool_id"]
    print("  ✓ Registered tools")

    # STEP 4: Simulate interactions (real route: POST /agent/{id}/chat)
    print("\n--- Scenario: Technical Issue ---")
    r = await api_post(
        f"/agent/{tech_id}/chat",
        {
            "message": "My device won't connect to WiFi. The model is TechCorp-X500.",
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"TechSupport: {_extract_content(r.get('events', []))[:250]}...")

    print("\n--- Scenario: Billing Question ---")
    r = await api_post(
        f"/agent/{billing_id}/chat",
        {
            "message": "When is my next payment due? My customer ID is CUST-789.",
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"BillingSupport: {_extract_content(r.get('events', []))[:250]}...")

    # STEP 5: Cleanup
    print("\n[Cleanup]")
    await api_delete(f"/agent/{tech_id}")
    await api_delete(f"/agent/{billing_id}")
    await api_delete(f"/agent/{support_id}")
    print("  ✓ Deleted agents")

    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
