# Custom Artifact Authoring — Session Notes

## The streaming artifact: `draft_artifact_renderer`

This folder drives the **tenant-admin custom-artifact authoring flow**. The
agent emits one `draft_artifact_renderer` artifact during a Settings-authored
conversation; the SPA watches the instance live and renders a preview from its
`content`. Save finalizes it into a real catalog row.

## Contract

- `artifact_type`: `draft_artifact_renderer` (`CUSTOM_ARTIFACT_DRAFT_TYPE` in
  `framework/artifacts/custom_renderer.py`)
- `content_schema`: `CustomArtifactDefinition` (`CustomArtifactDraftContent` alias), the A2MDX draft contract with
  `extra="forbid"`
- Draft content has exactly `{mdx: {catalog_id: "basic", source}, example_data}`; `catalog_id` is nested under `mdx`.
- `state_schema`: `CustomArtifactDraftState { stream_status?, saved: bool, saved_at?: str, saved_artifact_id?: str }`
- `supports_streaming=False`, `auto_open="on_output"`
- `actions={"saved": StateAction(timestamp_key="saved_at")}`,
  `requires_review=True`, `review_resolves_on=["saved"]`
- `agent=["ArtifactAuthorAgent"]`, `display_mode="panel"`
- `summarizer`: reports the A2MDX surface id.

## A2MDX document shape

`CustomArtifactMdxDocument { source: str, catalog_id: "basic" }`

The source string is one complete A2MDX document. The renderer parses it once
per artifact revision; there is no incremental streaming. AgentFlow handles the
artifact-level streaming at the transport layer.

```
@surface <surfaceId> [catalog=<catalogId>]

@data
<JSON object>

@root
<Component tree (JSX-like)>
```

Today only `catalog=basic` is supported. Components: `Column`, `Row`, `Card`,
`Text`, `Markdown`, `Divider`, `Image`, `Button`, `List`, `BarChart`, `Ticket`,
`Map`, `Slot`. No HTML, CSS, or JavaScript. Do not emit nested `Marker` tags —
map pins live in `@data` / `example_data` and are referenced with
`markers="{{/key}}"`. Interpolation paths are flat; runtime values use
top-level `example_data` keys, while static defaults may remain in optional
source-level `@data`. Values retain their JSON types for components that
consume structured data, and `example_data` overrides matching `@data` keys.

Full grammar and examples: `skills/artifact-authoring/references/a2mdx-grammar.md`.

## The flow

1. SPA creates a conversation with
   `origin_metadata = { "surface": "artifacts_settings", "custom_artifact_authoring": { label, description } }`
   via `POST /api/v1/conversations` (`ConversationCreateRequest`).
2. User chats with `ArtifactAuthorAgent`. The `artifact-authoring` skill
   (auto-loaded by the agent) drives it to emit exactly one
   `<draft_artifact_renderer id="...">` whose JSON body is `{mdx, example_data}`.
   Revisions re-emit the same id.
3. SPA watches artifact-instance events on that conversation; on
   `artifact_type == "draft_artifact_renderer"`, renders a live preview from
   `content.mdx.source`.
4. User clicks Save. SPA calls `POST /api/v1/artifact-types/from-draft/{draft_id}`.
   Backend validates state + content, inserts the catalog row with
   `name = "custom_artifact_<32-hex>"`, icon `ui-card`,
   `supports_streaming=False`, `actions={}`, auto-built MDX teaching prompt,
   `mdx_source` + `example_data` persisted alongside, then writes
   `saved=True`, `saved_at`, `saved_artifact_id` back into the draft instance in
   the same transaction. Returns the new `ArtifactTypeDetail`.
5. SPA invalidates local catalog cache and attaches the new artifact to an agent
   via `POST /api/v1/agents/{id}/artifacts/{artifact_id}` (artifact must be
   `available=true`).

## Routes the SPA touches

