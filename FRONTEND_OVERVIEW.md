# Frontend Overview: Backend-Driven Rendering
A complete guide to our **backend-driven, registry-based, universal component architecture.**

## 🎯 **System Philosophy**

The frontend acts as a **universal rendering engine**, displaying components dynamically based on rich metadata from the backend.
- **Backend-Driven**: The backend sends a `DisplayConfig` object that dictates what component to render and how to configure it.
- **Registry-Based**: A central `GenericComponentRegistry` selects and renders the appropriate Vue component.
- **Generic Components**: A suite of powerful, reusable components (`ToolExecution`, `Document`, `API`, etc.) can render a wide variety of content.
- **Effortless Extensibility**: New backend features can be rendered **instantly** by the `GenericFallbackComponent` without requiring any frontend code changes.

## 🚀 **Quick Start: How New Features Are Rendered**

When a new tool is added to the backend, the process is seamless:

1.  **Backend Creates Metadata**: The new tool's code includes a `DisplayConfig`, e.g., `{ component_type: 'new_tool_v1', title: 'My New Tool' }`.
2.  **Chunk is Sent**: The backend streams a universal chunk containing this `DisplayConfig`.
3.  **Registry Selects Fallback**: The frontend's `GenericComponentRegistry` sees the unknown `component_type` `'new_tool_v1'`.
4.  **Instant Rendering**: The registry automatically selects `GenericFallbackComponent.vue`, which renders the tool's title, description, and any associated metadata and content.

**Result**: The new tool is usable and visible on the frontend **immediately**. Later, the frontend team can ship a polished `NewToolV1.vue` component and add it to the registry to upgrade its appearance, but the functionality is never blocked.

## 🧱 **Component Architecture**

### **Dynamic Rendering Hierarchy**
```
UnifiedTimeline.vue
└─ GenericComponentRegistry.vue (The "Factory")
   └─ Dynamic <component :is="...">
      ├─ ToolExecutionComponent.vue
      ├─ ApiToolComponent.vue
      ├─ DocumentComponent.vue
      ├─ ProgressComponent.vue
      ├─ StructuredContentComponent.vue
      └─ GenericFallbackComponent.vue (The "Safety Net")
```

### **Key Components**

#### **`GenericComponentRegistry.vue` (The Factory)**
- **Purpose**: To act as the central dispatcher for all backend-driven components.
- **Responsibilities**:
  - Receives a timeline event containing a `DisplayConfig`.
  - Reads the `component_type` from the config.
  - Dynamically selects the matching Vue component from its registry.
  - Renders the selected component, passing the event data to it.
  - If the `component_type` is unknown, it renders the `GenericFallbackComponent`.

#### **`ToolExecutionComponent.vue` & `ApiToolComponent.vue`**
- **Purpose**: Specialized components for rendering tool calls.
- **Responsibilities**:
  - Display tool name, arguments, and status (running, completed, error).
  - For API tools, displays HTTP method, endpoint, status code, and formatted request/response bodies.
  - Uses metadata from the `DisplayConfig` for rich, context-aware display.

#### **`GenericFallbackComponent.vue` (The Safety Net)**
- **Purpose**: To ensure the application never breaks when the backend sends a new, unrecognized `component_type`.
- **Responsibilities**:
  - Renders a clean, structured view of any `DisplayConfig`.
  - Displays the title, description, and iterates through all `metadata` properties.
  - Provides a clear message to developers (in dev mode) that a dedicated component could be created.
  - Guarantees forward-compatibility and enables rapid backend innovation.

## 🔧 **Registry System Details**

The `GenericComponentRegistry` maintains a simple map of `component_type` strings to Vue components.

```typescript
// web-app/src/components/generic/GenericComponentRegistry.vue

// --- Lazy Component Loading ---
const ToolExecutionComponent = defineAsyncComponent(() => import('./ToolExecutionComponent.vue'));
const ApiToolComponent = defineAsyncComponent(() => import('./ApiToolComponent.vue'));
// ... other component imports

// --- Component Selection Logic ---
const selectedComponent = computed(() => {
  if (displayConfig.value?.component_type) {
    const componentType = displayConfig.value.component_type;
    
    switch (componentType) {
      case 'tool_execution':
        return ToolExecutionComponent;
      case 'api_tool':
        return ApiToolComponent;
      // ... other cases
      default:
        // Key to extensibility: the fallback component
        return GenericFallbackComponent;
    }
  }
  // ... legacy fallback logic ...
});
```

