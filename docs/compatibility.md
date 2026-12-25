# AgentFlow Core compatibility policy

Status: **in force from `0.3.0rc1`**. It was published with the
first release candidate and is summarised in `docs/releasing.md` section 2.2. Release cut enforces the parts that a machine can check; the rest is review discipline.

## What a version number tells you

Core follows [PEP 440](https://peps.python.org/pep-0440/) with semantic-versioning intent. While Core is `0.x`, a
**minor** (`0.3` → `0.4`) may break things listed below as "may break in a minor"; a **patch** (`0.3.0` → `0.3.1`)
never breaks anything and adds no migration that a previous patch of the same minor cannot run against.

| Form | Example | Meaning | Use it in production? |
|---|---|---|---|
| `X.Y.ZaN` | `0.3.0a216` | On-demand build from `main` before `0.3.0rc1` (the legacy alpha stream) | Only with your own qualification, as today |
| `X.Y.Z.devN` | `0.4.0.dev3` | On-demand build from `main` after the previous minor's first rc | No |
| `X.Y.ZrcN` | `0.3.0rc1` | Daily release candidate: rehearsed and e2e-tested before tagging | In dev / staging, to qualify it |
| `X.Y.Z` | `0.3.0` | Stable: an rc promoted after one working day on the hosted soak environment | Yes |
| `X.Y.Z.devN+g<sha>` | `0.4.0.dev17+gabc123` | Preview of a branch, never a release | Never (and never against a shared database if it carries off-`main` migrations) |

Pin an exact version. Every release is an immutable GitHub Release whose `core-release.json` lists the sha256 of each
file. rc and stable manifests (`schema_version: 2`) also carry the release evidence: rehearsal and e2e results and,
for stable, the promotion record.

## HTTP API

- A minor may **add** endpoints, fields and enum values. Clients ignore fields they do not know.
- A minor may **remove or change** something only after one full minor of deprecation: the deprecation is announced in
  the release notes (label `breaking-change` puts it under "Breaking changes") and the API keeps working until the
  next minor. The API-contract workflows (`api-contract-impact.yml`) flag breaking changes on every PR.
- A patch never changes the API, except to fix a bug that contradicts the documented contract.

### Scope level declarations

The extension API supports optional [typed levels](extending.md#scope-directory-levels). Existing providers need no
changes. Text, dictionary and plain object levels keep their existing fields. Even if they contain similarly named
properties, their `can_enter`, `can_grant` and `can_create` values are unstated. Clients reading
`GET /api/v1/admin/scopes/providers` should treat missing fields on older servers and JSON `null` alike.
Keep explicit `false` distinct. These fields never authorize a request.

## Extension contract

- Use the [documented v2 exports](extension-api.md) for descriptors, capabilities and HTTP adapters.
  Private dependencies can break in any minor.
- `AgentFlowExtension(requires_core=">=0.17", ...)` requests a warning at registration when Core falls
  outside the PEP 440 range or its version is unknown. Core first checks installed `agentflow-backend`
  package metadata. If that version is missing or invalid, a source checkout or Core image uses
  `[project].version` from the running source tree's `pyproject.toml` only when the project name is
  `agentflow-backend`. Between releases, `main` reports the last released version. Omission or
  `None` skips the check. Empty or malformed declarations are descriptor errors. Preview and development builds
  participate in comparisons with their actual version, including pre-release ordering. For example,
  `0.17.0.dev17+gabc123` falls below `>=0.17`, while `0.18.0rc1` satisfies it.
- **Older Cores cannot load a descriptor that passes this keyword**, even with `None`. Package installation
  may succeed, but importing the descriptor raises `TypeError` for an unexpected keyword. Omit the keyword
  until all target Cores support it. The advisory check runs after import and cannot prevent missing imports.
- `EXTENSION_API_VERSION` (`agentflow_core/extensions/contracts.py`) increases on any breaking change to that contract, and
  the release notes say what changed.
- Before the first public release, all of Core's Python code moves under one import name, `agentflow_core`. For
  example, `agentflow_core.extensions` becomes `agentflow_core.extensions`. Both names work while known extensions are
  updated, and the old names are removed before that release. Until a release includes the move, use today's imports.
  `agentflow` stays the import name of the Python SDK, and Core is still installed as `agentflow-backend`.
- 1.0 requires a declared extension surface and the `agentflow_core` import name; until then there is no 1.x
  promise.

## Migrations

- **Supported upgrade paths** to a release are from: the last stable release, the previous release candidate, every
  version a known consumer pins (its `agentflow-package.lock`), and the previous two minors once they exist.
  Release cut proves this for every rc and stable before the tag exists, from the last stable, the previous rc and the
  latest five published alphas/dev builds (consumers stay within those; a known consumer's actual pin is added when
  Release cut can read it). It installs each version's published wheel in a clean environment, migrates a disposable Postgres to
  its head, then upgrades it with the candidate.
  The result is in the release's `release-evidence.json`.
- **Downgrades are refused**: migrations only go forward. A rollback is a redeploy of a previous version on the
  current schema. The runtime's readiness check (`/ready`, `check_migrations_current`) deliberately accepts a schema
  newer than it knows, so that rollback is possible, but that alone does not prove the old code works on it. Release
  cut therefore starts each previous version on the upgraded schema and waits for `/ready`, and it reads every applied
  migration's `backward_compatible` flag. The release is **migration-risky** (in its notes and `CHANGELOG.md` entry)
  when a previous version cannot start, or when any applied migration declares `backward_compatible = False`. For a migration-risky release, the only rollback is forward (a fix release), or restoring a database
  backup taken before the upgrade.
- Each revision's `downgrade()` is for development and tests only. Above the migration lint watermark
  (`rules/mig_migration_lint.py`, MIG-3) it is a real inverse or raises
  `IrreversibleMigration("<why>")` (`migrations/irreversible.py`); a `pass` downgrade or the scaffold's
  `NotImplementedError` fails CI. `make db-downgrade` is a development tool: it refuses to step back a revision at or
  below the watermark (frozen history, whose downgrades are not checked) unless `FORCE=1` marks the database
  disposable.
- Historical migration files are never edited or deleted, and the chain is not squashed before 1.0 (every consumer
  upgrades along it).
- A patch release adds a migration only when the fix needs one, and then only an additive migration that the previous
  patch of the same minor can run against.

## Python and dependencies

- Python 3.11.5 through 3.12 (`requires-python` in `pyproject.toml`). Dropping a Python version is a minor change and
  is announced in the notes.
- Each release ships `core-requirements.txt`, the exact dependency set it was tested with. Install it together with
  the wheel; a looser dependency set is not supported.

## Support window

- The latest minor gets fixes as patch releases cut from `release/X.Y` (see `docs/releasing.md`, "Patch releases").
- The previous minor gets security fixes for 30 days after the next minor's stable release.
- Release candidates, dev builds and alphas get no fixes: the next one replaces them.
