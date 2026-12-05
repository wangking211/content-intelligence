# CI-NEXT-008 Source Catalog & Live Pilot

- Repository: `wangking211/content-intelligence`, branch `main`.
- Baseline: `4ee17d32e390e2444c7877d2340e7552aafb0e1b`.
- Final implementation commit: `1e3f53141647be919fd67f25cb434a5dc4627b18`.
- Run date: 2026-12-05 (Asia/Shanghai); Windows; Python 3.12.
- Task package: `CI-NEXT-008_Source_Catalog_Live_Pilot_Codex.zip`; extracted to `C:\Users\wang\AppData\Local\Temp\ci-next-008-ce98wcag`.
- No changes were made to the parent ai-platform repository.

## Implementation

- Added a versioned six-category source catalog and JSON Schema as package resources. Only the arXiv cs.AI feed has a fixed entry marked verified; its official documentation describes category-feed URL construction and instructs users to review API terms. Hacker News, video, podcast, GitHub release, and enterprise-blog templates remain candidates without a guessed source URL where the operator must configure or verify one. All entries state rights as `unknown`; importing a verified entry creates a disabled source. Installed template ID/version is recorded. Catalog upgrades only report changed fields and never overwrite operator edits.
- Added `ci catalog list` and `ci catalog add --template ... --dataset ...`. The optional Web workbench now has a Recommended Sources tab with category/provider/availability filters, inert previews, explicit destination dataset selection, and atomic batch import using the existing configuration ETag and atomic save path. Duplicate import is idempotent; source ID or URL conflicts return a structured conflict and leave the batch unapplied. Source ID edits through the Web API are rejected.
- Added bounded RSS/Atom continuation state to the existing source checkpoint. Candidate caps resume within a page and across pages; continuation checks the saved ETag/Last-Modified and restarts from the current feed head when a changed snapshot is detected. Cycle detection keeps only a bounded recent URL history and the scan has a 1,000-page safety cap. Candidate processing failures are retained in a checkpoint retry list (maximum 2 MB serialized checkpoint) so a bad item does not pin the feed cursor or discard later candidates. Retried writes continue using existing item identity/revision idempotency.
- Expanded the Content Library with source filtering, publish/fetch-time sorting, an explicit original-source link, and a text/subtitle preview endpoint. Preview requires item-level permitted rights; subtitle assets additionally require asset-level permission and hash validation. Preview is rendered as escaped text; remote images and media are not auto-loaded.
- No tables, queue, scheduler, storage format, Provider implementation, or new service were added.

## Source and provider evidence

