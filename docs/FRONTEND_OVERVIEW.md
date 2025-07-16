# Frontend Architecture Overview

**Current Status**: ✅ UPDATED - Reflects actual implementation as of latest analysis

This document describes the Vue.js frontend architecture for the AgentFlow chat interface, which provides real-time streaming visualization of AI agent workflows.

## 🏗️ **Core Architecture**

### **Backend-Driven Rendering Philosophy**
The frontend follows a **backend-driven rendering** approach where the server controls UI presentation:
- Backend sends `display_config` with component type and styling hints
- Frontend dynamically selects and renders appropriate components
- Minimal hardcoded UI logic - server drives the experience

### **Streaming-First Design**
- All agent interactions stream real-time events via Server-Sent Events (SSE)
- Events processed through unified pipeline: `useChatApiAndStream` → `useUnifiedStream` → Component Registry
- Hierarchical timeline displays nested agent/tool execution

## 📋 **Event Structure** 

### **UnifiedTimelineEvent Format**
Backend sends flattened `MessageChunk` structure directly:

```typescript
interface UnifiedTimelineEvent {
  // Conversation Context
  conversation_id: string
  message_id: string
  
  // Call Hierarchy (Flattened - NO nested execution object)
  call_id: string                    // Container ID
  parent_call_id?: string           // Parent for nesting
  root_call_id: string
  call_type: 'agent' | 'sub_agent' | 'tool'
  call_name: string                 // "MasterAgent", "run_soql_query"
  
  // Three-Field Status System
  stage: 'start' | 'input' | 'progress' | 'result' | 'end'
  state: 'active' | 'complete' | 'error'
  status?: 'success' | 'error' | 'warning'
  
  // Content & Display
  content?: any
  display_config?: DisplayConfig
  timestamp: string
}
```

### **DisplayConfig Structure**
Backend controls frontend rendering through `display_config`:

```typescript
interface DisplayConfig {
  type: 'text' | 'json' | 'knowledge_results' | 'web_search_results' | 'code' | 'markdown' | 'image' | 'table' | 'chart' | 'default'
  title?: string                    // Backend-provided display text
  description?: string
  icon?: string                     // Icon name for backend icon system
  accent_color?: 'blue' | 'green' | 'red' | 'yellow' | 'purple' | 'gray'
  expandable?: boolean              // Can user expand/collapse
  start_expanded?: boolean          // Start expanded
  show_header?: boolean             // Show component header
  show_in_timeline?: boolean        // Include in timeline
  assets?: Array<Record<string, any>>  // For RichAssetDisplay
  metadata?: Record<string, any>    // Component-specific data
}
```

## 🎯 **Component Registry System**

### **GenericComponentRegistry.vue** - Central Routing
**Location**: `agentflow-ui/src/components/generic/GenericComponentRegistry.vue`

The heart of backend-driven rendering. Routes timeline events to appropriate display components:

```typescript
// Component Selection Logic (Actual Implementation)
const selectedComponent = computed(() => {
  const contentType = props.event?.display_config?.type || 'default'
  
  switch (contentType) {
    case 'knowledge_results':
      return KnowledgeResultsContent
    case 'web_search_results':
      return RichAssetDisplay
    case 'json':
    case 'structured':
    case 'result':
    case 'default':
    default:
      return StructuredContentComponent
  }
})
```

### **Available Display Components**

| Component | Location | Purpose | Backend Type |
|-----------|----------|---------|--------------|
| **StructuredContentComponent** | `generic/StructuredContentComponent.vue` | Main fallback for JSON/object content, progress, errors | `json`, `structured`, `result`, `default` |
| **KnowledgeResultsContent** | `generic/KnowledgeResultsContent.vue` | Knowledge base search results with document previews | `knowledge_results` |
| **RichAssetDisplay** | `shared/content/RichAssetDisplay.vue` | Web search results with rich assets | `web_search_results` |
| **MarkdownContent** | `generic/MarkdownContent.vue` | Rendered markdown content | `markdown` |
| **CodeContent** | `generic/CodeContent.vue` | Code blocks with syntax highlighting | `code` |
| **ImageContent** | `generic/ImageContent.vue` | Image display with metadata | `image` |
| **TableContent** | `generic/TableContent.vue` | Tabular data display | `table` |
| **ChartContent** | `generic/ChartContent.vue` | Apex Charts integration | `chart` |
| **UrlProgress** | `generic/UrlProgress.vue` | URL lists with favicons | `url_list` |
| **GenericFallbackComponent** | `generic/GenericFallbackComponent.vue` | Ultimate fallback for unknown types | (fallback) |

