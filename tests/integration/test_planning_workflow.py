"""
Integration tests for the complete planning workflow.

Tests the full planning system end-to-end using the actual server:
1. Plan creation and UUID extraction
2. Step completion marking
3. Step addition/removal
4. Plan updates and versioning
"""

import json
import requests
import pytest
from typing import Dict, Any


# Test configuration
BASE_URL = "http://localhost:8000"
TEST_AGENT_ID = "314c9222-262c-4110-822f-f81e34b7859f"  # Update if needed


class PlanningIntegrationTest:
    def __init__(self):
        self.base_url = BASE_URL
        self.agent_id = TEST_AGENT_ID
        self.plan_uuid = None
        self.conversation_id = "integration_test_planning"
        self.message_id = "integration_test_msg"
    
    def call_planning_tool(self, query: str) -> Dict[str, Any]:
        """Call the planning tool and return the result."""
        url = f"{self.base_url}/agent/{self.agent_id}/tools/planning/run"
        payload = {
            "arguments": {
                "query": query,
                "conversation_history": None
            },
            "conversation_id": self.conversation_id,
            "message_id": self.message_id,
            "stream": False
        }
        
        response = requests.post(url, json=payload)
        response.raise_for_status()
        
        result = response.json()
        return json.loads(result["events"][0]["content"]["result"])
    
    def call_update_plan_tool(self, plan_uuid: str, operation: str, step_id: str = None, step_content: str = None) -> Dict[str, Any]:
        """Call the update_plan tool and return the result."""
        url = f"{self.base_url}/agent/{self.agent_id}/tools/update_plan/run"
        
        arguments = {
            "plan_uuid": plan_uuid,
            "operation": operation
        }
        if step_id:
            arguments["step_id"] = step_id
        if step_content:
            arguments["step_content"] = step_content
            
        payload = {
            "arguments": arguments,
            "conversation_id": self.conversation_id,
            "message_id": self.message_id,
            "stream": False
        }
        
        response = requests.post(url, json=payload)
        response.raise_for_status()
        
        result = response.json()
        return result["events"][0]["content"]["result"]
    
    def test_step_1_plan_creation(self):
        """Test 1: Create a plan and extract UUID."""
        print("🧪 Test 1: Creating a plan...")
        
        result = self.call_planning_tool("Create a simple plan for making a sandwich")
        
        # Verify plan structure
        assert "plan_steps" in result, "Plan should contain plan_steps"
        assert "plan_uuid" in result, "Plan should contain plan_uuid"
        assert len(result["plan_steps"]) > 0, "Plan should have at least one step"
        
        # Store UUID for later tests
        self.plan_uuid = result["plan_uuid"]
        
        print(f"✅ Plan created with UUID: {self.plan_uuid}")
        print(f"✅ Plan has {len(result['plan_steps'])} steps")
        
        # Verify all steps have simple numeric content
        for i, step in enumerate(result["plan_steps"]):
            expected_start = f"Step {i+1}:"
            assert step.startswith(expected_start), f"Step {i+1} should start with '{expected_start}'"
        
        print("✅ All steps properly formatted")
        return result
    
    def test_step_2_mark_complete(self):
        """Test 2: Mark a step as complete."""
        print("\n🧪 Test 2: Marking step 1 as complete...")
        
        assert self.plan_uuid, "Plan UUID required from previous test"
        
        result = self.call_update_plan_tool(
            plan_uuid=self.plan_uuid,
            operation="complete_step", 
            step_id="1"
        )
        
        # Verify update worked
        assert "plan_uuid" in result, "Update should return plan_uuid"
        assert result["plan_uuid"] == self.plan_uuid, "UUID should match"
        assert "steps" in result, "Update should return updated steps"
        assert len(result["steps"]) > 0, "Plan should still have steps"
        
        # Find step 1 and verify it's completed
        step_1 = next((s for s in result["steps"] if s["id"] == "1"), None)
        assert step_1 is not None, "Step 1 should exist"
        
        # Handle enum-style status object
        status_value = step_1["status"]
        if isinstance(status_value, dict):
            status_str = status_value.get("_value_", status_value.get("value", ""))
        else:
            status_str = str(status_value)
        
        assert status_str.lower() == "completed", f"Step 1 should be completed, got: {status_str}"
        
        print("✅ Step 1 marked as completed successfully")
        return result
    
    def test_step_3_add_step(self):
        """Test 3: Add a new step to the plan."""
        print("\n🧪 Test 3: Adding a new step...")
        
        result = self.call_update_plan_tool(
            plan_uuid=self.plan_uuid,
            operation="add_step",
            step_content="Clean up the kitchen after cooking"
        )
        
        # Verify step was added
        original_count = len([s for s in self.previous_result["steps"]])
        new_count = len(result["steps"])
        assert new_count == original_count + 1, f"Should have {original_count + 1} steps, got {new_count}"
        
        # Verify new step exists with correct ID
        new_step_id = str(original_count + 1)
        new_step = next((s for s in result["steps"] if s["id"] == new_step_id), None)
        assert new_step is not None, f"New step with ID {new_step_id} should exist"
        assert "Clean up the kitchen" in new_step["content"], "New step should contain expected content"
        
        print(f"✅ New step added with ID: {new_step_id}")
        return result
    
    def test_step_4_remove_step(self):
        """Test 4: Remove a step from the plan."""
        print("\n🧪 Test 4: Removing a step...")
        
        # Get current step count
        current_steps = self.previous_result["steps"]
        original_count = len(current_steps)
        
        # Remove step 2
        result = self.call_update_plan_tool(
            plan_uuid=self.plan_uuid,
            operation="remove_step",
            step_id="2"
        )
        
        # Verify step was removed
        new_count = len(result["steps"])
        assert new_count == original_count - 1, f"Should have {original_count - 1} steps, got {new_count}"
        
        # Verify step 2 no longer exists
        step_2 = next((s for s in result["steps"] if s["id"] == "2"), None)
        assert step_2 is None, "Step 2 should be removed"
        
        print("✅ Step 2 removed successfully")
        return result
    
    def test_step_5_update_step(self):
        """Test 5: Update an existing step's content."""
        print("\n🧪 Test 5: Updating step content...")
        
        new_content = "Gather ALL ingredients including special seasonings"
        
        result = self.call_update_plan_tool(
            plan_uuid=self.plan_uuid,
            operation="update_step",
            step_id="1",
            step_content=new_content
        )
        
        # Verify step content was updated
        step_1 = next((s for s in result["steps"] if s["id"] == "1"), None)
        assert step_1 is not None, "Step 1 should exist"
        assert new_content in step_1["content"], "Step 1 should have updated content"
        
        print("✅ Step 1 content updated successfully")
        return result
    
    def run_full_workflow_test(self):
        """Run the complete planning workflow test."""
        print("🚀 Starting Planning Workflow Integration Test")
        print("=" * 60)
        
        try:
            # Test 1: Create plan
            result_1 = self.test_step_1_plan_creation()
            
            # Test 2: Mark step complete
            result_2 = self.test_step_2_mark_complete()
            self.previous_result = result_2
            
            # Test 3: Add new step
            result_3 = self.test_step_3_add_step()
            self.previous_result = result_3
            
            # Test 4: Remove step
            result_4 = self.test_step_4_remove_step()
            self.previous_result = result_4
            
            # Test 5: Update step content
            result_5 = self.test_step_5_update_step()
            
            print("\n" + "=" * 60)
            print("🎉 ALL PLANNING WORKFLOW TESTS PASSED!")
            print(f"📋 Final plan UUID: {self.plan_uuid}")
            print(f"📊 Final step count: {len(result_5['steps'])}")
            
            return True
            
        except Exception as e:
            print(f"\n❌ TEST FAILED: {e}")
            print("=" * 60)
            raise


def main():
    """Run the planning workflow integration test."""
    tester = PlanningIntegrationTest()
    tester.run_full_workflow_test()


if __name__ == "__main__":
    main()
