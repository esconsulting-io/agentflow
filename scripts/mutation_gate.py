#!/usr/bin/env python3
"""Mutation gate: prove the suite still catches the bugs it claims to cover.

``.cursor/rules/05-testing-and-ops.mdc`` requires breaking a behaviour on
purpose and watching the test fail. It also notes that this stays authoring
evidence "unless an automated mutation gate exists". This is that gate.

Local runs include unstaged tracked edits. Preflight snapshots its merged index.
Each entry in ``MUTATIONS`` is a bug this codebase could plausibly ship. The
gate applies one at a time, runs the suite, and reports which ones the suite
failed to notice. A surviving mutation is either a missing test or unreachable
code — check which before writing the test.

Usage:
    uv run python scripts/mutation_gate.py                 # run every mutation
    uv run python scripts/mutation_gate.py --id M18-guard-skips-remeasure  # run one exact ID
    uv run python scripts/mutation_gate.py --list          # show the catalog
    uv run python scripts/mutation_gate.py --shard 2/3     # run every third mutation of each kind, from the second
    WORKERS=4 uv run python scripts/mutation_gate.py --require-database --shard all/6  # local preflight
    uv run python scripts/mutation_gate.py --require-database  # fail instead of skipping database mutations

``WORKERS`` (1 to 4, default 1) runs that many suites at once, each on its own copy of the sources, with its own
Redis server and session database. Every suite runs in a child of ``scripts/mutation_forkserver.py`` forked after
the third-party imports and before any AgentFlow import.

Exit code is the number of *unaccounted* survivors, so CI can gate on it.
An entry that no longer applies is reported as a survivor, because a stale
catalog entry is measuring nothing.

Adding a mutation: pick a behaviour whose loss would hurt in production, write
the smallest source edit that removes it, and describe the production impact in
``impact`` — that text is what a future reader uses to judge whether a survivor
matters. Mutate the *contract*, not the syntax.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
from threading import Condition, Event, Lock, Thread
import time
import tokenize
import uuid

PROJECT_ROOT = Path(__file__).resolve().parents[1]

_PYTEST_ARGS = (
    "-p",
    "scripts.mutation_probe",
    "-p",
    "no:langsmith_plugin",
    "-p",
    "no:ddtrace",
    "-q",
    "--no-cov",
    "-x",
    "-p",
    "no:cacheprovider",
    "-p",
    "scripts.ci_test_sharding",
    "-p",
    "no:randomly",
)
# The gate runs inside the project environment, so each suite reuses its
# interpreter instead of re-resolving the environment through ``uv run``.
_SUITE_PREFIX = (
    sys.executable,
    "-c",
    "import time,os; os.environ['MUTATION_PYTHON']=str(time.monotonic()); "
    "import pytest; code=pytest.main(); from scripts.mutation_probe import publish; publish(); raise SystemExit(code)",
    *_PYTEST_ARGS,
)


@dataclass(frozen=True)
class Mutation:
    id: str
    path: str
    old: str
    new: str
    impact: str
    tests: tuple[str, ...]
    # Some contracts are only observable against a real database -- a SQL sum
    # cannot be checked by asserting on the query text. Those entries are
    # skipped, loudly, when DATABASE_URL is unset, so a machine without a
    # database still runs the rest of the catalog instead of aborting on a
    # baseline it was never able to satisfy. ``--require-database`` (CI) turns
    # that skip into a failure.
    requires_database: bool = False
    function: str | None = None
    # Some edits break a contract by raising before the test can assert.
    # Admit only the specific exception observed for that edit.
    failure: str | None = None
    nested_lease_site: str | None = None


MUTATIONS: tuple[Mutation, ...] = (
    Mutation(
        "M164-prompt-runtime-attribution",
        "framework/workers/prompt_composition_service.py",
        'message["role"] in {"system", "developer"}',
        'message["role"] in {"system", "developer", "user"}',
        "User-role runtime context is incorrectly attributed to the system prompt.",
        (
            "tests/unit/framework/services/test_prompt_composition.py::"
            "test_runtime_and_history_growth_does_not_inflate_system_or_tool_estimates",
        ),
        function="estimate_prompt_composition",
    ),
    Mutation(
        "M163-native-thinking-token-accounting",
        "framework/llm/usage_helpers.py",
        '_optional_count(details, "reasoning_tokens", "thinking_tokens")',
        '_optional_count(details, "reasoning_tokens")',
        "Native provider thinking tokens are persisted as zero reasoning even when the receipt reports them.",
        (
            "tests/integration/test_provider_cost_persistence.py::"
            "test_direct_provider_rate_card_charge_flows_through_runtime_outbox_and_database"
            "[anthropic-anthropic/claude-sonnet-4-6]",
        ),
        requires_database=True,
        function="extract_reasoning_tokens",
    ),
    Mutation(
        "M161-image-reasoning-attribution",
        "framework/tools/image_generation_service.py",
        "reasoning_tokens=reasoning_tokens,",
        "reasoning_tokens=0,",
        "Image thinking tokens are billed as output but persisted as completion instead of reasoning.",
        (
            "tests/integration/test_image_generation_accounting.py::"
            "test_image_spend_is_admitted_and_settled_with_real_financial_evidence[gemini]",
        ),
        requires_database=True,
    ),
    Mutation(
        "M162-image-provider-usage-receipt",
        "framework/tools/image_generation_service.py",
        '**provider_usage_metadata(payload["usage"] if spec.provider == "openai" else payload["usageMetadata"]),',
        "**{},",
        "Paid image calls discard their provider usage receipt, preventing later accounting reconciliation.",
        (
            "tests/integration/test_image_generation_accounting.py::"
            "test_image_spend_is_admitted_and_settled_with_real_financial_evidence[openai]",
        ),
        requires_database=True,
        failure="builtins.KeyError: 'provider_usage'",
    ),
    Mutation(
        "M158-citation-body-releases-unfinished-answer",
        "framework/citations/rendering.py",
        "body_end > remaining",
        "False",
        "An unclosed citation holds the remainder of a live answer until generation completes.",
        (
            "tests/unit/framework/citations/test_rendering.py::test_unfinished_citation_releases_following_answer_before_completion",
        ),
        function="CitationTextRenderer.feed",
    ),
    Mutation(
        "M159-slack-plain-text-does-not-preserve-markdown-code",
        "framework/slack/citations.py",
        'text_format != "plain_text"',
        "True",
        "Slack plain-text fields expose raw citations because backticks are incorrectly treated as code.",
        (
            "tests/unit/framework/slack/test_stream_sink.py::test_plain_text_citations_ignore_markdown_delimiters_and_derived_fallback_is_plain",
        ),
        function="create_slack_citation_renderer",
    ),
    Mutation(
        "M160-slack-fallback-uses-source-text-before-formatting",
        "framework/slack/block_kit.py",
        "_fallback_text_from_blocks(raw_blocks)",
        "_fallback_text_from_blocks(blocks)",
        "Slack notification fallback exposes formatted link syntax instead of readable plain-text source labels.",
        (
            "tests/unit/framework/slack/test_stream_sink.py::test_plain_text_citations_ignore_markdown_delimiters_and_derived_fallback_is_plain",
        ),
        function="parse_slack_block_kit_payload",
    ),
    Mutation(
        "M85-slack-rejected-citation-locator-stays-inactive",
        "framework/citations/rendering.py",
        '(url if is_web_url else "")',
        "url",
        "A rejected credential-bearing citation URL is exposed as a label that Slack can auto-link.",
        (
            "tests/unit/framework/slack/test_stream_sink.py::test_completed_slack_reply_keeps_unsafe_citation_locators_inactive",
        ),
        function="_citation_display",
    ),
    Mutation(
        "M84-slack-citations-render-at-delivery",
        "framework/citations/rendering.py",
        "self._format_citation(_citation_display(opener, body))",
        "opener + body",
        "Slack replies expose raw citation markup instead of readable source links.",
        (
            "tests/unit/framework/slack/test_stream_sink.py::test_slack_delivery_renders_citations_across_every_stream_boundary",
            "tests/unit/framework/slack/test_stream_sink.py::test_completed_slack_reply_keeps_unsafe_citation_locators_inactive",
            "tests/unit/framework/slack/test_stream_sink.py::test_slack_blocks_and_saved_file_prose_render_citations_for_the_destination",
        ),
        function="CitationTextRenderer._render_citation",
    ),
    *(
        Mutation(
            f"M{number}-{provider}-uses-owned-transport",
            "framework/llm/providers/litellm_transport.py",
            'frozenset({"anthropic", "gemini", "vertex_ai", "xai", OPENROUTER_PROVIDER_ID})',
            replacement,
            f"{provider} bypasses the shared HTTP pool, losing timing, connection limits and shutdown ownership.",
            ("tests/component/llm/test_provider_transport_ownership.py",),
        )
        for number, provider, replacement in (
            (100, "openrouter", 'frozenset({"anthropic", "gemini", "vertex_ai", "xai"})'),
            (101, "xai", 'frozenset({"anthropic", "gemini", "vertex_ai", OPENROUTER_PROVIDER_ID})'),
        )
    ),
    Mutation(
        "M105-oauth-resource-derived-from-endpoint",
        "framework/mcp/service.py",
        "current.oauth_resource_indicator != next_server.oauth_resource_indicator",
        "current.oauth_resource != next_server.oauth_resource and "
        "current.oauth_resource_indicator != next_server.oauth_resource_indicator",
        "Changing an endpoint leaves grants for the old derived OAuth resource active.",
        (
            "tests/integration/test_mcp_oauth_client_setup_reauth.py::"
            "test_endpoint_change_requires_reconnect_when_the_oauth_resource_changes[None]",
        ),
        requires_database=True,
    ),
    Mutation(
        "M88-guardrail-status-commits-before-answer",
        "framework/guardrails/prompt_block.py",
        "                session=scoped,\n",
        "",
        "A failed answer replacement leaves a durable applied guardrail status from a separate transaction.",
        (
            "tests/integration/test_prompt_guardrail_block_apply.py::"
            "test_guardrail_replacement_and_applied_status_commit_together[conversations]",
        ),
        requires_database=True,
        # Removing the transaction also trips the independent QRY-2 assertion in teardown.
        nested_lease_site=(
            "framework/database/conversation_run_store.py in update_conversation_run_guardrail_evaluation_if_status "
            "<- held by framework/guardrails/prompt_block.py in _replace_or_insert_blocked_assistant_part"
        ),
    ),
    Mutation(
        "M89-recovered-guardrail-still-writes",
        "framework/guardrails/prompt_block.py",
        "            if applied is None:\n                return False\n",
        "",
        "A guardrail worker replaces the answer after stale recovery has settled its claim as not applied.",
        (
            "tests/integration/test_prompt_guardrail_block_apply.py::"
            "test_recovered_guardrail_worker_cannot_later_replace_the_answer",
        ),
        requires_database=True,
    ),
    Mutation(
        "M90-guardrail-finalizer-can-fabricate-application",
        "framework/guardrails/settlement.py",
        "    if outcome not in (GuardrailEvaluationStatus.SUPERSEDED, GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED):\n"
        '        raise ValueError("Applied guardrails must commit with their answer replacement")\n',
        "",
        "A separate status finalizer can mark an unclaimed guardrail applied without replacing any answer.",
        (
            "tests/integration/test_prompt_guardrail_review.py::"
            "test_stale_settlements_recover_and_live_ones_keep_the_conversation_active",
        ),
        requires_database=True,
    ),
    Mutation(
        "M86-guardrail-recovery-ignores-renewal",
        "framework/guardrails/settlement.py",
        "        expected_record=dict(record),\n",
        "",
        "Recovery interrupts a live guardrail worker after its heartbeat renewed the stale snapshot.",
        (
            "tests/integration/test_prompt_guardrail_review.py::"
            "test_recovery_cannot_settle_a_claim_renewed_since_its_snapshot",
        ),
        requires_database=True,
    ),
    Mutation(
        "M87-guardrail-record-fence-removed",
        "framework/database/conversation_run_store.py",
        "                if expected_record is not None and evaluation != expected_record:\n"
        "                    return None\n",
        "",
        "The database accepts a recovery write against an outdated guardrail evaluation despite a live renewal.",
        (
            "tests/integration/test_prompt_guardrail_review.py::"
            "test_recovery_cannot_settle_a_claim_renewed_since_its_snapshot",
        ),
        requires_database=True,
    ),
    Mutation(
        "M99-csv-prefix-accepts-unfinished-quoted-records",
        "framework/document_parsing/text_readers.py",
        'stream = io.StringIO(chunk.decode("latin1") + _CSV_RECORD_PROBE, newline="")',
        'stream = io.StringIO(chunk.decode("latin1"), newline="")',
        "A byte cut inside a quoted multiline cell is accepted as a complete record boundary.",
        (
            "tests/unit/framework/test_attachment_parsers.py::"
            "test_every_byte_cut_keeps_exactly_the_complete_csv_records_before_it",
        ),
    ),
    Mutation(
        "M71-refresh-completion-and-projection-commit-together",
        "framework/batch/refresh.py",
        "        written_changes = await _write_website_status(\n"
        '            scoped, kb, status="ready", clear_refresh_flags=True, searchable_index=validated\n',
        "        await scoped.commit()\n"
        "        written_changes = await _write_website_status(\n"
        '            scoped, kb, status="ready", clear_refresh_flags=True, searchable_index=validated\n',
        "A failed KB projection leaves a completed refresh job that the worker cannot reclaim.",
        ("tests/integration/test_refresh_finalization.py",),
        requires_database=True,
        failure="sqlalchemy.exc.InvalidRequestError",
    ),
    Mutation(
        "M93-local-flag-overrides-production-security",
        "config/settings.py",
        "    if settings.LOCAL_DEVELOPMENT:\n"
        '        raise RuntimeError("LOCAL_DEVELOPMENT=true is not allowed in production-like environments")\n',
        "",
        "Production boots with local-development features: the public runtime-session signing key and internal "
        "error details.",
        (
            "tests/unit/config/test_production_local_development_boot.py::"
            "test_production_like_boot_rejects_the_local_development_flag[production]",
        ),
    ),
    Mutation(
        "M153-registry-eviction-runs-inside-creation-cleanup",
        "framework/database/tenant_registry.py",
        "        database: TenantDatabase | None = None\n"
        "        published_entry: _TenantEntry | None = None\n"
        "        try:\n"
        '            await await_cancellation_safe(self._dispose_entries(evicted, reason="capacity"))\n',
        '        await self._dispose_entries(evicted, reason="capacity")\n'
        "        database: TenantDatabase | None = None\n"
        "        published_entry: _TenantEntry | None = None\n"
        "        try:\n",
        "Cancelling a tenant's first request while an idle pool is evicted permanently consumes a registry slot, "
        "so later tenants are rejected as at capacity, and can leave the evicted backend open.",
        (
            "tests/integration/test_tenant_database_registry_postgres.py::"
            "test_cancellation_during_capacity_eviction_does_not_strand_the_creation_slot",
        ),
        requires_database=True,
    ),
    Mutation(
        "M150-shared-read-preserves-sibling",
        "framework/utils/shared_read.py",
        "            yield await asyncio.shield(self.task)\n",
        "            yield await self.task\n",
        "Cancelling one request aborts the provider read that another request is still waiting on.",
        (
            "tests/unit/utils/test_single_flight_cache.py::"
            "test_cancelling_one_waiter_preserves_the_shared_read_for_the_other",
        ),
    ),
    Mutation(
        "M151-owned-task-drain-survives-repeated-cancellation",
        "framework/utils/async_tasks.py",
        "await await_cancellation_safe(drain())",
        "await drain()",
        "A second cancellation interrupts a cancelled read's or child task's cleanup, so its database write or "
        "connection release never finishes while the caller has already returned.",
        ("tests/component/test_shared_read_lifecycle.py",),
        function="cancel_and_drain",
    ),
    Mutation(
        "M152-agent-tree-drains-its-builds",
        "framework/agents/agent_factory.py",
        "                await cancel_and_drain(_build_cache.values())\n",
        "                for task in _build_cache.values():\n                    task.cancel()\n",
        "A cancelled agent build returns while its child builds still hold database sessions and run cleanup "
        "nobody owns.",
        ("tests/integration/test_owned_task_cleanup.py::test_repeated_cancellation_finishes_owned_database_cleanup",),
        requires_database=True,
    ),
    Mutation(
        "M156-remote-approval-decision-requires-live-owner",
        "framework/approvals/approval_redis_coordination.py",
        "if not current or current == ARGV[1] then\n    return 0\nend\nlocal ttl",
        "if not current then\n    return 0\nend\nlocal ttl",
        "A decision submitted after orphan cleanup took over the approval is acknowledged as accepted although "
        "no live process will ever apply it.",
        ("tests/integration/test_approval_redis_ownership.py::test_remote_decision_cannot_follow_orphan_takeover",),
        requires_database=True,
    ),
    Mutation(
        "M157-remote-approval-keeps-first-decision",
        "framework/approvals/approval_redis_coordination.py",
        'if redis.call("SET", KEYS[2], ARGV[2], "EX", ttl, "NX") then\n',
        'if redis.call("SET", KEYS[2], ARGV[2], "EX", ttl) then\n',
        "Two competing decisions both report acceptance and the later one overwrites the decision the first "
        "approver was told was accepted.",
        ("tests/integration/test_approval_redis_ownership.py::test_competing_decisions_keep_the_first_payload",),
        requires_database=True,
    ),
    Mutation(
        "M154-processing-heartbeat-requires-own-generation",
        "framework/batch/job_store.py",
        "                          AND claim_generation = :claim_generation\n"
        "                          AND status IN ('completed', 'failed', 'submission_unknown')\n",
        "                          AND status IN ('completed', 'failed', 'submission_unknown')\n",
        "A stale worker keeps running, and spending, after a replacement attempt completed the same job.",
        (
            "tests/integration/test_processing_ownership.py::"
            "test_heartbeat_only_allows_its_own_finished_attempt[replacement_completion]",
        ),
        requires_database=True,
    ),
    Mutation(
        "M155-processing-heartbeat-fails-closed",
        "framework/batch/processor.py",
        '            event="batch_job_processing_claim_status_unavailable",\n'
        '            data={"job_id": ownership.job_id, "error_type": type(exc).__name__},\n        )',
        '            event="batch_job_processing_claim_status_unavailable",\n'
        '            data={"job_id": ownership.job_id, "error_type": type(exc).__name__},\n        )\n        return',
        "A worker whose claim was lost keeps running when its completion cannot be confirmed.",
        (
            "tests/integration/test_processing_ownership.py::"
            "test_heartbeat_only_allows_its_own_finished_attempt[status_unavailable]",
        ),
        requires_database=True,
    ),
    Mutation(
        "M127-parent-watchdog-ignores-capacity-wait",
        "framework/agents/tool_executor.py",
        "                + settings.TOOL_CONCURRENCY_WAIT_SECONDS\n",
        "                + (0 if self.is_sub_agent else settings.TOOL_CONCURRENCY_WAIT_SECONDS)\n",
        "A parent sub-agent times out while its descendant is legitimately waiting for operation capacity.",
        (
            "tests/component/agents/test_delegation_tool_concurrency.py::"
            "test_sub_agent_watchdog_allows_a_descendants_capacity_wait",
        ),
    ),
    Mutation(
        "M123-tool-root-capacity-bypass",
        "framework/execution/tool_concurrency.py",
        "self.counts.get(lease.scope, 0) < settings.TOOL_ROOT_CONCURRENCY_LIMIT",
        "True",
        "Nested child agents multiply tool operations beyond their shared root limit.",
        (
            "tests/component/agents/test_delegation_tool_concurrency.py::"
            "test_nested_delegations_share_capacity_and_all_results_reach_the_parent",
        ),
        function="_LocalPool.acquire",
    ),
    Mutation(
        "M124-tool-tenant-capacity-bypass",
        "framework/execution/tool_concurrency.py",
        "self.counts.get((lease.tenant_id,), 0) < settings.TOOL_TENANT_CONCURRENCY_LIMIT",
        "True",
        "Independent roots bypass the tenant operation limit and overload downstream services.",
        (
            "tests/component/agents/test_delegation_tool_concurrency.py::"
            "test_local_tenant_capacity_is_shared_between_roots_and_isolates_other_tenants",
        ),
        function="_LocalPool.acquire",
    ),
    Mutation(
        "M125-question-not-durable",
        "tools/internal/ask_question.py",
        "    await create_nonblocking_question(request, root_call_id=root_call_id)\n",
        "",
        "A visible question cannot be answered after its initiating turn ends because it was never saved.",
        (
            "tests/integration/test_nonblocking_questions.py::"
            "test_answer_after_turn_triggers_exactly_one_follow_up_turn",
        ),
        requires_database=True,
    ),
    Mutation(
        "M126-tool-capacity-uses-ambient-tenant",
        "framework/tools/_execution.py",
        "                    tenant_id=runtime.identity.tenant_id,\n",
        "                    tenant_id=context.tenant_id,\n",
        "Tool admission ignores the explicit runtime tenant and blocks unrelated tenants behind each other.",
        (
            "tests/component/agents/test_delegation_tool_concurrency.py::"
            "test_local_tenant_capacity_is_shared_between_roots_and_isolates_other_tenants",
        ),
        failure="builtins.TimeoutError",
    ),
    Mutation(
        "M130-memory-reviewed-version",
        "framework/memory/store.py",
        "!= operation.expected_updated_at",
        "!= operation.expected_updated_at and False",
        "A delayed memory review overwrites or deletes a newer explicit user correction.",
        (
            "tests/integration/test_memory_consolidation_batch.py::"
            "test_memory_review_cannot_replace_or_delete_a_newer_user_correction",
        ),
        requires_database=True,
    ),
    Mutation(
        "M131-memory-listing-fetch-cap",
        "framework/memory/store.py",
        "ORDER BY updated_at DESC, id DESC LIMIT :limit",
        "ORDER BY updated_at DESC, id DESC",
        "A bounded memory page silently loads the full corpus before slicing, exhausting worker memory.",
        (
            "tests/integration/tools/test_tool_result_fitting.py::test_bounded_memory_listing_pages_back_every_authorized_fact",
        ),
        requires_database=True,
    ),
    Mutation(
        "M134-memory-listing-continuation",
        "framework/memory/store.py",
        'next_after=(last["updated_at"], last["id"]) if last is not None else None,',
        "next_after=None,",
        "Listing silently stops at the first page and makes remaining authorized memories unreachable.",
        (
            "tests/integration/tools/test_tool_result_fitting.py::test_bounded_memory_listing_pages_back_every_authorized_fact",
        ),
        requires_database=True,
    ),
    Mutation(
        "M132-memory-character-cap",
        "tools/memory/memory_tools.py",
        "memories = [_recall_item(match, accessible_sources) for match in ranked]",
        "memories = []\n    used = 0\n    for match in ranked:\n"
        "        used += len(match.content)\n        if memories and used > 8_000:\n"
        "            break\n        memories.append(_recall_item(match, accessible_sources))",
        "Selected saved facts are discarded locally before framework paging can retain them.",
        (
            "tests/integration/tools/test_recall_memory.py::"
            "test_search_keeps_complete_selected_rows_beyond_the_old_character_cap",
        ),
        requires_database=True,
    ),
    Mutation(
        "M120-empty-kb-search-hides-partial-failures",
        "framework/knowledge/automatic_search.py",
        'result if result["results"] or result["search_metadata"].get("errors") else None',
        'result if result["results"] else None',
        "A failed KB disappears when the other KB returns no hits, so chat answers without an evidence warning.",
        (
            "tests/integration/agents/test_chat_context_injection.py::"
            "test_partial_kb_search_failure_reaches_chat_and_delegated_prompts[False]",
        ),
        function="search_loaded_knowledge_bases",
        requires_database=True,
    ),
    Mutation(
        "M121-chat-hides-partial-kb-search-failure",
        "app/endpoints/chat_preparation.py",
        '    if search.results is not None and search.results["search_metadata"].get("errors"):\n',
        "    if False:\n",
        "Chat drops the warning that selected knowledge could not be searched despite a successful sibling KB.",
        (
            "tests/integration/agents/test_chat_context_injection.py::"
            "test_partial_kb_search_failure_reaches_chat_and_delegated_prompts[True]",
        ),
        requires_database=True,
    ),
    Mutation(
        "M122-delegation-hides-partial-kb-search-failure",
        "framework/knowledge/delegated_retrieval.py",
        '    if results is not None and results["search_metadata"].get("errors"):\n',
        "    if False:\n",
        "A delegated agent receives incomplete knowledge without knowing a selected KB search failed.",
        (
            "tests/integration/agents/test_chat_context_injection.py::"
            "test_partial_kb_search_failure_reaches_chat_and_delegated_prompts[True]",
        ),
        requires_database=True,
    ),
    Mutation(
        "M94-private-candidate-writes-public-artifacts",
        "framework/artifacts/writer.py",
        "    if scope is None or not scope.writes_drafts:\n",
        "    if scope is None or not scope.delegated:\n",
        "A root candidate becomes public before its response check accepts it, reproducing the historical authoring "
        "policy.",
        (
            "tests/integration/test_agent_guardrail_turns.py::"
            "test_artifact_writes_remain_private_until_accepted[False-pending-rejected-new]",
        ),
        requires_database=True,
    ),
    Mutation(
        "M95-accepted-candidate-never-publishes-artifacts",
        "framework/agents/turn_response.py",
        "        if not turn_result.artifact_publications:\n",
        "        if True or not turn_result.artifact_publications:\n",
        "An accepted response points at a private artifact that the user cannot retrieve.",
        (
            "tests/integration/test_agent_guardrail_turns.py::"
            "test_artifact_writes_remain_private_until_accepted[False-settled-accepted-new]",
        ),
        requires_database=True,
    ),
    Mutation(
        "M91-rejected-artifact-aborts-remaining-cleanup",
        "framework/artifacts/writer.py",
        "(OSError, DBAPIError, SQLAlchemyTimeoutError)",
        "(DBAPIError, SQLAlchemyTimeoutError)",
        "A database I/O failure leaves later rejected artifacts actionable because cleanup stops at the failed row.",
        (
            "tests/integration/test_rejected_artifact_cleanup.py::"
            "test_rejected_artifact_cleanup_continues_after_database_io_failure[OSError-UPDATE]",
        ),
        requires_database=True,
        function="ArtifactWriter.supersede_streamed_artifacts",
        failure="builtins.OSError: rejected-artifact database I/O interrupted",
    ),
    Mutation(
        "M92-rejected-artifact-swallows-cancellation",
        "framework/artifacts/writer.py",
        "(OSError, DBAPIError, SQLAlchemyTimeoutError)",
        "(BaseException,)",
        "Rejected artifact cleanup ignores an operation cancellation and continues changing later rows.",
        (
            "tests/integration/test_rejected_artifact_cleanup.py::"
            "test_rejected_artifact_cleanup_propagates_cancellation[operation]",
        ),
        requires_database=True,
        function="ArtifactWriter.supersede_streamed_artifacts",
    ),
    Mutation(
        "M103-oauth-refresh-ownership-through-commit",
        "framework/mcp/token_refresh.py",
        "        await acquire_locks(active, [oauth_refresh_lock_key(credential)])\n",
        "",
        "Removing transaction ownership permits duplicate token rotation; "
        "the late invalid_grant disables the freshly saved credential.",
        (
            "tests/integration/test_oauth_refresh_ownership.py::"
            "test_refresh_transaction_keeps_rotation_owned_through_commit",
        ),
        requires_database=True,
    ),
    Mutation(
        "M104-oauth-terminal-rejection-is-durable",
        "framework/mcp/token_refresh.py",
        "        except McpReauthRequiredError:\n            await active.commit()\n            raise\n",
        "        except McpReauthRequiredError:\n            raise\n",
        "A rejected OAuth grant remains active because raising the reauthorization error rolls back its status change.",
        (
            "tests/integration/test_oauth_refresh_ownership.py::"
            "test_owned_refresh_transaction_persists_only_terminal_rejection",
        ),
        requires_database=True,
    ),
    Mutation(
        "M59-a2mdx-runtime-selection",
        "framework/artifacts/a2mdx_contract.py",
        'not any(option["value"] == value for option in attributes["options"])',
        "False",
        "Custom artifact content accepts selected values that are absent from the source's allowed options.",
        (
            "tests/unit/framework/test_custom_artifact_renderer.py::"
            "test_core_tag_runtime_validation_checks_dynamic_choice_membership",
        ),
    ),
    Mutation(
        "M55-kb-search-funding-context",
        "app/endpoints/knowledge_bases/search.py",
        "with budget_context_scope(current_user.runtime_budget_context):\n"
        "            async with asyncio.timeout(TimeoutConfig().get_timeout(1)):",
        "with budget_context_scope(None):\n            async with asyncio.timeout(TimeoutConfig().get_timeout(1)):",
        "Search Preview embeds queries against the generic auth funder rather than the verified selected funder.",
        ("tests/unit/endpoints/test_kb_search_budget_context.py",),
    ),
    Mutation(
        "M56-multi-kb-search-funding-context",
        "app/endpoints/knowledge_bases/search.py",
        "with budget_context_scope(current_user.runtime_budget_context):\n"
        "            async with asyncio.timeout(TimeoutConfig().get_timeout(len(knowledge_bases))):",
        "with budget_context_scope(None):\n"
        "            async with asyncio.timeout(TimeoutConfig().get_timeout(len(knowledge_bases))):",
        "Concurrent multi-KB search loses the resolved funding identity at its embedding and rewrite boundary.",
        ("tests/unit/endpoints/test_kb_search_budget_context.py",),
    ),
    Mutation(
        "M57-background-title-funding-context",
        "app/conversations/conversation_title_generation.py",
        "with budget_context_scope(budget_context):\n"
        "                title = await title_service.generate_title(\n"
        "                    seed_message,",
        "with budget_context_scope(None):\n"
        "                title = await title_service.generate_title(\n"
        "                    seed_message,",
        "Background conversation titles fall back to the authentication funder after the chat task handoff.",
        ("tests/unit/endpoints/test_title_budget_context.py",),
    ),
    Mutation(
        "M54-budget-template-digest-readiness",
        "framework/budget/initialization_status.py",
        "fence.cap_usd != cap",
        'fence.cap_usd != cap or fence.policy_digest != row["document_digest"]',
        "Completed cap edits are falsely reported unavailable when transition and template digests differ.",
        (
            "tests/integration/test_budget_initialization_status.py::"
            "test_completed_template_cap_edit_uses_transition_fence_not_document_digest",
        ),
        requires_database=True,
    ),
    Mutation(
        "M51-budget-worker-policy-initialization",
        "framework/workers/funder_recovery_worker.py",
        "await initialize_budget_policies_in_session(session, snapshot_budget_policy_defaults())",
        "pass  # Mutant: leave registered extension policies absent",
        "Existing tenants cannot enroll when their extension policy was never persisted.",
        (
            "tests/integration/test_funder_initial_reconciliation.py::"
            "test_worker_initializes_missing_registered_policy_before_enrollment",
        ),
        requires_database=True,
    ),
    Mutation(
        "M52-budget-readiness-without-redis",
        "framework/budget/initialization_status.py",
        "except (AuthorityUnavailable, OSError, TimeoutError):\n"
        '        return outcome("present", state, "live_unavailable", "unavailable")',
        "except (AuthorityUnavailable, OSError, TimeoutError):\n"
        '        return outcome("present", state, "ready", "verified")',
        "An active database row is falsely reported ready after Redis authority loss.",
        (
            "tests/integration/test_budget_initialization_status.py::"
            "test_ready_requires_compatible_durable_and_live_authority[digest]",
            "tests/integration/test_budget_initialization_status.py::"
            "test_ready_requires_compatible_durable_and_live_authority[redis]",
        ),
        requires_database=True,
    ),
    Mutation(
        "M84-interrupted-provider-close",
        "framework/llm/provider_stream.py",
        "await await_cancellation_safe(finish_close())",
        "await finish_close()",
        "Cancellation releases the LLM slot while the provider connection is still open.",
        ("tests/component/llm/test_provider_stream_close.py",),
        function="_close_async_resource",
    ),
    Mutation(
        "M85-provider-close-swallows-cancellation",
        "framework/llm/provider_stream.py",
        "    await await_cancellation_safe(finish_close())\n",
        "    with contextlib.suppress(asyncio.CancelledError):\n"
        "        await await_cancellation_safe(finish_close())\n",
        "Provider cleanup finishes but the caller's cancellation is lost, so a cancelled turn keeps running.",
        ("tests/component/llm/test_provider_stream_close.py",),
    ),
    Mutation(
        "M80-closed-provider-client",
        "framework/llm/http_client.py",
        'pool.client is not None and not getattr(pool.client, "is_closed", False)',
        "pool.client is not None",
        "After the OpenAI SDK closes the shared pool, every later provider request fails on the dead client.",
        (
            "tests/component/llm/test_http_transport.py::test_pool_closed_by_the_openai_sdk_is_replaced_before_the_next_request",
        ),
        failure="builtins.RuntimeError: Cannot send a request, as the client has been closed.",
    ),
    Mutation(
        "M1-connection-reuse",
        "framework/llm/http_client.py",
        "keepalive_expiry=_DEFAULT_KEEPALIVE_EXPIRY,",
        "keepalive_expiry=0.0,",
        "Connection reuse disabled: every LLM call pays a fresh TCP+TLS handshake.",
        ("tests/component/llm/test_http_transport.py::test_chat_and_responses_paths_share_one_negotiated_connection",),
    ),
    Mutation(
        "M2-reasoning-effort",
        "framework/llm/model_registry.py",
        'DEFAULT_REASONING_EFFORT: ReasoningEffortValue = "low"',
        'DEFAULT_REASONING_EFFORT: ReasoningEffortValue = "high"',
        "Every turn jumps to high reasoning: large TTFT and cost regression.",
        ("tests/unit/framework/test_model_registry.py",),
    ),
    Mutation(
        "M3-prompt-cache-off",
        "framework/llm/_prompt_cache.py",
        '"text": content,\n                "cache_control": _cache_control_marker(ttl),',
        '"text": content,\n                "cache_control": None,',
        "Anthropic prompt caching disabled: full prefill on every call.",
        ("tests/component/llm/test_anthropic_cache_ttl.py",),
        failure="builtins.ValueError",
    ),
    Mutation(
        "M4-ttft-overwrite",
        "framework/agents/turn_diagnostics.py",
        'if "first_llm_first_chunk_seconds" not in context.custom_metrics:',
        "if True:",
        "TTFT overwritten by each model turn, so a multi-turn run reports its last hop's latency as the user's wait.",
        ("tests/unit/framework/test_agent_final_metrics_nonblocking.py",),
    ),
    Mutation(
        "M5-latency-stage-collision",
        "framework/agents/latency_stages.py",
        'stages[f"{prefix}.{name}"] = duration_ms',
        "stages[name] = duration_ms",
        "Stage names lose their prefix, so chat_preparation.total and "
        "outbox.enqueue.total silently overwrite each other.",
        ("tests/unit/framework/test_agent_final_metrics_nonblocking.py",),
    ),
    Mutation(
        "M6-metrics-always-success",
        "framework/execution/executable.py",
        "finalize_metrics(success=state.success,",
        "finalize_metrics(success=True,",
        "Every run records success=True: failures vanish from metrics and alerting.",
        ("tests/unit/framework/test_execution_metrics_single_row.py",),
    ),
    Mutation(
        "M7-drop-request-stamp",
        "app/agent_chat_execution.py",
        "request_started_at=(\n"
        "            http_request.scope.get(REQUEST_RECEIVED_AT_SCOPE_KEY) if http_request is not None else None\n"
        "        ),",
        "request_started_at=None,",
        "End-to-end TTFT silently stops being recorded for every chat request.",
        ("tests/unit/endpoints/test_chat_ttft_plumbing.py",),
    ),
    Mutation(
        "M8-http2-off",
        "framework/llm/http_client.py",
        "def http2_available() -> bool:",
        "def http2_available() -> bool:\n    return False",
        "HTTP/2 multiplexing silently off for every provider call.",
        ("tests/component/llm/test_http_transport.py::test_chat_and_responses_paths_share_one_negotiated_connection",),
    ),
    Mutation(
        "M9-stale-summary-hides-uncovered-history",
        "framework/agents/conversation_memory.py",
        "self.existing_covered_count >= self.target_covered_count",
        "True",
        "A stale checkpoint resumes the turn before the summary covers its missing history.",
        (
            "tests/unit/framework/test_conversation_memory_manager.py::"
            "test_compaction_waits_for_complete_coverage_in_the_same_turn[True]",
        ),
        failure="builtins.TimeoutError",
    ),
    Mutation(
        "M10-unknown-window-uncapped",
        "framework/llm/memory_config.py",
        "window = UNKNOWN_MODEL_CONTEXT_WINDOW_TOKENS",
        "window = 10**9",
        "An unregistered model bypasses the conservative window and can send an unbounded history to its provider.",
        (
            "tests/component/agents/test_agent_chat_context_budget.py::"
            "test_context_guard_fits_output_limit_for_an_unknown_context_window",
        ),
    ),
    Mutation(
        "M11-history-delete-invalidation",
        "framework/workers/outbox_handlers.py",
        "await history_rebuilder.invalidate_history_caches(conversation_id)",
        "pass",
        "Deleted conversations retain root and sub-agent history snapshots in Redis and worker-local caches.",
        (
            "tests/integration/test_catalog_bulk_and_deletion.py::"
            "test_experiment_deletion_commits_children_parent_and_cleanup_together[False]",
        ),
        requires_database=True,
    ),
    Mutation(
        "M12-sub-agent-history-delete-invalidation",
        "framework/conversations/history_rebuilder.py",
        'await _sub_agent_history_cache.delete_prefix(f"{tenant_id}:{conversation_id}:sub-agent:")',
        "return",
        "Deleted conversations retain scoped sub-agent history snapshots in Redis and worker-local caches.",
        ("tests/unit/framework/test_history_cache_migration.py",),
    ),
    Mutation(
        "M13-cached-summary-eviction",
        "framework/agents/hydration_retention.py",
        "if isinstance(message.get(CACHED_TOOL_RESULT_KEY), dict) and message[CACHED_TOOL_RESULT_KEY]:\n"
        "            continue",
        "if False:\n            continue",
        "Cached-tool summaries lose their durable cache reference after the next user turn.",
        (
            "tests/unit/framework/test_hydration_retention_build_stub.py",
            "tests/unit/framework/test_history_cache_migration.py",
        ),
    ),
    Mutation(
        "M14-artifact-ids-eviction",
        "framework/agents/hydration_retention.py",
        '{**message, "content": _build_stub(message["name"], message["tool_call_id"], artifact_ids=artifact_ids)}',
        '{**message, "content": _build_stub(message["name"], message["tool_call_id"])}',
        "Eviction stubs silently drop server-validated artifact references from tool results.",
        ("tests/unit/framework/test_hydration_retention_build_stub.py",),
        function="_stubbed",
    ),
    # M15: one contract -- a history cache key without a tenant must fail closed
    # rather than fall back to a shared empty namespace -- over the two key
    # builders that implement it. Written once, applied to each: a gate entry
    # has to mutate one place at a time to prove that place is covered, but the
    # impact and the reasoning are the same sentence for both.
    *(
        Mutation(
            f"M15-tenant-fail-open[{scope}]",
            "framework/conversations/history_rebuilder.py",
            f"        return None\n    return {tenanted_key}",
            f"        return {untenanted_key}\n    return {tenanted_key}",
            f"{label} snapshots without a tenant use a shared empty namespace and can leak across tenants.",
            (f"tests/unit/framework/test_history_cache_migration.py::{test_name}",),
        )
        for scope, label, tenanted_key, untenanted_key, test_name in (
            (
                "root",
                "History",
                'f"{tenant_id}:{conversation_id}"',
                'f":{conversation_id}"',
                "test_rebuild_without_tenant_skips_root_history_cache",
            ),
            (
                "sub_agent",
                "Sub-agent",
                'f"{tenant_id}:{conversation_id}:sub-agent:{tool_name}:struct:{structural_version}"',
                'f":{conversation_id}:sub-agent:{tool_name}:struct:{structural_version}"',
                "test_sub_agent_history_without_tenant_skips_cache",
            ),
        )
    ),
    Mutation(
        "M18-guard-skips-remeasure",
        "framework/agents/model_stream.py",
        "self.history_compacted = True\n            await self._compact_history()\n"
        "            projected_tokens = await _fit_attachments()\n"
        "            if projected_tokens <= available_tokens:",
        "self.history_compacted = True\n            await self._compact_history()\n"
        "            projected_tokens = await _fit_attachments()\n            if True:",
        "The outbound guard trusts compaction instead of re-measuring, so a request that is still over "
        "the provider window is dispatched anyway and fails at the provider.",
        (
            "tests/component/agents/test_agent_chat_context_budget.py::"
            "test_context_guard_raises_when_compaction_cannot_fit_the_request",
        ),
    ),
    Mutation(
        "M19-steering-trailing-only",
        "framework/llm/_prompt_cache.py",
        "        if message.get(ACTIVE_TURN_RUNTIME_CONTEXT_KEY) is True:\n            continue",
        "        if message.get(ACTIVE_TURN_RUNTIME_CONTEXT_KEY) is True and index == len(messages) - 1:\n"
        "            continue",
        "Marked active-turn steering is exempt only while trailing, so any mid-run user continuation "
        "after it kills the turn on every Anthropic model.",
        (
            "tests/unit/framework/test_agent_static_helpers.py::"
            "test_active_turn_steering_survives_injected_user_continuation",
        ),
        failure="builtins.NameError",
    ),
    Mutation(
        "M20-output-limit-unfitted",
        "framework/llm/memory_config.py",
        "        return min(requested, policy_limit_tokens // 2)",
        "        return requested",
        "An output limit larger than half the compaction limit yields a negative input budget, so every "
        "call on an unregistered model fails the guard before it is sent.",
        (
            "tests/component/agents/test_agent_chat_context_budget.py::"
            "test_context_guard_fits_output_limit_for_an_unknown_context_window",
        ),
        failure="framework.agents.conversation_memory.OutboundContextBudgetExceeded",
    ),
    Mutation(
        "M21-structural-bump-suppression",
        "framework/conversation_part_store.py",
        "            structural_bump = bump_structural_version or canonical_replay_change",
        "            structural_bump = True",
        "Every terminal stream checkpoint invalidates the structural history snapshot, so a lifecycle-only "
        "status write forces a full history rebuild on the next request.",
        (
            "tests/unit/framework/test_postgresql_part_insert_bumps_parent.py::"
            "test_terminal_stream_checkpoint_keeps_structural_version_when_content_is_unchanged",
        ),
    ),
    Mutation(
        "M22-reasoning-provenance-fence",
        "framework/llm/reasoning.py",
        '        or provenance.get("model") != target_model\n',
        "        or False\n",
        "Reasoning artifacts stored under a different model replay into the current one, which the provider "
        "rejects as an invalid signature or ciphertext.",
        (
            "tests/component/llm/test_litellm_service_core.py::"
            "test_chat_boundary_fences_persisted_anthropic_thinking_blocks",
        ),
    ),
    Mutation(
        "M24-sent-at-anchor-wall-clock",
        "framework/conversations/history_rebuilder.py",
        "started_at.replace(microsecond=0)",
        "datetime.now(timezone.utc).replace(microsecond=0)",
        "The shared user-turn stamp renders the wall clock instead of the part's immutable started_at, so every "
        "user message in the history changes bytes on every request and no conversation ever reads a cached prefix.",
        # The prefix-stability matrix is the canonical owner of this contract
        # and catches the mutation two independent ways, so both are listed:
        # scenario 1 compares consecutive requests and sees the anchor move,
        # scenario 11 substitutes a sentinel clock and sees its digits render.
        (
            "tests/component/context/test_prefix_stability_matrix.py::"
            "test_scenario_1_user_anchors_derive_from_the_persisted_send_time",
            "tests/component/context/test_prefix_stability_matrix.py::"
            "test_scenario_11_no_rendered_byte_comes_from_a_wall_clock",
        ),
        function="stamp_user_message",
    ),
    # M25-M28 are the money paths. Their failure mode is not a slow request or
    # a lost cache -- it is a wrong number on an invoice, in a direction the
    # tenant either overpays or AgentFlow eats. Each mutation below is a bug
    # that would ship silently: no exception, no log, just a different total.
    Mutation(
        "M25-estimated-charge-settled-as-known",
        "framework/llm/billing/usage_recording.py",
        "provider_dispatch_attempt is not None and isinstance(execution_charge, ExecutionCharge) "
        'and execution_charge.source == "estimated_ceiling"',
        "False",
        "A paid provider call without an exact price settles an estimated ceiling as a known charge "
        "instead of retaining the unknown outcome and its funding hold.",
        (
            "tests/component/llm/test_litellm_service_core.py::"
            "test_non_stream_paid_call_without_an_exact_price_retains_unknown_dispatch_and_returns",
        ),
        function="record_llm_usage_event",
    ),
    Mutation(
        "M27-charge-digest-not-fenced",
        "framework/llm/billing/llm_usage_writer.py",
        'existing["charge_digest"] != expected_charge_digest',
        "False",
        "A usage_event_key already bound to one priced charge silently accepts a retry carrying a "
        "different charge, so a replay can rewrite what the tenant was billed for.",
        ("tests/unit/framework/billing/test_llm_usage_writer.py",),
    ),
    Mutation(
        "M28-month-spend-counter-narrow",
        "agentflow_core/migrations/versions/0211_exact_provider_cost_precision.py",
        '    ("tenant_month_spend", "total_cost_usd", 20, 8),\n',
        "",
        "The month-spend counter stays NUMERIC(20, 8) while the ledger it copies goes unconstrained, so "
        "PostgreSQL rounds every exact provider receipt on the way into the counter and the two disagree.",
        (
            "tests/unit/framework/test_exact_provider_cost_precision_migration.py::"
            "test_the_month_spend_counter_is_widened_with_the_ledger_it_copies",
        ),
    ),
    Mutation(
        "M29-sleep-time-event-admission",
        "framework/memory/sleep_time.py",
        "def _schedule_maintenance(run: _MaintenanceRun) -> None:\n    if not sleep_time_enabled(run.tenant_id):\n"
        "        return\n",
        "def _schedule_maintenance(run: _MaintenanceRun) -> None:\n",
        "Paused or pricing-blocked tenants continue enqueueing maintenance on every event.",
        (
            "tests/unit/framework/test_memory_sleep_time.py::"
            "test_containment_stops_event_and_queued_work_without_consuming_progress",
        ),
    ),
    Mutation(
        "M30-sleep-time-pricing-preflight",
        "framework/memory/sleep_time.py",
        "        await validate_memory_embedding_pricing(run.tenant_id)",
        "        pass",
        "Missing embedding prices amplify into paid memory and Wiki calls before the dependency is checked.",
        (
            "tests/unit/framework/test_memory_sleep_time.py::"
            "test_missing_pricing_blocks_tenant_without_paid_wiki_or_continuation[preflight]",
        ),
    ),
    Mutation(
        "M32-sleep-time-between-stage-pause",
        "framework/memory/sleep_time.py",
        "return settings.AGENTFLOW_SLEEP_TIME_ENABLED and tenant_id not in _local.pricing_blocked_tenants",
        "return tenant_id not in _local.pricing_blocked_tenants",
        "An admitted memory call starts additional paid Wiki work after maintenance is paused.",
        (
            "tests/unit/framework/test_memory_sleep_time.py::"
            "test_pause_allows_started_memory_to_settle_but_prevents_next_wiki_call",
        ),
    ),
    Mutation(
        "M34-durable-claim-single-owner",
        "framework/maintenance_progress.py",
        "AND p.claim_token IS NULL",
        "",
        "Competing or restarted workers repeat a paid maintenance operation.",
        (
            "tests/integration/test_maintenance_progress.py::test_duplicate_claims_and_stale_completion_preserve_independent_cursors",
            "tests/integration/test_maintenance_progress.py::test_crash_boundaries_do_not_automatically_repeat_paid_work",
        ),
        requires_database=True,
    ),
    Mutation(
        "M35-durable-completion-token-fence",
        "framework/maintenance_progress.py",
        "WHERE p.conversation_id = :conversation AND p.operation = :operation\n"
        "                  AND p.claim_token = :token AND p.completed_seq = :after_seq",
        "WHERE p.conversation_id = :conversation AND p.operation = :operation\n"
        "                  AND p.completed_seq = :after_seq",
        "A stale worker can complete another worker's claim.",
        (
            "tests/integration/test_maintenance_progress.py::test_duplicate_claims_and_stale_completion_preserve_independent_cursors",
        ),
        requires_database=True,
    ),
    Mutation(
        "M36-independent-wiki-progress",
        "framework/memory/sleep_time.py",
        "        run.conversation_id,\n        run.user_id,\n        operation,\n"
        "        allow_fresh_owner_activity=run.fresh_owner_activity,",
        '        run.conversation_id,\n        run.user_id,\n        "memory",\n'
        "        allow_fresh_owner_activity=run.fresh_owner_activity,",
        "Memory failure suppresses or replays independent Wiki work.",
        ("tests/integration/test_maintenance_progress.py::test_recovery_does_not_repay_wiki_when_memory_failed",),
        requires_database=True,
    ),
    Mutation(
        "M37-reviewed-source-fence",
        "framework/maintenance_progress.py",
        "            if review_fingerprint([dict(row) for row in source.mappings()]) != claim.review_digest:\n"
        "                return False\n",
        "",
        "Source edited after review is incorrectly recorded as completed.",
        (
            "tests/integration/test_maintenance_progress.py::test_new_content_remains_pending_and_structural_edits_fence_completion",
        ),
        requires_database=True,
    ),
    Mutation(
        "M38-historical-enrollment-boundary",
        "framework/maintenance_progress.py",
        "MIN(part.seq) FILTER (WHERE part.started_at >= e.eligible_since) - 1,",
        "MIN(part.seq) - 1,",
        "Migration silently enrolls historical conversations for paid replay.",
        (
            "tests/integration/test_maintenance_progress.py::"
            "test_pre_epoch_history_enrolls_at_the_boundary_without_replaying_it",
        ),
        requires_database=True,
    ),
    Mutation(
        "M39-streaming-progress-boundary",
        "framework/memory/sleep_time.py",
        '        if part.status == "streaming":\n            break\n',
        "",
        "A streaming part and later content are retired before review.",
        ("tests/unit/framework/test_memory_sleep_time.py::test_streaming_content_is_not_checkpointed_or_skipped_over",),
    ),
    Mutation(
        "M40-empty-wiki-response-is-not-completion",
        "framework/wiki/sleep_time_curator.py",
        "                _WikiCreate,\n"
        "                max_tokens=3500,\n"
        "                on_provider_dispatch=mark_provider_dispatch_started,\n"
        "            )\n"
        '            if content_payload is None:\n                outcome("wiki_skipped_empty_response")',
        "                _WikiCreate,\n"
        "                max_tokens=3500,\n"
        "                on_provider_dispatch=mark_provider_dispatch_started,\n"
        "            )\n"
        '            if content_payload is None:\n                outcome("wiki_unchanged")',
        "A missing provider response to a wiki page creation is mistaken for a successful unchanged review.",
        (
            "tests/unit/framework/test_wiki_sleep_time_curator.py::"
            "test_empty_content_response_is_not_completed_as_unchanged[create]",
        ),
    ),
    Mutation(
        "M40b-empty-wiki-update-response-is-not-completion",
        "framework/wiki/sleep_time_curator.py",
        "                _WikiUpdate,\n"
        "                max_tokens=3500,\n"
        "                on_provider_dispatch=mark_provider_dispatch_started,\n"
        "            )\n"
        '            if content_payload is None:\n                outcome("wiki_skipped_empty_response")',
        "                _WikiUpdate,\n"
        "                max_tokens=3500,\n"
        "                on_provider_dispatch=mark_provider_dispatch_started,\n"
        "            )\n"
        '            if content_payload is None:\n                outcome("wiki_unchanged")',
        "A missing provider response to a wiki page update is mistaken for a successful unchanged review.",
        (
            "tests/unit/framework/test_wiki_sleep_time_curator.py::"
            "test_empty_content_response_is_not_completed_as_unchanged[update]",
        ),
    ),
    Mutation(
        "M41-maintenance-cancellation-before-dispatch",
        "framework/memory/sleep_time.py",
        "    except asyncio.CancelledError:\n"
        "        if not attempt.provider_dispatched:\n"
        '            await abandon_maintenance_safely(claim, outcome="cancelled_before_dispatch")\n'
        "        raise\n",
        "    except asyncio.CancelledError:\n        raise\n",
        "Shutdown before provider dispatch permanently strands a maintenance claim.",
        ("tests/integration/test_maintenance_progress.py::test_cancellation_before_provider_dispatch_releases_claim",),
        requires_database=True,
    ),
    Mutation(
        "M42-maintenance-new-turn-wakeup",
        "framework/memory/sleep_time.py",
        "    if advanced and (has_more or await _has_claimable_work(run)):\n",
        "    if advanced and has_more:\n",
        "A newer turn loses its only maintenance wake-up behind an in-flight claim.",
        ("tests/integration/test_maintenance_progress.py::test_new_turn_wakeup_survives_an_in_flight_claim",),
        requires_database=True,
    ),
    Mutation(
        "M43-maintenance-enrollment-utc",
        "agentflow_core/migrations/versions/0462_conversation_timestamptz.py",
        '    _clock_defaults("clock_timestamp()")\n',
        "    _clock_defaults(\"(clock_timestamp() AT TIME ZONE 'UTC')\")\n",
        "A non-UTC database session shifts the historical enrollment boundary.",
        ("tests/integration/test_maintenance_progress.py::test_part_and_enrollment_epoch_defaults_share_utc_clock",),
        requires_database=True,
    ),
    Mutation(
        "M45-maintenance-claim-acquisition-cleanup",
        "framework/maintenance_progress.py",
        '                await abandon_maintenance_safely(claim, outcome="claim_acquisition_interrupted")',
        "                pass",
        "Cancellation or an error after claim commit strands a claim before the caller receives its token.",
        (
            "tests/integration/test_maintenance_progress.py::"
            "test_claim_acquisition_interruption_after_commit_releases_claim",
        ),
        requires_database=True,
    ),
    Mutation(
        "M46-maintenance-abandonment-cancellation-shield",
        "framework/maintenance_progress.py",
        "    return await await_cancellation_safe(abandon_maintenance(claim, outcome=outcome))",
        "    return await abandon_maintenance(claim, outcome=outcome)",
        "A second cancellation interrupts token-fenced abandonment and permanently strands pre-dispatch work.",
        (
            "tests/integration/test_maintenance_progress.py::"
            "test_second_cancellation_cannot_interrupt_pre_dispatch_abandonment",
        ),
        requires_database=True,
    ),
    Mutation(
        "M47-maintenance-post-provider-disabled-retention",
        "framework/memory/sleep_time.py",
        '    if disposition == "disabled":\n'
        "        if attempt.provider_dispatched:\n"
        '            attempt.report("needs_reconciliation", level=logging.WARNING)\n'
        "        else:\n"
        "            await abandon_maintenance_safely(claim, outcome=outcome)\n",
        '    if disposition == "disabled":\n        await abandon_maintenance_safely(claim, outcome=outcome)\n',
        "A post-dispatch disabled outcome is released and can replay a paid provider attempt.",
        ("tests/integration/test_maintenance_progress.py::test_post_provider_disabled_outcome_retains_claim",),
        requires_database=True,
    ),
    Mutation(
        "M48-wiki-missing-pricing-propagation",
        "framework/wiki/sleep_time_curator.py",
        "    except ModelPricingMissingError:\n        raise\n",
        "    except ModelPricingMissingError as e:\n"
        '        outcome("wiki_skipped_error", level=logging.WARNING, error=repr(str(e)))\n',
        "Wiki swallows missing pricing, bypassing the tenant circuit breaker and allowing repeated preflight work.",
        (
            "tests/integration/test_maintenance_progress.py::"
            "test_wiki_missing_pricing_reaches_outer_circuit_and_releases_no_dispatch_claim",
        ),
        requires_database=True,
    ),
    Mutation(
        "M49-maintenance-dispatch-flag-threading",
        "framework/memory/sleep_time.py",
        "    user_archival, agent_archival = await _select_archival_candidates(\n"
        "        user_id,\n"
        "        conversation_text,\n"
        "        agent_id=agent_id,\n"
        "        on_provider_dispatch=on_provider_dispatch,\n",
        "    user_archival, agent_archival = await _select_archival_candidates(\n"
        "        user_id,\n"
        "        conversation_text,\n"
        "        agent_id=agent_id,\n"
        "        on_provider_dispatch=lambda: None,\n",
        "The paid archival embedding no longer arms the dispatch flag, so a later failure or cancellation "
        "releases a claim whose provider call was already charged and a retry pays for it twice.",
        (
            "tests/unit/framework/test_maintenance_claim_evidence.py::"
            "test_only_a_failure_before_the_first_paid_call_hands_its_claim_back",
        ),
    ),
    Mutation(
        "M50-maintenance-freeze-precedes-spend",
        "framework/memory/sleep_time.py",
        "        claim = await prepare_maintenance(claim, reviewed_parts=review_parts)\n"
        "        await review(run, db, claim, conversation_text, attempt)\n",
        "        await _select_archival_candidates(\n"
        "            run.user_id,\n"
        "            conversation_text,\n"
        "            agent_id=None,\n"
        "            on_provider_dispatch=attempt.mark_provider_dispatched,\n"
        "        )\n"
        "        claim = await prepare_maintenance(claim, reviewed_parts=review_parts)\n"
        "        await review(run, db, claim, conversation_text, attempt)\n",
        "A paid embedding dispatches before the review digest is frozen, so a NULL digest under a live claim "
        "no longer proves nothing was billed and reconciliation releases claims that already spent.",
        (
            "tests/unit/framework/test_maintenance_claim_evidence.py::"
            "test_no_paid_provider_call_is_dispatched_before_the_review_digest_is_frozen",
        ),
    ),
    Mutation(
        "M81-inline-document-parse",
        "framework/knowledge/sources/html_text.py",
        'await read_native_document("knowledge_html", file_path)',
        '(extract_html_text(BeautifulSoup(open(file_path, encoding="utf-8").read(), "html.parser"), '
        "full_document=True), {})",
        "HTML parsing runs inside the request event loop instead of its resource-bounded child process.",
        (
            "tests/component/knowledge/test_sync_parse_offload.py::test_html_source_parses_the_complete_document_off_loop",
        ),
        function="read_html",
        failure="builtins.NameError",
    ),
    Mutation(
        "M82-inline-attachment-tokenizer",
        "framework/attachments/ingestion.py",
        "return await asyncio.to_thread(count_local_tokens, model=_TOKEN_COUNT_MODEL, text=text)",
        "await asyncio.sleep(0)\n        return count_local_tokens(model=_TOKEN_COUNT_MODEL, text=text)",
        "Attachment token counting yields once, then blocks the request event loop before context admission.",
        ("tests/component/knowledge/test_sync_parse_offload.py::test_count_attachment_tokens_runs_in_thread",),
        failure="framework.attachments.ingestion.AttachmentTokenCountError",
    ),
    Mutation(
        "M83-powerpoint-worker-honors-package-limit",
        "framework/knowledge/sources/pptx.py",
        "package_max_bytes=slide_package.MAX_PACKAGE_BYTES",
        "package_max_bytes=1024**3",
        "The isolated PowerPoint reader ignores the package limit selected before worker dispatch.",
        (
            "tests/unit/framework/test_powerpoint_attachments.py::test_native_powerpoint_rejects_unsafe_archive_before_decompression[expanded_size]",
        ),
    ),
    Mutation(
        "M51-attachment-preview-row-bound",
        "framework/document_parsing/text_readers.py",
        "    chunk, truncated_by_bytes = _read_bounded_preview_chunk(file_path)\n"
        "    df = pd.read_csv(io.BytesIO(chunk), nrows=MAX_PREVIEW_ROWS + 1)\n",
        "    truncated_by_bytes = False\n    df = pd.read_csv(file_path, nrows=MAX_PREVIEW_ROWS + 1)\n",
        "A CSV preview is bounded by rows again, so a file with no row boundary is read whole, rendered into "
        "a padded table several times its size, and tokenized inside the upload request.",
        ("tests/unit/framework/test_attachment_parsers.py::test_csv_preview_bounds_a_file_with_no_row_boundary",),
    ),
    Mutation(
        "M52-attachment-preview-truncation-flag",
        "framework/document_parsing/text_readers.py",
        "        truncated_by_bytes or len(df) > MAX_PREVIEW_ROWS or len(raw_text) > MAX_TEXT_LENGTH,",
        "        len(df) > MAX_PREVIEW_ROWS,",
        "A preview cut short by the byte bound reports itself complete, so the agent treats a fraction of a "
        "large file as the whole of it and the UI offers no truncation affordance.",
        ("tests/unit/framework/test_attachment_parsers.py::test_csv_preview_bounds_a_file_with_no_row_boundary",),
        failure="builtins.KeyError: 'content_preview_truncated'",
    ),
    Mutation(
        "M53-attachment-tokenizer-guard",
        "framework/attachments/ingestion.py",
        "        if isinstance(parsed_text, str) and len(parsed_text) > MAX_TOKENIZER_INPUT_CHARS:",
        "        if False:",
        "The backstop behind the parsers' preview bounds is gone, so any parser that loses its bound hands an "
        "unbounded string to a CPU-bound tokenizer on the request path.",
        (
            "tests/unit/framework/test_attachment_ingestion_contracts.py::"
            "test_ingest_file_estimates_instead_of_tokenizing_an_unbounded_preview",
        ),
    ),
    Mutation(
        "M54-attachment-excerpt-whole-text-normalization",
        "framework/attachments/ingestion.py",
        '    normalized = _normalize_excerpt_prefix(str(text or ""))\n',
        '    normalized = " ".join(str(text or "").split())\n',
        "Every upload normalizes its whole parsed preview to keep a 280-character hover excerpt, allocating "
        "about eleven times the preview's size in memory for ordinary text.",
        (
            "tests/unit/framework/test_attachment_ingestion_contracts.py::test_build_attachment_excerpt_walks_only_the_prefix_it_can_use",
        ),
    ),
    Mutation(
        "M55-rejected-memory-response-releases-claim",
        "framework/memory/sleep_time.py",
        '    if disposition == "rejected":\n'
        "        if not await finish_maintenance(claim, completed_seq=None, outcome=outcome):\n"
        '            attempt.report("needs_reconciliation", level=logging.WARNING)\n',
        '    if disposition == "rejected":\n        attempt.report("needs_reconciliation", level=logging.WARNING)\n',
        "One rejected model response keeps the memory claim held forever, so that conversation is never "
        "reviewed for memory again.",
        (
            "tests/integration/test_maintenance_progress.py::"
            "test_rejected_model_response_is_retried_after_backoff_and_then_completes",
            "tests/integration/test_maintenance_progress.py::"
            "test_repeatedly_rejected_model_response_suspends_with_its_outcome_recorded",
        ),
        requires_database=True,
    ),
    Mutation(
        "M63-maintenance-completion-requires-application",
        "framework/maintenance_progress.py",
        "                  AND ((CAST(:seq AS bigint) IS NULL AND p.application_outcome IS NULL)\n"
        "                       OR (CAST(:seq AS bigint) IS NOT NULL AND p.application_outcome = :outcome))\n",
        "",
        "A completion caller advances past unapplied memory or Wiki work, or erases committed application evidence.",
        ("tests/integration/test_maintenance_progress.py::test_completion_requires_the_exact_durable_application",),
        requires_database=True,
    ),
    Mutation(
        "M60-validated-wiki-no-op-completes-claim",
        "framework/maintenance_progress.py",
        '        "wiki_skipped_empty_response": "no_op",\n',
        '        "wiki_skipped_empty_response": "unresolved",\n',
        "A validated wiki no-op keeps its claim for reconciliation, which can never resolve it, so wiki "
        "maintenance for that conversation stops for good.",
        (
            "tests/integration/test_maintenance_progress.py::"
            "test_validated_wiki_no_op_completes_and_only_a_real_error_keeps_the_claim[validated-no-op]",
        ),
        requires_database=True,
    ),
    Mutation(
        "M61-recovery-resumes-partitioned-conversations",
        "framework/maintenance_progress.py",
        "                    WHERE c.owner_user_id IS NOT NULL\n                      AND {_CLAIMABLE_WORK}\n",
        "                    WHERE c.owner_user_id IS NOT NULL\n"
        "                      AND c.scope_partition_key IS NULL\n"
        "                      AND {_CLAIMABLE_WORK}\n",
        "With partitioning live, a partitioned conversation whose claim was released is resumed only by new "
        "user activity, so its pending maintenance can wait indefinitely.",
        (
            "tests/integration/test_maintenance_progress.py::"
            "test_recovery_resumes_a_partitioned_conversation_only_once_partitioning_is_live",
        ),
        requires_database=True,
    ),
    Mutation(
        "M62-recovery-offers-each-conversation-once",
        "framework/maintenance_progress.py",
        "                    SELECT DISTINCT ON (c.id)\n",
        "                    SELECT\n",
        "One recovery tick schedules a conversation once per operation snapshot; the later schedule supersedes "
        "the earlier one, so the scan slot is wasted and the operation it chose may never run.",
        (
            "tests/integration/test_maintenance_progress.py::"
            "test_pending_scan_offers_a_conversation_once_under_its_least_recently_attempted_snapshot",
        ),
        requires_database=True,
    ),
)


class SuiteOutcome(Enum):
    GREEN = "green"
    CAUGHT = "caught"
    INVALID = "invalid"


_CRASH_EXCERPT_MAX_LINES = 150


def _failure_excerpt(output: str) -> str:
    """The part of a failed run that explains it.

    A crashed interpreter (segfault, abort) prints ``Fatal Python error``, the crashing thread's stack, every other
    thread's stack, then the extension module list, so its last lines name nothing. Keep the fatal header and the
    crashing thread's stack (it ends at the first blank line after ``Current thread``) instead of the tail.
    """
    lines = output.splitlines()
    fatal = next((index for index, line in enumerate(lines) if line.startswith("Fatal Python error")), None)
    if fatal is None:
        return "\n".join(lines[-12:])
    end = len(lines)
    current = next((index for index in range(fatal, len(lines)) if lines[index].startswith("Current thread")), None)
    if current is not None:
        end = next((index for index in range(current, len(lines)) if not lines[index].strip()), len(lines))
    return "\n".join(lines[fatal : min(end, fatal + _CRASH_EXCERPT_MAX_LINES)])


_CANCELLED = Event()
# Concurrent suites, each with its own sources, Redis server and session database.
_MAX_WORKERS = 4


@dataclass
class _Job:
    pid: int | None = None
    reply: dict | None = None
    started: Event = field(default_factory=Event)
    done: Event = field(default_factory=Event)


# PYTHONHASHSEED, PYTHONWARNINGS, PYTHONDEVMODE ...: what the interpreter reads before it runs any code.
_STARTUP_VARIABLE = re.compile(r"PYTHON[A-Z0-9]+")


def _kill_session(pid: int | None) -> None:
    if pid is None:
        return
    # The child may not have called setsid yet, in which case it has no group but also no children.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)
    with suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


class _ForkServer:
    """Runs ``python ...`` commands in children of ``scripts/mutation_forkserver.py``.

    The server imports the suites' third-party modules once (``preload``) and forks a child per command, so a suite
    starts like a fresh interpreter with no AgentFlow module loaded, without importing litellm, SQLAlchemy or FastAPI
    again. ``execute`` keeps the contract the gate had with a ``Popen`` per suite: the command's exit status and
    combined output, its whole session killed on timeout, interruption or exit.
    """

    def __init__(self, process: subprocess.Popen, environ: dict[str, str], directory: Path):
        self._process = process
        self._environ = environ
        self._directory = directory
        self._lock = Lock()
        self._jobs: dict[str, _Job] = {}
        self._closed = False
        self._reader = Thread(target=self._read, name="mutation-forkserver", daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            message = json.loads(line)
            job = self._jobs[message["id"]]
            if "pid" in message:
                job.pid = message["pid"]
            else:
                job.reply = message
                job.done.set()
            job.started.set()
        with self._lock:
            self._closed = True
            jobs = list(self._jobs.values())
        for job in jobs:
            job.started.set()
            job.done.set()

    def _submit(self, request: dict) -> _Job:
        if _CANCELLED.is_set():
            raise InterruptedError
        job = _Job()
        request["id"] = uuid.uuid4().hex
        with self._lock:
            if self._closed:
                raise RuntimeError(f"mutation fork server exited\n{self.log_tail()}")
            self._jobs[request["id"]] = job
            assert self._process.stdin is not None
            try:
                self._process.stdin.write(json.dumps(request) + "\n")
                self._process.stdin.flush()
            except BrokenPipeError:
                raise RuntimeError(f"mutation fork server exited\n{self.log_tail()}") from None
        return job

    def _wait(self, job: _Job, command, timeout: float, *, child: bool = True) -> dict:
        """Wait for ``job``'s reply; on timeout or interruption kill its ``child`` and wait for the server to reap it.

        Until the server reports a child's exit, the child is the server's unreaped process, so its id is still its.
        """
        deadline = time.monotonic() + timeout
        try:
            while not job.done.wait(0.2):
                if _CANCELLED.is_set():
                    raise InterruptedError
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(command, timeout)
        finally:
            if child and not job.done.is_set():
                job.started.wait()
                _kill_session(job.pid)
                job.done.wait()
        if job.reply is None:
            # The server died: its children were orphaned, not reaped, and nothing else will stop them.
            _kill_session(job.pid)
            raise RuntimeError(f"mutation fork server exited\n{self.log_tail()}")
        if "error" in job.reply:
            raise RuntimeError(job.reply["error"])
        return job.reply

    def _check_startup(self, env: dict[str, str]) -> None:
        """A child keeps the server's interpreter flags, so the variables Python reads at startup must match."""
        for key in sorted({*env, *self._environ}):
            if (
                _STARTUP_VARIABLE.fullmatch(key)
                and key not in ("PYTHONPATH", "PYTHONPYCACHEPREFIX")
                and env.get(key) != self._environ.get(key)
            ):
                raise RuntimeError(f"{key} differs from the fork server's; a forked child could not honor it")

    def execute(self, command, root, env, timeout=3600):
        """Run ``command`` (``sys.executable`` and its arguments) in ``root``; return its exit status and output."""
        if command[0] != sys.executable:
            raise ValueError(f"the fork server only runs {sys.executable}, not {command[0]}")
        self._check_startup(env)
        descriptor, log = tempfile.mkstemp(dir=self._directory, suffix=".log")
        os.close(descriptor)
        try:
            job = self._submit({"op": "run", "argv": list(command[1:]), "cwd": str(root), "env": env, "log": log})
            reply = self._wait(job, command, timeout)
            return reply["status"], Path(log).read_bytes().decode(errors="replace")
        finally:
            os.unlink(log)

    def preload(self, root, env, args) -> dict[str, str | None]:
        """Collect ``args`` in a child, then import the third-party modules it loaded into the server.

        Returns the environment changes the suites' conftest made, which the server applied before importing.
        """
        self._check_startup(env)
        out = self._directory / "discovered.json"
        log = self._directory / "discovery.log"
        started = time.monotonic()
        job = self._submit(
            {"op": "discover", "cwd": str(root), "env": env, "log": str(log), "out": str(out), "args": list(args)}
        )
        status = self._wait(job, ("discover",), 3600)["status"]
        if status != 0 or not out.exists():
            raise RuntimeError(f"collecting the suites failed (exit {status})\n{_failure_excerpt(log.read_text())}")
        discovered = json.loads(out.read_text())
        collected = time.monotonic() - started
        reply = self._wait(
            self._submit({"op": "preload", "modules": discovered["modules"], "environ": discovered["environ"]}),
            ("preload",),
            3600,
            child=False,
        )
        print(
            f"fork server discovery={collected:.3f}s preload={reply['seconds']:.3f}s "
            f"modules={reply['loaded']}/{len(discovered['modules'])}",
            flush=True,
        )
        return discovered["environ"]

    def log_tail(self) -> str:
        log = self._directory / "server.log"
        return "\n".join(log.read_text(errors="replace").splitlines()[-20:]) if log.exists() else ""

    def close(self) -> None:
        """End the server; at end of input it kills and reaps every child still running, then exits."""
        assert self._process.stdin is not None
        if self._process.returncode is not None:
            return
        with self._lock, suppress(BrokenPipeError):
            self._process.stdin.close()
        try:
            self._process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            # Busy importing. Its children are still unreaped, so their ids are still theirs to kill.
            for job in list(self._jobs.values()):
                if not job.done.is_set():
                    _kill_session(job.pid)
            _kill_session(self._process.pid)
            self._process.wait()
        self._reader.join()


