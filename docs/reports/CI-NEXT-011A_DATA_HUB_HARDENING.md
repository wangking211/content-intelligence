# CI-NEXT-011A Data Hub Hardening

## Release evidence

- Implementation commit: `8aeafbd` (`fix(content-intelligence): harden data hub acceptance`).
- Reviewed base: `876d251a50c3e2b9f765ceba451360e2d74d43dc`.
- Local runtime: Windows 10, Python 3.12.9, SQLite 3.45.3.
- `python -m pytest -q`: **173 passed, 1 skipped** (65.87 s); one existing CI-NEXT-007A Windows runner timing test failed on its first full-suite run and passed on immediate isolated retry. The final full-suite run passed.
- Data Hub tests: **25 passed** before final full-suite run; the 20k case also passed isolated with measured duration and database sizes below.
- `python -m compileall -q src examples scripts`: passed.
- `node --check src/content_intelligence/web_static/app.js`: passed.
- `python -m pip wheel --no-deps . -w .tmp-wheel-011a`: passed.
- `python scripts/verify_package_install.py .tmp-wheel-011a`: base and Web wheel installs passed.
- `git diff --check`: passed.

## Acceptance gates

| Gate | Status | Evidence / limit |
|---|---|---|
| A01 Crash atomicity | PASS | Child process exits after segment read, after projection mutations, before cursor update, before commit, after commit and before output; restart proves atomic cursor/projection behavior and idempotent replay. Hosted Linux and Windows matrix passed on run retry. |
| A02 Persistent resync | PASS (local Windows) | Missing CDC range, foreign store, rights fingerprint change, explicit scope rebind and mismatched snapshot watermark fail closed; stale state persists after reopening the consumer DB. |
| A03 20k invalidations | PASS (synthetic) | 20,000 withdrawal/rights/quarantine/membership events across three datasets; no loss or cross-scope invalidation, acknowledgement is repeatable and does not move the cursor. End-to-end test measured 14.198 s and 3,174,400 bytes across the three consumer DBs on this Windows host. |
| A04 Rights matrix | PASS (synthetic) | Disabled, expired, stale and future terms; missing metadata scope; scheme/host/port/path checks; body fetch and store independently; redistribution independent of body scope; strict export and CDC filtering; body summary, local asset path and credential-like fields are redacted. These fixtures do not establish real-world authorization. |
| A05 Performance matrix | PARTIAL | Stage benchmark captures store writes, JSONL/SQLite snapshots, CDC publication, copy, detached read, complete verification, projection, resync, CPU/wall time, write/page p50/p95, peak RSS, bytes and runtime versions. The 20-row smoke result is [CI-NEXT-011A_BENCHMARK_20_SMOKE.json](CI-NEXT-011A_BENCHMARK_20_SMOKE.json): 3.792 s total, 36,020,224 B peak RSS. Existing 500-row baseline took 59.882 s; this is not used to extrapolate. 10k/50k/100k runs remain outstanding. |
| A06 Dataset isolation | PASS (synthetic) | Three datasets and separate consumer DBs; overlapping item identities are scoped; event invalidations are retained only in their target dataset; one consumer's cursor and acknowledgements do not advance another's. |
| A07 Transfer verification | PASS (local) | `read_exports.py --verify-all` validates snapshot artifacts and CDC manifests, hashes, store/schema bindings, sequence ranges and terminal watermark. Documentation covers complete-generation staging, verify/copy/verify/atomic-swap, trusted authenticated transfer, encryption, retention, backup/restore and stale-copy limits. |
| A08 Independent host | BLOCKED | No separate clean VM/consumer host was available in this run. No independent-host acceptance is claimed. |
| A09 GitHub matrix | PASS (hosted, rerun) | Actions run [47736326378](https://github.com/wangking211/content-intelligence/actions/runs/47736326378) for `6b3f6b871732c0a4b19fb1e3892c67936a58f650`: Linux 3.11/3.12 and Windows 3.12 passed on the first attempt. Windows 3.11 hit the known runner-interruption timing race on its first attempt, then its retry passed pytest and wheel/install verification. |
| A10 Release report | PASS | This report references implementation SHA `8aeafbd`; statuses distinguish local synthetic evidence from hosted and independent-host evidence. |

## Changes

- Consumer resync markers persist before snapshot validation; only complete, matching snapshot generations clear stale state. Snapshot projection is limited to the bound dataset.
- CDC application uses dataset membership scopes, persistent invalidations and explicit acknowledgements. Consumer identity/scope rebinding requires explicit reset plus full resync.
- Strict rights filtering now removes non-redistributable rows/events and strips body metadata, asset paths and credential-like fields when body sharing is not allowed.
- Detached complete-generation verification validates snapshot and CDC artifact integrity and chain watermarks. Read-only SQLite handles are closed explicitly for Windows file replacement.
- Tests cover process crash/restart, rights and resync cases, 20k invalidations and cross-dataset isolation. The synthetic benchmark remains stdlib-based and writes only to the caller-provided work directory.

## Remaining blockers and risks

- Run and retain 10k/50k/100k benchmarks on the target filesystem/host; the 20-row benchmark is a smoke test only.
- The first hosted matrix attempt exposed a timing-sensitive failure in the existing CI-NEXT-007A runner-recovery test; the failed job retry passed. Keep monitoring this flaky test rather than treating the retry as a code change.
- Complete A08 on a clean independent host with no Content Intelligence installation, record OS/Python/transfer hash/commands/timings.
- Strict rights records are operator-maintained assertions. Synthetic passing tests do not prove permission for any live source or transferred historical copy.