## 🎨 **Design System & Animation**

### **CSS Design Tokens**
**Location**: `agentflow-ui/src/assets/design-tokens.css`

Comprehensive design token system with:
- **Color Palette**: Sophisticated neutrals, semantic status colors, accent colors
- **Typography Scale**: Refined hierarchy with 7 font sizes
- **Spacing System**: 20-step spacing scale from 2px to 80px
- **Animation Tokens**: Durations, easing functions, keyframes

### **Animation System**
Built-in animations for smooth user experience:

```css
/* Keyframe Animations */
@keyframes ellipsis { /* Thinking indicator */ }
@keyframes shimmer { /* Loading shimmer */ }
@keyframes pulse { /* Loading pulse */ }
@keyframes fadeIn { /* Content appearance */ }
@keyframes slideDown { /* Dropdown animations */ }

/* Timing & Easing */
--duration-fast: 150ms;      /* Quick hover states */
--duration-normal: 200ms;    /* Standard transitions */
--duration-slow: 300ms;      /* Complex animations */
--easing-smooth: cubic-bezier(0.4, 0, 0.2, 1);
```

### **Accessibility Features**
- **Reduced Motion Support**: Respects `prefers-reduced-motion`
- **High Contrast Mode**: Enhanced borders and text contrast
- **Focus Management**: Visible focus rings and logical tab order
- **Screen Reader Support**: Semantic HTML and ARIA labels

## 🔄 **Streaming Pipeline**

### **1. API Layer** - `useChatApiAndStream`
**Location**: `agentflow-ui/src/composables/useChatApiAndStream.ts`

Handles HTTP streaming and chunk processing:
```typescript
// Stream Processing
const handleStreamChunk = (data: any, targetMessage: Message) => {
  const unifiedMessage: UnifiedMessage = {
    id: targetMessage.id,
    events: targetMessage.unifiedEvents,
    // ... other fields
  }
  processChunk(data, unifiedMessage)  // Pass to unified processor
}
```

### **2. Unified Stream Processor** - `useUnifiedStream`
**Location**: `agentflow-ui/src/composables/useUnifiedStream.ts`

Converts backend chunks to frontend events:
```typescript
// Direct 1:1 mapping from backend MessageChunk
const convertChunkToEvent = (chunk: any): UnifiedTimelineEvent => ({
  conversation_id: chunk.conversation_id,
  call_id: chunk.call_id,
  call_type: chunk.call_type,
  call_name: chunk.call_name,
  stage: chunk.stage,
  content: chunk.content,
  display_config: chunk.display_config,
  // ... exact mapping
})
```

### **3. Timeline Processing** - `TimelineDisplay`
**Location**: `agentflow-ui/src/components/chat/TimelineDisplay.vue`

Builds container hierarchy and manages display:
```typescript
// Container Logic: START events = Containers, others = Content
const isContainerStart = (event) => event.stage === 'start'
const processedTimeline = processTimelineEvents(props.events)
```

## 📱 **Component Hierarchy**

```
ChatInterface.vue
├── ChatMessageDisplay.vue
│   └── MessageContainer.vue
│       ├── TimelineDisplay.vue (for assistant messages)
│       │   └── TimelineContainer.vue (recursive)
│       │       └── GenericComponentRegistry.vue
│       │           ├── StructuredContentComponent.vue
│       │           ├── KnowledgeResultsContent.vue
│       │           ├── RichAssetDisplay.vue
│       │           └── [Other Display Components]
│       └── [Message Content Display]
└── ChatInput.vue
```

## 🎛️ **State Management**