@contextmanager
def _fork_server(source: Path, env: dict[str, str], directory: Path):
    """Start a fork server whose children run with ``env``, which puts its own checkout on ``PYTHONPATH``."""
    directory.mkdir()
    # The server imports nothing first-party: no checkout is on its path.
    environ = {key: value for key, value in env.items() if key != "PYTHONPATH"}
    with open(directory / "server.log", "wb") as log:
        process = subprocess.Popen(
            [sys.executable, str(source / "scripts" / "mutation_forkserver.py"), str(source)],
            cwd=directory,
            env=environ,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log,
            text=True,
            start_new_session=True,
        )
    server = _ForkServer(process, environ, directory)
    try:
        yield server
    finally:
        server.close()


def _drop(database):
    import psycopg
    from psycopg import sql
    from sqlalchemy.engine import make_url

    server = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql", database="postgres")
    with psycopg.connect(
        server.render_as_string(hide_password=False), autocommit=True, connect_timeout=10
    ) as connection:
        connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(database)))


@contextmanager
def _template(root, env, server):
    name = f"tenant-template-{uuid.uuid4().hex[:12]}"
    ready = root.parent / f"{name}.ready"
    started = time.monotonic()
    try:
        code, output = server.execute(
            [sys.executable, "-m", "tests.fixtures.session_database", "--shared-template", name, str(ready)], root, env
        )
        if code or ready.read_text() != "ok":
            raise RuntimeError(_failure_excerpt(output))
        print(f"template database={time.monotonic() - started:.3f}s", flush=True)
        yield dict(env, AGENTFLOW_TEST_SHARED_TEMPLATE=name, AGENTFLOW_TEST_SHARED_TEMPLATE_READY=str(ready))
    finally:
        ready.unlink(missing_ok=True)
        _drop(name)


