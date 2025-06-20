# Agent Framework Requirements

## Core Functional Requirements

### Multi-Agent System
- **Master-Sub Agent Architecture**: Master agents can invoke sub-agents as specialized tools
- **Agent Isolation**: Each agent maintains its own conversation state and capabilities
- **Hierarchical Execution**: Support nested agent calls with proper context propagation
- **Sub-Agent Independence**: Sub-agents operate independently but can receive context from master
- **Direct Streaming**: Sub-agents stream directly to client, not through master agent middleware
- **Conversation Separation**: Master and sub-agents maintain completely separate conversation histories
- **Nested Agents**: The system should support adding any number of sub-agents that are registered to our master agent OR other sub-agents

### Real-Time Streaming
- **Universal Streaming**: All agent outputs stream to frontend in real-time
- **Chunk-Based Protocol**: Structured chunks for different event types (content, tools, thinking, etc.)
- **Direct Routing**: All agent outputs stream directly to client without middleware queues
- **Dual Mode Support**: Both streaming and non-streaming execution modes
- **Token-Level Streaming**: In streaming mode, LLM responses are streamed token-by-token as they arrive
- **Separate Code Paths**: Distinct streaming (`create_stream`) and non-streaming (`create_completion`) implementations
- **Efficient Buffering**: Streaming mode buffers tool calls while emitting content tokens immediately

### Streaming Event Types
- **Master Agent Events**: Content, thinking, planning, reflection, refinement → Client
- **Tool Execution Events**: Tool start/end, progress, errors → Client  
- **Sub-Agent Events**: All sub-agent outputs (planning, content, tools, thinking, reflection) → Client
- **Final Results**: Master Agent final response → Client
- **Sequencing Metadata**: Rich metadata in each chunk for frontend ordering and reconstruction

### Tool Execution
- **Parallel Execution**: Multiple tools can execute concurrently  
  • Concurrent `tool_start` chunks that belong to the same logical LLM request MUST share the same `tool_request_batch_id`. The frontend groups those calls using the unified timeline system for chronological display.
- **Serial Execution**: Tools can execute in sequence when dependencies exist
- **Mixed Execution**: Support both parallel and serial patterns within same conversation
- **Tool Types**: Regular tools, sub-agents, and future tool types
- **Error Isolation**: Tool failures don't crash the entire conversation
- **Retry Feedback**: Failed tool calls should trigger visual indicators and expose retry options to the user
- **Tool Cancellation**: Allow agents or users to cancel long-running or stalled tools mid-execution, with proper cleanup and event notification
- **Direct Results**: Tools return results directly without middleware processing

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

### Tool Call Data Format Standardization
- **Universal OpenAI Format**: Single enriched OpenAI tool call format throughout entire system
- **Intelligent Sub-Agent Detection**: Automatic detection of sub-agents via `CallType.SUB_AGENT` inspection
- **Zero Conversion Layers**: Eliminate all format conversion functions and complex classes
- **Context Enrichment**: Extend OpenAI format with `_context` fields for execution metadata
- **API Compatibility**: Extra fields safely ignored by OpenAI API - no cleaning required
- **Testing Simplification**: Plain dictionary mocking - no hybrid objects or complex setup

### Tool Call Format Structure
```json
{
  "id": "call_123",
  "type": "function", 
  "function": {
    "name": "tool_name",
    "arguments": "{\"param\": \"value\"}"
  },
  "_context": {
    "tool_type": "sub_agent" | "regular",
    "execution_context": {...},
    "stream_handler": {...}
  }
}
```

### Tool Call Processing Requirements
- **Single Enrichment Function**: `enrich_tool_calls()` adds context fields once
- **Agent-Aware Detection**: Use agent's tool manager for accurate sub-agent detection
- **Graceful Fallback**: Fall back to global registry if agent context unavailable
- **Direct Execution**: ToolExecutor works directly with enriched format
- **Frontend Helpers**: Helper functions extract data cleanly for display

## Frontend Integration Requirements

