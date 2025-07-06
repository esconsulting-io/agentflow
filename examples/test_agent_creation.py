#!/usr/bin/env python3
"""
Test Suite 1: Agent Creation and Framework Components
====================================================

This test verifies that all framework components can be created properly:
- Basic Agent creation
- Tool creation and registration
- Agent decorators
- Service availability checking
- Framework architecture validation

This does NOT test actual execution - just creation and setup.
"""

import asyncio
import sys
from typing import List

# Framework imports
from framework.agents.agent import Agent
from framework.tools.tool import Tool
from framework.decorators.agent import agent
from framework.models.executable import ExecutionContext
from framework.models.enums import ExecutionType
from framework.services import ServiceRegistry


# Test tracking
passed_tests = []
failed_tests = []


def print_header(title: str, level: int = 1):
    """Print a formatted header."""
    if level == 1:
        print(f"\n{'='*60}")
        print(f"🧪 {title.upper()}")
        print(f"{'='*60}")
    elif level == 2:
        print(f"\n{'─'*50}")
        print(f"📋 {title}")
        print(f"{'─'*50}")
    else:
        print(f"\n🔸 {title}")


def print_test_result(test_name: str, success: bool, details: str = "", error: str = ""):
    """Print a formatted test result."""
    status = "✅ PASS" if success else "❌ FAIL"
    print(f"  {status} {test_name}")
    
    if details:
        print(f"      💡 {details}")
    
    if error:
        print(f"      ⚠️  {error}")
    
    if success:
        passed_tests.append(test_name)
    else:
        failed_tests.append(test_name)


def print_summary():
    """Print the final test summary."""
    total = len(passed_tests) + len(failed_tests)
    pass_rate = (len(passed_tests) / total * 100) if total > 0 else 0
    
    print(f"\n{'='*60}")
    print(f"📊 TEST SUMMARY")
    print(f"{'='*60}")
    print(f"Total Tests: {total}")
    print(f"✅ Passed: {len(passed_tests)}")
    print(f"❌ Failed: {len(failed_tests)}")
    print(f"📈 Pass Rate: {pass_rate:.1f}%")
    
    if failed_tests:
        print(f"\n❌ Failed Tests:")
        for test in failed_tests:
            print(f"  • {test}")
    
    print(f"\n{'='*60}")
    return len(failed_tests) == 0


# Test decorated agent class
@agent(name="TestDecoratedAgent", description="A test agent with decorator")
class TestDecoratedAgent(Agent):
    """Test agent for decorator testing."""
    pass


