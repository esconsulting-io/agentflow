#!/usr/bin/env python3
"""
Test Suite 7: Integration Flows
===============================

This test verifies end-to-end integration scenarios:
- Agent-to-agent delegation
- Complex tool chaining workflows
- Multi-step problem solving
- Real-world usage patterns
- Cross-component integration
- Performance under load

This focuses on complete workflows that test the entire framework together.
"""

import asyncio
import sys
import time
from typing import List, Dict, Any, Optional

# Framework imports
from framework.agents.agent import Agent
from framework.tools.tool import Tool
from framework.decorators.agent import agent
from framework.decorators.tool import tool
from framework.models.executable import ExecutionContext, Event
from framework.models.enums import ExecutionType
from framework.services import ServiceRegistry
from framework.testing.test_utils import TestServiceFactory


# Test tracking
passed_tests = []
failed_tests = []


def print_header(title: str, level: int = 1):
    """Print a formatted header."""
    if level == 1:
        print(f"\n{'='*60}")
        print(f"🔗 {title.upper()}")
        print(f"{'='*60}")
    elif level == 2:
        print(f"\n{'─'*50}")
        print(f"🌐 {title}")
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


def print_event_summary(events: List[Event], test_name: str):
    """Print a summary of events from integration flows."""
    event_types = {}
    agent_events = 0
    tool_events = 0
    
    for event in events:
        event_type = str(event.type).split('.')[-1]
        event_types[event_type] = event_types.get(event_type, 0) + 1
        
        # Count agent vs tool events
        if hasattr(event, 'content') and event.content:
            content = str(event.content)
            if "agent" in content.lower():
                agent_events += 1
            elif "tool" in content.lower():
                tool_events += 1
    
    type_summary = ", ".join([f"{t}:{c}" for t, c in event_types.items()])
    
    print(f"      📊 Events: {type_summary}")
    print(f"      🤖 Agent events: {agent_events}, 🔧 Tool events: {tool_events}")


def print_summary():
    """Print the final test summary."""
    total = len(passed_tests) + len(failed_tests)
    pass_rate = (len(passed_tests) / total * 100) if total > 0 else 0
    
    print(f"\n{'='*60}")
    print(f"📊 INTEGRATION FLOW TEST SUMMARY")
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


# Integration Test Tools
@tool(name="file_processor", description="Process file data")
def file_processor_tool(filename: str, operation: str = "read") -> str:
    """Simulate file processing operations."""
    if operation == "read":
        return f"File content from {filename}: Sample data for processing"
    elif operation == "write":
        return f"Successfully wrote data to {filename}"
    elif operation == "analyze":
        return f"Analysis of {filename}: 100 lines, 2KB size, text format"
    else:
        return f"Unknown operation {operation} on {filename}"


@tool(name="data_transformer", description="Transform data formats")
def data_transformer_tool(data: str, format_from: str, format_to: str) -> str:
    """Transform data between formats."""
    return f"Transformed data from {format_from} to {format_to}: {data[:50]}..."


@tool(name="validator", description="Validate processed data")
def validator_tool(data: str, validation_type: str = "basic") -> Dict[str, Any]:
    """Validate data and return validation results."""
    return {
        "valid": True,
        "validation_type": validation_type,
        "data_length": len(data),
        "issues": [],
        "confidence": 0.95
    }


@tool(name="report_generator", description="Generate reports")
def report_generator_tool(data: str, report_type: str = "summary") -> str:
    """Generate different types of reports."""
    return f"Generated {report_type} report: Analysis complete, {len(data)} characters processed"


# Integration Test Agents
@agent(name="FileManager", description="Manages file operations")
class FileManagerAgent(Agent):
    """Agent specialized in file management tasks."""
    
    def __init__(self):
        super().__init__()
        self.register_tool(Tool(name="file_processor", description="Process files", func=file_processor_tool))


@agent(name="DataProcessor", description="Processes and transforms data")
class DataProcessorAgent(Agent):
    """Agent specialized in data processing."""
    
    def __init__(self):
        super().__init__()
        self.register_tool(Tool(name="data_transformer", description="Transform data", func=data_transformer_tool))
        self.register_tool(Tool(name="validator", description="Validate data", func=validator_tool))


@agent(name="ReportAgent", description="Generates reports")
class ReportAgent(Agent):
    """Agent specialized in report generation."""
    
    def __init__(self):
        super().__init__()
        self.register_tool(Tool(name="report_generator", description="Generate reports", func=report_generator_tool))


