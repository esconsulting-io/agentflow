import pytest
import asyncio
import json
import httpx
from fastapi.testclient import TestClient
from fastapi import status
from main import app
import time

client = TestClient(app)

def test_list_tools():
    """Test the endpoint that lists available tools."""
    response = client.get("/tools")
    assert response.status_code == 200
    tools = response.json()
    assert isinstance(tools, list)
    assert len(tools) > 0
    
    # Verify tool structure
    for tool in tools:
        assert "name" in tool
        assert "description" in tool
        assert "inputSchema" in tool
        assert "tags" in tool
        assert "group" in tool

def test_non_streaming_no_tools_no_history():
    """Test non-streaming agent response without tools or history."""
    payload = {
        "message": "What is 2+2?",
        "enabled_tools": [],
        "history": [],
        "stream": False
    }
    
    response = client.post("/agent", json=payload)
    assert response.status_code == 200
    
    data = response.json()
    assert "response" in data
    assert data["response"]  # Content should not be empty
    assert data["response"].strip() != ""

def test_non_streaming_no_tools_with_history():
    """Test non-streaming agent response with history but no tools."""
    payload = {
        "message": "What did I just ask you?",
        "enabled_tools": [],
        "history": [
            {
                "role": "user",
                "content": "What is the capital of France?"
            },
            {
                "role": "assistant",
                "content": "The capital of France is Paris."
            }
        ],
        "stream": False
    }
    
    response = client.post("/agent", json=payload)
    assert response.status_code == 200
    
    data = response.json()
    assert "response" in data
    assert data["response"]  # Content should not be empty
    assert data["response"].strip() != ""
    # The response should reference Paris or the previous question
    assert "capital" in data["response"].lower() or "france" in data["response"].lower() or "paris" in data["response"].lower()

def test_non_streaming_with_tool_call():
    """Test non-streaming agent response with deterministic tool call."""
    payload = {
        "message": "Double the number 5 using the test_math tool.",
        "enabled_tools": ["test_math"],
        "history": [],
        "stream": False,
        "temperature": 0  # Ensure deterministic response
    }
    
    response = client.post("/agent", json=payload)
    assert response.status_code == 200
    
    data = response.json()
    assert "response" in data
    assert data["response"].strip() != ""
    
    # Check for test_math tool call result
    assert "10" in data["response"]  # 5 doubled should be 10
    
    # Check tool results if available
    if "tool_results" in data:
        assert len(data["tool_results"]) > 0
        tool_result = data["tool_results"][0]
        assert tool_result["tool"] == "test_math"
        # Parse the result string back to a dictionary
        result_dict = json.loads(tool_result["result"])
        assert result_dict["result"] == 10
        assert result_dict["input"] == 5
        assert result_dict["operation"] == "double"

@pytest.mark.asyncio
async def test_streaming_no_tools():
    """Test streaming agent response without tools."""
    payload = {
        "message": "What is 2+2?",
        "enabled_tools": [],
        "history": [],
        "stream": True,
        "temperature": 0  # Ensure deterministic response
    }
    
    with client.stream("POST", "/agent", json=payload) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        
        content = ""
        for line in response.iter_lines():
            if line:
                try:
                    data = json.loads(line)
                    assert "type" in data
                    if data["type"] == "content" and "content" in data:
                        content += data["content"]
                except json.JSONDecodeError:
                    continue
        
        assert content.strip() != ""
        assert "4" in content

@pytest.mark.asyncio
async def test_streaming_with_tool_call():
    """Test streaming agent response with deterministic tool call."""
    payload = {
        "message": "Double the number 5 using the test_math tool.",
        "enabled_tools": ["test_math"],
        "history": [],
        "stream": True,
        "temperature": 0  # Ensure deterministic response
    }
    
    with client.stream("POST", "/agent", json=payload) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        
        content = ""
        tool_called = False
        tool_result = None
        
        for line in response.iter_lines():
            if line:
                try:
                    data = json.loads(line)
                    assert "type" in data
                    
                    if data["type"] == "content" and "content" in data:
                        content += data["content"]
                    elif data["type"] == "tool_start" and "tool" in data:
                        tool_called = True
                        assert data["tool"] == "test_math"
                    elif data["type"] == "tool_end" and "tool" in data and "result" in data:
                        tool_result = json.loads(data["result"])
                except json.JSONDecodeError:
                    continue
        
        assert content.strip() != ""
        assert tool_called
        assert tool_result is not None
        assert tool_result["result"] == 10  # 5 doubled should be 10
        assert tool_result["input"] == 5
        assert tool_result["operation"] == "double"
        assert "10" in content

