# CI-NEXT-012 Source Operations and Quality

## Scope and result

Implementation is based on `f427b0f30592e41b68e9c37c72ebcf5b8cbe955a`. This change adds a versioned source catalog, source-level collection evidence and a read-only health view derived from retained job JSON. It does not add a queue, scheduler, registry, database table, or storage service. No source was enabled and no real collection request was made because the repository has no operator-approved source rights entry.

## Acceptance gates

| Gate | Status | Evidence and limits |
|---|---|---|
| A01 Windows recovery and CI matrix | PASS | Inspected failed run [47736881118](https://github.com/wangking211/content-intelligence/actions/runs/47736881118), job `146358884172`. The fixture's third-feed gate is now released as soon as replay enters. Repetition exposed the runtime root cause: Windows transiently rejects `os.replace` when a concurrent reader holds a JSON file handle, previously surfacing as `PermissionError` / `RUN_FAILED`. The existing atomic JSON writer now retries that Windows-specific transient error up to 8 times with bounded backoff; other errors still fail immediately. Recovery passed **20/20** consecutive local iterations (182.4 s). Hosted matrix [47744310516](https://github.com/wangking211/content-intelligence/actions/runs/47744310516) passed all four Linux/Windows × Python 3.11/3.12 jobs, including pytest and wheel smoke tests, on implementation commit `01954c1dc24d4c63c43c5291cb620cb8a8056cd5`. |
| A02 Source catalog | PARTIAL | 26 versioned templates exist. Two fixed endpoints are verified: [arXiv cs.AI RSS](https://rss.arxiv.org/rss/cs.AI), documented at [arXiv RSS help](https://info.arxiv.org/help/rss.html), and the [Hacker News RSS view](https://news.ycombinator.com/?feed=rss2). Twenty-four templates are configure-first candidates without a fixed endpoint. They remain inert. The 8-verified-endpoint acceptance is not met. Documentation links are provided as discovery starting points; they are not asserted to validate every endpoint or grant rights. |
| A03 Inert by default | PASS | Catalog templates retain unknown rights and are not enabled source configurations. Test asserts the 26-entry catalog is versioned and does not mark unconfigured entries verified. |
| A04 Rights and expiry | PARTIAL | The source test/probe checks the strict rights register before provider construction; collection retains its rights gate. Existing rights tests cover expiration and scope checks. The register documentation now explains allowed operations and warns that redirects, pagination, candidate URLs and external tools must remain disabled unless bounded. No publisher authorization is present; no live access is allowed. |
| A05 Operational quality evidence | PASS (local implementation) | Job source results now retain attempt/finish time, latency, status, HTTP code, Retry-After, discovered/inserted/updated/unchanged counts, missing publication dates, duplicate ratio, retry/backlog state and rights state. `/api/v1/source-health` aggregates only retained job evidence for 24-hour or 7-day UI windows, supports dataset filtering/pagination, and returns null when measurements are absent. Skipped sources are not counted as attempts. |
| A06 One real RSS collection loop | BLOCKED | No operator-confirmed terms, endpoint scope, retention or operation permissions are in the rights register. No external collection was performed. |
| A07 Two RSS sources and one webpage pilot | BLOCKED | Same rights and operator-confirmation blocker as A06. |
| A08 Provider versions and collected payload | NOT RUN | No providers were installed or invoked against a live source. |
| A09 Chinese briefing and human review | BLOCKED | Requires authorized collected source data. No generated briefing or publication was attempted. |
| A10 24-hour observation | NOT RUN | Requires a real authorized pilot and 24 hours of elapsed observation. |
| A11 7-day observation | NOT RUN | Requires a real authorized pilot and seven days of elapsed observation. |
| A12 10k/50k/100k performance | NOT RUN | Existing Data Hub smoke results are not extrapolated to these source-operation sizes. |
| A13 Independent host | BLOCKED | No independent clean host was available in this run. |
| A14 Browser and service lifecycle | PARTIAL | Source health UI is keyboard-operable through native controls and includes live status messaging; JS syntax and API behavior are tested locally. No browser-driven XSS audit or OS service lifecycle run is claimed. |
| A15 Package and hashes | PASS | Built wheel installs successfully in base and Web-extra environments. Final Web-capable wheel SHA-256 is `ce7e345c17ecb1db5b9ced937e9f59e54b9c724c7378786100d0a940ada7716a`. Implementation commit: `01954c1dc24d4c63c43c5291cb620cb8a8056cd5`. |

## Local verification

- Local host: Windows, Python 3.12 (repo support starts at Python 3.11).
- Targeted regression: `python -m pytest -q tests/test_ci012_source_operations.py tests/test_source_rights_register.py tests/test_ci011_data_hub.py` — 36 passed.
- Runner recovery regression: `python -m pytest -q tests/test_ci007a_release_gates.py::test_kill_runner_during_feed_read_preserves_checkpoint_and_retry_is_idempotent` — 20/20 consecutive passed (182.4 s).
- `node --check src/content_intelligence/web_static/app.js` — passed after UI changes.
- `python -m pytest -q` — **183 passed, 1 skipped** (69.96 s; two existing dependency deprecation warnings).
- `python -m compileall -q src examples scripts` — passed.
- `node --check src/content_intelligence/web_static/app.js` — passed.
- `python scripts/validate_source_rights_register.py` — passed; 0 sources, 0 enabled.
- `python -m pip wheel --no-deps . -w .tmp-wheel-012` — passed; final Web-capable wheel SHA-256 `ce7e345c17ecb1db5b9ced937e9f59e54b9c724c7378786100d0a940ada7716a`.
- `python scripts/verify_package_install.py .tmp-wheel-012` — base and Web wheel installs passed.
- `git diff --check` — passed.
- Hosted [Actions run 47744310516](https://github.com/wangking211/content-intelligence/actions/runs/47744310516) for implementation commit `01954c1dc24d4c63c43c5291cb620cb8a8056cd5` — all four matrix jobs passed.

## Changes

- Expanded the source template catalog to 26 source candidates with endpoint verification state, documentation link, provider capabilities, required scopes and suggested polling interval. Templates stay disabled and rights stay unknown until operators configure and approve them.
- Added source health aggregation over the existing durable job records, with bounded windows, pagination, source status counts, rate limiting, retry delay, collection counts, metadata quality and backlog diagnostics.
- Added an accessible source-health panel to the existing workbench. Quality indicators are diagnostics only and do not publish, approve, or mutate sources.
- Guarded the source test endpoint with the same strict rights decision before creating a provider.
- Documented source rights, expiration, and the limits of current endpoint-prefix checks for redirect, pagination, candidate and external-tool requests.
- Fixed the CI-NEXT-007A recovery test fixture's event ordering to avoid waiting for an HTTP handler that is itself blocked on the test's release event.
- Made the existing atomic job JSON writer tolerate short-lived Windows file-reader sharing violations, with bounded retries and a regression test that simulates transient replacement contention.

## Remaining operational blockers

An operator must provide publisher/source owner, reviewed terms, exact endpoints and allowed redirect/pagination/external-tool scope, permitted operations, retention, rate limits, attribution, approval reference and expiry. Once documented, the pilot must be run without auto-publishing, reviewed by a human, and observed for the full 24 hours and 7 days. Keep incomplete catalog candidates disabled until their exact endpoint and rights are reviewed.
