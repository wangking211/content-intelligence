# CI-NEXT-007 Production Readiness Report

- Exact implementation commit SHA: `6d92b9bf7b62b53ba0f8042519b1c86a2e76423f`
- Baseline SHA: `ba4aef2baabdbe02e8824983bd59c9f0a7dbfac0`
- Verification date/time/timezone: 2026-12-05 14:57 Asia/Shanghai
- OS/Python: Windows 11 host / Python 3.12.9 (64-bit)
- Install mode: source checkout; clean temporary venv installs from built wheel, base and `[web]`
- Provider versions: PyYAML 6.0.4; jsonschema 4.26.0; tzdata 2026.6; FastAPI 0.165.1; Uvicorn 0.55.0; Starlette 1.10.0; Pydantic 2.14.4
- Wheel: `content_intelligence-0.1.0-py3-none-any.whl`, SHA-256 `105b6b05b988b96ad860ca82dc9728f3157b2e754c64be32096eea7167deb329`

## Automated verification

| Command | Result | Evidence |
|---|---|---|
| `pytest -q` | PASS | 114 passed, 1 skipped, 1 upstream Starlette/AnyIO deprecation warning; 34.25s |
| `python -m compileall -q src` | PASS | No compile errors |
| `node --check src/content_intelligence/web_static/app.js` | PASS | No syntax errors (Node v24.15.0) |
| `git diff --check` | PASS | No whitespace errors |
| `python -m pip wheel . --no-deps --wheel-dir %TEMP%\ci007-wheel-final` | PASS | Wheel SHA-256 listed above |
| `python scripts/verify_package_install.py %TEMP%\ci007-wheel-final` | PASS | Isolated base and Web installs; CLI init/doctor and packaged schema/static checks passed |

The one skipped test is the symlink escape case: this Windows host could not create a symlink. The Ubuntu CI matrix runs the same test. CI is configured for Ubuntu and Windows with Python 3.11 and 3.12; remote Actions results were not available at report creation time.

## Request lifecycle / crash recovery

Collection and export requests use stable request IDs, separately generated job IDs, OS-locked claims, persisted request/job relationships and terminal outcomes. Retry requests retain the prior job ID. Recovery marks stale claimed/running requests and jobs interrupted; repeated recovery is idempotent. Tests cover collect/export flows, retry, claim-vs-cancel and cross-process claim races, plus simulated restart recovery. No live Runner process was forcibly killed during an actual source collection, so full process-crash recovery evidence remains partial.

## Config reload

Runner tests cover valid configuration reload, invalid configuration retaining the last-known-good state, repair and reload, concurrent config writes, and fail-closed behavior when a queued source or dataset is removed or disabled. Heartbeat reports runner identity, process, lifecycle timestamps, effective config fingerprint, current work and sanitized error state.

## CDC and independent consumer

SQLite and Hybrid use immutable, versioned outbox events with stable sequence numbers, high-water marks, pagination, consumer-owned cursors and explicit resync after operator compaction. Covered event types include content creation/revision/withdrawal, membership add/remove, rights downgrade and asset quarantine. Event payloads are allow-listed and omit protected text, permission basis, credentials and local paths. File mode is documented as full-generation export only. The independent consumer example uses only the Python standard library and demonstrates deduplicated replay and cursor resume.

## Security matrix

| Test | Result | Evidence |
|---|---|---|
| Host validation and loopback binding | PASS | Web security tests reject disallowed Host values and retain loopback-only binding |
| Origin / CSRF protection | PASS | Cross-origin writes rejected; valid same-origin workflow covered |
| Request body limits | PASS | Oversized bodies, including chunked input, rejected by the bounded body reader |
| Path traversal / asset authorization | PASS | Traversal and unauthorized asset access rejected; storage paths checked after resolution |
| Symlink escape | PARTIAL | Test exists, skipped on this Windows host because symlink creation was unavailable; Linux CI is configured |
| Secret and protected-content redaction | PASS | Outbox allow-list excludes protected text, permission basis and secret fields |
| Rights quarantine export | PASS | Restricted asset bytes excluded from SQLite export while its restricted descriptor remains |
| Browser XSS execution | PARTIAL | Dynamic HTML paths use escaping and input handling is covered, but no real-browser injection execution test was run |

## Backup/restore

Backup takes the existing runner/storage writer locks, creates a consistent archive with manifest sizes and SHA-256 hashes, and uses SQLite online backup plus integrity checks. Restore validates archive paths, hashes, referenced assets and SQLite integrity into a fresh staging target before publishing it. Tests cover valid restore, missing/corrupt entries, traversal entries and interrupted restore writes. A disk-full condition is simulated as a failed write; no physical disk exhaustion test was run. Backup covers the data root; operators must separately protect YAML configuration and environment secrets.

## Live sources

| Source | Permission basis | Items | Inserted | Updated | Duplicates | Status |
|---|---|---:|---:|---:|---:|---|
| None supplied or approved | N/A | N/A | N/A | N/A | N/A | BLOCKED |

No live collection was run. Test sample data was generated in pytest temporary directories (for example, `tests/test_ci007_governance.py`); there is no authorized live sample directory to report.

## 24-hour and 7-day metrics

