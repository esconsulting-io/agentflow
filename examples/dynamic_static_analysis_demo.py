#!/usr/bin/env python3
"""
Demo script showing the enhanced dynamic vs static token analysis in the prompt builder.

This script demonstrates:
1. How static blocks remain constant
2. How dynamic blocks change with each build
3. The new analysis features that communicate this to the frontend
"""

import sys
import os
import json
from datetime import datetime
from typing import Dict, Any

# Add the agentflow directory to the path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from framework.prompts.builder.prompt_builder import PromptBuilder
from framework.prompts.api import build_prompt_preview, list_prompt_blocks
from framework.prompts.models.builder_models import PromptBlockType, PromptBlockCategory


class MockToolManager:
    """Mock tool manager for demonstration."""
    
    def list_tools(self, format: str = "openai"):
        return [
            {"name": "calculator", "description": "Perform mathematical calculations"},
            {"name": "web_search", "description": "Search the web for information"},
            {"name": "file_reader", "description": "Read files from the system"}
        ]


def demo_basic_analysis():
    """Demonstrate basic static vs dynamic analysis."""
    print("=== Basic Dynamic vs Static Analysis ===\n")
    
    # Create a prompt builder
    builder = PromptBuilder("demo_agent")
    
    # Get the block metadata to see what information is available
    metadata = builder.list_blocks()
    
    print("Available blocks and their types:")
    for block in metadata:
        dynamic_indicator = "🔄 DYNAMIC" if block.is_dynamic else "📄 STATIC"
        print(f"  {dynamic_indicator} {block.id}: {block.label}")
        if block.is_dynamic and block.variability_description:
            print(f"    └─ {block.variability_description}")
        if block.context_dependencies:
            print(f"    └─ Dependencies: {', '.join(block.context_dependencies)}")
    print()


def demo_prompt_building():
    """Demonstrate how dynamic content changes between builds."""
    print("=== Prompt Building with Dynamic Content ===\n")
    
    builder = PromptBuilder("demo_agent")
    mock_tool_manager = MockToolManager()
    
    # Enable some blocks for demonstration
    selected_blocks = ["role", "background", "instructions"]
    for block_id in builder.blocks:
        builder.blocks[block_id].enabled = block_id in selected_blocks
    
    builder.include_datetime = True
    builder.include_tools = True
    
    print("Building prompt twice to show dynamic vs static content:\n")
    
    # First build
    print("🕐 First build:")
    result1 = builder.build(tool_manager=mock_tool_manager)
    print(f"Timestamp: {result1.metadata.get('build_timestamp')}")
    print(f"Dynamic sections: {list(result1.metadata.get('dynamic_sections', {}).keys())}")
    print(f"Static sections: {list(result1.metadata.get('static_sections', {}).keys())}")
    print()
    
    # Wait a moment and build again
    import time
    time.sleep(1)
    
    print("🕐 Second build (1 second later):")
    result2 = builder.build(tool_manager=mock_tool_manager)
    print(f"Timestamp: {result2.metadata.get('build_timestamp')}")
    print(f"Dynamic sections: {list(result2.metadata.get('dynamic_sections', {}).keys())}")
    print(f"Static sections: {list(result2.metadata.get('static_sections', {}).keys())}")
    print()
    
    # Compare results
    print("🔍 Comparison:")
    print(f"Prompts are identical: {result1.prompt == result2.prompt}")
    print(f"Timestamps are different: {result1.metadata.get('build_timestamp') != result2.metadata.get('build_timestamp')}")
    print()


def demo_preview_api():
    """Demonstrate the enhanced preview API with dynamic analysis."""
    print("=== Enhanced Preview API Analysis ===\n")
    
    # Simulate API call parameters
    agent_name = "demo_agent"
    selected_blocks = ["role", "background", "instructions", "communication"]
    
    # Call the enhanced preview function
    preview_result = build_prompt_preview(
        agent_name=agent_name,
        selected_blocks=selected_blocks,
        include_datetime=True,
        include_tools=True,
        custom_instructions="Always be helpful and professional.",
        agent_instance=None  # Would normally be a real agent instance
    )
    
    print("Preview API Response Structure:")
    print(f"  📄 Preview length: {len(preview_result['preview'])} characters")
    print(f"  🧱 Blocks used: {len(preview_result['blocks_used'])}")
    print(f"  🔢 Estimated tokens: {preview_result['metadata']['total_tokens']}")
    print()
    
    # Show dynamic analysis
    analysis = preview_result['dynamic_analysis']
    print("Dynamic Analysis Results:")
    print(f"  🔄 Dynamic sections: {analysis['summary']['total_dynamic_sections']}")
    print(f"  📄 Static sections: {analysis['summary']['total_static_sections']}")
    print(f"  ⏰ Has time-dependent content: {analysis['summary']['has_time_dependent_content']}")
    print(f"  🛠️  Has tool-dependent content: {analysis['summary']['has_tool_dependent_content']}")
    print(f"  👤 Has user content: {analysis['summary']['has_user_content']}")
    print(f"  📊 Variability score: {analysis['summary']['variability_score']:.2f}")
    print()
    
    print("Detailed Dynamic Sections:")
    for section_id, details in analysis['dynamic_sections'].items():
        print(f"  🔄 {section_id}:")
        print(f"    Type: {details.get('type', 'unknown')}")
        print(f"    Description: {details.get('description', 'No description')}")
        if 'updates' in details:
            print(f"    Updates: {details['updates']}")
    print()


def demo_user_customization():
    """Demonstrate how user customizations affect dynamic analysis."""
    print("=== User Customization Impact ===\n")
    
    base_config = {
        "agent_name": "demo_agent",
        "selected_blocks": ["role", "instructions"],
        "include_datetime": False,
        "include_tools": False,
        "custom_instructions": None
    }
    
    scenarios = [
        ("Minimal Static", {**base_config}),
        ("With DateTime", {**base_config, "include_datetime": True}),
        ("With Tools", {**base_config, "include_tools": True}),
        ("With Custom Instructions", {**base_config, "custom_instructions": "Be very detailed in responses."}),
        ("Fully Dynamic", {
            **base_config, 
            "include_datetime": True, 
            "include_tools": True, 
            "custom_instructions": "Customize responses for user context."
        })
    ]
    
    print("Variability scores for different configurations:")
    for scenario_name, config in scenarios:
        result = build_prompt_preview(**config)
        score = result['dynamic_analysis']['summary']['variability_score']
        dynamic_count = result['dynamic_analysis']['summary']['total_dynamic_sections']
        static_count = result['dynamic_analysis']['summary']['total_static_sections']
        
        print(f"  📊 {scenario_name:20} | Score: {score:.2f} | Dynamic: {dynamic_count} | Static: {static_count}")
    print()


def main():
    """Run all demonstrations."""
    print("🚀 Dynamic vs Static Token Analysis Demo")
    print("=" * 50)
    print()
    
    try:
        demo_basic_analysis()
        demo_prompt_building()
        demo_preview_api()
        demo_user_customization()
        
        print("✅ Demo completed successfully!")
        print("\nKey Takeaways:")
        print("• Static blocks (role, instructions) have fixed content")
        print("• Dynamic blocks change based on context, time, tools, etc.")
        print("• The API now clearly communicates what content will vary")
        print("• Frontend can use this information to show appropriate UI indicators")
        print("• Variability scores help users understand prompt stability")
        
    except Exception as e:
        print(f"❌ Demo failed with error: {e}")
        import traceback
        traceback.print_exc()


if __name__ == "__main__":
    main() 