## 🎨 **Visual System & Design Enhancements**

The visual styling is now also partially driven by the backend `DisplayConfig`, with significant improvements to typography, spacing, and visual hierarchy.

### **Backend-Driven Styling**
- **Priority**: A `priority: 'high'` in the config can add a visual highlight (e.g., a colored border) to a component.
- **Accent Color**: An `accent_color: 'blue'` can influence the color scheme of a component's header or icons.
- **Icons**: An `icon_hint` helps the frontend select a suitable icon from Heroicons, preserving design consistency.

### **Enhanced Typography System**
- **Font Stack**: Professional monospace fonts for code (`SF Mono`, `Monaco`, `Cascadia Code`, `Roboto Mono`)
- **Line Heights**: Improved readability with `line-height: 1.7` for relaxed text
- **Letter Spacing**: Enhanced tracking (`0.075em`) for better readability in headers
- **Font Weights**: Strategic use of font weights for visual hierarchy

### **Visual Hierarchy Improvements**
- **Section Headers**: Subtle, professional headers with proper spacing and typography
- **Content Spacing**: Generous padding and margins for better content separation
- **Color Contrast**: Improved color choices for better accessibility and readability
- **Border Treatments**: Subtle borders and shadows for depth without distraction

### **Tool Display Enhancements**
- **Professional Styling**: ChatGPT-inspired design with clean cards and proper spacing
- **JSON Formatting**: Enhanced code blocks with syntax highlighting and custom scrollbars
- **Result Type Badges**: Clear indicators for different data types (JSON, text, objects)
- **Status Indicators**: Visual feedback for tool execution states (success, error, running)

### **Progress Display System**
- **Rich Progress Bars**: Gradient progress bars with proper visual feedback
- **Status Timelines**: Professional timeline display with icons and metadata
- **Error States**: Enhanced error visualization with proper color coding and messaging
- **Phase Indicators**: Clear visual indicators for different execution phases

### **Responsive Design**
- **Mobile Optimization**: Proper touch targets and responsive breakpoints
- **Adaptive Spacing**: Reduced padding and margins on smaller screens
- **Flexible Layouts**: Components adapt gracefully to different screen sizes
- **Touch-Friendly**: Appropriate sizing for mobile interaction

This allows the backend to provide semantic hints about the importance or category of a piece of content, which the frontend then translates into a visual representation that is consistent with the application's design system.

## ✨ **Enhanced Animation System**

The frontend features a sophisticated animation system designed for professional, performant, and accessible user experiences.

### **Core Animation Principles**
- **Hardware Acceleration**: All animations use `transform` and `opacity` for 60fps performance
- **Gentle Timing**: Subtle, professional animations with `cubic-bezier(0.4, 0, 0.2, 1)` easing
- **Accessibility**: Respects `prefers-reduced-motion` user preferences
- **Semantic Animation**: Animations convey meaning (progress, status, interaction feedback)

### **ToolProgressDisplay Animations**

The `ToolProgressDisplay.vue` component showcases our most advanced animation features:

#### **Status Animations**
```css
/* Gentle pulse for active elements */
.animate-pulse-gentle {
  animation: pulse-gentle 2.5s cubic-bezier(0.4, 0, 0.6, 1) infinite;
}

/* Glow effect for running status */
.animate-ping {
  animation: ping 2s cubic-bezier(0, 0, 0.2, 1) infinite;
}
```

#### **Entrance Animations**
- **`animate-slide-down`**: Smooth expansion (0.3s ease-out)
- **`animate-fade-in`**: Gentle fade-in for new content (0.4s)
- **`animate-slide-in-staggered`**: Sequential phase entrance with 100ms delays

#### **Progress Bar Effects**
- **Gradient Progress**: Blue to emerald gradient with shimmer
- **Shimmer Animation**: Moving highlight across progress bars
- **Smooth Transitions**: 500ms easing for progress updates

