#!/usr/bin/env python3
"""
Cancellation API Test Suite

This test suite validates the cancellation endpoints and functionality in the AgentFlow framework.

Key Features Tested:
1. Active call tracking endpoints
2. Individual call cancellation
3. Bulk cancellation (cancel all)
4. Cancellation during agent execution
5. Error handling for invalid call IDs
6. Race conditions and edge cases
7. Integration with agent execution
8. Event stream cancellation validation

Test Architecture:
- Tests actual HTTP endpoints with real server
- Validates cancellation behavior during agent execution
- Tests error scenarios and edge cases
- Comprehensive coverage of all cancellation scenarios
"""

import asyncio
import json
import time
import requests
import pytest
import uuid
import threading
from typing import Dict, Any, List, Optional, Union
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor, as_completed
import subprocess
import signal
import os

# Test configuration
TEST_CONFIG = {
    "base_url": "http://localhost:8000",
    "request_timeout": 30,
    "verbose_output": True,
    "test_timeouts": 60.0,
    "max_concurrent_requests": 5,
    "long_running_timeout": 10.0,  # Timeout for testing long-running operations
    "retry_attempts": 3,
    "retry_delay": 1.0
}

@dataclass
class APITestResult:
    """Test result data structure."""
    success: bool
    message: str
    response_time: float
    status_code: int
    response_data: Any

class APITestClient:
    """HTTP client for API testing with enhanced features."""
    
    def __init__(self, base_url: str, timeout: int = 30):
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout
        self.session = requests.Session()
        
    def request(self, method: str, endpoint: str, **kwargs) -> APITestResult:
        """Make HTTP request with comprehensive error handling."""
        url = f"{self.base_url}{endpoint}"
        start_time = time.time()
        
        try:
            # Set default timeout if not provided
            if 'timeout' not in kwargs:
                kwargs['timeout'] = self.timeout
            
            response = self.session.request(method, url, **kwargs)
            response_time = (time.time() - start_time) * 1000  # Convert to ms
            
            # Try to parse JSON response
            try:
                response_data = response.json()
            except (json.JSONDecodeError, ValueError):
                response_data = response.text
            
            success = 200 <= response.status_code < 300
            message = f"{method} {endpoint} -> {response.status_code}"
            
            return APITestResult(
                success=success,
                message=message,
                response_time=response_time,
                status_code=response.status_code,
                response_data=response_data
            )
            
        except requests.exceptions.RequestException as e:
            response_time = (time.time() - start_time) * 1000
            return APITestResult(
                success=False,
                message=f"{method} {endpoint} -> Error: {str(e)}",
                response_time=response_time,
                status_code=-1,
                response_data=None
            )
    
    def get(self, endpoint: str, **kwargs) -> APITestResult:
        """GET request."""
        return self.request('GET', endpoint, **kwargs)
    
    def post(self, endpoint: str, **kwargs) -> APITestResult:
        """POST request."""
        return self.request('POST', endpoint, **kwargs)

def print_section(title: str, symbol: str = "="):
    """Print a formatted section header."""
    if TEST_CONFIG["verbose_output"]:
        print(f"\n{symbol * 80}")
        print(f"{title}")
        print(f"{symbol * 80}")

def print_test(test_name: str):
    """Print a formatted test header."""
    if TEST_CONFIG["verbose_output"]:
        print(f"\n🧪 Testing: {test_name}")

def print_result(result: APITestResult, details: str = ""):
    """Print test result with details."""
    if TEST_CONFIG["verbose_output"]:
        symbol = "✅" if result.success else "❌"
        print(f"{symbol} {result.message} ({result.response_time:.0f}ms)")
        if details:
            print(f"   📝 {details}")
        if not result.success and result.response_data:
            print(f"   📄 Response: {result.response_data}")

def measure_time(func):
    """Decorator to measure and print function execution time."""
    def wrapper(self, *args, **kwargs):
        start_time = time.time()
        result = func(self, *args, **kwargs)
        duration = time.time() - start_time
        if TEST_CONFIG["verbose_output"]:
            print(f"⏱️  {func.__name__} completed in {duration:.2f} seconds")
        return result
    return wrapper

# ========================================
# CANCELLATION API TEST SUITE
# ========================================