@contextmanager
def _redis(env, directory):
    import socket

    import redis

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"redis://127.0.0.1:{port}"
    proc = subprocess.Popen(
        ["redis-server", "--bind", "127.0.0.1", "--port", str(port), "--save", "", "--appendonly", "no"],
        cwd=directory,
        stdout=subprocess.DEVNULL,
    )
    try:
        with redis.Redis.from_url(url, socket_timeout=1) as client:
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError("private Redis failed to start")
                try:
                    if client.info("server")["process_id"] == proc.pid:
                        break
                except redis.ConnectionError:
                    pass
                time.sleep(0.05)
            else:
                raise RuntimeError("private Redis not ready")
        yield dict(
            env, REDIS_URL=url + "/0", BUDGET_TEST_REDIS_URL=url + "/1", PROVIDER_ACCOUNTING_TEST_REDIS_URL=url + "/0"
        )
        if proc.poll() is not None:
            raise RuntimeError("private Redis exited during tests")
    finally:
        proc.kill()
        proc.wait()


@contextmanager
def _prepared_session(server, root, env, prepare_environ, directory):
    """Build this suite's session database next to its collection, in a child forked after third-party imports.

    The suite (``tests/fixtures/session_database.py``) waits for the ready file before its first test. The database
    is a copy of the disconnected template with the system catalog synced from this suite's own sources, exactly what
    the suite's own provisioning child built; this gate drops it afterwards whatever happened.
    """
    session = f"test-session-{uuid.uuid4().hex[:12]}"
    ready = directory / "session.ready"
    command = [sys.executable, "-m", "tests.fixtures.session_database", "--prepare"]
    command += [env["AGENTFLOW_TEST_SHARED_TEMPLATE"], session]

    def prepare():
        try:
            # The suite's own provisioning child inherited what its conftest set at import; so does this one.
            environ = {**env, **prepare_environ}
            code, output = server.execute(command, root, {k: v for k, v in environ.items() if v is not None})
            outcome = "ok" if code == 0 else f"failed (exit {code}):\n{_failure_excerpt(output)}"
        except InterruptedError:
            outcome = "failed: interrupted"
        except BaseException as error:  # noqa: BLE001 - reported to the suite, which then fails the gate
            outcome = f"failed: {error!r}"
        staging = ready.with_name(ready.name + ".tmp")
        staging.write_text(outcome)
        staging.replace(ready)

    thread = Thread(target=prepare, name=f"prepare-{session}")
    thread.start()
    try:
        yield dict(env, AGENTFLOW_TEST_PREPARED_SESSION=session, AGENTFLOW_TEST_PREPARED_SESSION_READY=str(ready))
    finally:
        thread.join()
        _drop(session)


