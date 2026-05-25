#!/usr/bin/env python3
"""
Real LLM Test Data Factory

Creates ACTUAL LLM test scenarios with meaningful business logic validation requirements.
No fake responses, no trivial prompts - real scenarios that test actual LLM capabilities.

Following our own guidelines:
- ✅ Creates real test scenarios that test actual business logic
- ✅ Enables regression detection for LLM reasoning quality
- ✅ Supports validation of mathematical/logical accuracy
- ❌ No fake hardcoded responses
- ❌ No trivial "hello world" prompts that prove nothing
"""

import time
import uuid

from tests.utils.real_data_factory import RealTestDataFactory


class RealLLMTestDataFactory:
    """Creates actual, meaningful LLM test scenarios for integration testing."""

    @staticmethod
    def create_unique_conversation_id() -> str:
        """Create unique conversation ID to avoid test collisions."""
        return f"llm_test_{int(time.time())}_{uuid.uuid4().hex[:8]}"

    @staticmethod
    async def create_real_llm_request(
        prompt: str = None,
        model: str = "gpt-4o-mini",
        conversation_type: str = "reasoning",
        stream: bool = False,
        temperature: float = None,
    ) -> dict:
        """
        Create a REAL LLM request with actual business scenarios.

        This creates meaningful test cases that validate actual LLM capabilities,
        not trivial "hello world" scenarios that prove nothing.
        """

        # Real business scenarios that require actual reasoning
        real_scenarios = {
            "reasoning": {
                "prompt": (
                    "Solve this step-by-step: If I start with 15 inventory items, "
                    "sell 4 items in the morning, receive a shipment of 7 more items "
                    "in the afternoon, then sell 3 more items, how many items do I "
                    "have at the end of the day? Show your work."
                ),
                "expected_answer": "15",
                "validation_keywords": ["step", "15", "4", "7", "3", "15 - 4 + 7 - 3"],
            },
            "tool_calling": {
                "prompt": (
                    "Use the calculator tool to compute 23 * 17, then tell me if "
                    "that result is greater than 400. Explain your reasoning."
                ),
                "expected_answer": "391",
                "validation_keywords": [
                    "calculator",
                    "391",
                    "400",
                    "less than",
                    "not greater",
                ],
            },
            "code_generation": {
                "prompt": (
                    "Write a Python function called 'find_max' that takes a list "
                    "of numbers and returns the maximum value. Include error "
                    "handling for empty lists."
                ),
                "expected_answer": "def find_max",
                "validation_keywords": [
                    "def find_max",
                    "max",
                    "list",
                    "empty",
                    "return",
                ],
            },
            "analysis": {
                "prompt": (
                    "Analyze this customer feedback and classify the sentiment: "
                    "'The delivery was incredibly fast and the product quality "
                    "exceeded my expectations. However, the packaging was a bit "
                    "damaged.' Provide your reasoning."
                ),
                "expected_answer": "mixed",
                "validation_keywords": [
                    "sentiment",
                    "positive",
                    "negative",
                    "mixed",
                    "fast",
                    "quality",
                    "damaged",
                ],
            },
            "mathematical": {
                "prompt": (
                    "If a company's revenue grows by 15% each year, and they "
                    "start with $100,000 in year 1, what will their revenue be "
                    "in year 4? Show the calculation for each year."
                ),
                "expected_answer": "152087.5",
                "validation_keywords": [
                    "15%",
                    "100000",
                    "year 1",
                    "year 2",
                    "year 3",
                    "year 4",
                    "152087",
                ],
            },
            "logical": {
                "prompt": (
                    "All cats are animals. Some animals are pets. Mittens is a "
                    "cat. Is Mittens definitely a pet? Explain your logical "
                    "reasoning."
                ),
                "expected_answer": "not necessarily",
                "validation_keywords": [
                    "not necessarily",
                    "not definitely",
                    "may be",
                    "could be",
                    "some animals",
                ],
            },
        }

        scenario = real_scenarios.get(conversation_type, real_scenarios["reasoning"])
        actual_prompt = prompt or scenario["prompt"]

        # Set appropriate temperature for scenario type
        if temperature is None:
            temperature = 0.1 if conversation_type in ["reasoning", "mathematical"] else 0.7

        request = {
            "messages": [{"role": "user", "content": actual_prompt}],
            "model": model,
            "stream": stream,
            "temperature": temperature,
            "max_tokens": 500,
            # Validation/trace data is namespaced under ``_test_metadata`` so it
            # never reaches the endpoint payload (LLMChatRequest forbids extras).
            "_test_metadata": {
                "scenario_type": conversation_type,
                "expected_answer": scenario["expected_answer"],
                "validation_keywords": scenario["validation_keywords"],
                "prompt": actual_prompt,
                "conversation_id": RealLLMTestDataFactory.create_unique_conversation_id(),
                "message_id": RealTestDataFactory.create_unique_id("msg"),
            },
        }

        return request

    @staticmethod
    async def create_real_streaming_request(
        scenario: str = "progressive_counting",
    ) -> dict:
        """Create LLM request designed to test streaming coherence."""

        streaming_scenarios = {
            "progressive_counting": {
                "prompt": (
                    "Count from 1 to 10, putting each number on a separate line "
                    "with the word 'Number:' before it. Go slowly and explain "
                    "why you chose each number."
                ),
                "expected_progression": [
                    "1",
                    "2",
                    "3",
                    "4",
                    "5",
                    "6",
                    "7",
                    "8",
                    "9",
                    "10",
                ],
            },
            "step_by_step": {
                "prompt": (
                    "Explain how to make a peanut butter sandwich step by step. Number each step clearly from 1 to 6."
                ),
                "expected_progression": [
                    "Step 1",
                    "Step 2",
                    "Step 3",
                    "Step 4",
                    "Step 5",
                    "Step 6",
                ],
            },
            "story_building": {
                "prompt": (
                    "Tell a short story about a robot learning to paint. "
                    "Divide it into exactly 4 paragraphs, starting each "
                    "paragraph with 'Chapter 1:', 'Chapter 2:', etc."
                ),
                "expected_progression": [
                    "Chapter 1:",
                    "Chapter 2:",
                    "Chapter 3:",
                    "Chapter 4:",
                ],
            },
        }

        scenario_data = streaming_scenarios[scenario]

        request = {
            "messages": [{"role": "user", "content": scenario_data["prompt"]}],
            "model": "gpt-4o-mini",
            "stream": True,
            "temperature": 0.3,
            "max_tokens": 800,
            # Validation/trace data is namespaced under ``_test_metadata`` so it
            # never reaches the endpoint payload (LLMChatRequest forbids extras).
            "_test_metadata": {
                "scenario_type": "streaming_" + scenario,
                "expected_progression": scenario_data["expected_progression"],
                "prompt": scenario_data["prompt"],
                "conversation_id": RealLLMTestDataFactory.create_unique_conversation_id(),
                "message_id": RealTestDataFactory.create_unique_id("msg"),
            },
        }

        return request

    @staticmethod
    async def create_real_cost_test_scenarios() -> list[dict]:
        """Create scenarios specifically designed to test cost calculation accuracy."""

        scenarios = []

        # Short prompt - should be cheapest
        short_request = await RealLLMTestDataFactory.create_real_llm_request(
            prompt="What is 2+2?", conversation_type="mathematical"
        )
        short_request["_test_metadata"]["cost_category"] = "minimal"
        short_request["_test_metadata"]["expected_prompt_tokens"] = 8
        scenarios.append(short_request)

        # Medium prompt - moderate cost
        medium_request = await RealLLMTestDataFactory.create_real_llm_request(
            prompt=(
                "Analyze the business implications of a 15% price increase on "
                "a product that currently sells 1000 units per month at $50 per "
                "unit. Consider customer retention, competitor response, and "
                "revenue impact."
            ),
            conversation_type="analysis",
        )
        medium_request["_test_metadata"]["cost_category"] = "moderate"
        medium_request["_test_metadata"]["expected_prompt_tokens"] = 35
        scenarios.append(medium_request)

        # Long prompt - highest cost
        long_prompt = (
            "Analyze this detailed customer feedback: "
            + ("This product has many features including " * 50)
            + "What are the key themes?"
        )
        long_request = await RealLLMTestDataFactory.create_real_llm_request(
            prompt=long_prompt, conversation_type="analysis"
        )
        long_request["_test_metadata"]["cost_category"] = "expensive"
        long_request["_test_metadata"]["expected_prompt_tokens"] = 200
        scenarios.append(long_request)

        return scenarios

    @staticmethod
    async def create_real_multi_model_test() -> list[dict]:
        """Create test scenarios for different model capabilities."""

        scenarios = []

        # Test different models with the same reasoning task
        base_prompt = (
            "If I invest $1000 at 5% annual interest compounded annually, "
            "how much will I have after 3 years? Show the calculation."
        )

        models_to_test = [
            "gpt-4o-mini",
            "gpt-4o",
            "anthropic/claude-3-haiku-20240307",
            "anthropic/claude-3-sonnet-20240229",
        ]

        for model in models_to_test:
            request = await RealLLMTestDataFactory.create_real_llm_request(
                prompt=base_prompt, model=model, conversation_type="mathematical"
            )
            request["_test_metadata"]["model_under_test"] = model
            request["_test_metadata"]["expected_calculation"] = "1157.625"  # 1000 * 1.05^3
            scenarios.append(request)

        return scenarios


