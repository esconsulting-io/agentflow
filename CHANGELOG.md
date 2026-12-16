# Changelog

All notable changes to AgentFlow Core are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/)
with PEP 440 pre-release suffixes (`0.3.0a1`).

## Unreleased

The first public release. It contains:

- The FastAPI runtime: agents and sub-agents, tool dispatch with approvals, SSE streaming with stream recovery and
  cooperative cancellation, and the persistence outbox.
- Database-per-tenant PostgreSQL with pgvector, Alembic migrations, and tenant catalog convergence.
- Knowledge bases with retrieval, skills, prompt blocks, artifact types, mentions, and memory.
- The extension contract (`AgentFlowExtension`, loaded from `AGENTFLOW_EXTENSION_MODULES`) and a runnable example in
  `examples/hello_extension/`.
- Budget admission, usage accounting, and code-owned model pricing.

## [0.14.0rc1] - 2026-12-16

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.8.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.

<!-- Release notes generated using configuration in .github/release.yml at v0.14.0rc1 -->

### What's Changed
#### Other changes
* Release 0.13.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/3557
* [ES-1046]: Separate tool execution and progress streaming from Tool by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3558
* [ES-1047]: Split batch storage, MCP catalog updates and artifact stream parsing by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3560
* [ES-1096]: Give the conversation artifact listing test its own catalog by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3562
* [ES-1046]: Separate LiteLLM request preparation, streaming and usage accounting by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3563
* [ES-1046]: Separate tool runner setup and results from batch execution by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3561
* [ES-1042]: Move tenant model settings and provider resolution into their own package by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3559
* [ES-1042]: Let the dead-code checker verify exact file renames by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3566
* [ES-1046]: Separate the agent turn loop from streaming and response handling by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3565
* [ES-1042]: Move the background goal guard beside the follow-up runners by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3567
* [ES-1042]: Move pending questions into the chat runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3568
* [ES-1042]: Move ownership activation beside the catalog writers by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3569
* [ES-1042]: Move the ownership reference query into scoping by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3571
* [ES-1048]: Split long and complex functions and enforce both limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3564
* [ES-1042]: Move resource bindings beside the other scoped stores by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3573
* [ES-1042]: Move effective configuration beside its scoped inputs by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3574
* [ES-1042]: Move root-turn transaction guards beside their database authority by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3575
* [ES-1042]: Move approval coordination beside tool dispatch by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3577
* [ES-1042]: Group model request snapshots and replay checks together by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3578
* [ES-1042]: Move tenant bucket setup and teardown into storage by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3579
* [ES-1042]: Move artifact state and approval handling into the artifacts package by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3580
* Preserve agent-owned scoped instructions during prompt bootstrap by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/3572
* [ES-1096]: Require AgentFlow agents to run preflight before every push by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3581
* Rehearsal: create the tenant bucket from either S3Service path by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3582


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.13.0rc1...v0.14.0rc1

## [0.13.0rc1] - 2026-12-15

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.8.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.

<!-- Release notes generated using configuration in .github/release.yml at v0.13.0rc1 -->

### What's Changed
#### Other changes
* [ES-1042]: Keep Agent Lab rollback with agent configuration writes by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3550
* [ES-1042]: Put client request cancellation next to batch subtree cancellation by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3551
* Release 0.12.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/3552
* [ES-1042]: Keep agent catalog writes with resource assignments by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3554
* [ES-1042]: Group chat run orchestration for agents, integrations and Slack by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3555
* [ES-1042]: Retire the Core copy of the SQL validator now owned by Snowflake by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3556
* ES-1113: Fix Claude MCP sign-in with additional CIMD capabilities by @zero-stroke in https://github.com/esconsulting-io/agentflow/pull/3553

### New Contributors
* @agentflow-release[bot] made their first contribution in https://github.com/esconsulting-io/agentflow/pull/3552

**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.12.0rc1...v0.13.0rc1

## [0.12.0rc1] - 2026-12-15

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.8.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.

<!-- Release notes generated using configuration in .github/release.yml at v0.12.0rc1 -->

