# Custom Artifact Authoring — Session Notes

## The streaming artifact: `draft_artifact_renderer`

This folder drives the **tenant-admin custom-artifact authoring flow**. The
agent emits one `draft_artifact_renderer` artifact during a Settings-authored
conversation; the SPA watches the instance live and renders a preview from its
`content`. Save finalizes it into a real catalog row.

## Contract

- `artifact_type`: `draft_artifact_renderer` (`CUSTOM_ARTIFACT_DRAFT_TYPE` in
  `framework/artifacts/custom_renderer.py`)
- `content_schema`: `CustomArtifactDefinition`, the A2MDX draft contract with
  `extra="forbid"`
- Draft content has exactly `{mdx: {catalog_id: "basic", source}, example_data}`; `catalog_id` is nested under `mdx`.
- `state_schema`: `CustomArtifactDraftState { stream_status?, saved: bool, saved_at?: str, saved_artifact_id?: str, assigned: bool, discarded: bool, discarded_at?: str }`
- `supports_streaming=False`, `auto_open="on_output"`
- `actions={"saved": StateAction(timestamp_key="saved_at"), "discarded": StateAction(timestamp_key="discarded_at")}`,
  `requires_review=True`, `review_resolves_on=["saved", "discarded"]`
- `agent=["ResourceAuthorAgent"]`, `display_mode="panel"`
- `summarizer`: reports the A2MDX surface id and previews the head of the MDX source.

## A2MDX document shape

`CustomArtifactMdxDocument { source: str, catalog_id: "basic" }`

The source string is one complete A2MDX document. The renderer parses it once
per artifact revision; there is no incremental streaming. AgentFlow handles the
artifact-level streaming at the transport layer.

```
@surface <surfaceId> [catalog=<catalogId>]

@root
<Component tree (JSX-like)>
```

Only `catalog=basic` is supported. No HTML, CSS, or JavaScript. Do not emit nested `Marker` tags —
map pins live in `example_data` and are referenced with
`markers="{{/key}}"`. Text props may interpolate `{{/key}}` against the
flat `example_data` map.

Canonical component inventory, grammar and examples: `skills/artifact-authoring/references/a2mdx-grammar.md`.

Use multiple sample rows when they make the preview useful. Generic example arrays require at least one item;
the first item declares the recursive keys and JSON types that later sample and runtime rows must retain.
Timeline, Kanban, Calendar, Map, and Diagram data instead follow their explicit component schemas, including valid empty datasets.
Existing 65,536-byte example-data and component row-count limits still apply.

## The flow

1. SPA creates a conversation with
   `origin_metadata = { "surface": "artifacts_settings", "custom_artifact_authoring": { label, description } }`
   via `POST /api/v1/conversations` (`ConversationCreateRequest`).
2. The client's Settings surface opens `MainAgent`. Core selects the artifact authoring prompt from the recorded
   Settings surface and directs the agent to load the `artifact-authoring` skill. Clients that explicitly
   select the admin-only `ResourceAuthorAgent` can use the same draft contract. The agent emits one
   `<draft_artifact_renderer>` whose JSON body is `{mdx, example_data}`.
   Revisions use `update_artifact` on the same id.
3. SPA watches artifact-instance events on that conversation; on
   `artifact_type == "draft_artifact_renderer"`, renders a live preview from
   `content.mdx.source`.
4. Edit saves a new draft revision through the artifact content endpoint.
   Discard sends `{"state":{"discarded":true}}` to `PATCH /api/v1/artifacts/{id}/state`.
   Discard and Create are mutually exclusive. Both lock further edits.
   Create calls `POST /api/v1/artifact-types/from-draft` with `draft_id` in the request body.
   Backend validates state + content, inserts the catalog row with
   `name = "custom_artifact_<32-hex>"`, icon `ui-card`,
   `supports_streaming=False`, `actions={}`, auto-built MDX teaching prompt,
   `mdx_source` + `example_data` persisted alongside, then writes
   `saved=True`, `saved_at`, `saved_artifact_id` back into the draft instance in
   the same transaction. Returns the new `ArtifactTypeDetail`.
5. The Artifacts settings workflow also attaches the new artifact to an agent
   via `POST /api/v1/agents/{id}/artifacts/{artifact_id}` (artifact must be
   `available=true`). Reopened chat drafts create the catalog type without adding an agent assignment.

## Routes the SPA touches

All under `/api/v1`. Catalog CRUD + attachment + chat-stream + conversation
create. `ArtifactTypeCreateRequest` accepts `mdx_source` + `example_data` for
direct A2MDX creation. Use `/from-draft` to land a conversational draft, or POST
`/artifact-types` directly with `mdx_source` to skip the agent.