#### **Interactive Feedback**
- **Hover Scale**: Gentle 1.02x scale on hover
- **Icon Scaling**: 1.1x scale for interactive elements
- **Shadow Transitions**: Smooth elevation changes
- **Color Transitions**: Semantic color state changes

### **Animation Performance**
- **60fps Target**: All animations maintain smooth 60fps
- **GPU Acceleration**: Animations use `transform3d` and `will-change`
- **Memory Efficient**: Animations clean up properly
- **Battery Conscious**: Reduced animations on mobile devices

### **Animation Guidelines for Developers**

#### **Do's**
```css
/* ✅ Use transform for movement */
.slide-in {
  transform: translateX(-20px);
  transition: transform 0.3s ease-out;
}

/* ✅ Use opacity for fade effects */
.fade-in {
  opacity: 0;
  transition: opacity 0.4s ease-out;
}

/* ✅ Combine for complex animations */
.slide-fade {
  transform: translateY(-10px);
  opacity: 0;
  transition: transform 0.3s ease-out, opacity 0.3s ease-out;
}
```

#### **Don'ts**
```css
/* ❌ Avoid animating layout properties */
.bad-animation {
  transition: width 0.3s; /* Causes layout thrashing */
}

/* ❌ Avoid overly fast animations */
.too-fast {
  transition: all 0.1s; /* Too jarring */
}

/* ❌ Avoid complex easing without purpose */
.unnecessary-complex {
  transition: all 0.5s cubic-bezier(0.68, -0.55, 0.265, 1.55); /* Bouncy without reason */
}
```

### **Status-Specific Animations**

#### **Running State**
- **Primary**: Gentle pulse (2.5s cycle)
- **Secondary**: Subtle glow effect with ping animation
- **Progress**: Shimmer effect on progress bars
- **Color**: Blue theme with opacity variations

#### **Completed State**
- **Primary**: Brief celebration ping effect
- **Secondary**: Smooth color transition to emerald
- **Progress**: Final progress bar fill animation
- **Color**: Emerald theme with success indicators

#### **Failed State**
- **Primary**: No animation (static for attention)
- **Secondary**: Subtle red glow for error indication
- **Progress**: Progress bar stops at failure point
- **Color**: Red theme with error indicators

#### **Pending State**
- **Primary**: Minimal animation (subtle opacity)
- **Secondary**: No secondary animations
- **Progress**: Empty progress bar
- **Color**: Gray theme with neutral indicators

## 🎯 **Migration Complete**

The previous system of frontend-driven content parsing and a `unifiedRegistry.ts` that mapped chunk types to components has been superseded.

- **DEPRECATED**: `unifiedRegistry.ts` is now only for legacy compatibility.
- **NEW**: `GenericComponentRegistry.vue` is the single source of truth for component selection.
- **SHIFT**: The responsibility of determining presentation has shifted from the frontend (parsing content) to the backend (sending a `DisplayConfig`).

This new architecture is simpler, more powerful, and dramatically more extensible, fulfilling the vision of a truly backend-driven UI. 🚀 

## 📦 Generic Components Cheat-Sheet

| component_type | Vue file | Purpose |
|----------------|----------|---------|
| `structured_content` | `StructuredContentComponent.vue` | Rich text, lists, summaries |
| `document` | `DocumentComponent.vue` | Document preview + download |
| `progress` | `ProgressComponent.vue` | Step-based progress tracker |
| `tool_execution` / `tool_result` | `ToolExecutionComponent.vue` | Arguments, progress, result, error |
| `api_tool` | `ApiToolComponent.vue` | HTTP method, endpoint, status & JSON bodies |
| `file_tool` | `ToolExecutionComponent.vue` | File ops (read/write/download) |
| `data_analysis` | `ToolExecutionComponent.vue` | Analysis-type results |
| *(anything else)* | `GenericFallbackComponent.vue` | Safe default rendering |

A backend developer only needs to set `component_type` in `DisplayConfig`; the registry takes care of the rest.

## 🎯 **Status Indicator System**

The status indicator system is fully backend-driven, eliminating all hardcoded frontend text:

