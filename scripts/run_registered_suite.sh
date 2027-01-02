#!/usr/bin/env bash
# Run one Bugspray registered suite (.bugspray/suites.json) as the ci.yml
# test-integration job would: same marker expression, sharding plugin, timeout and
# fail-on-skip policy, against the disposable CI tenant that job provisions.
#
#   scripts/run_registered_suite.sh <suite-id> [pytest args]
#   scripts/run_registered_suite.sh --check   # every suite collects (one process)
#
# Writes test-reports/<suite-id>/pytest-junit.xml. Requires the test-integration
# environment (DATABASE_URL, REDIS_URL, TENANT, BUDGET_TEST_*, ...); see the
# Bugspray path in .github/workflows/stack-e2e.yml. SUITE_APP_DIR runs the
# selection inside another checkout (the candidate) with this file's lists.
#
# A `stack-<area>` suite is tests/stack_e2e/test_<area>.py (hyphens become
# underscores) from this checkout, run by `scripts/stack_e2e.sh test` against a
# stack it boots from the candidate (E2E_APP_DIR) and tears down: its own tenant
# database on the same PostgreSQL server, Redis database 2 by default, and free
# loopback ports for the API, worker, provider and LocalStack.
set -euo pipefail

HARNESS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${SUITE_APP_DIR:-$HARNESS_DIR}"
suite="${1:?usage: $0 <suite-id> [pytest args] | --check}"
shift

live_e2e_files() { # every live e2e module; test_smoke.py belongs to platform-smoke
  find tests/e2e -name 'test_*.py' ! -path tests/e2e/test_smoke.py | LC_ALL=C sort
}

