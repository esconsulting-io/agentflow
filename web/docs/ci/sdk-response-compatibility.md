# SDK response compatibility audit

Audited the app-owned response validators after the Research Agent detail failure.
The reference is the installed `@es-agentflow/sdk@3.0.0-rc.3789`, rather than the
latest Core contract. Its generated OpenAPI SHA-256 is
`0d1db0ae350ac21f07a74b6e60abe7570d3e635386e7d2a4a7df12048ffc9053`.
The exact matching [Core OpenAPI snapshot](https://github.com/esconsulting-io/agentflow/blob/c8e04662dac8d3353b29767f7d0df61a66dd9ea7/contracts/openapi/agentflow.openapi.json)
was retrieved and its byte hash verified before comparing defaults and constraints.

The audit compared the response modules with SDK declarations and exercised 150
parsers that could be mapped to named OpenAPI schemas. Additional generated cases
exercised omitted optional fields, nested arrays, nulls, and enum alternatives.
Generation is an investigation aid: a schema-valid object can still violate a
documented cross-field or identity constraint. Those rejections were reviewed
separately, rather than removed to make generated examples pass.

## Corrections

| Area | Valid response previously rejected | Result |
| --- | --- | --- |
| Agents | Partial memory policy | Apply the published memory defaults; keep invalid supplied values rejected. |
| Conversations | Omitted creation attribution, run status, recorded attribution version or scope display name; empty feedback flags | Represent unknown attribution and run status honestly, use the recorded version default, and accept omitted display metadata. |
| Tool integrations | Omitted optional dependency arrays, capability and reason fields | Preserve availability decisions and normalize omitted descriptive fields. |
| MCP | Removed credential-scope fields, `pending_projection`, nullable discovery server name | Derive current credential ownership from authentication, retain legacy response compatibility, and keep pending credentials inactive. |
| Models | Null context window and tool capability | Preserve unknown values as null instead of failing the model catalog. |
| Knowledge bases | Omitted description, deprecated page number, document defaults or viewer source; null search timing | Load catalogs, content and documents with documented defaults, preserving unknown timing. |
| Starting prompts | Crew icon names and custom icon UUIDs | Accept the published icon pattern, retain saved identifiers through edits, and use a neutral graphic when the app cannot resolve the identifier. |
| Skill drafts | Omitted instructions, dependency lists, frontmatter and support files | Open a minimal draft with the published empty defaults. |
| Topics | Omitted active/color fields or tagging settings | Apply the published topic and tagging defaults. |
| Usage and budgets | Omitted principal presentation, recorded-cost defaults, reporting-only flag, admission strategy or user-scope default | Normalize optional metadata and documented defaults without changing monetary validation. |
| Workspace directory and scope receipts | Omitted optional provider, level, option or saved-row metadata | Keep required identities explicit and normalize optional presentation metadata. |

The agent allowlists now have compile-time coverage checks against every SDK
summary/detail field. MCP credential states have an equivalent enum coverage
check. The new minimal fixtures use `satisfies` against public SDK response types
so missing required fields and unsupported enum values fail test type checking.
The shared synthetic MCP HTTP boundary also omits the removed scope fields.

## Preserved constraints

Authorization, privacy, migration, cancellation and concurrency tests remain in
place. Unknown attribution never grants access. Recorded paths must remain
nonempty and use a supported version. Principal identity must match its usage
row. Exact and numeric monetary values must agree. Wiki pagination must agree
with its cursor, and resolved model/token fields must be consistent.

Cost's operational raw-response checks still reject missing monetary evidence
and missing explicit concurrency revisions. The SDK permits defaults in its
general DTOs, but those checks are needed before displaying verified financial
state or preparing a write. One existing assertion now accepts the revision
error from that operational guard after the general DTO parser normalizes its
optional fields; the rejection itself is preserved.

Free-form stream, trace and batch payloads cannot be exhaustively verified from
named SDK schemas. Their existing domain tests remain the regression boundary.
Local fixture tests do not establish connected authentication, backend
authorization, or production persistence.

## Verification

Run `pnpm test`, `pnpm typecheck:tests`, `pnpm lint`, `pnpm build`, and the affected
SDK browser suites. `tests/sdk-response-compatibility.test.ts` covers the corrected
contracts; the SDK browser suites cover agent prompt editing/reload, MCP settings
and catalog, knowledge-base detail, topic defaults and minimal skill drafts.

The app map records the saved-icon mode and MCP credential variants. MCP settings
and catalog use one credential-scope label helper. Hosted Bugspray blueprint and
design-rule review remains unverified when its MCP server is unavailable.
