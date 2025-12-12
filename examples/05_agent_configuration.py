"""
AgentFlow SDK - Agent Configuration

Deep dive into LLM settings, capabilities, and knowledge bases.
"""

import asyncio
import agentflow as af


async def main():
    af.Client(endpoint="http://localhost:8000")
    
    # =========================================================================
    # LLM CONFIGURATION
    # =========================================================================
    
    print("=" * 60)
    print("LLM CONFIGURATION")
    print("=" * 60)
    
    # Create agent with custom LLM settings
    agent = await af.Agent.create(
        name="ConfiguredAgent",
        system_prompt="You are a helpful assistant.",
        llm_config={
            # Model selection (supports OpenAI, Anthropic, etc. via LiteLLM)
            "model": "openai/gpt-4o",
            
            # Generation parameters
            "temperature": 0.7,      # 0.0 = deterministic, 1.0 = creative
            "max_tokens": 2000,      # Maximum response length
            "top_p": 0.9,            # Nucleus sampling
            
            # Optional: frequency/presence penalties
            "frequency_penalty": 0.0,
            "presence_penalty": 0.0,
        }
    )
    print(f"Created agent with GPT-4o, temp=0.7")
    
    # Update LLM config at runtime
    await agent.update(
        llm_config={
            "model": "openai/gpt-4o-mini",  # Switch to faster/cheaper model
            "temperature": 0.3,              # More deterministic
            "max_tokens": 1000,              # Shorter responses
        }
    )
    print(f"Switched to GPT-4o-mini with lower temperature")
    
    # Different models for different use cases
    creative_agent = await af.Agent.create(
        name="CreativeWriter",
        system_prompt="You are a creative writer who produces imaginative content.",
        llm_config={
            "model": "openai/gpt-4o",
            "temperature": 0.9,  # High creativity
            "max_tokens": 4000,  # Longer outputs
        }
    )
    
    analytical_agent = await af.Agent.create(
        name="DataAnalyst",
        system_prompt="You analyze data and provide precise, factual responses.",
        llm_config={
            "model": "openai/gpt-4o",
            "temperature": 0.1,  # Very deterministic
            "max_tokens": 2000,
        }
    )
    
    print(f"Created creative agent (temp=0.9) and analytical agent (temp=0.1)")
    
    # =========================================================================
    # CAPABILITY OVERRIDES
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("CAPABILITY OVERRIDES")
    print("=" * 60)
    
    # Capabilities can be enabled/disabled at creation or runtime
    # Available capabilities:
    # - enable_planning: Agent can break down complex tasks into steps
    # - enable_reasoning: Agent shows its reasoning process
    # - enable_reflection: Agent reviews and improves its responses
    # - enable_retrieval: Agent can search knowledge bases
    
    # Create with capabilities
    capable_agent = await af.Agent.create(
        name="CapableAgent",
        system_prompt="You are a thoughtful assistant.",
        enable_planning=True,
        enable_reasoning=True,
        enable_reflection=True,
        enable_retrieval=True,
    )
    print(f"Created agent with all capabilities enabled")
    
    # Check current capabilities
    print(f"  Planning: {capable_agent.config.enable_planning}")
    print(f"  Reasoning: {capable_agent.config.enable_reasoning}")
    print(f"  Reflection: {capable_agent.config.enable_reflection}")
    print(f"  Retrieval: {capable_agent.config.enable_retrieval}")
    
    # Disable specific capabilities
    await capable_agent.update(
        enable_reflection=False,  # Disable reflection
    )
    print(f"Disabled reflection capability")
    
    # Enable capabilities on existing agent
    await agent.update(
        enable_planning=True,
        enable_reasoning=True,
    )
    print(f"Enabled planning and reasoning on ConfiguredAgent")
    
    # =========================================================================
    # KNOWLEDGE BASES
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("KNOWLEDGE BASES")
    print("=" * 60)
    
    # Agents can be connected to knowledge bases for RAG
    # Note: Knowledge bases must be created separately via the KB API
    
    # Create agent with knowledge base references
    kb_agent = await af.Agent.create(
        name="KnowledgeAgent",
        system_prompt="You answer questions using the provided knowledge bases.",
        enable_retrieval=True,  # Required for KB access
        knowledge_bases=[
            {
                "kb_id": "product-docs",  # Reference to existing KB
                "weight": 1.0,            # Relevance weight
            },
            {
                "kb_id": "faq",
                "weight": 0.8,
            },
        ]
    )
    print(f"Created agent with 2 knowledge bases")
    
    # Update knowledge base configuration
    await kb_agent.update(
        knowledge_bases=[
            {"kb_id": "product-docs", "weight": 1.0},
            {"kb_id": "faq", "weight": 0.8},
            {"kb_id": "release-notes", "weight": 0.5},  # Add another KB
        ]
    )
    print(f"Added release-notes KB")
    
    # Remove all knowledge bases
    await kb_agent.update(knowledge_bases=[])
    print(f"Removed all knowledge bases")
    
    # =========================================================================
    # COMBINED CONFIGURATION
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("COMBINED CONFIGURATION")
    print("=" * 60)
    
    # Real-world example: A well-configured support agent
    support_agent = await af.Agent.create(
        name="SupportAgent",
        system_prompt="""You are a customer support agent for Acme Corp.

Guidelines:
- Be friendly and professional
- Use the knowledge base to find accurate answers
- If unsure, acknowledge it and offer to escalate
- Keep responses concise but complete""",
        description="Customer support agent with KB access",
        
        # LLM settings optimized for support
        llm_config={
            "model": "openai/gpt-4o-mini",  # Fast and cost-effective
            "temperature": 0.3,              # Consistent responses
            "max_tokens": 1000,              # Reasonable length
        },
        
        # Capabilities for support
        enable_retrieval=True,   # Access knowledge base
        enable_reasoning=True,   # Show reasoning for complex issues
        enable_planning=False,   # Not needed for Q&A
        enable_reflection=False, # Not needed for quick responses
        
        # Knowledge bases
        knowledge_bases=[
            {"kb_id": "support-docs", "weight": 1.0},
            {"kb_id": "product-faq", "weight": 0.9},
        ],
    )
    print(f"Created fully configured support agent")
    
    # =========================================================================
    # CLEANUP
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("CLEANUP")
    print("=" * 60)
    
    for a in [agent, creative_agent, analytical_agent, capable_agent, kb_agent, support_agent]:
        await a.delete()
        print(f"Deleted: {a.name}")


if __name__ == "__main__":
    asyncio.run(main())
