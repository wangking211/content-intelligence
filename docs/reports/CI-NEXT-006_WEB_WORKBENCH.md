# CI-NEXT-006 Web Workbench Acceptance Report

- Date: 2026-12-05 (Asia/Shanghai)
- Repository: `wangking211/content-intelligence`
- Baseline HEAD: `1675248fa3ad1afbdf6606e9817a305cf3fd6bd1`
- Environment: Windows, Python 3.12.9, FastAPI 0.116.1, Uvicorn 0.35.0
- Scope: local Web workbench, shared query/export services, runner request spool and heartbeat, packaging, docs.
- Architecture: no database tables, second scheduler, external queue, or platform dependency added. The existing foreground runner consumes persisted JSON requests serially.

## Commands and Results

- `python -m pytest -q` — **97 passed**, one Starlette/AnyIO deprecation warning, 23.49 seconds.
- `node --check src/content_intelligence/web_static/app.js` — passed.
- `node C:\Users\wang\.agents\skills\impeccable\scripts\detect-csp.mjs` — `shape: null`, no patchable CSP config detected. The app sets CSP response headers in its local Web middleware.
- `python -m pip wheel . --no-deps --wheel-dir %TEMP%\ci006-wheel-final` — wheel built: `content_intelligence-0.1.0-py3-none-any.whl`, SHA-256 `9642d93dbbfbd294808ea6e7616c3bac8dedaf109649901a58007cd64bd15e72`.
- Wheel inspection — contains `web_static/app.js`, `web_static/index.html`, and `web_static/style.css`; FastAPI is not a base dependency and the `web` extra is present.
- Browser spot check — overview, source empty state, settings, default desktop viewport and 390×844 mobile viewport. The mobile page content no longer creates document-level horizontal overflow; wide tables remain horizontally scrollable within their own container. Screens were inspected in the browser session; no screenshot file was captured.

## A01–A13

| ID | Result | Evidence / remaining work |
|---|---|---|
| A01 | PARTIAL | Windows wheel built and inspected; Web dependencies are optional. A clean virtual environment install and Linux wheel/install were not run. |
| A02 | PASS | New 10,000-row test compares stable pagination and count across File, SQLite, and Hybrid storage. Unknown publication times render as `未知`. |
| A03 | PARTIAL | Web dataset/source create, edit, enable, config backup, ETag conflict, unknown-field preservation, and UI form paths are implemented. Runner invalid-config reload and saved/effective version behavior were not exercised in a live runner process. |
| A04 | PARTIAL | Duplicate request IDs, offline pending response, and queued cancellation are covered. Full runner consumption, process crash recovery, and scheduled/manual collision were not exercised end to end. |
| A05 | PARTIAL | Stop is checked between bounded source jobs; heartbeat freshness distinguishes offline from last success; job/request recovery records interruption. No kill/restart fault-injection run was performed. |
| A06 | BLOCKED | No operator-approved RSS or webpage URLs/rights basis were supplied for real Web collection. No live sources were fetched. |
| A07 | BLOCKED | No authorized live video source or available video/subtitle tool was supplied. No subtitle is fabricated; missing subtitles are shown as missing. |
| A08 | PARTIAL | Shared exporter now serves CLI and Web, validates asset size/hash, commits manifest last, includes stable SQLite views and source checkpoints separately from incomplete outbox CDC, and retains the legacy stable catalog path. Fixture regressions cover CLI export, manifest failure preservation and external-reader behavior; no live dataset was published. |
| A09 | PASS | Full existing and added test suite passes: 97 tests. Existing CLI forms and JSON output paths remain covered by regression tests. |
| A10 | PARTIAL | API tests cover non-loopback Host, Origin, CSRF, configuration ETag conflicts, and authorized routing primitives. The full XSS, path traversal, unauthorized-asset, credential-leak and oversized-body matrix was not run. |
| A11 | PARTIAL | Provider availability remains explicit (`disabled` / `not_probed`); existing adapter tests pass. No live optional-service outage test was run. |
| A12 | BLOCKED | No 24-hour or 7-day run was performed. Do not mark this release production-ready. |
| A13 | PARTIAL | Six-page UI is implemented; browser spot check covered overview, sources, settings, empty states and desktop/mobile layout. API paths have security tests, but no full browser workflow or screenshot artifact was recorded. |

## Live Sources, Exports, and Long Runs

- Approved live sources, permission bases, and collection times: none supplied; no live collection performed.
- Live export manifests and hashes: none. The Windows wheel hash above is a packaging artifact, not a dataset export.
- Optional providers: configuration states are reported from local config; no remote provider was probed or assumed available.
- 24-hour and 7-day trial metrics: not run. Success-rate denominators, deduplication, resource growth, storage growth, and restart behavior remain unmeasured.

## Remaining Release Gates

- Run clean-venv base and Web-extra installation on Windows and Linux.
- Exercise the complete Host/Origin/CSRF/XSS/path/asset/secret/body-limit matrix.
- Run a single approved two-feed-plus-one-webpage live flow with independent export reading.
- Test runner crash recovery, manual/scheduled collisions, stop behavior during a bounded source, config reload failure, and retry cooldown.
- Record actual 24-hour and 7-day trials before any production-ready claim.