def _run_suite(tests, *, root, env, label, server, mutation: Mutation | None = None, prepare_environ=None):
    with tempfile.TemporaryDirectory(dir=root.parent) as work, ExitStack() as stack:
        directory = Path(work)
        report = directory / "report"
        session = directory / "session"
        env = dict(
            env,
            TMPDIR=work,
            HOME=work,
            XDG_CACHE_HOME=work,
            CI_REPORT_DIR=work,
            MUTATION_REPORT=str(report),
            MUTATION_SESSION=str(session),
        )
        if mutation and mutation.failure:
            env["MUTATION_FAILURE"] = mutation.failure
        if mutation and mutation.nested_lease_site:
            env["MUTATION_NESTED_LEASE_SITE"] = mutation.nested_lease_site
        database = "DATABASE_URL" in env
        if database:
            # A schema edit changes the template itself. Replay the migration
            # from this mutant's private source and discard its template afterwards.
            if mutation and mutation.path.startswith("agentflow_core/migrations/"):
                env = stack.enter_context(_template(root, env, server))
            env = stack.enter_context(_redis(env, directory))
            env = stack.enter_context(_prepared_session(server, root, env, prepare_environ or {}, directory))
        start = time.monotonic()
        try:
            code, output = server.execute((*_SUITE_PREFIX, *tests), root, env)
        finally:
            if session.exists():
                name = session.read_text()
                if not re.fullmatch(r"test-session-[a-f0-9]{12}", name):
                    raise RuntimeError("invalid session database")
                _drop(name)
        end = time.monotonic()
        evidence = json.loads(report.read_text()) if report.exists() else None
        if evidence:
            python = evidence["python"]
            wait = evidence["database_join"]
            print(
                f"timing {label} python={python - start:.3f} "
                f"imports_collection={evidence['started'] - python - wait:.3f} "
                f"database_prep={evidence['database_prep']:.3f} database_join={wait:.3f} "
                f"tests={evidence['finished'] - evidence['started']:.3f} "
                f"cleanup={end - evidence['finished']:.3f} total={end - start:.3f}",
                flush=True,
            )
        return _classify(code, output, evidence)


