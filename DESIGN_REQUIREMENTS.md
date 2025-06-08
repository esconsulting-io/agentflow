# Agent Framework Requirements

## Core Functional Requirements

### Multi-Agent System
- **Master-Sub Agent Architecture**: Master agents can invoke sub-agents as specialized tools
- **Agent Isolation**: Each agent maintains its own conversation state and capabilities
- **Hierarchical Execution**: Support nested agent calls with proper context propagation
- **Sub-Agent Independence**: Sub-agents operate independently but can receive context from master
- **Direct Streaming**: Sub-agents stream directly to client, not through master agent middleware
- **Conversation Separation**: Master and sub-agents maintain completely separate conversation histories
-**Nested Agents**: The system should support adding any number of sub-agents that are registered to our master agent OR other sub-agents

### Real-Time Streaming
- **Universal Streaming**: All agent outputs stream to frontend in real-time
- **Chunk-Based Protocol**: Structured chunks for different event types (content, tools, thinking, etc.)
- **Direct Routing**: All agent outputs stream directly to client without middleware queues
- **Dual Mode Support**: Both streaming and non-streaming execution modes

### Streaming Event Types
- **Master Agent Events**: Content, thinking, planning, reflection, refinement → Client
- **Tool Execution Events**: Tool start/end, progress, errors → Client  
- **Tool Progress Events**: Real-time execution phase updates from tools → Client
- **Sub-Agent Events**: All sub-agent outputs (planning, content, tools, thinking, reflection) → Client
- **Final Results**: Master Agent final response → Client
- **Sequencing Metadata**: Rich metadata in each chunk for frontend ordering and reconstruction

### Tool Execution
- **Parallel Execution**: Multiple tools can execute concurrently  
  • Concurrent `tool_start` chunks that belong to the same logical LLM request MUST share the same `tool_request_batch_id`. The frontend groups those calls into a single `tool_call_block` with an array of `groupedToolResponses` for display.
- **Serial Execution**: Tools can execute in sequence when dependencies exist
- **Mixed Execution**: Support both parallel and serial patterns within same conversation
- **Tool Types**: Regular tools, sub-agents, and future tool types
- **Error Isolation**: Tool failures don't crash the entire conversation
- **Retry Feedback**: Failed tool calls should trigger visual indicators and expose retry options to the user
- **Tool Cancellation**: Allow agents or users to cancel long-running or stalled tools mid-execution, with proper cleanup and event notification
- **Direct Results**: Tools return results directly without middleware processing

### Tool Progress Streaming
- **Real-Time Progress**: Tools provide live execution phase updates to prevent "hanging" appearance
- **Phase Tracking**: Tools report distinct execution phases (planning, search, analysis, synthesis, etc.)
- **Progress Metadata**: Rich metadata including duration, iteration counts, quality scores, error details
- **Visual Transparency**: Users see exactly what tools are doing during execution
- **Extensible Framework**: Simple API for tool authors to add progress streaming
- **Error Reporting**: Clear progress updates for failed phases with detailed error context
- **Auto-Expansion**: Progress displays auto-expand on first update for immediate visibility
- **Timeline Display**: Chronological phase progression with status indicators and durations
- **Tool-Specific Phases**: Custom progress phases per tool type (research, analysis, data processing)
- **Non-Intrusive**: Progress streaming is optional and doesn't affect tool functionality

### Agent Capabilities
- **Planning**: Pre-execution planning phase with structured output
- **Thinking**: Step-by-step reasoning during tool execution
- **Reflection**: Post-response quality assessment and refinement
- **Customization**: Each agent can enable/disable capabilities independently
- **Extensibility**: New capabilities can be added via mixin pattern

### Conversation Management
- **Multi-Turn Support**: Handle extended conversations with context
- **History Management**: Maintain conversation history with proper context
- **Context Propagation**: Pass relevant context between agents and tools
- **State Isolation**: Each conversation maintains independent state
- **ID Tracking**: All execution elements (messages, tools, sub-agents) must include globally unique IDs and reference their parent_call_id and root_call_id for tracing lineage
- **Hierarchical Context**: Clear parent-child relationships in execution context

