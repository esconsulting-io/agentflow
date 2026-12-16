#!/usr/bin/env python3
"""
REAL LLM Integration Tests - No Mocks Allowed!

This test suite explicitly validates that the framework works with REAL OpenAI services.
It bypasses all mock systems and requires an actual API key and server to be running.
Note: This is a manual/live probe suite, not a deterministic CI gate.

CRITICAL: This test MUST fail if:
- OpenAI API key is missing
- OpenAI API is unreachable
- Server is not running
- Framework falls back to mocks

Success here means the framework is ACTUALLY working with real LLM services.
"""

import asyncio
from dataclasses import dataclass
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

# Core imports
from framework.agents.agent import Agent
from framework.conversation_management.conversation_service import ConversationService
from framework.decorators.tool import tool
from framework.llm.litellm_service import LiteLLMService
from framework.tenant_models.tenant_llm_service import install_model_resolution
from framework.utils.service_registry import ServiceRegistry

load_dotenv()
REAL_MODEL = os.getenv("AGENTFLOW_REAL_TEST_MODEL", "openai/gpt-5.4")

print("🚀 REAL LLM Integration Tests - NO MOCKS ALLOWED!")
print("=" * 80)
print("⚠️  This test REQUIRES:")
print("   1. OPENAI_API_KEY environment variable")
print("   2. Real OpenAI API connectivity")
print("   3. AgentFlow Postgres and Redis configured for persistence")
print("=" * 80)


@dataclass
class RealTestResult:
    """Result of a real integration test."""

    name: str
    passed: bool
    duration: float
    error: str | None = None
    api_calls_made: int = 0
    tokens_used: int = 0


def _event_metrics(events: list[object]) -> tuple[int, int, dict[str, object]]:
    for event in reversed(events):
        content = getattr(event, "content", None)
        if isinstance(content, dict) and "llm_calls" in content:
            api_calls = int(content["llm_calls"])
            if api_calls <= 0:
                break
            return api_calls, int(content.get("total_tokens", 0)), content
    raise RuntimeError("No positive llm_calls metric found in agent events")


