# Dynamic vs Static Prompt Analysis

## Overview

The prompt builder system now provides enhanced analysis to distinguish between static and dynamic content in prompts. This helps the frontend communicate to users which parts of their prompts will remain constant and which parts will change based on context, time, or user input.

## Key Concepts

### Static Content
- **Definition**: Content that remains unchanged regardless of when or how the prompt is built
- **Examples**: Role definitions, core instructions, communication guidelines
- **Characteristics**: Fixed text that provides consistent behavior

### Dynamic Content  
- **Definition**: Content that changes based on runtime conditions, context, or user input
- **Examples**: Current datetime, available tools, user-specific information, examples
- **Characteristics**: Generated at prompt-build time using functions or context data

## Enhanced API Responses

### Block Metadata Enhancements

The `PromptBlockMetadata` model now includes additional fields:

```python
class PromptBlockMetadata(BaseModel):
    # ... existing fields ...
    
    # New fields for dynamic/static analysis
    is_dynamic: bool = False
    generator_function: Optional[str] = None
    context_dependencies: List[str] = []
    sample_output: Optional[str] = None
    variability_description: Optional[str] = None
```

### Enhanced Fields Explanation

- **`is_dynamic`**: Boolean indicating if the block content changes at runtime
- **`generator_function`**: Name of the function that generates dynamic content
- **`context_dependencies`**: List of context variables the block depends on
- **`sample_output`**: Example of what the dynamic content looks like
- **`variability_description`**: Human-readable explanation of how/when content varies

## API Endpoints

### 1. Enhanced Block Listing - `GET /{agent_id}/prompts/blocks`

Returns enhanced metadata for all available blocks:

```json
{
  "blocks": [
    {
      "id": "role",
      "label": "Role",
      "block_type": "static", 
      "is_dynamic": false,
      "variability_description": null
    },
    {
      "id": "datetime_context",
      "label": "DateTime Context",
      "block_type": "dynamic",
      "is_dynamic": true,
      "generator_function": "get_datetime_context",
      "context_dependencies": ["system_time"],
      "sample_output": "Current date: 2024-01-15\nCurrent time: 14:30:22",
      "variability_description": "Updates with current date and time every time the prompt is built"
    }
  ]
}
```

### 2. Enhanced Preview API - `POST /{agent_id}/prompts/preview`

Returns preview with detailed dynamic analysis:

```json
{
  "preview": "...",
  "blocks_used": ["role", "instructions", "datetime_context"],
  "metadata": {
    "total_tokens": 150,
    "build_timestamp": "2024-01-15T14:30:22.123Z"
  },
  "dynamic_analysis": {
    "dynamic_sections": {
      "datetime_context": {
        "type": "built_in_dynamic",
        "description": "Current date and time information", 
        "updates": "every_build"
      },
      "tools": {
        "type": "built_in_dynamic",
        "description": "Available tools and their definitions (3 tools)",
        "updates": "when_tools_change"
      }
    },
    "static_sections": {
      "role": {
        "type": "static_block",
        "category": "core",
        "description": "Role - static content"
      }
    },
    "summary": {
      "total_dynamic_sections": 2,
      "total_static_sections": 1,
      "has_time_dependent_content": true,
      "has_tool_dependent_content": true,
      "has_user_content": false,
      "variability_score": 0.5
    }
  }
}
```

### 3. New Configuration Analysis - `POST /{agent_id}/prompts/analyze`

Analyzes a prompt configuration without building the full prompt:

```json
{
  "agent_id": "agent_123",
  "configuration_summary": {
    "total_blocks": 4,
    "datetime_enabled": true,
    "tools_enabled": true,
    "has_custom_instructions": false
  },
  "dynamic_content": {
    "datetime_context": {
      "type": "built_in_dynamic",
      "description": "Current date and time information",
      "updates": "every_build"
    }
  },
  "static_content": {
    "role": {
      "type": "static_block", 
      "category": "core"
    }
  },
  "blocks_analysis": {
    "static_blocks": [...],
    "dynamic_blocks": [...],
    "built_in_dynamic": [...]
  },
  "variability_summary": {
    "has_time_dependent_content": true,
    "has_tool_dependent_content": true,
    "has_user_dependent_content": false,
    "estimated_tokens": 245,
    "variability_score": 0.65
  }
}
```

## Variability Score

The variability score (0.0 to 1.0) indicates how much prompt content changes:

