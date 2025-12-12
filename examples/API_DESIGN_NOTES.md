# AgentFlow SDK - API Design Notes

Observations and recommendations from writing the examples.

## What Works Well

### 1. Clean Object Model
The `Agent` and `Tool` classes provide a clear, intuitive interface:
```python
agent = await Agent.create(name="MyAgent", system_prompt="...")
tool = await agent.register_tool(name="calc", ...)
response = await agent.chat("Hello")
```

### 2. Fluent Method Chaining
Methods return `self` allowing chaining:
```python
await agent.update(enable_planning=True)
await tool.set_approval(enabled=True)
```

### 3. Sensible Defaults
Most parameters are optional with good defaults, making simple cases simple:
```python
# Minimal agent creation
agent = await Agent.create(name="MyAgent", system_prompt="...")
```

### 4. Dual Access Patterns
Both direct and parent-based creation work:
```python
# Via parent
tool = await agent.register_tool(name="calc", ...)

# Direct
tool = await Tool.create(agent_id=agent.id, name="calc", ...)
```

---

## Potential Improvements

### 1. Property Setters Don't Auto-Save

**Current behavior:**
```python
agent.system_prompt = "New prompt"  # Only changes local state
await agent.save()                   # Must explicitly save
```

**Alternative consideration:**
```python
await agent.set_system_prompt("New prompt")  # Saves immediately
```

**Recommendation:** Keep current behavior. Explicit is better than implicit, and batching updates is more efficient.

---

### 2. Tool Registration to Multiple Agents

**Current:** Tools are created for a single agent. To share a tool, you must create it multiple times.

**Potential improvement:**
```python
# Register same tool with multiple agents
tool = await Tool.create(...)
await tool.register_with(agent1)
await tool.register_with(agent2)

# Or at creation time
tool = await Tool.create(
    name="shared_tool",
    agent_ids=[agent1.id, agent2.id],  # Multiple agents
    ...
)
```

**Recommendation:** Add `register_with()` method for sharing tools.

---

### 3. Conversation Management

**Current:** Conversation ID is passed manually to each call.

**Potential improvement:**
```python
# Create a conversation context
conv = await agent.start_conversation()
await conv.send("Hello")
await conv.send("Follow up")
history = await conv.get_history()
```

**Recommendation:** Consider adding a `Conversation` class for cleaner multi-turn handling.

---

### 4. Bulk Operations

**Current:** Must loop for bulk operations.

```python
for agent in agents:
    await agent.delete()
```

**Potential improvement:**
```python
await Agent.delete_many([a.id for a in agents])
await Agent.update_many(ids, {"enable_planning": True})
```

**Recommendation:** Add bulk operations for efficiency with many agents.

---

### 5. Agent Templates / Presets

**Current:** Must specify all config each time.

**Potential improvement:**
```python
# Define a template
template = AgentTemplate(
    system_prompt="...",
    llm_config={...},
    enable_planning=True,
)

# Create agents from template
agent1 = await Agent.create_from_template("Agent1", template)
agent2 = await Agent.create_from_template("Agent2", template)
```

**Recommendation:** Consider templates for common agent patterns.

---

### 6. Sync Wrappers

**Current:** All methods are async.

**Potential improvement for notebooks/scripts:**
```python
# Sync wrapper for convenience
from agentflow.sync import Agent

agent = Agent.create(...)  # Blocks until complete
response = agent.chat("Hello")  # Blocks until complete
```

**Recommendation:** Add optional sync wrappers for simpler scripting.

---

### 7. Context Managers

**Current:** Must manually clean up.

**Potential improvement:**
```python
async with Agent.create(name="TempAgent", ...) as agent:
    response = await agent.chat("Hello")
# Agent automatically deleted when exiting context
```

**Recommendation:** Add context manager support for temporary agents.

---

### 8. Error Messages

**Current:** HTTP errors may not be user-friendly.

**Recommendation:** Wrap API errors in SDK-specific exceptions with clear messages:
```python
class AgentNotFoundError(AgentFlowError):
    pass

class ToolValidationError(AgentFlowError):
    pass
```

---

## Summary of Recommendations

| Priority | Improvement | Effort |
|----------|-------------|--------|
| High | Better error messages | Low |
| High | Context manager support | Low |
| Medium | Conversation class | Medium |
| Medium | Sync wrappers | Medium |
| Low | Tool sharing across agents | Medium |
| Low | Bulk operations | Medium |
| Low | Agent templates | High |

---

## Current API Reference

### Quick Access Functions
```python
# Chat with default agent (MasterAgent)
await af.chat("Hello!")

# Chat with specific agent
await af.chat("Hello!", agent="MeetingsAgent")

# Get typed response
await af.chat("Analyze this", response_model=MyModel)
```

### Agent
```python
# Class methods
Agent.create(name, system_prompt, ...) -> Agent
Agent.get(id_or_name) -> Agent
Agent.list(limit, offset) -> list[Agent]

# Instance methods
agent.update(**kwargs) -> Agent
agent.save() -> Agent
agent.delete() -> bool
agent.run(message, stream=False, response_model=None) -> str | T | AsyncGenerator
agent.chat(message, stream=False, response_model=None) -> str | T | AsyncGenerator

# Tool management (accepts functions or explicit params)
agent.register_tool(my_function) -> Tool  # NEW: pass function directly
agent.register_tool(name, function_code=...) -> Tool  # explicit params
agent.get_tool(name) -> Tool
agent.list_tools() -> list[Tool]
agent.unregister_tool(name) -> bool

# Sub-agent management
agent.create_sub_agent(name, ...) -> Agent
agent.list_sub_agents() -> list[Agent]
```

### Tool
```python
# Class methods
Tool.create(agent_id, name, ...) -> Tool
Tool.get(agent_id, name) -> Tool
Tool.list(agent_id) -> list[Tool]
Tool.list_all() -> list[Tool]  # All tools globally

# Instance methods
tool.update(**kwargs) -> Tool
tool.set_approval(enabled, timeout) -> Tool
tool.execute(arguments) -> dict
tool.delete() -> bool
```

### Knowledge Base Management
```python
# Agent KB methods
agent.register_knowledge_base(kb_or_name) -> Agent
agent.unregister_knowledge_base(kb_or_name) -> Agent
agent.list_knowledge_bases() -> list[KnowledgeBase]
agent.search_knowledge_base(kb_name, query) -> list[dict]
```

### KnowledgeBase
```python
# Class methods
KnowledgeBase.create(name, url=...) -> KnowledgeBase  # Create from URL
KnowledgeBase.create_from_url(name, url) -> KnowledgeBase
KnowledgeBase.get(id_or_name) -> KnowledgeBase
KnowledgeBase.list() -> list[KnowledgeBase]

# Instance methods
kb.search(query, limit=10, search_type="hybrid") -> list[SearchResult]
kb.update(**kwargs) -> KnowledgeBase
kb.refresh() -> dict
kb.get_files() -> list[dict]
kb.get_documents() -> list[dict]
kb.get_summary() -> dict
kb.get_stats() -> dict
kb.delete() -> bool
kb.delete_document(document_id) -> bool

# Alias
af.KB = af.KnowledgeBase  # Short form
```

### Client
```python
af.Client(endpoint, token, timeout)  # Initialize global client
```

### Typed Responses (Pydantic)
```python
from pydantic import BaseModel

class Analysis(BaseModel):
    sentiment: str
    confidence: float

result = await agent.chat("Analyze: Great!", response_model=Analysis)
print(result.sentiment)  # Typed access!
```

