import requests
import json
import uuid
import sys
from typing import Dict, Any, Optional
import argparse
import time
from pprint import pprint

# Configuration
BASE_URL = "http://localhost:8000"  # Server address

# Color codes for console output
class Colors:
    HEADER = '\033[95m'
    BLUE = '\033[94m'
    CYAN = '\033[96m'
    GREEN = '\033[92m'
    YELLOW = '\033[93m'
    RED = '\033[91m'
    END = '\033[0m'
    BOLD = '\033[1m'
    UNDERLINE = '\033[4m'

def print_header(text: str) -> None:
    """Print a formatted header."""
    print(f"\n{Colors.BOLD}{Colors.HEADER}=== {text} ==={Colors.END}")

def print_json(obj: Any) -> None:
    """Pretty print a JSON object."""
    formatted = json.dumps(obj, indent=2)
    print(formatted)

def check_server_status() -> bool:
    """Check if the server is running."""
    try:
        print("Checking if server is running...")
        response = requests.get(f"{BASE_URL}/")
        if response.status_code == 200:
            print(f"{Colors.GREEN}Server is running: {response.json()}{Colors.END}")
            return True
        else:
            print(f"{Colors.RED}Server responded with status {response.status_code}{Colors.END}")
            return False
    except requests.exceptions.RequestException as e:
        print(f"{Colors.RED}Error connecting to server: {e}{Colors.END}")
        return False

def list_available_agents() -> Optional[list]:
    """List all available agents from the server."""
    try:
        print_header("AVAILABLE AGENTS")
        response = requests.get(f"{BASE_URL}/agents")
        if response.status_code == 200:
            agents = response.json()
            print(f"Found {len(agents)} agents:")
            for i, agent in enumerate(agents, 1):
                print(f"{i}. {agent['name']} - Tools: {agent['tool_count']}")
            return agents
        else:
            print(f"{Colors.RED}Failed to get agents: {response.status_code}{Colors.END}")
            return None
    except requests.exceptions.RequestException as e:
        print(f"{Colors.RED}Error getting agents: {e}{Colors.END}")
        return None

def list_agent_tools(agent_name: str) -> Optional[list]:
    """List tools available for a specific agent."""
    try:
        print_header(f"TOOLS FOR {agent_name}")
        response = requests.get(f"{BASE_URL}/agents/{agent_name}/tools")
        if response.status_code == 200:
            tools = response.json()
            print(f"Found {len(tools)} tools for {agent_name}:")
            for i, tool in enumerate(tools, 1):
                print(f"{i}. {tool['name']} - {tool['description'][:60]}...")
            return tools
        else:
            print(f"{Colors.RED}Failed to get tools: {response.status_code}{Colors.END}")
            return None
    except requests.exceptions.RequestException as e:
        print(f"{Colors.RED}Error getting tools: {e}{Colors.END}")
        return None