### What's Changed
#### Other changes
* [ES-1090]: Run the installed-runtime check from the commit Release cut and Preview build built by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3524
* [ES-1097]: Speed up checkout checks by seeding one full page of conversations plus one more by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3526
* [ES-1095]: Fail lint when CI checks and the preflight manifest disagree by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3525
* [ES-1042]: Keep execution guards with catalog assignment checks by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3527
* [ES-1042]: Put goal continuation jobs with the other goal jobs by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3528
* Release 0.11.0rc2 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow/pull/3523
* [ES-1042]: Group catalog audit records and origin receipts in the audit package by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3529
* Add make release-npm for the SDK and CLI by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3421
* [ES-1042]: Keep tenant configuration with its settings store by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3530
* Release PRs merge themselves once the required checks pass by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3531
* [ES-1042]: Move prompt configuration next to prompt blocks and templates by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3532
* [ES-1042]: Remove the duplicate ServiceRegistry import from the services package by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3533
* [ES-1042]: Keep the provider key reader with the other model provider helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3534
* [ES-1042]: Keep access checks and comparison selection with conversations by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3536
* [ES-1042]: Put the dataset source reader next to the Agent Lab conversation helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3537
* [ES-1042]: Group title and follow-up generation with the agent conversation helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3538
* Auto promote: a soak day needs a passing Dev Next E2E suite by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3535
* [ES-1081]: Check lifespan worker startup without patching private loops by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3539
* [ES-1042]: Group evaluation writes, reports and skill preview receipts by run by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3540
* [ES-1042]: Group catalog draft and content writes with their resource assignments by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3541
* [ES-1042]: Keep foreground approval dispatch with tools and check parked waits in conversations by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3542
* Retire the reverted AgentflowDesigner rows and name /agents skip causes by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3545
* Bound the user budget baseline read to its period by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3546
* fix(runtime): treat a chat deleted mid-turn as expected when settling and recording metrics by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3544
* [ES-1042]: Bind standalone conversation writers in the agent runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3543
* [ES-1042]: Keep goal persistence and in-session writes together by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3547
* [ES-1042]: Keep the settings writer with the settings reader and tenant store by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3548
* [ES-1042]: Keep draft preview results beside the evaluation runs that produce them by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3549


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.11.0rc2...v0.12.0rc1

## [0.11.0rc2] - 2026-12-14

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.8.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.

<!-- Release notes generated using configuration in .github/release.yml at v0.11.0rc2 -->

