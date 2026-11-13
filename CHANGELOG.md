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