### **Chat State** - `useChatState`
```typescript
interface Message {
  id: string
  role: 'user' | 'assistant' | 'error'
  content: string
  timestamp: number
  unifiedEvents?: UnifiedTimelineEvent[]  // Timeline events
}

const {
  messages,           // Chat message array
  isLoading,         // Loading state
  indicatorState     // Status indicator
} = useChatState()
```

### **Tool Store** - Pinia Store
**Location**: `agentflow-ui/src/stores/tools.ts`

Manages tool configurations and settings:
- Available tools registry
- Selected tools for chat
- Capability overrides (planning, reasoning, etc.)
- Streaming preferences

## 🔧 **Backend Integration**

### **API Endpoints**
- **POST `/api/chat`** - Send message, receive streaming response
- **GET `/api/tools`** - Available tools
- **GET `/api/agent/{agent_id}/config`** - Agent configuration
- **Knowledge Base CRUD** - `/api/knowledge-bases/*`

### **Request Format**
```typescript
interface BaseAgentRequest {
  message: string
  conversation_id: string
  message_id: string
  conversation_history?: Array<{role: string, content: string}>
  
  // Execution control
  stream: boolean
  verbose: boolean
  
  // LLM overrides
  model_override?: string
  temperature_override?: number
  max_turns?: number
  
  // Capability overrides
  enable_retrieval?: boolean
  enable_planning?: boolean
  enable_reasoning?: boolean
  enable_reflection?: boolean
  max_reflection_attempts?: number
}
```

### **Response Format**
- **Streaming**: Server-Sent Events with `data:` prefix
- **Non-Streaming**: JSON array of `MessageChunk` objects
- **Error Handling**: HTTP error codes with JSON error details

## 🛠️ **Development Workflow**

### **Adding New Display Components**

1. **Create Component**:
   ```bash
   # Create in appropriate directory
   touch agentflow-ui/src/components/generic/NewComponent.vue
   ```

2. **Register in GenericComponentRegistry**:
   ```typescript
   // Add lazy import
   const NewComponent = defineAsyncComponent(() => import('./NewComponent.vue'))
   
   // Add to switch statement
   case 'new_type':
     return NewComponent
   ```

3. **Backend Integration**:
   ```python
   # Backend sends display_config
   display_config = DisplayConfig(
       type="new_type",
       title="Custom Title",
       show_header=True
   )
   ```

### **Testing Strategy**
- **Unit Tests**: Component behavior and prop handling
- **Integration Tests**: Full streaming pipeline
- **E2E Tests**: Complete user workflows
- **Visual Tests**: Component rendering across browsers

## 🚀 **Performance Optimizations**

### **Code Splitting**
- **defineAsyncComponent**: Components load only when needed
- **Route-based splitting**: Pages loaded on demand
- **Vendor bundling**: Separate chunks for libraries

### **Streaming Optimizations**
- **Buffer Management**: Dynamic buffer sizing for large responses
- **Memory Management**: Event cleanup for long conversations
- **Debounced Updates**: Prevent excessive re-renders

### **Caching Strategy**
- **Component Caching**: Async component caching
- **API Response Caching**: Short-term cache for repeated requests
- **Icon Caching**: Static icon assets cached

## 🔮 **Future Enhancements**

### **High Priority**
- **Tool Cancellation**: Cancel running tools mid-execution
- **Batch Tool Execution**: Parallel tool execution with `tool_request_batch_id`
- **Enhanced Memory System**: Long-term conversation memory
- **Dark Mode**: Complete dark theme implementation

### **Medium Priority**
- **Component Library**: Standalone component package
- **Advanced Charts**: More chart types and interactions
- **File Upload**: Direct file upload to knowledge bases
- **Export Features**: Export conversations and results

### **Backend Integration Gaps**
Based on current frontend capabilities, these backend features need implementation:
1. **Tool Cancellation API**: `POST /api/cancel/{call_id}`
2. **Batch Tool Execution**: Support `tool_request_batch_id` in streaming
3. **Component Type Validation**: Ensure backend `display_config.type` matches frontend registry
4. **Enhanced Error Handling**: Structured error responses with recovery suggestions

---

**Last Updated**: Current implementation analysis
**Next Review**: After any major backend changes to streaming or component system 