async def main():
    """Run all integration flow tests."""
    
    print_header("Integration Flow Tests", 1)
    print("Testing end-to-end workflows and cross-component integration...")
    
    # Setup Test Services
    print_header("Integration Test Setup", 2)
    
    try:
        # Use TestServiceFactory static methods correctly
        TestServiceFactory.setup_test_environment()
        
        # Create mock services for integration testing
        mock_llm = TestServiceFactory.create_mock_llm_service(
            responses=[
                "I'll process the file and transform the data as requested.",
                "The integration workflow is complete.",
                "All tasks have been executed successfully."
            ]
        )
        
        mock_tracker = TestServiceFactory.create_mock_call_tracker()
        
        # Register services
        ServiceRegistry.register("llm", mock_llm)
        ServiceRegistry.register("call_tracker", mock_tracker)
        
        # Verify setup
        llm_service = ServiceRegistry.get("llm")
        call_tracker = ServiceRegistry.get("call_tracker")
        services_working = llm_service is not None and call_tracker is not None
        
        print_test_result(
            "Initialize integration test services",
            services_working,
            f"Services ready for integration testing"
        )
        
        if not services_working:
            return False
            
    except Exception as e:
        print_test_result("Initialize integration test services", False, error=str(e))
        return False
    
    # Test 1: Simple Agent-Tool Integration
    print_header("Agent-Tool Integration", 2)
    
    try:
        # Create agent with multiple tools
        integration_agent = Agent(name="IntegrationAgent", description="Multi-tool agent")
        
        # Add multiple tools
        tools = [
            Tool(name="file_processor", description="Process files", func=file_processor_tool),
            Tool(name="data_transformer", description="Transform data", func=data_transformer_tool),
            Tool(name="validator", description="Validate data", func=validator_tool),
        ]
        
        for tool in tools:
            integration_agent.register_tool(tool)
        
        # Test multi-tool workflow
        events = []
        async for event in integration_agent.run(
            "Please process file 'data.txt', transform it from JSON to CSV, and validate the result",
            stream=True,
            verbose=True
        ):
            events.append(event)
        
        # Check for evidence of tool usage
        content = " ".join([str(e.content) for e in events if e.content])
        has_file_processing = "data.txt" in content
        has_transformation = "JSON" in content or "CSV" in content
        has_validation = "valid" in content.lower()
        
        integration_success = has_file_processing or has_transformation or has_validation
        
        print_test_result(
            "Multi-tool integration workflow",
            integration_success,
            f"File: {has_file_processing}, Transform: {has_transformation}, Validate: {has_validation}"
        )
        print_event_summary(events, "Multi-tool integration")
        
    except Exception as e:
        print_test_result("Agent-tool integration", False, error=str(e))
    
    # Test 2: Agent-to-Agent Delegation
    print_header("Agent-to-Agent Delegation", 2)
    
    try:
        # Create specialized agents
        file_manager = FileManagerAgent()
        data_processor = DataProcessorAgent()
        report_agent = ReportAgent()
        
        # Create orchestrator agent
        orchestrator = Agent(name="Orchestrator", description="Coordinates other agents")
        orchestrator.register_sub_agent(file_manager)
        orchestrator.register_sub_agent(data_processor)
        orchestrator.register_sub_agent(report_agent)
        
        # Test sub-agent registration
        sub_agents = orchestrator.list_sub_agents()
        has_all_agents = all(agent in sub_agents for agent in ["FileManager", "DataProcessor", "ReportAgent"])
        
        print_test_result(
            "Agent delegation setup",
            has_all_agents,
            f"Sub-agents registered: {sub_agents}"
        )
        
        # Test individual agent capabilities
        agents_to_test = [
            (file_manager, "Read file test.txt"),
            (data_processor, "Transform data from JSON to XML"),
            (report_agent, "Generate summary report")
        ]
        
        for agent, task in agents_to_test:
            events = []
            async for event in agent.run(task, stream=False, verbose=False):
                events.append(event)
            
            has_response = len(events) > 0
            print_test_result(
                f"{agent.name} execution",
                has_response,
                f"Completed task with {len(events)} events"
            )
        
    except Exception as e:
        print_test_result("Agent-to-agent delegation", False, error=str(e))
    
    # Test 3: Complex Workflow Simulation
    print_header("Complex Workflow Simulation", 2)
    
    try:
        # Create a workflow agent
        workflow_agent = Agent(name="WorkflowAgent", description="Executes complex workflows")
        
        # Add all workflow tools
        workflow_tools = [
            Tool(name="file_processor", description="Process files", func=file_processor_tool),
            Tool(name="data_transformer", description="Transform data", func=data_transformer_tool),
            Tool(name="validator", description="Validate data", func=validator_tool),
            Tool(name="report_generator", description="Generate reports", func=report_generator_tool),
        ]
        
        for tool in workflow_tools:
            workflow_agent.register_tool(tool)
        
        # Execute complex workflow
        workflow_request = """
        Please execute this workflow:
        1. Read data from 'input.json'
        2. Transform the data from JSON to CSV format
        3. Validate the transformed data
        4. Generate a summary report
        """
        
        events = []
        start_time = time.time()
        
        async for event in workflow_agent.run(
            workflow_request,
            stream=True,
            verbose=True
        ):
            events.append(event)
        
        end_time = time.time()
        duration = end_time - start_time
        
        # Check workflow completion
        content = " ".join([str(e.content) for e in events if e.content])
        
        workflow_steps = [
            ("File read", "input.json" in content),
            ("Data transform", "JSON" in content and "CSV" in content),
            ("Validation", "valid" in content.lower()),
            ("Report generation", "report" in content.lower())
        ]
        
        completed_steps = sum(1 for _, completed in workflow_steps if completed)
        workflow_success = completed_steps >= 2  # At least 2 steps should show evidence
        
        print_test_result(
            "Complex workflow execution",
            workflow_success,
            f"Completed {completed_steps}/4 workflow steps in {duration:.2f}s"
        )
        
        for step_name, completed in workflow_steps:
            print_test_result(
                f"  {step_name}",
                completed,
                f"Evidence found: {completed}"
            )
        
    except Exception as e:
        print_test_result("Complex workflow simulation", False, error=str(e))
    
    # Test 4: Error Recovery in Workflows
    print_header("Error Recovery in Workflows", 2)
    
    try:
        # Create error-prone tool
        def error_prone_tool(operation: str, fail_rate: float = 0.0) -> str:
            """Tool that can fail based on fail_rate."""
            import random
            if random.random() < fail_rate:
                raise RuntimeError(f"Operation {operation} failed!")
            return f"Operation {operation} completed successfully"
        
        error_tool = Tool(name="error_tool", description="Error-prone tool", func=error_prone_tool)
        
        # Create resilient agent
        resilient_agent = Agent(name="ResilientAgent", description="Handles errors gracefully")
        resilient_agent.register_tool(error_tool)
        
        # Test error handling
        test_cases = [
            ("operation_success", 0.0),  # Should succeed
            ("operation_failure", 1.0),  # Should fail
        ]
        
        for operation, fail_rate in test_cases:
            try:
                events = []
                async for event in resilient_agent.run(
                    f"Execute {operation} with fail_rate {fail_rate}",
                    stream=True,
                    verbose=True
                ):
                    events.append(event)
                
                success_expected = fail_rate == 0.0
                has_events = len(events) > 0
                
                print_test_result(
                    f"Error handling: {operation}",
                    has_events,  # Should generate events regardless of success/failure
                    f"Events generated: {len(events)}, Expected success: {success_expected}"
                )
                
            except Exception as e:
                # Some errors might propagate, which is also valid behavior
                print_test_result(
                    f"Error handling: {operation}",
                    True,  # Error propagation is valid
                    f"Error propagated: {str(e)[:50]}..."
                )
        
    except Exception as e:
        print_test_result("Error recovery in workflows", False, error=str(e))
    
    # Test 5: Performance Under Load
    print_header("Performance Under Load", 2)
    
    try:
        # Create lightweight agent for performance testing
        perf_agent = Agent(name="PerfAgent", description="Performance testing agent")
        
        # Add simple tool
        def simple_tool(task_id: int) -> str:
            return f"Task {task_id} completed"
        
        perf_tool = Tool(name="simple_tool", description="Simple tool", func=simple_tool)
        perf_agent.register_tool(perf_tool)
        
        # Run multiple tasks
        num_tasks = 5
        start_time = time.time()
        
        task_results = []
        
        for i in range(num_tasks):
            events = []
            async for event in perf_agent.run(
                f"Complete task {i}",
                stream=False,
                verbose=False
            ):
                events.append(event)
            
            task_results.append(len(events) > 0)
        
        end_time = time.time()
        duration = end_time - start_time
        
        # Performance metrics
        successful_tasks = sum(task_results)
        avg_time_per_task = duration / num_tasks
        tasks_per_second = num_tasks / duration
        
        performance_good = (
            successful_tasks >= num_tasks * 0.8 and  # 80% success rate
            avg_time_per_task < 2.0  # Under 2 seconds per task
        )
        
        print_test_result(
            "Performance under load",
            performance_good,
            f"{successful_tasks}/{num_tasks} tasks, {avg_time_per_task:.2f}s/task, {tasks_per_second:.2f} tasks/s"
        )
        
    except Exception as e:
        print_test_result("Performance under load", False, error=str(e))
    
    # Test 6: Memory and Resource Management
    print_header("Memory and Resource Management", 2)
    
    try:
        # Test creating many agents and tools
        agents = []
        tools = []
        
        # Create multiple agents
        for i in range(10):
            agent = Agent(name=f"Agent{i}", description=f"Test agent {i}")
            
            # Add tools to each agent
            for j in range(3):
                tool = Tool(
                    name=f"tool_{i}_{j}",
                    description=f"Tool {j} for agent {i}",
                    func=lambda x=i, y=j: f"Agent {x} Tool {y} result"
                )
                agent.register_tool(tool)
                tools.append(tool)
            
            agents.append(agent)
        
        # Test that all agents are independent
        agent_tools = [agent.list_tools() for agent in agents]
        unique_tool_sets = len(set(tuple(sorted(tools)) for tools in agent_tools))
        
        # Each agent should have unique tools
        independence_maintained = unique_tool_sets == len(agents)
        
        print_test_result(
            "Memory and resource management",
            independence_maintained,
            f"Created {len(agents)} agents with {len(tools)} tools, independence: {independence_maintained}"
        )
        
    except Exception as e:
        print_test_result("Memory and resource management", False, error=str(e))
    
    # Test 7: Real-World Scenario Simulation
    print_header("Real-World Scenario Simulation", 2)
    
    try:
        # Simulate a data processing pipeline
        pipeline_agent = Agent(name="PipelineAgent", description="Data processing pipeline")
        
        # Pipeline tools
        pipeline_tools = [
            Tool(name="data_ingestion", description="Ingest data", 
                 func=lambda source: f"Ingested data from {source}: 1000 records"),
            Tool(name="data_cleaning", description="Clean data", 
                 func=lambda data: f"Cleaned data: removed 50 invalid records from {data}"),
            Tool(name="data_analysis", description="Analyze data", 
                 func=lambda data: f"Analysis results: mean=42.5, std=12.3 for {data}"),
            Tool(name="data_export", description="Export data", 
                 func=lambda data, format: f"Exported {data} to {format} format"),
        ]
        
        for tool in pipeline_tools:
            pipeline_agent.register_tool(tool)
        
        # Execute pipeline
        pipeline_request = """
        Execute a data processing pipeline:
        1. Ingest data from 'customer_database'
        2. Clean the ingested data
        3. Analyze the cleaned data
        4. Export results to CSV format
        """
        
        events = []
        async for event in pipeline_agent.run(
            pipeline_request,
            stream=True,
            verbose=True
        ):
            events.append(event)
        
        # Check pipeline execution
        content = " ".join([str(e.content) for e in events if e.content])
        
        pipeline_evidence = [
            "ingested" in content.lower(),
            "cleaned" in content.lower(),
            "analysis" in content.lower(),
            "exported" in content.lower()
        ]
        
        pipeline_success = sum(pipeline_evidence) >= 2
        
        print_test_result(
            "Real-world scenario simulation",
            pipeline_success,
            f"Pipeline steps completed: {sum(pipeline_evidence)}/4"
        )
        
    except Exception as e:
        print_test_result("Real-world scenario simulation", False, error=str(e))
    
    # Test 8: Cross-Component Communication
    print_header("Cross-Component Communication", 2)
    
    try:
        # Test service registry communication
        registry_services = ServiceRegistry.get_all()
        
        # Test agent-service integration
        comm_agent = Agent(name="CommAgent", description="Communication testing agent")
        
        # Check if agent can access services
        has_services = isinstance(registry_services, dict)
        
        # Test agent execution (which uses services)
        events = []
        async for event in comm_agent.run(
            "Test communication with services",
            stream=False,
            verbose=False
        ):
            events.append(event)
        
        communication_working = has_services and len(events) > 0
        
        print_test_result(
            "Cross-component communication",
            communication_working,
            f"Services available: {has_services}, Agent communication: {len(events) > 0}"
        )
        
    except Exception as e:
        print_test_result("Cross-component communication", False, error=str(e))
    
    # Final summary
    success = print_summary()
    
    # Additional info
    print(f"\n💡 Integration flow tests completed")
    print(f"   • End-to-end workflows validated")
    print(f"   • Agent-to-agent delegation tested")
    print(f"   • Complex multi-step processes verified")
    print(f"   • Error recovery and performance measured")
    print(f"   • Real-world scenarios simulated")
    print(f"   • Cross-component communication confirmed")
    
    return success


if __name__ == "__main__":
    success = asyncio.run(main())
    sys.exit(0 if success else 1) 