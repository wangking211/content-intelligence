# CI-NEXT-013A deployment follow-up

## PostgreSQL 18 backend

The workbench deployment requires the shared PostgreSQL 18 service. The existing product storage contract supports File, SQLite, and Hybrid modes; it did not previously support PostgreSQL. This follow-up adds an optional PostgreSQL 18 implementation of the existing storage contract. Runner, CLI, research, export, and Web consumers use the same backend selection. No source was enabled and no collection was started.

The PostgreSQL backend creates the equivalent of the existing SQLite storage tables in a dedicated database: `items`, `dataset_items`, `checkpoints`, `change_outbox`, `content_assets`, and `schema_migrations`, plus the existing compatibility views. The actual consumer is the Content Intelligence workbench and its separate collection runner. The database can be removed with `DROP DATABASE ci_content_intelligence`; no other product database or data is owned by this product. Schema evolution is additive through the `schema_migrations` table; dropping the dedicated database is the rollback path before any production collection data is accepted.

## Verification

- Existing suite: 185 passed, 2 skipped, before final PostgreSQL-specific fixes.
- PostgreSQL 18 live integration: exercises migration, write, read, type filter, count, change outbox, checkpoint, and cleanup against the dedicated CI database.
- Deployment gate: web endpoint and Nginx/domain checks are recorded after rollout; do not mark deployed before those checks pass.

## Operational constraints

- PostgreSQL 18 is listening on port 5434. Its SSL setting is currently off. The CI host rule is restricted to the application host `10.0.0.49/32`, database `ci_content_intelligence`, role `ci_content_intelligence`, using SCRAM authentication. Existing databases and access rules are preserved.
- PostgreSQL mode stores assets inline and enforces the current 1 MiB per-asset SQLite limit.
- The CI database requires its own PostgreSQL-native backup and restore drill. The local `ci backup` archive does not dump PostgreSQL.
- The Web service is loopback-bound. Nginx on the application host provides the private bridge, and the public Web host enforces Basic authentication over TLS before proxying.
- Source catalog entries remain empty until an operator records source rights and approval.