@pytest.mark.asyncio
async def test_parallel_tool_calls():
    """Test that multiple tool calls can be executed in parallel using deterministic tools."""
    payload = {
        "message": "Double 5 and triple 6 using the test_math tool.",
        "enabled_tools": ["test_math"],
        "history": [],
        "stream": True,
        "temperature": 0  # Ensure deterministic response
    }
    
    with client.stream("POST", "/agent", json=payload) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        
        content = ""
        tool_calls = []
        tool_results = []
        
        for line in response.iter_lines():
            if line:
                try:
                    data = json.loads(line)
                    assert "type" in data
                    
                    if data["type"] == "content" and "content" in data:
                        content += data["content"]
                    elif data["type"] == "tool_start" and "tool" in data:
                        tool_calls.append(data["tool"])
                    elif data["type"] == "tool_end" and "tool" in data and "result" in data:
                        result_dict = json.loads(data["result"])
                        tool_results.append((data["tool"], result_dict))
                except json.JSONDecodeError:
                    continue
        
        # Verify we got both calculations
        assert len(tool_calls) == 2
        assert len(tool_results) == 2
        
        # Verify results (10 for doubling 5, 18 for tripling 6)
        results = [result[1]["result"] for result in tool_results]
        assert 10 in results  # 5 doubled
        assert 18 in results  # 6 tripled

@pytest.mark.asyncio
async def test_parallel_user_data_fetch():
    """Test parallel fetching of user data using the deterministic fetch_user_data tool."""
    payload = {
        "message": "Get data for user_1 and user_2.",
        "enabled_tools": ["fetch_user_data"],
        "history": [],
        "stream": True,
        "temperature": 0  # Ensure deterministic response
    }
    
    with client.stream("POST", "/agent", json=payload) as response:
        assert response.status_code == 200
        
        tool_calls = []
        tool_results = []
        
        for line in response.iter_lines():
            if line:
                try:
                    data = json.loads(line)
                    if data["type"] == "tool_start" and "tool" in data:
                        tool_calls.append(data["tool"])
                    elif data["type"] == "tool_end" and "tool" in data and "result" in data:
                        result_dict = json.loads(data["result"])
                        tool_results.append((data["tool"], result_dict))
                except json.JSONDecodeError:
                    continue
        
        assert len(tool_calls) == 2
        assert len(tool_results) == 2
        
        # Verify we got data for both users
        user_ids = set()
        for _, result in tool_results:
            user_ids.add(result["user_id"])
            assert "data" in result
            assert "name" in result["data"]
            assert "email" in result["data"]
            assert "location" in result["data"]
        
        assert "user_1" in user_ids
        assert "user_2" in user_ids

@pytest.mark.asyncio
async def test_serial_user_data_fetch():
    """Test serial fetching of user data with delays using the deterministic fetch_user_data tool."""
    payload = {
        "message": "Get data for user_1, then after receiving it, get data for user_2.",
        "enabled_tools": ["fetch_user_data"],
        "history": [],
        "stream": True,
        "temperature": 0  # Ensure deterministic response
    }
    
    with client.stream("POST", "/agent", json=payload) as response:
        assert response.status_code == 200
        
        tool_calls = []
        tool_results = []
        last_tool_end_time = None
        
        for line in response.iter_lines():
            if line:
                try:
                    data = json.loads(line)
                    if data["type"] == "tool_start" and "tool" in data:
                        tool_calls.append((time.time(), data["tool"]))
                    elif data["type"] == "tool_end" and "tool" in data and "result" in data:
                        current_time = time.time()
                        if last_tool_end_time is not None:
                            # Verify there's a gap between tool calls
                            assert current_time - last_tool_end_time > 0
                        last_tool_end_time = current_time
                        result_dict = json.loads(data["result"])
                        tool_results.append((data["tool"], result_dict))
                except json.JSONDecodeError:
                    continue
        
        assert len(tool_calls) == 2
        assert len(tool_results) == 2
        
        # Verify the order of user data fetches
        user_ids = [result[1]["user_id"] for result in tool_results]
        assert user_ids[0] == "user_1"
        assert user_ids[1] == "user_2"

if __name__ == "__main__":
    pytest.main(["-xvs", "test_agent.py"]) 