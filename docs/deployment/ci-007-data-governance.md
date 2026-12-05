# CI-NEXT-007 operator procedures

## Runner and request recovery

Run one foreground runner for each data root. Requests are written under jobs/requests and are claimed under an OS lock. A claim wins against a simultaneous queued cancellation; the loser reports the state it observed. Request IDs are stable idempotency keys and generated job IDs are separate. Restart converts stale claimed/running records and their job records to interrupted; inspect these records before issuing a retry. A retry creates a new request linked to its prior job.

Config files are validated on each scheduler boundary. The runner retains its last-known-good in-memory configuration after an invalid edit and reports only INVALID_CONFIG. Correcting the file reloads it and updates the effective SHA-256 fingerprint. A running source job completes against the config snapshot with which it started. Queued work fails closed if its dataset/source was removed or disabled before claim.

## Change data capture

SQLite and Hybrid publish immutable event payloads through the existing change_outbox. Read one page with:

    ci changes --config config.yaml --after 0 --limit 100 --page

Persist next_cursor in the consuming application, not in the collection store. Deduplicate by event_id. When the response has resync_required=true, rebuild the consumer's view from an export and resume from the returned cursor. To compact old outbox rows, first notify consumers and choose a retention boundary, then run:

    ci changes --config config.yaml --compact-before 100000

Compaction is operator controlled. It emits a resync marker. File mode uses immutable full export generations and does not support incremental cursors.

## Backup, restore and asset cleanup

Stop the foreground Runner and standalone one-shot collection before backup. The backup command takes the runner and storage writer locks; it fails if an active writer owns a lock. It includes data under storage.root, not the YAML configuration file or environment variables. Back up the config separately using the operator's protected configuration process.

    ci backup --config config.yaml --output /secure/backups/ci-YYYYMMDD.zip
    ci restore --archive /secure/backups/ci-YYYYMMDD.zip --target /var/lib/content-intelligence-restore

Restore requires a new target directory. Validate restored item/asset hashes and compare manifests before switching an operator-managed service to the restored directory. Keep the original data root untouched until that comparison is complete.

File and Hybrid asset cleanup is reference checked. Review candidates first:

    ci cleanup-assets --config config.yaml

The default is a dry run. To move candidates into data-root/quarantine/assets after review:

    ci cleanup-assets --config config.yaml --apply

Unreferenced assets are moved to quarantine with their original bytes preserved. Export generations are retained indefinitely in this release; archive them with the data-root backup and remove them only through an operator-reviewed retention process.

## Retention and limits

- Terminal job and request records follow scheduler.job_retention_days (default 90 days); active records are never pruned.
- Runner logs rotate at 2 MB per file with five backups.
- CDC rows have no automatic time-based deletion. Compaction is explicit and makes older cursors require a resync.
- Export generations are retained indefinitely; no automatic export or asset deletion is performed.
- Overview job/export pages return bounded result sets. Disk free space is volume-wide. Storage byte reporting is the SQLite index file size only; File/Hybrid asset-tree totals are not measured in the overview to avoid walking an unbounded asset tree.

## Platform service checks

The sample systemd unit is in web-workbench.md. On Linux, install it under a dedicated account, then verify start, status, stop and restart with systemctl before a production trial. On Windows, use the operator's approved Task Scheduler/service wrapper and verify start, stop and restart with the service owner. This repository's CI matrix exercises Ubuntu and Windows Python tests and clean base/Web wheel installs; it does not register or control operating-system services.
