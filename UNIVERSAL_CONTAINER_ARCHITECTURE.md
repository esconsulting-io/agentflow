# Universal Container Architecture Implementation Plan

## Overview

We're implementing a unified container system that treats tools and sub-agents uniformly while maintaining proper visual distinction and infinite nesting capabilities. The core insight is that both tools and sub-agents follow the same Input → Execution → Result pattern, with sub-agents having richer execution phases and the ability to make nested function calls.

## Architecture Principles

### 1. Universal Function Call Pattern
All function calls (tools and sub-agents) follow the same container structure:
```
Function Container
├─ Input (function arguments)
├─ Execution (what happens during the call)
│   ├─ Capability Tools (planning, reasoning, reflection, retrieval)
│   ├─ Progress Updates (for standard tools)
│   └─ Function Calls (nested containers - recursive)
└─ Result (function output)
```

### 2. Master Agent Special Case
Master agents are conversation drivers, not function calls:
```
Master Agent Container
├─ User Message (what user asked)
├─ Execution (agent's process)
│   ├─ Capability Tools (planning, reasoning, reflection, retrieval)
│   ├─ Function Calls (tools/sub-agents called)
│   └─ Response (conversational reply)
└─ Complete
```

### 3. Tool Classification
- **Standard Tools**: User-defined tools (`@tool` decorator)
- **Sub-Agents**: Agents called as tools (`@agent` + `@register_agent`)
- **Capability Tools**: Internal agent capabilities (planning, reasoning, reflection, retrieval)

### 4. Component Types
- **MasterAgentContainer**: For conversation-level agents
- **FunctionContainer**: Universal for all function calls (standard tools, sub-agents, capability tools)

## Data Models

### Frontend Types
```typescript
interface MasterAgentContainer {
  type: "master_agent"
  name: string
  user_message: string
  execution: {
    capability_tools?: CapabilityExecution[]
    function_calls?: FunctionContainer[]
    response: string
  }
}

interface FunctionContainer {
  type: "function_container"
  execution_type: "tool" | "sub_agent" | "capability"
  tool_category?: "planning" | "reasoning" | "reflection" | "retrieval" // For capability tools
  name: string
  input: any
  execution: {
    capability_tools?: CapabilityExecution[]    // Sub-agents: internal capabilities
    progress?: ProgressUpdate[]                 // Standard tools: progress updates  
    function_calls?: FunctionContainer[]        // Nested calls (recursive)
  }
  result: any
}

interface CapabilityExecution {
  name: "planning" | "reasoning" | "reflection" | "retrieval"
  stage: string    // From MessageChunk.stage
  state: string    // From MessageChunk.state  
  status?: string  // From MessageChunk.status
  content: any
}
```

### Backend MessageChunk Fields
Our standardized MessageChunk structure:
```python
class MessageChunk:
    stage: ChunkStage        # START, INPUT, PROGRESS, RESULT, END
    state: ChunkState        # PENDING, ACTIVE, COMPLETE, CANCELLED, TIMEOUT
    status: ChunkStatus      # SUCCESS, WARNING, ERROR, PARTIAL, NEUTRAL
    execution: ExecutionRef  # type: ExecutionType, name: str, id: str
    content: Any
    display_config: Dict[str, Any]
```

### Backend Chunk Configuration
```python
# Master Agent START
{
  "component_type": "master_agent",
  "agent_name": "MasterAgent",
  "icon": "user-circle"  # From agent config
}

# Function Container START  
{
  "component_type": "function_container",
  "execution_type": "tool" | "sub_agent" | "capability", 
  "tool_category": "planning" | "reasoning" | "reflection" | "retrieval",  # Only for capability tools
  "title": "ToolName",
  "icon": tool_instance.icon  # From @tool/@agent decorator
}
```

## Implementation Plan

### Phase 1: Backend Container Logic

#### 1.1 Update BaseAgent.run()
```python
# In BaseAgent.run()
async def run(self, message, conversation_id, message_id, history=None, parent_call_id=None, **kwargs):
    # Determine container type
    is_master_agent = parent_call_id is None
    
    if is_master_agent:
        # Emit master agent container
        yield create_message_chunk(
            context=context,
            stage=ChunkStage.START,
            state=ChunkState.ACTIVE,
            display_config={
                "component_type": "master_agent",
                "agent_name": self.name,
                "icon": self.config.icon
            }
        )
    # Sub-agents called as tools don't create their own containers
    # ToolExecutor handles all function call containers
```

