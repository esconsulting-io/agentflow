#!/usr/bin/env python3
"""
Configuration Endpoints Test

Tests the agent and subagent configuration endpoints to ensure they work correctly
for UI display of agent configurations.

Usage:
    python test_config_endpoints.py
"""

import requests
import json
import time
from typing import Dict, Any, Optional

# Test configuration
BASE_URL = "http://localhost:8000"
REQUEST_TIMEOUT = 30

class ConfigEndpointsTest:
    """Test runner for configuration endpoints"""
    
    def __init__(self):
        self.test_agent_id: Optional[str] = None
        self.test_subagent_name: Optional[str] = None
        self.passed = 0
        self.failed = 0
    
    def make_request(self, method: str, url: str, **kwargs) -> Dict[str, Any]:
        """Make HTTP request with error handling"""
        try:
            response = requests.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
            return {
                'status_code': response.status_code,
                'data': response.json() if response.content else None,
                'headers': dict(response.headers)
            }
        except requests.exceptions.RequestException as e:
            return {
                'status_code': -1,
                'error': str(e),
                'data': None
            }
    
    def test_health_check(self) -> bool:
        """Test server health"""
        print("🧪 Testing: GET / - Health check")
        
        response = self.make_request('GET', f"{BASE_URL}/")
        
        if response['status_code'] == 200:
            print("   ✅ Server is running")
            return True
        else:
            print(f"   ❌ Server not running: {response}")
            return False
    
    def test_create_agent(self) -> bool:
        """Create a test agent for configuration testing"""
        print("🧪 Testing: POST /agents - Create test agent")
        
        # Use timestamp to ensure unique names
        unique_suffix = str(int(time.time() * 1000))[-6:]
        agent_data = {
            "name": f"ConfigTestAgent_{unique_suffix}",
            "description": "Agent for testing configuration endpoints",
            "enable_planning": True,
            "enable_reasoning": True,
            "enable_reflection": False,
            "enable_retrieval": True
        }
        
        response = self.make_request('POST', f"{BASE_URL}/agents", params=agent_data)
        
        if response['status_code'] == 200 and response['data']:
            self.test_agent_id = response['data']['id']
            print(f"   ✅ Created agent with ID: {self.test_agent_id}")
            return True
        else:
            print(f"   ❌ Failed to create agent: {response}")
            return False
    
    def test_agent_config(self) -> bool:
        """Test getting agent configuration"""
        if not self.test_agent_id:
            print("   ❌ No test agent ID available")
            return False
            
        print(f"🧪 Testing: GET /agent/{self.test_agent_id}/config - Get agent configuration")
        
        response = self.make_request('GET', f"{BASE_URL}/agent/{self.test_agent_id}/config")
        
        if response['status_code'] == 200 and response['data']:
            config = response['data']
            print("   ✅ ✅ Agent configuration retrieved successfully")
            print(f"   ✅    - Name: {config.get('name')}")
            print(f"   ✅    - Description: {config.get('description')}")
            print(f"   ✅    - LLM Config: {config.get('llm_config')}")
            print(f"   ✅    - Enable Planning: {config.get('enable_planning')}")
            print(f"   ✅    - Enable Reasoning: {config.get('enable_reasoning')}")
            print(f"   ✅    - Enable Reflection: {config.get('enable_reflection')}")
            print(f"   ✅    - Enable Retrieval: {config.get('enable_retrieval')}")
            print(f"   ✅    - System Prompt Length: {len(config.get('system_prompt', ''))} chars")
            print(f"   ✅    - Tool Count: {config.get('tool_count')}")
            print(f"   ✅    - Sub-agent Count: {config.get('sub_agent_count')}")
            return True
        else:
            print(f"   ❌ Failed to get agent configuration: {response}")
            return False
    
    def test_list_subagents(self) -> bool:
        """Test listing sub-agents"""
        if not self.test_agent_id:
            print("   ❌ No test agent ID available")
            return False
            
        print(f"🧪 Testing: GET /agent/{self.test_agent_id}/subagents - List sub-agents")
        
        response = self.make_request('GET', f"{BASE_URL}/agent/{self.test_agent_id}/subagents")
        
        if response['status_code'] == 200:
            subagents = response['data'] or []
            print(f"   ✅ Listed {len(subagents)} sub-agents")
            return True
        else:
            print(f"   ❌ Failed to list sub-agents: {response}")
            return False
    
    def test_create_subagent(self) -> bool:
        """Create a test sub-agent"""
        if not self.test_agent_id:
            print("   ❌ No test agent ID available")
            return False
            
        print(f"🧪 Testing: POST /agent/{self.test_agent_id}/subagents - Create sub-agent")
        
        # Use same unique suffix for sub-agent
        unique_suffix = str(int(time.time() * 1000))[-6:]
        subagent_data = {
            "name": f"TestSubAgent_{unique_suffix}",
            "description": "Test sub-agent for configuration endpoint testing",
            "enable_reasoning": True,
            "enable_retrieval": True
        }
        
        response = self.make_request('POST', f"{BASE_URL}/agent/{self.test_agent_id}/subagents", json=subagent_data)
        
        if response['status_code'] == 200:
            self.test_subagent_name = f"TestSubAgent_{unique_suffix}"
            print(f"   ✅ Sub-agent created successfully: {self.test_subagent_name}")
            return True
        else:
            print(f"   ❌ Failed to create sub-agent: {response}")
            return False
    
    def test_subagent_config(self) -> bool:
        """Test getting sub-agent configuration"""
        if not self.test_agent_id:
            print("   ❌ No test agent ID available")
            return False
            
        print(f"🧪 Testing: GET /agent/{self.test_agent_id}/subagents/{self.test_subagent_name}/config - Get sub-agent configuration")
        
        response = self.make_request('GET', f"{BASE_URL}/agent/{self.test_agent_id}/subagents/{self.test_subagent_name}/config")
        
        if response['status_code'] == 200 and response['data']:
            config = response['data']
            print("   ✅ ✅ Sub-agent configuration retrieved successfully")
            print(f"   ✅    - Name: {config.get('name')}")
            print(f"   ✅    - Description: {config.get('description')}")
            print(f"   ✅    - LLM Config: {config.get('llm_config')}")
            print(f"   ✅    - Enable Reasoning: {config.get('enable_reasoning')}")
            print(f"   ✅    - Enable Retrieval: {config.get('enable_retrieval')}")
            print(f"   ✅    - System Prompt Length: {len(config.get('system_prompt', ''))} chars")
            return True
        else:
            print(f"   ❌ Failed to get sub-agent configuration: {response}")
            return False
    
    def test_subagent_tools(self) -> bool:
        """Test getting sub-agent tools"""
        if not self.test_agent_id:
            print("   ❌ No test agent ID available")
            return False
            
        print(f"🧪 Testing: GET /agent/{self.test_agent_id}/subagents/{self.test_subagent_name}/tools - Get sub-agent tools")
        
        response = self.make_request('GET', f"{BASE_URL}/agent/{self.test_agent_id}/subagents/{self.test_subagent_name}/tools")
        
        if response['status_code'] == 200:
            tools = response['data'] or []
            print(f"   ✅ Listed {len(tools)} tools for sub-agent")
            return True
        else:
            print(f"   ❌ Failed to get sub-agent tools: {response}")
            return False
    
    def test_agent_tools(self) -> bool:
        """Test getting agent tools"""
        if not self.test_agent_id:
            print("   ❌ No test agent ID available")
            return False
            
        print(f"🧪 Testing: GET /agent/{self.test_agent_id}/tools - List agent tools")
        
        response = self.make_request('GET', f"{BASE_URL}/agent/{self.test_agent_id}/tools")
        
        if response['status_code'] == 200:
            tools = response['data'] or []
            print(f"   ✅ Listed {len(tools)} tools for agent")
            return True
        else:
            print(f"   ❌ Failed to list agent tools: {response}")
            return False
    
    def test_agent_details(self) -> bool:
        """Test getting agent details"""
        if not self.test_agent_id:
            print("   ❌ No test agent ID available")
            return False
            
        print(f"🧪 Testing: GET /agent/{self.test_agent_id} - Get agent details")
        
        response = self.make_request('GET', f"{BASE_URL}/agent/{self.test_agent_id}")
        
        if response['status_code'] == 200 and response['data']:
            agent = response['data']
            print(f"   ✅ Agent details retrieved: {agent.get('name')}")
            return True
        else:
            print(f"   ❌ Failed to get agent details: {response}")
            return False
    
    def run_all_tests(self) -> bool:
        """Run all configuration endpoint tests"""
        print("🚀 Configuration Endpoints Test")
        print("=" * 70)
        print()
        print("=" * 70)
        print("CONFIGURATION ENDPOINTS TEST")
        print("=" * 70)
        print()
        
        tests = [
            self.test_health_check,
            self.test_create_agent,
            self.test_agent_config,
            self.test_list_subagents,
            self.test_create_subagent,
            self.test_subagent_config,
            self.test_subagent_tools,
            self.test_agent_tools,
            self.test_agent_details,
        ]
        
        for test in tests:
            if test():
                self.passed += 1
            else:
                self.failed += 1
        
        print("   ✅ Configuration endpoints test completed successfully")
        print("   ✅ ")
        
        if self.failed == 0:
            print("🎉 ALL TESTS PASSED! The configuration endpoints are working correctly.")
            return True
        else:
            print(f"❌ Some tests failed. Check the server and try again.")
            return False

def main():
    """Main test function"""
    test_runner = ConfigEndpointsTest()
    success = test_runner.run_all_tests()
    exit(0 if success else 1)

if __name__ == "__main__":
    main() 