def _classify(code, output, evidence):
    tallies = [
        line
        for line in output.splitlines()
        if re.match(r"\d+ (?:passed|failed|skipped|errors?|deselected|xfailed|xpassed)\b", line.strip("= \t"))
    ]
    summary = tallies[-1] if tallies else "no pytest summary line"
    if (
        evidence
        and not evidence["invalid"]
        and evidence["failed"]
        and code == 1
        and re.search(r"\b\d+ failed\b", summary)
    ):
        tail = "\n".join(output.splitlines()[-12:])
        return SuiteOutcome.CAUGHT, f"{summary}\n{tail}"
    if code != 0 or not evidence or evidence["invalid"] or evidence["failed"]:
        return SuiteOutcome.INVALID, f"invalid test run ({summary}, exit {code})\n{_failure_excerpt(output)}"
    # Pytest exits zero when collection produces only skips. Treat that as a
    # failed gate: a mutation must be observed by executed tests, not by an
    # empty or environment-skipped selection.
    if not re.search(r"\b\d+ passed\b", summary):
        return SuiteOutcome.INVALID, f"no passing tests ({summary})"
    return SuiteOutcome.GREEN, summary


@lru_cache(maxsize=512)
def _source_tokens(source: str) -> tuple[tokenize.TokenInfo, ...]:
    ignored = {
        tokenize.ENCODING,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENDMARKER,
        tokenize.COMMENT,
    }
    tokens = []
    # Suppress snippet indentation without rewriting whitespace inside quoted values.
    wrapped = f"(\n{source}\n)"
    wrapper_lines = {1, wrapped.count("\n") + 1}
    try:
        for token in tokenize.generate_tokens(io.StringIO(wrapped).readline):
            if token.type not in ignored and token.start[0] not in wrapper_lines:
                tokens.append(
                    tokenize.TokenInfo(
                        token.type,
                        token.string,
                        (token.start[0] - 1, token.start[1]),
                        (token.end[0] - 1, token.end[1]),
                        token.line,
                    )
                )
    except (tokenize.TokenError, IndentationError):
        # Catalog snippets can start or end inside a statement or embedded SQL/Lua.
        pass
    return tuple(tokens)