#### 1.2 Update ToolExecutor
```python
# In ToolExecutor.execute_tool()
async def execute_tool(self, tool_name, llm_tool_call_id, ...):
    # Determine execution type and category
    execution_type = "capability" if self._is_capability_tool(tool_name) else tool_instance.callable_type
    tool_category = self._get_capability_category(tool_name) if execution_type == "capability" else None
    
    # Always create function containers for ALL function calls
    if self.stream_handler:
        display_config = {
            "component_type": "function_container",
            "execution_type": execution_type,
            "title": tool_name,
            "icon": tool_instance.icon  # Always exists from decorator
        }
        
        if tool_category:
            display_config["tool_category"] = tool_category
            
        yield MessageChunk.from_context(
            context=execution_context,
            stage=ChunkStage.START,
            state=ChunkState.ACTIVE,
            display_config=display_config
        )

def _is_capability_tool(self, tool_name: str) -> bool:
    """Check if tool is an internal capability tool."""
    return tool_name in ["planning", "reasoning", "reflection", "retrieval"]

def _get_capability_category(self, tool_name: str) -> str:
    """Get capability category for internal tools."""
    capability_map = {
        "planning": "planning",
        "reasoning": "reasoning", 
        "reflection": "reflection",
        "retrieval": "retrieval"
    }
    return capability_map.get(tool_name, "unknown")
```

#### 1.3 Ensure Icon Defaults in Decorators
```python
# In @tool decorator
def tool(icon: Optional[str] = None, ...):
    def decorator(func):
        # Set default icon based on tool type
        if not icon:
            # Capability tools get specific icons
            capability_icons = {
                "planning": "light-bulb",
                "reasoning": "cog-6-tooth", 
                "reflection": "arrow-path",
                "retrieval": "magnifying-glass"
            }
            final_icon = capability_icons.get(func.__name__, "beaker")  # Default tool icon
        else:
            final_icon = icon
        
        # Store in tool metadata
        tool_metadata.icon = final_icon

# In @agent decorator  
def agent(icon: Optional[str] = None, ...):
    def decorator(cls):
        # Set default icon if none provided
        final_icon = icon or "cpu-chip"  # Default sub-agent icon
        
        # Store in agent config
        cls._agent_config["icon"] = final_icon
```

### Phase 2: Frontend Component Updates

#### 2.1 Create MasterAgentContainer.vue
```vue
<template>
  <div class="master-agent-container">
    <div class="agent-header">
      <Icon :name="icon" />
      <h3>{{ agent_name }}</h3>
    </div>
    
    <div class="user-message">
      <Icon name="user" />
      <p>{{ user_message }}</p>
    </div>
    
    <div class="agent-execution">
      <!-- Capability tools (planning, reasoning, etc.) -->
      <CapabilityExecution
        v-for="capability in execution.capability_tools" 
        :key="capability.id"
        :execution="capability" 
      />
      
      <!-- Function calls (recursive) -->
      <FunctionContainer
        v-for="call in execution.function_calls"
        :key="call.id"
        :container="call"
      />
      
      <!-- Final response -->
      <div class="agent-response" v-if="execution.response">
        <Icon name="chat-bubble-left" />
        <div class="response-content">{{ execution.response }}</div>
      </div>
    </div>
  </div>
</template>
```

#### 2.2 Create FunctionContainer.vue
```vue
<template>
  <div 
    class="function-container"
    :class="containerClasses"
  >
    <button 
      @click="toggleExpanded"
      class="function-header clickable"
    >
      <Icon :name="expanded ? 'chevron-down' : 'chevron-right'" />
      <Icon :name="icon" />
      <h4>{{ name }}</h4>
      <Badge :variant="executionTypeVariant">{{ displayLabel }}</Badge>
    </button>
    
    <div v-if="expanded" class="function-content">
      <div class="function-input">
        <JsonDisplay :data="input" />
      </div>
      
      <div class="function-execution">
        <!-- Sub-agent capability tools -->
        <CapabilityExecution
          v-if="execution_type === 'sub_agent'"
          v-for="capability in execution.capability_tools"
          :key="capability.id" 
          :execution="capability"
        />
        
        <!-- Tool progress -->
        <ToolProgress
          v-if="execution_type === 'tool'"
          v-for="update in execution.progress"
          :key="update.id"
          :update="update"
        />
        
        <!-- Nested function calls (RECURSIVE) -->
        <FunctionContainer
          v-for="nested in execution.function_calls"
          :key="nested.id"
          :container="nested"
        />
      </div>
      
      <div class="function-result">
        <JsonDisplay :data="result" />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
interface Props {
  container: FunctionContainer
}

const props = defineProps<Props>()
const { name, icon, execution_type, tool_category, input, execution, result } = props.container

const expanded = ref(true) // Default to expanded

const toggleExpanded = () => {
  expanded.value = !expanded.value
}

const containerClasses = computed(() => [
  'function-container',
  `function-container--${execution_type}`,
  tool_category && `function-container--${tool_category}`
])

const executionTypeVariant = computed(() => {
  const variants = {
    tool: 'blue',
    sub_agent: 'purple', 
    capability: 'green'
  }
  return variants[execution_type] || 'gray'
})

const displayLabel = computed(() => {
  if (execution_type === 'capability' && tool_category) {
    return tool_category.charAt(0).toUpperCase() + tool_category.slice(1)
  }
  return execution_type === 'sub_agent' ? 'Agent' : 'Tool'
})
</script>
```

