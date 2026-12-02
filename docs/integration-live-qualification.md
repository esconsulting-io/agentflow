# Real-model integration qualification

`tests/integration/test_integration_live_journey.py` runs a genuine first `Agent.run`, an owned Add-to-agent or member OAuth Connect HTTP action, durable completion/outbox delivery, the batch follow-up worker, a fresh agent, an MCP SDK document call and a real-model answer. The synthetic document contains a codename absent from the original prompt and directory, so answering it proves that the resumed request used the newly assigned source. The test asserts one durable action request, a resolved connected event, a completed job, a source-backed answer and positive settled provider cost below $0.25.

The Connect case starts with a first-class assigned server awaiting its first import and no member credential. It uses the genuine start/callback/complete routes, synthetic provider consent, dynamic client registration, PKCE verification, encrypted user-grant persistence, first-discovery projection and imported tool assignment. The test requires an active exact flow-bound grant and a cleared initial-import flag before processing the durable continuation.

The worker remains noninteractive. After revalidating the owned resolved request and its current OAuth grant, it mints private in-memory authority limited to that tenant, member, source agent, conversation, server, grant and deterministic follow-up root. The authority is excluded from runtime/job payloads and cannot be supplied by clients. Automated runs, unattended goals and asynchronous tools remain ineligible; approval and question behavior stays noninteractive. `test_mcp_oauth_continuation.py` exercises denial and serialization boundaries against PostgreSQL.

Only the external OAuth authorization-server and MCP HTTP boundaries and the configured model credential/availability boundary are supplied by the fixture. Model choices, tool execution, directory/assignment decisions, completion, outbox, worker, agent factory, SDK protocol and PostgreSQL persistence run normally. `tests.fixtures.internal_proxy` is an actual installation extension loaded through the normal extension loader; it supplies the local installation identity required by internal tools.

Run with a private key already injected into `INTEGRATION_QUALIFICATION_OPENROUTER_KEY`:

```sh
AGENTFLOW_EXTENSION_MODULES=tests.fixtures.internal_proxy \
DATABASE_URL=postgresql+asyncpg://postgres:postgres@127.0.0.1:62491/postgres \
PROVIDER_ACCOUNTING_TEST_REDIS_URL=redis://127.0.0.1:64091/15 \
.venv/bin/python -m pytest tests/integration/test_integration_live_journey.py --no-cov -q -rP
```

The database and Redis endpoints must be private disposable local services. The standard test database guard creates, migrates and drops its own databases; it refuses connections to pre-existing tenant databases. Redis accounting keys use the fixture's tenant/funder namespace. No dotenv files are loaded by the test. The default model is `openrouter/openai/gpt-5.4-mini`; `INTEGRATION_QUALIFICATION_MODEL` can select another enabled qualification model. Never use pytest's local-variable dump with a live credential.

The companion `test_integration_directory.py` real-api cases qualify indirect documents and shipped-issues requests with automatic tool choice and repeat suppression. The parameterized full journey qualifies both Add-to-agent and member OAuth Connect paths; isolated authorization-server/database tests separately cover discovery timeout and later worker recovery. Neither test claims a live customer provider OAuth grant or browser UI qualification.
