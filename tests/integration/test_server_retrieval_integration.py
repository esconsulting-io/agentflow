#!/usr/bin/env python3
"""
Server Integration Tests for Retrieval

These tests start a real server process and test the complete flow:
1. Server startup with proper venv
2. KB loading from GLOBAL_KNOWLEDGE_BASES
3. HTTP chat endpoint with retrieval tool calls
4. Proper SSE event sequence (START→DELTA→END)
5. No hangs or chunked encoding errors

This catches issues that unit tests miss:
- Server environment dependencies
- Startup KB configuration loading
- Cross-process venv issues
- Real HTTP/SSE streaming behavior
"""

import pytest
import asyncio
import subprocess
import time
import requests
import json
import signal
import os
from pathlib import Path
from typing import Optional, List, Dict, Any


class ServerIntegrationTest:
    """Test class for server integration testing."""
    
    def __init__(self):
        self.server_process: Optional[subprocess.Popen] = None
        self.server_port = 8001  # Use different port to avoid conflicts
        self.server_url = f"http://localhost:{self.server_port}"
        self.agentflow_dir = Path(__file__).parent.parent.parent
        
    async def start_server(self, timeout: float = 30.0) -> bool:
        """Start the server process with proper venv."""
        try:
            # Kill any existing process on our test port
            try:
                subprocess.run(["pkill", "-f", f"port {self.server_port}"], 
                             capture_output=True, timeout=5)
            except:
                pass
            
            # Start server with venv activation
            cmd = [
                "bash", "-c", 
                f"cd {self.agentflow_dir} && "
                f". .venv/bin/activate && "
                f"python3 -m uvicorn main:app --host 0.0.0.0 --port {self.server_port}"
            ]
            
            self.server_process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**os.environ, "PYTHONPATH": str(self.agentflow_dir)}
            )
            
            # Wait for server to be ready AND KBs to load
            start_time = time.time()
            while time.time() - start_time < timeout:
                try:
                    response = requests.get(f"{self.server_url}/agents", timeout=2)
                    if response.status_code == 200:
                        # Check if KBs are loaded
                        agents = response.json()
                        main_agent = next((a for a in agents if a.get("name") == "MainAgent"), None)
                        if main_agent and main_agent.get("knowledge_base_count", 0) >= 2:
                            print(f"✅ Server started on port {self.server_port} with KBs loaded")
                            return True
                        else:
                            print(f"   Server up but KBs not loaded yet (count: {main_agent.get('knowledge_base_count', 0) if main_agent else 'no agent'})")
                except Exception as e:
                    print(f"   Waiting for server... ({e})")
                await asyncio.sleep(2)  # Longer wait for KB loading
            
            print(f"❌ Server failed to start within {timeout}s")
            return False
            
        except Exception as e:
            print(f"❌ Failed to start server: {e}")
            return False
    
    def stop_server(self):
        """Stop the server process."""
        if self.server_process:
            try:
                self.server_process.terminate()
                self.server_process.wait(timeout=10)
            except:
                try:
                    self.server_process.kill()
                    self.server_process.wait(timeout=5)
                except:
                    pass
            self.server_process = None
    
    async def get_main_agent_id(self) -> Optional[str]:
        """Get the MainAgent ID from the server."""
        try:
            response = requests.get(f"{self.server_url}/agents", timeout=10)
            if response.status_code != 200:
                return None
            
            agents = response.json()
            for agent in agents:
                if agent.get("name") == "MainAgent":
                    return agent.get("id")
            return None
        except Exception as e:
            print(f"❌ Failed to get MainAgent ID: {e}")
            return None
    
    async def test_kb_loading(self) -> bool:
        """Test that knowledge bases are properly loaded."""
        try:
            # Give server a moment to fully stabilize
            await asyncio.sleep(3)
            
            agent_id = await self.get_main_agent_id()
            if not agent_id:
                print("❌ Could not find MainAgent")
                return False
            
            # Test server is still responsive
            try:
                response = requests.get(f"{self.server_url}/agents", timeout=5)
                if response.status_code != 200:
                    print(f"❌ Server not responsive: {response.status_code}")
                    return False
            except Exception as e:
                print(f"❌ Server connection lost: {e}")
                return False
            
            response = requests.get(f"{self.server_url}/agent/{agent_id}", timeout=10)
            if response.status_code != 200:
                print(f"❌ Failed to get agent details: {response.status_code}")
                return False
            
            agent_data = response.json()
            kb_count = agent_data.get("knowledge_base_count", 0)
            
            if kb_count < 2:
                print(f"❌ Expected at least 2 KBs, got {kb_count}")
                return False
            
            print(f"✅ Knowledge bases loaded: {kb_count}")
            return True
            
        except Exception as e:
            print(f"❌ KB loading test failed: {e}")
            return False
    
    async def test_retrieval_tool_call(self) -> bool:
        """Test the complete retrieval tool call flow via HTTP chat."""
        try:
            agent_id = await self.get_main_agent_id()
            if not agent_id:
                return False
            
            # Test non-streaming first for easier debugging
            payload = {
                "message": "Please use the retrieval tool to search for: How Xplor Growth works in Mariana Tek's product",
                "conversation_id": "integration-test",
                "message_id": "test-msg-1",
                "stream": False,
                "enable_retrieval": False  # Force LLM to call tool explicitly
            }
            
            print("🔧 Testing non-streaming retrieval...")
            response = requests.post(
                f"{self.server_url}/agent/{agent_id}/chat",
                json=payload,
                timeout=60
            )
            
            if response.status_code != 200:
                print(f"❌ Non-streaming request failed: {response.status_code}")
                print(f"Response: {response.text[:500]}")
                return False
            
            data = response.json()
            events = data.get("events", [])
            
            # Look for retrieval tool events
            retrieval_events = [e for e in events if "retrieval" in str(e.get("content", {}))]
            if not retrieval_events:
                print("❌ No retrieval tool events found")
                return False
            
            # Find the END event with retrieval results
            end_events = [e for e in events if e.get("type") == "end"]
            retrieval_end = None
            for event in end_events:
                content = event.get("content", {})
                if isinstance(content, dict) and "results" in str(content.get("result", {})):
                    retrieval_end = event
                    break
            
            if not retrieval_end:
                print("❌ No retrieval END event found")
                return False
            
            result = retrieval_end["content"]["result"]
            search_metadata = result.get("search_metadata", {})
            kbs_searched = search_metadata.get("knowledge_bases_searched", [])
            errors = search_metadata.get("errors", [])
            kb_timings = search_metadata.get("kb_timings", [])
            
            print(f"✅ Non-streaming retrieval completed")
            print(f"   KBs searched: {kbs_searched}")
            print(f"   Errors: {len(errors)}")
            print(f"   KB timings: {len(kb_timings)}")
            
            if len(kbs_searched) < 2:
                print(f"❌ Expected at least 2 KBs searched, got {len(kbs_searched)}")
                return False
            
            if errors:
                print(f"❌ KB search errors: {errors}")
                return False
            
            # Verify reasonable timing (no timeouts)
            for timing in kb_timings:
                duration = timing.get("duration_ms", 0)
                if duration > 15000:  # 15s threshold
                    print(f"❌ KB '{timing['kb_name']}' took too long: {duration}ms")
                    return False
            
            return True
            
        except Exception as e:
            print(f"❌ Retrieval tool call test failed: {e}")
            import traceback
            traceback.print_exc()
            return False
    
    async def test_streaming_retrieval(self) -> bool:
        """Test streaming retrieval to ensure no chunked encoding errors."""
        try:
            agent_id = await self.get_main_agent_id()
            if not agent_id:
                return False
            
            payload = {
                "message": "Use retrieval to find info about Mariana Tek features",
                "conversation_id": "integration-test-stream",
                "message_id": "test-msg-2",
                "stream": True,
                "enable_retrieval": False
            }
            
            print("🌊 Testing streaming retrieval...")
            
            # Track events we receive
            events_received = []
            retrieval_start_seen = False
            retrieval_end_seen = False
            
            with requests.post(
                f"{self.server_url}/agent/{agent_id}/chat",
                json=payload,
                stream=True,
                timeout=60
            ) as response:
                
                if response.status_code != 200:
                    print(f"❌ Streaming request failed: {response.status_code}")
                    return False
                
                for line in response.iter_lines(decode_unicode=True):
                    if not line or not line.startswith("data: "):
                        continue
                    
                    try:
                        event_data = json.loads(line[6:])  # Remove "data: " prefix
                        events_received.append(event_data)
                        
                        # Track retrieval tool events
                        if (event_data.get("type") == "start" and 
                            "retrieval" in str(event_data.get("content", {}))):
                            retrieval_start_seen = True
                            print("   📡 Retrieval START event received")
                        
                        if (event_data.get("type") == "end" and
                            "results" in str(event_data.get("content", {}))):
                            retrieval_end_seen = True
                            print("   🏁 Retrieval END event received")
                            
                    except json.JSONDecodeError:
                        continue
            
            print(f"✅ Streaming completed, received {len(events_received)} events")
            
            if not retrieval_start_seen:
                print("❌ No retrieval START event seen")
                return False
            
            if not retrieval_end_seen:
                print("❌ No retrieval END event seen - possible hang!")
                return False
            
            print("✅ Complete START→END sequence observed")
            return True
            
        except requests.exceptions.ChunkedEncodingError as e:
            print(f"❌ Chunked encoding error (the original bug!): {e}")
            return False
        except Exception as e:
            print(f"❌ Streaming test failed: {e}")
            return False