### What's Changed
#### Other changes
* [ES-1042]: Place goal jobs and follow-up runners with their runtime owners by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3484
* [ES-1042]: Group agent setup, delegated turns and follow-ups with the runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3485
* [ES-1042]: Move the tool catalog service into the tools package by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3486
* [ES-1042]: Keep model parameter receipts with the LLM runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3487
* [ES-1094]: Make preflight reject invalid PostgreSQL passwords like CI by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3488
* [ES-1041]: Share model, usage and tool contracts without loading their services by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3467
* [ES-1041]: Share turn ownership and storage checks across agents and workers by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3491
* [ES-1042]: Group outbox registration, recovery and timing with their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3489
* fix: close cancelled follow-up streams before releasing their writer by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3386
* [ES-1041]: Separate durable writer checks and agent request inputs from orchestration by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3492
* [ES-1042]: Group Agent Lab recommendation jobs and resource reads with their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3493
* [ES-1042]: Move relationship reads and resource tool requirements into the agent catalog by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3495
* [ES-1041]: Separate tenant readiness, artifact writes and prompt settings from orchestration by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3494
* [ES-1094]: Run database checks in smaller batches and isolate Redis pressure tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3498
* [ES-1042]: Keep prompts, delegation and foreground steps with the agent runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3496
* [ES-1094]: Load the registered suite collection settings from the manifest by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3499
* [ES-1042]: Keep prompt composition estimates with the scheduled worker by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3502
* [ES-1111]: Auto promote waits for a newer rc instead of failing on a superseded failed cut by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3500
* [ES-1042]: Keep scope configuration overrides with scope storage by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3503
* [ES-1041]: Separate conversation replay and tenant catalogs from live agent execution by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3497
* [ES-1041]: Move goal checks and root follow-ups beside the agents that run them by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3506
* [ES-1042]: Finish saving partial replies when a stop interrupts the last write by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3505
* [ES-1042]: Keep tool pre-authorization contracts in the approvals package by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3504
* [ES-1042]: Group image generation with the tool that selects image models by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3508
* [ES-1042]: Keep speech synthesis with first-party podcast audio by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3509
* [ES-1042]: Keep runtime session issuance with extension request handling by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3510
* [ES-1042]: Group the Agent Lab API helpers for candidates, comparisons and promotion by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3511
* [ES-1041]: Move conversation events, tool requirements and background notices into their owning packages by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3507
* [ES-1094]: Keep the Bedrock test server isolated from earlier tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3512
* [ES-1041]: Separate model accounting, agent registration and job scheduling from their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3514
* [ES-1041]: Separate logging, draft attachments and tenant setup from their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3515
* [ES-1042]: Group conversation history, retries and viewer warnings with the chat API by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3513
* [ES-1042]: Keep goal waits, wakes and turn checks with their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3517
* [ES-1042]: Group message delivery and retained cancellation with conversation jobs by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3518
* [ES-1042]: Move tool assignments and configuration snapshots into the agent catalog by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3519
* Lift four Agent Lab setup limits by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/3501
* [ES-1041]: Move database operations into stores and block framework dependency violations by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3516
* [ES-1042]: Keep approval checks and waits with tool dispatch by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3520
* [ES-1042]: Keep custom artifact prompts with the renderer and draft saves with the API by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3521
* [ES-1042]: Keep agent resource drafts with the configuration code that saves them by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/3522


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.11.0rc1...v0.11.0rc2

## [0.10.0rc18] - 2026-12-13

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.7.0.dev12`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`.
>
> - From `0.7.0.dev13`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`.
>
> - From `0.8.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`.
>
> - From `0.9.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`.

<!-- Release notes generated using configuration in .github/release.yml at v0.10.0rc18 -->

### What's Changed
#### Other changes
* Pin EvalImproverAgent to Claude Opus 5.5 by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/3444


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.10.0rc17...v0.10.0rc18

## [0.9.0rc1] - 2026-12-08

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.4.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0446_retire_gpt_image_15`, `0453_resource_author`.

<!-- Release notes generated using configuration in .github/release.yml at v0.9.0rc1 -->

