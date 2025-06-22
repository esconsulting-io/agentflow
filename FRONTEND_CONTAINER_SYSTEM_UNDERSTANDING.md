# Frontend Container System - BLOCK-CONTAINER ARCHITECTURE

## 🎯 **CORE ARCHITECTURE (HIERARCHICAL BLOCKS & CONTAINERS)**

### **📦 Container Rules (call_id level)**
- **One container per unique `call_id`** - Each call gets its own container
- **START chunks create containers** - Container creation and initialization
- **END chunks close containers** - Container state update (complete/error)
- **Containers inherit properties from display_config** - expandable, name, icon from START chunk
- **Containers have independent status and state** - Separate from their blocks
- **Containers can be hidden** - Visibility control (affects all blocks inside)
- **Containers can nest inside other containers** - Hierarchical structure via `parent_call_id`

### **🧱 Block Rules (stage level within containers)**
- **One block per unique non-START/END stage within a container** - INPUT block, PROGRESS block, RESULT block
- **Blocks contain the actual content/data** - The visible information users see
- **Blocks have hardcoded names and icons** - INPUT, PROGRESS, RESULT (not from display_config)
- **Blocks have independent status and state** - Each stage tracks its own completion
- **Blocks inherit expandable behavior from display_config** - Individual control within container
- **Blocks can be hidden independently** - Unless parent container is hidden
- **Blocks render differently based on stage purpose** - INPUT vs PROGRESS vs RESULT formatting

### **📊 Sorting & Organization Rules**
- **Between containers**: Chronological order by timestamp
- **Within containers**: Ordered by `sequence_id` when available
- **Blocks within container**: Chronological by stage order (INPUT → PROGRESS → RESULT)
- **Hierarchical nesting**: Based on `parent_call_id` relationships

---

## 📊 **GROUND TRUTH DATA ANALYSIS**

### **Simple "Hi" Message Backend Chunks (ACTUAL GROUND TRUTH)**

**✅ CONFIRMED: Here's exactly what the backend sends for "Hi":**

```json
[
  // 1. Agent START chunk (creates container)
  {
    "call_id": "agent_adc52812",
    "parent_call_id": null,
    "root_call_id": "agent_adc52812",
    "call_type": "agent",
    "call_name": "MasterAgent",
    "stage": "start",
    "state": "active",
    "status": null,
    "content": null,
    "display_config": {
      "type": "agent",
      "title": "MasterAgent",
      "show_in_timeline": true
    }
  },
  
  // 2-9. Multiple RESULT chunks (streaming tokens - SAME call_id)
  {
    "call_id": "agent_adc52812",  // ← SAME call_id as START
    "parent_call_id": null,
    "stage": "result",
    "call_type": "agent",
    "call_name": "MasterAgent",
    "content": {"content": "Hello"},  // ← Nested content structure
    "display_config": {
      "type": "text",
      "show_in_timeline": true
    }
  },
  {
    "call_id": "agent_adc52812",  // ← SAME call_id
    "content": {"content": "!"}   // ← Next token
  },
  {
    "call_id": "agent_adc52812",  // ← SAME call_id
    "content": {"content": " How"} // ← Next token
  },
  // ... 6 more RESULT chunks with individual tokens
  
  // 10. Agent END chunk (closes container)
  {
    "call_id": "agent_adc52812",  // ← SAME call_id as START
    "parent_call_id": null,
    "stage": "end",
    "state": "complete",
    "status": "success",
    "content": null,
    "display_config": {
      "type": "system",
      "show_in_timeline": false
    }
  }
]
```

**🔑 KEY INSIGHTS FROM GROUND TRUTH:**
1. **One START chunk** creates the container (`call_id: "agent_adc52812"`)
2. **Eight RESULT chunks** with the SAME `call_id` contain individual tokens
3. **Content structure** is `{"content": "token"}` (nested object, not string)
4. **One END chunk** with the SAME `call_id` closes the container
5. **All chunks share the same `call_id`** - they belong to ONE container
6. **NO TOOL CALLS** - This is a simple response with only agent chunks
7. **For complex responses** - Tools would have different `call_id`s with `parent_call_id` pointing to agent

---

## 🏗️ **FRONTEND PROCESSING SCENARIOS**

### **Scenario 1: Simple Response (No Tools)**

**Backend Flow:**
```
Agent START (call_id: agent_123) 
├── RESULT chunk 1 (call_id: agent_123, content: "Hello")
├── RESULT chunk 2 (call_id: agent_123, content: "! How")
├── RESULT chunk 3 (call_id: agent_123, content: " can I")
├── RESULT chunk 4 (call_id: agent_123, content: " help?")
Agent END (call_id: agent_123)
```