### **Backend-Driven Flow**
1. **Backend sends chunks** → Each `stage_start` chunk includes `display_config.title: "Analyzing your request..."`
2. **Unified stream processor** → Automatically calls `updateStatusIndicator(displayName, stageType)`
3. **Frontend displays** → Shows backend-provided text with appropriate styling and animation
4. **Backend completes** → `stage_end` chunk automatically clears the indicator

### **No Frontend Assumptions**
- ❌ **Removed**: Manual `setIndicator('Reasoning...', 'reasoning_start')` calls
- ❌ **Removed**: Complex timing logic and minimum display duration
- ❌ **Removed**: Hardcoded status text like "Thinking...", "Processing...", "Completed"
- ✅ **Current**: Pure backend-driven text via `display_config.title`
- ✅ **Current**: Frontend provides only styling (colors, icons, animations) based on status type

### **Simplified Architecture**
```
Backend Stage Start → display_config.title → Unified Stream → Status Indicator
     ↓                      ↓                    ↓              ↓
"Analyzing request..."  → JSON chunk →    updateStatusIndicator → "Analyzing request..." + spinner
```

This eliminates race conditions between frontend assumptions and backend reality, ensuring the UI always reflects exactly what the backend is doing.

## Retrieval System Integration

- **RetrievalMixin**: The backend now uses a `RetrievalMixin` to encapsulate retrieval toggling and delegate to the global `retrieve_context` function. This ensures a clean and modular agent API.
- **KnowledgeBaseRegistry**: Knowledge bases are managed globally via the `KnowledgeBaseRegistry`, ensuring efficient resource sharing across agents.
- **Backend-Driven Rendering**: The retrieval phase is fully integrated into the backend-driven rendering system, allowing the frontend to display retrieval results seamlessly. 

## Architecture

The frontend is built as a **Backend-Driven Rendering Engine** using Vue 3 + TypeScript. The core principle is that the backend controls what gets displayed and how, while the frontend acts as a pure rendering layer.

### Key Principles

1. **Backend-Driven**: All display logic comes from the backend via `DisplayConfig`
2. **Universal Timeline**: Single chronological view of all events
3. **Component Registry**: Dynamic component selection based on backend instructions
4. **Streaming Support**: Real-time updates via WebSocket
5. **Type Safety**: Full TypeScript coverage with strong typing

## Component Architecture

### Core Components (4)

#### 1. **TopBar.vue** - Application Header
- **Purpose**: Main navigation and branding
- **Props**: None
- **Features**: Logo, navigation links, responsive design
- **Location**: `src/components/TopBar.vue`

#### 2. **SideNav.vue** - Sidebar Navigation  
- **Purpose**: Primary navigation and chat history
- **Props**: `isCollapsed: boolean`
- **Emits**: `toggle-collapse`
- **Features**: Collapsible sidebar, recent conversations, new chat button
- **Location**: `src/components/SideNav.vue`

#### 3. **Settings.vue** - Application Settings
- **Purpose**: User preferences and configuration
- **Props**: None
- **Features**: Theme settings, API configuration
- **Location**: `src/components/Settings.vue`

#### 4. **ToolSelector.vue** - Tool Selection Interface
- **Purpose**: Browse and select available tools
- **Props**: None
- **Features**: Tool categorization, search, descriptions
- **Location**: `src/components/ToolSelector.vue`

### Chat System Components (11)

#### **ChatInterface.vue** - Main Chat Container
- **Purpose**: Primary chat interface and message handling
- **Props**: None
- **Features**: Message input, conversation display, real-time updates
- **Key Methods**:
  - `sendMessage()` - Send user message
  - `handleStreamingUpdate()` - Process real-time updates
- **Location**: `src/components/chat/ChatInterface.vue`

#### **MessageDisplay.vue** - Individual Message Rendering
- **Purpose**: Render individual chat messages
- **Props**: 
  - `message: ChatMessage` - Message data
  - `isStreaming: boolean` - Streaming state
- **Features**: User/assistant message styling, timestamp display
- **Location**: `src/components/chat/MessageDisplay.vue`

#### **ToolProgressDisplay.vue** - Tool Execution Progress
- **Purpose**: Display real-time tool execution progress
- **Props**:
  - `progress: ToolProgressState` - Progress data
  - `toolName: string` - Tool identifier