def _token_key(token: tokenize.TokenInfo) -> tuple[int, str]:
    if token.type == tokenize.STRING:
        return token.type, ast.dump(ast.parse(token.string, mode="eval").body)
    return token.type, token.string


def _token_edits(source: str, old: str, new: str, *, foreign: bool = False) -> list[tuple[int, int, str]]:
    def significant(tokens: Sequence[tokenize.TokenInfo]) -> list[tokenize.TokenInfo]:
        return [
            token
            for index, token in enumerate(tokens)
            if not (token.string == "," and index + 1 < len(tokens) and tokens[index + 1].string in {")", "]", "}"})
        ]

    old_tokens = significant(_source_tokens(old))
    # Names match exactly, so a source without one of them has no match and need not be split into tokens.
    if any(token.type == tokenize.NAME and token.string not in source for token in old_tokens):
        return []
    tokens = significant(_source_tokens(source))
    if foreign and (
        re.search(r"\[=*\[", source)
        or any(token.type == tokenize.ERRORTOKEN and token.string in {"'", '"'} for token in [*tokens, *old_tokens])
    ):
        return []
    trailing_comma = bool(old_tokens and old_tokens[-1].string == ",")
    if trailing_comma:
        old_tokens.pop()
    expected = [_token_key(token) for token in old_tokens]
    if not expected:
        return []
    keys = [_token_key(token) for token in tokens]
    starts = [0]
    for line in source.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    edits = []
    for index in range(len(tokens) - len(expected) + 1):
        if keys[index : index + len(expected)] == expected:
            first, last = tokens[index], tokens[index + len(expected) - 1]
            start = starts[first.start[0] - 1] + first.start[1]
            end = starts[last.end[0] - 1] + last.end[1]
            if trailing_comma:
                following_comma = re.match(r"\s*,", source[end:])
                if following_comma:
                    end += following_comma.end()
            edits.append((start, end, new.lstrip(" \t").rstrip("\n")))
    return edits