**Frontend Container Structure:**
```
Container: agent_123 (MasterAgent)
├── Content: "Hello! How can I help?" (aggregated from RESULT chunks)
└── State: Complete (hidden)
```

**UI Rendering:**
```
┌─────────────────────────────────┐
│ MasterAgent                     │
│                                 │
│ Hello! How can I help?          │
└─────────────────────────────────┘
```

### **Scenario 2: Single Tool Call**

**Backend Flow:**
```
Agent START (call_id: agent_123)
├── Tool START (call_id: tool_456, parent_call_id: agent_123)
│   ├── INPUT chunk (call_id: tool_456)
│   ├── PROGRESS chunk (call_id: tool_456)
│   ├── RESULT chunk (call_id: tool_456)
│   └── Tool END (call_id: tool_456)
├── RESULT chunk 1 (call_id: agent_123, content: "Based")
├── RESULT chunk 2 (call_id: agent_123, content: " on the")
├── RESULT chunk 3 (call_id: agent_123, content: " results...")
Agent END (call_id: agent_123)
```

**Frontend Container Structure:**
```
Container: agent_123 (MasterAgent)
├── Container: tool_456 (web_search) [NESTED]
│   ├── INPUT chunk (aggregated INPUT chunks)
│   ├── PROGRESS chunk (aggregated PROGRESS chunks)
│   ├── RESULT chunk (aggregated RESULT chunks)
│   └── END chunk (aggregated END chunks)
├── Content: "Based on the results..." (aggregated RESULT chunks)
└── State: Complete
```

**UI Rendering:**
```
┌─────────────────────────────────┐
│  MasterAgent                    │
│                                 │
│ ┌─────────────────────────────┐ │
│ │ 🔍 Web Search               │ │
│ │ Input: "search query"       │ │
│ │ Progress: Searching...      │ │
│ │ Result: [search results]    │ │
│ └─────────────────────────────┘ │
│                                 │
│ Based on the results...         │
└─────────────────────────────────┘
```

### **Scenario 3: Parallel Tool Calls**

**Backend Flow:**
```
Agent START (call_id: agent_123)
├── Tool1 START (call_id: tool_456, parent_call_id: agent_123)
├── Tool2 START (call_id: tool_789, parent_call_id: agent_123)
│   ├── Tool1 chunks (call_id: tool_456)
│   ├── Tool2 chunks (call_id: tool_789)
├── Tool1 END (call_id: tool_456)
├── Tool2 END (call_id: tool_789)  
├── RESULT chunks (call_id: agent_123)
Agent END (call_id: agent_123)
```

**Frontend Container Structure:**
```
Container: agent_123 (MasterAgent)
├── Container: tool_456 (web_search) [NESTED]
│   ├── INPUT chunk (aggregated INPUT chunks)
│   ├── PROGRESS chunk (aggregated PROGRESS chunks)
│   ├── RESULT chunk (aggregated RESULT chunks)
│   └── END chunk (aggregated END chunks)
├── Container: tool_789 (calculator) [NESTED]
│   ├── INPUT chunk (aggregated INPUT chunks)
│   ├── PROGRESS chunk (aggregated PROGRESS chunks)
│   ├── RESULT chunk (aggregated RESULT chunks)
│   └── END chunk (aggregated END chunks)
├── Content: "Based on both results..."
└── State: Complete (hidden)
```

### **Scenario 4: Sub-Agent Call**

**Backend Flow:**
```
Agent START (call_id: agent_123, MasterAgent)
├── SubAgent START (call_id: subagent_456, parent_call_id: agent_123)
│   ├── SubAgent Tool START (call_id: tool_789, parent_call_id: subagent_456)
│   │   ├── Tool chunks (call_id: tool_789)
│   │   └── Tool END (call_id: tool_789)
│   ├── SubAgent RESULT chunks (call_id: subagent_456)
│   └── SubAgent END (call_id: subagent_456)
├── Agent RESULT chunks (call_id: agent_123)
Agent END (call_id: agent_123)
```

**Frontend Container Structure:**
```
Container: agent_123 (MasterAgent)
├── Container: subagent_456 (SalesforceAgent) [NESTED]
│   ├── Container: tool_789 (run_soql_query) [NESTED IN SUB-AGENT]
│   │   ├── INPUT, PROGRESS, RESULT, END chunks
│   └── Content: "Query results show..." (sub-agent response)
├── Content: "Based on Salesforce data..." (master response)
└── State: Complete (hidden)
```

