"""
AgentFlow SDK - Sub-Agents

Building agent hierarchies with parent and child agents.
"""

import asyncio
import agentflow as af


async def main():
    af.Client(endpoint="http://localhost:8000")
    
    # =========================================================================
    # CREATE PARENT AGENT (ORCHESTRATOR)
    # =========================================================================
    
    print("=" * 60)
    print("CREATING AGENT HIERARCHY")
    print("=" * 60)
    
    # Create a main orchestrator agent
    orchestrator = await af.Agent.create(
        name="ProjectManager",
        system_prompt="""You are a project manager that coordinates work between 
specialized assistants. Delegate tasks to the appropriate sub-agent based on 
the type of request: research tasks go to the Researcher, writing tasks go to 
the Writer, and data analysis goes to the Analyst.""",
        description="Orchestrates work between specialized sub-agents",
        enable_planning=True,
    )
    print(f"Created orchestrator: {orchestrator.name}")
    
    # =========================================================================
    # CREATE SUB-AGENTS
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("CREATING SUB-AGENTS")
    print("=" * 60)
    
    # Method 1: Create sub-agent via parent.create_sub_agent() - RECOMMENDED
    researcher = await orchestrator.create_sub_agent(
        name="Researcher",
        system_prompt="""You are a research specialist. Your job is to:
- Find and synthesize information on any topic
- Provide well-sourced, factual responses
- Highlight key findings and uncertainties""",
        description="Specializes in research and information gathering",
        enable_retrieval=True,
    )
    print(f"Created sub-agent: {researcher.name}")
    
    writer = await orchestrator.create_sub_agent(
        name="Writer",
        system_prompt="""You are a writing specialist. Your job is to:
- Create clear, engaging content
- Adapt tone and style to the audience
- Edit and improve existing text""",
        description="Specializes in writing and editing",
    )
    print(f"Created sub-agent: {writer.name}")
    
    # Method 2: Create via af.Agent.create() with parent_agent_id
    analyst = await af.Agent.create(
        name="Analyst",
        system_prompt="""You are a data analyst. Your job is to:
- Analyze data and identify patterns
- Create summaries and insights
- Make data-driven recommendations""",
        description="Specializes in data analysis",
        parent_agent_id=orchestrator.id,  # Explicitly specify parent
        enable_reasoning=True,
    )
    print(f"Created sub-agent: {analyst.name}")
    
    # =========================================================================
    # LIST SUB-AGENTS
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("LISTING SUB-AGENTS")
    print("=" * 60)
    
    sub_agents = await orchestrator.list_sub_agents()
    print(f"Orchestrator has {len(sub_agents)} sub-agents:")
    for sa in sub_agents:
        print(f"  - {sa.name}: {sa.description}")
    
    # =========================================================================
    # UPDATE SUB-AGENTS
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("UPDATING SUB-AGENTS")
    print("=" * 60)
    
    # Update sub-agent's system prompt
    await researcher.update(
        system_prompt="""You are a senior research specialist with expertise in:
- Academic and scientific research
- Market and competitive analysis
- Technology trends and innovations

Always cite your sources and indicate confidence levels."""
    )
    print(f"Updated {researcher.name}'s system prompt")
    
    # Update sub-agent's LLM config
    await analyst.update(
        llm_config={
            "model": "openai/gpt-4o",
            "temperature": 0.3,  # Lower temperature for analytical tasks
        }
    )
    print(f"Updated {analyst.name}'s LLM config")
    
    # Enable additional capabilities
    await writer.update(enable_reflection=True)
    print(f"Enabled reflection for {writer.name}")
    
    # =========================================================================
    # ADD TOOLS TO SUB-AGENTS
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("ADDING TOOLS TO SUB-AGENTS")
    print("=" * 60)
    
    # Give the researcher a search tool
    await researcher.register_tool(
        name="web_search",
        description="Search the web for information",
        function_code="""
async def search(query: str, num_results: int = 5) -> list[dict]:
    '''Search the web (mock implementation).'''
    return [{"title": f"Result for {query}", "url": "https://example.com"}]
""",
    )
    print(f"Added web_search tool to {researcher.name}")
    
    # Give the analyst a data tool
    await analyst.register_tool(
        name="run_analysis",
        description="Run statistical analysis on data",
        function_code="""
async def analyze(data: list[float], analysis_type: str = "summary") -> dict:
    '''Analyze numerical data (mock implementation).'''
    return {"mean": sum(data)/len(data), "count": len(data)}
""",
    )
    print(f"Added run_analysis tool to {analyst.name}")
    
    # =========================================================================
    # RUN SUB-AGENTS DIRECTLY
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("RUNNING SUB-AGENTS")
    print("=" * 60)
    
    # You can chat with sub-agents directly
    research_response = await researcher.chat(
        "What are the key trends in renewable energy for 2024?"
    )
    print(f"Researcher: {research_response[:150]}...")
    
    writing_response = await writer.chat(
        "Write a one-paragraph summary of the benefits of solar energy."
    )
    print(f"Writer: {writing_response[:150]}...")
    
    # =========================================================================
    # RUN ORCHESTRATOR (DELEGATES TO SUB-AGENTS)
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("RUNNING ORCHESTRATOR")
    print("=" * 60)
    
    # The orchestrator can delegate to sub-agents
    orchestrator_response = await orchestrator.chat(
        "I need a brief report on AI trends. First research the topic, then write a summary."
    )
    print(f"Orchestrator: {orchestrator_response[:200]}...")
    
    # =========================================================================
    # CLEANUP
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("CLEANUP")
    print("=" * 60)
    
    # Delete sub-agents first (or they'll be orphaned)
    for sa in [researcher, writer, analyst]:
        await sa.delete()
        print(f"Deleted sub-agent: {sa.name}")
    
    # Then delete the orchestrator
    await orchestrator.delete()
    print(f"Deleted orchestrator: {orchestrator.name}")


if __name__ == "__main__":
    asyncio.run(main())