def _ast_fragment_edits(mutation: Mutation, source: str) -> list[tuple[int, int, str]]:
    old = textwrap.dedent(mutation.old).strip()
    needle: ast.AST
    kind = "expression"
    try:
        needle = ast.parse(old, mode="eval").body
    except SyntaxError:
        try:
            call = ast.parse(f"_({old})", mode="eval").body
            if not isinstance(call, ast.Call) or call.args or len(call.keywords) != 1:
                raise SyntaxError
            needle = call.keywords[0]
            kind = "keyword"
        except SyntaxError:
            try:
                body = ast.parse(old).body
                if len(body) != 1:
                    return []
                needle = body[0]
                kind = "statement"
            except SyntaxError:
                return []
    starts = [0]
    for line in source.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    edits = []
    for node in ast.walk(ast.parse(source)):
        if ast.dump(node) != ast.dump(needle) or not isinstance(node, (ast.expr, ast.stmt, ast.keyword)):
            continue
        assert node.end_lineno is not None and node.end_col_offset is not None
        # AST columns count UTF-8 bytes; token matching and edits use characters.
        lines = source.splitlines(keepends=True)
        first = starts[node.lineno - 1] + len(lines[node.lineno - 1].encode()[: node.col_offset].decode())
        last = starts[node.end_lineno - 1] + len(lines[node.end_lineno - 1].encode()[: node.end_col_offset].decode())
        replacement = mutation.new.strip()
        if kind == "keyword":
            replacement = replacement.rstrip(",")
            if not replacement:
                after = re.match(r"\s*,", source[last:])
                before = re.search(r",\s*$", source[:first])
                if after:
                    last += after.end()
                elif before:
                    first = before.start()
        elif kind == "statement" and replacement:
            try:
                replacement = ast.unparse(ast.parse(textwrap.dedent(mutation.new)))
            except SyntaxError:
                return []
            replacement = replacement.replace("\n", "\n" + " " * node.col_offset)
        edits.append((first, last, replacement))
    return edits


def _token_mutation(mutation: Mutation, source: bytes) -> bytes | None:
    text = source.decode()
    edits = _token_edits(text, mutation.old, mutation.new)
    # SQL and Lua live inside Python literals. Match their tokens rather than the literal's quoting/indentation.
    starts = [0]
    for line in text.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    for token in _source_tokens(text):
        if token.type != tokenize.STRING:
            continue
        prefix = re.match(r"(?i)[rubf]*", token.string)
        assert prefix is not None
        is_fstring = "f" in prefix.group().lower()
        literal = prefix.group().replace("f", "").replace("F", "") + token.string[prefix.end() :]
        body = ast.literal_eval(literal)
        if not isinstance(body, str):
            continue
        for start, end, replacement in _token_edits(body, mutation.old, mutation.new, foreign=True):
            first = starts[token.start[0] - 1] + token.start[1]
            last = starts[token.end[0] - 1] + token.end[1]
            edits.append((first, last, ("f" if is_fstring else "") + repr(body[:start] + replacement + body[end:])))
    if len(edits) != 1:
        edits = _ast_fragment_edits(mutation, text)
        if len(edits) != 1:
            return None
    start, end, replacement = edits[0]
    changed = (text[:start] + replacement + text[end:]).encode()
    try:
        ast.parse(changed)
    except SyntaxError:
        return None
    return changed


def mutated_source(mutation: Mutation, source: bytes) -> bytes | None:
    """Return a uniquely matched edit, or None when its behavior has moved."""
    if mutation.function is None:
        return _token_mutation(mutation, source)

    # AST column offsets are UTF-8 byte positions. Preserve every byte outside the expression.
    scopes: list[ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef] = [ast.parse(source)]
    for name in mutation.function.split("."):
        scopes = [
            node
            for scope in scopes
            for node in scope.body
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
        ]
    expressions = [node for scope in scopes for node in ast.walk(scope) if isinstance(node, ast.expr)]
    expected = ast.dump(ast.parse(mutation.old, mode="eval").body)
    matches = [node for node in expressions if ast.dump(node) == expected]
    if len(matches) != 1:
        return None
    node = matches[0]
    assert node.end_lineno is not None and node.end_col_offset is not None
    lines = source.splitlines(keepends=True)
    start = sum(map(len, lines[: node.lineno - 1])) + node.col_offset
    end = sum(map(len, lines[: node.end_lineno - 1])) + node.end_col_offset
    return source[:start] + mutation.new.encode() + source[end:]


@dataclass
class _Group:
    """One shard's mutations of one kind, with the baseline that must pass before any of them can count."""

    index: int
    database: bool
    mutations: list[Mutation]
    passed: Event = field(default_factory=Event)

    @property
    def label(self) -> str:
        return f"shard={self.index} database={self.database}"

    @property
    def tests(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(test for mutation in self.mutations for test in mutation.tests))


@dataclass
class _Task:
    group: _Group
    mutation: Mutation | None  # None runs the group's baseline


