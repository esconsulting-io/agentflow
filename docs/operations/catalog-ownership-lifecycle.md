# Catalog ownership lifecycle

Catalog saves distinguish an unclassified resource, unavailable activation state,
and an explicit operator hold. The existing public error codes, messages and
subtype catches remain supported. Unresolved ownership is a 503 and cannot mutate
a definition or its support files; an explicit hold is a 409. A never-activated
tenant (`inactive`, revision zero) can still save ordinary tenant resources.

The singleton shared lock is a writer/classifier fence, not a migration probe:
classification and deactivation acquire its conflicting lock. Removing it would
allow a save to race ownership or the operator hold. The undefined-table branch
fails closed with `catalog_ownership_activation_unavailable`; it does not bypass
migration readiness or create the table on a request.

Review item DATA-27 tracks eventual removal of that missing-table translation.
The installation operator owns evidence that every supported tenant database has
the activation migration, including dormant/restored tenants, queued jobs and
all writer/launch roles. The Core maintainer can remove the translation only once
the supported startup/readiness contract rejects older schemas before writes.
Retain the ownership/deactivation fence and public errors after removal. Local
migrated fixtures establish neither fleet adoption nor a safe removal date.

Local qualification covers an unresolved-owner upsert with no definition/file
mutation and the mounted HTTP save on a deliberately absent activation table.
The error implementation shares its default-message initialization while keeping
all existing codes, messages and inheritance. No activation or installation state
was changed outside disposable fixtures.
