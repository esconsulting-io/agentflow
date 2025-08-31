#!/usr/bin/env python3
"""
Test Enhanced Approval System

This script tests the new enhanced approval system to ensure it works correctly.
Includes tests for bypass logic, approval workflow, and API endpoints.
"""

import asyncio
import sys
import os
from datetime import datetime

# Add the agentflow directory to Python path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from framework.decorators.tool import tool
from framework.services.approval_manager import get_approval_manager
from framework.services.bypass_manager import get_bypass_manager, enable_notebook_bypass
from framework.models.approval_models import ApprovalStatus, RiskLevel
from framework.models.executable import ExecutionContext
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Test tools with different approval requirements
@tool(require_approval=True)
async def test_send_email(to: str, subject: str, body: str) -> str:
    """Send an email (requires approval)."""
    return f"Email sent to {to} with subject '{subject}'"

@tool(require_approval=True)
async def test_delete_database(table_name: str) -> str:
    """Delete a database table (high risk, requires approval)."""
    return f"Database table '{table_name}' deleted"

@tool()  # No approval required
async def test_calculate(a: float, b: float) -> float:
    """Simple calculation (no approval needed)."""
    return a + b

class TestApprovalSystem:
    """Test suite for the enhanced approval system."""
    
    def __init__(self):
        self.approval_manager = get_approval_manager()
        self.bypass_manager = get_bypass_manager()
        self.test_results = []
    
    async def run_all_tests(self):
        """Run all approval system tests."""
        print("🧪 Testing Enhanced Approval System")
        print("=" * 50)
        
        await self.test_bypass_detection()
        await self.test_approval_request_creation()
        await self.test_risk_assessment()
        await self.test_tool_integration()
        await self.test_environment_detection()
        
        print("\n" + "=" * 50)
        print("📊 Test Results Summary")
        print("=" * 50)
        
        passed = sum(1 for result in self.test_results if result["passed"])
        failed = len(self.test_results) - passed
        
        for result in self.test_results:
            status = "✅ PASS" if result["passed"] else "❌ FAIL"
            print(f"{status} {result['name']}")
            if not result["passed"] and result.get("error"):
                print(f"     Error: {result['error']}")
        
        print(f"\nTotal: {len(self.test_results)} tests")
        print(f"Passed: {passed}")
        print(f"Failed: {failed}")
        
        if failed == 0:
            print("\n🎉 All tests passed! Enhanced approval system is working correctly.")
        else:
            print(f"\n⚠️ {failed} test(s) failed. Please check the implementation.")
    
    def add_test_result(self, name: str, passed: bool, error: str = None):
        """Add a test result."""
        self.test_results.append({
            "name": name,
            "passed": passed,
            "error": error
        })
        status = "✅" if passed else "❌"
        print(f"{status} {name}")
        if error:
            print(f"     {error}")
    
    async def test_bypass_detection(self):
        """Test bypass logic and environment detection."""
        print("\n🔍 Testing Bypass Detection")
        print("-" * 30)
        
        try:
            # Test environment detection
            context = self.bypass_manager.get_bypass_context()
            self.add_test_result(
                "Environment detection",
                context is not None and hasattr(context, 'environment'),
                None if context else "Failed to get bypass context"
            )
            
            # Test bypass rules
            from framework.models.approval_models import ApprovalRequest
            test_request = ApprovalRequest(
                tool_id="test_tool",
                tool_name="test_function",
                arguments={"param": "value"},
                risk_level=RiskLevel.LOW
            )
            
            should_bypass, reason = self.bypass_manager.should_bypass_approval(test_request)
            self.add_test_result(
                "Bypass rule evaluation",
                isinstance(should_bypass, bool),
                None if isinstance(should_bypass, bool) else f"Expected bool, got {type(should_bypass)}"
            )
            
        except Exception as e:
            self.add_test_result("Bypass detection", False, str(e))
    
    async def test_approval_request_creation(self):
        """Test approval request creation and validation."""
        print("\n📝 Testing Approval Request Creation")
        print("-" * 35)
        
        try:
            from framework.models.approval_models import ApprovalRequest
            
            # Test basic request creation
            request = ApprovalRequest(
                tool_id="test_id",
                tool_name="test_tool",
                arguments={"arg1": "value1"},
                risk_level=RiskLevel.MEDIUM
            )
            
            self.add_test_result(
                "Basic request creation",
                request.id is not None and request.tool_name == "test_tool"
            )
            
            # Test request expiration logic
            self.add_test_result(
                "Expiration calculation",
                request.expires_at is not None and not request.is_expired()
            )
            
            # Test time remaining calculation
            time_remaining = request.time_remaining()
            self.add_test_result(
                "Time remaining calculation",
                isinstance(time_remaining, int) and time_remaining > 0
            )
            
        except Exception as e:
            self.add_test_result("Approval request creation", False, str(e))
    
    async def test_risk_assessment(self):
        """Test risk level assessment."""
        print("\n⚠️  Testing Risk Assessment")
        print("-" * 25)
        
        try:
            # Test risk assessment with different argument types
            email_tool = test_send_email.get()
            delete_tool = test_delete_database.get()
            calc_tool = test_calculate.get()
            
            # Email should be medium risk
            email_risk = email_tool._assess_risk_level({"to": "user@example.com"})
            self.add_test_result(
                "Email tool risk assessment",
                email_risk in [RiskLevel.LOW, RiskLevel.MEDIUM]
            )
            
            # Delete should be high risk
            delete_risk = delete_tool._assess_risk_level({"table_name": "production_users"})
            self.add_test_result(
                "Delete tool risk assessment", 
                delete_risk == RiskLevel.HIGH
            )
            
            # Calculator should be low risk
            calc_risk = calc_tool._assess_risk_level({"a": 1, "b": 2})
            self.add_test_result(
                "Calculator tool risk assessment",
                calc_risk == RiskLevel.LOW
            )
            
        except Exception as e:
            self.add_test_result("Risk assessment", False, str(e))
    
    async def test_tool_integration(self):
        """Test tool integration with approval system."""
        print("\n🔧 Testing Tool Integration")
        print("-" * 25)
        
        try:
            # Test that approval-required tools have the right config
            email_tool = test_send_email.get()
            calc_tool = test_calculate.get()
            
            self.add_test_result(
                "Email tool requires approval",
                email_tool.requires_approval()
            )
            
            self.add_test_result(
                "Calculator tool doesn't require approval",
                not calc_tool.requires_approval()
            )
            
            # Test approval config attributes
            if email_tool.approval_config:
                self.add_test_result(
                    "Approval config has timeout",
                    hasattr(email_tool.approval_config, 'timeout_seconds') and
                    email_tool.approval_config.timeout_seconds > 0
                )
            else:
                self.add_test_result("Approval config creation", False, "No approval config found")
            
        except Exception as e:
            self.add_test_result("Tool integration", False, str(e))
    
    async def test_environment_detection(self):
        """Test environment detection capabilities."""
        print("\n🌍 Testing Environment Detection")
        print("-" * 30)
        
        try:
            # Test environment info gathering
            env_info = self.bypass_manager.get_environment_info()
            
            self.add_test_result(
                "Environment info collection",
                isinstance(env_info, dict) and 'environment' in env_info
            )
            
            # Test context caching
            context1 = self.bypass_manager.get_bypass_context()
            context2 = self.bypass_manager.get_bypass_context()
            
            self.add_test_result(
                "Context caching",
                context1 is context2  # Should be the same cached instance
            )
            
            # Test context cache clearing
            self.bypass_manager.clear_context_cache()
            context3 = self.bypass_manager.get_bypass_context()
            
            self.add_test_result(
                "Context cache clearing",
                context3 is not context1  # Should be a new instance
            )
            
        except Exception as e:
            self.add_test_result("Environment detection", False, str(e))


