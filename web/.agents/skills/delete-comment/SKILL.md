---
name: delete-comment
description: Audit and remove code comments in AgentFlow Standalone. Classify comments as Tautology, Excuse, Stale, or Decision Record, file issues for verified workarounds, preserve decisions in ADRs, and shrink the lint baseline.
---

# Delete comments

Run `pnpm --silent lint:comments --inventory` from the repo root. Review the inventory in the requested scope and read the code before assigning a category. The inventory includes Vue script, style and template comments and code embedded in HTML. For a repo-wide audit, also check Bash and configuration files by hand. Treat copied dependency snapshots, required attribution and comments that affect execution or tools as operational exceptions. Keep program inputs, such as uploaded module metadata in example strings, intact.

| Category | Action |
| --- | --- |
| Tautology | Delete prose already expressed by the code. |
| Excuse | Verify the workaround and its cost, delete the rationale, and file or link a Linear issue in the verified owning project. Consolidate comments with the same underlying fix. Preserve any directive needed until that fix ships. |
| Stale | Confirm that the referenced behavior, dependency or phase has changed, then delete the comment. |
| Decision Record | Capture the invariant, rationale and consequences in an existing relevant ADR or a new one under `adrs/`, then delete the comment. |

Remove comment-only lines and review inline edits for whitespace, token boundaries, and tool directives. Preserve unrelated work in the checkout. Record the original file and line, category, disposition, and issue or ADR. Count removed physical lines separately from comment tokens since inline annotations may save zero lines.

Run `pnpm lint:comments --prune` if the baseline can shrink. Run `pnpm lint` and relevant tests. Leave the baseline free of new allowances. Report retained snapshots and directives separately from app prose, and distinguish estimated total savings from lines removed in this pass.
