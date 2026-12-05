# CI-NEXT-009 Topic & Event Research — Execution Report

- Repository: `wangking211/content-intelligence`, branch `main`.
- Baseline: `60038f6bf906ddba638dcb32794aebb2c72882d1`.
- Task package: `E:\workSpace\AIProject\ai-platform\CI-NEXT-009_Topic_Event_Research_Codex.zip`.
- Run date: 2026-12-05 (Asia/Shanghai); Windows, Python 3.12.
- External sources: none accessed; all test content is synthetic and local.
- Implementation commit: `a6dcfe5a2571a6b95d10b88d7cd5c4baded77da2` (`feat: add topic and event research`). This audit report is committed separately immediately after it.

## Delivered

- Dataset export generations now hash dataset-visible latest rows, rights/assets and membership. An unchanged export reuses a generation; `--force` deliberately publishes a fresh one. Generation manifest remains the atomic commit pointer. `ci exports prune` defaults to dry-run, validates dataset/format and enforces a 24-hour minimum grace period; current manifest artifacts are protected.
- Feed candidate processing now tracks bounded retry attempts and separates exhausted candidates into a capped failure list. Checkpoint state is only advanced when the serialized state fits the existing 2 MiB limit. `ci replay-failures` puts isolated failures back into the retry path without resetting the feed cursor. Collection results expose continuation/retry/failure state.
- Added optional JSON topic rules with version, dataset scope, English/Chinese terms, source type and time window filters. Matching is explainable and rule-based; no model or LLM is used. Full deterministic rebuilds write immutable matches/events/rules artifacts and an atomic SHA-256 manifest under `research/`; they do not modify ContentItems.
- Event grouping only combines exact normalized titles within the configured time window, within one dataset. Missing/uncertain time produces a singleton. Independent source count remains `null`; no event is asserted as fact. Manual confirm, reject, split, merge and lock decisions are versioned in a local journal and reapplied on rebuild. Current membership and rights are rechecked before evidence is returned.
- Added `ci research build/query/export/decide`, JSON/JSONL/Markdown research exports, a standard-library package reader example, and a Content Library research subview. Web reads use the latest built generation without launching a heavy build; decisions require CSRF token, configuration ETag and decision version.
- Added CDC consumer example handling rights/withdrawal invalidations and full-resync signals. No migration, table, scheduler, queue, Provider or secondary storage service was introduced.

## Verification

- `python -m pytest -q` — **137 passed, 1 skipped** on Windows/Python 3.12. Skip is an existing Windows symlink-permission test. One existing export fault-injection test initially stopped exercising its injected failure because default unchanged-generation reuse bypassed publication; it now uses `--force` to explicitly test new-generation manifest failure and preserve the previous generation.
- `python -m pytest -q tests/test_ci009_research.py` — **8 passed**. Includes CLI build/query/export and independent standard-library package-reader validation.
- `node --check src/content_intelligence/web_static/app.js` — passed.
- `python -m compileall -q src tests examples scripts` — passed.
- `git diff --check` — passed; Git emitted only expected working-tree LF-to-CRLF notices on Windows.
- 100,000 synthetic topic matches through `_events`: 1 event, 100,000 retained members, 10.4 seconds and 52.8 MiB tracemalloc peak on this machine. Command used an inline fixture; no source data or persistent fixture file was created. This measures the event-grouping stage only, not end-to-end 100k storage export/build or production resource limits.
- Web route tests exercise real local SQLite data, topic list/query, CSRF rejection, successful decision, and stale ETag/version conflict. A browser-based XSS execution assertion was not run.
- No wheel was built locally and no new GitHub Actions matrix run is claimed. The baseline CI-008 implementation had green four-way CI run #16; the later report-only run #17 had an unresolved Windows/Python 3.11 runner-recovery failure documented in `CI-NEXT-008_SOURCE_CATALOG_LIVE_PILOT.md`. CI-NEXT-009 needs a fresh Windows/Linux × Python 3.11/3.12 wheel/install run.

## Acceptance matrix

| ID | Status | Evidence / limitation |
|---|---|---|
| A01 | PARTIAL | Local Python 3.12 suite passes. No fresh four-way CI/wheel run for this change; historical Windows/Python 3.11 runner-recovery failure remains open. |
| A02 | PASS | Export fingerprint no-op reuse, explicit force, membership/right-aware refresh and generation failure preservation are covered. |
| A03 | PASS | Current membership and rights are reconciled; revoked content is removed from research matches/evidence. |
| A04 | PASS (tests) | Retry checkpoint remains bounded; failure isolation and operator replay are tested. No live feed failure injection was performed. |
| A05 | PASS (tests) | Retry candidates and exhausted candidates are separate, bounded and replayable. |
| A06 | PASS (tests) | Rule/match/event scope is dataset-specific; events from different datasets cannot be merged. |
| A07 | PASS (tests) | English and Chinese terms, explainable matched fields/reasons, source type/language filters are implemented without LLM. |
| A08 | PASS (tests) | Deterministic rebuild reuses unchanged generation and retains manual decisions; rights changes produce a new generation. |
| A09 | PASS (tests) | Exact normalized title/time grouping; independent source count remains unknown. No keyword-only event merging. |
| A10 | PASS (tests) | Confirm/reject/split/merge/lock persist across rebuild with optimistic version conflict checks. |
| A11 | PASS (tests) | Rights downgrade removes matches/evidence; evidence references only currently visible revisions. |
| A12 | PASS (tests) | Package artifact hashes/path boundaries are validated; included reader example uses only Python standard library. |
| A13 | PARTIAL | Local Web API uses real SQLite fixtures and CSRF/ETag/version checks; no browser XSS execution proof or browser accessibility audit was completed. |
| A14 | BLOCKED | No operator-approved source set, rights scope or labeled candidate-pair fixture was supplied. No live collection or precision/recall claim is made. |
| A15 | BLOCKED | No optional provider/service environment or 24-hour/7-day operational run was supplied. Provider readiness and production operation are not claimed. |

## Remaining gates and limitations

- Obtain explicit source authorization, scope and at least 30 human-labeled same-event/different-event pairs before a live pilot or quality metrics. Until then, do not enable or publish findings from unreviewed research output.
- Run the Windows/Linux Python 3.11/3.12 CI matrix with base/Web wheel install checks; resolve any existing Windows recovery gate before treating A01 as PASS.
- Complete browser-based XSS and keyboard/accessibility checks for the research subview. HTML text is escaped in the view, but this is not represented as a browser security audit.
- Run approved optional-provider, service-manager, 24-hour and 7-day operational checks before claiming production readiness.
- The 100k benchmark covers only event grouping with in-memory synthetic rows. Storage enumeration and full research build remain materialized in memory and require separate workload sizing before production-scale datasets.
- Export-generation cleanup protects the current manifest targets and uses a minimum age grace period. It does not maintain a cross-process lease for downloads of older generations; operators should not use cleanup while an older generation is actively being downloaded.
