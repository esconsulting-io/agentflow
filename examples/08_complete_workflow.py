"""
AgentFlow SDK - Complete Workflow

A comprehensive example showing a real-world agent setup with tools and sub-agents.
This example builds a customer support system with specialized agents.
"""

import asyncio
import agentflow as af


async def main():
    af.Client(endpoint="http://localhost:8000")
    
    print("=" * 70)
    print("BUILDING A CUSTOMER SUPPORT SYSTEM")
    print("=" * 70)
    
    # =========================================================================
    # STEP 1: CREATE THE MAIN SUPPORT AGENT
    # =========================================================================
    
    print("\n[Step 1] Creating main support agent...")
    
    support_agent = await af.Agent.create(
        name="SupportHub",
        system_prompt="""You are the main customer support coordinator for TechCorp.

Your responsibilities:
1. Greet customers and understand their needs
2. Route technical issues to the TechSupport agent
3. Route billing questions to the BillingSupport agent
4. Handle general inquiries yourself

Always be professional, empathetic, and solution-oriented.""",
        description="Main customer support coordinator",
        enable_planning=True,
        llm_config={
            "model": "openai/gpt-4o-mini",
            "temperature": 0.3,
        },
    )
    print(f"  ✓ Created: {support_agent.name}")
    
    # =========================================================================
    # STEP 2: CREATE SPECIALIZED SUB-AGENTS
    # =========================================================================
    
    print("\n[Step 2] Creating specialized sub-agents...")
    
    # Technical support specialist
    tech_agent = await support_agent.create_sub_agent(
        name="TechSupport",
        system_prompt="""You are a technical support specialist for TechCorp.

Expertise:
- Software troubleshooting
- Hardware diagnostics
- Network connectivity issues
- Account access problems

Always ask clarifying questions to diagnose issues accurately.
Provide step-by-step solutions when possible.""",
        description="Technical support specialist",
        enable_reasoning=True,
    )
    print(f"  ✓ Created sub-agent: {tech_agent.name}")
    
    # Billing support specialist
    billing_agent = await support_agent.create_sub_agent(
        name="BillingSupport",
        system_prompt="""You are a billing support specialist for TechCorp.

Expertise:
- Invoice questions
- Payment processing
- Subscription management
- Refund requests

Be accurate with numbers and always verify before making changes.""",
        description="Billing support specialist",
        enable_reasoning=True,
    )
    print(f"  ✓ Created sub-agent: {billing_agent.name}")
    
    # =========================================================================
    # STEP 3: ADD TOOLS TO SUB-AGENTS
    # =========================================================================
    
    print("\n[Step 3] Registering tools with sub-agents...")
    
    # Tool for tech support: system diagnostics
    diagnostics_tool = await tech_agent.register_tool(
        name="run_diagnostics",
        description="Run system diagnostics for a customer's device",
        function_code="""
async def run_diagnostics(device_id: str, check_type: str = "full") -> dict:
    '''Run diagnostics on a customer device.'''
    # Mock implementation - would connect to real systems
    return {
        "device_id": device_id,
        "status": "healthy",
        "checks_passed": 15,
        "checks_failed": 0,
        "recommendations": ["Update firmware to v2.3.1"]
    }
""",
        tags=["diagnostics", "technical"],
        require_approval=False,
    )
    print(f"  ✓ Added tool: {diagnostics_tool.name} → {tech_agent.name}")
    
    # Tool for tech support: knowledge base search
    kb_search_tool = await tech_agent.register_tool(
        name="search_kb",
        description="Search the technical knowledge base for solutions",
        function_code="""
async def search_kb(query: str, max_results: int = 3) -> list[dict]:
    '''Search technical knowledge base.'''
    # Mock implementation
    return [
        {"title": "How to reset your device", "relevance": 0.95},
        {"title": "Troubleshooting connectivity", "relevance": 0.87},
    ]
""",
        tags=["search", "knowledge"],
    )
    print(f"  ✓ Added tool: {kb_search_tool.name} → {tech_agent.name}")
    
    # Tool for billing: lookup account
    account_tool = await billing_agent.register_tool(
        name="lookup_account",
        description="Look up a customer's account and billing information",
        function_code="""
async def lookup_account(customer_id: str) -> dict:
    '''Look up customer account details.'''
    # Mock implementation
    return {
        "customer_id": customer_id,
        "plan": "Professional",
        "monthly_charge": 49.99,
        "next_billing": "2024-02-01",
        "payment_method": "Visa ****1234"
    }
""",
        tags=["billing", "account"],
        require_approval=True,  # Sensitive data - requires approval
    )
    print(f"  ✓ Added tool: {account_tool.name} → {billing_agent.name} (approval required)")
    
    # Tool for billing: process refund
    refund_tool = await billing_agent.register_tool(
        name="process_refund",
        description="Process a refund for a customer",
        function_code="""
async def process_refund(customer_id: str, amount: float, reason: str) -> dict:
    '''Process a customer refund.'''
    # Mock implementation
    return {
        "refund_id": "REF-12345",
        "customer_id": customer_id,
        "amount": amount,
        "status": "processed",
        "eta": "3-5 business days"
    }
""",
        tags=["billing", "refund"],
        require_approval=True,  # Financial action - requires approval
    )
    print(f"  ✓ Added tool: {refund_tool.name} → {billing_agent.name} (approval required)")
    
    # =========================================================================
    # STEP 4: VERIFY SETUP
    # =========================================================================
    
    print("\n[Step 4] Verifying setup...")
    
    # List sub-agents
    sub_agents = await support_agent.list_sub_agents()
    print(f"  Sub-agents ({len(sub_agents)}):")
    for sa in sub_agents:
        tools = await sa.list_tools()
        print(f"    - {sa.name}: {len(tools)} tools")
        for t in tools:
            approval = " (approval)" if t.config.require_approval else ""
            print(f"        • {t.name}{approval}")
    
    # =========================================================================
    # STEP 5: SIMULATE CUSTOMER INTERACTIONS
    # =========================================================================
    
    print("\n[Step 5] Simulating customer interactions...")
    
    # Scenario 1: Technical issue
    print("\n--- Scenario 1: Technical Issue ---")
    print("Customer: My device won't connect to WiFi\n")
    
    response = await tech_agent.chat(
        "My device won't connect to WiFi. The model number is TechCorp-X500."
    )
    print(f"TechSupport: {response[:300]}...")
    
    # Scenario 2: Billing question
    print("\n--- Scenario 2: Billing Question ---")
    print("Customer: When is my next payment due?\n")
    
    response = await billing_agent.chat(
        "When is my next payment due? My customer ID is CUST-789."
    )
    print(f"BillingSupport: {response[:300]}...")
    
    # Scenario 3: Main agent routing
    print("\n--- Scenario 3: Main Agent Routing ---")
    print("Customer: I have a question about my bill and also a tech issue\n")
    
    response = await support_agent.chat(
        "Hi, I have two issues: my last invoice seems wrong, and my device is running slowly."
    )
    print(f"SupportHub: {response[:300]}...")
    
    # =========================================================================
    # STEP 6: MODIFY CONFIGURATION AT RUNTIME
    # =========================================================================
    
    print("\n[Step 6] Runtime configuration changes...")
    
    # Update tech agent's LLM for more detailed responses
    await tech_agent.update(
        llm_config={
            "model": "openai/gpt-4o",  # Upgrade to more capable model
            "temperature": 0.2,
            "max_tokens": 2000,
        }
    )
    print("  ✓ Upgraded TechSupport to GPT-4o")
    
    # Enable reflection for better quality
    await tech_agent.update(enable_reflection=True)
    print("  ✓ Enabled reflection for TechSupport")
    
    # Update tool approval settings
    await account_tool.set_approval(enabled=False)  # Trust this tool now
    print("  ✓ Disabled approval for lookup_account")
    
    # =========================================================================
    # STEP 7: CLEANUP
    # =========================================================================
    
    print("\n[Step 7] Cleanup...")
    
    # Delete in reverse order: tools → sub-agents → main agent
    for sa in sub_agents:
        tools = await sa.list_tools()
        for t in tools:
            await t.delete()
            print(f"  ✓ Deleted tool: {t.name}")
        await sa.delete()
        print(f"  ✓ Deleted sub-agent: {sa.name}")
    
    await support_agent.delete()
    print(f"  ✓ Deleted main agent: {support_agent.name}")
    
    print("\n" + "=" * 70)
    print("COMPLETE!")
    print("=" * 70)


if __name__ == "__main__":
    asyncio.run(main())