#### 2.3 Create CapabilityExecution.vue
```vue
<template>
  <div class="capability-execution" :class="`capability--${name}`">
    <div class="capability-header">
      <Icon :name="capabilityIcon" />
      <h5>{{ capabilityTitle }}</h5>
      <StatusIndicator :stage="stage" :state="state" :status="status" />
    </div>
    
    <div class="capability-content">
      <ContentDisplay :content="content" :type="name" />
    </div>
  </div>
</template>

<script setup lang="ts">
interface Props {
  execution: CapabilityExecution
}

const props = defineProps<Props>()
const { name, stage, state, status, content } = props.execution

const capabilityIcon = computed(() => {
  const icons = {
    planning: 'light-bulb',
    reasoning: 'cog-6-tooth',
    reflection: 'arrow-path', 
    retrieval: 'magnifying-glass'
  }
  return icons[name] || 'cog'
})

const capabilityTitle = computed(() => {
  const titles = {
    planning: 'Planning Phase',
    reasoning: 'Reasoning Analysis', 
    reflection: 'Response Reflection',
    retrieval: 'Knowledge Retrieval'
  }
  return titles[name] || name.charAt(0).toUpperCase() + name.slice(1)
})
</script>
```

#### 2.4 Update Timeline Processor
```typescript
// In timelineProcessor.ts
export function buildExecutionTree(normalized: NormalizedEvents): ProcessedTimeline {
  const containers: ExecutionContainer[] = []
  let masterAgentResponse: MasterAgentResponse | null = null
  
  for (const [callId, allEvents] of normalized.byCallId) {
    const firstEvent = allEvents[0]
    if (!firstEvent) continue
    
    // Create containers based on component_type
    if (firstEvent.display_config?.component_type === "master_agent") {
      masterAgentResponse = createMasterAgentResponse(callId, allEvents)
    } else if (firstEvent.display_config?.component_type === "function_container") {
      const container = createFunctionContainer(callId, allEvents, normalized)
      containers.push(container)
    }
  }
  
  // Build nested hierarchy based on parent_call_id relationships
  const rootContainers = buildContainerHierarchy(containers)
  
  return {
    containers: rootContainers,
    masterAgentResponse
  }
}

function createFunctionContainer(callId: string, events: StreamChunk[], normalized: NormalizedEvents): FunctionContainer {
  const firstEvent = events[0]
  const config = firstEvent.display_config
  
  return {
    type: "function_container",
    execution_type: config.execution_type,
    tool_category: config.tool_category,
    name: config.title,
    icon: config.icon,
    input: extractInputData(events),
    execution: {
      capability_tools: extractCapabilityTools(events),
      progress: extractProgressUpdates(events),
      function_calls: extractNestedCalls(callId, normalized)
    },
    result: extractResultData(events)
  }
}
```

### Phase 3: Styling and UX

#### 3.1 Container Styling
```scss
.master-agent-container {
  background: var(--color-slate-50);
  border-radius: 12px;
  padding: 1.5rem;
  margin-bottom: 1rem;
}

.function-container {
  border-radius: 8px;
  border-left: 4px solid;
  padding: 1rem;
  margin: 0.5rem 0;
  
  &--tool {
    border-left-color: var(--color-blue-500);
    background: var(--color-blue-25);
  }
  
  &--sub_agent {
    border-left-color: var(--color-purple-500);
    background: var(--color-purple-25);
  }
  
  &--capability {
    border-left-color: var(--color-green-500);
    background: var(--color-green-25);
    
    // Specific capability styling
    &.function-container--planning {
      border-left-color: var(--color-yellow-500);
      background: var(--color-yellow-25);
    }
    
    &.function-container--reasoning {
      border-left-color: var(--color-indigo-500);
      background: var(--color-indigo-25);
    }
    
    &.function-container--reflection {
      border-left-color: var(--color-orange-500);
      background: var(--color-orange-25);
    }
    
    &.function-container--retrieval {
      border-left-color: var(--color-teal-500);
      background: var(--color-teal-25);
    }
  }
}

.capability-execution {
  margin: 0.75rem 0;
  padding: 0.75rem;
  border-radius: 6px;
  background: var(--color-white);
  border: 1px solid var(--color-gray-200);
  
  &.capability--planning {
    border-left: 3px solid var(--color-yellow-400);
  }
  
  &.capability--reasoning {
    border-left: 3px solid var(--color-indigo-400);
  }
  
  &.capability--reflection {
    border-left: 3px solid var(--color-orange-400);
  }
  
  &.capability--retrieval {
    border-left: 3px solid var(--color-teal-400);
  }
}
```