**UI Rendering:**
```
┌─────────────────────────────────┐
│ MasterAgent                     │
│                                 │
│ ┌─────────────────────────────┐ │
│ │ 🏢 SalesforceAgent          │ │
│ │                             │ │
│ │ ┌─────────────────────────┐ │ │
│ │ │ 📊 SOQL Query           │ │ │
│ │ │ Input: SELECT...        │ │ │
│ │ │ Result: [query data]    │ │ │
│ │ └─────────────────────────┘ │ │
│ │                             │ │
│ │ Query results show...       │ │
│ └─────────────────────────────┘ │
│                                 │
│ Based on Salesforce data...     │
└─────────────────────────────────┘
```

---

## 🔧 **FRONTEND IMPLEMENTATION REQUIREMENTS**

### **Container Building Algorithm**

```typescript
function buildContainerHierarchy(events: UnifiedTimelineEvent[]): TimelineContainer[] {
  const containers = new Map<string, TimelineContainer>()
  const rootContainers: TimelineContainer[] = []
  
  for (const event of sortEventsByTimestamp(events)) {
    if (event.stage === ChunkStage.START) {
      // CREATE NEW CONTAINER
      const container: TimelineContainer = {
        id: event.call_id,
        parentId: event.parent_call_id,
        chunks: [event],
        children: [],
        // ... other properties
      }
      
      containers.set(event.call_id, container)
      
      // NEST PROPERLY
      if (event.parent_call_id && containers.has(event.parent_call_id)) {
        containers.get(event.parent_call_id)!.children.push(container)
      } else {
        rootContainers.push(container)
      }
    } else {
      // ADD TO EXISTING CONTAINER
      const container = containers.get(event.call_id)
      if (container) {
        container.chunks.push(event)
      }
      // Note: Orphaned chunks are ignored (defensive programming)
    }
  }
  
  return rootContainers
}
```

### **Content Aggregation for RESULT Chunks**

```typescript
function aggregateResultContent(container: TimelineContainer): string {
  return container.chunks
    .filter(chunk => chunk.stage === ChunkStage.RESULT)
    .filter(chunk => chunk.display_config?.type === 'text')
    .map(chunk => extractTextContent(chunk.content))
    .join('')
}
```

### **Container Rendering Logic**

```vue
<template>
  <div class="container">
    <!-- Container Header -->
    <div class="container-header">
      {{ container.title }}
    </div>
    
    <!-- Nested Containers (Tools, Sub-Agents) -->
    <div v-for="child in container.children" :key="child.id">
      <TimelineContainer :container="child" />
    </div>
    
    <!-- Aggregated Content (RESULT chunks) -->
    <div class="container-content">
      {{ aggregatedContent }}
    </div>
    
    <!-- Individual Chunks (INPUT, PROGRESS, etc.) -->
    <div v-for="chunk in nonResultChunks" :key="chunk.id">
      <ChunkDisplay :chunk="chunk" />
    </div>
  </div>
</template>
```

---

## ❌ **THE PROBLEM (ROOT CAUSE IDENTIFIED)**

### **SINGLE CRITICAL ISSUE: Individual Chunks Rendered as Containers**
- **What's Wrong**: `TimelineContainer.vue` renders every chunk as a separate `.event-chunk` div
- **Evidence**: `<div v-for="chunk in container.chunks" class="event-chunk">` 
- **Result**: 8 separate `[object Object]` containers for "Hello! How can I assist you today?"
- **Should Be**: All chunks with same `call_id` aggregated into single container content

### **Secondary Issues (All Caused by Above)**
- **Content Display**: `[object Object]` because chunks are objects, not extracted text
- **Missing Aggregation**: No logic to combine chunks with same `call_id`
- **Duplicate Rendering**: Individual chunks shown + separate master agent response

---

## ✅ **VALIDATION CHECKLIST**

### **Ground Truth Validation**
- [ ] Get actual backend chunks for "Hi" message
- [ ] Verify chunk structure matches expected format
- [ ] Confirm `call_id` relationships are correct
- [ ] Validate `parent_call_id` nesting structure

### **Frontend Logic Validation**
- [ ] Verify only START chunks create containers
- [ ] Confirm all chunks group by `call_id` properly
- [ ] Validate nesting based on `parent_call_id`
- [ ] Test RESULT chunk aggregation works correctly

### **UI Rendering Validation**
- [ ] Single container for simple responses
- [ ] Proper nesting for tool calls
- [ ] Correct aggregation of streaming content
- [ ] No duplicate content rendering

---

## 🚀 **NEXT STEPS**

