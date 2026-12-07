# Detached Data Hub

The Data Hub is a set of immutable files under `storage.root/exports`. It reuses the existing File/SQLite/Hybrid store, stable `.research-store-id`, export manifests, and SQLite outbox. It adds no service, queue, source database, runtime, or producer-owned consumer cursor.

## Publish and copy

Publish the requested dataset formats, then publish SQLite/Hybrid outbox pages as immutable CDC segments:

```sh
ci export --config config.yaml --dataset news --format jsonl
ci export --config config.yaml --dataset news --format sqlite
ci changes --config config.yaml --after 0 --limit 1000 --publish-segment
```

Repeat `ci changes` with the returned `next_cursor` until caught up. Page boundaries are fixed at each page's SQLite read snapshot. Sequence gaps are legal; consumers require increasing event order and a valid segment boundary, not contiguous integers. File storage has no CDC and is consumed through complete snapshot generations. Copy the entire `data/exports` directory to the independent consumer host. A catalog without a `changes` entry can still be read as a snapshot.

`exports/catalog.json` binds dataset snapshots to the stable store identity, generation, format manifests, SHA-256 and byte size; it records item/coverage and rights metadata plus snapshot and CDC watermarks. `exports/changes/catalog.json` lists immutable segment manifests. The catalog pointer is atomically replaced only after immutable artifacts and manifests exist. The reader rejects path traversal, symlink escapes, missing files, size/hash mismatches, and store/schema mismatches. JSONL is streamed. SQLite snapshots are opened read-only, and NULL asset bytes are valid for restricted/unknown rights metadata but invalid for assets marked permitted.

## Independent consumers

The examples use Python's standard library and a copied exports directory; no Content Intelligence installation is required:

```sh
python examples/read_exports.py --hub-dir ./exports --dataset news --format jsonl
python examples/read_exports.py --hub-dir ./exports --verify-all
python examples/consume_changes.py --hub-dir ./exports --consumer-db ./consumer.sqlite --consumer-id mindos --dataset news
python examples/consume_changes.py --hub-dir ./exports --consumer-db ./other.sqlite --consumer-id agent-research --dataset news
python examples/data_hub_consumers.py mindos --hub-dir ./exports --dataset news
python examples/data_hub_consumers.py ri --hub-dir ./exports --dataset documents --output ./ri-import-manifest.json
python examples/data_hub_consumers.py topic --hub-dir ./exports --dataset health-topics
```

For file transfer, publish into a staging directory, run `--verify-all`, then copy the complete `exports/` generation to a new destination and atomically switch the consumer's active directory only after a second verification. Preserve the old generation until readers have moved forward. Use a trusted authenticated transfer channel and storage encryption appropriate to the data; hashes detect accidental corruption but do not authenticate the publisher. Include backups/restores in the operator's retention plan. A stale copied generation cannot be remotely revoked.

Each local SQLite database binds one consumer id, store id, schema, and dataset scope. Event application, invalidations, and cursor advancement share a transaction. Invalidations persist until reviewed/cleared by the consuming application; they are not silently truncated. A replay after a committed cursor does not reapply a segment. Store changes, missing ranges, or expired cursors leave `resync_required` set. Run with `--resync` to replace local projections only after every published JSONL snapshot validates and shares the current CDC watermark; the cursor commits with the rebuilt state. If snapshots are stale or mixed, resync remains pending. In File mode, the consumer uses snapshot-only reconciliation and marks itself stale whenever the catalog generation changes; invoke `--resync` to apply the new full snapshot. Consumers must re-check citations and rights before relying on a draft.

To acknowledge an invalidation after processing it, call `consume_changes.py` with the consumer DB, identity, dataset and `--ack-invalidation <event_id>`. Acknowledging does not move the CDC cursor and is refused while resync is required. Rebinding an existing consumer database to a new identity or scope requires explicit `--reset-binding --resync`; ordinary runs fail closed on a binding mismatch.

The example projections are intentionally limited: MindOS receives cited evidence notes; RI gets a review-only import manifest that does not write to its knowledge base; topic-material indexing includes source/version metadata and explicitly emits no medical advice or recommendations. They do not assert that those product integrations have been deployed.

## Rights mode

`rights_governance.mode` defaults to `compatibility` to preserve existing offline fixtures and configurations. Compatibility records retain their source-level behavior and do **not** establish authorization. Use `strict` to require an enabled, current register record before provider creation/network access. `discover`, `fetch_metadata`, and `store_metadata` are required. Full body fetch/storage requires both `fetch_body` and `store_body`; sharing additionally requires `redistribute`. An expired or missing record blocks collection and excludes its rows from strict exports. The operator must record a real permission basis, approval reference, and current terms review in `config/source-rights-register.yaml`; no permission is inferred from public availability. `approval_expires_at` is optional; `max_terms_age_days` defaults to 365.

Strict sharing filters out rows without `redistribute`; rows with redistribution but no body scope contain metadata only, with summary and local asset path removed. The catalog records the strict rights-register fingerprint; consumers mark themselves stale and require full reconciliation when it changes. A rights-register change cannot erase copies already transferred to another machine. Current rights register must be reconciled by each consumer before using old local copies.

## Limits and operation

Consumers own their cursors. Producers publish data, not consumer state. Do not run a CDC consumer against the live source database. Snapshot+CDC recovery is only complete when the consumer has applied a validated full snapshot and committed its matching watermark. Exporting datasets at different times can produce distinct watermarks; full resync correctly refuses to claim consistency until they match. Prune immutable generations only after the retention period and after independent readers have moved off them.

Web workbench's Data Sharing panel displays the published catalog, generation time, available formats, snapshot/CDC watermark, and aggregate rights scope. It is read-only with respect to consumer cursor state.