async def run_approval_workflow_demo():
    """Demonstrate the approval workflow in action."""
    print("\n" + "=" * 50)
    print("🔄 Approval Workflow Demonstration")
    print("=" * 50)
    
    try:
        # Enable notebook bypass for demo
        enable_notebook_bypass("Test demonstration")
        
        print("1. Creating test approval request...")
        from framework.models.approval_models import ApprovalRequest
        
        request = ApprovalRequest(
            tool_id="demo_tool",
            tool_name="send_notification",
            arguments={"message": "Hello World", "recipient": "admin"},
            description="Send a notification to admin",
            risk_level=RiskLevel.MEDIUM
        )
        
        print(f"   Request ID: {request.id}")
        print(f"   Risk Level: {request.risk_level.value}")
        print(f"   Expires At: {request.expires_at}")
        
        print("\n2. Testing bypass logic...")
        bypass_manager = get_bypass_manager()
        should_bypass, reason = bypass_manager.should_bypass_approval(request)
        
        print(f"   Should Bypass: {should_bypass}")
        print(f"   Reason: {reason}")
        
        print("\n3. Testing approval manager...")
        approval_manager = get_approval_manager()
        
        # This should be bypassed due to test environment
        try:
            response = await approval_manager.request_approval(request)
            print(f"   Response Status: {response.status.value}")
            print(f"   Approver: {response.approver}")
            print(f"   Reason: {response.reason}")
        except Exception as e:
            print(f"   Error: {e}")
        
        print("\n4. Checking statistics...")
        stats = await approval_manager.get_approval_statistics("demo_tool")
        if stats:
            print(f"   Total Requests: {stats.total_requests}")
            print(f"   Success Rate: {stats.success_rate:.2%}")
        else:
            print("   No statistics available yet")
        
        print("\n✅ Approval workflow demonstration completed!")
        
    except Exception as e:
        print(f"❌ Demonstration failed: {e}")


async def main():
    """Main test function."""
    print("🚀 Enhanced Approval System Test Suite")
    print("=" * 50)
    
    # Run comprehensive tests
    test_suite = TestApprovalSystem()
    await test_suite.run_all_tests()
    
    # Run workflow demonstration
    await run_approval_workflow_demo()
    
    print("\n" + "=" * 50)
    print("🏁 Test Suite Complete")
    print("=" * 50)


if __name__ == "__main__":
    asyncio.run(main())