- **0.0 - 0.2**: Mostly static (role, instructions only)
- **0.2 - 0.4**: Low variability (datetime or basic context)
- **0.4 - 0.6**: Medium variability (datetime + tools or custom content)
- **0.6 - 0.8**: High variability (multiple dynamic sources)
- **0.8 - 1.0**: Very high variability (extensive dynamic content)

### Score Calculation

```python
def calculate_variability_score():
    score = 0.0
    if has_datetime: score += 0.2
    if has_tools: score += 0.3  
    if has_custom: score += 0.1
    score += len(generator_blocks) * 0.15
    return min(score, 1.0)
```

## Frontend Integration Guidelines

### 1. Block Selection UI

Use the enhanced metadata to provide visual indicators:

```javascript
// Example UI indicators
const getBlockIndicator = (block) => {
  if (block.is_dynamic) {
    return {
      icon: "🔄",
      label: "Dynamic",
      tooltip: block.variability_description,
      color: "blue"
    };
  }
  return {
    icon: "📄", 
    label: "Static",
    tooltip: "Content stays the same",
    color: "gray"
  };
};
```

### 2. Configuration Warnings

Alert users when they have highly dynamic configurations:

```javascript
const showVariabilityWarning = (score) => {
  if (score > 0.7) {
    return "⚠️ High variability - prompt content will change significantly";
  }
  if (score > 0.4) {
    return "ℹ️ Medium variability - some content will update automatically";
  }
  return "✅ Low variability - mostly consistent content";
};
```

### 3. Preview Display

Show dynamic sections with special styling:

```javascript
const renderSection = (sectionId, content, isDynamic) => {
  return (
    <div className={`section ${isDynamic ? 'dynamic' : 'static'}`}>
      <div className="section-header">
        {isDynamic ? '🔄' : '📄'} {sectionId}
        {isDynamic && <span className="badge">Updates automatically</span>}
      </div>
      <div className="content">{content}</div>
    </div>
  );
};
```

### 4. Context Dependencies Display

Show what dynamic blocks depend on:

```javascript
const renderDependencies = (block) => {
  if (block.context_dependencies.length > 0) {
    return (
      <div className="dependencies">
        <small>Depends on: {block.context_dependencies.join(', ')}</small>
      </div>
    );
  }
};
```

## User Experience Benefits

1. **Transparency**: Users understand which parts of their prompts are stable vs variable
2. **Predictability**: Clear expectations about when content will change
3. **Optimization**: Users can choose appropriate levels of dynamism for their use cases
4. **Debugging**: Easier to troubleshoot prompt behavior when variability is clear
5. **User Control**: Users can make informed decisions about including dynamic content

## Future Enhancements

### Planned Features

1. **Context Variable Tracking**: More detailed tracking of what context variables affect each block
2. **Change Frequency Analysis**: Analytics on how often dynamic content actually changes
3. **Performance Impact**: Metrics on how dynamic content affects prompt generation speed
4. **User Preference Learning**: Recommendations based on user's dynamic vs static preferences
5. **Custom Generator Registration**: Allow users to register their own dynamic content generators

### Potential Frontend Features

1. **Live Preview Updates**: Show dynamic content updating in real-time in preview
2. **Variability Timeline**: Visualize how prompt content would change over time
3. **Dependency Graph**: Visual representation of how blocks depend on different context sources
4. **Template Mode**: Allow users to see prompts with placeholder values for dynamic content
5. **Change Highlighting**: Highlight exactly what changed between prompt builds

## Technical Implementation Notes

### Backend Changes

1. Enhanced `PromptBlockMetadata` model with new fields
2. `_analyze_generator_function()` method for understanding dynamic behavior
3. Enhanced `build()` method that tracks dynamic vs static sections
4. New `_get_dynamic_sections_info()` and `_get_static_sections_info()` methods
5. Updated API endpoints to return enhanced analysis data

### Database Considerations

- No database schema changes required (all analysis is computed at runtime)
- Consider caching generator analysis results for performance
- May want to store user preferences for dynamic content in the future

### Performance Impact

- Minimal overhead for the enhanced analysis
- Generator function introspection is lightweight
- Consider lazy loading of sample outputs for large numbers of blocks

## Testing

Run the demo script to see the new features in action:

```bash
cd agentflow/examples
python dynamic_static_analysis_demo.py
```

This will demonstrate:
- Block type detection and analysis
- Dynamic content generation differences
- API response structure
- Variability score calculation 