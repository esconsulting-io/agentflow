"""Run a bounded direct Gemini implicit-cache probe.

The probe makes at most two requests with a generated, cache-sized system
prefix and prints only provider usage counters.  It never creates or lists an
explicit ``cachedContents`` resource and never prints the API key or prompt.
"""

from __future__ import annotations

import asyncio
import json
import os

import litellm

from agentflow_core.llm.usage_helpers import extract_cache_tokens

_MODEL = os.getenv("GEMINI_PROMPT_CACHE_MODEL", "gemini/gemini-3.6-flash")
_SYNTHETIC_PREFIX = "Synthetic immutable cache probe content. " * 1_400


async def _run_probe() -> list[dict[str, int | str]]:
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("Set GEMINI_API_KEY or GOOGLE_API_KEY before running the probe")
    if not _MODEL.startswith("gemini/"):
        raise RuntimeError("GEMINI_PROMPT_CACHE_MODEL must be a direct gemini/ model")

    results: list[dict[str, int | str]] = []
    for request_number, user_prompt in enumerate(
        ("first synthetic request", "second synthetic request"),
        start=1,
    ):
        try:
            response = await litellm.acompletion(
                model=_MODEL,
                api_key=api_key,
                messages=[
                    {"role": "system", "content": _SYNTHETIC_PREFIX},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=1,
                num_retries=0,
                timeout=30,
            )
        except Exception as exc:  # noqa: BLE001 - avoid echoing provider errors or prompts from a probe.
            raise RuntimeError(f"Gemini probe request {request_number} failed: {type(exc).__name__}") from None

        usage = getattr(response, "usage", None)
        prompt_tokens = getattr(usage, "prompt_tokens", None)
        if type(prompt_tokens) is not int or prompt_tokens <= 0:
            raise RuntimeError(f"Gemini probe request {request_number} omitted valid prompt-token usage")
        cache_usage = extract_cache_tokens(usage)
        results.append(
            {
                "request": request_number,
                "prompt_tokens": prompt_tokens,
                "cached_tokens": cache_usage.cache_read_tokens,
                "cache_creation_tokens": cache_usage.cache_creation_tokens,
            }
        )
    return results


def main() -> None:
    print(json.dumps({"model": _MODEL, "requests": asyncio.run(_run_probe())}, sort_keys=True))


if __name__ == "__main__":
    main()
