# Review of the 300 shared historical migration differences

Both published alpha histories are retained. Their same-path migrations cannot
simultaneously have two byte sequences in one active Alembic directory. The
resolution preserves the canonical Syncly variant at every active path and the
exact original alpha175 variant in `migrations/historical_alpha175.zip`.
Neither historical file is edited. The archive is evidence and package data,
not a second Alembic versions location; no duplicate revision IDs are loaded.

`migrations/historical-reconciliation.json` binds all 300 pairs to the full
immutable source commits, both SHA256 values, original archive and individual
review classifications. The original sources are alpha175 `bd802835cfdb5dfa7b870efee5aff44fa163330a`
and the Syncly integration anchor `4be57a8d6a0da39072390c65c44abfbe76ef8b3c`.
The latter's active migration bytes also match adopted alpha174.

| Count | Difference | Resolution |
| --- | --- | --- |
| 293 | Only `backward_compatible` declarations | AST comparison proves all other code and revision links unchanged. Keep explicit maintenance classification. |
| 3 | Documentation in 0070, 0198 and 0222, plus metadata | Removing docstrings and the metadata yields identical ASTs. No DDL/DML change. |
| 1 | 0187 rejection wording | The deterministic artifact ID/name checks, user ownership check and deletion SQL are identical. Preserve the canonical anonymized error text; no guard or stored data changes. |
| 1 | 0131 import timing | Empty dynamic-prompt inventories return before importing runtime template validation. Non-empty inventories still import and call the same validator and reject the same invalid bodies. No schema/data operation is removed. |
| 2 | 0161/0245 model defaults | Fresh installs start with no explicit helper assignments and use the current model waterfall. Existing stored assignments are retained. Immutable revision 0339 changes only the server default forward to `{}`; it performs no data UPDATE. The populated upgrade fixture explicitly retains saved autocomplete and conversation-topic assignments from both baselines. |

The model-default changes are the already adopted Syncly product behavior,
not a new migration rewrite in this PR. Old Honeycomb rows retain their actual
saved assignments. Fresh rows inherit the current default. An existing value
must not be cleared merely to make it match a fresh default.

## Verification and gate semantics

`scripts/manual/verify_shared_alpha_history.py` verifies every archived original
against its immutable Git object and every active variant against the canonical
anchor, checks both checksums, and independently classifies the AST differences.
It runs in each historical-upgrade CI job. The existing populated-upgrade proof
checks saved records, helper assignments, repeat-upgrade idempotence and full
PostgreSQL catalog parity against a fresh shared database for both baselines.

The engineering-plugin checker update keeps all 300 raw differences visible.
It recognizes a preserved historical variant only if both original and canonical
commits are supplied as required baselines, active bytes exactly equal the other
baseline, revision identity/parent links are unchanged, and the archive contains
every exact original byte. New active bytes, missing baselines, deleted files,
unlisted migration conflicts and forged originals still fail closed. Commit
ancestry is recorded for diagnosis; it is not a content-preservation requirement.
This resolves historical byte preservation; it does not turn ancestry into
behavioral compatibility or authorize release. Full content review and both
upgrade checks remain required. Use the updated checker, not an ignore flag.
The checker's `--reviewed-tree` option binds a later squash result to the exact
reviewed/tested candidate contents. Missing commit ancestry does not weaken
migration checks or permit an unexplained code or functionality loss.

No database is stamped/reset and no old migration is replayed from the archive.
The existing seven equivalent-DDL pairs and `0374_shared_alpha` join retain their
separate frozen manifest and unsafe-downgrade guard.