- **Emits**: `toggleExpansion` - Expand/collapse details
- **Features**: 
  - **Enhanced Animations**: Gentle pulse, shimmer effects, staggered entrance
  - **Progress Visualization**: Progress bars with gradient and shimmer
  - **Phase Timeline**: Visual timeline of execution phases
  - **Status Indicators**: Color-coded status with animations
  - **Hover Effects**: Smooth scale and shadow transitions
- **Key Animations**:
  - `animate-pulse-gentle` - Subtle pulsing for active elements
  - `animate-slide-down` - Smooth expansion animation
  - `animate-slide-in-staggered` - Staggered phase entrance
  - `progress-bar-gradient` - Shimmer effect on progress bars
- **Location**: `src/components/chat/ToolProgressDisplay.vue`

#### **MessageContainer.vue** - Message Wrapper
- **Purpose**: Container for message display with expansion controls
- **Props**: 
  - `message: ChatMessage` - Message data
- **Emits**: 
  - `retry` - Retry failed message
  - `toggle-expansion` - Toggle message expansion
  - `toggle-tool-expansion` - Toggle tool details
- **Location**: `src/components/chat/MessageContainer.vue`

#### **WelcomeScreen.vue** - Initial Chat State
- **Purpose**: Welcome message and getting started guide
- **Props**: 
  - `onSendMessage: Function` - Message send handler
- **Emits**: `send-message` - Send welcome message
- **Features**: Example prompts, feature highlights
- **Location**: `src/components/chat/WelcomeScreen.vue`

### Generic Display Components (7)

#### **GenericComponentRegistry.vue** - Dynamic Component Router
- **Purpose**: Route events to appropriate display components based on backend instructions
- **Props**: 
  - `event: UnifiedTimelineEvent` - Event data
- **Features**: 
  - Dynamic component selection via `DisplayConfig`
  - Fallback to `StructuredContentComponent`
  - Legacy capability support
- **Component Mapping**:
  ```typescript
  const componentMap = {
    'tool_execution': 'ToolDisplay',
    'structured_content': 'StructuredContentComponent',
    'knowledge_display': 'KnowledgeDisplay',
    // ... other mappings
  }
  ```
- **Location**: `src/components/generic/GenericComponentRegistry.vue`

#### **StructuredContentComponent.vue** - Universal Content & Tool Result Display
- **Purpose**: Universal component for rendering structured content AND tool results with professional styling
- **Props**: 
  - `event: UnifiedTimelineEvent` - Event with display config and data
- **Enhanced Features**:
  - **Professional Tool Result Display**: ChatGPT-inspired styling with gradients, shadows, and hover effects
  - **Smart Result Formatting**: Automatic JSON formatting, text rendering, and type detection
  - **Tool Arguments Display**: Formatted JSON arguments with syntax highlighting
  - **Result Type Badges**: Visual indicators for result types (JSON, text, object, etc.)
  - **Status Indicators**: Color-coded status badges (completed, streaming, error)
  - **Enhanced Animations**: Sophisticated animations from ToolProgressDisplay ready for progress integration
  - **Dynamic Sections**: Backend-defined content sections
  - **Key Points**: Bullet point lists
  - **Summary Blocks**: Highlighted summary content
  - **Confidence Indicators**: Score/confidence display
  - **Enhanced Object Display**: Professional structured data presentation
  - **Responsive Design**: Mobile-optimized with proper breakpoints
  - **Accessibility**: Focus states and reduced motion support
- **Animation System**: 
  - `animate-pulse-gentle`: Subtle pulsing for active elements
  - `animate-ping`: Glow effects for status indicators  
  - `animate-slide-down`: Smooth expansion animations
  - `animate-fade-in`: Gentle fade-in effects
  - `animate-slide-in-staggered`: Sequential entrance animations
  - `progress-bar-gradient`: Shimmer effects for progress bars
- **Future Ready**: Prepared for tool progress display integration when backend provides progress data structure
- **DisplayConfig Support**:
  - `title` - Dynamic titles for tools and content
  - `description` - Tool descriptions and context
  - `metadata.sections` - Custom content sections
  - `metadata.key_points` - Bullet point lists
  - `metadata.summary` - Summary blocks
  - `metadata.confidence` - Confidence scores
  - `component_type` - Determines display mode (tool vs content)
