# Attachment tool regression-test audit

This audit covers the attachment-routing change and the nearby file-tool tests. Test count and coverage percentage are not success criteria; each retained test must protect a production behavior.

## Production scenarios and evidence

| Scenario | Owner boundary | Evidence | Why it earns its place |
| --- | --- | --- | --- |
| Email metadata to attachment content | `get_email`/`email_threads` -> `get_email_attachment` | `tests/unit/framework/test_eval_environment_dispatcher.py::test_core_fixture_attachment_returns_readable_live_contract`, `tests/unit/tools/test_emails_tools.py::test_get_email_attachment_returns_bounded_text_preview`, plus the `core_emails_attachment_01` eval traces | Catches the exact-ID, provider ownership, truncation, and final-content failures seen in production. |
| Non-text email attachment | `get_email_attachment` parser/output contract | `tests/unit/tools/test_emails_tools.py::test_get_email_attachment_returns_metadata_only_for_image` | Prevents invented text when the tool correctly returns metadata only. |
| Uploaded-file authorization, paging and read-back | `search_attachments`/`read_attachment`/`write_file`/`edit_file` -> attachment access checks and history-sized pages | `tests/integration/tools/test_attachment_tools.py` | Runs the production tools on a disposable tenant: scoping, cursor continuation (including cursors stored by the retired `read_file`), copy-on-write edits and typed storage errors. |
| Retired and deleted file tools in stored conversations | `read_file` -> `TOOL_RETIRED` redirect (kept so its stored payloads stay evictable); deleted `list_directory`/`list_knowledge_bases` -> unknown-tool error, stored calls replay and render, boot sync deactivates their rows | `tests/integration/tools/test_attachment_tools.py::test_stored_calls_to_retired_and_deleted_tools_execute_nothing`, `tests/integration/tools/test_deleted_workspace_listing_tools.py`, `tests/e2e/tools/test_kb_files_e2e.py` | Proves a replayed pre-split conversation keeps working: a re-issued `read_file` names its replacement, a re-issued deleted tool fails without executing, and old calls still replay and render. |
| KB source reads | `read_kb_document(kb://...)` -> KB access/read path | `tests/integration/tools/test_read_kb_document.py` | Exercises real ingestion, authorization and paging of KB source documents. |
| PowerPoint source fidelity | KB source reader -> attachment preview/full read | `tests/unit/framework/test_powerpoint_attachments.py` | Protects shared extraction of grouped text, tables, native chart values, speaker notes, stable slide numbers, explicit image limitations, corrupt-file failure, and full retrieval beyond the preview limit. Visual transcription is not enabled by this parser. |
| Slide images reach the answering model | `view_slides` -> `Agent.chat` provider request | `tests/unit/framework/test_slide_deck_vision.py` | Checks selected physical slide PNGs in the real model-request boundary, exact source matching, untrusted-document guidance, history without pixels, permission rechecks, changed assets, text-only notice and large-result previews. One-slide and eight-slide views require the same two archive reads. |
| Image-only slide discovery | Shared prepared deck -> KB chunks and full source | `test_native_and_ocr_publish_in_their_physical_slide_chunks`, plus local macOS/Linux converter probes | Protects OCR text and physical slide identity in searchable chunks and saved source evidence. The Linux probe renders a screenshot, notes and a hidden slide with networking disabled. |
| Background preparation lifecycle | Upload-ready state -> durable queue -> worker terminal state | `test_ingest_file_persists_the_bounded_excerpt_used_by_hover_reads`, `test_durable_worker_dispatches_decks_and_records_terminal_outcome`, `tests/integration/test_slide_deck_jobs.py` | Queues PPTX only after native evidence is ready, deduplicates persisted jobs, records failed assets and never resurrects a deleted source. |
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

## PowerPoint implementation verification (2026-10-28)

- Fast unit run: 12,921 passed. Final focused checks after the additional upload/I/O
  coverage and OCR text accessor cleanup: 116 passed, including existing PDF-image
  ingestion/retry coverage. These counts overlap; they are not additive.
- PostgreSQL: 14 integration checks passed against disposable local databases,
  including tool convergence, source reads and the new persistent slide job.
- SPA: 32 upload/picker checks passed in the isolated companion checkout.
- Ruff/format and whitespace checks passed. Full Pyright reports zero errors with
  existing warnings; focused checking of all new runtime modules reports zero
  errors and zero warnings. The lockfile is consistent; Alembic retains one head.
- Four temporary negative mutations were executed: omit request images, bypass
  attachment authorization, drop OCR text, and accept a changed asset checksum.
  Each authoritative test failed for its intended reason. All mutations were
  restored and the focused tests passed afterward.
- A live `gpt-5.4-mini-2026-03-17` smoke check used the already-approved Hydrogen
  deck. The model chose slides 3/4/5 and correctly identified the two chart colors
  using the actual `view_slides`/image-hydration path. The test used an in-memory
  object store and full native/OCR context: it does not certify deployed storage,
  autonomous KB retrieval quality or a production latency SLA. Local preparation
  took 2.33 seconds and the two model requests took 3.08 seconds combined.
- No hosted CI, deployment or existing-KB rebuild was performed. Browser UI QA
  was not repeated; picker behavior is covered by the companion component tests.

## Adversarial PR review (2026-10-28)

Three independent reviewers found and helped correct six material gaps:

- Cache identity now includes the published original SHA and renderer policy
  (`slides-v2`), including when KB storage reuses an object key. Local bytes and
  cached manifest identity are both checked; the same-key replacement regression
  proves a new render is selected rather than prior visuals.
- SVG reaches LibreOffice only as a PNG generated from in-memory bytes. Linked
  SVG resources, active/unsupported image assets and declarations are rejected.
  MIME-independent package inspection and nested package budgets cover misleading
  asset declarations. A converter-boundary test fails if preprocessing is bypassed.
- Active slide batches survive intervening tools/continuations. Before replacing a
  batch, the answering model must supply observations bound to the prior selection;
  a 24-slide non-chaining-provider test proves those checkpoints survive replay.
- Package/OCR threads retain preparation capacity during first and repeated
  cancellation. Four deterministic thread-event cases protect that ownership.
- Cached OCR preview truncation propagates to prompt, viewer and HTTP responses.
  The three endpoint regressions fail if returned metadata propagation is removed.
- Safe preparation diagnostics preserve actionable limits/dependency messages for
  valid files. The obsolete notes-removal rebuild test was replaced with a real
  retained-original upgrade test covering notes, OCR, atomic publication and receipts.

The hardened fast unit run passed 12,941 tests. Isolated PostgreSQL integration
runs passed 34 tests (14 capability/source/queue tests and 20 source-rebuild tests),
with no skips. Linux conversion/OCR passed with networking disabled. A renewed
live model smoke check correctly selected slides 3/4/5/6 and answered the chart
color question; this remains a smoke check with an in-memory store, not a deployed
or SLA qualification. The SPA's 32 targeted tests pass; its CI-discovered nullable
assertion was fixed without changing the existing type-error baseline.

Hosted CI is recorded on AgentFlow #1968 and SPA #3611. AgentFlow's dependency
vulnerability audit flagged unchanged ddtrace/litellm versions; those unrelated
upgrades were not folded into this feature. PRs remain in review, with no merge,
deployment or existing-KB rebuild performed.

The final corpus preparation check passed all six original/additional benchmark
PPTX files. It also caught a binary-font prefix being misclassified as XML;
package scanning now preserves non-XML binary parts while keeping declared XML
and actual image references strict. A focused font regression and the final
asset/security suites pass. No original benchmark files were modified.
