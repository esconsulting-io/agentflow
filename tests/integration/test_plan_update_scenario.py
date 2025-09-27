"""
Test the specific plan update scenario to identify why agents don't call update_plan.
"""

import json

import requests

# Mark all tests in this module
pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.streaming]

BASE_URL = "http://localhost:8000"
TEST_AGENT_ID = "314c9222-262c-4110-822f-f81e34b7859f"


def test_plan_update_scenario():
    """Test the plan update workflow to see why update_plan isn't called."""
    print("🔍 Testing Plan Update Scenario")
    print("=" * 60)

    # First, create a plan to get a UUID
    print("📋 Step 1: Creating a plan...")

    url = f"{BASE_URL}/agent/{TEST_AGENT_ID}/chat"
    payload = {
        "message": "Create a detailed, structured plan using the planning tool for organizing my entire home office including workspace setup, filing system, technology organization, and maintenance schedule",
        "conversation_id": "update_test_conv",
        "message_id": "update_test_msg_1",
        "stream": False,
        "verbose": True,
    }

    response = requests.post(url, json=payload)
    response.raise_for_status()
    result = response.json()

    # Debug: show all events
    print("🔍 Debugging all events:")
    for i, event in enumerate(result.get("events", [])):
        print(
            f"  Event {i+1}: type={event.get('type')}, display_name={event.get('metadata', {}).get('display_name')}"
        )
        if event.get("type") == "end":
            content = event.get("content", {})
            if "result" in content:
                print(f"    - Has result field of type: {type(content['result'])}")
                if isinstance(content["result"], str) and content["result"].startswith(
                    "{"
                ):
                    print(
                        f"    - Result starts with JSON: {content['result'][:100]}..."
                    )

    # Extract plan UUID from planning tool result
    plan_uuid = None
    for event in result.get("events", []):
        if (
            event.get("metadata", {}).get("display_name") == "planning"
            and event.get("type") == "end"
        ):
            result_content = event.get("content", {}).get("result")
            print(f"🔍 Planning tool result type: {type(result_content)}")

            if isinstance(result_content, str):
                try:
                    parsed = json.loads(result_content)
                    plan_uuid = parsed.get("plan_uuid")
                    print(f"✅ Extracted plan UUID: {plan_uuid}")
                    print(f"✅ Plan has {len(parsed.get('plan_steps', []))} steps")
                    break
                except Exception as e:
                    print(f"❌ JSON parsing failed: {e}")
                    print(f"Raw result: {str(result_content)[:200]}...")
            elif isinstance(result_content, dict):
                plan_uuid = result_content.get("plan_uuid")
                if plan_uuid:
                    print(f"✅ Extracted plan UUID from dict: {plan_uuid}")
                    break

    if not plan_uuid:
        print("❌ Failed to extract plan UUID from first request")
        print("🔍 Checking what agent actually responded...")
        for event in result.get("events", []):
            if (
                event.get("metadata", {}).get("display_name") == "MainAgent"
                and event.get("type") == "end"
            ):
                agent_response = event.get("content", {}).get("result", "")
                print(f"🤖 Agent response: {agent_response[:300]}...")
                break
        return False

    # Now test updating the plan
    print(f"\n🔄 Step 2: Asking agent to update plan {plan_uuid}...")

    payload2 = {
        "message": f"Mark step 1 as complete in plan {plan_uuid}",
        "conversation_id": "update_test_conv",  # Same conversation
        "message_id": "update_test_msg_2",
        "conversation_history": [  # Include previous context
            {"role": "user", "content": "Create a plan for making coffee"},
            {"role": "assistant", "content": f"Created plan with UUID {plan_uuid}"},
        ],
        "stream": False,
        "verbose": True,
    }

    response2 = requests.post(url, json=payload2)
    response2.raise_for_status()
    result2 = response2.json()

    print(f"📊 Update response has {len(result2.get('events', []))} events")

    # Look for update_plan tool calls
    update_plan_calls = []
    for event in result2.get("events", []):
        if event.get("metadata", {}).get("display_name") == "update_plan":
            update_plan_calls.append(event)
            print(f"✅ Found update_plan tool call: {event.get('call_id')}")

    if not update_plan_calls:
        print("❌ No update_plan tool calls found!")
        print("Agent response events:")
        for i, event in enumerate(result2.get("events", [])):
            print(
                f"  Event {i+1}: {event.get('type')} - {event.get('metadata', {}).get('display_name', 'N/A')}"
            )

        # Check agent's actual response
        for event in result2.get("events", []):
            if (
                event.get("metadata", {}).get("display_name") == "MainAgent"
                and event.get("type") == "end"
            ):
                agent_response = event.get("content", {}).get("result", "")
                print(f"\n🤖 Agent's actual response: {agent_response[:300]}...")
                break

    return len(update_plan_calls) > 0


if __name__ == "__main__":
    success = test_plan_update_scenario()
    print(
        f"\n{'🎉 SUCCESS' if success else '❌ FAILED'}: Plan update workflow {'working' if success else 'broken'}"
    )