All under `/api/v1`. Catalog CRUD + attachment + chat-stream + conversation
create. `ArtifactTypeCreateRequest` accepts `mdx_source` + `example_data` for
direct A2MDX creation. Use `/from-draft/{draft_id}` to land a conversational draft, or POST
`/artifact-types` directly with `mdx_source` to skip the agent.

## Catalog row contract (from `ArtifactTypeCreateRequest`)

`name` (snake_case, ≤ 64), `description` (1–1024, no surrounding whitespace),
`label` (1–255, no whitespace), `icon` (must be an exact `SIcon.iconMap` key —
dropdown must be the SPA whitelist), `default_status`, `in_progress_status`,
`actions: dict[str, str|None]`, `requires_review`, `review_resolves_on`,
`supports_streaming`, `display_mode: "panel"|"inline"`, `summarizer_name?`,
`mdx_source?: str`, `example_data?: dict`. `PUT` for an MDX row is restricted to
`{label, description, mdx_source, example_data}` — backend rebuilds `body` from
the new spec and forces `supports_streaming=false`.

`requires_review=true` requires non-empty `review_resolves_on`; `false` requires
empty. Every `review_resolves_on` entry must also appear in `actions`. All
action names must match `^[a-z0-9_]+$`.

## What the SPA must build

1. Authoring conversation launcher (POST `/conversations` with the
   `origin_metadata` shape above).
2. Chat UI pinned to that conversation.
3. Artifact-instance watcher that filters to
   `artifact_type == "draft_artifact_renderer"`.
4. **CustomArtifactCanvas** — renders a live preview from `content.mdx.source`
   + `content.example_data` through the SPA's `A2mdxArtifactContent` component.
5. **CustomArtifactEditor** (optional) — basic MDX source editor. The artifact
   editor falls back to chat-driven authoring for the v1 release.
6. Save button → `POST /artifact-types/from-draft/{draft_id}`.
7. Catalog refresh + agent-attachment step (`POST /agents/{id}/artifacts/{artifact_id}`).
8. Icon dropdown must whitelist exactly `SIcon.iconMap` keys (current whitelist:
   `ui-card, document_text, calendar_month, task, table_cells, dashboard,
   bar_chart, pie_chart, timeline, report-file, form, email, code, sparkles`).
   New icons must be added on both sides.

## Auth gating

- Catalog list/detail/manifest/schemas: authenticated.
- Catalog create/update/archive/availability + agent attach/detach: **tenant
  admin** + `artifacts:write` scope (enforced by backend via
  `require_artifact_type_write`).
- Conversation create: authenticated.
- `/from-draft`: tenant admin + `artifacts:write`.

## Key files

- `artifacts/draft_artifact_renderer/ARTIFACT.py` — the streaming artifact declaration.
- `artifacts/draft_artifact_renderer/PROMPT.md` — the teaching prompt.
- `framework/artifacts/custom_renderer.py` — MDX + draft-state Pydantic contracts.
- `framework/artifacts/legacy_custom_renderer.py` — deprecated render-spec contracts for existing catalog rows.
- `framework/services/custom_artifact_service.py` — atomic `finalize_custom_artifact_draft`
  + `build_custom_artifact_mdx_teaching_prompt`.
- `app/endpoints/artifact_types.py` — catalog CRUD + `/from-draft/{draft_id}`.
- `app/endpoints/conversations.py` — `ConversationCreateRequest` with `origin_metadata`.
- `app/endpoints/artifacts.py` — runtime instance endpoints (`GET /{id}`, `PATCH /{id}/state`, `POST /{id}/action`).
- `skills/artifact-authoring/SKILL.md` — the skill the agent loads to do the drafting.

## Legacy render-spec rows

Rows predating the MDX migration continue to render through the deprecated
`CustomArtifactRenderSpec` path. `ArtifactTypeUpdateRequest` still accepts the
old shape for read-only display; `PUT` may only edit `{label, description}`
on legacy rows. New authoring always emits MDX.