## Migration Steps

### Step 1: Backend Changes
1. Update `BaseAgent.run()` to only create master agent containers when `parent_call_id` is None
2. Ensure all `@tool` and `@agent` decorators set default icons (including capability-specific icons)
3. Update `ToolExecutor` to:
   - Use `tool_instance.icon` directly
   - Detect capability tools and set appropriate execution_type and tool_category
4. Test that single containers are created for sub-agents

### Step 2: Frontend Changes  
1. Create `MasterAgentContainer.vue` component
2. Create `CapabilityExecution.vue` component for internal capabilities
3. Update `FunctionContainer.vue` to handle tools, sub-agents, and capabilities
4. Update timeline processor to route to correct components and extract capability executions
5. Add styling for different execution types and capability categories

### Step 3: Testing & Refinement
1. Test basic tool execution (single container)
2. Test capability tools (planning, reasoning, reflection, retrieval)
3. Test sub-agent execution (single container with nested tools and capabilities)
4. Test deep nesting (sub-agent calling sub-agent calling tools)
5. Verify no duplicate containers appear
6. Test collapsible/expandable containers with proper visual hierarchy

## Expected Results

After implementation:

### Simple Tool Call
```
🏠 MasterAgent
├─ 💬 "Calculate 5 + 3"
├─ 🔧 CalculatorTool (blue, tool)
│   ├─ 📥 {"operation": "add", "a": 5, "b": 3}
│   ├─ ⚡ [progress updates]
│   └─ 📤 {"result": 8}
└─ 💬 "The result is 8"
```

### Sub-Agent with Capabilities and Nested Tools
```
🏠 MasterAgent  
├─ 💬 "Get Salesforce accounts"
├─ 💡 Planning (yellow, capability)
│   ├─ 📥 {"query": "Get Salesforce accounts", "agent_name": "MasterAgent"}
│   └─ 📤 {"plan_steps": ["Use SalesforceAgent", "Query accounts"], "requires_plan": true}
├─ 🔧 SalesforceAgent (purple, sub_agent)
│   ├─ 📥 {"message": "Get first and last accounts"}
│   ├─ ⚡ Execution:
│   │   ├─ 💡 Planning (yellow, capability)
│   │   ├─ 🔧 SOQLTool (blue, tool)
│   │   │   ├─ 📥 {"query": "SELECT..."}
│   │   │   └─ 📤 [account data]
│   │   └─ 🔄 Reflection (orange, capability)
│   └─ 📤 {"content": "Found 5 accounts..."}
└─ 💬 "I found 5 accounts: Acme Corp..."
```

This architecture provides:
- ✅ Single containers per function call
- ✅ Visual distinction between tools, sub-agents, and capabilities
- ✅ Infinite nesting support  
- ✅ Enhanced UX with capability-specific styling
- ✅ Backend-controlled styling and behavior
- ✅ Recursive component structure
- ✅ No special case logic needed
- ✅ Clear separation of internal vs external tools

## Outstanding Questions

1. **Capability Tool Nesting**: Should capability tools within sub-agents create separate containers or be embedded within the sub-agent container?
2. **Icon Consistency**: Should we define a comprehensive icon system for all tool categories?
3. **Collapsible State**: Should container expand/collapse state be persisted in localStorage?
4. **Performance**: How do we handle very deep nesting levels (10+ levels) for performance and UX?

## Future Enhancements

1. **Tool Categories**: Extend the system to support custom tool categories beyond the built-in capabilities
2. **Performance Monitoring**: Add execution timing and performance metrics to containers
3. **Error Boundaries**: Implement error boundaries for individual containers to prevent cascade failures
4. **Export/Import**: Add ability to export/import conversation trees for debugging and sharing 