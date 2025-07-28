# Modular Prompt System

A flexible, composable system for building agent prompts with drag-and-drop UI support, type-safe context injection, and agent-specific configurations.

## 🚀 Overview

The modular prompt system replaces the monolithic `DEFAULT_BASE_SYSTEM_PROMPT` with a composable architecture that supports:

- **Drag-and-drop UI assembly** via XML-tagged blocks
- **Type-safe context injection** with Pydantic models
- **Agent-specific defaults** and configurations
- **Frontend integration** with comprehensive APIs
- **Backward compatibility** with existing systems

## 📁 Architecture

```
framework/prompts/
├── blocks/                 # Reusable prompt blocks
│   ├── core/              # Fundamental blocks (role, background, etc.)
│   ├── capabilities/      # Feature-specific blocks (UI, tools, etc.)
│   ├── execution/         # Execution prompts (planning, reasoning)
│   └── context/           # Dynamic context blocks
├── builder/               # Prompt assembly system
│   ├── prompt_builder.py  # Main PromptBuilder class
│   └── registry.py        # Agent defaults registry
├── models/                # Pydantic models
│   ├── prompt_models.py   # Context injection models
│   └── builder_models.py  # Builder configuration models
├── api.py                 # Frontend API functions
└── system_prompts.py      # Legacy + new system integration
```

## 🧩 Core Components

### PromptBuilder

The main class for assembling prompts from modular blocks:

```python
from framework.prompts.builder import PromptBuilder

# Create builder with agent-specific defaults
builder = PromptBuilder("MasterAgent")

# Add custom blocks
builder.add_block(
    "custom_instructions",
    "Custom Instructions",
    PromptBlockCategory.CORE,
    content="<instructions>Your custom instructions</instructions>",
    priority=900
)

# Inject context
from framework.prompts.models import UserContext
user_context = UserContext(
    name="Alice Johnson",
    title="Customer Success Manager",
    use_case="Churn prediction"
)
builder.add_context("user", user_context)

# Build final prompt
result = builder.build(tool_manager=tool_manager)
print(result.prompt)
```

### Block System

Blocks are categorized into four types:

#### Core Blocks
Fundamental agent identity and behavior:
- `role` - Basic agent identity
- `background` - Company/platform context  
- `communication` - Communication style
- `instructions` - General behavioral instructions
- `answer_format` - Response format requirements

#### Capability Blocks
Feature-specific instructions:
- `ui_formatting` - Rich UI rendering instructions
- `data_analysis` - SQL/data handling workflows
- `tool_guidance` - Tool usage guidelines
- `error_handling` - Error recovery strategies

#### Execution Blocks
Specialized prompts for agent capabilities:
- `planning` - Planning phase prompts
- `reasoning` - Reasoning phase prompts
- `reflection` - Self-reflection prompts

#### Context Blocks
Dynamic content injection:
- `datetime` - Current date/time information
- `examples` - Example formatting
- `custom` - Arbitrary context data

### Agent Registry

Manages agent-specific default configurations:

```python
from framework.prompts.builder import AgentRegistry

# Get agent defaults
defaults = AgentRegistry.get_defaults("MasterAgent")
# Returns: {
#   "core": ["role", "background", "communication", "instructions", "answer_format"],
#   "capabilities": ["ui_formatting", "data_analysis", "tool_guidance", "error_handling"],
#   "execution": ["planning", "reasoning", "reflection"],
#   "context": ["datetime"]
# }

# Register new agent
AgentRegistry.register_agent("CustomAgent", {
    "core": ["role", "background"],
    "capabilities": ["ui_formatting"],
    "execution": [],
    "context": ["datetime"]
})
```

## 🎯 Context Injection

Type-safe context injection using Pydantic models:

```python
from framework.prompts.models import UserContext, TeamContext, CompanyContext

# User context
user = UserContext(
    name="John Doe",
    title="Customer Success Manager", 
    role="Team Lead",
    use_case="Account health monitoring"
)

# Team context
team = TeamContext(
    team_name="Customer Success",
    department="Sales", 
    goals=["Reduce churn by 15%", "Improve NPS"],
    tools_used=["Salesforce", "Zendesk"]
)

# Company context
company = CompanyContext(
    company_name="TechCorp Inc.",
    industry="SaaS",
    size="Mid-market",
    platform_name="TechCorp Platform"
)

# Add to builder
builder.add_context("user", user)
builder.add_context("team", team)  
builder.add_context("company", company)
```