def send_agent_request(message: str, stream: bool = True) -> Optional[Dict[str, Any]]:
    """Send a message to the agent with proper request format."""
    # Create a properly formatted request payload
    payload = {
        "message": message,
        "stream": stream,
        "conversation_id": f"conv_{uuid.uuid4().hex[:8]}",
        "message_id": f"msg_{uuid.uuid4().hex[:8]}",
        "history": []  # Empty history is required
    }
    
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json"
    }
    
    try:
        print_header("SENDING REQUEST")
        print(f"Message: {message}")
        print(f"Stream: {stream}")
        
        response = requests.post(
            f"{BASE_URL}/agent", 
            json=payload,
            headers=headers
        )
        
        # Check if request was successful
        response.raise_for_status()
        
        if stream:
            # Handle streaming response
            print_header("STREAMING RESPONSE")
            accumulated_json = ""
            try:
                for line in response.iter_lines():
                    if line:
                        line_text = line.decode('utf-8')
                        if line_text.startswith('data: '):
                            json_text = line_text[6:]  # Remove 'data: ' prefix
                            try:
                                chunk = json.loads(json_text)
                                # Print nicely formatted chunk based on type
                                if chunk.get("type") == "content":
                                    print(f"{Colors.GREEN}{chunk.get('content', '')}{Colors.END}")
                                elif chunk.get("type") == "tool_start":
                                    print(f"{Colors.CYAN}[Starting tool: {chunk.get('name', 'unknown')}]{Colors.END}")
                                    tool_call_id = chunk.get("execution_context", {}).get("tool_call_id") or chunk.get("tool_call_id")
                                    print(f"  Tool call ID: {tool_call_id}")
                                    print(f"  Arguments: {json.dumps(chunk.get('arguments', {}), indent=2)}")
                                elif chunk.get("type") == "tool_end":
                                    tool_name = chunk.get("name", "unknown")
                                    print(f"{Colors.CYAN}[Tool {tool_name} completed]{Colors.END}")
                                    print(f"  Tool call ID: {chunk.get('tool_call_id')}")
                                    
                                    # Display tool result content (important!)
                                    if chunk.get("content"):
                                        try:
                                            # Try to parse as JSON first
                                            result_content = json.loads(chunk.get("content"))
                                            print(f"  Result: {json.dumps(result_content, indent=2)}")
                                        except json.JSONDecodeError:
                                            # Plain text if not JSON
                                            print(f"  Result: {chunk.get('content')}")
                                else:
                                    print(f"{Colors.CYAN}[{chunk.get('type', 'unknown')}]{Colors.END} {chunk.get('content', '')}")
                            except json.JSONDecodeError as e:
                                # If JSON is invalid, store it and try to fix in next iteration
                                print(f"{Colors.YELLOW}Partial JSON received: {json_text[:50]}...{Colors.END}")
                                accumulated_json += json_text
                                # Try to parse accumulated JSON
                                try:
                                    chunk = json.loads(accumulated_json)
                                    print(f"{Colors.CYAN}[Parsed from accumulated: {chunk.get('type', 'unknown')}]{Colors.END}")
                                    accumulated_json = ""  # Reset after successful parse
                                except:
                                    pass  # Continue accumulating
            except Exception as e:
                print(f"{Colors.RED}Error processing stream: {e}{Colors.END}")
            
            return None
        else:
            # Parse and display non-streaming response
            data = response.json()
            
            print_header("RESPONSE")
            print(f"{Colors.GREEN}{data.get('content', 'No content')}{Colors.END}")
            
            # Display tool results
            tool_results = data.get("tool_results", [])
            if tool_results:
                print_header("TOOL RESULTS")
                print(f"Number of tool results: {len(tool_results)}")
                for i, result in enumerate(tool_results, 1):
                    print(f"\n{Colors.BOLD}Tool Result #{i}:{Colors.END}")
                    print(f"Name: {result.get('name')}")
                    print(f"Call ID: {result.get('call_id')}")
                    
                    if result.get("error"):
                        print(f"{Colors.RED}Error: {result.get('error')}{Colors.END}")
                        print(f"Error type: {result.get('error_type')}")
                    else:
                        print(f"{Colors.GREEN}Result:{Colors.END}")
                        print_json(result.get("result"))
            
            return data
    except requests.exceptions.RequestException as e:
        print(f"{Colors.RED}Error making request: {e}{Colors.END}")
        if hasattr(e, 'response') and e.response:
            print(f"Status code: {e.response.status_code}")
            print(f"Response content: {e.response.content.decode('utf-8')[:500]}")
        return None

def print_tool_hierarchy(relationships):
    """Print a hierarchical tree view of parent-child tool relationships."""
    print(f"\n{Colors.BOLD}=== TOOL CALL HIERARCHY ==={Colors.END}")
    
    # Build a hierarchy map
    hierarchy = {}
    for rel in relationships:
        parent = rel["parent"]
        child = rel["child"]
        child_name = rel["child_name"]
        
        if parent not in hierarchy:
            hierarchy[parent] = []
        
        hierarchy[parent].append({"id": child, "name": child_name})
    
    # Print the hierarchy
    for parent, children in hierarchy.items():
        print(f"{Colors.GREEN}Parent: {parent}{Colors.END}")
        for child in children:
            print(f"  ├─ {Colors.YELLOW}{child['name']}{Colors.END} (ID: {child['id']})")
    
    print("\n")