### Error Handling
- **Graceful Degradation**: System continues operating despite individual failures
- **Structured Errors**: Consistent error format across all components
- **Error Recovery**: Retry mechanisms for transient failures
- **Error Reporting**: Clear error messages for both users and developers
- **System Errors**: Parsing, network, or stream-level errors trigger fallback handlers
- **Execution Errors**: Agent or tool-specific issues are localized and stream error chunks with relevant metadata
- **Direct Error Streaming**: Errors stream directly to client with full context

## Frontend Integration Requirements

- **Component Isolation**: Each streamable unit (planning, thinking, etc.) is isolated in its own collapsible frontend component

### Chunk Sequencing
- **Timestamp-Based Ordering**: Each chunk includes precise timestamp for chronological reconstruction
- **Sequence Numbers**: Global sequence numbers across all agents for ordering
- **Stream Identification**: Unique stream IDs per agent run for grouping
- **Chunk Attribution**: Clear identification of which agent produced each chunk

### Real-Time Processing
- **Immediate Rendering**: Process and display chunks as they arrive
- **Out-of-Order Handling**: Handle chunks that arrive out of sequence
- **State Reconstruction**: Ability to reconstruct complete conversation state from chunks
- **Tool Call Tracking**: Track hierarchical tool call relationships and states

### UI State Management  
- **Agent Indicators**: Show which agents are currently active/thinking
- **Tool Progress**: Display tool execution progress and states
- **Thinking Visualization**: Render agent thinking processes distinctly
- **Error Display**: Clear error presentation with full context

## Developer Experience Requirements

### Easy Authoring
- **Decorator-Based**: Simple decorators for tools and agents and clients (`@tool`, `@agent`, `@client`)
- **Auto-Discovery**: Automatic registration and schema generation
- **Type Safety**: Full TypeScript/Python type support
- **Hot Reload**: Development changes reflected immediately

### Tool Development
- **Function-Based**: Tools defined as simple async functions
- **Auto-Schema**: Automatic Pydantic schema generation from signatures
- **Documentation**: Inline documentation support with examples
- **Retry Logic**: Built-in retry configuration per tool
- **Direct Results**: Tools return results directly without wrapper objects
- **JSON Serializable**: All tool return values MUST be JSON serializable for conversation history storage. Pydantic models should use `.model_dump(mode='json', exclude_none=True)` before yielding
- **Progress Streaming**: Simple `ToolProgress` helpers for real-time updates
- **Phase Management**: Easy-to-use API for reporting execution phases
- **Metadata Support**: Rich progress metadata without complex setup
- **Error Integration**: Seamless error reporting within progress phases

### Agent Development  
- **Class-Based**: Agents defined as classes inheriting from BaseAgent and Mixins
- **Configuration**: Declarative configuration via decorators
- **Capability Mixins**: Easy capability addition via inheritance
- **Sub-Agent Registration**: Simple decorator for master-sub relationships
- **Stream Connection**: Easy connection to client streams for direct output

### Client Development
- **Protocol Flexibility**: Support multiple client implementations
- **Event Streaming**: Real-time event stream consumption
- **State Management**: Client-side state management utilities
- **Error Handling**: Client-side error recovery patterns
- **Sequencing Utilities**: Built-in chunk sequencing and reconstruction tools

## Technical Requirements

### Architecture
- **Protocol-Based**: Interface segregation for flexibility
- **Async-First**: Full async/await support throughout
- **Type-Safe**: Strong typing with runtime validation
- **Modular**: Clear separation of concerns between components
- **Queue-Free**: Eliminate async queue processing between agents

### Performance
- **Concurrent Execution**: Efficient parallel processing
- **Memory Management**: Bounded resources and cleanup
- **Resource Limits**: Configurable timeouts and limits
- **Streaming Efficiency**: Minimal latency in event delivery
- **Direct Communication**: No middleware bottlenecks