### Unified Timeline System
- **Single Timeline**: All events (planning, thinking, tools, reflection) display on one chronological timeline
- **Registry-Driven**: Declarative configuration eliminates manual chunk routing and component mapping
- **Universal Progress**: Any stage type can emit progress chunks for rich user feedback
- **Backend Timestamps**: All ordering based exclusively on backend-provided timestamps
- **Effortless Extensibility**: New stage types require only 2 file changes (enum + registry entry)

### Component Architecture
- **Universal Component System**: StructuredContentComponent handles all content types (planning, tools, reflection, etc.) with intelligent type detection
- **Backend-Driven Rendering**: Component behavior controlled entirely by backend DisplayConfig metadata
- **Professional Tool Display**: Enhanced tool result formatting with JSON syntax highlighting, type detection, and ChatGPT-inspired styling
- **Registry-Based Routing**: GenericComponentRegistry automatically routes events to appropriate components
- **No Manual Routing**: Chunk processing handled automatically via registry configuration
- **Responsive Design**: Mobile-optimized layouts with proper touch targets and responsive breakpoints
- **Enhanced Typography**: Improved font stacks, line heights, and letter spacing for better readability
- **Visual Hierarchy**: Clear section headers, better spacing, and improved color contrast
- **Error State Enhancement**: Professional error displays with proper visual treatment for failed operations
- **Progress Display**: Rich progress visualization with status indicators, timelines, and metadata
- **JSON Formatting**: Enhanced code block styling with custom scrollbars and syntax highlighting
- **Accessibility**: Focus states, keyboard navigation, and screen reader support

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

### Testing Infrastructure
- **Simple Test Setup**: Test creation should require minimal boilerplate (<5 lines)
- **Mock Service Factory**: Easy creation of properly structured mock services
- **Test Utilities**: Comprehensive testing utilities for common scenarios
- **Clear Error Messages**: Test failures should provide actionable error messages
- **Isolated Testing**: Components should be testable in isolation without complex setup
- **Pattern Documentation**: Clear testing patterns and examples for common scenarios

### Tool Development
- **Function-Based**: Tools defined as simple async functions
- **Auto-Schema**: Automatic Pydantic schema generation from signatures
- **Documentation**: Inline documentation support with examples
- **Retry Logic**: Built-in retry configuration per tool
- **Direct Results**: Tools return results directly without wrapper objects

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

### Universal Progress System
- **Stage Progress**: Any stage type (planning, thinking, reflection, tools) can emit progress chunks
- **Context-Aware Progress**: The `progress()` function automatically detects execution context using Python's `contextvars` module
- **Simplified API**: Tools use `yield progress("message", icon="icon")` without needing to import multiple modules or manage context manually
- **Automatic Contextualization**: ToolExecutor sets execution context before tool execution, ensuring progress chunks have proper IDs and hierarchy
- **Consistent Format**: Standardized progress chunk structure across all stage types with automatic progress container management
- **Rich Feedback**: Progress messages provide detailed status during long-running operations with support for icons, metadata, and step tracking
- **Frontend Integration**: Automatic progress display via registry-driven UI components
- **Zero Configuration**: Tools don't need to manage execution context - it's automatically injected by the framework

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

### Comprehensive Status Indicator System
- **Universal Status Display**: Show real-time status for all activities including master agent processes (planning, thinking, reflection, knowledge search), sub-agent processes, tool execution, and tool progress updates
- **Backend-Driven Text**: All status text comes from backend via `display_config.title` - no hardcoded frontend text
- **ChatGPT-Style Animation**: Status indicators use subtle shimmer animation that matches ChatGPT's visual style with continuous sweep effect during active states
- **Proper Typography**: All status messages use proper ellipsis character (…) instead of triple dots (...)
- **Activity Hierarchy**: Clear visual distinction between different types of activities (cognitive phases, tool execution, sub-agent work) using appropriate icons and styling
- **Progress Granularity**: Support for detailed tool progress updates including percentage completion and custom status messages
- **Backend-Controlled History**: Completed messages display backend-provided text without animation for clean historical view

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
- **Backend-Driven Status**: Status text comes from backend `display_config.title`, with frontend providing only animation and styling based on status type