1. **Get Ground Truth Data** - Capture actual backend chunks
2. **Validate Understanding** - Confirm this matches your vision
3. **Fix Container Building** - Implement correct logic
4. **Fix Content Aggregation** - Properly combine RESULT chunks
5. **Test All Scenarios** - Verify simple → complex cases work

---

## 🎯 **IMPLEMENTATION REQUIREMENTS (EXACT SPECIFICATIONS)**

### **What Frontend Must Do (STRICT REQUIREMENTS):**
1. **Container Creation**: When START chunk arrives, create container with `call_id`
2. **Content Aggregation**: ALL subsequent chunks with same `call_id` get aggregated into container content
3. **No Individual Rendering**: Never render individual chunks as separate UI elements
4. **Hierarchical Nesting**: Use `parent_call_id` to nest containers properly
5. **State Management**: END chunks update container state (complete/error)

### **What This Means for TimelineContainer.vue (SPECIFIC CHANGES):**
- **REMOVE**: `<div v-for="chunk in container.chunks">` loop that renders individual chunks
- **ADD**: Logic to aggregate all chunks with same `call_id` into single content display
- **HIDE**: Master Agent container wrapper (but keep the logical structure)
- **DISPLAY**: Aggregated content as single text block (or appropriate format)

### **🔗 Hierarchical Visibility System**
- **Container hidden** → All blocks inside automatically hidden (cascading effect)
- **Container visible + Block hidden** → Only that specific block is hidden
- **Container visible + Block visible** → Block displays normally
- **No orphaned blocks** → Blocks cannot exist without a parent container

### **🎨 Block Rendering Logic (BY STAGE PURPOSE):**
- **INPUT blocks**: Individual sections with titles and formatted content
- **PROGRESS blocks**: Individual progress updates with status indicators  
- **RESULT blocks (type="text")**: Aggregate into flowing content for streaming responses
- **RESULT blocks (type="json")**: Individual sections with formatted JSON
- **Nested containers**: Recursive block-container rendering

### **🚨 Real-Time Status System (Top-Level Indicator)**
- **Global status indicator** - Shows at top of assistant message
- **Tracks all active call_ids** - Every non-START/END stage from any nesting level
- **Real-time updates** - Status changes as stages progress
- **ChatGPT-style animation** - Text highlighting moving left to right while active
- **Completion fallback** - "Thought for a few seconds" when entire message is done
- **Hierarchical tracking** - Includes nested sub-agents and tools at any depth

### **The Master Agent Container (SPECIAL UI RULE):**
- **Container exists logically** - All aggregation and nesting logic works the same
- **Container hidden in UI** - No visible "MasterAgent" wrapper box shown
- **Content shows directly** - Simple responses appear as plain text
- **Nested containers show normally** - Tools/sub-agents still have visible containers
- **Architecture stays consistent** - No special cases in core logic

---

## 🏗️ **IMPLEMENTATION EXAMPLES**

### **Simple Tool Call Structure:**
```
Container: calculator_add (call_id: tool_123)
├── Block: INPUT (Calculator_Add Input)
│   └── {"name": "calculator_add", "arguments": {"a": 2, "b": 5}}
└── Block: RESULT (Calculator_Add Results)
    └── {"result": "7.0"}
```

### **Sub-Agent Call Structure:**
```
Container: MasterAgent (call_id: agent_456)
├── Container: SalesforceAgent (call_id: agent_789, parent: agent_456)
│   ├── Block: INPUT (Planning input)
│   ├── Container: SOQL_Tool (call_id: tool_012, parent: agent_789)
│   │   ├── Block: INPUT (Query input)
│   │   └── Block: RESULT (Query results)
│   └── Block: RESULT (Sub-agent response)
└── Block: RESULT (Master agent final response - aggregated text)
```

### **Streaming Text Response:**
```
Container: MasterAgent (call_id: agent_456)
└── Block: RESULT (Aggregated from multiple RESULT chunks)
    └── "The result of 2 + 5 is 7." (from chunks: "The", " result", " of", ...)
```

## 🚀 **IMPLEMENTATION REQUIREMENTS**

**The architecture is block-container based:**
1. **Build containers from START chunks** (inherit expandable, name, icon from display_config)
2. **Build blocks from non-START/END chunks** (hardcoded names/icons, inherit expandable)
3. **Track status independently** (each container and block has separate status/state)
4. **Apply hierarchical visibility** (container controls block visibility)
5. **Render blocks appropriately** (INPUT/PROGRESS individually, RESULT based on type)
6. **Implement global status indicator** (real-time tracking with ChatGPT animation)

**HIERARCHICAL BLOCK-CONTAINER ARCHITECTURE. REAL-TIME STATUS TRACKING. CLEAR SEPARATION OF CONCERNS.** 