- **Backend Integration**:
  - Automatically detects tool results via `event.type === 'tool_call'`
  - Handles both `event.data.result` (tool results) and `event.data.structuredResult` (parsed content)
  - Supports `event.data.toolData` for tool metadata (name, arguments)
- **Location**: `src/components/generic/StructuredContentComponent.vue`

#### **ToolDisplay.vue** - Tool Execution Display
- **Purpose**: Display tool execution results and progress
- **Props**: 
  - `group: GroupedToolResponse` - Grouped tool data
- **Emits**: `toggleToolExpansion` - Toggle tool details
- **Features**: 
  - Tool result display
  - Progress integration via `ToolProgressDisplay`
  - Expandable details
  - Error handling
- **Location**: `src/components/chat/displays/ToolDisplay.vue`

### Shared Utility Components (4)

#### **UnifiedTimeline.vue** - Event Timeline
- **Purpose**: Display chronological timeline of all events
- **Props**: 
  - `events: UnifiedTimelineEvent[]` - Timeline events
- **Features**: 
  - Chronological ordering
  - Event type routing via `GenericComponentRegistry`
  - Smooth scrolling
  - Real-time updates
- **Location**: `src/components/shared/timeline/UnifiedTimeline.vue`

#### **ContentDisplay.vue** - Universal Content Wrapper
- **Purpose**: Universal wrapper for all content types with consistent styling
- **Props**: 
  - `event: UnifiedTimelineEvent` - Event data
  - `errorMessage: string` - Error message
  - `emptyMessage: string` - Empty state message
- **Features**: 
  - Consistent error/empty states
  - Streaming support
  - DisplayConfig integration
- **Slots**: 
  - `#content="{ data, isStreaming, displayConfig }"` - Content slot
- **Location**: `src/components/shared/content/ContentDisplay.vue`

#### **KnowledgeDisplay.vue** - Knowledge Base Results
- **Purpose**: Display knowledge base search results
- **Props**: 
  - `event: UnifiedTimelineEvent` - Knowledge event
- **Features**: 
  - Document list display
  - Source attribution
  - Chunk information
  - Link extraction
- **Data Structure**:
  ```typescript
  interface KnowledgeDocument {
    content: string;
    metadata: {
      source_file?: string;
      source_url?: string;
      chunk_number?: number;
    };
  }
  ```
- **Location**: `src/components/shared/content/KnowledgeDisplay.vue`

## State Management

### **useChatState.ts** - Chat State Management
- **Purpose**: Centralized chat state management
- **Key State**:
  - `messages: ChatMessage[]` - Chat messages
  - `isStreaming: boolean` - Streaming state
  - `indicatorState: IndicatorState` - UI indicators
- **Key Methods**:
  - `addMessage()` - Add new message
  - `updateStreamingMessage()` - Update streaming content
  - `setIndicator()` - Update UI indicators
- **Location**: `src/composables/useChatState.ts`

### **useChatApiAndStream.ts** - API Integration
- **Purpose**: Handle chat API calls and WebSocket streaming
- **Key Methods**:
  - `sendMessage()` - Send message to backend
  - `handleStreamingChunk()` - Process streaming updates
  - `connectWebSocket()` - Establish WebSocket connection
- **Location**: `src/composables/useChatApiAndStream.ts`

### **useUniversalDisplay.ts** - Display Utilities
- **Purpose**: Universal display utilities and configurations
- **Key Methods**:
  - `getStatusBadge()` - Get status badge configuration
  - `getComponentForEvent()` - Get component for event type
- **Location**: `src/composables/useUniversalDisplay.ts`

## Type System

### Core Types

#### **UnifiedTimelineEvent** - Universal Event Structure
```typescript
interface UnifiedTimelineEvent {
  id: string;
  type: string;
  timestamp: string;
  status: 'streaming' | 'completed' | 'failed';
  data: {
    content: string;
    result?: any;
    structuredResult?: any;
    toolData?: {
      name: string;
      arguments: Record<string, any>;
    };
  };
  metadata?: {
    display_config?: DisplayConfig;
    [key: string]: any;
  };
}
```

