"""
Simplified API Demo - Basic Functionality

This example demonstrates the working basic API:
- agent = Agent() - Create agent
- agent.run(query) - Execute agent  
- agent.add_tool(tool) - Register tool
- agent.register_agent(sub_agent) - Register sub-agent
- await agent.plan/reason/reflect/search() - Direct capability calls
- tool = BaseTool(...) - Create tool
- tool.execute(...) - Execute tool

Note: Chaining/pipeline functionality is temporarily commented out.
"""

import asyncio
from framework.agents.base_agent import BaseAgent
from framework.tools.base_tool import BaseTool
from framework.models.enums import ExecutionType
from pydantic import BaseModel


# Example tool schema
class CalculatorArgs(BaseModel):
    operation: str
    a: float
    b: float


# Example tool function
async def calculator_func(operation: str, a: float, b: float) -> float:
    """Simple calculator tool."""
    ops = {
        "add": lambda x, y: x + y,
        "subtract": lambda x, y: x - y,
        "multiply": lambda x, y: x * y,
        "divide": lambda x, y: x / y if y != 0 else float('inf')
    }
    return ops.get(operation, lambda x, y: 0)(a, b)


async def demo_basic_functionality():
    """Demonstrate basic working functionality."""
    print("=== Basic Functionality (Working) ===\n")
    
    # 1. Create agent
    agent = BaseAgent(name="Assistant")
    print(f"1. Created agent: {agent.name}")
    
    # 2. Create tool
    calculator = BaseTool(
        func=calculator_func,
        name="calculator",
        description="Perform calculations",
        args_schema=CalculatorArgs
    )
    print(f"2. Created tool: {calculator.name}")
    
    # 3. Register tool
    agent.add_tool(calculator)
    print("3. Registered tool with agent")
    
    # 4. Register sub-agent
    sub_agent = BaseAgent(name="Researcher")
    agent.register_agent(sub_agent)
    print("4. Registered sub-agent")
    
    # 5. Direct capability calls (these would need actual capability tools registered)
    print("\n5. Direct capability methods (async):")
    print("   - await agent.plan('Create a plan')")
    print("   - await agent.reason('Analyze this')")
    print("   - await agent.reflect('Review response')")
    print("   - await agent.search('Find information')")
    print("   - await agent.retrieve('Get data')  # alias for search")
    
    # 6. Basic execution
    print("\n6. Basic execution:")
    print("   - async for chunk in agent.run(query, conv_id, msg_id):")
    print("   - result = await agent._call('tool', **kwargs)  # internal use")


async def demo_commented_functionality():
    """Show what's temporarily disabled."""
    print("\n=== Commented Out Functionality ===\n")
    
    print("The following chaining/pipeline features are temporarily disabled:")
    print()
    print("1. AGENT CHAINING:")
    print("   # pipeline = agent.plan().call('tool').reason().reflect()")
    print("   # These methods exist but return self without building a workflow")
    print()
    print("2. WORKFLOW EXECUTION:")
    print("   # agent._workflow_steps would store chained operations")
    print("   # run() would execute the workflow if present")
    print()
    print("3. TOOL CHAINING:")
    print("   # tool_chain = tool.call('tool1').call('tool2')")
    print("   # tool._steps would store chained tool calls")
    print()
    print("4. PLACEHOLDERS:")
    print("   # .call('tool', input='$last_result')")
    print("   # Would use results from previous steps")


async def demo_production_example():
    """Show how it would work in production with services."""
    print("\n=== Production Example (with services) ===\n")
    
    print("# With full service initialization:")
    print("from core.startup import initialize_app")
    print("await initialize_app()")
    print()
    print("# Create and use agent:")
    print("agent = MyCustomAgent()")
    print("agent.add_tool(my_tool)")
    print()
    print("# Execute agent:")
    print("async for chunk in agent.run(query, conv_id, msg_id):")
    print("    if chunk.phase == ChunkType.STAGE_CONTENT:")
    print("        print(chunk.content)")
    print()
    print("# Direct capability usage:")
    print("plan = await agent.plan('Create project plan')")
    print("analysis = await agent.reason('Why did this happen?')")
    print("review = await agent.reflect('Check my response')")
    print("results = await agent.search('quantum computing')")


async def main():
    """Run all demos."""
    print("Simplified API Demo - Basic Functionality")
    print("=========================================\n")
    
    await demo_basic_functionality()
    await demo_commented_functionality()
    await demo_production_example()
    
    print("\n" + "="*50)
    print("Summary: Basic API is working. Chaining temporarily disabled.")
    print("="*50)


if __name__ == "__main__":
    asyncio.run(main()) 