### 📱 Responsiveness
- **Mobile-First Design**: Prioritize legibility and usability on smaller screens; collapse nested trees by default.
- **Breakpoint Adaptability**: Use media queries to adjust layout, padding, and interactive affordances.
- **Touch-Friendly Targets**: Ensure buttons and icons meet 44px minimum touch size for mobile accessibility.

### 🎨 Design Tokens & Styling
- **Tailwind or Tokens-Driven CSS**: Centralize spacing, colors, typography, and transitions using design tokens.
- **Unified Timing Curves**: Use consistent animation duration and easing (e.g., `ease-in-out 200ms`).
- **Dark Mode**: Fully support dark/light modes using Tailwind `dark:` class or prefers-color-scheme media queries.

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
- Emoji/icon hints to clarify agent roles or execution steps.


### Code Philosophy
- **Less is More**: Optimize for simplicity and minimal code
- **Readability First**: Slightly more code acceptable for clarity
- **Maintainability**: Easy to understand and modify
- **Extensibility**: Built for future enhancement
- **Registry-Driven**: Prefer declarative configuration over imperative code
- **Single Source of Truth**: Centralize configuration to eliminate duplication
- **Simplification First**: Question complexity - prefer simple solutions over elaborate ones
- **Eliminate Duplication**: Remove redundant systems and converge on unified approaches
- **Composition over Inheritance**: Default to composition to avoid deep inheritance chains in agents/capabilities
- **Direct Communication**: Prefer direct communication over complex middleware
- **Best Practices**: Default to programming best practices and pythonic solutions where possible

### Critical Anti-Patterns to Avoid

#### **No Nested Defaults - EVER**
- **Rule**: Never use nested defaults like `config.get("model", "gpt-4o-mini")` in function calls
- **Rationale**: If a required configuration value is missing at execution time, we have a fundamental configuration issue that must be addressed, not masked
- **Enforcement**: All required configuration values must be defined in config files and validated at startup
- **Example**: 
  ```python
  # ❌ WRONG - Masks configuration issues
  model = llm_config.get("model", "gpt-4o-mini")
  
  # ✅ CORRECT - Fails fast if misconfigured
  model = llm_config["model"]  # Will raise KeyError if missing
  ```

#### **No Band-Aid Solutions**
- **Rule**: When encountering unexpected None values or type errors, investigate the root cause instead of applying workarounds
- **Anti-Pattern**: Adding `or default_value` to mask None values without understanding why they're None
- **Correct Approach**: Trace the data flow to find where the None is introduced and fix the source
- **Example**:
  ```python
  # ❌ WRONG - Band-aid solution that masks the real problem
  max_attempts = getattr(config, 'max_attempts', 1) or 1
  
  # ✅ CORRECT - Access the value through proper data structure
  max_attempts = (
      config.reflection_config.max_reflection_attempts 
      if config.reflection_config 
      else 1
  )
  ```

#### **Testing Must Reflect Reality**
- **Rule**: Tests that pass but don't reflect real-world usage are worse than no tests
- **Critical Principle**: Mocks must exactly match real service interfaces
- **Anti-Pattern**: 100% test success rate with 0% real-world functionality
- **Requirements**:
  - Mock services must have identical interfaces to real services
  - Integration tests with real services are mandatory
  - End-to-end tests must exercise full request-response cycles
  - Configuration validation must test actual loading and access patterns
- **Example**:
  ```python
  # ❌ WRONG - Mock doesn't match real interface
  class MockLLMService:
      async def create_completion(self, params):  # Single param
          pass
  
  # ✅ CORRECT - Mock matches real interface exactly
  class MockLLMService:
      async def create_completion(self, messages, model, temperature, ...):  # Individual params
          pass
  ```

#### **Explicit JSON Response Format Control**
- **Rule**: Use `response_format={"type": "json_object"}` only when we explicitly want JSON output
- **Application**: 
  - ✅ Capability tools (planning, reasoning, reflection) - require structured JSON
  - ❌ Regular conversation - should be natural language
  - ✅ Structured data extraction tools - require JSON output
- **Validation**: Messages requesting JSON format must contain the word "json" to satisfy OpenAI API requirements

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