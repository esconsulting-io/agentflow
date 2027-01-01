"""Names Core reaches dynamically, which vulture cannot see (rulebook ORG-3).

List each name as ``_.name`` in ``DYNAMIC`` with a comment giving how it is reached. Vulture counts ``_.name`` as a use.
"""

from typing import Any

_: Any = None

DYNAMIC = (
    _.website_images,  # Pydantic serializes this for visual-identity.md.j2 and presentation_images.
    _._is_absolute_iri,  # jsonschema calls it for the "iri" format (agentflow_core/model_requests/response_formats.py)
    _._is_iri_reference,  # jsonschema calls it for the "iri-reference" format, registered beside the one above
    _.converter,  # pydub reads AudioSegment.converter for podcast audio import and export
    _.create_module,  # importlib calls the alias loader before exec_module
    _.do_ping,  # SQLAlchemy dialect hook (agentflow_core/database/asyncpg_dialect.py) called by the pool's pre-ping
    _.ffmpeg,  # pydub's AudioSegment.ffmpeg alias for the configured executable
    # called by the dynamically loaded agentflow_core/bundled/prompts/dynamic/company_context/PROMPT.py
    _.get_tenant_overview,
    _.get_tokenizer,  # chonkie embedding-handler hook (agentflow_core/knowledge/chunking.py)
    _.model_post_init,  # pydantic model hook
    _.pycache_prefix,  # the interpreter reads sys.pycache_prefix, set per forked suite by mutation_forkserver.py
    _.pytest_collection_finish,  # pytest discovers the preflight_partitions selection hook by name
    _.pytest_collection_modifyitems,  # pytest lets scripts/local_tests/progress.py order the collected tests
    _.pytest_collectreport,  # pytest reports collection errors to scripts/local_tests/progress.py
    _.pytest_configure,  # pytest lets scripts/local_tests/progress.py register its event writer
    _.pytest_fixture_setup,  # pytest discovers the preflight_pytest profiling plugin hooks by name
    _.pytest_load_initial_conftests,  # pytest lets scripts/changed_coverage_plugin.py start before product imports
    _.pytest_make_collect_report,  # pytest tells scripts/local_tests/recorder.py that a test module loads
    _.pytest_runtest_protocol,  # pytest tells scripts/local_tests/recorder.py when a test starts and ends
    _.record_child,  # the .pth file that scripts/local_tests/recorder.py installs calls it in child processes
    _.pytest_runtest_call,  # pytest lets scripts/local_tests/progress.py limit how long a test function may take
    _.pytest_runtest_logreport,  # pytest reports worker phase duration to preflight_pytest
    _.pytest_runtest_logstart,  # pytest tells scripts/local_tests/progress.py which test starts
    _.pytest_runtest_makereport,  # pytest passes each setup, call and teardown report to mutation_probe
    _.pytest_runtestloop,  # pytest signals the start of test execution to mutation_probe
    _.pytest_sessionfinish,  # pytest flushes preflight_pytest counters on each worker
    _.pytest_testnodedown,  # xdist hands each worker's lines to scripts/changed_coverage_plugin.py
    _.pytest_xdist_node_collection_finished,  # xdist reports the collected count to scripts/local_tests/progress.py
    _.popen,  # execnet waits for and kills the forked worker of scripts/local_tests/forked_workers.py through it
    _.RETAINED_EVIDENCE_TABLES,  # read from source by rules/data_6_unreferenced_table.py (DATA-6), never imported
    _.RETIRED_TABLES,  # read from source by rules/data_6_unreferenced_table.py (DATA-6), never imported
    _.register_scoped_config_section,  # extension contribution API, documented in docs/scope-references.md
    _.scoped_cache_coverage,  # setup(af) calls af.budgets.scoped_cache_coverage (docs/guides/extensions/scopes.mdx)
    _.result_preview,  # ToolDraftPreviewReceipt.model_dump_json() persists this field for the draft preview endpoint
    _.rollback_revision,  # source_change_receipt reads AgentLabSourceChange fields by name after the rollback flush
    _.rolled_back_by_user_id,  # SQLAlchemy flushes the actor required by the agent_lab_source_changes rollback check
    _.server_info_stamp,  # overrides the MCP SDK server property that stamps server identity
    _.set_exc_info,  # ddtrace span interface implemented by the no-op span (agentflow_core/observability/_noop.py)
    _.stop_authority,  # SQLAlchemy flushes the authority checked by ck_client_request_fence_stop_authority
    _.stop_requested_by_user_id,  # the same fence constraint checks the requester against the owner on flush
    _.tempdir,  # tempfile reads tempfile.tempdir, reset per forked suite by mutation_forkserver.py
    _.UNREFERENCED_TABLE_ALLOWLIST,  # read from source by rules/data_6_unreferenced_table.py (DATA-6), never imported
    _.view_action,  # setup(af) calls af.slack.view_action to register a modal button (docs/extension-reference.md)
    _.view_submission,  # setup(af) calls af.slack.view_submission for that modal's callback_id (same doc)
    _.upsert_agent,  # store API that extension repositories call; Core itself converges agents in batches
    _.YouTubeClientSingleton,  # registered by the @client decorator; resolved by name "youtube"
)

# Hooks the test harness (tests/conftest.py) calls on Core modules. Vulture scans Core only, so it cannot see them.
TEST_HARNESS = (
    _.clear_platform_identity_cache,  # tests/unit/framework/test_bedrock_identity.py resets the identity cache
    _.CLOSED_VOCABULARY_COLUMNS,  # tests/unit/framework/test_closed_vocabularies.py holds every CHECK to it (CQ-035)
    _.recorded_sites,  # tests/conftest.py reads nested-lease sites after each test (QRY-2 detector)
    _.reset_recorded_sites,  # tests/unit/framework/test_nested_leases.py clears recorded sites around each test (QRY-2)
    _.restore_declared_shared_integration_requirements,  # test_shared_integration_grants.py isolates requirements
    _.set_nested_lease_policy,  # tests/conftest.py sets the nested-lease policy for the session (QRY-2 detector)
    _.site_key,  # tests/conftest.py keys nested-lease sites without line numbers (QRY-2 detector)
)

# Reviewed-exception APIs: Core code opts in by calling them; the guard's error message names them.
ESCAPE_HATCHES = (
    _.allow_nested_lease,  # named by NestedLeaseError as the way to allow a reviewed nested lease (QRY-2)
)

# python-docx serializes paragraph properties to the exported Word document.
WORD_PARAGRAPH_PROPERTIES = (_.keep_with_next, _.space_before, _.space_after)

# ReportLab reads these chart, legend and series properties while drawing report exhibits.
REPORTLAB_PROPERTIES = (
    _.categoryNames,
    _.forceZero,
    _.visibleGrid,
    _.gridStrokeColor,
    _.deltay,
    _.columnMaximum,
    _.fillColor,
    _.isLine,
    _.strokeColor,
    _.strokeWidth,
)