# Keep files from each integration/api directory together. Returning to the
# directory later in the argument list can lose its pytest conftest fixtures.
suite_files() { # <suite-id>: sets files=(...)
  case "$1" in
    stack-*)
      local area="${1#stack-}"
      files=("tests/stack_e2e/test_${area//-/_}.py")
      # The stack smoke (health, bearer, chat, history, sub-agent, batch) rides with platform.
      if [[ "$area" == platform ]]; then files+=("tests/stack_e2e/test_stack.py"); fi
      if [[ "$area" == control ]]; then files+=("tests/stack_e2e/test_decision_inbox.py"); fi
      ;;
    live-e2e)
      # Live journeys under tests/e2e (markers e2e + real_api + live): a running
      # AgentFlow API with a real LLM and embeddings at AGENTFLOW_E2E_BASE_URL.
      # Not part of the per-PR policy: it needs paid provider keys.
      files=()
      while IFS= read -r f; do files+=("$f"); done < <(live_e2e_files)
      ;;
    platform-smoke)
      files=(
        tests/e2e/test_smoke.py \
        tests/api/test_meta_endpoints.py \
        tests/integration/test_agent_catalog_reads.py \
        tests/integration/test_agent_metadata_access.py \
        tests/component/endpoints/test_model_catalog_completeness.py \
        tests/integration/test_model_catalog_snapshot_reads.py
      )
      ;;
    tenancy-admin)
      files=(
        tests/security/test_tenant_isolation.py \
        tests/integration/test_conversation_selected_scope.py \
        tests/integration/api/test_usage_summary.py \
        tests/integration/api/test_usage_metrics.py \
        tests/integration/api/test_usage_latency_stages.py \
        tests/integration/api/test_usage_metrics_pool.py \
        tests/integration/api/test_tenant_budget.py \
        tests/component/endpoints/test_usage_latency_stages.py \
        tests/integration/test_principal_display.py \
        tests/integration/test_funder_budget_api.py \
        tests/integration/test_budget_mode_lifecycle.py \
        tests/integration/test_funder_user_limits.py
      )
      ;;
    chat-streaming)
      files=(
        tests/integration/test_live_workflow_chat_contract.py \
        tests/component/streaming/test_stream_middleware.py \
        tests/component/agents/test_final_response_marker_streaming.py \
        tests/component/agents/test_reasoning_continuity.py \
        tests/component/endpoints/test_asgi_structured_error_handlers.py \
        tests/security/test_streaming_failure_persistence.py \
        tests/component/llm/test_litellm_stream_cancellation.py \
        tests/component/endpoints/test_llm_chat_sse_capacity.py \
        tests/integration/test_sse_capacity_redis.py \
        tests/component/agents/test_sub_agent_dispatch.py \
        tests/component/agents/test_sub_agent_conversation_history.py \
        tests/component/agents/test_sub_agent_history_ordering.py \
        tests/component/tools/test_nested_tool_events.py \
        tests/unit/agents/test_sub_agent_json_streaming.py \
        tests/integration/test_blocking_sub_agent_multi_round_continuity.py \
        tests/integration/test_sub_agent_history_db_contract.py
      )
      ;;
    conversations-goals)
      files=(
        tests/component/endpoints/test_conversations_endpoint.py \
        tests/integration/test_conversation_cursor_pages.py \
        tests/integration/test_conversation_read_efficiency.py \
        tests/integration/test_conversations_last_message_at.py \
        tests/component/endpoints/test_conversation_views_consistency.py \
        tests/component/endpoints/test_conversation_timeline_interleaving_contract.py \
        tests/component/endpoints/test_conversation_timeline_async_approval.py \
        tests/integration/test_conversation_timeline_reads.py \
        tests/integration/test_conversation_info.py \
        tests/integration/test_regenerate_replaced_at.py \
        tests/integration/test_conversation_part_durability.py \
        tests/api/test_conversation_access_control.py \
        tests/integration/test_managed_conversation_grant_reconciliation.py \
        tests/component/endpoints/test_admin_scoped_conversation_partition.py \
        tests/integration/test_goal_summary.py \
        tests/integration/test_goal_criteria_batching.py \
        tests/integration/test_internal_eval_goal_turn_persistence.py \
        tests/component/goals/test_real_world_goal_wait_resume_flow.py \
        tests/integration/test_goal_continuation_attribution.py
      )
      ;;
    control-batches)
      files=(
        tests/api/test_cancellation_api.py \
        tests/component/endpoints/test_root_cancellation_endpoint.py \
        tests/component/agents/test_agent_cancellation_flow.py \
        tests/component/agents/test_sub_agent_cancellation.py \
        tests/component/agents/test_tool_executor_cancellation_status.py \
        tests/component/streaming/test_cancellation_core.py \
        tests/component/streaming/test_detached_run_idle_cancel.py \
        tests/component/models/test_executable_cancellation_persistence.py \
        tests/component/endpoints/test_background_task_cancellation_endpoint.py \
        tests/api/test_approvals_api.py \
        tests/integration/test_real_approval_workflows.py \
        tests/component/agents/test_tool_approval_policy_flow.py \
        tests/component/batch/test_process_tool_job_approval.py \
        tests/component/endpoints/test_batches_endpoint.py \
        tests/component/batch/test_batch_worker.py \
        tests/component/batch/test_batch_completion_processor.py \
        tests/component/batch/test_async_job_dispatch.py \
        tests/integration/test_batch_job_deferral.py \
        tests/component/batch/test_batch_cancellation_flow.py \
        tests/component/batch/test_provider_batch_cancel.py \
        tests/component/batch/test_batch_worker_capacity.py
      )
      ;;
    knowledge-bases)
      files=(
        tests/api/test_kb_preview_api.py \
        tests/api/test_kb_asgi_endpoints.py \
        tests/api/test_kb_source_actions.py \
        tests/api/test_metadata_filter_contract.py \
        tests/integration/test_kb_source_creation.py \
        tests/integration/test_kb_ingest_outcomes.py \
        tests/component/knowledge/test_enhanced_chunking.py \
        tests/component/knowledge/test_sync_parse_offload.py \
        tests/component/knowledge/test_website_creation_partial_crawl.py \
        tests/integration/test_kb_search_contract_seams.py \
        tests/integration/knowledge/test_pgvector_filters.py \
        tests/integration/knowledge/test_metadata_typed_filters.py \
        tests/integration/knowledge/test_multi_kb_metadata.py \
        tests/integration/knowledge_integration/test_postgresql_fts_search.py \
        tests/integration/knowledge_integration/test_retrieval_pipeline_integration.py \
        tests/integration/knowledge/test_pgvector_ann_scoring_combined.py \
        tests/component/knowledge/test_pgvector_filter_compilation.py \
        tests/integration/test_kb_source_inventory.py \
        tests/integration/test_kb_original_viewer.py \
        tests/integration/test_kb_source_text.py \
        tests/integration/test_kb_source_updates.py \
        tests/integration/test_kb_source_reindex.py \
        tests/integration/test_kb_source_ingestion.py \
        tests/integration/test_kb_source_custody.py \
        tests/integration/knowledge/test_pgvector_hardening.py \
        tests/integration/test_kb_management_catalog.py \
        tests/integration/test_kb_catalog_pagination.py \
        tests/integration/test_agent_knowledge_base_counts.py \
        tests/integration/test_kb_capability_lifecycle.py
      )
      ;;
    tools-mcp)
      files=(
        tests/api/test_tool_and_subagent_endpoints.py \
        tests/integration/tools/test_tool_result_fitting.py \
        tests/integration/tools/test_large_tool_result_lifecycle.py \
        tests/integration/tools/test_cached_result.py \
        tests/integration/test_agent_tool_assignment_authority.py \
        tests/integration/test_assigned_tool_catalog_reads.py \
        tests/unit/agents/test_tool_selection_workflow.py \
        tests/component/streaming/test_generated_tool_draft.py \
        tests/integration/api/test_customer_toolkit_endpoints.py \
        tests/integration/api/test_skill_frontmatter_import.py \
        tests/integration/api/test_skill_update_endpoint_retry.py \
        tests/component/tools/test_sugarbun_toolkit_runtime.py \
        tests/integration/test_toolkit_catalog_projection.py \
        tests/component/tools/test_sandbox_scoped_integrations.py \
        tests/integration/test_scoped_skill_creation.py \
        tests/integration/test_skill_required_tools_lifecycle.py \
        tests/integration/test_skill_detail_projection.py \
        tests/integration/test_skill_file_entries_postgres.py \
        tests/integration/test_mcp_resource_tools.py \
        tests/unit/tools/test_mcp_session_reuse.py \
        tests/integration/test_mcp_catalog_reconciliation.py \
        tests/integration/test_mcp_settings_projection.py \
        tests/integration/test_mcp_server_batch_lookups.py \
        tests/integration/test_mcp_oauth_expiry_queries.py
      )
      ;;
    agent-config)
      files=(
        tests/integration/test_agent_settings_reads.py \
        tests/component/agents/test_temperature_cascade.py \
        tests/component/agents/test_agent_chat_top_p_boundary.py \
        tests/integration/test_llm_request_snapshots.py \
        tests/api/test_prompts_api.py \
        tests/integration/test_prompt_editor_snapshot.py \
        tests/integration/test_prompt_config_resolution_query.py \
        tests/integration/test_prompt_block_impact_checkouts.py \
        tests/integration/test_prompt_block_scope_lifecycle.py \
        tests/integration/test_scoped_prompt_templates.py \
        tests/unit/prompts/test_company_context.py \
        tests/integration/test_subagent_prompt_composition_on_create.py \
        tests/integration/test_subagent_handoff_config_guards.py \
        tests/integration/test_subagent_relationship_access.py \
        tests/integration/test_subagent_artifact_seeding.py \
        tests/integration/test_subagent_guardrail_seeding.py \
        tests/integration/test_guardrail_settings_persistence.py \
        tests/integration/test_guardrail_catalog_refresh.py
      )
      ;;
    files-artifacts)
      files=(
        tests/api/test_universal_attachments_api.py \
        tests/api/test_attachments_api.py \
        tests/component/endpoints/test_attachments_endpoint.py \
        tests/integration/test_attachment_catalog_reads.py \
        tests/integration/test_reused_attachment_persistence.py \
        tests/component/streaming/test_file_attachments.py \
        tests/component/streaming/test_vision_functionality.py \
        tests/component/streaming/test_artifact_partial_rescue.py \
        tests/component/streaming/test_html_canvas_validation.py \
        tests/component/streaming/test_artifact_middleware_chart_slots.py \
        tests/component/endpoints/test_artifact_content_endpoint.py \
        tests/integration/test_archived_artifact_state.py \
        tests/integration/api/test_attachment_download_via_artifact.py \
        tests/integration/test_scoped_custom_artifact_creation.py \
        tests/integration/test_catalog_agent_association_access.py
      )
      ;;
    settings-memory)
      files=(
        tests/component/endpoints/test_llm_config_endpoint.py \
        tests/component/endpoints/test_settings_endpoint.py \
        tests/integration/test_chat_settings_scope.py \
        tests/integration/api/test_brand_profile_endpoints.py \
        tests/integration/test_memory_consolidation_batch.py \
        tests/component/endpoints/test_integrations_endpoint.py \
        tests/integration/test_custom_api_integration_lifecycle.py
      )
      ;;
    *)
      echo "Unknown registered suite: $1" >&2
      return 2
      ;;
  esac
}

