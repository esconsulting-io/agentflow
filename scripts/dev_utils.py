#!/usr/bin/env python3
"""
AgentFlow Development Utilities

This script provides convenient utilities for AgentFlow development:
- Health checks for all services
- Cache clearing and data reset
- Individual tool testing
- Environment validation
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Dict, Any, Optional, List

import httpx
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn

# Add the agentflow directory to the Python path
sys.path.insert(0, str(Path(__file__).parent.parent))

console = Console()

class HealthChecker:
    """Comprehensive health checker for AgentFlow services."""
    
    def __init__(self):
        self.base_url = "http://localhost:8000"
        self.checks = []
    
    async def check_fastapi_server(self) -> Dict[str, Any]:
        """Check if FastAPI server is running and responsive."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{self.base_url}/health")
                if response.status_code == 200:
                    return {
                        "status": "✅ HEALTHY",
                        "details": "FastAPI server is running and responsive",
                        "response_time": response.elapsed.total_seconds()
                    }
                else:
                    return {
                        "status": "❌ UNHEALTHY",
                        "details": f"Server returned status {response.status_code}",
                        "response_time": response.elapsed.total_seconds()
                    }
        except Exception as e:
            return {
                "status": "❌ UNHEALTHY",
                "details": f"Cannot connect to server: {str(e)}",
                "response_time": None
            }
    
    async def check_openai_api(self) -> Dict[str, Any]:
        """Check OpenAI API key and connectivity."""
        try:
            openai_key = os.getenv("OPENAI_API_KEY")
            if not openai_key:
                return {
                    "status": "❌ MISSING",
                    "details": "OPENAI_API_KEY environment variable not set",
                    "response_time": None
                }
            
            if not openai_key.startswith("sk-"):
                return {
                    "status": "❌ INVALID",
                    "details": "OPENAI_API_KEY does not appear to be valid",
                    "response_time": None
                }
            
            # Test with a simple agent request
            async with httpx.AsyncClient(timeout=10.0) as client:
                test_data = {
                    "agent_name": "MasterAgent",
                    "message": "Test connection - respond with 'OK'",
                    "conversation_id": "health-check"
                }
                start_time = time.time()
                response = await client.post(f"{self.base_url}/chat", json=test_data)
                response_time = time.time() - start_time
                
                if response.status_code == 200:
                    return {
                        "status": "✅ HEALTHY",
                        "details": "OpenAI API is accessible and responsive",
                        "response_time": response_time
                    }
                else:
                    return {
                        "status": "❌ UNHEALTHY",
                        "details": f"OpenAI API test failed: {response.status_code}",
                        "response_time": response_time
                    }
        except Exception as e:
            return {
                "status": "❌ UNHEALTHY",
                "details": f"OpenAI API test failed: {str(e)}",
                "response_time": None
            }
    
    async def check_knowledge_bases(self) -> Dict[str, Any]:
        """Check knowledge base functionality."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{self.base_url}/knowledge-bases")
                if response.status_code == 200:
                    kb_data = response.json()
                    return {
                        "status": "✅ HEALTHY",
                        "details": f"Knowledge bases accessible ({len(kb_data)} bases found)",
                        "response_time": response.elapsed.total_seconds()
                    }
                else:
                    return {
                        "status": "❌ UNHEALTHY",
                        "details": f"Knowledge bases endpoint returned {response.status_code}",
                        "response_time": response.elapsed.total_seconds()
                    }
        except Exception as e:
            return {
                "status": "❌ UNHEALTHY",
                "details": f"Knowledge bases check failed: {str(e)}",
                "response_time": None
            }
    
    async def check_tools_registry(self) -> Dict[str, Any]:
        """Check tools registry and availability."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{self.base_url}/tools")
                if response.status_code == 200:
                    tools_data = response.json()
                    return {
                        "status": "✅ HEALTHY",
                        "details": f"Tools registry accessible ({len(tools_data)} tools found)",
                        "response_time": response.elapsed.total_seconds()
                    }
                else:
                    return {
                        "status": "❌ UNHEALTHY",
                        "details": f"Tools endpoint returned {response.status_code}",
                        "response_time": response.elapsed.total_seconds()
                    }
        except Exception as e:
            return {
                "status": "❌ UNHEALTHY",
                "details": f"Tools registry check failed: {str(e)}",
                "response_time": None
            }
    
    async def run_all_checks(self) -> Dict[str, Dict[str, Any]]:
        """Run all health checks and return results."""
        checks = {
            "FastAPI Server": self.check_fastapi_server(),
            "OpenAI API": self.check_openai_api(),
            "Knowledge Bases": self.check_knowledge_bases(),
            "Tools Registry": self.check_tools_registry()
        }
        
        results = {}
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
        ) as progress:
            for name, check_coro in checks.items():
                task = progress.add_task(f"Checking {name}...", total=None)
                results[name] = await check_coro
                progress.remove_task(task)
        
        return results