### What's Changed
#### Other changes
* ci(migrations): lock merged migration history in versions.lock (MIG-2, C19) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2927
* Allow complete Bugspray workflow suites to finish by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2837
* Release 0.8.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow/pull/2934
* Central route authorization policy registry + mutating-route gate (SEC-2, C26) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2931
* Revert the CORE_EVAL_TIMEZONE re-export from framework.evals.reference by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2928
* Make evaluation question set creation idempotent by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/2942
* ci: always run CI and quickstart so required checks report on docs-only changes by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2939
* Rules engine: one runner, one baseline, one file per rule by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2938
* fix(stop): stopping an agent also stops the updates it was in the middle of sending by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2945
* ci(extensions): snapshot the public extension API; examples/docs import public roots only (LAYER-3, C24) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2935
* ci(layering): import contracts with explicit edge baselines (LAYER-1, LAYER-2, OBS-3; C23) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2933
* Delete 23 unused functions, classes and members (ORG-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2946
* OBS-1/OBS-2: annotate instead of log-and-reraise in postgresql.py by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2952
* OBS-2: event names for batch, execution and cancellation logs by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2955
* rules: QRY-1/3/4 gates on the rules engine (B11) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2930
* feat(config): env-flag registry with remove-by enforcement + generated configuration reference (CFG-1, CFG-4; C28) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2937
* feat(database): runtime nested-lease detector in TenantDatabaseRegistry.session (C21, QRY-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2932
* Aggregate feedback quality over Analytics date bounds by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/2960
* feat(database): table lifecycle registry and DATA-7 gate (C20) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2949
* Supervised background workers: supervise + run_per_tenant_poller, while-True ratcheted to 0 in block mode (ASYNC-3, C27) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2954
* Keep Chat available when personal Wiki scope is absent by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/2966
* refactor(data): hoist the 36 imports kept lazy for source-patching tests (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2861
* Rules engine stage 3: AF002-AF005, ERR-1 envelope and NEUT-1 gates become rules by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2953
* TEST-4: replace long sleeps and wall-clock asserts with events and ordering by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2947
* C30: hermetic unit and component tiers (pytest-socket, service-free conftest, diff-cover) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2951
* refactor(billing): import get_model_spec at module level in request_price_ceiling (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2961
* OBS-1/OBS-2: annotate instead of log-and-reraise in catalog mixins by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2970
* test(llm): fake LLM protocol tests at the tenant and transport seams (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2943
* TEST-2: integration prerequisites fail instead of skipping (env-skipif → 0) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2959
* [ES-1002] Export HTML review decks as PDF attachments by @zero-stroke in https://github.com/esconsulting-io/agentflow/pull/2759
* Improve KB retrieval concurrency and runtime cleanup by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2985
* Bind eval persistence tests to disposable tenants by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2987


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.8.0rc1...v0.9.0rc1

## [0.8.0rc1] - 2026-12-07

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.4.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0446_retire_gpt_image_15`, `0453_resource_author`.

<!-- Release notes generated using configuration in .github/release.yml at v0.8.0rc1 -->

### What's Changed
#### Other changes
* refactor(kb): split update_knowledge_base and create_kb_from_files (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2817
* refactor(services): split evaluation create_run into framework/evals/run_builder (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2918
* Describe every Settings field (CFG-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2915
* Fix red main: record app/auth_failures.py in the ERR-1 ratchet baseline by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2919
* Ratchet: fail when a new file relies on unrecorded move credit by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2920
* ERR-5: upload parse bugs are 500; MCP OAuth provider outage is 503 (behaviour change) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2922
* test: make the durable-dispatch user-auth test wait on the approval event, not a 5 s deadline by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2923
* mutation gate: report the fatal error and crashing thread when a suite crashes by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2924
* Release 0.7.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow/pull/2921
* refactor(app): hoist inline imports to module top (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2863
* refactor(app): move compare-variant turn fan-out out of agent_start_service (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2926
* fix(evals): keep exporting CORE_EVAL_TIMEZONE from framework.evals.reference by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2925


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.7.0rc1...v0.8.0rc1

## [0.7.0rc1] - 2026-12-07

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.4.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0446_retire_gpt_image_15`, `0453_resource_author`.
>
> - From `0.6.0rc1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0453_resource_author`.

<!-- Release notes generated using configuration in .github/release.yml at v0.7.0rc1 -->

### What's Changed
#### Other changes
* Prevent skill usage drill-ins timing out behind bulk reports by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2774
* Release 0.6.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow/pull/2773
* Release 0.4.0 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow/pull/2776
* Avoid response payload reads and broad scans in Usage reporting by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2777
* Read lifetime Usage reports from compact ledger indexes by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2779
* Maintain ledger visibility for lifetime Usage reports by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2780
* Bound lifetime Usage scans and reporting concurrency by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2781
* ci(release): promote a qualified rc to stable automatically by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2782
* fix(usage): preserve native thinking counts and image receipts by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2783
* feat(usage): report estimated prompt composition and snapshot coverage by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2785
* Unify in-chat resource authoring behind one delegated agent by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2786
* Add reviewed drafts for agents, guardrails, and knowledge bases by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2787
* Fix prompt authoring for chat-created agents by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2788
* fix(load): seed and discover the icon image fixture by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2789
* Complete knowledge-base indexing from chat authoring by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2790
* Move ES-internal material out of core (CRD-08, -11, -12, -13) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2793
* Remove a customer name from two migration comments (CRD-17) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2792
* Remove hosted-customer specifics from core tests (CQ-05) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2794
* Remove hosted-customer names from core code, docs and stack E2E config (CRD-10) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2796
* Keep admin KB configuration independent of retrieval selection by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2797
* chore(oss): retire shared-alpha reconciliation evidence from core (CRD-09) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2795
* chore(app): QRY-5 reasons on S608 SQL fragment sites in app/ by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2798
* ci(quality): shrink-only code-quality ratchet (ORG-1, QRY-5, LAYER-1, ASYNC, CFG-1, ERR-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2803
* chore(cq): annotate ASYNC109 false positives in runtime packages (ASYNC-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2800
* fix(services): keep the loop free in S3 upload wait, own the secrets cleanup task (ASYNC-1, ASYNC-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2801
* refactor(platform): clear ASYNC lint in platform packages (ASYNC-1, ASYNC-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2804
* chore(app): site-specific QRY-5 reasons on usage.py S608 waivers by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2807
* ci(migrations): run the schema drift gate on every PR (MIG-1, roadmap A1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2809
* ci(migrations): lint revisions above 0453 and fix the migration scaffold (MIG-2..5, roadmap A3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2814
* refactor(platform): split four over-complex platform functions (ORG-1, part 1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2815
* chore(lint): enable roadmap A2 ruff rules at zero violations by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2813
* Upload changed-line coverage for Bugspray merge risk by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2808
* ci(ratchet): single-site gates for streams, tables, error frames, Redis and asyncio.run (roadmap A4) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2816
* refactor(services): bind params and allowlists for SQL text (QRY-5/S608) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2806
* test(scripts): each AF### code is owned by one check script (roadmap A5) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2818
* fix(database): behaviour change — hide bound parameters in engine errors and logs (ERR-4) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2820
* refactor(platform): settle S608 in platform packages (QRY-5) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2810
* ci(neutrality): customer-name gate with an audited allowlist (NEUT-1, roadmap A7) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2823
* fix(docker): behaviour change — production-safe defaults for make start with an explicit dev opt-in (SEC-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2824
* refactor(config): read the process environment only through config/ (CFG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2827
* fix(auth): behaviour change — accept only asymmetric JWT algorithms (SEC-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2828
* refactor(platform): hoist inline imports in batch, budget, document_parsing (LAYER-1, part 1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2819
* refactor(platform): LAYER-1 hoist function-level imports (part B) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2825
* refactor(platform): split over-complex batch, MCP refresh and Slack turn functions (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2832
* Clarify shared authoring guidance and evaluate live policy behavior by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2805
* Fix startup and parser-worker import regressions by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2841
* ci(ratchet): count noqa waivers and only discarded tasks by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2826
* refactor(data): move blocking file work off async code in data packages (ASYNC-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2822
* refactor(platform): LAYER-1 hoist function-level imports (part C) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2830
* refactor(batch,budget): reduce C901 in processor and funder_rebuild (ORG-1, part 3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2842
* refactor(platform): shorten six long billing, MCP, Slack and integration functions (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2836
* ci(imports): cold-import gate with a shrink-only import-cycle baseline (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2844
* refactor(data): bind or allowlist every SQL value in data packages (QRY-5) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2821
* ci(pyright): key the warning baseline by (file, rule, message) so ORG-1 splits pass by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2846
* refactor(platform): shorten vision, custom API and batch recovery long functions (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2839
* refactor(services): hoist function-level imports that close no cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2829
* refactor(services): split timeline, goal, conversation and fence functions under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2838
* refactor(services): split cancellation and error-classifier functions under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2835
* refactor(knowledge): split prepare_render_package into named package-preparation steps (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2847
* refactor(knowledge): split build_or_load, file source load and search_chunks into named steps (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2848
* refactor(services): split chat stream and approval gate functions under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2840
* refactor(services): split follow-up, trace-phase and tenant LLM functions under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2831
* refactor(services): split agent catalog, resource catalog and KB validation under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2833
* refactor(services): split custom artifact, Agent Lab schema and tool re-registration under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2834
* refactor(services): split evaluation run report under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2843
* refactor(knowledge,memory): shorten reranker, multi-KB search, system KB sync and maintenance claim (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2849
* refactor(database): split the last C901 functions in framework/database (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2850
* refactor(knowledge): bring process_file_incrementally under 150 lines (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2852
* refactor(database): bring four long database functions under 150 lines (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2851
* Read closed-day Usage trends from existing cost aggregates by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2853
* chore(cq): annotate S608 false positives in runtime packages (QRY-5) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2799
* refactor(cq): split over-complex artifact validators into named helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2811
* perf(usage): publish weighted durations in existing daily aggregates by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2854
* perf(usage): group conversation and tool activity in fewer reads by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2855
* refactor(data): hoist function-level imports in data packages (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2845
* ci(imports): cold-import every production module and see prompt discovery's imports (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2862
* refactor(services): break the goals import cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2857
* refactor(services): hoist two cycle-free imports and waive a cross-area cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2856
* refactor(batch): split stale async job recovery into phase helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2864
* refactor(batch): extract create_job_in_session and subtree cancellation helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2866
* refactor(streaming): split SSE stream and normal-buffer processing into helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2868
* refactor(prompts): split build_blocks into selection, cache and result helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2876
* refactor(models): move Executable.run setup, cancellation and finalization into phase helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2870
* refactor(mentions): break the mentions package import cycle (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2872
* refactor(evals): move the verified metadata egress scope next to attempt verification (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2873
* refactor(batch): split provider batch pricing and batch/submission jobs out of long functions (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2869
* refactor(billing): split provider dispatch admission and usage recording into helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2874
* refactor(integrations,attachments): split offer_integrations and ingest_file (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2878
* fix(extensions): behaviour change — reject unauthenticated extension routes at mount (SEC-2, CQ-005) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2881
* refactor(services): break the misc pairs import cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2860
* chore(imports): enforce 'framework/app load no bundled content' as a LAYER-2 layer contract by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2884
* refactor(first_party,mcp): split model_council, run_panel_deliberation and update_server (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2875
* chore(ratchet): credit a new file with violations moved out of the rest of its diff by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2882
* refactor(batch): split async-job dispatch, background job lifecycle and KB ingest steps (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2871
* refactor(platform): hoist imports whose cycles are gone and label the lazy facade (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2883
* docs(extensions): extension routers carry HTTP routes only by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2885
* refactor(budget): split funder enrollment, delivery, rebuild and retirement into helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2877
* refactor(mcp): break the mcp package import cycle (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2886
* refactor(services): break the brand import cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2865
* chore(ratchet): CONN-3 gate on HTTP/AWS client construction outside factories by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2892
* chore(schema): gate schema conventions over Base.metadata with a shrink-only baseline (B13, DATA-1..6) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2890
* ci(load): gate checkout budgets on pull requests with a serial-only run (CONN-1, A6) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2887
* test(config): ratchet Settings field descriptions and SecretStr secrets by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2894
* fix(secrets): no AWS credentials means Secrets Manager is absent, not down by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2897
* refactor(batch): break the processor <-> internal_wake_jobs import cycle (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2889
* chore(gates): error-envelope gate (ERR-1, gate only) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2895
* refactor(models): move Executable.run streaming loop and failure path into phase helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2880
* refactor(services): break the outbox import cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2858
* chore(ratchet): OBS-1/OBS-2 logging gates by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2893
* refactor(models): drop the unused framework.models lazy facade (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2891
* chore(ratchet): CFG-1 gate on settings-module imports by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2899
* refactor(models): import execution_service at load now that its executable edge is type-only (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2901
* chore(ratchet): ERR-5 broad-catch gates by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2896
* chore(ratchet): ORG-1 function-length measures the body only by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2900
* Quickstart reads platform provider keys from the environment by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2905
* fix(app): move blocking upload file I/O off the event loop (ASYNC-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2802
* refactor(extensions): make the public facade lazy and hoist admitted_runtime_identity's imports (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2902
* refactor(batch): move the subtree-cancellation job runner into its own module (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2904
* ci: no-AWS README quickstart e2e (A6) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2898
* refactor(batch): move parse_metadata_dict to a leaf module and drop completion_callback's lazy import (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2903
* ci: tenant routing context-mode leg (main, nightly, tenant-routing PRs) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2888
* refactor(evals): move the eval environment registry into its own module (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2906
* test: bind the tenant in tests that relied on the TENANT fallback (SEC-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2907
* chore(decorators): label provider-runtime cold-load waivers accurately (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2908
* refactor(cq): split provider request builders and attachment text search into helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2812
* refactor(first_party): import the extension loader at load; lazy artifacts facade and content-kind leaf break the cycle (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2909
* refactor(services): break the approvals import cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2859
* fix(cold-imports): never preload ddtrace in the process the worker forks from by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2911
* refactor(models): move event models to framework.models.events so executable imports trace_phases at load (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2912
* chore(ratchet): lock in 19 shrunk baseline entries by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2910
* Type the five plain-str secret settings as SecretStr (behaviour change) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2914
* refactor(services): break the root-turn/fences import cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2917
* Report auth-path infrastructure failures as 503, not 401/403 (ERR-5, behaviour change) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2916


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.6.0rc1...v0.7.0rc1

## [0.4.0] - 2026-12-04

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.3.0a211`: applies migrations declared not backward compatible: `0439_remove_mcp_credential_scope_policy`.

<!-- Release notes generated using configuration in .github/release.yml at v0.4.0 -->

### What's Changed
#### Other changes
* fix(load): stop reusing the seed coroutine's name for a cycle step by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2742
* Release 0.3.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow/pull/2747
* fix(mcp): refuse re-importing an imported MCP tool as 409 mcp_tool_already_imported by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2745
* ci(load): fit the CI chat load to the runner and hold chat turns to the CI count by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2741
* ci(stack-e2e): report failing tests and the job link in the Bugspray result by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2746
* e2e: declare changePaths for each Bugspray registered suite by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2748
* ci(registered-suites): make the Bugspray dispatch's non-stack suites run like ci.yml by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2743
* ci: record serial durations as the mean of module-sharded runs by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2744
* [ES-998] Stop budget recovery from filling Redis with obsolete receipts by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2706
* perf(chat): restore bounded history and prompt-memory reads by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2719
* perf(billing): restore atomic provider admission preparation by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2722
* [ES-1000] Render agent citations as readable links in Slack by @zero-stroke in https://github.com/esconsulting-io/agentflow/pull/2752
* perf: remove redundant SQL checkouts from chat turns by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2750
* fix(release): qualify complete baseline assets after startup enrollment by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2754


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.3.0rc1...v0.4.0

## [0.6.0rc1] - 2026-12-04

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.5.0.dev1`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.
>
> - From `0.5.0.dev2`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.

<!-- Release notes generated using configuration in .github/release.yml at v0.6.0rc1 -->

### What's Changed
#### Other changes
* ci(release): cut a release candidate every weekday and promote it after one working day by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2767
* docs(release): count later dev-next builds that contain an rc toward its soak by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2769
* fix(release): wrap the evidence.py docstring to the 120-character limit by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2771
* Release 0.5.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow/pull/2770
* Add tenant-managed icon libraries and safe image delivery by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2768


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.5.0rc1...v0.6.0rc1

## [0.5.0rc1] - 2026-12-04

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.4.0rc1`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.
>
> - From `0.5.0.dev1`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.
>
> - From `0.5.0.dev2`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.

<!-- Release notes generated using configuration in .github/release.yml at v0.5.0rc1 -->

### What's Changed
#### Other changes
* perf(billing): restore legacy continuous drains and idle polling by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2718
* Release 0.4.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow/pull/2758
* perf(chat): restore live credentials and redaction fast paths by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2725
* Preserve completed runs through transient database admission by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2760
* Retire GPT Image 1.5 and support GPT Image 2.6 by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2761
* Fix embedding cache metric test credentials by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2762
* Persist eval run names and unify reasoning defaults by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2763
* Use agent-owned model and reasoning for delegated calls by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2765
* feat(usage): report skill bundle and file usage by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2766


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.4.0rc1...v0.5.0rc1

## [0.4.0rc1] - 2026-12-03

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.3.0a211`: applies migrations declared not backward compatible: `0439_remove_mcp_credential_scope_policy`.

<!-- Release notes generated using configuration in .github/release.yml at v0.4.0rc1 -->

### What's Changed
#### Other changes
* fix(load): stop reusing the seed coroutine's name for a cycle step by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2742
* Release 0.3.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow/pull/2747
* fix(mcp): refuse re-importing an imported MCP tool as 409 mcp_tool_already_imported by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2745
* ci(load): fit the CI chat load to the runner and hold chat turns to the CI count by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2741
* ci(stack-e2e): report failing tests and the job link in the Bugspray result by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2746
* e2e: declare changePaths for each Bugspray registered suite by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2748
* ci(registered-suites): make the Bugspray dispatch's non-stack suites run like ci.yml by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2743
* ci: record serial durations as the mean of module-sharded runs by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2744
* [ES-998] Stop budget recovery from filling Redis with obsolete receipts by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2706
* perf(chat): restore bounded history and prompt-memory reads by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2719
* perf(billing): restore atomic provider admission preparation by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2722
* [ES-1000] Render agent citations as readable links in Slack by @zero-stroke in https://github.com/esconsulting-io/agentflow/pull/2752
* perf: remove redundant SQL checkouts from chat turns by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2750
* fix(release): qualify complete baseline assets after startup enrollment by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2754

### New Contributors
* @github-actions[bot] made their first contribution in https://github.com/esconsulting-io/agentflow/pull/2747

**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.3.0rc1...v0.4.0rc1

## [0.3.0rc1] - 2026-12-03

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.3.0a211`: applies migrations declared not backward compatible: `0439_remove_mcp_credential_scope_policy`.

<!-- Release notes generated using configuration in .github/release.yml at v0.3.0rc1 -->

### What's Changed
#### Other changes
* docs(release): automatic Syncly pin PRs by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2709
* release: rc and stable channels, promotion, Release PRs and manifest v2 (stage 3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2710
* fix(worker): admit completion batches that carry no operation by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2712
* fix(kb): insert the KB row before uploading its originals on create-from-files by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2713
* test(e2e): stack E2E on main: per-PR lane, release-gate workflow, Bugspray suites, nightly real-provider lane by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2716
* Bump lxml-html-clean to 0.4.7 (CVE-2026-141555) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2729
* ci: fold small policy jobs into lint and test, run 14 database shards by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2715
* ci: run load profiles nightly instead of on PRs, retire shared alpha reconciliation by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2728
* fix(tenants): drop a force-deprovisioned database WITH (FORCE) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2726
* release-cut: full e2e before tagging, self-derived rehearsal baselines, prominent migration risk by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2717
* chore(bugspray): point suites at every flow their tests exercise by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2731
* ci: run the mutation gate, maintenance model and sandbox smoke only when their code changes by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2727
* ci: run the safety replay on PRs only when the eval code it replays changes by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2732
* Release rehearsal: upgrade a tenant populated through each baseline's own API by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2734
* test(stack-e2e): fix the real-provider journeys' tool and KB assertions by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2739
* chore(bugspray): declare the runner-local environment the registered-suites policy provides by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2740
* ci(stack-e2e): make Bugspray the only per-PR e2e gate by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2730
* test: move database-free tests to the unit lane and refresh serial durations by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2733
* test: build the session database while pytest collects by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2736
* fix(load): make load profiles green: local stack, real-turn seeding, harness drift, measured budgets by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2714
* ci: trim fixed setup in the database shards by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2735
* ci: shard database tests by whole module so each shard imports only its own by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2737


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.3.0a216...v0.3.0rc1