async def main():
    """Run all agent creation tests."""
    
    print_header("Agent Framework Creation Tests", 1)
    print("Testing that all framework components can be created properly...")
    
    # Test 1: Basic Agent Creation
    print_header("Basic Agent Creation", 2)
    
    try:
        agent = Agent(name="TestAgent", description="A test agent")
        print_test_result(
            "Create basic Agent", 
            True, 
            f"Name: {agent.name}, Role: {agent.role}, Icon: {agent.icon}"
        )
    except Exception as e:
        print_test_result("Create basic Agent", False, error=str(e))
    
    try:
        agent_with_config = Agent(
            name="ConfigAgent",
            description="Agent with custom config",
            icon="gear",
            llm_config={"model": "gpt-4", "temperature": 0.5}
        )
        print_test_result(
            "Create Agent with custom config",
            True,
            f"LLM Model: {agent_with_config.llm_config['model']}"
        )
    except Exception as e:
        print_test_result("Create Agent with custom config", False, error=str(e))
    
    # Test 2: Tool Creation
    print_header("Tool Creation and Registration", 2)
    
    try:
        def simple_tool():
            """A simple test tool."""
            return "Hello from tool!"
        
        tool = Tool(name="simple_tool", description="A test tool", func=simple_tool)
        print_test_result(
            "Create basic Tool",
            True,
            f"Name: {tool.name}, Role: {tool.role}, Icon: {tool.icon}"
        )
    except Exception as e:
        print_test_result("Create basic Tool", False, error=str(e))
    
    try:
        def parameterized_tool(x: int, y: int, operation: str = "add") -> str:
            """A tool with parameters."""
            if operation == "add":
                return f"{x} + {y} = {x + y}"
            elif operation == "multiply":
                return f"{x} × {y} = {x * y}"
            return "Unknown operation"
        
        param_tool = Tool(
            name="calculator",
            description="Calculator tool with parameters",
            func=parameterized_tool
        )
        print_test_result(
            "Create parameterized Tool",
            True,
            f"Function signature detected: {param_tool.func.__annotations__}"
        )
    except Exception as e:
        print_test_result("Create parameterized Tool", False, error=str(e))
    
    try:
        test_agent = Agent(name="ToolTestAgent", description="Agent for tool testing")
        test_agent.register_tool(tool)
        test_agent.register_tool(param_tool)
        
        tools = test_agent.list_tools()
        print_test_result(
            "Register tools with Agent",
            len(tools) == 2,
            f"Registered tools: {tools}"
        )
    except Exception as e:
        print_test_result("Register tools with Agent", False, error=str(e))
    
    # Test 3: Agent Decorator
    print_header("Agent Decorator Testing", 2)
    
    try:
        decorated_agent = TestDecoratedAgent()
        print_test_result(
            "Create @agent decorated class",
            decorated_agent.name == "TestDecoratedAgent",
            f"Name from decorator: {decorated_agent.name}"
        )
    except Exception as e:
        print_test_result("Create @agent decorated class", False, error=str(e))
    
    try:
        config = decorated_agent.config
        print_test_result(
            "Access decorator configuration",
            config.name == "TestDecoratedAgent",
            f"Config: {config.description}"
        )
    except Exception as e:
        print_test_result("Access decorator configuration", False, error=str(e))
    
    # Test 4: Sub-agent Registration
    print_header("Sub-agent Management", 2)
    
    try:
        parent_agent = Agent(name="ParentAgent", description="Parent agent")
        sub_agent = Agent(name="SubAgent", description="Sub agent")
        
        parent_agent.register_sub_agent(sub_agent)
        sub_agents = parent_agent.list_sub_agents()
        
        print_test_result(
            "Register sub-agent",
            "SubAgent" in sub_agents,
            f"Sub-agents: {sub_agents}"
        )
    except Exception as e:
        print_test_result("Register sub-agent", False, error=str(e))
    
    # Test 5: ExecutionContext Creation
    print_header("Execution Context", 2)
    
    try:
        context = ExecutionContext(
            call_id="test_call",
            parent_call_id=None,
            root_call_id="test_root",
            conversation_id="test_conv",
            message_id="test_msg",
            stream=True,
            verbose=True
        )
        print_test_result(
            "Create ExecutionContext",
            context.call_id == "test_call",
            f"Stream: {context.stream}, Verbose: {context.verbose}"
        )
    except Exception as e:
        print_test_result("Create ExecutionContext", False, error=str(e))
    
    # Test 6: Service Registry Operations
    print_header("Service Registry", 2)
    
    try:
        # Test service registry operations without requiring actual services
        registry_services = ServiceRegistry.get_all()
        print_test_result(
            "Access ServiceRegistry",
            isinstance(registry_services, dict),
            f"Current services: {list(registry_services.keys())}"
        )
    except Exception as e:
        print_test_result("Access ServiceRegistry", False, error=str(e))
    
    try:
        # Test has() method
        has_llm = ServiceRegistry.has('llm_service')
        print_test_result(
            "Check service availability",
            isinstance(has_llm, bool),
            f"LLM service available: {has_llm}"
        )
    except Exception as e:
        print_test_result("Check service availability", False, error=str(e))
    
    # Test 7: Framework Architecture Validation
    print_header("Framework Architecture", 2)
    
    try:
        arch_agent = Agent(name="ArchAgent", description="Architecture validation agent")
        
        # Test all the architectural improvements
        validations = [
            ("Agent role", arch_agent.role == ExecutionType.AGENT),
            ("Icon system", arch_agent.icon is not None),
            ("Tool manager", hasattr(arch_agent, 'tool_manager')),
            ("Configuration", hasattr(arch_agent, 'config')),
            ("LLM config access", hasattr(arch_agent, 'llm_config')),
        ]
        
        all_valid = all(valid for _, valid in validations)
        details = ", ".join([name for name, valid in validations if valid])
        
        print_test_result(
            "Framework architecture validation",
            all_valid,
            f"Valid components: {details}"
        )
    except Exception as e:
        print_test_result("Framework architecture validation", False, error=str(e))
    
    # Test 8: Error Handling
    print_header("Error Handling", 2)
    
    try:
        # Test duplicate tool registration
        error_agent = Agent(name="ErrorAgent", description="Error testing agent")
        duplicate_tool = Tool(name="duplicate", description="Test tool", func=lambda: "test")
        
        error_agent.register_tool(duplicate_tool)
        
        # This should raise an error
        try:
            error_agent.register_tool(duplicate_tool)
            print_test_result("Duplicate tool registration prevention", False, 
                            error="Should have prevented duplicate registration")
        except ValueError:
            print_test_result("Duplicate tool registration prevention", True,
                            "Correctly prevented duplicate tool registration")
    except Exception as e:
        print_test_result("Duplicate tool registration prevention", False, error=str(e))
    
    # Test 9: Memory Management
    print_header("Memory and Threading", 2)
    
    try:
        # Test that agents don't share state
        agent1 = Agent(name="Agent1", description="First agent")
        agent2 = Agent(name="Agent2", description="Second agent")
        
        tool1 = Tool(name="tool1", description="Tool 1", func=lambda: "1")
        tool2 = Tool(name="tool2", description="Tool 2", func=lambda: "2")
        
        agent1.register_tool(tool1)
        agent2.register_tool(tool2)
        
        agent1_tools = agent1.list_tools()
        agent2_tools = agent2.list_tools()
        
        isolated = agent1_tools != agent2_tools and len(agent1_tools) == 1 and len(agent2_tools) == 1
        
        print_test_result(
            "Agent state isolation",
            isolated,
            f"Agent1 tools: {agent1_tools}, Agent2 tools: {agent2_tools}"
        )
    except Exception as e:
        print_test_result("Agent state isolation", False, error=str(e))
    
    # Final summary
    success = print_summary()
    return success


if __name__ == "__main__":
    success = asyncio.run(main())
    sys.exit(0 if success else 1) 