# CI-NEXT-011 — Content Data Hub Consumers

## Result

Implemented the detached Data Hub contract on existing immutable exports and the SQLite/Hybrid outbox. No new server, source database, queue, scheduler, runtime, or external provider was introduced. Source consumers own their independent cursors in local SQLite. The reader and consumer examples use only Python's standard library and operate on a copied `data/exports` directory.

**Release status: PARTIAL.** Local implementation and regression gates pass. A 100k end-to-end profile, crash-kill recovery exercise, four-platform CI evidence, and cross-machine/product acceptance are not evidenced by this workstation run. The report does not claim downstream product integrations or live source authorization.

## Acceptance

| Gate | Status | Evidence / remaining work |
| --- | --- | --- |
| A01 CI + wheel environments | PARTIAL | Local Python 3.12 full suite and wheel build pass. Initial GitHub Actions run 25 exposed a test-harness import-path issue on Linux/Windows; the path-based loader fix is in the follow-up commit. Confirm the new run before release promotion. |
| A02 catalog / manifest validation | PASS | Versioned schemas; independent reader checks catalog/store binding, manifest hash/size, artifact path/hash/size and rejects tampering. |
| A03 snapshot + CDC watermark | PASS | SQLite read transaction supplies rows and fixed high-water; immutable segment records `from`, `to`, high-water, minimum, store id, and chain link. File mode is snapshot-only and uses a snapshot fingerprint. Full resync refuses mismatched SQLite dataset watermarks. |
| A04 copied-directory, no CI installation | PASS | Subprocess test reads a copied `exports` directory using `examples/read_exports.py`; consumer implementation imports only stdlib. |
| A05 separate cursors | PASS | Integration test runs two consumer ids in separate SQLite files and observes independent bound state. |
| A06 crash recovery | PARTIAL | Event projection, pending invalidations, and cursor commit in one local SQLite transaction. No process-kill-at-each-commit-boundary fault-injection run was performed. |
| A07 idempotent replay | PASS | Re-running after a committed cursor applies zero events; transactional cursor is the replay boundary. |
| A08 persistent resync | PARTIAL | Missing range/store mismatch binds `resync_required`; only validated same-watermark full snapshots clear it. Automated mismatch/restart fault injection remains to be added. |
| A09 >10k invalidations | PARTIAL | Removed legacy 10,000-entry truncation; local invalidations are persisted in a SQLite table without a cap. No 10k+ fixture was run. |
| A10 withdrawal / rights / membership isolation | PARTIAL | Existing outbox emits these typed events; consumer applies dataset-scoped invalidations and removes matching local projection rows. More adversarial multi-dataset integration cases remain. |
| A11 rights register enforcement | PARTIAL | Strict mode validates enabled record, endpoint scope, review age and metadata operations before provider creation. Body fetch/storage and redistribution are separately gated. Tested unregistered-source rejection before provider creation and metadata-only scope plus endpoint mismatch; expiry and body/redistribution export matrix remains. |
| A12 restricted asset protection | PARTIAL | Restricted SQLite asset bytes remain NULL; readers accept NULL only for non-permitted assets and fail closed if permitted bytes are absent. Existing governance tests verify downgrade/quarantine behavior; dedicated copied-hub restricted-path matrix remains. |
| A13 100k benchmark | PARTIAL | Synthetic end-to-end 500-row profile completed; the 100k run was not performed. 500 rows took about 60 seconds on this workstation, so no linear extrapolation is claimed. |
| A14 three consumer examples + operations docs | PASS | MindOS cited-evidence projection, RI review-only import manifest, and topic-material index are provided; docs explicitly state no KB write, no medical advice, and no asserted deployment. |
| A15 cross-machine/product acceptance | BLOCKED | Requires an independently provisioned consumer host and product owners' real acceptance. Local tests cannot prove this gate. |

## Implementation

- Reused `.research-store-id`, immutable export artifacts/manifests and SQLite outbox. Added `exports/catalog.json` and immutable, hash-addressed `exports/changes/segment-*.jsonl` with a changes catalog. Atomic catalog pointer publication follows artifact and manifest writes.
- Captured SQLite snapshot rows and CDC high-water in the same read transaction. Sequence gaps are valid; cursors advance to the end of an explicit segment range.
- Added a detached standard-library reader with streaming JSONL, read-only SQLite, legal restricted/unknown NULL assets, path/symlink containment, size/hash verification, and store/schema binding.
- Added a consumer-owned SQLite projection. Consumer identity, store, dataset scope, schema, cursor and resync status are bound locally. Event application, invalidation persistence and cursor advancement commit atomically. Resync replaces projection and commits the cursor only after every published JSONL manifest validates at one watermark.
- Added opt-in strict rights-register enforcement. Default compatibility mode preserves existing fixtures and is expressly not authorization. Strict mode blocks unregistered or stale sources before provider creation; body and redistribution scopes are checked independently.
- Added read-only Data Sharing catalog details to the local workbench and three detached consumer projections.

## Verification

- `python -m pytest -q` — **154 passed, 1 skipped**, 1 Starlette/AnyIO deprecation warning.
- `python -m compileall -q src examples scripts` — passed.
- `python -m pip wheel . --no-deps --wheel-dir .tmp-wheel-final` — passed; wheel SHA-256 `9520ad78bbbf0e51da381382adea9f94287da4dfdcb65121ddd09d76a3e0f127`. Confirmed the strict rights schema is bundled in the wheel.
- `python -m pytest -q tests/test_ci011_data_hub.py` — **6 passed**.
- `python scripts/benchmark_data_hub.py --count 500 --work-dir .tmp-benchmark` — completed: 500 synthetic rows, CDC cursor 1000, 1 segment, consumer cursor 1000, 59.882 s wall / 7.953 s CPU, 5,195,835 traced Python peak bytes, 3,456,933 producer bytes, 2,350,978 copied hub bytes, 475,136 consumer DB bytes. Tracemalloc excludes native SQLite allocations. This is local synthetic data, not product or cross-machine acceptance.

## Audit and remaining risks

- A catalog hash provides integrity against accidental corruption, not publisher authenticity. Consumers still need trusted transfer/channel controls.
- An already copied artifact cannot be remotely revoked. Each consumer must reconcile rights and discard stale local copies.
- Snapshot exports made at different outbox watermarks intentionally cannot clear resync; operators must republish a coherent set without intervening writes.
- Strict rights mode is opt-in for compatibility. Operators must configure it and maintain genuine approvals; public availability is not permission.
- The full 100k gate may reveal filesystem/SQLite scaling costs. The 500-row timing indicates a dedicated benchmark environment or optimized seeded fixture is needed before claiming the target.
- A15 remains an external acceptance gate; these examples are integration shapes, not evidence that MindOS, RI, Agent Research, AICourse, or AIHealth are connected.

## Sample and release state

- Synthetic benchmark sample output: `docs/reports/CI-NEXT-011_DATA_HUB_BENCHMARK_500.json`.
- Test fixtures are generated in pytest temporary directories. Benchmark data was generated under the ignored local path `.tmp-benchmark` and is not a production sample.
- Initial pushed CI run: GitHub Actions run 47528568891; its test failure and correction are recorded at A01. Check the follow-up run before promoting the release status.
