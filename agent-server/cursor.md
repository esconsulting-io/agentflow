Migration Plan: Move from MCP to Internal Agentic Framework
Background
We currently have a Python 3.11 codebase that uses:

pydantic for schemas and tool input validation.

openai for API calls (function calling, streaming output supported).

asyncio for concurrency.

fastapi to expose the master agent to the frontend.

fastmcp to handle automatic tool registration (MCP layer).

Today:

All tools register globally into one MCP server.

Tools use a @tool decorator that supports tags and groups.

Frontend displays tools by tool group.

Problem / Motivation
We want to remove MCP (but keep FastAPI) and replace it with a cleaner, internal agentic framework.

Key goals:

Full modularity: agents, sub-agents, tools are all modular and declarative.

Simple developer experience: write a tool or sub-agent, decorate it, done.

Preserve tags and groups for each tool.

Maintain streaming and non-streaming output.

Preserve Pydantic tool input validation.

Preserve maintaining conversation history and streaming support

Preserve ability to execute tool calls in parallel and serially

Enable hierarchical listing for the frontend (master agent → sub-agents → tools).

Add automatic retries on tool failure (default 1 retry).

Add structured error reporting via Pydantic models.

Keep FastAPI as the serving layer to the frontend.

Target State Overview
@tool: Decorates a function to register it with an agent or sub-agent. Supports tags, groups, and preserves Pydantic validation.

@agent: Decorates a class to convert it into a sub-agent.

Sets custom system prompt.

Sets custom LLM model configuration (temperature, model name, etc.).

Prepares an independent tool registry.

@register_agent(master_agent): Registers the sub-agent instance to the master agent as a callable tool.

BaseAgent: Each agent (master or sub) has:

Local registry of BaseTool instances.

list_tools() returns only local tools or sub-agents (not nested internals).

call_tool(tool_name, inputs) executes tools or sub-agents.

Structured error handling built-in.

BaseTool:

Wraps callable tool functions.

Validates inputs with Pydantic schemas.

Handles automatic retry on failures (default 1 retry).

Returns structured error objects on final failure.

Key Behavior to Preserve
✅ Tool tags (tags: List[str]) and tool groups (group: str).

✅ Streaming and non-streaming output.

✅ Pydantic validation of tool inputs.

✅ Automatic retry once on tool failure.

✅ Structured error reporting with ToolError model.

✅ Hierarchical listing (master agent stays shallow, sub-agents manage their own details).

Steps to Implement
 Remove MCP (fastmcp) code.

 Keep FastAPI server.

 Delete MCP-specific decorators and global registries.

 Create BaseTool class:

Validates inputs via Pydantic.

Handles retries.

Handles error wrapping.

 Create ToolError Pydantic model for structured errors.

 Create BaseAgent class:

Local tools: Dict[str, BaseTool] registry.

register_tool(func, tags=None, group=None) method.

list_tools() (shallow).

call_tool(tool_name, inputs) async method.

 Create @tool(agent=..., tags=..., group=...) decorator.

 Create @agent(name=..., system_prompt=..., temperature=..., llm_config=...) decorator.

 Create @register_agent(master_agent) decorator.

 Update master agent to use stacked decorators on sub-agent classes.

 Ensure sub-agent instances automatically register themselves to the master agent.

 Implement full system testing of new framework.

Checklist
 ✅ MCP fully removed.
 ✅ FastAPI server remains operational.
 ✅ BaseTool created.
 ✅ ToolError model created.
 ✅ BaseAgent created.
 ✅ @tool, @agent, @register_agent decorators created.
 ✅ Master agent refactored to new pattern.
 ✅ Sub-agents refactored to new pattern (SalesforceAgent example).
 ✅ Tags and groups properly captured per tool.
 ✅ Streaming and non-streaming support validated.
 ✅ Automatic retry logic validated.
 ✅ Structured error reporting validated.
 ✅ list_tools() supports frontend drilldown.
 ✅ Full regression testing (plus new tests).

Notes
Tools should be async whenever possible.

Pydantic models should be used for input validation and error structuring.

Error propagation should allow agents to adjust their strategies dynamically after tool failure.

Streaming outputs must propagate through agents/tools consistently.

list_tools() should NOT recursively explode into sub-agent internals — keep hierarchy shallow.