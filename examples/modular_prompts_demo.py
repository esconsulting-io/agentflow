#!/usr/bin/env python3
"""
Modular Prompts System Demo

This script demonstrates the new modular prompt building system,
showing how to create custom agents with different prompt configurations.
"""

import sys
import os

# Add the parent directory to the path so we can import framework modules
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from framework.prompts.builder.prompt_builder import PromptBuilder
from framework.prompts.builder.registry import AgentRegistry
from framework.prompts.models.prompt_models import UserContext, TeamContext, CompanyContext
from framework.prompts.models.builder_models import PromptBlockCategory
from framework.prompts.api import list_prompt_blocks, build_prompt_preview
from framework.prompts import get_modular_system_prompt
from unittest.mock import Mock


def demo_basic_builder():
    """Demonstrate basic PromptBuilder usage."""
    print("🔧 Demo 1: Basic PromptBuilder Usage")
    print("=" * 50)
    
    # Create a builder
    builder = PromptBuilder("demo_agent")
    
    # List available blocks
    blocks = builder.list_blocks()
    print(f"Available blocks: {len(blocks)}")
    for block in blocks[:5]:  # Show first 5
        print(f"  - {block.id}: {block.label} ({block.category})")
    
    # Build a basic prompt
    mock_tool_manager = Mock()
    mock_tool_manager.list_tools.return_value = []
    
    result = builder.build(tool_manager=mock_tool_manager)
    print(f"\nGenerated prompt length: {len(result.prompt)} characters")
    print(f"Estimated tokens: {result.tokens_estimated}")
    print(f"Blocks used: {', '.join(result.blocks_used)}")
    
    # Show preview
    print(f"\nPreview (first 500 chars):")
    print("-" * 30)
    print(result.preview(500))
    print("-" * 30)


def demo_context_injection():
    """Demonstrate context injection."""
    print("\n\n🎯 Demo 2: Context Injection")
    print("=" * 50)
    
    builder = PromptBuilder("context_demo_agent")
    
    # Add user context
    user_context = UserContext(
        name="Alice Johnson",
        title="Customer Success Manager", 
        role="Team Lead",
        use_case="Account health monitoring and churn prediction"
    )
    builder.add_context("user", user_context)
    
    # Add team context
    team_context = TeamContext(
        team_name="Customer Success Team",
        department="Sales",
        goals=["Reduce churn by 15%", "Increase NPS scores", "Improve onboarding"],
        tools_used=["Salesforce", "Zendesk", "Slack"]
    )
    builder.add_context("team", team_context)
    
    # Add company context
    company_context = CompanyContext(
        company_name="TechCorp Inc.",
        industry="SaaS",
        size="Mid-market (500+ employees)",
        platform_name="TechCorp Platform"
    )
    builder.add_context("company", company_context)
    
    mock_tool_manager = Mock()
    mock_tool_manager.list_tools.return_value = []
    
    result = builder.build(tool_manager=mock_tool_manager)
    print(f"Prompt with context - Length: {len(result.prompt)} characters")
    print(f"Context blocks added: {len(builder.context_data)}")


def demo_agent_defaults():
    """Demonstrate agent-specific defaults."""
    print("\n\n🤖 Demo 3: Agent-Specific Defaults")
    print("=" * 50)
    
    agents = ["MasterAgent", "SalesforceAgent", "default"]
    
    for agent_name in agents:
        print(f"\nAgent: {agent_name}")
        defaults = AgentRegistry.get_defaults(agent_name)
        all_blocks = AgentRegistry.get_all_block_ids(agent_name)
        
        print(f"  Core blocks: {', '.join(defaults.get('core', []))}")
        print(f"  Capability blocks: {', '.join(defaults.get('capabilities', []))}")
        print(f"  Execution blocks: {', '.join(defaults.get('execution', []))}")
        print(f"  Total blocks: {len(all_blocks)}")


