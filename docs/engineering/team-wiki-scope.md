# Team wiki scope

Internal engineering notes for the tenant-wide ("team") wiki (ES-1255). This page is not published. The public wiki
concept page (`docs/concepts/wiki.mdx`) is updated when the feature ships in a release.

## Model

`wiki_pages` and `wiki_page_versions` carry an `owner_kind`:

| `owner_kind` | `owner_user_id` | `scope_partition_key` | Who sees it |
| -- | -- | -- | -- |
| `user` (default) | the person's canonical id | their scope partition, unchanged | that person only |
| `tenant` | the fixed sentinel `tenant` | always unpartitioned | every member and enabled agent of the tenant |

The primary key is `(owner_kind, owner_user_id, scope_partition_key, path)`. The sentinel cannot collide with a user,
because user ids start with `afp:v1:`.

Pages and versions record who wrote their content. They store `author_kind`, `author_id` and `author_run_id`, and the
`ck_*_author` check limits the combinations:
- **No author**: all three are null. Rows written before 0518 and the personal tools' writes are like this.
- **A person**: `author_kind = 'user'` with the person's id and no run id.
- **A machine**: `author_kind = 'service'`, the principal's id, and the run's root call id.

A version copies the author of the content it preserves, so history answers "who wrote this revision".

`wiki_pages.search_tsvector` is a stored generated column, backed by the GIN index `idx_wiki_pages_search_tsvector`.
It weights the path (`/._-` read as spaces) at A and the content at B, using the `english` configuration.

## Who may do what

| Caller | Read | Save, edit, move, restore | Delete |
| -- | -- | -- | -- |
| A person (`principal_kind == "human"`), including a run delegated by one | yes | yes | yes (the tool keeps its approval) |
| A service principal through an agent tool | yes | only under the agent's `service_write_prefixes` | no |
| A service principal over REST | yes | no (403 `wiki_team_change_forbidden`) | no |

Agents use the team wiki only when an extension enables it:

```python
api.agents.team_wiki("my_agent", service_write_prefixes=("runs/",), index_path="index.md")
# or: from agentflow_core.extensions import register_agent_team_wiki
```

`service_write_prefixes` are directories ending in `/`. `index_path` is the page that the `available_team_wiki` prompt
block lists; it defaults to `index.md`. If that page is missing or lists nothing, the block maps the top-level
directories and root pages instead. Calling `register_agent_team_wiki` again with the same arguments is a no-op, and
calling it with different arguments is an error. Agents defined in the database cannot opt in yet.

Registering also adds `available_team_wiki` to that agent's default prompt composition, at its catalog position,
when the block is installed. With bundled content switched off (`AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED=false`) the
block is absent and the default skips it. Saved compositions are not changed; agents that do not register never get
the block by default.

## API contract (`scope=team`)

Every `/api/v1/wiki/*` route takes `scope=personal|team` as a query parameter. It defaults to `personal`, which behaves
exactly as before. With `scope=team`:

- No selected runtime scope is needed.
- Cursors are bound to their scope, so a personal cursor is rejected by a team listing, and the other way round.
- Version and trash entries carry `author: {kind: "user"|"service", id, run_id|null, display_name|null,
  conversation_id|null} | null`. Personal entries carry it too; it is `null` for rows written before 0518.
  `display_name` (user authors only) is the person's last recorded profile name visible in the caller's runtime scope;
  `conversation_id` (run authors only) is the conversation whose run has that root call id. Each is null when unknown.
  A response resolves them in one batch: one `principal_display_profiles` read and one `conversation_runs` read,
  whatever the page size.
- `GET /wiki/search` takes `mode=substring|fulltext`. `substring` is the default and is unchanged. `fulltext` uses
  `websearch_to_tsquery` syntax (`renewal pricing -draft`, `"exact phrase"`, `a OR b`). It returns matches best page
  first: a page's path row (`line_number` 0, `match_type: "path"`) when the path holds a query word or no single line
  does, then the lines holding the most query words. Pages are ranked by `ts_rank_cd`, and the results continue by
  keyset cursor.
- `GET /wiki/citation` takes no scope parameter. The locator names its wiki: `wiki://` for personal, `wiki-team://` for
  team.

The agent tools (`load_wiki`, `write_wiki`, `edit_wiki`, `move_wiki`, `delete_wiki`) take `scope="personal"|"team"`,
and `load_wiki` search also takes `mode`. An agent without a registration gets `TEAM_WIKI_NOT_ENABLED`. A service write
outside the agent's prefixes, or any service delete, gets `PERMISSION_DENIED`, and nothing changes.

## Retention

| | Edit/replace versions kept per page | History and trash window |
| -- | -- | -- |
| Personal | 5 | 30 days (`wiki_page_version_reaper` job `retention_days`) |
| Team | `WIKI_TEAM_EDIT_VERSIONS_PER_PAGE` (50) | `WIKI_TEAM_VERSION_RETENTION_DAYS` (365) |

The team values are settings rather than job config, so that reads (expired versions are hidden before they are
purged) and the reaper always agree.

## Query budget

- Each `/wiki` route and wiki tool call sends the same number of statements for either scope. Resolving the team scope
  does no I/O.
- Full-text search sends one statement whatever the match count. It ranks the matching pages through the GIN index and
  splits only the `limit + 2` best pages (from the cursor on) into lines. A test pins this at one statement for both 1
  and 41 matching pages.
- The `available_team_wiki` block reads at most the index page plus two summary queries. It is cached per tenant and
  agent for 300 s and evicted on every team write.
- The reaper is a single `DELETE` covering both owner kinds.