if [[ "$suite" == --check ]]; then
  # Fails if a suite in .bugspray/suites.json has no selection here, or a selected
  # file is missing or no longer collects.
  all=()
  for id in $(python3 -c 'import json; print(*(s["id"] for s in json.load(open(".bugspray/suites.json"))["suites"]))'); do
    suite_files "$id"
    if [[ "$id" == stack-* ]]; then
      all+=("${files[@]/#/$HARNESS_DIR/}")
    else
      all+=("${files[@]}")
    fi
  done
  # Every end-to-end module must belong to a registered suite, so a new test
  # can't land without being wired into Bugspray.
  # Modules owned by their own lane rather than Bugspray. test_live.py needs a stack booted against real
  # providers (.github/workflows/stack-e2e-live.yml, nightly and on demand); Bugspray's scripted stack can't run it.
  all+=("tests/stack_e2e/test_live.py")
  unmapped=()
  while IFS= read -r f; do
    found=0
    for g in "${all[@]}"; do [[ "$g" == "$f" || "$g" == "$HARNESS_DIR/$f" ]] && { found=1; break; }; done
    ((found)) || unmapped+=("$f")
  done < <(find tests/e2e tests/stack_e2e -name 'test_*.py' 2>/dev/null | LC_ALL=C sort)
  if ((${#unmapped[@]})); then
    printf 'Not in any registered suite (.bugspray/suites.json + scripts/run_registered_suite.sh):\n' >&2
    printf '  %s\n' "${unmapped[@]}" >&2
    exit 1
  fi
  exec uv run --no-sync python -m pytest "${all[@]}" --collect-only -q \
    -o "addopts=--strict-markers" -p no:cacheprovider
fi

suite_files "$suite"

report_dir="test-reports/$suite"
mkdir -p "$report_dir"
# Keep CI's selection and pytest flags. Local preflight also retains each invocation's evidence.
run_pytest() {
  if [[ "${PREFLIGHT_SUITE_REPORTS:-}" != 1 ]]; then
    exec "$@"
  fi
  local status=0 started=$EPOCHREALTIME
  PREFLIGHT_SUITE_PHASES="$reports/phases.json" "$@" -p scripts.preflight_pytest >"$reports/run.log" 2>&1 || status=$?
  echo "$status $started $EPOCHREALTIME" >"$reports/status"
  cat "$reports/run.log"
  exit "$status"
}
reports="$PWD/$report_dir"
if [[ "$suite" == stack-* ]]; then
  junit="$PWD/$report_dir/pytest-junit.xml"
  # E2E_STATE_DIR names one of several stacks already up (scripts/run_stack_suites.sh).
  stack_state="${E2E_STATE_DIR:-$HARNESS_DIR/tests/stack_e2e/.stack}"
  if [[ -e "$stack_state/env" ]]; then
    # A stack is already up (the Bugspray dispatch boots one for every stack-* suite): run against it.
    cd "$HARNESS_DIR"
    set -a
    # shellcheck disable=SC1091
    source "$stack_state/env"
    set +a
    run_pytest uv run --no-sync pytest "${files[@]}" -m stack --confcutdir=tests/stack_e2e -p no:cacheprovider \
      --junitxml="$junit" -v --tb=short --timeout=300 "$@"
  fi
  exec env E2E_APP_DIR="$PWD" E2E_REDIS_URL="${E2E_REDIS_URL:-redis://127.0.0.1:6379/2}" \
    "$HARNESS_DIR/scripts/stack_e2e.sh" test "${files[@]}" --junitxml="$junit" -v --tb=short --timeout=300 "$@"
fi
if [[ "$suite" == live-e2e ]]; then
  : "${AGENTFLOW_E2E_BASE_URL:?live-e2e needs AGENTFLOW_E2E_BASE_URL: a running AgentFlow API with a real LLM}"
  exec uv run --no-sync python -m pytest "${files[@]}" -o "addopts=--strict-markers" -m live \
    --junitxml="$report_dir/pytest-junit.xml" -v --tb=short --timeout=900 "$@"
fi
# tests/security/conftest.py forces NullPool on every engine for the rest of the pytest session once a
# security module runs, so security modules go last: tests that inspect the default pool run before it.
ordered=()
for file in "${files[@]}"; do [[ "$file" == tests/security/* ]] || ordered+=("$file"); done
for file in "${files[@]}"; do [[ "$file" == tests/security/* ]] && ordered+=("$file"); done
files=("${ordered[@]}")
CI_TEST_SHARD=all CI_FAIL_ON_SKIP=1 run_pytest uv run --no-sync python -m pytest "${files[@]}" \
  -o "addopts=--strict-markers" \
  -m "not real_api and not flaky and not slow and not very_slow and not live and not performance" \
  -p scripts.ci_test_sharding \
  --junitxml="$report_dir/pytest-junit.xml" -v --tb=short --timeout=300 "$@"