## Catalog row contract (from `ArtifactTypeCreateRequest`)

`name` (snake_case, ≤ 64), `description` (1–1024, no surrounding whitespace),
`label` (1–255, no surrounding whitespace), `icon` (must be an exact key from
`framework.ui_icon_contract.UI_ICON_KEYS`), `default_status`, `in_progress_status`,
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
6. Save button → `POST /artifact-types/from-draft`.
7. Catalog refresh + agent-attachment step (`POST /agents/{id}/artifacts/{artifact_id}`).
8. Icon dropdown must offer keys from `framework.ui_icon_contract.UI_ICON_KEYS`. Adding an icon adds it to that
   set and to every client's glyph map.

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
- `app/artifacts/custom_artifact_service.py` — atomic `finalize_custom_artifact_draft`
- `framework/artifacts/custom_artifact_prompt.py` — `build_custom_artifact_mdx_teaching_prompt`.
- `app/endpoints/artifact_types.py` — catalog CRUD + `/from-draft`.
- `app/endpoints/conversations.py` — `ConversationCreateRequest` with `origin_metadata`.
- `app/endpoints/artifacts.py` — runtime instance endpoints (`GET /{id}`, `PATCH /{id}/state`, `POST /{id}/action`).
- `skills/artifact-authoring/SKILL.md` — the skill the agent loads to do the drafting.

## Legacy render-spec rows

Rows predating the MDX migration continue to render through the deprecated
`CustomArtifactRenderSpec` path. `ArtifactTypeUpdateRequest` still accepts the
old shape for read-only display; `PUT` may only edit `{label, description}`
on legacy rows. New authoring always emits MDX.


`Button action="copy"` is a local-only clipboard control with required nonempty label and exact string value.
It is a leaf, preserves whitespace/Unicode, and does not submit forms, call tools or mutate saved artifact content.
Buttons can instead declare call/input/result for a published authenticated API operation; see docs/artifact-calls.md.
Without an action or call they remain disabled. Other action names are invalid.


`Audio` is a native, authenticated recording player. Required nonempty `label` and `file="{{/recording}}"`;
the bound value must be exactly `{"file_id":"<canonical attachment UUID>"}` in `example_data` and runtime content.
Use a real uploaded/generated recording accessible in the conversation; never invent IDs or paste URLs.
The file reference must be present in `example_data` and runtime content because downloads authorize the persisted reference.
Audio is a leaf. Put transcripts in a sibling Markdown or Accordion. Native controls support play/pause, seeking
and volume. No autoplay, custom controls, arbitrary attributes, child text or child components.


`Video` uses the same required nonempty label and persisted file attachment object as Audio. Optional
`captions="{{/captions}}"` binds a persisted array of at most eight WebVTT tracks. Each track has exactly file_id
(canonical attachment UUID), language (2–3 lowercase letters with optional hyphen-separated 2–8 character
alphanumeric subtags, e.g. en-US or ja), label (nonempty), and optional default (boolean, at most one true).
Track file IDs and labels must be unique. Empty caption arrays are supported. Source-only caption defaults are
invalid: include caption objects in example_data and runtime content for attachment authorization. Do not invent
attachment IDs, captions, or translations. Use real uploaded/generated MP4/WebM and WebVTT attachments that the
conversation can access. Video is a leaf with native controls, inline playback, contained aspect ratio and no
autoplay. Captions can be selected in the native player; failed caption loads offer retry while playback remains
available. Browser codec support applies; this component does not transcode, translate, or transcribe.

For an uploaded image use `<Image id="evidence" file="{{/photo}}" alt="{{/alt}}" />`, with
`photo: {"file_id":"<canonical attachment UUID>"}` in example_data and runtime content. Choose exactly one of file
or src. Uploaded images require a string alt; use an empty
string only for decorative images. Reuse real conversation-accessible image attachments, never invent IDs.
The same contain/cover fit applies. Image downloads and decode failures offer Retry using shared controls.

Attachment metadata is checked before a complete media artifact is saved. Image files support JPG/JPEG/PNG/WebP;
Audio supports MP3/WAV/OGG/M4A; Video supports MP4/WebM; supplied captions require VTT. Runtime references must belong
to the current conversation, even if a type example used a file from another conversation. Never copy sample file
IDs as if they granted access. Reusable type examples must reference existing tenant files of a compatible type.
If validation reports an unavailable or incompatible reference, correct that field using a real uploaded/generated
file and retry. Do not present rejected content or claim a save before success. Browser codec/decode and transport
failures can still occur; metadata validation does not transcode files or prove that stored bytes are decodable.