def demo_custom_blocks():
    """Demonstrate adding custom blocks."""
    print("\n\n🧩 Demo 4: Custom Blocks")
    print("=" * 50)
    
    builder = PromptBuilder("custom_agent")
    
    # Add a custom block
    builder.add_block(
        "special_instructions",
        "Special Instructions",
        PromptBlockCategory.CORE,
        content="""<special_instructions>
You are a specialized agent for financial analysis. Always:
1. Verify data sources before analysis
2. Include confidence intervals in predictions
3. Highlight any assumptions made
4. Provide risk assessments
</special_instructions>""",
        priority=950,  # High priority
        tags=["finance", "analysis", "custom"]
    )
    
    # Add another custom block with lower priority
    builder.add_block(
        "compliance_note",
        "Compliance Note",
        PromptBlockCategory.CAPABILITIES,
        content="""<compliance>
⚠️ Ensure all analysis complies with financial regulations and company policies.
</compliance>""",
        priority=500,
        tags=["compliance", "regulatory"]
    )
    
    mock_tool_manager = Mock()
    mock_tool_manager.list_tools.return_value = []
    
    result = builder.build(tool_manager=mock_tool_manager)
    print(f"Custom agent prompt length: {len(result.prompt)} characters")
    print(f"Custom blocks added: special_instructions, compliance_note")
    
    # Check that custom blocks appear in the right order
    special_pos = result.prompt.find("special_instructions")
    compliance_pos = result.prompt.find("compliance")
    print(f"Block ordering (special @ {special_pos}, compliance @ {compliance_pos}): {'✓' if special_pos < compliance_pos else '✗'}")


def demo_api_functions():
    """Demonstrate API functions for frontend integration."""
    print("\n\n🌐 Demo 5: API Functions")
    print("=" * 50)
    
    # List blocks for frontend
    blocks = list_prompt_blocks("MasterAgent")
    print(f"API: Listed {len(blocks)} blocks for MasterAgent")
    
    # Build preview for specific blocks
    selected_blocks = ["role", "background", "communication", "ui_formatting"]
    preview = build_prompt_preview(
        agent_name="demo_agent",
        selected_blocks=selected_blocks,
        include_datetime=True,
        custom_instructions="Focus on data visualization and reporting.",
        agent_instance=None  # No agent instance for demo
    )
    
    print(f"API Preview:")
    print(f"  Selected blocks: {', '.join(selected_blocks)}")
    print(f"  Estimated tokens: {preview['estimated_tokens']}")
    print(f"  Preview length: {len(preview['preview'])}")


def demo_modular_vs_legacy():
    """Compare modular vs legacy system."""
    print("\n\n⚡ Demo 6: Modular vs Legacy Comparison")
    print("=" * 50)
    
    mock_tool_manager = Mock()
    mock_tool_manager.list_tools.return_value = [
        {
            "type": "function",
            "function": {
                "name": "calculate_sum",
                "description": "Calculate the sum of two numbers",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "a": {"type": "number", "description": "First number"},
                        "b": {"type": "number", "description": "Second number"}
                    },
                    "required": ["a", "b"]
                }
            }
        }
    ]
    
    # Get legacy prompt
    from framework.prompts import get_system_prompt
    
    legacy_prompt = get_system_prompt(
        agent_name="MasterAgent",
        tool_manager=mock_tool_manager,
        use_modular_system=False
    )
    
    # Get modular prompt
    modular_prompt = get_modular_system_prompt(
        agent_name="MasterAgent",
        tool_manager=mock_tool_manager
    )
    
    print(f"Legacy prompt:  {len(legacy_prompt):,} characters")
    print(f"Modular prompt: {len(modular_prompt):,} characters")
    print(f"Difference:     {len(modular_prompt) - len(legacy_prompt):+,} characters")
    
    # Check for XML structure in modular
    xml_blocks = modular_prompt.count('<') // 2  # Rough estimate of XML blocks
    print(f"XML blocks in modular: ~{xml_blocks}")


def main():
    """Run all demonstrations."""
    print("🚀 Modular Prompts System Demo")
    print("This demonstrates the new modular prompt building system.\n")
    
    try:
        demo_basic_builder()
        demo_context_injection()
        demo_agent_defaults()
        demo_custom_blocks()
        demo_api_functions()
        demo_modular_vs_legacy()
        
        print("\n\n✅ All demos completed successfully!")
        print("\nKey Benefits of the Modular System:")
        print("  • Drag-and-drop UI support via XML tags")
        print("  • Type-safe context injection with Pydantic")
        print("  • Agent-specific defaults and configurations")
        print("  • Easy customization and extension")
        print("  • Backward compatibility with existing system")
        print("  • Comprehensive API for frontend integration")
        
    except Exception as e:
        print(f"\n❌ Demo failed with error: {e}")
        import traceback
        traceback.print_exc()


if __name__ == "__main__":
    main() 