class CacheManager:
    """Manages cache clearing and data reset operations."""
    
    def __init__(self):
        self.cache_dirs = [
            Path("uploads"),
            Path("__pycache__"),
            Path("framework/__pycache__"),
            Path("tools/__pycache__"),
            Path("agents/__pycache__"),
        ]
    
    def clear_python_cache(self) -> Dict[str, Any]:
        """Clear Python bytecode cache files."""
        cleared_files = []
        
        for root, dirs, files in os.walk("."):
            # Remove __pycache__ directories
            for dir_name in dirs[:]:
                if dir_name == "__pycache__":
                    cache_path = Path(root) / dir_name
                    try:
                        import shutil
                        shutil.rmtree(cache_path)
                        cleared_files.append(str(cache_path))
                    except Exception as e:
                        console.print(f"[yellow]Warning: Could not remove {cache_path}: {e}[/yellow]")
            
            # Remove .pyc files
            for file_name in files:
                if file_name.endswith(".pyc"):
                    pyc_path = Path(root) / file_name
                    try:
                        pyc_path.unlink()
                        cleared_files.append(str(pyc_path))
                    except Exception as e:
                        console.print(f"[yellow]Warning: Could not remove {pyc_path}: {e}[/yellow]")
        
        return {
            "status": "✅ COMPLETED",
            "files_cleared": len(cleared_files),
            "details": f"Cleared {len(cleared_files)} cache files"
        }
    
    def clear_upload_cache(self) -> Dict[str, Any]:
        """Clear uploaded files cache."""
        upload_dir = Path("uploads")
        if not upload_dir.exists():
            return {
                "status": "✅ COMPLETED",
                "files_cleared": 0,
                "details": "No uploads directory found"
            }
        
        cleared_files = []
        for file_path in upload_dir.rglob("*"):
            if file_path.is_file():
                try:
                    file_path.unlink()
                    cleared_files.append(str(file_path))
                except Exception as e:
                    console.print(f"[yellow]Warning: Could not remove {file_path}: {e}[/yellow]")
        
        return {
            "status": "✅ COMPLETED",
            "files_cleared": len(cleared_files),
            "details": f"Cleared {len(cleared_files)} upload files"
        }

class ToolTester:
    """Test individual tools in isolation."""
    
    def __init__(self):
        self.base_url = "http://localhost:8000"
    
    async def list_available_tools(self) -> List[Dict[str, Any]]:
        """Get list of all available tools."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{self.base_url}/tools")
                if response.status_code == 200:
                    return response.json()
                else:
                    console.print(f"[red]Error: Could not fetch tools list (status {response.status_code})[/red]")
                    return []
        except Exception as e:
            console.print(f"[red]Error: Could not fetch tools list: {e}[/red]")
            return []
    
    async def test_tool(self, tool_name: str, test_params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Test a specific tool with given parameters."""
        try:
            # Default test parameters for common tools
            default_params = {
                "get_weather": {"location": "San Francisco", "units": "celsius"},
                "calculator": {"expression": "2 + 2"},
                "search_web": {"query": "AgentFlow framework", "max_results": 3}
            }
            
            params = test_params or default_params.get(tool_name, {})
            
            async with httpx.AsyncClient(timeout=30.0) as client:
                test_data = {
                    "tool_name": tool_name,
                    "parameters": params
                }
                
                start_time = time.time()
                response = await client.post(f"{self.base_url}/tools/run", json=test_data)
                response_time = time.time() - start_time
                
                if response.status_code == 200:
                    result = response.json()
                    return {
                        "status": "✅ SUCCESS",
                        "response_time": response_time,
                        "result": result
                    }
                else:
                    return {
                        "status": "❌ FAILED",
                        "response_time": response_time,
                        "error": f"HTTP {response.status_code}: {response.text}"
                    }
        except Exception as e:
            return {
                "status": "❌ ERROR",
                "response_time": None,
                "error": str(e)
            }

