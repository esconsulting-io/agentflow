#!/usr/bin/env python3
"""
Framework Integration Test - Direct Python API Usage

This test validates the agent framework from a developer perspective by:
1. Setting up the full framework environment (ServiceRegistry, CallTracker, etc.)
2. Creating master agents with different capability configurations
3. Loading sub-agents and tools
4. Running test scenarios and capturing all streaming output
5. Saving detailed results to JSON for inspection

This helps us understand:
- How easy it is to use the framework directly
- Whether our recent tool calling and sub-agent fixes work
- How different capability combinations (planning, thinking, reflection) behave
- The complete flow of data through the system
"""

import asyncio
import json
import sys
import os
from datetime import datetime
from typing import List, Dict, Any, Optional
from pathlib import Path

# Load environment variables from .env file
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent.parent / '.env')

# Add the agent-server directory to Python path
sys.path.insert(0, str(Path(__file__).parent.parent))

# Framework imports
from framework.services import ServiceRegistry
from framework.call_tracker import CallTracker
from framework.llm_service import LLMService
from framework.base_agent import BaseAgent
from framework.decorators import agent, tool, register_agent
from framework.models import StreamChunk, ChunkType, MessageRole
from core.startup import initialize_app

# Agent imports
from agents.master_agent import MasterAgent

# Test configuration
TEST_SCENARIOS = [
    {
        "name": "hello_simple",
        "description": "Simple greeting without tool calls",
        "message": "Hello! How are you today?",
        "expected_behavior": "Should respond with a greeting, no tools called"
    },
    {
        "name": "basic_calculation",
        "description": "Simple calculation that should trigger calculator tool",
        "message": "What is 15 multiplied by 7?",
        "expected_behavior": "Should call calculator tool for multiplication"
    },
    {
        "name": "weather_request", 
        "description": "Weather request that should trigger weather tool",
        "message": "Can you tell me the weather in Sacramento, California?",
        "expected_behavior": "Should call weather tool for Sacramento"
    },
    {
        "name": "salesforce_sub_agent",
        "description": "Request that should trigger Salesforce sub-agent",
        "message": "Can you grab the first account from Salesforce for me?",
        "expected_behavior": "Should invoke SalesforceAgent sub-agent"
    },
    {
        "name": "complex_multi_tool",
        "description": "Complex request requiring multiple tool calls",
        "message": "Calculate 25 + 30, then tell me the weather in that zip code if it's a valid zip",
        "expected_behavior": "Should call calculator, then potentially weather tools"
    }
]

# Agent configuration variations to test
AGENT_CONFIGURATIONS = [
    {
        "name": "basic_agent",
        "description": "Basic agent with no advanced capabilities",
        "enable_planning": False,
        "enable_thinking": False, 
        "enable_self_reflection": False
    },
    {
        "name": "planning_agent",
        "description": "Agent with planning enabled",
        "enable_planning": True,
        "enable_thinking": False,
        "enable_self_reflection": False
    },
    {
        "name": "thinking_agent", 
        "description": "Agent with thinking enabled",
        "enable_planning": False,
        "enable_thinking": True,
        "enable_self_reflection": False
    },
    {
        "name": "reflection_agent",
        "description": "Agent with reflection enabled", 
        "enable_planning": False,
        "enable_thinking": False,
        "enable_self_reflection": True
    },
    {
        "name": "full_capabilities_agent",
        "description": "Agent with all capabilities enabled",
        "enable_planning": True,
        "enable_thinking": True,
        "enable_self_reflection": True
    }
]