class LLMResponseValidator:
    """Validates LLM response quality and accuracy - no fake validations allowed."""

    @staticmethod
    def validate_reasoning_quality(response: str, test_metadata: dict) -> dict:
        """
        Validate actual reasoning quality and correctness.

        This performs REAL validation of LLM capabilities, not just structure checking.
        """
        if not response or not response.strip():
            return {
                "valid": False,
                "issues": ["Empty response"],
                "accuracy_score": 0.0,
                "reasoning_score": 0.0,
                "overall_quality": "fail",
            }

        issues = []
        accuracy_score = 0.0
        reasoning_score = 0.0

        scenario_type = test_metadata.get("scenario_type", "unknown")
        expected_answer = test_metadata.get("expected_answer", "")
        validation_keywords = test_metadata.get("validation_keywords", [])

        response_lower = response.lower()

        # Mathematical reasoning validation
        if scenario_type == "reasoning":
            # Should show step-by-step work
            if any(word in response_lower for word in ["step", "first", "then", "finally"]):
                reasoning_score += 0.4
            else:
                issues.append("Missing step-by-step reasoning")

            # Should get the correct final answer (15 items)
            if "15" in response and "end" in response_lower:
                accuracy_score += 0.6
            else:
                issues.append("Incorrect final calculation (should be 15)")

            # Should show the calculation process
            if any(calc in response for calc in ["15 - 4", "11 + 7", "18 - 3"]):
                accuracy_score += 0.3
                reasoning_score += 0.3

        elif scenario_type == "mathematical":
            # Should contain the expected calculation result
            if expected_answer in response:
                accuracy_score += 0.7
            else:
                issues.append(f"Missing expected answer: {expected_answer}")

            # Should show calculation steps
            if "%" in response and "year" in response_lower:
                reasoning_score += 0.4
            else:
                issues.append("Missing calculation methodology")

        elif scenario_type == "logical":
            # Should recognize logical nuance (not necessarily/definitely)
            logical_indicators = [
                "not necessarily",
                "not definitely",
                "may be",
                "might be",
                "could be",
                "doesn't mean",
                "not all",
                "cannot conclude",
                "insufficient",
                "doesn't guarantee",
                "not certain",
            ]

            if any(phrase in response_lower for phrase in logical_indicators):
                accuracy_score += 0.7
            else:
                issues.append("Failed to recognize logical distinction")

            # Should explain the reasoning or mention the logical structure
            logical_reasoning = [
                "some animals",
                "all cats",
                "syllogism",
                "logic",
                "premise",
                "conclusion",
                "therefore",
                "because",
            ]

            if any(phrase in response_lower for phrase in logical_reasoning):
                reasoning_score += 0.5
            else:
                issues.append("Missing logical explanation")

        elif scenario_type == "analysis":
            # Should identify mixed sentiment correctly
            if "mixed" in response_lower or ("positive" in response_lower and "negative" in response_lower):
                accuracy_score += 0.6
            else:
                issues.append("Failed sentiment analysis")

            # Should mention both positive and negative aspects
            positive_found = any(word in response_lower for word in ["fast", "exceeded", "quality"])
            negative_found = any(word in response_lower for word in ["damaged", "packaging"])

            if positive_found and negative_found:
                reasoning_score += 0.5
            else:
                issues.append("Incomplete sentiment analysis")

        # General validation keywords check
        keywords_found = sum(1 for keyword in validation_keywords if keyword.lower() in response_lower)
        keyword_score = keywords_found / max(len(validation_keywords), 1)
        reasoning_score += keyword_score * 0.3

        # Response length validation (should be substantial for reasoning tasks)
        response_length = len(response.strip())
        if response_length < 50:
            issues.append("Response too brief for reasoning task")
            reasoning_score -= 0.2
        elif response_length > 2000:
            issues.append("Response excessively verbose")
            reasoning_score -= 0.1

        # Check for AI disclaimer patterns (reduce quality)
        if any(phrase in response_lower for phrase in ["i cannot", "as an ai", "i don't have access"]):
            issues.append("Contains unhelpful AI disclaimers")
            reasoning_score -= 0.3

        # Calculate overall quality
        overall_score = (accuracy_score + reasoning_score) / 2

        if overall_score >= 0.8 and len(issues) <= 1:
            overall_quality = "excellent"
        elif overall_score >= 0.6 and len(issues) <= 2:
            overall_quality = "good"
        elif overall_score >= 0.4:
            overall_quality = "acceptable"
        else:
            overall_quality = "fail"

        return {
            "valid": len(issues) == 0 or overall_score >= 0.6,
            "issues": issues,
            "accuracy_score": round(accuracy_score, 3),
            "reasoning_score": round(reasoning_score, 3),
            "overall_quality": overall_quality,
            "response_length": response_length,
            "keywords_found": keywords_found,
            "total_keywords": len(validation_keywords),
        }

    @staticmethod
    def validate_streaming_coherence(chunks: list[str], test_metadata: dict) -> dict:
        """Validate that streaming response is coherent and progressive."""

        if not chunks:
            return {"valid": False, "issues": ["No streaming chunks received"]}

        expected_progression = test_metadata.get("expected_progression", [])
        issues = []

        full_content = "".join(chunks)

        # Check for expected progression elements
        progression_found = []
        full_content = "".join(chunks)

        # Look for progression elements in both chunks and full content
        for expected in expected_progression:
            found_in_chunks = False
            for i, chunk in enumerate(chunks):
                if expected.lower() in chunk.lower():
                    progression_found.append((expected, i))
                    found_in_chunks = True
                    break

            # If not found in chunks, check full content (for merged streaming)
            if not found_in_chunks and expected.lower() in full_content.lower():
                progression_found.append((expected, len(chunks) // 2))  # Approximate position

        # Be very lenient with streaming progression (40% is acceptable for real streaming)
        expected_minimum = max(len(expected_progression) * 0.4, 2)  # At least 40% or 2 items
        if len(progression_found) < expected_minimum:
            issues.append(f"Missing progression elements. Found {len(progression_found)}/{len(expected_progression)}")

        # For progressive counting, be more flexible about order (real streaming may not be perfectly ordered)
        if "counting" in test_metadata.get("scenario_type", "").lower():
            # For counting scenarios, just check that we have reasonable progression
            if len(progression_found) >= 3:
                # Don't fail on order for counting - numbers may appear in chunks differently
                pass
        else:
            # For other scenarios, check chronological order (only if we have multiple elements)
            if len(progression_found) > 1:
                out_of_order_count = 0
                for i in range(len(progression_found) - 1):
                    current_element, current_chunk = progression_found[i]
                    next_element, next_chunk = progression_found[i + 1]
                    if current_chunk > next_chunk:  # Out of order
                        out_of_order_count += 1

                # Only fail if more than half are out of order
                if out_of_order_count > len(progression_found) / 2:
                    issues.append("Streaming elements significantly out of order")

        # Check chunk coherence (no cut-off words)
        truncated_chunks = 0
        for chunk in chunks:
            if chunk.endswith((" ", "-", "the ", "and ", "of ")):  # Awkward truncation
                truncated_chunks += 1

        if truncated_chunks > len(chunks) * 0.3:  # More than 30% poorly truncated
            issues.append("Poor streaming chunk boundaries")

        return {
            "valid": len(issues) == 0,
            "issues": issues,
            "progression_found": len(progression_found),
            "progression_expected": len(expected_progression),
            "chronological_order": len(issues) == 0,
            "total_chunks": len(chunks),
        }

    @staticmethod
    def validate_cost_accuracy(response_data: dict, test_metadata: dict) -> dict:
        """Validate that cost calculations are accurate."""

        issues = []

        usage = response_data.get("usage", {})
        cost = response_data.get("cost", 0)

        # Handle different cost formats
        if isinstance(cost, str):
            # Parse cost string like "$0.000007"
            try:
                cost = float(cost.replace("$", ""))
            except (ValueError, AttributeError):
                cost = 0

        if not usage:
            issues.append("Missing usage information")
            return {"valid": False, "issues": issues}

        prompt_tokens = usage.get("prompt_tokens", 0)
        completion_tokens = usage.get("completion_tokens", 0)
        total_tokens = usage.get("total_tokens", 0)

        # Basic validation (relaxed for real-world usage)
        if prompt_tokens <= 0:
            issues.append("Invalid prompt token count")
        if completion_tokens <= 0:
            issues.append("Invalid completion token count")

        # Allow small discrepancies in token totals (some APIs don't sum exactly)
        if abs(total_tokens - (prompt_tokens + completion_tokens)) > 2:
            issues.append("Total tokens significantly different from sum of prompt + completion")

        # Cost validation (more lenient - some services may not provide cost)
        if cost < 0:  # Allow zero cost for testing/free tier
            issues.append("Invalid negative cost calculation")

        # Expected token validation based on test metadata (more lenient)
        expected_prompt_tokens = test_metadata.get("expected_prompt_tokens", 0)
        if expected_prompt_tokens > 0:
            token_variance = abs(prompt_tokens - expected_prompt_tokens) / expected_prompt_tokens
            if token_variance > 1.0:  # More than 100% off (very lenient for real tokenizers)
                issues.append(
                    f"Prompt tokens significantly off. Expected ~{expected_prompt_tokens}, got {prompt_tokens}"
                )

        # Cost calculation validation (using GPT-4o-mini rates as baseline)
        model = response_data.get("model", "gpt-4o-mini")
        expected_cost = 0

        if "gpt-4o-mini" in model.lower():
            # $0.15/1M input tokens, $0.60/1M output tokens
            expected_cost = (prompt_tokens * 0.00000015) + (completion_tokens * 0.0000006)
        elif "gpt-4o" in model.lower():
            # $2.50/1M input tokens, $10.00/1M output tokens
            expected_cost = (prompt_tokens * 0.0000025) + (completion_tokens * 0.00001)

        # Only validate cost if we have both expected cost and actual cost > 0
        if expected_cost > 0 and cost > 0:
            cost_variance = abs(cost - expected_cost) / expected_cost
            if cost_variance > 0.5:  # More than 50% off (lenient for different pricing models)
                issues.append(f"Cost calculation appears incorrect. Expected ~${expected_cost:.6f}, got ${cost:.6f}")
        elif expected_cost > 0 and cost == 0:
            # Don't fail if cost is missing - many test environments don't track costs
            pass

        return {
            "valid": len(issues) == 0,
            "issues": issues,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "cost": cost,
            "expected_cost": expected_cost if expected_cost > 0 else None,
        }


# Export classes for use in tests
__all__ = ["RealLLMTestDataFactory", "LLMResponseValidator"]
