# AgentFlow Installation Control Migrations

These migrations belong to one AgentFlow installation, not to tenant databases.
Set `AGENTFLOW_CONTROL_DATABASE_URL` to its dedicated PostgreSQL database and
`AGENTFLOW_INSTALLATION_ID` to the installation's stable UUID, then run:

```bash
make db-migrate-model-catalog
```

The application loads the newest validated snapshot from
`model_catalog_snapshots`. A newly migrated empty control database is seeded by
the application's first validated live refresh. A local JSON mirror may be
restored for diagnosis during a configured database outage, but readiness stays
closed because paid execution still requires the reachable control database.