class FrameworkIntegrationTester:
    def __init__(self):
        self.results = {
            "test_run": {
                "timestamp": datetime.now().isoformat(),
                "framework": "direct_python_api",
                "total_configurations": len(AGENT_CONFIGURATIONS),
                "total_scenarios": len(TEST_SCENARIOS),
                "total_tests": len(AGENT_CONFIGURATIONS) * len(TEST_SCENARIOS)
            },
            "test_results": [],
            "framework_setup": {},
            "errors": []
        }
        self.output_dir = Path(__file__).parent / "integration_output"
        self.output_dir.mkdir(exist_ok=True)
        
    async def setup_framework(self):
        """Initialize the framework environment"""
        print("🔧 Setting up framework environment...")
        
        try:
            # Initialize the application (this sets up ServiceRegistry)
            await initialize_app()
            
            # Verify services are available
            llm_service = ServiceRegistry.get('llm_service', LLMService)
            call_tracker = ServiceRegistry.get('call_tracker', CallTracker)
            
            self.results["framework_setup"] = {
                "status": "success",
                "services_initialized": [
                    "llm_service",
                    "call_tracker"
                ],
                "llm_service_type": type(llm_service).__name__,
                "call_tracker_type": type(call_tracker).__name__
            }
            
            print("✅ Framework environment ready")
            return True
            
        except Exception as e:
            error_info = {
                "type": type(e).__name__,
                "message": str(e),
                "phase": "framework_setup"
            }
            self.results["framework_setup"] = {
                "status": "failed",
                "error": error_info
            }
            self.results["errors"].append(error_info)
            print(f"❌ Framework setup failed: {e}")
            return False
    
    def create_test_agent(self, config: Dict[str, Any]) -> BaseAgent:
        """Create an agent with the specified configuration"""
        
        @agent(
            name=f"TestAgent_{config['name']}",
            description=config["description"],
            enable_planning=config["enable_planning"],
            enable_thinking=config["enable_thinking"], 
            enable_self_reflection=config["enable_self_reflection"]
        )
        class TestAgent(BaseAgent):
            pass
            
        # Create the agent instance
        agent_instance = TestAgent()
        
        # Import existing tool functions and register them to this test agent
        try:
            # Import the tool functions (these are already decorated but we can re-register them)
            from tools.calculator import add_numbers, multiply_numbers
            from tools.weather import get_weather
            
            # Register the tools to this agent by name
            # The @tool decorator creates tool instances, but we can register the same function to multiple agents
            test_tools = [
                ("test_calculator_add", add_numbers, "Adds two numbers and returns the result"),
                ("test_calculator_multiply", multiply_numbers, "Multiplies two numbers and returns the result"), 
                ("test_get_weather", get_weather, "Get weather information for a location")
            ]
            
            registered_count = 0
            for tool_name, tool_func, tool_desc in test_tools:
                # Check if the function has the tool metadata we need
                if hasattr(tool_func, '__wrapped__'):
                    # This is a decorated function, get the original
                    original_func = tool_func.__wrapped__
                else:
                    original_func = tool_func
                    
                # Register using the agent's register_tool_function method if it exists
                if hasattr(agent_instance, 'register_tool_function'):
                    agent_instance.register_tool_function(
                        func=original_func,
                        name=tool_name,
                        description=tool_desc
                    )
                    registered_count += 1
                elif hasattr(agent_instance, 'register_tool'):
                    # Fall back to BaseTool creation if register_tool_function doesn't exist
                    from framework.base_tool import BaseTool
                    tool_instance = BaseTool(
                        func=original_func, 
                        name=tool_name, 
                        description=tool_desc
                    )
                    agent_instance.register_tool(tool_instance)
                    registered_count += 1
            
            print(f"   ✅ Registered {registered_count} tools with {config['name']}")
            
        except Exception as e:
            print(f"   ⚠️  Warning: Could not register tools with {config['name']}: {e}")
            import traceback
            traceback.print_exc()
            
        return agent_instance
    
    async def run_all_tests(self):
        """Run all test scenarios with all agent configurations"""
        print(f"🚀 Starting framework integration tests at {datetime.now()}")
        print(f"📊 Testing {len(AGENT_CONFIGURATIONS)} agent configurations")
        print(f"📋 Running {len(TEST_SCENARIOS)} scenarios each")
        print(f"🎯 Total tests: {len(AGENT_CONFIGURATIONS) * len(TEST_SCENARIOS)}")
        print("=" * 80)
        
        # Setup framework
        if not await self.setup_framework():
            print("💥 Cannot proceed without framework setup")
            return
            
        # Run tests for each configuration
        for config_idx, agent_config in enumerate(AGENT_CONFIGURATIONS, 1):
            print(f"\n🤖 Configuration {config_idx}/{len(AGENT_CONFIGURATIONS)}: {agent_config['name']}")
            print(f"   📝 Description: {agent_config['description']}")
            print(f"   ⚙️  Capabilities: P={agent_config['enable_planning']}, T={agent_config['enable_thinking']}, R={agent_config['enable_self_reflection']}")
            
            try:
                # Create agent with this configuration
                agent = self.create_test_agent(agent_config)
                
                # Run all scenarios with this agent
                for scenario_idx, scenario in enumerate(TEST_SCENARIOS, 1):
                    print(f"\n   📋 Scenario {scenario_idx}/{len(TEST_SCENARIOS)}: {scenario['name']}")
                    print(f"      💬 Message: '{scenario['message']}'")
                    
                    await self.test_scenario(agent, agent_config, scenario)
                    
            except Exception as e:
                error_info = {
                    "type": type(e).__name__,
                    "message": str(e),
                    "phase": f"agent_creation_{agent_config['name']}"
                }
                self.results["errors"].append(error_info)
                print(f"      ❌ Failed to create/test agent: {e}")
        
        # Save results
        await self.save_results()
        print(f"\n🎉 All tests completed!")
        print(f"📁 Results saved to: {self.output_dir}")
        
    async def test_scenario(self, agent: BaseAgent, agent_config: Dict[str, Any], scenario: Dict[str, Any]):
        """Test a single scenario with a specific agent configuration"""
        
        test_result = {
            "agent_config": agent_config,
            "scenario": scenario,
            "timestamp": datetime.now().isoformat(),
            "chunks": [],
            "chunk_count": 0,
            "duration_seconds": None,
            "error": None,
            "summary": {
                "tool_calls": [],
                "sub_agents_invoked": [],
                "chunk_types": {},
                "final_response": None
            }
        }
        
        start_time = datetime.now()
        
        try:
            # Set up chunk capture
            captured_chunks = []
            
            async def capture_chunk(chunk: StreamChunk):
                chunk_data = {
                    "timestamp": datetime.now().isoformat(),
                    "type": chunk.type.value if hasattr(chunk.type, 'value') else str(chunk.type),
                    "role": chunk.role.value if hasattr(chunk.role, 'value') else str(chunk.role),
                    "content": chunk.content,
                    "agent_name": chunk.agent_name,
                    "tool_name": getattr(chunk, 'tool_name', None),
                    "result": getattr(chunk, 'result', None),
                    "error": getattr(chunk, 'error', None),
                    "call_id": chunk.call_id,
                    "parent_call_id": chunk.parent_call_id,
                    "execution_level": chunk.execution_level.value if hasattr(chunk.execution_level, 'value') else str(chunk.execution_level) if chunk.execution_level else None
                }
                captured_chunks.append(chunk_data)
                
            # Set the stream handler
            agent.set_stream_handler(capture_chunk)
            
            # Generate unique IDs for this test
            conversation_id = f"test_{agent_config['name']}_{scenario['name']}_{int(datetime.now().timestamp())}"
            message_id = f"msg_{int(datetime.now().timestamp())}"
            
            # Run the agent
            final_response_content = []
            async for chunk in agent.run(
                message=scenario["message"],
                conversation_id=conversation_id,
                message_id=message_id,
                history=[]
            ):
                # Collect final response content
                if chunk.type == ChunkType.CONTENT and chunk.role == MessageRole.ASSISTANT:
                    if chunk.content:
                        final_response_content.append(chunk.content)
            
            # Calculate duration
            duration = (datetime.now() - start_time).total_seconds()
            test_result["duration_seconds"] = duration
            
            # Process captured chunks
            test_result["chunks"] = captured_chunks
            test_result["chunk_count"] = len(captured_chunks)
            
            # Analyze chunks for summary
            chunk_types = {}
            tool_calls = []
            sub_agents = []
            
            for chunk in captured_chunks:
                chunk_type = chunk["type"]
                chunk_types[chunk_type] = chunk_types.get(chunk_type, 0) + 1
                
                if chunk_type == "TOOL_START" and chunk["tool_name"]:
                    tool_calls.append(chunk["tool_name"])
                    
                if chunk["agent_name"] and chunk["agent_name"] != agent.name:
                    if chunk["agent_name"] not in sub_agents:
                        sub_agents.append(chunk["agent_name"])
            
            test_result["summary"]["chunk_types"] = chunk_types
            test_result["summary"]["tool_calls"] = tool_calls
            test_result["summary"]["sub_agents_invoked"] = sub_agents
            test_result["summary"]["final_response"] = "".join(final_response_content)
            
            print(f"      ✅ Completed in {duration:.2f}s, {len(captured_chunks)} chunks")
            print(f"         🔧 Tools: {tool_calls}")
            print(f"         🤖 Sub-agents: {sub_agents}")
            
        except Exception as e:
            duration = (datetime.now() - start_time).total_seconds()
            test_result["duration_seconds"] = duration
            test_result["error"] = {
                "type": type(e).__name__,
                "message": str(e)
            }
            print(f"      ❌ Failed in {duration:.2f}s: {e}")
        
        self.results["test_results"].append(test_result)
    
    async def save_results(self):
        """Save all test results to JSON files"""
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        
        # Save main results file
        main_file = self.output_dir / f"framework_integration_results_{timestamp}.json"
        with open(main_file, 'w', encoding='utf-8') as f:
            json.dump(self.results, f, indent=2, ensure_ascii=False)
        
        # Save summary file
        summary = self.generate_summary()
        summary_file = self.output_dir / f"framework_integration_summary_{timestamp}.json"
        with open(summary_file, 'w', encoding='utf-8') as f:
            json.dump(summary, f, indent=2, ensure_ascii=False)
            
        # Save individual agent configuration results
        for agent_config in AGENT_CONFIGURATIONS:
            agent_results = [r for r in self.results["test_results"] if r["agent_config"]["name"] == agent_config["name"]]
            if agent_results:
                agent_file = self.output_dir / f"agent_{agent_config['name']}_results_{timestamp}.json"
                with open(agent_file, 'w', encoding='utf-8') as f:
                    json.dump({
                        "agent_config": agent_config,
                        "results": agent_results,
                        "summary": self.summarize_agent_results(agent_results)
                    }, f, indent=2, ensure_ascii=False)
        
        print(f"📄 Main results: {main_file}")
        print(f"📊 Summary: {summary_file}")
        print(f"📁 Individual agent results: {self.output_dir}")
    
    def generate_summary(self) -> Dict[str, Any]:
        """Generate a summary of all test results"""
        total_tests = len(self.results["test_results"])
        successful_tests = len([r for r in self.results["test_results"] if not r.get("error")])
        failed_tests = total_tests - successful_tests
        
        # Calculate average durations by agent type
        duration_by_config = {}
        for config in AGENT_CONFIGURATIONS:
            config_results = [r for r in self.results["test_results"] if r["agent_config"]["name"] == config["name"]]
            durations = [r["duration_seconds"] for r in config_results if r.get("duration_seconds")]
            duration_by_config[config["name"]] = {
                "avg_duration": sum(durations) / len(durations) if durations else 0,
                "min_duration": min(durations) if durations else 0,
                "max_duration": max(durations) if durations else 0,
                "test_count": len(config_results)
            }
        
        # Analyze tool usage
        all_tools = []
        all_sub_agents = []
        for result in self.results["test_results"]:
            all_tools.extend(result["summary"]["tool_calls"])
            all_sub_agents.extend(result["summary"]["sub_agents_invoked"])
        
        tool_usage = {}
        for tool in all_tools:
            tool_usage[tool] = tool_usage.get(tool, 0) + 1
            
        sub_agent_usage = {}
        for sub_agent in all_sub_agents:
            sub_agent_usage[sub_agent] = sub_agent_usage.get(sub_agent, 0) + 1
        
        return {
            "overview": {
                "total_tests": total_tests,
                "successful_tests": successful_tests,
                "failed_tests": failed_tests,
                "success_rate": (successful_tests / total_tests * 100) if total_tests > 0 else 0
            },
            "performance": {
                "duration_by_agent_config": duration_by_config
            },
            "usage_analysis": {
                "tool_usage": tool_usage,
                "sub_agent_usage": sub_agent_usage
            },
            "errors": self.results["errors"],
            "capabilities_impact": self.analyze_capabilities_impact()
        }
    
    def analyze_capabilities_impact(self) -> Dict[str, Any]:
        """Analyze how different capabilities affect performance and behavior"""
        impact_analysis = {}
        
        for config in AGENT_CONFIGURATIONS:
            config_results = [r for r in self.results["test_results"] if r["agent_config"]["name"] == config["name"]]
            
            if config_results:
                avg_duration = sum(r["duration_seconds"] for r in config_results if r.get("duration_seconds")) / len(config_results)
                avg_chunks = sum(r["chunk_count"] for r in config_results) / len(config_results)
                
                # Count unique chunk types across all tests for this config
                all_chunk_types = set()
                for result in config_results:
                    all_chunk_types.update(result["summary"]["chunk_types"].keys())
                
                impact_analysis[config["name"]] = {
                    "capabilities": {
                        "planning": config["enable_planning"],
                        "thinking": config["enable_thinking"], 
                        "reflection": config["enable_self_reflection"]
                    },
                    "performance": {
                        "avg_duration": avg_duration,
                        "avg_chunks": avg_chunks
                    },
                    "chunk_types_used": list(all_chunk_types),
                    "complexity_score": len(all_chunk_types)  # More chunk types = more complex behavior
                }
        
        return impact_analysis
    
    def summarize_agent_results(self, agent_results: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Summarize results for a specific agent configuration"""
        if not agent_results:
            return {}
            
        successful = [r for r in agent_results if not r.get("error")]
        failed = [r for r in agent_results if r.get("error")]
        
        return {
            "total_tests": len(agent_results),
            "successful": len(successful),
            "failed": len(failed),
            "avg_duration": sum(r["duration_seconds"] for r in successful if r.get("duration_seconds")) / len(successful) if successful else 0,
            "avg_chunks": sum(r["chunk_count"] for r in successful) / len(successful) if successful else 0,
            "scenarios_tested": [r["scenario"]["name"] for r in agent_results],
            "errors": [r["error"] for r in failed]
        }

async def main():
    """Main test runner"""
    print("🧪 Framework Integration Test Suite (Direct Python API)")
    print(f"📅 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("🎯 Testing the agent framework from a developer perspective")
    
    tester = FrameworkIntegrationTester()
    await tester.run_all_tests()
    
    print("\n📊 Final Summary:")
    if tester.results.get("test_results"):
        total = len(tester.results["test_results"])
        successful = len([r for r in tester.results["test_results"] if not r.get("error")])
        print(f"   ✅ Successful: {successful}/{total}")
        print(f"   ❌ Failed: {total - successful}/{total}")
        
        if tester.results["errors"]:
            print(f"   🚨 Framework errors: {len(tester.results['errors'])}")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n⏹️  Test interrupted by user")
        sys.exit(1)
    except Exception as e:
        print(f"\n💥 Test runner failed: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1) 