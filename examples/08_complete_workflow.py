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

    client = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=30.0)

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
    master = next((a for a in agents if a.get("name") in ("MasterAgent", "MainAgent")), None)
    if not master:
        raise RuntimeError("MasterAgent not found. Is the server seeded/started?")
    master_id = master["id"]

    print("=" * 70)
    print("BUILDING A CUSTOMER SUPPORT SYSTEM (REAL ROUTES)")
    print("=" * 70)

    # STEP 1: Create main support agent as a dynamic sub-agent
    support = await api_post(
        f"/agent/{master_id}/subagents",
        {
            "name": "SupportHub",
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
            "name": "TechSupport",
            "description": "Technical support specialist",
            "system_prompt": "You troubleshoot technical issues step-by-step.",
            "enable_reasoning": True,
        },
    )
    tech_id = tech["id"]
    print(f"  ✓ Created TechSupport (ID: {tech_id})")

    billing = await api_post(
        f"/agent/{support_id}/subagents",
        {
            "name": "BillingSupport",
            "description": "Billing support specialist",
            "system_prompt": "You answer billing and subscription questions accurately.",
            "enable_reasoning": True,
        },
    )
    billing_id = billing["id"]
    print(f"  ✓ Created BillingSupport (ID: {billing_id})")

    # STEP 3: Register tools (real route: POST /agent/{id}/tools)
    diag = await api_post(
        f"/agent/{tech_id}/tools",
        {
            "name": "run_diagnostics",
            "description": "Run diagnostics on a customer device",
            "function_code": """
async def run_diagnostics(device_id: str, check_type: str = "full") -> dict:
    return {"device_id": device_id, "status": "healthy", "check_type": check_type}
""".strip(),
            "tags": ["diagnostics"],
            "group": "Support",
        },
    )
    diag_id = diag["tool_id"]

    lookup = await api_post(
        f"/agent/{billing_id}/tools",
        {
            "name": "lookup_account",
            "description": "Look up customer billing info",
            "function_code": """
async def lookup_account(customer_id: str) -> dict:
    return {"customer_id": customer_id, "plan": "Professional", "next_billing": "2024-02-01"}
""".strip(),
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
    await api_delete(f"/agent/{tech_id}/tools/{diag_id}")
    await api_delete(f"/agent/{billing_id}/tools/{lookup_id}")
    await api_delete(f"/agent/{tech_id}")
    await api_delete(f"/agent/{billing_id}")
    await api_delete(f"/agent/{support_id}")
    print("  ✓ Deleted tools and agents")

    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