### Observability
- **Call Tracking**: Hierarchical execution tracking with comprehensive IDs
- **Structured Logging**: Rich, queryable logs
- **Metrics**: Performance and usage metrics
- **Debugging**: Clear debugging capabilities with linear execution paths

### Data Management
- **Chunk Metadata**: Must include `timestamp`, `agent_name`, `execution_level`, and `call_id` at minimum
- **Conversation Persistence**: Store all conversation data
- **History Reconstruction**: Rebuild complete chat state from database (DB to be implemented later, for now recreate history from the frontend)
- **Memory Integration**: Support for short/long-term memory injection (to be added later)
- **Flexible Schemas**: Extensible data models for future features
- **Chunk Metadata**: Rich metadata storage for frontend reconstruction

## Design Philosophy Requirements

### Readability
- **Comments**: Always ensure our files have appropriate docstrings, type hints, and comments
- **Imports**: Keep our imports clean and limited to the functionality we actually need

### User Experience
- **Modern Interface**: Sleek, fresh, contemporary design
- **Interactive Elements**: Bias towards interactivity and animation
- **Wow Factor**: Always aim for delightful user experiences
- **Progressive Disclosure**: Show information as needed
- **Real-Time Feedback**: Immediate visual feedback for all agent, sub agent, and tool activities

## UI/UX & Component Design Principles (Inspired by ChatGPT)

To achieve a sleek, modern, ChatGPT-style user experience, we follow these principles:

### 🧱 Component Composition
- **Atomic Design**: Follow atomic design principles (Atoms → Molecules → Organisms) for reusable, isolated components.
- **Single Responsibility**: Each component should focus on a single piece of functionality.
- **Slot-Based Layouts**: Use layout components with named slots to allow flexible composition.
- **Composable Props**: Prefer `children`, render props, and context-based composition over tightly coupled internal logic.

### 🧼 Visual Design
- **Whitespace Over Borders**: Use padding and whitespace to separate elements rather than visible borders.
- **Subtle Depth**: Apply soft shadows, layering, and blur to signal hierarchy and interactivity.
- **Progressive Disclosure**: Collapsible sections and expandable thought processes should animate smoothly and encourage exploration.

### 🎯 Interactivity
- **Click-to-Focus Feedback**: Buttons and containers should respond visually (e.g., hover pulse, shadow).
- **Hover States**: Provide visual feedback on all interactive elements (icons, accordions, tool outputs).
- **Shimmer Effects**: Use skeleton loaders or shimmer animations for streamed or pending content.
- **Animated Status**: Animate "Thinking...", "Planning...", etc., using shimmer text, bouncing dots, or glow.

### 📱 Responsiveness
- **Mobile-First Design**: Prioritize legibility and usability on smaller screens; collapse nested trees by default.
- **Breakpoint Adaptability**: Use media queries to adjust layout, padding, and interactive affordances.
- **Touch-Friendly Targets**: Ensure buttons and icons meet 44px minimum touch size for mobile accessibility.