- Official arXiv documentation: [RSS Feeds](https://info.arxiv.org/help/rss.html) states category RSS/Atom feeds are constructed from the category name and points users to arXiv API terms. The catalog records `https://rss.arxiv.org/rss/cs.AI` with status `verified`, date `2026-12-05`, and rights `unknown`. This records endpoint-format verification only; no live collection was run and no reuse permission is claimed.
- GitHub documentation: [REST API Feeds](https://docs.github.com/en/rest/activity/feeds) documents authenticated-user feed discovery and Atom media types, not a generic repository-release feed URL. The GitHub releases template therefore has no URL and remains a candidate.
- Hacker News's direct feed page could not be verified through the available documentation path; its template has no URL and remains a candidate. Video, podcast, and enterprise-blog entries also require an operator-supplied URL and access/rights review.
- No operator-approved sources or permissions were supplied. No external source content was collected. `ci doctor --config config.example.yaml --json --probe` reported native RSS/HTTP available; RSSHub, Crawl4AI, Agent Reach, and yt-dlp disabled. No optional software was installed or invoked.

## Verification

- `python -m pytest -q` — **127 passed, 1 skipped** on Windows/Python 3.12. The skip is the existing Windows symlink-permission test. One earlier full run had a timing-sensitive failure in the existing `test_live_runner_keeps_last_good_config_and_reloads_repair`; its standalone rerun and two subsequent full runs passed. This failure is not omitted from the test history.
- Focused run `python -m pytest -q tests/test_ci008_catalog.py tests/test_ci008_feed_continuation.py` — 11 passed, including continuation queue merge after retry failure.
- Catalog fixtures cover six categories, disabled/unknown-rights defaults, safe package validation, import idempotency, operator-edit preservation, atomic conflicts, ETag conflict, immutable IDs, and no-Web-extra CLI listing.
- RSS fixtures cover a page-sized candidate cap, within-page resume, following-page resume, unchanged ETag, snapshot change, and retrying a failed candidate while preserving the checkpoint.
- `node --check src/content_intelligence/web_static/app.js`, `python -m compileall -q src tests examples scripts`, and `git diff --check` passed on the final working tree. GitHub Actions [CI run #16](https://github.com/wangking211/content-intelligence/actions/runs/47500893597) passed on Ubuntu and Windows with Python 3.11 and 3.12; all four jobs completed tests plus wheel build and clean install smoke checks for base and Web extras. The later report-only [CI run #17](https://github.com/wangking211/content-intelligence/actions/runs/47501085358) passed three matrix jobs; Windows/Python 3.11 failed in existing CI-007A runner-recovery coverage. Its initial attempt failed `test_kill_runner_during_feed_read_preserves_checkpoint_and_retry_is_idempotent`; a failed-job rerun hit that same assertion and `test_live_runner_keeps_last_good_config_and_reloads_repair` (Windows `PermissionError`). The CI-008 implementation commit itself is run #16 and is green; latest report commit has this Windows/Python 3.11 gate open.
- `ci catalog list --json` returned six entries. `ci doctor --config config.example.yaml --json --probe` succeeded; it only probes configured local provider readiness and is not evidence of source collection.
- A temporary local fixture workbench was opened in Chrome at `http://127.0.0.1:8768/#items`. A malicious title and summary were visible as literal text in the browser accessibility tree; no `img`/`svg` child appeared in the detail view. The browser tool stopped when DevTools was opened because it could no longer confirm the current URL, so the JavaScript execution-marker assertion was not completed. This is partial evidence, not a complete browser XSS PASS. Fixture files were kept outside the repository at `C:\Users\wang\AppData\Local\Temp\ci008-browser-xss-dmx9s7h1`.
- The local environment did not have `build` or `hatchling`; CI run #16 built the wheel and passed clean base/Web install smoke checks in all four OS/Python matrix jobs. On CI run #17, the failed Windows/Python 3.11 test step skipped its dependent wheel smoke step.

## Acceptance matrix

| ID | Status | Evidence / limitation |
|---|---|---|
| A01 | PARTIAL | The implementation commit passed all four CI jobs and wheel smoke checks; the later report-only commit has an unresolved Windows/Python 3.11 failure in existing CI-007A runner-recovery tests (see verification notes). |
| A02 | PASS | Six categories validate against packaged schema; unverified endpoints stay unimportable; imported sources default disabled and rights unknown. |
| A03 | PASS | CLI and Web batch import share config validation/ETag/atomic save; tests cover stale ETag, idempotency, conflicts, manual edit preservation, and immutable IDs. |
| A04 | BLOCKED | No two RSS sources and webpage were approved for live access; no real collection was attempted. |
| A05 | PARTIAL | Existing RSS/video/podcast mapping fixtures and provider tests remain in the suite; no real multi-type source sample was authorized or collected this round. |
| A06 | PASS (fixtures) | Cross-round page/candidate continuation, changed-feed restart, and failed-candidate retry are covered. No claim is made about a live source with unstable pagination. |
| A07 | BLOCKED | RSSHub, Crawl4AI, Agent Reach, and yt-dlp environments/versions were not provided; no mocks are presented as real tool evidence. |
| A08 | PASS (tests) | Existing optional-provider failure isolation and native provider tests run in the regression suite; live outage drills were not run. |
| A09 | PASS (tests) | Existing independent JSONL/SQLite reader and CDC replay tests remain in the regression suite; no external consumer was launched against a live pilot. |
| A10 | PARTIAL | Real Chrome rendered fixture title/summary as text, but the browser execution assertion did not complete after the tool's URL-confidence stop. |
| A11 | BLOCKED | No target service wrapper/OS service-manager configuration was provided or exercised. Existing Task Scheduler/systemd examples are not operational evidence. |
| A12 | BLOCKED | No approved source set or 24-hour trial. |
| A13 | BLOCKED | No approved source set or seven-day trial/post-trial run. |
| A14 | PASS | This report distinguishes PASS, PARTIAL, and BLOCKED evidence and records the exact remaining gates. |

## Remaining gates and risk

- Supply approved sources plus permission basis and allowed metadata/text/subtitle scope before any live pilot. Templates do not grant permission.
- Provide optional service/CLI environments and pinned versions before CI-0085 can be completed.
- Complete the browser XSS assertion in a browser session whose URL remains verifiable; exercise the actual target OS service manager; collect the full 24-hour and seven-day evidence per `PILOT.md`.
- The snapshot-change policy restarts at the current feed head. Feeds that remove entries while pagination is pending cannot guarantee a snapshot-consistent historical crawl without a provider-supplied immutable cursor; monitor `snapshot_changed` and report this limitation.
- Production readiness is not established. CI-NEXT-007 and CI-NEXT-007A gates remain subject to their previous reports; 24-hour/7-day operation has not been demonstrated.