def send_agent_request_debug():
    """Send a message to the agent with detailed error output for debugging."""
    message = "Retrieve a random Salesforce account and then write a poem about it."
    stream = True
    
    # Create a properly formatted request payload
    payload = {
        "message": message,
        "stream": stream,
        "conversation_id": f"conv_{uuid.uuid4().hex[:8]}",
        "message_id": f"msg_{uuid.uuid4().hex[:8]}",
        "history": []  # Empty history is required
    }
    
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json"
    }
    
    # Keep track of all messages and IDs
    all_chunks = []
    entity_ids = {
        "conversation_id": payload["conversation_id"],
        "message_id": payload["message_id"],
        "tool_call_ids": [],
        "execution_ids": []
    }
    
    # Open text file for writing all raw data
    with open("agent_response_full.txt", "w") as txt_file:
        txt_file.write("=== AGENT RESPONSE FULL OUTPUT ===\n\n")
        txt_file.write(f"Request Payload: {json.dumps(payload, indent=2)}\n\n")
        txt_file.write("=== RESPONSE CHUNKS ===\n\n")
        
        try:
            print_header("SENDING DEBUG REQUEST")
            print(f"Message: {message}")
            print(f"Stream: {stream}")
            print(f"Payload: {json.dumps(payload, indent=2)}")
            print(f"Headers: {headers}")
            
            # Write request info to text file
            txt_file.write(f"Headers: {json.dumps(headers)}\n\n")
            
            # Make the request and capture full details
            response = requests.post(
                f"{BASE_URL}/agent", 
                json=payload,
                headers=headers
            )
            
            print(f"Status code: {response.status_code}")
            print(f"Response headers: {dict(response.headers)}")
            txt_file.write(f"Status code: {response.status_code}\n")
            txt_file.write(f"Response headers: {json.dumps(dict(response.headers), indent=2)}\n\n")
            
            if stream and response.status_code == 200:
                # Handle streaming response
                print_header("STREAMING RESPONSE")
                raw_chunks = []  # Store raw JSON strings
                content_chunks = []  # Store just the content chunks for the poem
                
                # Store tool results by ID
                tool_results = {}
                active_tools = {}
                
                for line in response.iter_lines():
                    if line:
                        line_text = line.decode('utf-8')
                        raw_chunks.append(line_text)  # Store the raw line
                        
                        # Write raw line to text file
                        txt_file.write(f"{line_text}\n")
                        
                        if line_text.startswith('data: '):
                            json_text = line_text[6:]  # Remove 'data: ' prefix
                            try:
                                # Parse the JSON chunk
                                chunk = json.loads(json_text)
                                # Store for analysis
                                all_chunks.append(chunk)
                                
                                # Track IDs
                                if "execution_context" in chunk and chunk["execution_context"]:
                                    exec_ctx = chunk["execution_context"]
                                    if "execution_id" in exec_ctx and exec_ctx["execution_id"]:
                                        entity_ids["execution_ids"].append(exec_ctx["execution_id"])
                                
                                chunk_type = chunk.get("type", "unknown")
                                
                                # CAPTURE PLANNING INFORMATION
                                if chunk_type == "planner_end":
                                    plan_steps = chunk.get("plan_steps", [])
                                    reasoning = chunk.get("reasoning", "")
                                    print(f"{Colors.CYAN}[Planner completed]{Colors.END}")
                                    print(f"  Plan steps:")
                                    for i, step in enumerate(plan_steps, 1):
                                        print(f"    {i}. {step}")
                                    print(f"  Reasoning: {reasoning}")
                                
                                # CAPTURE TOOL CALLS AND RESPONSES
                                if chunk_type == "tool_start":
                                    tool_call_id = chunk.get("execution_context", {}).get("tool_call_id") or chunk.get("tool_call_id")
                                    if tool_call_id:
                                        entity_ids["tool_call_ids"].append(tool_call_id)
                                        active_tools[tool_call_id] = {
                                            "name": chunk.get("name"),
                                            "arguments": chunk.get("arguments", {})
                                        }
                                
                                if chunk_type == "tool_end":
                                    tool_call_id = chunk.get("tool_call_id")
                                    if tool_call_id in active_tools:
                                        tool_results[tool_call_id] = {
                                            "name": chunk.get("name"),
                                            "content": chunk.get("content", None),
                                            "has_error": chunk.get("has_error", False)
                                        }
                                
                                # FILTERING: Skip printing assistant content chunks to console
                                # but store content for full output at the end
                                if chunk.get("role") == "assistant" and chunk.get("type") == "content":
                                    if "content" in chunk and chunk["content"]:
                                        content_chunks.append(chunk["content"])
                                    continue
                                
                                # Print nicely formatted chunk based on type
                                if chunk_type == "content":
                                    print(f"{Colors.GREEN}{chunk.get('content', '')}{Colors.END}")
                                elif chunk_type == "tool_start":
                                    print(f"{Colors.CYAN}[Starting tool: {chunk.get('name', 'unknown')}]{Colors.END}")
                                    tool_call_id = chunk.get("execution_context", {}).get("tool_call_id") or chunk.get("tool_call_id")
                                    print(f"  Tool call ID: {tool_call_id}")
                                    print(f"  Arguments: {json.dumps(chunk.get('arguments', {}), indent=2)}")
                                elif chunk_type == "tool_end":
                                    tool_name = chunk.get("name", "unknown")
                                    print(f"{Colors.CYAN}[Tool {tool_name} completed]{Colors.END}")
                                    print(f"  Tool call ID: {chunk.get('tool_call_id')}")
                                    
                                    # Display tool result content (important!)
                                    if chunk.get("content"):
                                        try:
                                            # Try to parse as JSON first
                                            result_content = json.loads(chunk.get("content"))
                                            print(f"  Result: {json.dumps(result_content, indent=2)}")
                                        except json.JSONDecodeError:
                                            # Plain text if not JSON
                                            print(f"  Result: {chunk.get('content')}")
                                elif chunk_type not in ["stream_start", "stream_end", "planner_start"]:
                                    print(f"{Colors.CYAN}[{chunk_type}]{Colors.END}")
                                    # Print important data based on chunk type
                                    if chunk_type == "error_chunk" and "error" in chunk:
                                        print(f"  Error: {json.dumps(chunk.get('error'), indent=2)}")
                                    if "execution_context" in chunk:
                                        print(f"  Context: {json.dumps(chunk.get('execution_context', {}), indent=2)}")

                                # After creating forward_chunk in the loop where you process streaming results
                                if "tool_call_id" in chunk and chunk.get("type") in ["tool_start", "tool_end"]:
                                    print(f"{Colors.YELLOW}FULL CHUNK FOR TOOL {chunk.get('name', 'unknown')}: {json.dumps(chunk, indent=2)}{Colors.END}")
                                    
                                    # Check for all possible parent context keys
                                    parent_tool_call_id = None
                                    if "execution_context" in chunk:
                                        ctx = chunk["execution_context"]
                                        print(f"{Colors.CYAN}EXECUTION CONTEXT: {json.dumps(ctx, indent=2)}{Colors.END}")
                                        
                                        # Try different possible parent ID fields
                                        if "master_invoking_tool_call_id" in ctx:
                                            parent_tool_call_id = ctx["master_invoking_tool_call_id"]
                                        elif "parent_tool_call_id" in ctx:
                                            parent_tool_call_id = ctx["parent_tool_call_id"]
                                    
                                    # Only print parent-child if they're actually different
                                    if parent_tool_call_id and parent_tool_call_id != chunk["tool_call_id"]:
                                        print(f"{Colors.GREEN}TRUE PARENT-CHILD RELATIONSHIP: Parent: {parent_tool_call_id}, Child: {chunk['tool_call_id']}{Colors.END}")
                            except json.JSONDecodeError:
                                print(f"{Colors.YELLOW}Unparseable JSON: {json_text[:50]}...{Colors.END}")
                
                # After processing all chunks, print the final content
                if content_chunks:
                    print_header("FINAL CONTENT (POEM)")
                    print(f"{Colors.GREEN}{''.join(content_chunks)}{Colors.END}")
                
                # Display tool results summary
                if tool_results:
                    print_header("TOOL RESULTS SUMMARY")
                    for tool_id, result in tool_results.items():
                        print(f"{Colors.BOLD}Tool: {result['name']} (ID: {tool_id}){Colors.END}")
                        if result.get("has_error"):
                            print(f"  {Colors.RED}Error occurred{Colors.END}")
                        elif result.get("content"):
                            try:
                                # Try to parse as JSON
                                content_obj = json.loads(result["content"])
                                print(f"  Result: {json.dumps(content_obj, indent=2)}")
                            except json.JSONDecodeError:
                                # Print as plain text
                                print(f"  Result: {result['content']}")
                        print("")
                
                # Right before the line: print_header("STRUCTURED DATA SUMMARY")
                # Add this to deduplicate the execution_ids:
                if "execution_ids" in entity_ids:
                    # Convert to a set to keep only unique values, then back to a sorted list
                    entity_ids["execution_ids"] = sorted(list(set(entity_ids["execution_ids"])))
                    print(f"Found {len(entity_ids['execution_ids'])} unique execution IDs.")
                
                # Then continue with the existing code to print the summary
                print_header("STRUCTURED DATA SUMMARY")
                print("Entity IDs:")
                print(json.dumps(entity_ids, indent=2))
                
                print("\nChunk Types Summary:")
                type_counts = {}
                for chunk in all_chunks:
                    chunk_type = chunk.get("type", "unknown")
                    type_counts[chunk_type] = type_counts.get(chunk_type, 0) + 1
                print(json.dumps(type_counts, indent=2))
                
                # Write detailed summary to text file
                txt_file.write("\n\n=== SUMMARY INFORMATION ===\n\n")
                txt_file.write(f"Entity IDs:\n{json.dumps(entity_ids, indent=2)}\n\n")
                txt_file.write(f"Chunk Types Summary:\n{json.dumps(type_counts, indent=2)}\n\n")
                txt_file.write(f"Tool Results:\n{json.dumps(tool_results, indent=2)}\n\n")
                
                # Write to JSON file for structured data analysis
                with open("agent_response_data.json", "w") as f:
                    json.dump({
                        "entity_ids": entity_ids,
                        "chunks": all_chunks,
                        "raw_chunks": raw_chunks,
                        "tool_results": tool_results
                    }, f, indent=2)
                
                print(f"\nFull data saved to agent_response_data.json (structured) and agent_response_full.txt (readable)")
                
                # Call this at the end of send_agent_request_debug
                if "parent_child_relationships" in entity_ids and entity_ids["parent_child_relationships"]:
                    print_tool_hierarchy(entity_ids["parent_child_relationships"])
                
            else:
                # Always print the raw response content in debug mode
                print(f"Raw response content:")
                print(response.content.decode('utf-8')[:1000])
                txt_file.write(f"Raw response content:\n{response.content.decode('utf-8')}\n")
                
        except Exception as e:
            error_message = f"Error making request: {e}"
            print(f"{Colors.RED}{error_message}{Colors.END}")
            txt_file.write(f"ERROR: {error_message}\n")
            if hasattr(e, 'response') and e.response:
                status_code = f"Status code: {e.response.status_code}"
                content = f"Response content: {e.response.content.decode('utf-8')[:1000]}"
                print(f"Status code: {e.response.status_code}")
                print(f"Response content: {e.response.content.decode('utf-8')[:1000]}")
                txt_file.write(f"{status_code}\n{content}\n")

def salesforce_example_debug():
    """Run Salesforce example with debug output."""
    print(f"{Colors.YELLOW}Running Salesforce example with debug output...{Colors.END}")
    send_agent_request_debug()
    print(f"{Colors.YELLOW}Salesforce debug example completed{Colors.END}")

def main():
    parser = argparse.ArgumentParser(description="Agent Server API Client")
    parser.add_argument("--salesforce-debug", action="store_true", help="Run Salesforce example with debug output")
    parser.add_argument("--all", action="store_true", help="Run all examples (except interactive)")
    
    args = parser.parse_args()
    
    if not check_server_status():
        print("Exiting due to server connection failure.")
        sys.exit(1)
    
    agents = list_available_agents()
    if agents and len(agents) > 0:
        master_agent = next((a for a in agents if a['name'] == 'MasterAgent'), agents[0])
        list_agent_tools(master_agent['name'])
    
    # Run requested examples
    if args.salesforce_debug:
        print(f"\n{Colors.BOLD}Running Salesforce Debug Example{Colors.END}")
        salesforce_example_debug()

if __name__ == "__main__":
    print(f"{Colors.BOLD}Testing Salesforce Debug Example{Colors.END}")
    salesforce_example_debug()