### 🎨 Design Tokens & Styling
- **Tailwind or Tokens-Driven CSS**: Centralize spacing, colors, typography, and transitions using design tokens.
- **Unified Timing Curves**: Use consistent animation duration and easing (e.g., `ease-in-out 200ms`).
- **Dark Mode**: Fully support dark/light modes using Tailwind `dark:` class or prefers-color-scheme media queries.
- **Neutral Text Colors ONLY**: Never use colored text for content, syntax highlighting, or decorative purposes. All text must use neutral grays (#374151, #6b7280, #9ca3af, etc.). Color should only appear in backgrounds, borders, and status indicators - never in text content.

### 📦 State & Event Handling
- **Local State Isolation**: Components should avoid unnecessary re-renders by managing their own local state.
- **Stream-Aware Updates**: Ensure streaming content renders progressively without full redraws or flicker.
- **Debounced Transitions**: Add debounce or slight delays to smooth hover and indicator transitions.

### ✅ ChatGPT Interaction Patterns to Emulate
- Streaming assistant responses with animated typing cursor.
- Sticky message input bar at the bottom of the viewport.
- Collapsible tool/agent sections with nested visual hierarchy.
- Automatic scrolling that pauses on user interaction.
- Distinct indicators for active agents, tools, and reflections.
- **Strategic emoji usage**: Use emojis judiciously to enhance clarity and visual appeal, following ChatGPT patterns:
  - Tool type indicators (🔍 for search, ☁️ for cloud services, 🌤️ for weather, etc.)
  - Status indicators (✅ completed, ❌ error, ⏳ processing)
  - Progress phase indicators (🎯 planning, 🧠 analysis, 📝 synthesis)
  - Interaction types (🤖 sub-agent requests)
  - Quality metrics (🎯 high confidence, ✅ good quality, 📈 improving)
  - Avoid excessive emoji usage - prioritize clarity and professional appearance
- **Tool Progress Displays**: Expandable timeline showing real-time execution phases
- **Progress Indicators**: Visual status for started/active/completed/failed phases
- **Phase Metadata**: Duration, iteration counts, and contextual information display


### Code Philosophy
- **Less is More**: Optimize for simplicity and minimal code
- **Readability First**: Slightly more code acceptable for clarity
- **Maintainability**: Easy to understand and modify
- **Extensibility**: Built for future enhancement
- **Composition over Inheritance**: Default to composition to avoid deep inheritance chains in agents/capabilities
- **Direct Communication**: Prefer direct communication over complex middleware
- **Best Practices**: Default to programming best practices and pythonic solutions where possible

## Future Requirements (Design Considerations)

### Memory System (to be added later)
- **Short-Term Memory**: Recent context injection
- **Long-Term Memory**: Persistent knowledge injection  
- **Relevance Filtering**: Inject only relevant memory
- **Memory Types**: Support different memory categories

### Database Integration (just mock for now and leave placeholders)
- **MySQL Storage**: Primary data storage in MySQL
- **Complete Reconstruction**: Recreate entire chat from database
- **Real-Time Sync**: Live database updates during conversations
- **Query Optimization**: Efficient data retrieval patterns
- **Chunk Storage**: Store all chunk metadata for complete reconstruction

## Implementation Status (Current)

### ✅ **Tool Progress Streaming Framework - COMPLETE**
**Status**: Fully operational across backend, frontend, and end-to-end integration

**Backend Implementation**:
- ✅ `ToolProgressChunk` model with complete metadata support
- ✅ `ToolProgress` static helper class with phase management  
- ✅ General `ToolProgress` helpers for all tool types (simple and generalizable)
- ✅ Automatic routing through `tool_executor` infrastructure
- ✅ Full error handling and failure reporting

**Frontend Implementation**:
- ✅ `ToolProgressDisplay.vue` component with expandable timeline
- ✅ Progress state management in `useToolStateandLogic.ts`
- ✅ Chunk routing in `useChatApiAndStream.ts`
- ✅ TypeScript integration with proper type definitions
- ✅ Auto-expansion and visual indicators

**Tool Integration**:
- ✅ Complete `deep_research` tool refactoring with 5 distinct phases
- ✅ Replaced cognitive phase conflicts with tool-specific progress
- ✅ Rich metadata including duration, quality scores, iteration counts
- ✅ Comprehensive error handling for all execution scenarios

**Testing & Validation**:
- ✅ Comprehensive integration test suite (5 test categories)
- ✅ End-to-end verification of complete data flow
- ✅ Error handling and edge case testing
- ✅ Frontend compatibility validation

**User Experience**:
- ✅ Real-time progress visibility during tool execution
- ✅ Eliminates "hanging" appearance with "Processing..." status
- ✅ Beautiful, responsive UI with progress timelines
- ✅ Phase-specific metadata display (durations, counts, scores)
- ✅ Transparent error reporting with detailed context

**Developer Experience**:
- ✅ Simple API for tool authors (`ToolProgress.start()`, `complete()`, etc.)
- ✅ Extensible framework for any tool type
- ✅ Comprehensive documentation and best practices
- ✅ Non-intrusive integration (optional for tools)

**Ready For**: Production deployment, additional tool integrations, real-world usage testing