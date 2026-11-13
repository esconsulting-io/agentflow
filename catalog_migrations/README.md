# Retired installation control-database migrations

This lineage defined the schema of a shared installation control database that held model-catalog snapshots and
provider rate cards. AgentFlow no longer reads or writes that database: model definitions and prices come from the
code-owned model registry, and each tenant database owns its own accounting.

The revisions stay in the tree as a record of the retired schema. No command applies them, and a new installation
never needs them.
