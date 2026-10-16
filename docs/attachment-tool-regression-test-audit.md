# Attachment tool regression-test audit

This audit covers the attachment-routing change and the nearby file-tool tests. Test count and coverage percentage are not success criteria; each retained test must protect a production behavior.

## Production scenarios and evidence

| Scenario | Owner boundary | Evidence | Why it earns its place |
| --- | --- | --- | --- |
| Email metadata to attachment content | `get_email`/`email_threads` -> `get_email_attachment` | `tests/unit/framework/test_eval_environment_dispatcher.py::test_core_fixture_attachment_returns_readable_live_contract`, `tests/unit/tools/test_emails_tools.py::test_get_email_attachment_returns_bounded_text_preview`, plus the `core_emails_attachment_01` eval traces | Catches the exact-ID, provider ownership, truncation, and final-content failures seen in production. |
| Non-text email attachment | `get_email_attachment` parser/output contract | `tests/unit/tools/test_emails_tools.py::test_get_email_attachment_returns_metadata_only_for_image` | Prevents invented text when the tool correctly returns metadata only. |
| Uploaded-file authorization and read | `search_attachments`/`read_file` -> attachment access checks | `tests/unit/tools/test_search_attachments_authorization.py` | Protects the security boundary and the valid generic-file path. |
| Workspace browsing | `list_directory` -> isolated workspace | `tests/unit/tools/test_search_attachments_authorization.py::test_list_directory_allows_workspace_root` and the description contract test | Confirms directory browsing remains distinct from uploaded/provider attachment search. |
| Workspace read bounds | `read_file` -> isolated workspace | `tests/unit/tools/test_search_attachments_authorization.py::test_read_file_caps_workspace_content` | Protects the production read-size limit without depending on checkout contents. |
| KB source reads | `read_file(kb://...)` -> KB access/read path | `tests/integration/tools/test_read_file_kb.py` | Exercises the real persistence and authorization path for a separate `read_file` namespace. |
| Parent delegation | Runtime child overlay -> child operation -> parent synthesis | `tests/unit/framework/test_agent_invocation_mode.py` and the targeted eval traces | Verifies the prompt contract and observes the real delegated tool sequence; an automated test of arbitrary model planning is intentionally not substituted for eval coverage. |

## Removed low-signal coverage

`tests/integration/external_services/test_multi_model_file_operations.py` was removed because it did not test model behavior or provider variance. Its `model_provider` parameter only changed labels while the test called Python tool functions directly. It also depended on incidental checkout contents, accepted empty-state strings, and included assertions such as `len(result) >= 0`.

Its useful service-level cases were already covered more directly by workspace, authorization, and KB integration tests. Actual model variance belongs in the eval runner, where a model is dispatched and the trace records the selected tools and final answer.

## Retention rules

- Keep tests that exercise a real user/system flow, an owner-boundary contract, or an authorization/failure invariant.
- Assert stable IDs, content, access decisions, and failure behavior—not merely non-empty output.
- Do not use provider labels as a substitute for an LLM call.
- Do not snapshot entire prompt paragraphs. Test runtime prompt inclusion/exclusion and validate model-facing behavior with traces.
- Record uncovered behavior as a gap rather than adding a weak assertion to make the suite look complete.