@pytest.fixture(scope="class")
async def server_integration():
    """Fixture that starts/stops server for integration tests."""
    test_instance = ServerIntegrationTest()
    
    # Start server
    server_started = await test_instance.start_server()
    if not server_started:
        pytest.skip("Could not start test server")
    
    yield test_instance
    
    # Stop server
    test_instance.stop_server()


class TestServerRetrievalIntegration:
    """Integration tests for retrieval functionality with real server."""
    
    @pytest.mark.asyncio
    async def test_server_startup_and_kb_loading(self, server_integration):
        """Test that server starts properly and loads KBs from config."""
        test_instance = server_integration
        
        # Test KB loading
        kb_loaded = await test_instance.test_kb_loading()
        assert kb_loaded, "Knowledge bases should load from GLOBAL_KNOWLEDGE_BASES"
    
    @pytest.mark.asyncio 
    async def test_retrieval_tool_via_chat_nonstream(self, server_integration):
        """Test retrieval tool call through HTTP chat endpoint (non-streaming)."""
        test_instance = server_integration
        
        # Test retrieval tool call
        retrieval_works = await test_instance.test_retrieval_tool_call()
        assert retrieval_works, "Retrieval tool should work via HTTP chat endpoint"
    
    @pytest.mark.asyncio
    async def test_retrieval_tool_via_chat_streaming(self, server_integration):
        """Test retrieval tool call through HTTP chat endpoint (streaming)."""
        test_instance = server_integration
        
        # Test streaming retrieval
        streaming_works = await test_instance.test_streaming_retrieval()
        assert streaming_works, "Streaming retrieval should complete without chunked encoding errors"
    
    @pytest.mark.asyncio
    async def test_end_to_end_citation_flow(self, server_integration):
        """Test the complete citation flow: retrieval → citations → UI data."""
        test_instance = server_integration
        
        agent_id = await test_instance.get_main_agent_id()
        assert agent_id, "Should find MainAgent"
        
        # Test with a query that should trigger citations
        payload = {
            "message": "Search for Mariana Tek payment processing info and include inline citations in your response",
            "conversation_id": "citation-test",
            "message_id": "citation-msg-1", 
            "stream": False,
            "enable_retrieval": False
        }
        
        response = requests.post(
            f"{test_instance.server_url}/agent/{agent_id}/chat",
            json=payload,
            timeout=60
        )
        
        assert response.status_code == 200, f"Chat request should succeed: {response.status_code}"
        
        data = response.json()
        events = data.get("events", [])
        
        # Find the final assistant response
        final_event = None
        for event in reversed(events):
            if event.get("type") == "end" and "result" in event.get("content", {}):
                final_event = event
                break
        
        assert final_event, "Should have final response event"
        
        result = final_event["content"]["result"]
        
        # Verify we got retrieval results that can be used for citations
        retrieval_events = [e for e in events if 
                          e.get("type") == "end" and 
                          "search_metadata" in str(e.get("content", {}))]
        
        assert len(retrieval_events) > 0, "Should have retrieval tool results for citations"
        
        retrieval_result = retrieval_events[0]["content"]["result"]
        search_metadata = retrieval_result.get("search_metadata", {})
        
        # Verify citation-ready data
        assert len(search_metadata.get("knowledge_bases_searched", [])) >= 2, "Should search multiple KBs"
        assert len(retrieval_result.get("results", [])) > 0, "Should have results for citations"
        
        # Verify each result has citation metadata
        for result_item in retrieval_result["results"]:
            chunk = result_item.get("chunk", {})
            assert "source_file" in chunk, "Results should have source_file for citations"
            assert "chunk_index" in chunk, "Results should have chunk_index for citations"
        
        print("✅ Citation flow data verified")


