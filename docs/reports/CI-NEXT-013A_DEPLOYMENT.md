# CI-NEXT-013A deployment follow-up

## PostgreSQL 18 backend

The workbench deployment requires the shared PostgreSQL 18 service. The existing product storage contract supports File, SQLite, and Hybrid modes; it did not previously support PostgreSQL. This follow-up adds an optional PostgreSQL 18 implementation of the existing storage contract. Runner, CLI, research, export, and Web consumers use the same backend selection. No source was enabled and no collection was started.

The PostgreSQL backend creates the equivalent of the existing SQLite storage tables in a dedicated database: `items`, `dataset_items`, `checkpoints`, `change_outbox`, `content_assets`, and `schema_migrations`, plus the existing compatibility views. The actual consumer is the Content Intelligence workbench and its separate collection runner. The database can be removed with `DROP DATABASE ci_content_intelligence`; no other product database or data is owned by this product. Schema evolution is additive through the `schema_migrations` table; dropping the dedicated database is the rollback path before any production collection data is accepted.

## Verification

- Existing suite: 185 passed, 2 skipped after the PostgreSQL backend changes.
- PostgreSQL 18 live integration: 1 passed. It exercises migration, write, read, type filter, count, change outbox, checkpoint, and cleanup against the dedicated CI database.
- Deployment commit: `0d880e1` (source commit `1b408a2` plus minimal runtime dependency follow-up).
- `https://content.mizhike.com/`: unauthenticated request returns 401; authenticated workbench and `/api/v1/overview` return 200, and the API reports `storage_mode=postgres`.
- `http://content.mizhike.com/` redirects to HTTPS. The existing `assessment.mizhike.com` vhost still returns 200.
- App-host Nginx bridge, systemd service, and edge Nginx config all validate; the workbench listens only on app-host loopback behind the restricted bridge.
- A dedicated `pg_dump` custom-format backup completed; `pg_restore -l` read its 27-entry archive. A daily 02:20 UTC timer is active with 14-day local retention on the PostgreSQL host. A full restore drill remains outstanding.

## Operational constraints

- PostgreSQL 18 is listening on port 5434. Its SSL setting is currently off. The CI host rule is restricted to the application host `10.0.0.49/32`, database `ci_content_intelligence`, role `ci_content_intelligence`, using SCRAM authentication. Existing databases and access rules are preserved.
- PostgreSQL mode stores assets inline and enforces the current 1 MiB per-asset SQLite limit.
- The CI database requires its own PostgreSQL-native backup and restore drill. The local `ci backup` archive does not dump PostgreSQL; the daily PostgreSQL dump job is configured and an archive listing check passed.
- The Web service is loopback-bound. Nginx on the application host provides the private bridge, and the public Web host enforces Basic authentication over TLS before proxying.
- Source catalog entries remain empty until an operator records source rights and approval.