## 🌐 Frontend Integration

Comprehensive API for frontend drag-and-drop interfaces:

```python
from framework.prompts.api import (
    list_prompt_blocks,
    build_prompt_preview,
    validate_prompt_configuration
)

# List available blocks
blocks = list_prompt_blocks("MasterAgent")
for block in blocks:
    print(f"{block.id}: {block.label} ({block.category})")

# Build preview
preview = build_prompt_preview(
    agent_name="MasterAgent",
    selected_blocks=["role", "background", "ui_formatting"],
    include_datetime=True,
    custom_instructions="Focus on data visualization"
)

# Validate configuration
validation = validate_prompt_configuration("MasterAgent", {
    "selected_blocks": ["role", "communication"]
})
```

### Block Metadata

Each block provides rich metadata for frontend display:

```python
{
    "id": "ui_formatting",
    "label": "UI Formatting", 
    "description": "Rich UI rendering instructions",
    "preview": "Embed XML-style tags for rich UI rendering...",
    "category": "capabilities",
    "type": "static",
    "tags": ["ui", "formatting", "frontend"],
    "configurable": False
}
```

## 🔧 Usage Examples

### Basic Usage

```python
from framework.prompts import get_modular_system_prompt

# Simple usage
prompt = get_modular_system_prompt(
    agent_name="MasterAgent",
    tool_manager=tool_manager,
    include_date=True
)
```

### Advanced Customization

```python
from framework.prompts.builder import PromptBuilder
from framework.prompts.models import UserContext

builder = PromptBuilder("CustomAgent")

# Remove default blocks
builder.remove_block("data_analysis")

# Add custom block
builder.add_block(
    "domain_expertise",
    "Domain Expertise", 
    PromptBlockCategory.CORE,
    content="<expertise>You are an expert in financial modeling...</expertise>",
    priority=1000
)

# Add context
user = UserContext(name="Analyst", use_case="Financial modeling")
builder.add_context("user", user)

# Build with custom instructions
result = builder.build(
    tool_manager=tool_manager,
    custom_instructions="Always include confidence intervals"
)
```

### Integration with Existing System

The modular system integrates seamlessly with the existing `get_system_prompt` function:

```python
from framework.prompts import get_system_prompt

# Use legacy system (default)
legacy_prompt = get_system_prompt(
    agent_name="MasterAgent",
    tool_manager=tool_manager,
    use_modular_system=False
)

# Use modular system
modular_prompt = get_system_prompt(
    agent_name="MasterAgent", 
    tool_manager=tool_manager,
    use_modular_system=True
)
```

## 🎨 XML Structure

The modular system wraps each block in XML tags for frontend parsing:

```xml
<role>
You are a highly capable, helpful, and expert AI assistant.
</role>

<background>
Developed by Syncly, Inc. and integrated into the Syncly platform...
</background>

<ui_formatting>
Embed XML-style tags for rich UI rendering...
</ui_formatting>
```

This enables:
- **Visual block identification** in the frontend
- **Drag-and-drop reordering** of prompt sections
- **Selective enable/disable** of individual blocks
- **Real-time preview** of prompt changes

## 🧪 Testing

Comprehensive test suite covering all functionality:

```bash
# Run modular prompt tests
python -m pytest tests/unit/test_modular_prompts.py -v

# Run demo script
python examples/modular_prompts_demo.py
```

### Test Coverage

- ✅ PromptBuilder initialization and configuration
- ✅ Block addition, removal, and ordering
- ✅ Context injection with Pydantic models
- ✅ Agent registry and defaults
- ✅ API functions for frontend integration
- ✅ Error handling and validation
- ✅ Backward compatibility with legacy system

## 🚀 Getting Started

1. **Create a basic builder:**
   ```python
   from framework.prompts.builder import PromptBuilder
   builder = PromptBuilder("your_agent_name")
   ```