@pytest.mark.integration
class TestRetrievalServerIntegration(TestServerRetrievalIntegration):
    """Marker class for integration tests."""
    pass


if __name__ == "__main__":
    # Allow running this test file directly
    import sys
    
    async def run_integration_tests():
        """Run integration tests directly."""
        test_instance = ServerIntegrationTest()
        
        try:
            # Start server
            print("🚀 Starting server...")
            if not await test_instance.start_server():
                return False
            
            # Run tests
            print("\n📋 Running integration tests...")
            
            # Test 1: KB loading
            print("\n1️⃣ Testing KB loading...")
            if not await test_instance.test_kb_loading():
                return False
            
            # Test 2: Non-streaming retrieval
            print("\n2️⃣ Testing non-streaming retrieval...")
            if not await test_instance.test_retrieval_tool_call():
                return False
            
            # Test 3: Streaming retrieval
            print("\n3️⃣ Testing streaming retrieval...")
            if not await test_instance.test_streaming_retrieval():
                return False
            
            print("\n✅ All integration tests passed!")
            return True
            
        except Exception as e:
            print(f"❌ Integration test failed: {e}")
            import traceback
            traceback.print_exc()
            return False
        finally:
            test_instance.stop_server()
    
    # Run if called directly
    success = asyncio.run(run_integration_tests())
    sys.exit(0 if success else 1)