#### **DisplayConfig** - Backend Display Instructions
```typescript
interface DisplayConfig {
  component_type: string;
  title?: string;
  description?: string;
  priority?: 'high' | 'normal' | 'low';
  metadata?: {
    sections?: Array<{
      title: string;
      content: string;
    }>;
    key_points?: string[];
    summary?: string;
    confidence?: number;
    [key: string]: any;
  };
}
```

#### **ToolProgressState** - Tool Progress Data
```typescript
interface ToolProgressState {
  current_phase?: string;
  is_expanded: boolean;
  phases: ToolPhase[];
}

interface ToolPhase {
  phase: string;
  phase_name: string;
  status: 'pending' | 'running' | 'completed' | 'failed';
  visual: VisualTreatment;
  message: string;
  duration_ms?: number;
  metadata: Record<string, any>;
}
```

## Animation System

### Enhanced Progress Animations

The `ToolProgressDisplay.vue` component features a sophisticated animation system:

#### **Core Animations**
- **`animate-pulse-gentle`**: Subtle pulsing for active elements (2.5s cycle)
- **`animate-ping`**: Glow effects for status indicators
- **`animate-slide-down`**: Smooth expansion animation (0.3s)
- **`animate-fade-in`**: Gentle fade-in for new content (0.4s)
- **`animate-slide-in-staggered`**: Staggered entrance for phase items

#### **Progress Bar Effects**
- **Gradient Progress**: Blue to emerald gradient
- **Shimmer Effect**: Moving highlight across progress bar
- **Smooth Transitions**: 500ms easing for progress updates

#### **Interactive Animations**
- **Hover Scale**: Gentle scale (1.02x) on hover
- **Icon Scaling**: 1.1x scale for interactive icons
- **Shadow Transitions**: Smooth shadow changes
- **Color Transitions**: Smooth color state changes

#### **Status Indicators**
- **Running**: Blue with gentle pulse + ping glow
- **Completed**: Emerald with celebration ping
- **Failed**: Red with static display
- **Pending**: Gray with no animation

### Animation Performance
- **Hardware Acceleration**: All animations use `transform` and `opacity`
- **Reduced Motion**: Respects user's motion preferences
- **Smooth Timing**: `cubic-bezier(0.4, 0, 0.2, 1)` for natural feel
- **Staggered Loading**: 100ms delays for sequential items

## Development Guidelines

### Adding New Components

1. **Create Component File**:
   ```bash
   # For display components
   src/components/generic/YourComponent.vue
   
   # For chat-specific components  
   src/components/chat/YourComponent.vue
   
   # For shared utilities
   src/components/shared/YourComponent.vue
   ```

2. **Component Template**:
   ```vue
   <script setup lang="ts">
   import { computed } from 'vue';
   import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
   
   // Props with strong typing
   const props = defineProps<{
     event: UnifiedTimelineEvent;
   }>();
   
   // Emits declaration
   const emit = defineEmits<{
     (e: 'action', data: any): void;
   }>();
   
   // Computed properties
   const displayData = computed(() => {
     return props.event?.data?.structuredResult;
   });
   </script>
   
   <template>
     <div class="your-component">
       <!-- Component content -->
     </div>
   </template>
   
   <style scoped>
   .your-component {
     /* Component styles */
   }
   </style>
   ```

3. **Register in ComponentRegistry**:
   ```typescript
   // In GenericComponentRegistry.vue
   const componentMap = {
     'your_component_type': 'YourComponent',
     // ... existing mappings
   };
   ```

### Backend Integration

1. **DisplayConfig Usage**:
   ```python
   # Backend - create display config
   display_config = DisplayConfig(
       component_type="your_component_type",
       title="Your Component Title",
       metadata={
           "custom_field": "value",
           "sections": [
               {"title": "Section 1", "content": "Content"}
           ]
       }
   )
   ```

2. **Frontend - consume display config**:
   ```vue
   <script setup lang="ts">
   const displayConfig = computed(() => {
     return props.event?.metadata?.display_config;
   });
   
   const customField = computed(() => {
     return displayConfig.value?.metadata?.custom_field;
   });
   </script>
   ```

### Animation Guidelines