2. **Add context (optional):**
   ```python
   from framework.prompts.models import UserContext
   user = UserContext(name="User", use_case="Your use case")
   builder.add_context("user", user)
   ```

3. **Build the prompt:**
   ```python
   result = builder.build(tool_manager=your_tool_manager)
   prompt = result.prompt
   ```

4. **For frontend integration:**
   ```python
   from framework.prompts.api import list_prompt_blocks, build_prompt_preview
   
   # Get available blocks
   blocks = list_prompt_blocks("your_agent")
   
   # Build preview
   preview = build_prompt_preview(
       agent_name="your_agent",
       selected_blocks=["role", "background", "communication"]
   )
   ```

## 🔄 Migration Guide

### From Legacy System

The modular system is fully backward compatible. To migrate:

1. **Immediate usage:** Add `use_modular_system=True` to existing `get_system_prompt` calls
2. **Advanced features:** Use `PromptBuilder` directly for custom configurations
3. **Frontend integration:** Use API functions for drag-and-drop interfaces

### Agent Configuration

Update agent configurations in the registry:

```python
from framework.prompts.builder.registry import configure_agent_blocks

configure_agent_blocks(
    agent_name="YourAgent",
    core_blocks=["role", "background", "communication"],
    capability_blocks=["ui_formatting", "tool_guidance"],
    execution_blocks=["planning"],
    context_blocks=["datetime"]
)
```

## 📚 API Reference

### PromptBuilder Methods

- `add_block(id, name, category, ...)` - Add a new block
- `remove_block(id)` - Remove a block
- `add_context(name, context)` - Add context data
- `set_datetime(include)` - Enable/disable datetime
- `set_tools(include)` - Enable/disable tools
- `build(tool_manager, ...)` - Build final prompt
- `preview(max_length)` - Get prompt preview
- `list_blocks()` - Get block metadata

### Registry Functions

- `AgentRegistry.get_defaults(agent_name)` - Get agent defaults
- `AgentRegistry.register_agent(name, config)` - Register new agent
- `AgentRegistry.list_agents()` - List all agents
- `get_agent_defaults(agent_name)` - Convenience function

### API Functions

- `list_prompt_blocks(agent_name)` - List blocks with metadata
- `build_prompt_preview(...)` - Build prompt preview
- `validate_prompt_configuration(...)` - Validate configuration
- `export_prompt_configuration(...)` - Export configuration
- `import_prompt_configuration(...)` - Import configuration
- `get_block_details(block_id, agent_name)` - Get block details

## 🎯 Best Practices

1. **Use agent-specific defaults** for consistent prompt configurations
2. **Inject typed context** with Pydantic models for validation
3. **Set appropriate block priorities** for logical ordering
4. **Test prompt configurations** before deploying to production
5. **Use XML structure** for frontend drag-and-drop interfaces
6. **Leverage the API functions** for dynamic frontend features

## 🛠️ Contributing

When adding new blocks or features:

1. Create blocks in appropriate categories (`core`, `capabilities`, `execution`, `context`)
2. Use descriptive names and proper XML structure
3. Add comprehensive tests
4. Update agent defaults if needed
5. Document new functionality

## 📝 Example Configurations

### Data Analysis Agent
```python
configure_agent_blocks(
    "DataAnalyst",
    core_blocks=["role", "background", "communication", "answer_format"],
    capability_blocks=["data_analysis", "ui_formatting", "error_handling"],
    execution_blocks=["reasoning"],
    context_blocks=["datetime"]
)
```

### Customer Support Agent
```python
configure_agent_blocks(
    "SupportAgent", 
    core_blocks=["role", "background", "communication"],
    capability_blocks=["ui_formatting", "tool_guidance"],
    execution_blocks=[],
    context_blocks=["datetime"]
)
```

### Research Agent
```python
configure_agent_blocks(
    "ResearchAgent",
    core_blocks=["role", "background", "communication", "instructions"],
    capability_blocks=["ui_formatting", "tool_guidance", "error_handling"],
    execution_blocks=["planning", "reasoning", "reflection"],
    context_blocks=["datetime"]
)
```

---

For more examples and advanced usage, see the [demo script](../../examples/modular_prompts_demo.py) and [test suite](../../tests/unit/test_modular_prompts.py). 