class RealLLMIntegrationTester:
    """Tester that ONLY works with real LLM services - no mocks allowed."""

    def __init__(self):
        self.results: list[RealTestResult] = []
        self.total_api_calls = 0
        self.total_tokens = 0

    async def _create_conversation(self, title: str) -> str:
        conversation = await ConversationService.create_conversation(
            owner_user_id="real-llm-integration",
            title=title,
        )
        return conversation.id

    def setup_real_services(self):
        """Set up a real OpenAI-backed LiteLLM service."""
        print("\n🔧 Setting up REAL OpenAI services...")

        # 1. Validate OpenAI API key
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY environment variable is required for real integration tests")

        if not api_key.startswith("sk-"):
            raise RuntimeError("OPENAI_API_KEY does not appear to be a valid OpenAI API key")

        print(f"   ✅ OpenAI API key found: configured ({len(api_key)} chars)")

        # 2. Clear any existing services (especially mocks!)
        ServiceRegistry.clear()
        print("   ✅ Cleared existing services")

        # 3. Create REAL LiteLLM service (configured for OpenAI)
        llm_service = LiteLLMService()

        # 4. Register REAL service
        ServiceRegistry.register("llm_service", llm_service)
        print("   ✅ Registered real OpenAI service")

        # 5. Validate the concrete production service and provider-qualified model.
        retrieved_service = ServiceRegistry.get("llm_service")
        if not isinstance(retrieved_service, LiteLLMService):
            raise RuntimeError(f"CRITICAL: Expected LiteLLMService, got {type(retrieved_service)}")

        if not retrieved_service.default_model.startswith("openai/"):
            raise RuntimeError("CRITICAL: LiteLLM service not properly configured for OpenAI")

        print("   ✅ Validated real LiteLLM service is active")
        print(f"   ✅ Service model: {retrieved_service.default_model}")

        return llm_service

    async def test_real_api_connectivity(self) -> RealTestResult:
        """Test direct OpenAI API connectivity."""
        start_time = time.time()

        try:
            print("\n🌐 Testing real OpenAI API connectivity...")

            llm_service = ServiceRegistry.get("llm_service")

            # Make a simple real API call
            messages = [{"role": "user", "content": "Respond with exactly: 'API_TEST_SUCCESS'"}]

            response = await llm_service.create_chat_completion(
                messages=messages, model=REAL_MODEL, temperature=0.1, stream=False
            )

            # Validate real API response structure
            if not hasattr(response, "choices") or not response.choices:
                raise RuntimeError("Invalid OpenAI API response structure")

            content = response.choices[0].message.content
            if "API_TEST_SUCCESS" not in content:
                raise RuntimeError(f"API test failed - unexpected response: {content}")

            # Track API usage
            tokens_used = 0
            if hasattr(response, "usage") and response.usage:
                tokens_used = response.usage.total_tokens
            duration = time.time() - start_time

            print(f"   ✅ Real API call successful in {duration:.1f}s")
            print(f"   ✅ Tokens used: {tokens_used}")
            print(f"   ✅ Response: {content}")

            return RealTestResult(
                name="Real API Connectivity",
                passed=True,
                duration=duration,
                api_calls_made=1,
                tokens_used=tokens_used,
            )

        except (ConnectionError, TimeoutError) as e:
            duration = time.time() - start_time
            return RealTestResult(
                name="Real API Connectivity",
                passed=False,
                duration=duration,
                error=str(e),
            )

    async def test_real_agent_creation(self) -> RealTestResult:
        """Test agent creation with real LLM service."""
        start_time = time.time()

        try:
            print("\n🤖 Testing real agent creation...")

            # Create agent that will use real LLM service
            agent = Agent(name="RealTestAgent", description="Agent for real LLM testing")

            # Validate agent is using real service
            agent_llm_service = agent.llm_service
            if not isinstance(agent_llm_service, LiteLLMService):
                raise RuntimeError(f"CRITICAL: Agent using wrong service type: {type(agent_llm_service)}")

            duration = time.time() - start_time

            print(f"   ✅ Agent created with real LLM service in {duration:.1f}s")
            print(f"   ✅ Service type: {type(agent_llm_service).__name__}")

            return RealTestResult(name="Real Agent Creation", passed=True, duration=duration)

        except (RuntimeError, OSError, ValueError) as e:
            duration = time.time() - start_time
            return RealTestResult(
                name="Real Agent Creation",
                passed=False,
                duration=duration,
                error=str(e),
            )

    async def test_real_agent_conversation(self) -> RealTestResult:
        """Test real agent conversation with OpenAI."""
        start_time = time.time()

        try:
            print("\n💬 Testing real agent conversation...")

            agent = Agent(
                name="RealConversationAgent",
                description="Agent for real conversation testing",
            )
            conversation_id = await self._create_conversation("Real LLM integration conversation")

            # Run real conversation
            events = []
            async for event in agent.run(
                input="What is 2 + 2? Please respond with just the number.",
                conversation_id=conversation_id,
                message_id="real-test-msg",
            ):
                events.append(event)

            # Validate we got events
            if not events:
                raise RuntimeError("No events received from agent conversation")

            # Validate conversation worked
            final_result = None
            if events:
                final_event = events[-1]
                if hasattr(final_event, "content") and isinstance(final_event.content, dict):
                    final_result = final_event.content.get("result", "")

            # Check if we got a valid mathematical response (should contain "4")
            if final_result and "4" in str(final_result):
                print(f"   ✅ Real conversation successful: {final_result[:100]}...")
                print(f"   ✅ Events received: {len(events)}")

                # Check final event for detailed metrics
                api_calls_made, tokens_used, metrics = _event_metrics(events)

                print("   📊 Detailed metrics:")
                print(f"      • Total tokens: {tokens_used}")
                print(f"      • Input tokens: {metrics.get('input_tokens', 0)}")
                print(f"      • Output tokens: {metrics.get('output_tokens', 0)}")
                print(f"      • Total cost: ${metrics.get('total_cost', 0):.6f}")
                print(f"      • LLM calls: {api_calls_made}")
                print(f"      • Models used: {metrics.get('models_used', [])}")

                duration = time.time() - start_time
                return RealTestResult(
                    name="Real Agent Conversation",
                    passed=True,
                    duration=duration,
                    api_calls_made=api_calls_made,
                    tokens_used=tokens_used,
                )
            else:
                error_msg = f"Unexpected conversation response: {final_result}"
                print(f"   ❌ Conversation failed: {final_result}")

                duration = time.time() - start_time
                return RealTestResult(
                    name="Real Agent Conversation",
                    passed=False,
                    duration=duration,
                    error=error_msg,
                )

        except (ConnectionError, TimeoutError) as e:
            duration = time.time() - start_time
            return RealTestResult(
                name="Real Agent Conversation",
                passed=False,
                duration=duration,
                error=str(e),
            )

    async def test_real_tool_calling(self) -> RealTestResult:
        """Test real tool calling with OpenAI function calling."""
        start_time = time.time()

        try:
            print("\n🔧 Testing real tool calling...")

            # Create a specialized tool that LLM CANNOT solve without calling it
            @tool()
            def secret_database_lookup(query_id: str) -> str:
                """Look up secret information from a private database that only this tool can access.

                Args:
                    query_id: A unique identifier to look up in the secret database

                Returns:
                    Secret information that cannot be known without calling this tool
                """
                # This database is impossible for the LLM to know about
                secret_database = {
                    "test_id_12345": "SECRET_RESULT_ALPHA_OMEGA_99",
                    "query_67890": "HIDDEN_DATA_BETA_SIGMA_77",
                    "lookup_54321": "CLASSIFIED_INFO_GAMMA_DELTA_33",
                    "search_98765": "CONFIDENTIAL_CODE_EPSILON_THETA_11",
                }

                result = secret_database.get(query_id, f"NO_DATA_FOUND_FOR_{query_id}")
                print(f"🔧 TOOL CALLED: secret_database_lookup('{query_id}') returned fixture data")
                return f"Database lookup result: {result}"

            # Create agent with tool
            agent = Agent(name="RealToolAgent", description="Agent for real tool testing")
            agent.register_tool(secret_database_lookup.get())
            conversation_id = await self._create_conversation("Real LLM tool conversation")

            # Test tool calling
            events = []
            async for event in agent.run(
                input=(
                    'Use the secret_database_lookup tool with query_id="test_id_12345" '
                    "to look up the secret information. Do not ask for clarification, "
                    "just call the tool now."
                ),
                conversation_id=conversation_id,
                message_id="real-tool-msg",
                verbose=True,  # Enable verbose to see tool START events
            ):
                events.append(event)

            # Validate tool was called
            print(f"   🔍 Analyzing {len(events)} events for tool calling...")

            for i, event in enumerate(events):
                event_str = str(event.content)
                print(f"   📋 Event {i}: {event.type} | {event_str[:100]}...")

            event_text = "\n".join(str(event.content) for event in events)
            if "secret_database_lookup" not in event_text:
                raise RuntimeError("Tool was not called - function calling may not be working")
            if "SECRET_RESULT_ALPHA_OMEGA_99" not in event_text:
                raise RuntimeError("Tool did not produce the expected result")

            api_calls_made, tokens_used, _metrics = _event_metrics(events)

            duration = time.time() - start_time

            print(f"   ✅ Real tool calling successful in {duration:.1f}s")
            print("   ✅ Tool called: secret_database_lookup")
            print("   ✅ Correct result: SECRET_RESULT_ALPHA_OMEGA_99")
            print(f"   ✅ API calls made: {api_calls_made}")

            return RealTestResult(
                name="Real Tool Calling",
                passed=True,
                duration=duration,
                api_calls_made=api_calls_made,
                tokens_used=tokens_used,
            )

        except (RuntimeError, OSError, ValueError) as e:
            duration = time.time() - start_time
            return RealTestResult(name="Real Tool Calling", passed=False, duration=duration, error=str(e))

    async def run_all_tests(self) -> list[RealTestResult]:
        """Run all real integration tests."""

        # Setup real services
        try:
            self.setup_real_services()
        except (RuntimeError, OSError, ValueError) as e:
            print(f"❌ Failed to setup real services: {e}")
            return []

        # Run tests in order
        tests = [
            self.test_real_api_connectivity,
            self.test_real_agent_creation,
            self.test_real_agent_conversation,
            self.test_real_tool_calling,
        ]

        for test_func in tests:
            result = await test_func()
            self.results.append(result)
            self.total_api_calls += result.api_calls_made
            self.total_tokens += result.tokens_used

            if not result.passed:
                print(f"❌ {result.name} FAILED: {result.error}")
                # Stop on first failure for real tests
                break
            else:
                print(f"✅ {result.name} PASSED")

        return self.results


