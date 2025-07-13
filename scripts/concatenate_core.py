#!/usr/bin/env python3
"""
Script to concatenate all key core functionality files from the agentflow directory.
This creates a single .txt file containing the entire relevant backend core.
"""

import os
import sys
from pathlib import Path
from typing import List, Set

def get_agentflow_root() -> Path:
    """Get the agentflow root directory."""
    script_dir = Path(__file__).parent
    return script_dir.parent

def should_skip_file(file_path: Path) -> bool:
    """Determine if a file should be skipped."""
    # Skip files that are too large or not relevant
    skip_patterns = {
        '__pycache__',
        '.pyc',
        '.git',
        '.pytest_cache',
        'uploads',
        '.venv',
        'node_modules',
        '.env'
    }
    
    # Check if any part of the path contains skip patterns
    for part in file_path.parts:
        if any(pattern in part for pattern in skip_patterns):
            return True
    
    # Skip very large files (over 100KB)
    try:
        if file_path.stat().st_size > 100 * 1024:
            return True
    except:
        pass
    
    return False

def get_core_files() -> List[Path]:
    """Get all core functionality files to concatenate."""
    root = get_agentflow_root()
    
    # Define the core files and directories to include
    core_patterns = [
        # Main entry point
        "main.py",
        
        # Core functionality
        "core/startup.py",
        "core/__init__.py",
        
        # Configuration
        "config/settings.py",
        "config/error_handling.py",
        "config/__init__.py",
        
        # App and API endpoints
        "app/main.py",
        "app/__init__.py",
        "app/endpoints/*.py",
        
        # Framework - Core classes
        "framework/__init__.py",
        "framework/registry.py",
        "framework/client_registry.py",
        "framework/base_client.py",
        "framework/documentation.py",
        
        # Framework - Agents
        "framework/agents/*.py",
        
        # Framework - Decorators
        "framework/decorators/*.py",
        
        # Framework - Models
        "framework/models/*.py",
        
        # Framework - Tools
        "framework/tools/*.py",
        
        # Framework - LLM Service
        "framework/llm/*.py",
        
        # Framework - Services
        "framework/services/*.py",
        
        # Framework - Utils
        "framework/utils/*.py",
        
        # Framework - Logging
        "framework/logging/*.py",
        
        # Framework - Monitoring
        "framework/monitoring/*.py",
        
        # Framework - Reliability
        "framework/reliability/*.py",
        
        # Framework - Prompts
        "framework/prompts/*.py",
        
        # Framework - Knowledge (core parts)
        "framework/knowledge/__init__.py",
        "framework/knowledge/base.py",
        "framework/knowledge/knowledge_base.py",
        "framework/knowledge/embedders/__init__.py",
        "framework/knowledge/embedders/sentence_transformer.py",
        "framework/knowledge/query_rewriters/llm_rewriter.py",
        "framework/knowledge/rerankers/sentence_transformer.py",
        "framework/knowledge/sources/__init__.py",
        "framework/knowledge/sources/file.py",
        "framework/knowledge/sources/pdf.py",
        "framework/knowledge/sources/docx.py",
        "framework/knowledge/sources/url.py",
        "framework/knowledge/vectordb/__init__.py",
        "framework/knowledge/vectordb/chroma_db.py",
        "framework/knowledge/vectordb/faiss_db.py",
        
        # Agents
        "agents/__init__.py",
        "agents/master_agent.py",
        "agents/salesforce_agent.py",
    ]
    
    files = []
    processed_files: Set[str] = set()
    
    for pattern in core_patterns:
        if '*' in pattern:
            # Handle wildcard patterns
            base_path = root / pattern.replace('*.py', '')
            if base_path.exists():
                for py_file in base_path.glob('*.py'):
                    if not should_skip_file(py_file) and str(py_file) not in processed_files:
                        files.append(py_file)
                        processed_files.add(str(py_file))
        else:
            # Handle specific files
            file_path = root / pattern
            if file_path.exists() and not should_skip_file(file_path) and str(file_path) not in processed_files:
                files.append(file_path)
                processed_files.add(str(file_path))
    
    return sorted(files)

def create_file_divider(file_path: Path, root: Path) -> str:
    """Create a divider for a file."""
    relative_path = file_path.relative_to(root)
    divider = "=" * 80
    return f"\n{divider}\n# FILE: {relative_path}\n{divider}\n\n"

def concatenate_files(output_file: str = "agentflow_core_backend.txt"):
    """Concatenate all core files into a single output file."""
    root = get_agentflow_root()
    files = get_core_files()
    
    output_path = root / output_file
    
    print(f"Concatenating {len(files)} core files...")
    print(f"Output file: {output_path}")
    
    with open(output_path, 'w', encoding='utf-8') as outfile:
        # Write header
        outfile.write("# AGENTFLOW CORE BACKEND CONCATENATION\n")
        outfile.write("# Generated by concatenate_core.py\n")
        outfile.write(f"# Total files: {len(files)}\n")
        outfile.write("# This file contains all key core functionality from the agentflow backend\n\n")
        
        # Write table of contents
        outfile.write("# TABLE OF CONTENTS\n")
        outfile.write("=" * 50 + "\n")
        for i, file_path in enumerate(files, 1):
            relative_path = file_path.relative_to(root)
            outfile.write(f"{i:3d}. {relative_path}\n")
        outfile.write("\n")
        
        # Process each file
        for file_path in files:
            try:
                # Write file divider
                outfile.write(create_file_divider(file_path, root))
                
                # Read and write file content
                with open(file_path, 'r', encoding='utf-8') as infile:
                    content = infile.read()
                    outfile.write(content)
                    
                    # Ensure proper spacing between files
                    if not content.endswith('\n'):
                        outfile.write('\n')
                    outfile.write('\n')
                    
                print(f"✓ Added: {file_path.relative_to(root)}")
                
            except Exception as e:
                error_msg = f"✗ Error reading {file_path.relative_to(root)}: {e}\n"
                print(error_msg)
                outfile.write(f"# ERROR: Could not read file - {e}\n\n")
    
    print(f"\n✅ Successfully created {output_file}")
    print(f"   Location: {output_path}")
    print(f"   Size: {output_path.stat().st_size / 1024:.1f} KB")

if __name__ == "__main__":
    if len(sys.argv) > 1:
        output_file = sys.argv[1]
    else:
        output_file = "agentflow_core_backend.txt"
    
    concatenate_files(output_file) 