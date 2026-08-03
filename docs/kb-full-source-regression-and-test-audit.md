# KB Full-Source Regression and Test Audit

## Outcome

A live mixed upload of PDF, DOCX, XLSX, PPTX, and TXT reported five accepted files while only the PDF was persisted. The existing suite stayed green because it tested format classification, individual parsers, serialization helpers, and mocked reads in isolation. No test crossed the boundary where one upload becomes persisted KB documents and then becomes agent-readable source content.

The regression test now follows that production boundary. It creates one heterogeneous KB with real files, runs the production creation and indexing runtime against migrated PostgreSQL/pgvector, verifies five distinct persisted source identities, and reopens every source through its persisted `kb://<kb_id>/<document_id>` locator. Only the embedding provider and object-store transport are deterministic stand-ins; source selection, parsing, indexing, persistence, authorization, locator resolution, and source extraction remain production code.

Legacy binary `.doc` and `.ppt` files were also removed from the accepted-upload list. The configured parsers only support OOXML `.docx` and `.pptx`; accepting the older formats created a false contract that failed later during ingestion or source recovery.

## Production contracts covered

| Contract | Evidence required from the test |
|---|---|
| Heterogeneous upload | One creation run contains PDF, DOCX, XLSX, PPTX, and TXT and persists all five source identities. |
| Agent source recovery | Every persisted document locator returns a sentinel that exists only in that source file. The XLSX sentinel is after row 1,000 so a preview cannot satisfy the assertion. |
| Large source | A KB source larger than the former 262,144-character history limit reaches the real `ToolExecutor` history boundary without the generic preview wrapper. |
| Context safety | The complete next-request inputs include recent conversation history, system messages, runtime context, tool definitions, and the configured response reserve; the resulting request stays within the model window. Context truncation ends on a complete extracted line and returns that exact next-line cursor, so the omitted suffix remains recoverable. |
| Graceful overload | No remaining context and unavailable token accounting produce explicit non-retryable context-budget errors instead of injecting unmeasured content or crashing. |
| Pagination | Consecutive reads of a five-million-character persisted source overlap neither pages nor omit the boundary line. |
| Existing file behavior | A normal workspace `read_file` result still uses the generic bounded-history behavior. |
| Temporary files | Failures before a structured source is written and after its parser starts both close/remove owned temporary resources. |

## Tests removed or consolidated

The audit removed new tests that asserted private helpers, duplicated stronger coverage, or checked presentation details without proving a user-visible contract:

- direct result-serialization wrapper tests;
- file-extension mapping cases that stopped before KB construction;
- separate parser tests for each structured format after the production-flow test exercised those parsers through persisted sources;
- mock-heavy structured `read_file` cases that manually rewrote one database row;
- a mocked authoritative-source test superseded by the database-backed persisted-source flow;
- an exact `ToolError.tool_name` assertion with no product behavior behind it;
- duplicate truncation tests that exercised the same helper boundary;
- exact prose and private payload-shape assertions where an error type, persisted identity, content sentinel, or token ceiling expresses the contract.

The remaining lower-level tests exist only where the higher-level flow cannot reliably force the condition: token-counter failure and temporary-file cleanup at specific failure points.

## Required regression-test standard

A production regression test must fail because the user-visible or persisted contract is broken, not because an internal call count, helper name, implementation sequence, or exact explanatory sentence changed.

For KB ingestion and retrieval changes:

1. Cross the owner-to-consumer boundary: upload/source selection -> processing/indexing -> persistence -> agent locator -> source read.
2. Use the real database schema and vector dimensions when persistence behavior is part of the failure.
3. Mock only nondeterministic external boundaries. A stand-in must preserve the production contract it replaces, including exact source bytes and embedding dimensions.
4. Assert durable identities, authorization outcomes, source-only sentinels, explicit error types, pagination continuity, or measured context limits.
5. Delete a lower-level test when a higher-boundary test proves the same failure mode, unless the lower test uniquely forces an otherwise unreachable error path.
6. Reproduce every production incident at the highest practical automated boundary before considering the fix protected.

Passing counts and line coverage are not acceptance criteria. A green suite is useful only when its tests are capable of failing for the regressions the product has actually experienced.

## Verification gate

The merge gate for this change is:

- focused unit tests for execution-history context fitting and resource cleanup;
- the complete database-backed `read_file` integration file on migrated PostgreSQL/pgvector;
- lint on every changed Python file;
- the full unit suite after the focused failures are green;
- authenticated in-app browser and live API proof for the uploaded files and large-source payloads when a live environment is available.

The browser/API run is complementary evidence, not a substitute for the durable regression test: it proves the deployed request path, while the database-backed test makes the original data-loss failure repeatable in CI.