1. **Use Existing Classes**: Prefer existing animation classes
2. **Hardware Acceleration**: Use `transform` and `opacity` for animations
3. **Timing**: Use consistent timing functions
4. **Accessibility**: Respect `prefers-reduced-motion`
5. **Performance**: Avoid animating layout properties

### Testing Components

1. **Component Testing**:
   ```bash
   npm run test:unit -- YourComponent.spec.ts
   ```

2. **Visual Testing**: 
   ```bash
   npm run dev
   # Navigate to component in Storybook or dev environment
   ```

3. **Integration Testing**:
   ```bash
   npm run test:e2e
   ```

## Performance Considerations

### Optimization Strategies

1. **Lazy Loading**: Components load on demand
2. **Virtual Scrolling**: For large message lists
3. **Memoization**: Computed properties cache results
4. **Debounced Updates**: Streaming updates are debounced
5. **Animation Performance**: Hardware-accelerated animations

### Bundle Size

- **Core Bundle**: ~150KB gzipped
- **Component Chunks**: Lazy-loaded as needed
- **Dependencies**: Minimal external dependencies
- **Tree Shaking**: Unused code eliminated

### Memory Management

- **Event Cleanup**: WebSocket listeners cleaned up
- **Component Lifecycle**: Proper cleanup in `onUnmounted`
- **State Management**: Efficient state updates
- **DOM Updates**: Minimal DOM manipulation

## Troubleshooting

### Common Issues

1. **Component Not Rendering**:
   - Check `DisplayConfig.component_type` matches registry
   - Verify event structure matches `UnifiedTimelineEvent`
   - Check console for TypeScript errors

2. **Animations Not Working**:
   - Verify CSS classes are applied
   - Check for conflicting styles
   - Ensure hardware acceleration is enabled

3. **Streaming Issues**:
   - Check WebSocket connection
   - Verify event format matches expected structure
   - Check network tab for connection issues

### Debug Tools

1. **Vue DevTools**: Component inspection and state debugging
2. **Browser DevTools**: Network, performance, and console debugging
3. **TypeScript**: Compile-time error checking
4. **ESLint**: Code quality and consistency

## Future Enhancements

### Planned Features

1. **Enhanced Animations**: More sophisticated micro-interactions
2. **Accessibility**: Full WCAG 2.1 AA compliance
3. **Performance**: Further optimization for large conversations
4. **Mobile**: Enhanced mobile experience
5. **Themes**: Multiple visual themes
6. **Offline**: Offline functionality support

### Architecture Evolution

1. **Component Library**: Extract reusable components
2. **Design System**: Comprehensive design system
3. **Testing**: Expanded test coverage
4. **Documentation**: Interactive component documentation
5. **Performance**: Advanced performance monitoring 

## 🔄 **Recent Achievement: Tool Call Data Format Standardization**

### ✅ **Unified Tool Call Processing**

The frontend now handles standardized tool call data format with intelligent sub-agent detection:

#### **Tool Call Helper Functions (`toolCallHelpers.ts`)**
- **`getToolCallData()`**: Extract clean data from enriched OpenAI format
- **`isSubAgent()`**: Intelligent sub-agent detection via `_context.tool_type`
- **`getToolName()`, `getToolArguments()`, `getToolType()`**: Safe property access
- **`groupToolCallsByBatch()`, `filterToolCallsByType()`**: Advanced grouping and filtering
- **`formatToolArguments()`**: Pretty-print arguments for display

#### **Enhanced Type System**
```typescript
interface EnrichedToolCall extends ToolCall {
  _context?: {
    tool_type?: 'regular' | 'sub_agent';
    execution_context?: any;
    stream_handler?: any;
  };
}
```

#### **Component Integration**
- **ToolDisplay.vue**: Uses helper functions for argument formatting
- **Chat State**: Updated interfaces support enriched tool calls
- **Stream Processing**: Compatible via unified timeline system

#### **Benefits**
- ✅ **Type Safety**: Strong TypeScript support for enriched format
- ✅ **Backward Compatibility**: Graceful handling of legacy formats
- ✅ **Sub-Agent Awareness**: Visual distinction for sub-agent calls
- ✅ **Clean Separation**: Helper functions isolate format complexity

// ... existing code ... 