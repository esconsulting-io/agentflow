#!/usr/bin/env python3
"""Test to see if planning provides a direct answer."""

import asyncio
import httpx
import json

async def test_planning_direct_answer():
    """Test to see if planning provides a direct answer."""
    
    base_url = "http://localhost:8000"
    
    # Enable planning
    payload = {
        "message": "Hello, how are you?",
        "history": [],
        "stream": False,
        "enabled_tools": [],
        "enable_retrieval": False,
        "enable_planning": True,
        "enable_reasoning": False,
        "enable_reflection": False
    }
    
    print("Testing planning direct answer...")
    print("=" * 80)
    
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            response = await client.post(
                f"{base_url}/chat",
                json=payload
            )
            
            if response.status_code == 200:
                chunks = response.json()
                
                # Look for planning results
                planning_results = []
                direct_responses = []
                
                for i, chunk in enumerate(chunks):
                    stage = chunk.get('stage', '')
                    call_name = chunk.get('call_name', '')
                    content = chunk.get('content', '')
                    
                    # Look for planning tool results
                    if stage == 'result' and isinstance(content, dict) and content.get('name') == 'planning':
                        result = content.get('result', '')
                        planning_results.append({
                            'chunk': i,
                            'result': result
                        })
                        print(f"\n[{i}] Planning result:")
                        if isinstance(result, str):
                            try:
                                parsed = json.loads(result)
                                print(f"  requires_plan: {parsed.get('requires_plan')}")
                                print(f"  answer: {parsed.get('answer', 'N/A')}")
                                
                                # Check if planning provided a direct answer
                                if parsed.get('requires_plan') is False and parsed.get('answer'):
                                    direct_responses.append(parsed['answer'])
                            except:
                                print(f"  Raw result: {result[:200]}...")
                        else:
                            print(f"  Result type: {type(result)}")
                    
                    # Also check for streamed text that might be the planning answer
                    if stage == 'result' and call_name == 'Master Agent' and isinstance(content, str):
                        # This might be the planning answer being streamed
                        pass
                
                print(f"\n\nTotal planning results: {len(planning_results)}")
                print(f"Direct answers from planning: {len(direct_responses)}")
                
                if direct_responses:
                    print("\nPlanning provided these direct answers:")
                    for ans in direct_responses:
                        print(f"  - {ans}")
                    print("\n⚠️  This explains why there's no LLM activity!")
                    print("   Planning is providing a direct answer and skipping the LLM.")
                
            else:
                print(f"❌ Request failed with status {response.status_code}")
                
        except Exception as e:
            print(f"❌ Test failed with error: {e}")
            import traceback
            traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(test_planning_direct_answer()) 