# CI-NEXT-010A — Newsroom pilot readiness

## Release decision

Decision: **BLOCKED for live pilot / not production-ready**.

Reviewed baseline: `63a5dadbfb75ab97bd85dfda0c7b3907886ccc65`.
Implementation SHA tested by CI: `ada24c45c1d7d27b8b6712e3ab386965049906c9`.
CI run: `47522130259`; all four Windows/Linux × Python 3.11/3.12 jobs passed, including full pytest, compile/JavaScript validation, wheel build and clean install smoke test.

The code and operator register are ready for a controlled pilot after an operator supplies source permissions and a human reviewer. This task did not access real sources, create approval records, fabricate metric or event-label data, publish content, or claim production readiness.

## Gate status

| ID | Gate | Status | Evidence / outstanding requirement |
|---|---|---|---|
| A01 | Windows/Python 3.11 diagnosis | PASS | Exact Windows 3.11 traceback, environment and reproduced Windows atomic-replace observer race are documented in `CI-NEXT-010A_CI_FAILURE_ANALYSIS.md`. A post-fix four-way matrix is green. Local host has Python 3.12.9 only; Python 3.11 validation was performed on clean GitHub runners. |
| A02 | CI matrix | PASS | Workflow `47522130259`: Ubuntu/Windows × Python 3.11/3.12 all green; wheel/install smoke ran in each job. |
| A03 | Rights register | PARTIAL | Versioned schema, operator instructions, and an empty register are committed. No publisher approval exists, so there are no source records and no source is enabled. |
| A04 | 24-hour real pilot | BLOCKED | No operator-approved source set or permission references were supplied. No live requests or duration metrics were collected. |
| A05 | Evidence/rights safety | PASS (tests) | CI-010 coverage verifies rights scope, no body leakage, stale evidence and invalidation blocking review. No real rights withdrawal was exercised. |
| A06 | Event quality | BLOCKED | No 30-pair human-labeled set exists. Precision/recall/F1 and confusion matrix are not reported. |
| A07 | Agent compatibility | PARTIAL | See per-Agent results below. Only synthetic bundle data was used; failed subprocesses are not counted as successful integrations. |
| A08 | Browser security | BLOCKED | No real browser XSS/outbound-request audit was run for source title, summary, URL, event title and error text. |
| A09 | Editorial control | PASS (tests) | Approval is bound to reviewer, exact draft hash and evidence watermark; draft/evidence changes invalidate approval. No real editorial approval was created. |
| A10 | Service lifecycle | PASS (tests) | Runner termination, restart recovery, checkpoint preservation, manual request replay, duplicate/idempotency check, graceful stop and backup recovery are covered. Windows crash/restart test passes after the observer fix. |
| A11 | 7-day run | BLOCKED | Must follow a successful approved 24-hour trial; that prerequisite has not occurred. |
| A12 | Release decision | PASS (reporting) | This report records the exact tested SHA and truthful gate states. The overall release decision remains BLOCKED. |

## Rights register

- Register: `config/source-rights-register.yaml` — currently `sources: []`.
- Schema: `schema/source-rights-register.v1.schema.json`.
- Operator guidance: `docs/source-rights-register.md`.
- Validator: `scripts/validate_source_rights_register.py`.
- Validation result: `valid source rights register: 0 source(s), 0 enabled`.

No source names, permission bases, terms-review timestamps or approval references were invented. A public URL is not treated as permission to fetch, store, quote or redistribute content. Register credentials are rejected and must remain outside the register.

## External Agent results

| Agent | Version / model | Result | Evidence |
|---|---|---|---|
| Codex Desktop | Desktop build/model alias was not captured; current desktop agent session consumed the bundle | PARTIAL | Produced a Chinese brief, draft, review and validation from a local synthetic detached bundle. Validator: `review_required`, `structure_valid=true`, `review_valid=false`, `can_publish=false`. Not a real-source or independent-process integration. |
| Codex CLI | `0.149.0`; attempted `gpt-6-luna`, then `gpt-5.6-sol` | BLOCKED | Requests timed out; no report files were produced. |
| OpenCode | `1.18.33`; attempted `opencode/gpt-5.6-sol` | BLOCKED | Provider returned 401 because the configured API key had expired; no output was produced. Credential was not copied into the report. |

Synthetic output path from CI-NEXT-010: `C:\Users\wang\AppData\Local\Temp\ci010-newsroom-e69c3a3d88464c9fbeb3c9358168d76e\out\`. The prior report records the generated manifest hash, validation result and source evidence IDs. No source URLs were opened.

## Live-pilot metrics

Not collected: there is no approved source to contact. Therefore run IDs, request counts, source success/failure/rate-limit denominators, item changes, retries, latency, checkpoints, bytes, storage delta, CPU/memory, and redacted live error categories have no values. The synthetic bundle is not substituted for any of these metrics. Published, observed and fetched times remain distinct in the existing evidence contract.

## Remaining blockers

1. Operator completes and reviews source-rights records with valid permission references, allowed operations, attribution, retention and rate limits; keep each source disabled until approved.
2. An authorized operator runs and retains a bounded 24-hour trial with all required source/run metrics and no hidden gaps.
3. A human reviewer creates at least 30 documented event-pair labels across the required cases; report denominators and metrics only after labels exist.
4. Run real browser XSS, CSP, outbound-request, safe-link, keyboard and accessibility checks for all untrusted source fields.
5. Capture exact versions, provider/model, invocation, timeout, exit code, output paths and validator results for each supported Agent; resolve expired credentials before claiming support.
6. After the 24-hour gate passes, complete the seven-day service observation and backup/restore evidence.

Until these blockers close, keep the Newsroom workflow local and review-required. Do not publish automatically or describe it as production-ready.
