# AgentFlow UI (Vue 3)

Minimal Vue 3 UI to preview and explore Knowledge Bases using the new flatten endpoints.

## Setup

1. Copy `.env.example` to `.env` and set `VITE_API_BASE` (default `http://localhost:8000`).
2. Install deps:

```
cd ui
npm install
```

3. Run dev server:

```
npm run dev
```

Open:
- Preview: `/preview`
- Explore: `/explore`

## Notes
- Preview calls POST `/knowledge-bases/preview?flatten=true` and renders `preview.rows/columns`.
- Save KB posts to `/knowledge-bases` with user selections.
- Explorer calls GET `/knowledge-bases/{id}/content?flatten=true` with pagination and optional `source_file`.
