# Frozen historical migration execution

Historical revision bytes remain unchanged. The shared-alpha planner selects a reviewed frozen upgrade function only
for revision IDs listed in `shared_alpha_manifest.json` under `frozen_executions`. It verifies the original revision
source hash and every frozen execution/dependency file hash before yielding the step. It retains the original
revision identity, ancestry and Alembic version-row transaction. It does not patch runtime modules, replace imports
in `sys.modules`, stamp databases or skip failing data validation.

Revision 0131 is the first qualified snapshot. Its SQL operations and validation behavior match the original against
populated isolated schemas for both retained-history ancestry heads, including invalid template rejection. Its
migration-only prompt contract fixes the accepted input names, syntax/node rules and length limit. Runtime prompt
policy may evolve independently. The snapshot imports no framework or config modules. Operator-facing validation
messages remain unchanged, and unreviewed source or dependency hashes are refused.

Revisions 0366 and 0367 now share a frozen migration-only KB fingerprint/enrichment graph. The snapshot captures
strategy defaults from the reviewed YAML, chonkie 1.7.0 and the pinned semantic detector identity, plus the enrichment
schema and its legacy aliases. Updating current runtime chunking, enrichment or defaults cannot mutate those
historical upgrades. Source/strategy/enrichment comparisons match the reviewed original fingerprints and settings;
focused populated PostgreSQL cases preserve vector-field conversion, model pinning, custody fingerprints and explicit
reindex decisions. The snapshot retains the original rejection of an unsupported document type rather than silently
inventing a strategy. Migration test helpers use the same verified snapshot selector as production upgrades.

Revision 0195's operator-supplied financial parameters remain explicit financial authority; they must not be replaced
with unrelated fixed values. Identity-map inputs and destructive-downgrade opt-ins are also intentional operator
contracts. These declared inputs are distinguished from mutable runtime validation/chunking code. This qualification
does not claim a complete new fleet inventory or repeat the entire populated consumer adoption gate.

Changing a frozen execution requires a reviewed new snapshot and matching populated effects; editing a manifest hash
alone is not a compatibility review. Source hash checks certify bytes, while PostgreSQL equivalence fixtures certify
observed schema/data effects. Neither substitutes for consumer-specific release/adoption qualification. No production
migration, deployment or stored tenant data change accompanies this implementation.

## Shared migration helper dependencies

Historical revisions 0231/0232 also execute `budget_lookup_indexes.py`, while
0350/0351/0388 execute `model_retirement.py`. The manifest now binds each exact
revision source and its shared helper hash. The planner verifies pending helper
dependencies before yielding any upgrade step, including an earlier autocommit
step. A helper change therefore produces an explicit refusal rather than silently
altering the effect of an old migration. Already-applied helpers need no runtime
execution, and their current execution hash does not block unrelated upgrades.
Historical revision source hashes remain immutable.

This guard does not assert that a new hash is compatible. If a helper evolves,
provide a reviewed versioned execution snapshot or demonstrate the affected old
populated upgrade effects before updating its dependency receipt. Do not edit
historical revisions, bypass the guard, stamp tenants or replace financial inputs.
The Bedrock EOL retirement's populated saved-choice migration, retained choices
and downgrade/re-upgrade idempotence pass through the actual Alembic planner with
these bindings. Dependency/source-drift checks refuse before the first step is
yielded; disabling the dependency check makes that regression fail.

A fresh interpreter also imports every current revision with `framework` and
`config` imports rejected. This qualifies module import isolation, not every
possible upgrade function: 0195 still intentionally resolves declared financial
inputs at execution. Those inputs, the explicit identity maps and destructive
rollback opt-ins retain their existing operator authority. Full consumer/fleet
adoption and any future helper-version compatibility review remain separate.