async def main():
    """Main function to run development utilities."""
    console.print(Panel.fit(
        "[bold blue]AgentFlow Development Utilities[/bold blue]\n"
        "Choose an option:",
        title="🛠️ Dev Utils"
    ))
    
    options = {
        "1": ("Health Check", "Run comprehensive health checks"),
        "2": ("Clear Cache", "Clear Python and upload caches"),
        "3": ("Test Tool", "Test an individual tool"),
        "4": ("List Tools", "List all available tools"),
        "5": ("Full Diagnostic", "Run all checks and diagnostics")
    }
    
    table = Table(show_header=True, header_style="bold magenta")
    table.add_column("Option", style="cyan", width=8)
    table.add_column("Description", style="white")
    
    for key, (name, desc) in options.items():
        table.add_row(key, f"[bold]{name}[/bold] - {desc}")
    
    console.print(table)
    
    choice = console.input("\n[bold cyan]Enter your choice (1-5): [/bold cyan]")
    
    if choice == "1":
        console.print("\n[bold blue]🔍 Running Health Checks...[/bold blue]")
        checker = HealthChecker()
        results = await checker.run_all_checks()
        
        # Display results
        health_table = Table(show_header=True, header_style="bold green")
        health_table.add_column("Service", style="cyan")
        health_table.add_column("Status", style="white")
        health_table.add_column("Details", style="white")
        health_table.add_column("Response Time", style="yellow")
        
        for service, result in results.items():
            response_time = f"{result['response_time']:.2f}s" if result['response_time'] else "N/A"
            health_table.add_row(service, result['status'], result['details'], response_time)
        
        console.print(health_table)
    
    elif choice == "2":
        console.print("\n[bold blue]🧹 Clearing Caches...[/bold blue]")
        cache_manager = CacheManager()
        
        python_result = cache_manager.clear_python_cache()
        upload_result = cache_manager.clear_upload_cache()
        
        console.print(f"[green]✅ Python Cache: {python_result['details']}[/green]")
        console.print(f"[green]✅ Upload Cache: {upload_result['details']}[/green]")
    
    elif choice == "3":
        console.print("\n[bold blue]🔧 Testing Individual Tool...[/bold blue]")
        tester = ToolTester()
        
        tool_name = console.input("[cyan]Enter tool name: [/cyan]")
        
        console.print(f"\n[yellow]Testing tool '{tool_name}'...[/yellow]")
        result = await tester.test_tool(tool_name)
        
        console.print(f"\n[bold]Status:[/bold] {result['status']}")
        if result.get('response_time'):
            console.print(f"[bold]Response Time:[/bold] {result['response_time']:.2f}s")
        
        if result['status'] == "✅ SUCCESS":
            console.print(f"[bold]Result:[/bold]")
            console.print(json.dumps(result['result'], indent=2))
        else:
            console.print(f"[bold red]Error:[/bold red] {result.get('error', 'Unknown error')}")
    
    elif choice == "4":
        console.print("\n[bold blue]📋 Listing Available Tools...[/bold blue]")
        tester = ToolTester()
        tools = await tester.list_available_tools()
        
        if tools:
            tools_table = Table(show_header=True, header_style="bold green")
            tools_table.add_column("Tool Name", style="cyan")
            tools_table.add_column("Group", style="yellow")
            tools_table.add_column("Tags", style="white")
            
            for tool in tools:
                tags = ", ".join(tool.get('tags', []))
                tools_table.add_row(
                    tool.get('name', 'Unknown'),
                    tool.get('group', 'Unknown'),
                    tags
                )
            
            console.print(tools_table)
        else:
            console.print("[red]No tools found or server not accessible[/red]")
    
    elif choice == "5":
        console.print("\n[bold blue]🔍 Running Full Diagnostic...[/bold blue]")
        
        # Health checks
        checker = HealthChecker()
        health_results = await checker.run_all_checks()
        
        # Cache status
        cache_manager = CacheManager()
        
        # Tools list
        tester = ToolTester()
        tools = await tester.list_available_tools()
        
        # Display comprehensive results
        console.print("\n[bold green]📊 DIAGNOSTIC RESULTS[/bold green]")
        console.print("=" * 50)
        
        # Health status
        console.print("\n[bold]🏥 Health Status:[/bold]")
        for service, result in health_results.items():
            console.print(f"  {service}: {result['status']}")
        
        # Tools status
        console.print(f"\n[bold]🔧 Tools Status:[/bold]")
        console.print(f"  Available Tools: {len(tools)}")
        
        # Environment status
        console.print(f"\n[bold]🌍 Environment:[/bold]")
        console.print(f"  OPENAI_API_KEY: {'✅ Set' if os.getenv('OPENAI_API_KEY') else '❌ Missing'}")
        console.print(f"  Working Directory: {os.getcwd()}")
        console.print(f"  Python Path: {sys.executable}")
        
        # Overall status
        all_healthy = all(result['status'].startswith('✅') for result in health_results.values())
        overall_status = "✅ SYSTEM HEALTHY" if all_healthy else "⚠️ ISSUES DETECTED"
        console.print(f"\n[bold]🎯 Overall Status: {overall_status}[/bold]")
    
    else:
        console.print("[red]Invalid choice. Please run the script again.[/red]")

if __name__ == "__main__":
    # Install required packages if not available
    try:
        import rich
        import httpx
    except ImportError:
        console.print("[yellow]Installing required packages...[/yellow]")
        os.system("pip install rich httpx")
        import rich
        import httpx
    
    asyncio.run(main()) 