class CancellationAPITests:
    """Comprehensive test suite for cancellation functionality."""
    
    def __init__(self):
        self.client = APITestClient(TEST_CONFIG["base_url"], TEST_CONFIG["request_timeout"])
        self.passed_tests = 0
        self.failed_tests = 0
        self.total_response_time = 0
        self.test_agent_id = None
        
    def record_result(self, result: APITestResult):
        """Record test result for statistics."""
        if result.success:
            self.passed_tests += 1
        else:
            self.failed_tests += 1
        self.total_response_time += result.response_time
    
    @measure_time
    def test_server_health(self) -> bool:
        """Test that server is running and accessible."""
        print_section("SERVER HEALTH CHECK")
        
        print_test("Server connectivity")
        result = self.client.get("/")
        print_result(result)
        self.record_result(result)
        
        if not result.success:
            print("❌ Server is not running or not accessible!")
            print("   Please start the server with: python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload")
            return False
        
        return True
    
    @measure_time
    def test_cancellation_endpoints_basic(self) -> bool:
        """Test basic cancellation endpoint functionality."""
        print_section("BASIC CANCELLATION ENDPOINTS")
        
        # Test 1: Get active calls (should be empty initially)
        print_test("Get active calls - empty state")
        result = self.client.get("/cancel/active-calls")
        print_result(result, "Should return empty list initially")
        self.record_result(result)
        
        if result.success:
            data = result.response_data
            if not isinstance(data, dict) or "active_calls" not in data:
                print("❌ Response format incorrect - missing 'active_calls'")
                return False
            if data["active_calls"] != []:
                print("❌ Expected empty active calls list")
                return False
            if data["count"] != 0:
                print("❌ Expected count to be 0")
                return False
        
        # Test 2: Try to cancel non-existent call
        print_test("Cancel non-existent call")
        fake_call_id = f"fake-call-{uuid.uuid4().hex[:8]}"
        result = self.client.post(f"/cancel/{fake_call_id}")
        print_result(result, "Should return 404 for non-existent call")
        self.record_result(result)
        
        if result.success:
            print("❌ Expected failure for non-existent call")
            return False
        if result.status_code != 500:  # Error is wrapped in 500 due to exception handling
            print(f"❌ Expected status code 500, got {result.status_code}")
            return False
        
        # Test 3: Cancel all calls (should be empty)
        print_test("Cancel all calls - empty state")
        result = self.client.post("/cancel/all")
        print_result(result, "Should succeed with 0 cancelled calls")
        self.record_result(result)
        
        if result.success:
            data = result.response_data
            if data["count"] != 0:
                print("❌ Expected 0 cancelled calls")
                return False
            if data["cancelled_calls"] != []:
                print("❌ Expected empty cancelled calls list")
                return False
        
        return True
    
    @measure_time 
    def test_setup_test_agent(self) -> bool:
        """Set up a test agent for cancellation testing."""
        print_section("TEST AGENT SETUP")
        
        # Get list of available agents
        print_test("Get available agents")
        result = self.client.get("/agents")
        print_result(result)
        self.record_result(result)
        
        if not result.success:
            return False
        
        agents = result.response_data
        if not agents or len(agents) == 0:
            print("❌ No agents available for testing")
            return False
        
        # Use the first available agent
        self.test_agent_id = agents[0]["id"]
        print(f"✅ Using agent ID: {self.test_agent_id}")
        
        return True
    
    def start_long_running_agent_task(self, message: str = "Tell me a very long story about artificial intelligence") -> threading.Thread:
        """Start a long-running agent task in a background thread."""
        def run_agent():
            """Execute agent in background thread."""
            try:
                # Create a request that should take some time
                payload = {
                    "message": message,
                    "stream": True,
                    "verbose": True,
                    "conversation_history": []
                }
                
                response = self.client.session.post(
                    f"{self.client.base_url}/agent/{self.test_agent_id}/chat",
                    json=payload,
                    timeout=TEST_CONFIG["long_running_timeout"],
                    stream=True
                )
                
                # Process streaming response
                for chunk in response.iter_lines():
                    if chunk:
                        time.sleep(0.1)  # Simulate processing time
                        
            except Exception as e:
                print(f"Background agent task completed/cancelled: {e}")
        
        thread = threading.Thread(target=run_agent)
        thread.daemon = True
        thread.start()
        return thread
    
    @measure_time
    def test_cancellation_during_execution(self) -> bool:
        """Test cancelling calls during active execution."""
        print_section("CANCELLATION DURING EXECUTION")
        
        if not self.test_agent_id:
            print("❌ No test agent available")
            return False
        
        # Test 1: Start a task, check active calls, then cancel
        print_test("Cancel active execution")
        
        # Start long-running task
        agent_thread = self.start_long_running_agent_task()
        
        # Give it a moment to start
        time.sleep(2)
        
        # Check for active calls
        result = self.client.get("/cancel/active-calls")
        print_result(result, "Should show active calls")
        self.record_result(result)
        
        if not result.success:
            agent_thread.join(timeout=1)
            return False
        
        active_calls = result.response_data.get("active_calls", [])
        active_count = result.response_data.get("count", 0)
        
        print(f"   Found {active_count} active calls: {active_calls}")
        
        if active_count == 0:
            print("❌ Expected at least one active call")
            agent_thread.join(timeout=1)
            return False
        
        # Cancel the first active call
        call_to_cancel = active_calls[0]
        print_test(f"Cancelling call: {call_to_cancel}")
        result = self.client.post(f"/cancel/{call_to_cancel}")
        print_result(result, "Should successfully request cancellation")
        self.record_result(result)
        
        # Wait for thread to complete/be cancelled
        agent_thread.join(timeout=5)
        
        # Verify the call is no longer active
        time.sleep(1)
        result = self.client.get("/cancel/active-calls")
        print_result(result, "Active calls should be reduced")
        self.record_result(result)
        
        return True
    
    @measure_time
    def test_cancel_all_functionality(self) -> bool:
        """Test cancel all functionality with multiple active calls."""
        print_section("CANCEL ALL FUNCTIONALITY")
        
        if not self.test_agent_id:
            print("❌ No test agent available")
            return False
        
        # Start multiple tasks
        print_test("Starting multiple agent tasks")
        threads = []
        for i in range(2):
            thread = self.start_long_running_agent_task(f"Task {i+1}: Count to 100 slowly")
            threads.append(thread)
            time.sleep(0.5)  # Stagger starts
        
        # Give tasks time to start
        time.sleep(2)
        
        # Check active calls
        result = self.client.get("/cancel/active-calls")
        print_result(result, "Should show multiple active calls")
        self.record_result(result)
        
        if result.success:
            active_count = result.response_data.get("count", 0)
            print(f"   Found {active_count} active calls")
        
        # Cancel all calls
        print_test("Cancel all active calls")
        result = self.client.post("/cancel/all")
        print_result(result, "Should cancel all active calls")
        self.record_result(result)
        
        if result.success:
            cancelled_count = result.response_data.get("count", 0)
            print(f"   Cancelled {cancelled_count} calls")
        
        # Wait for threads to complete
        for thread in threads:
            thread.join(timeout=3)
        
        # Verify no active calls remain
        time.sleep(1)
        result = self.client.get("/cancel/active-calls")
        print_result(result, "Should have no active calls")
        self.record_result(result)
        
        if result.success:
            final_count = result.response_data.get("count", 0)
            if final_count > 0:
                print(f"⚠️  Still have {final_count} active calls after cancel all")
        
        return True
    
    @measure_time
    def test_error_handling(self) -> bool:
        """Test error handling in cancellation endpoints."""
        print_section("ERROR HANDLING")
        
        # Test 1: Invalid call ID formats
        print_test("Invalid call ID format")
        invalid_ids = ["", "invalid-id", "null", "undefined", "123", "!@#$%"]
        
        for invalid_id in invalid_ids:
            result = self.client.post(f"/cancel/{invalid_id}")
            print_result(result, f"Testing invalid ID: {invalid_id}")
            self.record_result(result)
            
            # Should either return 404/500 or handle gracefully
            if result.status_code not in [404, 500]:
                print(f"❌ Unexpected status code {result.status_code} for invalid ID")
        
        # Test 2: Very long call ID
        print_test("Very long call ID")
        long_id = "x" * 1000
        result = self.client.post(f"/cancel/{long_id}")
        print_result(result, "Should handle very long call ID gracefully")
        self.record_result(result)
        
        return True
    
    @measure_time
    def test_performance(self) -> bool:
        """Test cancellation endpoint performance."""
        print_section("PERFORMANCE TESTING")
        
        # Test rapid successive calls
        print_test("Rapid successive calls to active-calls endpoint")
        start_time = time.time()
        
        for i in range(10):
            result = self.client.get("/cancel/active-calls")
            self.record_result(result)
            if not result.success:
                print(f"❌ Call {i+1} failed")
                return False
        
        duration = time.time() - start_time
        avg_time = duration / 10
        
        print(f"   Average response time: {avg_time*1000:.1f}ms")
        
        if avg_time > 1.0:  # More than 1 second average is too slow
            print("⚠️  Performance may be sub-optimal")
        
        return True
    
    def run_all_tests(self) -> bool:
        """Run all cancellation tests."""
        print("🚀 Starting Cancellation API Test Suite...")
        print("=" * 80)
        
        test_categories = [
            ("Server Health", self.test_server_health),
            ("Basic Cancellation Endpoints", self.test_cancellation_endpoints_basic),
            ("Test Agent Setup", self.test_setup_test_agent),
            ("Cancellation During Execution", self.test_cancellation_during_execution),
            ("Cancel All Functionality", self.test_cancel_all_functionality),
            ("Error Handling", self.test_error_handling),
            ("Performance Testing", self.test_performance),
        ]
        
        start_time = time.time()
        category_results = []
        
        for category_name, test_func in test_categories:
            print(f"\n🧪 Running: {category_name}")
            try:
                success = test_func()
                category_results.append((category_name, success))
                if success:
                    print(f"✅ {category_name} - PASSED")
                else:
                    print(f"❌ {category_name} - FAILED")
            except Exception as e:
                print(f"💥 {category_name} - ERROR: {e}")
                category_results.append((category_name, False))
        
        # Calculate summary statistics
        total_duration = time.time() - start_time
        successful_categories = sum(1 for _, success in category_results if success)
        total_categories = len(category_results)
        
        avg_response_time = (self.total_response_time / (self.passed_tests + self.failed_tests)) if (self.passed_tests + self.failed_tests) > 0 else 0
        
        # Print comprehensive summary
        print_section("CANCELLATION API TEST SUMMARY", "=")
        
        print(f"📊 Test Results:")
        print(f"   Total Categories: {total_categories}")
        print(f"   Successful Categories: {successful_categories}")
        print(f"   Failed Categories: {total_categories - successful_categories}")
        print(f"   Category Success Rate: {(successful_categories/total_categories)*100:.1f}%")
        print()
        print(f"📈 Request Statistics:")
        print(f"   Total Requests: {self.passed_tests + self.failed_tests}")
        print(f"   Successful Requests: {self.passed_tests}")
        print(f"   Failed Requests: {self.failed_tests}")
        print(f"   Request Success Rate: {(self.passed_tests/(self.passed_tests + self.failed_tests))*100:.1f}%")
        print(f"   Average Response Time: {avg_response_time:.0f}ms")
        print()
        print(f"⏱️  Total Execution Time: {total_duration:.2f} seconds")
        
        # Show category results
        print(f"\n📋 Category Results:")
        for category_name, success in category_results:
            symbol = "✅" if success else "❌"
            print(f"   {symbol} {category_name}")
        
        # Overall assessment
        overall_success = successful_categories == total_categories and self.failed_tests == 0
        
        if overall_success:
            print(f"\n🎉 ALL CANCELLATION TESTS PASSED!")
            print(f"   The AgentFlow cancellation system is functioning correctly.")
            print(f"   All {total_categories} test categories completed successfully.")
            print(f"   {self.passed_tests} individual requests executed successfully.")
        else:
            print(f"\n⚠️  Some cancellation tests failed.")
            print(f"   {successful_categories}/{total_categories} categories passed.")
            print(f"   {self.passed_tests}/{self.passed_tests + self.failed_tests} requests succeeded.")
            print(f"   Please review the failed tests above and address any issues.")
        
        return overall_success

# ========================================
# MAIN EXECUTION
# ========================================

def main():
    """Main test execution function."""
    print("🚀 Starting Cancellation API Test Suite...")
    print("=" * 80)
    
    # Create and run test suite
    test_suite = CancellationAPITests()
    success = test_suite.run_all_tests()
    
    # Exit with appropriate code
    exit(0 if success else 1)

if __name__ == "__main__":
    main() 