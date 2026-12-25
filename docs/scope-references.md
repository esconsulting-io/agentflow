# Formal scope references

`agentflow_core.scoping.scope_reference_service.has_scope_references_in_session`
checks whether any supplied `ScopeRef` still owns a current core record:

```python
in_use = await has_scope_references_in_session(session, scopes=subtree_refs)
```

The caller supplies its existing tenant `AsyncSession`. The helper neither opens
nor commits a transaction. It sees the caller's uncommitted writes. Empty input
returns false without I/O; other batches use one parameterized SQL statement,
including duplicate refs. Provider, type and ID must match the same owner tuple.

| Source | Reference that prevents archive |
| --- | --- |
| Scoped configuration overrides | Saved owner |
| Scoped resource bindings | Owner or included/excluded IDs in that provider's namespace |
| Tenant mappings | External scope owner |
| Managed wiki | Draft or published owner |
| Knowledge bases | Retained owner, including inactive/provisional definitions |
| Prompt blocks | Active owner, including unavailable blocks; inactive reset/deleted rows are history |
| Skills and artifact types | Stored owner, including retained inactive or unavailable definitions |

Related binding IDs carry no scope type, so they match by provider and ID.
Usage, audit records and runtime snapshots are history rather than resource
ownership. The helper does not infer ownership from arbitrary JSON or delete any
record.

An archive caller must acquire its provider's exclusive transaction locks before
checking both its own hierarchy and this helper. All reference writers must use
the corresponding shared transaction guard before archive is enabled across the
installation. This query alone does not make archival safe. New formal ownership
types must extend this inventory and query before coexisting with archive.

## Scoped configuration sections

`ScopedConfigOverrideService` owns scope guards, optimistic versions, persistence,
snapshot revocation and commit ordering. Section semantics belong to a
`ScopedConfigSectionHandler`, registered with
`extension_contribution_registry.register_scoped_config_section(handler)`.
Each section has one owner; a contribution cannot replace the built-in budget
handler. Registrations participate in normal contribution snapshot/restore.

Changed sections validate before persistence. Their `prepare` runs in the same
tenant transaction and returns durable work IDs; `deliver` runs after the session
closes. Handlers must durably record retryable work before returning those IDs.
Delivery failure does not undo an already committed definition. Unchanged sections
are untouched, including older documents whose provider validator is unavailable.

`agentflow_core.budget.scoped_config` owns budget validation, actor requirements,
old/new audit evidence and the existing funder-policy outbox/delivery. It is
available to direct service/worker callers before extension startup. Provider
budget validators and funding resolvers remain authoritative; changing an
unregistered provider's budget fails closed, while unrelated edits preserve its
exact saved values. This separation needs no migration or saved-document rewrite.
