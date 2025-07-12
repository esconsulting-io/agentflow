# API Consistency Proposal: UUID-Based Resource Identification

## Problem Statement

Current API endpoints use inconsistent identification patterns:
- **Agents**: `{agent_id}` (UUID) ✅
- **Knowledge Bases**: `{kb_id}` (UUID) ✅  
- **Tools**: `{tool_name}` (string) ❌
- **Sub-agents**: `{subagent_name}` (string) ❌

This creates problems:
1. **Non-unique identifiers** in nested hierarchies
2. **Path ambiguity** when resources are shared
3. **Inconsistent API patterns** for developers

## Architecture Reality

### Sub-agents Can Be Nested
```
MasterAgent (UUID: abc123)
├── DataProcessor (UUID: def456)
│   └── ValidationAgent (UUID: ghi789)
└── ReportGenerator (UUID: jkl012)
    └── ValidationAgent (UUID: mno345)  # Different instance!
```

### Tools Can Be Shared
```python
calculator_tool = Tool(name="calculator", ...)
master_agent.register_tool(calculator_tool)
salesforce_agent.register_tool(calculator_tool)
# Same tool instance, multiple registrations
```

## Proposed Solution: Consistent UUID Approach

### 1. **Update Resource Models**

#### Sub-agents Get UUIDs
```python
class SubAgent(Agent):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._id = str(uuid.uuid4())  # Add UUID like KnowledgeBase
        
    @property
    def id(self) -> str:
        return self._id
```

#### Tools Get UUIDs  
```python
class Tool(Executable):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._id = str(uuid.uuid4())  # Add UUID
        
    @property
    def id(self) -> str:
        return self._id
```

### 2. **Update API Endpoints**

#### Before (Inconsistent)
```
GET /agent/{agent_id}/tools/{tool_name}
GET /agent/{agent_id}/subagents/{subagent_name}
GET /agent/{agent_id}/subagents/{subagent_name}/tools/{tool_name}
```

#### After (Consistent)
```
GET /agent/{agent_id}/tools/{tool_id}
GET /agent/{agent_id}/subagents/{subagent_id}
GET /agent/{agent_id}/subagents/{subagent_id}/tools/{tool_id}
```

### 3. **Update Response Formats**

#### Tools Response
```json
{
  "id": "tool-uuid-123",
  "name": "calculator",
  "description": "Performs calculations",
  "parameters": {...}
}
```

#### Sub-agents Response
```json
{
  "id": "subagent-uuid-456", 
  "name": "SalesforceAgent",
  "description": "Handles Salesforce operations",
  "tools": [...]
}
```

### 4. **Maintain Backward Compatibility**

Support both ID and name lookups:
```python
@router.get("/agent/{agent_id}/tools/{tool_identifier}")
async def get_tool(agent_id: str, tool_identifier: str):
    agent = get_agent_by_id(agent_id)
    
    # Try UUID first
    tool = agent.tool_manager.get_tool_by_id(tool_identifier)
    if not tool:
        # Fallback to name lookup
        tool = agent.tool_manager.get_tool_by_name(tool_identifier)
    
    if not tool:
        raise HTTPException(404, "Tool not found")
    
    return tool.to_dict()
```

## Benefits

### 1. **Eliminates Ambiguity**
- Every resource has globally unique identifier
- No confusion in nested hierarchies
- Clear resource relationships

### 2. **Enables Advanced Features**
- Cross-agent tool sharing tracking
- Resource dependency graphs
- Audit trails and analytics

### 3. **Consistent Developer Experience**
- Predictable API patterns
- Same identification approach everywhere
- Easier SDK generation

### 4. **Future-Proof Architecture**
- Supports complex agent hierarchies
- Enables resource marketplace
- Facilitates distributed deployments

## Implementation Plan

### Phase 1: Core Changes
1. Add UUID properties to Tool and SubAgent classes
2. Update ToolManager to support ID-based lookups
3. Add ID fields to all API responses

### Phase 2: Endpoint Updates
1. Update all endpoints to accept IDs
2. Maintain name-based lookup for backward compatibility
3. Update comprehensive tests

### Phase 3: Documentation
1. Update API documentation
2. Create migration guide
3. Update frontend to use IDs

### Phase 4: Deprecation
1. Mark name-based endpoints as deprecated
2. Add deprecation warnings
3. Eventually remove name-based support

## Migration Strategy

### For Existing Clients
1. **Immediate**: All responses include both `id` and `name`
2. **Transition**: Endpoints accept both ID and name
3. **Future**: Deprecate name-based access

### For New Clients
- Use ID-based endpoints from the start
- Consistent patterns across all resources
- Better performance and reliability

## Conclusion

Moving to consistent UUID-based identification:
- **Solves current ambiguity issues**
- **Provides consistent developer experience**
- **Enables advanced features**
- **Future-proofs the architecture**

The mixed ID/name approach was a design oversight that should be corrected for a production-ready system. 