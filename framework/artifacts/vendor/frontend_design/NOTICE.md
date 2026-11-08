# Anthropic frontend-design

Unmodified skill and Apache-2.0 license from Anthropic's `anthropics/skills` repository. The upstream
`SKILL.md` is stored byte-for-byte as `frontend-design.md` so it is not mistaken for a discoverable skill.

- Source: https://github.com/anthropics/skills/tree/dbd4588f9e1033efb41dad4bef2f7947c8993d44/skills/frontend-design
- Revision: `dbd4588f9e1033efb41dad4bef2f7947c8993d44`
- Retrieved: 2026-10-24

`create_html_canvas` includes this local guidance in its generation prompt automatically.
The tool's host contract overrides advice incompatible with static sandboxed HTML, grounded source
data, or its single-call JSON response. There is no extra skill-loading call or network fetch.
The skill is a private tool asset, not an independently assigned tenant skill.

To update, review upstream changes, replace `frontend-design.md` (upstream `SKILL.md`) and `LICENSE.txt` from one
pinned revision, update this notice, and rerun the canvas benchmark. Do not fetch mutable upstream content at runtime.
