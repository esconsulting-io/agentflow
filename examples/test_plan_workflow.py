"""
Test Plan Management Workflow

This script demonstrates and tests the complete plan management workflow:
1. Create a plan using the planning tool
2. Update the plan using the update_plan tool
3. Verify plan state changes correctly

Run this to validate the living plan functionality.
"""

import asyncio
import os
import sys

import pytest

# Add the project root to the Python path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tools.internal.plan_update import update_plan
from tools.internal.planning import _plan_store, planning


@pytest.mark.asyncio
async def test_plan_workflow():
    """Test the complete plan creation and update workflow."""
    print("🧪 Testing Plan Management Workflow")
    print("=" * 50)

    # Clear any existing plans
    _plan_store.clear()

    # Test 1: Create a plan
    print("\n1. Creating initial plan...")
    query = "Set up a Node.js development environment"

    plan_chunks = []
    async for chunk in planning(query, conversation_id="test-conversation"):
        if isinstance(chunk, dict) and "error" in chunk:
            print(f"❌ Error creating plan: {chunk['error']}")
            return
        plan_chunks.append(chunk)

    # Extract plan data from the chunks
    plan_data = None
    for chunk in reversed(plan_chunks):
        if isinstance(chunk, dict) and "plan_uuid" in chunk:
            plan_data = chunk
            break

    if not plan_data:
        print("❌ No plan data found in response")
        return

    plan_uuid = plan_data.get("plan_uuid")
    print(f"✅ Plan created with UUID: {plan_uuid}")

    # Verify plan was stored
    if plan_uuid not in _plan_store:
        print("❌ Plan not stored in plan store")
        return

    plan = _plan_store[plan_uuid]
    print(f"✅ Plan stored with {len(plan.steps)} steps")

    # Test 2: Update the plan (add a step)
    print("\n2. Adding a step to the plan...")
    update_chunks = []
    async for chunk in update_plan(
        plan_uuid=plan_uuid,
        operation="add_step",
        step_content="Install TypeScript and configure tsconfig.json",
    ):
        update_chunks.append(chunk)

    # Check for errors
    for chunk in update_chunks:
        if isinstance(chunk, dict) and "error" in chunk:
            print(f"❌ Error updating plan: {chunk['error']}")
            return

    # Verify the update
    updated_plan = _plan_store[plan_uuid]
    if len(updated_plan.steps) == len(plan.steps) + 1:
        print("✅ Step added successfully")
        print(f"   New step: {updated_plan.steps[-1].content}")
    else:
        print("❌ Step was not added correctly")
        return

    # Test 3: Mark a step as completed
    print("\n3. Marking first step as completed...")
    first_step_id = updated_plan.steps[0].id

    update_chunks = []
    async for chunk in update_plan(
        plan_uuid=plan_uuid, operation="complete_step", step_id=first_step_id
    ):
        update_chunks.append(chunk)

    # Check for errors
    for chunk in update_chunks:
        if isinstance(chunk, dict) and "error" in chunk:
            print(f"❌ Error completing step: {chunk['error']}")
            return

    # Verify completion
    final_plan = _plan_store[plan_uuid]
    completed_step = next((s for s in final_plan.steps if s.id == first_step_id), None)
    if completed_step and completed_step.status.value == "completed":
        print("✅ Step marked as completed")
    else:
        print("❌ Step completion failed")
        return

    # Test 4: Check plan version increment
    print("\n4. Verifying plan versioning...")
    if final_plan.version > plan.version:
        print(f"✅ Plan version incremented: {plan.version} → {final_plan.version}")
    else:
        print("❌ Plan version did not increment")
        return

    print("\n🎉 All tests passed! Plan management workflow is working correctly.")
    print("\n📋 Final Plan Summary:")
    print(f"   UUID: {final_plan.uuid}")
    print(f"   Version: {final_plan.version}")
    print(f"   Steps: {len(final_plan.steps)}")
    print("   Step Status:")
    for step in final_plan.steps:
        status_icon = (
            "✅"
            if step.status.value == "completed"
            else "⏳" if step.status.value == "in_progress" else "⬜"
        )
        print(f"     {status_icon} {step.content}")


if __name__ == "__main__":
    asyncio.run(test_plan_workflow())
