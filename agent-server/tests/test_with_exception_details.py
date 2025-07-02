#!/usr/bin/env python3
"""Test looking for error chunks."""

import asyncio
import httpx
import json

async def test_with_exception_details():
    """Test looking for error chunks."""
    
    base_url = "http://localhost:8000"
    
    # Simple request
    payload = {
        "message": "Hello, how are you?",
        "history": [],
        "stream": False,
        "enabled_tools": [],
        "enable_retrieval": False,
        "enable_planning": False,
        "enable_reasoning": False,
        "enable_reflection": False
    }
    
    print("Testing for error chunks...")
    print("=" * 80)
    
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            response = await client.post(
                f"{base_url}/chat",
                json=payload
            )
            
            if response.status_code == 200:
                chunks = response.json()
                print(f"Total chunks: {len(chunks)}")
                
                # Look for any errors or exceptions
                errors_found = []
                
                for i, chunk in enumerate(chunks):
                    stage = chunk.get('stage', '')
                    status = chunk.get('status', '')
                    content = chunk.get('content', '')
                    call_name = chunk.get('call_name', '')
                    
                    # Check for error status
                    if status == 'error':
                        errors_found.append({
                            'chunk': i,
                            'call_name': call_name,
                            'content': content
                        })
                        print(f"\n[{i}] ERROR chunk from {call_name}:")
                        print(f"  Content: {json.dumps(content, indent=2)}")
                    
                    # Check for error in content
                    if isinstance(content, dict) and ('error' in content or 'error_type' in content):
                        errors_found.append({
                            'chunk': i,
                            'call_name': call_name,
                            'content': content
                        })
                        print(f"\n[{i}] Content with error from {call_name}:")
                        print(f"  Content: {json.dumps(content, indent=2)}")
                    
                    # Print all chunk summaries
                    if content:
                        content_preview = str(content)[:100] if not isinstance(content, dict) else f"dict with keys: {list(content.keys())}"
                        print(f"[{i}] {stage} from {call_name}: {content_preview}")
                
                print(f"\n\nTotal errors found: {len(errors_found)}")
                
                # Check last chunk for completion status
                if chunks:
                    last_chunk = chunks[-1]
                    print(f"\nLast chunk status: stage={last_chunk.get('stage')}, status={last_chunk.get('status')}")
                
            else:
                print(f"❌ Request failed with status {response.status_code}")
                print(f"Response: {response.text}")
                
        except Exception as e:
            print(f"❌ Test failed with error: {e}")
            import traceback
            traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(test_with_exception_details()) 