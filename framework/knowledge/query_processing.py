"""Query processing before a knowledge-base search: conversation-aware rewrite, HyDE and multi-query expansion.

``search_queries`` runs once per search inside ``multi_kb_search.search_knowledge_bases``, so the retrieval tool,
automatic retrieval and the search endpoints share it; ``SearchParams`` says which steps run. Each enabled step is
one background LLM call. A step that fails raises (the provider's error, or ``SearchError`` for unusable output): a
search never continues with the unprocessed query in place of a requested rewrite, passage or expansion.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from typing import Any

from framework.context.tool_context import get_tenant_id
from framework.knowledge.exceptions import SearchError
from framework.knowledge.search_models import ConversationHistoryMessage, SearchParams
from framework.llm.reasoning import background_reasoning_for_model
from framework.llm.response_formats import strict_json_schema
from framework.prompts.kb_prompts import HYDE_PROMPT, MULTI_QUERY_EXPANSION_PROMPT
from framework.prompts.templates import QUERY_REWRITE_PROMPT
from framework.services.service_registry import ServiceRegistry
from framework.services.tenant_llm_service import resolve_task_model

QUERY_REWRITE_MAX_TOKENS = 120
HYDE_MAX_TOKENS = 400
MULTI_QUERY_MAX_TOKENS = 400

# The rewriter reads the last turns only, each capped; older turns add noise and cost.
_HISTORY_TURN_BUDGET = 6
_PER_MESSAGE_CHAR_CAP = 500

_HYDE_RESPONSE_FORMAT = strict_json_schema(
    "hyde_passage",
    properties={
        "passage": {
            "type": "string",
            "description": (
                "A plausible answer passage to the user's question, written as if extracted from a real document. "
                "Detailed and informative; no preamble, no meta commentary."
            ),
        },
    },
    required=["passage"],
)

_MULTI_QUERY_RESPONSE_FORMAT = strict_json_schema(
    "multi_query_expansion",
    properties={
        "queries": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Alternative phrasings of the original question.",
        },
    },
    required=["queries"],
)


@dataclass(frozen=True)
class SearchQueries:
    """The queries one search runs.

    ``primary`` is the query the reranker scores against: the rewrite when one ran, else the caller's query.
    ``queries`` holds every query searched, ``primary`` first, unique case-insensitively.
    """

    primary: str
    queries: list[str]


def _format_history(history: list[ConversationHistoryMessage]) -> str:
    """Flatten the last ``_HISTORY_TURN_BUDGET`` turns with text into ``Role: text`` lines, each capped."""
    lines: list[str] = []
    for message in history[-_HISTORY_TURN_BUDGET:]:
        content = (message.get("content") or "").strip()
        if not content:
            continue
        if len(content) > _PER_MESSAGE_CHAR_CAP:
            content = content[:_PER_MESSAGE_CHAR_CAP] + "…"
        lines.append(f"{message['role'].capitalize()}: {content}")
    return "\n".join(lines)


async def _complete(task: str, prompt: str, *, max_tokens: int, response_format: dict[str, Any] | None = None) -> str:
    """The non-empty text of one background completion for ``task``; provider errors propagate unchanged."""
    resolved = await resolve_task_model(task, require_json_schema=response_format is not None)
    completion = await ServiceRegistry.get("llm_service").create_chat_completion(
        messages=[{"role": "user", "content": prompt}],
        model=resolved.model,
        max_tokens=max_tokens,
        stream=False,
        # Pinned so this helper never inherits a chat-path reasoning default, whose change would move its cost.
        reasoning=background_reasoning_for_model(resolved.model),
        response_format=response_format,
        tenant_id=get_tenant_id(),
        _resolved_model=resolved,
    )
    content = (completion.choices[0].message.content or "").strip()
    if not content:
        raise SearchError(message=f"Knowledge-base {task} returned no text", retryable=True)
    return content


def _json_field(content: str, field: str, task: str) -> Any:
    try:
        payload = json.loads(content)
    except json.JSONDecodeError as exc:
        raise SearchError(message=f"Knowledge-base {task} returned non-JSON output: {exc}", retryable=True) from exc
    if not isinstance(payload, dict) or field not in payload:
        raise SearchError(message=f"Knowledge-base {task} output has no {field!r}", retryable=True)
    return payload[field]


async def _rewrite(query: str, history: str) -> str:
    rewritten = await _complete(
        "retrieval query rewriting",
        QUERY_REWRITE_PROMPT.format(history=history, query=query),
        max_tokens=QUERY_REWRITE_MAX_TOKENS,
    )
    if len(rewritten) > max(len(query) * 5, 300):
        raise SearchError(
            message=f"Knowledge-base query rewrite returned {len(rewritten)} characters for a {len(query)}-character "
            "query",
            retryable=True,
        )
    return rewritten


async def _hypothetical_passage(query: str) -> list[str]:
    content = await _complete(
        "HyDE passage generation",
        HYDE_PROMPT.format(question=query),
        max_tokens=HYDE_MAX_TOKENS,
        response_format=_HYDE_RESPONSE_FORMAT,
    )
    passage = _json_field(content, "passage", "HyDE passage generation")
    if not isinstance(passage, str) or not passage.strip():
        raise SearchError(message="Knowledge-base HyDE passage generation returned no passage", retryable=True)
    return [passage.strip()]


async def _query_variants(query: str, count: int) -> list[str]:
    content = await _complete(
        "multi-query expansion",
        MULTI_QUERY_EXPANSION_PROMPT.format(num_queries=count, question=query),
        max_tokens=MULTI_QUERY_MAX_TOKENS,
        response_format=_MULTI_QUERY_RESPONSE_FORMAT,
    )
    variants = _json_field(content, "queries", "multi-query expansion")
    if not isinstance(variants, list) or not all(isinstance(variant, str) for variant in variants):
        raise SearchError(message="Knowledge-base multi-query expansion returned no query list", retryable=True)
    return [variant.strip() for variant in variants if variant.strip()][:count]


async def search_queries(params: SearchParams) -> SearchQueries:
    """The queries ``params`` asks to search: its query, then its rewrite, HyDE passage and expansion variants.

    The rewrite runs when ``enable_query_rewrite`` is set and the conversation history has text; it replaces the
    primary query and the caller's wording is still searched. HyDE and expansion then run concurrently on the
    primary query.
    """
    primary = params.query
    history = _format_history(params.conversation_history or []) if params.enable_query_rewrite else ""
    if history:
        primary = await _rewrite(params.query, history)
    steps = []
    if params.enable_hyde:
        steps.append(_hypothetical_passage(primary))
    if params.enable_query_expansion:
        steps.append(_query_variants(primary, params.query_variant_count))
    generated = [query for queries in await asyncio.gather(*steps) for query in queries]
    unique: dict[str, str] = {}
    for query in (primary, params.query, *generated):
        unique.setdefault(query.casefold(), query)
    return SearchQueries(primary=primary, queries=list(unique.values()))
