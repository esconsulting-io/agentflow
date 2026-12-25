"""Background workers that ``app.lifespan`` runs in-process for every initialised tenant.

Each worker module exposes a per-tenant poll (``poll_tenant`` or ``BatchJobWorker.poll``) that runs inside the
tenant's ``framework.database.connection.tenant_context`` and acquires sessions through ``get_async_session()``,
sharing the tenant pool with request handlers.
"""