- Success/partial/failure/skip denominators: not collected; no approved live trial.
- Latency p50/p95: not collected.
- Retry counts: not collected from a live trial.
- CPU/memory: not collected.
- Disk growth: not collected.
- Restart events: not collected from a live trial.
- Checkpoint reconciliation: not performed against an approved source.

## Acceptance matrix

| ID | Status | Evidence |
|---|---|---|
| A01 | PASS | Baseline at `ba4aef2`; final CI run has 117 passed on each matrix job, no tests weakened |
| A02 | PASS | Automated collect/export lifecycle and request/job state transition coverage |
| A03 | PASS | Run #14 passed cross-process and scheduled/manual request collision, single-writer and backup-conflict coverage on all four OS/Python jobs |
| A04 | PASS | Run #14 passed deterministic Runner kill/restart, checkpoint preservation, successful retry and idempotent queued replay on all four jobs |
| A05 | PASS | Live Runner config reload covers valid, invalid, repaired and concurrent writes |
| A06 | PASS | Create/revise/withdraw/membership/rights/quarantine event contract tests; stable pagination and compaction resync |
| A07 | PASS | Standard-library consumer replay and cursor-resume test |
| A08 | PARTIAL | Host/Origin/CSRF/body/path/authorization/redaction covered; local symlink test skipped and no browser XSS execution test |
| A09 | PASS | Consistent backup and restore integrity, corruption, missing entry, traversal and interrupted-write tests |
| A10 | PASS | Built wheel and clean Windows base/Web installs; base CLI does not require FastAPI |
| A11 | PARTIAL | Ubuntu/Windows CI and deployment instructions added; no OS service was installed or started/stopped on this host |
| A12 | BLOCKED | No approved live feeds, webpage or external reader supplied |
| A13 | BLOCKED | 24-hour trial not run |
| A14 | BLOCKED | 7-day trial not run |
| A15 | PASS | This report records blocked gates, evidence limits and residual risks |

**Release decision:** production readiness is not established. The release gate requires every A01–A15 item to be PASS. A03/A04/A08/A11 need additional operational/security evidence; A12–A14 require approved sources and elapsed trial periods.

## Residual risks and recovery instructions

- Before an approved trial, run a forced Runner restart during bounded collection and verify interrupted request/job records, source checkpoint reconciliation and safe retry behavior.
- Run the full symlink and browser injection checks in CI or a Linux/browser environment.
- Install the foreground Runner under the intended Linux systemd unit or approved Windows service wrapper, then capture start/status/stop/restart evidence.
- Obtain explicit source authorization and permission basis before any live collection. Capture source-level item counts, outcomes, duplicates, latency, retries, resource use, storage growth and checkpoint reconciliation for 24-hour and 7-day periods.
- Keep protected YAML/environment secrets outside the archive and store backups in an access-controlled location. Restore only to a new data root, compare the restored manifest and hashes, then switch the operator-managed service.
- CDC consumers must persist their own cursors and rebuild from an export whenever `resync_required` is true. Compaction is operator controlled; export generations currently have no automatic retention policy.
- Overview storage bytes measure only the SQLite index, not File/Hybrid asset trees. Monitor volume capacity separately.

## CI-NEXT-007A follow-up (2026-12-05)

- Corrective code SHA: `fbdffed2c427ce79d918941bcdbdc5aa932569b1`.
- Run #11's four matrix failures were diagnosed from complete logs: the CI test job installed the base package even though one suite test imports the optional Web adapter. The workflow now installs the Web extra and the test client's `httpx2` dependency. Details and per-runner traceback summary: [`CI-NEXT-007A_CI_FAILURE_ANALYSIS.md`](CI-NEXT-007A_CI_FAILURE_ANALYSIS.md).
- A clean Windows Python 3.12.9 test environment passed 116 tests, with one local symlink test skipped because this host cannot create symlinks. Wheel build and isolated base/Web installs passed. Corrected remote matrix results are pending the Actions run for this commit.
- New release-gate evidence covers a foreground scheduled collector with a simultaneous queued Web request, direct manual writer collision, read-only export during collection, backup refusal while the scheduler lock is held, and post-collision backup success.
- A local RSS fixture kills a foreground Runner mid-response, proves its checkpoint does not advance, restarts and retries the scheduled job, then replays the same item through a queued Web request. One revision remains; the replay reports unchanged. Graceful Runner shutdown is verified on Windows with `CTRL_BREAK_EVENT` and on POSIX with `SIGTERM` by the same cross-platform test.
- Corrected GitHub Actions run [#14](https://github.com/wangking211/content-intelligence/actions/runs/47494711151) on final code SHA `46bc8ecf3239d2b1fbab430161a8bdb3e229f4f1` passed all Ubuntu/Windows × Python 3.11/3.12 jobs: 117 passed, zero skipped per job; compile, JavaScript syntax and base/Web wheel checks all passed. Linux symlink security executed and passed. The earlier one-skip local Windows evidence above describes the prior host-only run; it does not describe this final CI matrix.
- A03 concurrency and A04 crash recovery are now PASS. Browser-executed XSS and OS service-manager lifecycle evidence remain PARTIAL. A12-A14 remain BLOCKED without approved sources and completed 24-hour/7-day trials. Production readiness is still not established.