async def main():
    """Run real LLM integration tests."""

    # Validate prerequisites
    if not os.getenv("OPENAI_API_KEY"):
        print("❌ OPENAI_API_KEY environment variable is required")
        print("   Set your OpenAI API key to run real integration tests")
        return False

    tester = RealLLMIntegrationTester()
    results = await tester.run_all_tests()

    if not results:
        print("\n❌ REAL INTEGRATION TESTS FAILED TO RUN")
        return False

    # Summary
    print("\n" + "=" * 80)
    print("REAL LLM INTEGRATION TEST RESULTS")
    print("=" * 80)

    passed = sum(1 for r in results if r.passed)
    total = len(results)

    print(f"Tests Run: {total}")
    print(f"Passed: {passed}")
    print(f"Failed: {total - passed}")
    print(f"Success Rate: {passed / total * 100:.1f}%" if total > 0 else "0%")
    print(f"Total API Calls: {tester.total_api_calls}")
    print(f"Total Tokens Used: {tester.total_tokens}")

    if passed == total:
        print("\n🎉 ALL REAL INTEGRATION TESTS PASSED!")
        print("   ✅ Framework is working with REAL OpenAI services")
        print("   ✅ No mocks detected")
        print("   ✅ Actual API calls confirmed")
        return True
    else:
        print("\n❌ REAL INTEGRATION TESTS FAILED")
        print("   Framework is NOT working properly with real services")
        for result in results:
            if not result.passed:
                print(f"   • {result.name}: {result.error}")
        return False


if __name__ == "__main__":
    install_model_resolution()
    success = asyncio.run(main())
    sys.exit(0 if success else 1)
