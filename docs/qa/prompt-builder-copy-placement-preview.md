# Prompt Builder copy, placement, and preview regression

## Protected behavior

- Copying static blocks preserves valid conversation/system placement.
- Copying dynamic blocks preserves the current draft body and placement, including unsaved edits.
- Placement edits enforce static conversation/system and dynamic turn/user contracts before publishing.
- Saved-agent full previews accept the typed `agent_draft` sent by the editor. They render draft identity, response preferences, tools, skills, artifacts, and knowledge bases without modifying saved runtime configuration or publishing assignments.
- Omitting a block draft retains the published block selection while staging agent settings.
- Clearing draft resources removes previously rendered resource catalogs. Draft catalog builders skip the saved-resource builders, including empty selections.
- Per-turn dynamic blocks appear exactly once in the user message even when the preview message is empty.

## Local browser verification

Frontend: `snc-spa` branch `codex/prompt-block-copy-placement`, localhost:8086.
Backend: AgentFlow branch `codex/prompt-preview-contract`, localhost:8016.
Normal signed authentication; disposable PostgreSQL copy on localhost:55487; web-only backend process.

Using DefaultSubAgent in the isolated tenant copy:

1. Created and published `qa_static_preview`.
2. Copied it, edited the copy body and freshness to real_time, verified its unsaved full preview, saved, and reloaded the entire page. `custom_qa_static_preview` retained conversation/system/real_time and the edited body.
3. Created and published `qa_dynamic_preview` in turn/user/real_time. Verified runtime template substitution with an empty preview message.
4. Edited the persisted source body without saving, then copied it. The copy inherited the current draft body and turn/user/real_time placement.
5. Changed the copy to conversation/user/cached, verified direct and delegated previews, saved, and reloaded. Body and placement persisted.
6. Changed the persisted copy back to turn/user/real_time, verified preview, saved, and reloaded again. Body and placement persisted.

Observed full-preview and configuration requests returned HTTP 200. No hosted deployment was performed.

## Regression coverage

SPA composable, inspector, sidebar, and modal workspace tests protect effective copying, invalid-state recovery, placement locks, and copy/edit/save/reload collaboration.
Backend `tests/api/test_prompts_api.py` uses actual ASGI request validation, real agent/subagent rendering and real resource catalog renderers; catalog persistence reads are replaced at the data boundary.

Negative mutations executed: removing draft projection breaks draft identity/preferences tests; omitting the empty user-message slot breaks per-turn previews for both agents and subagents. Removing saved-resource builder exclusion causes forbidden saved-catalog reads; removing stale resource clearing leaks a removed skill into the prompt. Suppressing the published configuration read loses the published selection when no block draft is supplied. The SPA placement-wiring mutation breaks the dynamic copy/save regression.

Final focused backend suite: 160 passed. Ruff check and formatting passed. Targeted Pyright: zero errors, 19 existing warnings. Final frontend focused suite: 107 passed. Lint, typecheck baseline, UI/test validation, and production build passed.
