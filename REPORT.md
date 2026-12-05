# CI-NEXT-005 execution report

- Repository: `wangking211/content-intelligence`; branch: `main`.
- Baseline: `a4d570598e41d82c5a2d5a97d599dc6367315ef0` (CI-NEXT-004).
- Final commit: recorded in Git history with this report.
- Run date: 2026-12-05 (Asia/Shanghai); Windows; Python 3.12.9.
- CI-NEXT-004 is present in the baseline and remained covered by the full regression suite.

## Implementation

- Added source/dataset `schedule.interval` and `schedule.daily` plans, legacy `interval_seconds` compatibility, enable flags, source overrides, IANA timezones, DST gap/repeat handling, persisted UTC due/attempt/success state, config fingerprint invalidation, and coalescing after downtime.
- Added a single serial foreground scheduler (`ci run [--once]`), persistent running/progress/final job JSON records, interrupted-job recovery, source-scoped collection, an OS scheduler lock, bounded candidate/time budgets, exponential retry with jitter, `Retry-After`, cooldowns and configurable job retention. `ci jobs`, enriched `ci status`, and `ci doctor --probe` expose operations state. SIGTERM/Ctrl+C exits after the current bounded source attempt. Lifecycle logs are rotating structured JSON.
- Reused the existing storage checkpoints, existing SQLite `change_outbox`, existing single-writer locks and existing `jobs/` directory. No `runtime.sqlite`, new table, parallel message queue, or additional collection implementation was added, following the repository architecture guardrails. Jobs are retained for 90 days by default; pruning touches job JSON only.
- Added opt-in automatic immutable JSONL/Markdown/SQLite generations with SHA-256 manifests updated last. Added stable SQLite outbox paging with consumer-owned sequence cursors. File mode remains full-generation consumption. Membership changes and tombstones are not represented as complete CDC.
- Updated config templates, CLI docs, Windows Task Scheduler and Linux user-systemd examples, and compatibility/operations notes.

## Verification

- `python -m compileall -q src tests examples` — passed.
- `python -m pytest -q` — **94 passed**. Includes CI-NEXT-004 regression tests, virtual DST/clock tests, interval/source override tests, cross-process scheduler lock, forced child termination and interrupted recovery, retry policy, outbox replay, immutable export failure recovery, and independent stdlib JSONL/SQLite readers.
- `git diff --check` — passed; Git emitted only expected Windows LF/CRLF normalization warnings.
- `ci doctor --config config.example.yaml --json --probe` — passed; native RSS/HTTP available, optional providers disabled, runner directory writable and scheduler lock available.
- `ci run --config config.example.yaml --once` — passed with no due sources in the starter config; `ci jobs` returned an empty JSON list.
- Wheel rebuild attempted but blocked because this environment has neither `build` nor `hatchling`. No third-party build tool was installed. Linux CI and a clean final-wheel install remain unverified.

## Short live-source smoke (not duration acceptance)

- Temporary evidence directory: `C:\Users\wang\AppData\Local\Temp\ci-next-005-smoke-637673c398134592b364d736bf8bc2aa`; no sample data was added to the repository.
- Sources: public Hacker News RSS and arXiv `cs.AI` RSS; rights remained `unknown`, so only metadata was collected.
- Observed window from rotating job log: `2026-12-04T15:35:45Z`–`2026-12-04T15:36:51Z` (66 seconds). Hacker News: 20/20 items succeeded. arXiv: 25 items inserted, job `partial` because the smoke config deliberately capped candidates at 25; the source cursor was not advanced. This confirmed one source can succeed while another is partial.
- Three output formats were generated for both source attempts. The final temporary data tree was 361,614 bytes; before/after disk growth, CPU and memory were not measured.
- The smoke exposed a retry scheduling issue: `next_due` used the normal interval instead of a shorter persisted backoff. This was corrected; the final regression verifies exact rate-limit deferral and persisted retry timing. The source smoke was not rerun after that small correction.

## Acceptance matrix

Fixture results do not replace the required 24-hour and 7-day runs.

| ID | Status | Evidence / limitation |
|---|---|---|
| A01 | PARTIAL / BLOCKED | Source-tree doctor and no-external-service starter run pass. Final wheel build/install and Linux validation are missing. |
| A02 | PASS (tests) | Legacy interval, source override, daily timezone, DST spring gap and repeated-hour choice, clock rollback and missed-trigger coalescing are covered. |
| A03 | PASS (tests) | Cross-process scheduler lock rejects a second runner; existing storage writer lock serializes manual collection against scheduled collection. Collection remains serial. |
| A04 | PASS (fault injection) | A child runner is killed while a job is running; restart marks it `interrupted` and retries. Existing idempotency tests cover repeated item writes; this is not an exactly-once guarantee. |
| A05 | PASS (fixtures) | 429 `Retry-After` is persisted without shortening; 401/403 enter cooldown; retry attempts, jitter and cooldown are configurable. No live 429/403 source test was run. |
| A06 | PASS (tests + smoke) | Source-level execution and checkpoint rules are tested; the smoke's partial arXiv attempt did not prevent the Hacker News source from succeeding. |
| A07 | PASS (tests) | Restart/missed interval calculation coalesces overdue ticks into one attempt; no backlog replay. |
| A08 | PASS (tests) | JSONL/Markdown/SQLite generations and SHA-256 manifests are tested; injected publication failure preserves the prior manifest. |
| A09 | PASS (tests) | A separate standard-library-only process reads exported JSONL and SQLite snapshots. |
| A10 | PASS (tests) | SQLite outbox pages have stable sequence replay; File mode uses complete immutable generations. Membership-change and delete CDC are explicitly incomplete. |
| A11 | PARTIAL / BLOCKED | Windows Python 3.12.9 suite passes. Linux CI, wheel installation, and service stop/restart on Linux are missing. |
| A12 | BLOCKED | Only a 66-second two-source smoke ran; 24-hour continuous evidence is absent. |
| A13 | BLOCKED | Seven-day trial and post-trial provider regression are absent. CI-NEXT-004 fixture regressions pass, but live optional-provider checks remain unavailable. |

## Remaining release gates

Run a 24-hour collection and subsequent seven-day trial with approved sources before calling this production-ready. Capture actual schedule counts, latency, source success/partial/failure/skip denominators, duplicates, CPU/memory, and storage growth. Build/install the final wheel and run Windows/Linux stop/restart CI. The current host lacked the build backend, and no live optional RSSHub/Crawl4AI/Agent Reach/yt-dlp services were configured. No external versions are claimed as verified.