class _Schedule:
    """Hands tasks to workers: baselines first, database work first, and nothing before what it depends on.

    A mutation counts only after its group's baseline passed on the same sources; database work waits for the
    migrated template and for the environment the suites' conftest sets, which its session database is built with.
    """

    def __init__(self, groups: list[_Group], database: tuple[Event, ...]):
        self._database = database
        self._condition = Condition()
        self._tasks = sorted(
            [_Task(group, mutation) for group in groups for mutation in (None, *group.mutations)],
            key=lambda task: (task.mutation is not None, not task.group.database),
        )
        self.errors: list[BaseException] = []

    def _ready(self, task: _Task) -> bool:
        return (task.mutation is None or task.group.passed.is_set()) and (
            not task.group.database or all(event.is_set() for event in self._database)
        )

    def take(self) -> _Task | None:
        with self._condition:
            while self._tasks and not self.errors and not _CANCELLED.is_set():
                task = next((task for task in self._tasks if self._ready(task)), None)
                if task is not None:
                    self._tasks.remove(task)
                    return task
                self._condition.wait(0.2)
            return None

    def notify(self) -> None:
        with self._condition:
            self._condition.notify_all()

    def fail(self, error: BaseException) -> None:
        with self._condition:
            self.errors.append(error)
            self._condition.notify_all()
        # Stop every other worker's suite: the run is already decided.
        _CANCELLED.set()


def _run_task(task, *, tree, cache, env, server, prepare_environ, worker) -> bool:
    """Run one baseline or mutant in ``tree``; return whether it caught its mutant."""
    group = task.group
    label = f"{group.label} worker={worker}"
    run_env = dict(env, PYTHONPATH=str(tree))
    if not group.database:
        run_env.pop("DATABASE_URL", None)
    started = time.monotonic()
    if task.mutation is None:
        outcome, summary = _run_suite(
            group.tests,
            root=tree,
            env=run_env,
            label=f"{label} baseline",
            server=server,
            prepare_environ=prepare_environ,
        )
        if outcome is not SuiteOutcome.GREEN:
            raise RuntimeError(f"{group.label} red baseline: {summary}")
        print(f"{group.label} baseline green | {summary} | {time.monotonic() - started:.3f}s", flush=True)
        return False
    mutation = task.mutation
    path = tree / mutation.path
    if not path.resolve().is_relative_to(tree):
        raise ValueError(mutation.path)
    original = path.read_bytes()
    changed = mutated_source(mutation, original)
    if changed is None:
        print(f"{mutation.id}: STALE — expected exactly one mutation target in {mutation.path}; update the catalog")
        return False
    bytecode = cache / str(path.parent).lstrip("/")
    try:
        path.write_bytes(changed)
        for stale in bytecode.glob(f"{path.stem}.*.pyc"):
            stale.unlink()
        outcome, summary = _run_suite(
            mutation.tests,
            root=tree,
            env=run_env,
            label=f"{label} {mutation.id}",
            server=server,
            mutation=mutation,
            prepare_environ=prepare_environ,
        )
    finally:
        path.write_bytes(original)
        for stale in bytecode.glob(f"{path.stem}.*.pyc"):
            stale.unlink()
    print(f"{mutation.id}: {outcome.value.upper()} | {summary}", flush=True)
    if outcome is SuiteOutcome.INVALID:
        raise RuntimeError(f"invalid run for {mutation.id}")
    return outcome is SuiteOutcome.CAUGHT


class _Servers:
    """The fork server new suites start from: a bare one until the preloaded one is ready.

    Discovering and importing the suites' third-party modules takes about a minute, so suites start at once from a
    server that has imported nothing; each still starts like a fresh interpreter, only without the head start.
    """

    def __init__(self, bare: _ForkServer):
        self._current = bare

    def current(self) -> _ForkServer:
        return self._current

    def use(self, server: _ForkServer) -> None:
        self._current = server


def _run_groups(groups: list[_Group], *, source: Path, directory: Path, env: dict[str, str], workers: int) -> set[str]:
    """Run every group on ``workers`` private copies of ``source``, one suite per worker at a time.

    Each worker owns a copy of the sources it mutates in place and restores. Service-free suites share nothing else.
    Every database suite gets its own Redis server and its own session database, cloned from one disconnected
    migrated template (a migration mutant replays its own) and synced from that worker's sources, so database work
    runs on every worker at once.
    """
    caught: set[str] = set()
    cache = Path(env["PYTHONPYCACHEPREFIX"])
    trees = [directory / f"worker-{index}" for index in range(1, workers + 1)]
    # Never mutated: the migrated template and the module discovery read it while workers edit their own copies.
    pristine = directory / "pristine"
    for tree in (pristine, *trees):
        shutil.copytree(source, tree, symlinks=True)
    template_ready, preloaded = Event(), Event()
    database = any(group.database for group in groups)
    schedule = _Schedule(groups, (template_ready, preloaded))
    busy = [0.0] * (workers + 1)
    started = time.monotonic()
    with ExitStack() as stack:
        servers = _Servers(stack.enter_context(_fork_server(source, env, directory / "forkserver-bare")))
        warm = stack.enter_context(_fork_server(source, env, directory / "forkserver"))
        database_env = env
        prepare_environ: dict[str, str | None] = {}

        def preload():
            nonlocal prepare_environ
            tests = tuple(dict.fromkeys(test for group in groups for test in group.tests))
            discovery_env = dict(env, PYTHONPATH=str(pristine))
            discovery_env.pop("DATABASE_URL", None)
            prepare_environ = warm.preload(pristine, discovery_env, (*_PYTEST_ARGS, *tests))
            servers.use(warm)
            preloaded.set()
            schedule.notify()

        def build_template():
            nonlocal database_env
            template_env = dict(env, PYTHONPATH=str(pristine))
            database_env = stack.enter_context(_template(pristine, template_env, servers.current()))
            template_ready.set()
            schedule.notify()

        def work(worker: int, tree: Path):
            while task := schedule.take():
                task_started = time.monotonic()
                try:
                    if _run_task(
                        task,
                        tree=tree,
                        cache=cache,
                        env=database_env if task.group.database else env,
                        server=servers.current(),
                        prepare_environ=prepare_environ,
                        worker=worker,
                    ):
                        caught.add(task.mutation.id)
                    if task.mutation is None:
                        task.group.passed.set()
                        schedule.notify()
                except BaseException as error:  # noqa: BLE001 - the first failure decides the run
                    schedule.fail(error)
                finally:
                    busy[worker] += time.monotonic() - task_started

        def guarded(target, *args):
            try:
                target(*args)
            except BaseException as error:  # noqa: BLE001 - the first failure decides the run
                schedule.fail(error)

        def preload_until_done():
            try:
                preload()
            except BaseException as error:  # noqa: BLE001 - irrelevant once every task has run
                if not finished.is_set():
                    schedule.fail(error)

        finished = Event()
        threads = [Thread(target=guarded, args=(work, index, tree)) for index, tree in enumerate(trees, start=1)]
        if database:
            threads.append(Thread(target=guarded, args=(build_template,)))
        preloading = Thread(target=preload_until_done)
        preloading.start()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        # A short run can finish before the preloaded server is ready; stop preparing it.
        finished.set()
        warm.close()
        preloading.join()
    print(f"workers={workers} wall={time.monotonic() - started:.3f}s worker_seconds={sum(busy):.3f}s", flush=True)
    if schedule.errors:
        real = [error for error in schedule.errors if not isinstance(error, InterruptedError)]
        raise (real or schedule.errors)[0]
    if _CANCELLED.is_set():
        raise InterruptedError
    return caught


def _run_shards(shards, workers, *, preflight):
    """Snapshot the index once. Only the worker copies ever receive edits.

    The preflight runner restores the merged commit to its own index before
    testing. Earlier checks may have generated files in its working tree.
    """
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        source = directory / "source"
        source.mkdir()
        if preflight:
            subprocess.run(["git", "checkout-index", "--all", f"--prefix={source}/"], cwd=PROJECT_ROOT, check=True)
        else:
            tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=PROJECT_ROOT)
            for path in filter(None, os.fsdecode(tracked).split("\0")):
                target = source / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(PROJECT_ROOT / path, target, follow_symlinks=False)
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.endswith(("_DATABASE_URL", "REDIS_URL"))
            and not k.startswith(
                (
                    "PYTEST_",
                    "AGENTFLOW_TEST_SHARED_",
                    "AGENTFLOW_TEST_KEEP_SHARED",
                    "AGENTFLOW_TEST_PREPARED_SESSION",
                    "MUTATION_",
                )
            )
            and not k.startswith("CI_SERIAL_SHARD_")
        }
        env.update(
            PYTHONPYCACHEPREFIX=str(directory / "cache"),
            CI_FAIL_ON_SKIP="1",
            CI_TEST_SHARD="all",
            CI_REPORT_DIR=str(directory),
            TMPDIR=temp,
            HOME=temp,
        )
        groups = [
            _Group(index, database, subset)
            for index, mutations in shards.items()
            for database in (False, True)
            if (subset := [m for m in mutations if m.requires_database == database])
        ]
        return _run_groups(groups, source=source, directory=directory, env=env, workers=workers)


def _shard(value: str) -> tuple[int, int]:
    """Parse INDEX/TOTAL. Index zero represents the local all/TOTAL schedule."""

    if re.fullmatch(r"all/[1-9]\d*", value):
        return 0, int(value.split("/")[1])
    match = re.fullmatch(r"([1-9]\d*)/([1-9]\d*)", value)
    if match is None or int(match.group(1)) > int(match.group(2)):
        raise argparse.ArgumentTypeError(f"expected INDEX/TOTAL with 1 <= INDEX <= TOTAL, got {value!r}")
    return int(match.group(1)), int(match.group(2))


def guarded_paths() -> list[str]:
    paths = {
        "scripts/cold_import_worker.py",
        "scripts/mutation_forkserver.py",
        "scripts/mutation_gate.py",
        "scripts/mutation_probe.py",
        "tests/fixtures/session_database.py",
    }
    for mutation in MUTATIONS:
        paths.add(mutation.path)
        paths.update(test.split("::", 1)[0] for test in mutation.tests)
    return sorted(paths)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--id", nargs="+", help="Only run these mutation ids")
    parser.add_argument("--list", action="store_true", help="Print the catalog and exit")
    parser.add_argument(
        "--guarded-paths",
        action="store_true",
        help="Print every file whose change can alter a mutation's outcome (mutated sources, killing tests, "
        "this script) and exit; CI runs the gate on a pull request only when the diff touches one",
    )
    parser.add_argument(
        "--shard",
        type=_shard,
        default=(1, 1),
        help="Run only shard INDEX of TOTAL (1-based); every selected mutation lands in exactly one shard",
    )
    parser.add_argument(
        "--require-database",
        action="store_true",
        help="Exit with an error when DATABASE_URL is unset instead of skipping database mutations",
    )
    args = parser.parse_args()
    if args.guarded_paths:
        print("\n".join(guarded_paths()))
        return

    requested = set(args.id or ())
    if unknown := requested - {mutation.id for mutation in MUTATIONS}:
        parser.error(f"Unknown mutation IDs: {', '.join(sorted(unknown))}")
    selected = [m for m in MUTATIONS if not requested or m.id in requested]
    if not os.environ.get("DATABASE_URL"):
        if args.require_database:
            parser.error("--require-database needs DATABASE_URL to locate a PostgreSQL server")
        deferred = [m for m in selected if m.requires_database]
        selected = [m for m in selected if not m.requires_database]
        for mutation in deferred:
            print(f"{mutation.id}: SKIPPED — needs DATABASE_URL (a real-database contract)")
    # Database mutations cost several times more per suite run, so each kind is
    # dealt across the shards separately.
    shard_index, shard_total = args.shard
    indices = [shard_index] if shard_index else range(1, shard_total + 1)
    shards = {
        i: [
            mutation
            for database in (False, True)
            for mutation in [m for m in selected if m.requires_database is database][i - 1 :: shard_total]
        ]
        for i in indices
    }
    selected = [m for group in shards.values() for m in group]
    if args.list:
        for mutation in selected:
            print(f"{mutation.id:28} {mutation.path}\n    {mutation.impact}")
        return

    if not selected:
        print("No mutations matched.")
        sys.exit(2)

    if any(not group for group in shards.values()):
        parser.error("empty mutation shard")
    workers = min(_MAX_WORKERS, max(1, int(os.environ.get("WORKERS", "1"))))
    try:
        caught = _run_shards(shards, workers, preflight=not shard_index)
    except InterruptedError:
        sys.exit(130)
    survivors = [m for m in selected if m.id not in caught]
    for index, group in shards.items():
        print(f"shard={index} caught {sum(m.id in caught for m in group)}/{len(group)}")
    print(f"\ncaught {len(selected) - len(survivors)}/{len(selected)}")
    for mutation in survivors:
        print(f"  SURVIVED {mutation.id}: {mutation.impact}")
    sys.exit(130 if _CANCELLED.is_set() else len(survivors))


if __name__ == "__main__":
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: _CANCELLED.set())
    main()
