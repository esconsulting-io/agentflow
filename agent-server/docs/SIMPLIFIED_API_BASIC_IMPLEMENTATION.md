# Simplified API - Basic Implementation

## Overview

As requested, all chaining/pipeline functionality has been commented out. The basic simplified API is now fully implemented and working.

## Working Features

### 1. Agent Creation and Usage
```python
# Create agent
agent = BaseAgent(name="Assistant")

# Execute agent (with services initialized)
async for chunk in agent.run(query, conv_id, msg_id):
    process_chunk(chunk)
```

### 2. Tool Management
```python
# Create tool
tool = BaseTool(
    func=my_func,
    name="my_tool",
    description="Tool description",
    args_schema=MySchema
)

# Register tool
agent.add_tool(tool)  # or agent.register_tool(tool)

# List tools
tools = agent.list_tools()
```

### 3. Sub-Agent Registration
```python
# Create sub-agent
sub_agent = BaseAgent(name="Specialist")

# Register with master
master_agent.register_agent(sub_agent)

# Sub-agent is wrapped as a tool and available for use
```

### 4. Direct Capability Methods
```python
# All capability methods are async and return results directly
plan = await agent.plan("Create a project plan")
analysis = await agent.reason("Analyze this situation")
review = await agent.reflect("Review my response")
results = await agent.search("quantum computing")
data = await agent.retrieve("fetch data")
```

### 5. Internal Tool Execution
```python
# For use inside agent implementations
result = await self._call("tool_name", param1="value1", param2="value2")
```

## Example Usage

```python
# Basic usage without chaining
from framework.agents.base_agent import BaseAgent
from framework.tools.base_tool import BaseTool

# Create agent
agent = BaseAgent(name="Assistant")

# Add tools
agent.add_tool(my_tool)

# Register sub-agents
agent.register_agent(sub_agent)

# With services initialized, execute:
async for chunk in agent.run("Help me", conv_id, msg_id):
    print(chunk.content)

# Direct capability usage:
plan = await agent.plan("Create a plan")
```

## Next Steps

When ready to re-enable chaining:
1. Uncomment `_workflow_steps` in BaseAgent.__init__
2. Uncomment workflow execution in run()
3. Uncomment _execute_workflow_steps()
4. Uncomment chaining methods (keep them returning self)
5. Uncomment tool._steps and _execute_chain()
6. Add proper tests for workflow execution

The foundation is solid and all basic functionality works as expected. 