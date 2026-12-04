# CI-NEXT-004 execution report

- Repository: `wangking211/content-intelligence`; branch: `main`.
- Baseline: `cda702b3609a1c3750418f70d63fca78ce50c992` (clean before this task).
- Final commit: this report is included in the implementation commit.
- Run date: 2026-12-04; OS: Windows; Python: 3.12.9.
- Scope followed `CI-NEXT-004` AUDIT, TASKS, CONTRACTS and ACCEPTANCE. No edits to ai-platform root, MindOS, or upstream source.

## Implemented

- Additive ContentItem v1 multimodal fields: video/audio/repository types; source platform/publisher URL; duration/language/subtitle state; asset language/kind/origin/model and millisecond segment metadata. Schema version remains 1.0 and existing free-form asset kinds remain accepted.
- Generalized RSS/Atom candidate metadata: audio/video enclosures, duration, authorship and publisher URL. Enclosure media is metadata only; it is not fetched automatically. RSSHub reuses bounded multi-page native feed collection and first-page conditional validators.
- Corrected source provenance: the discovered publisher URL remains the ContentItem source URL. Provider REST/CLI endpoints and provider-returned source URLs cannot replace it. Feed descriptions are excluded unless source rights are explicitly permitted with a permission basis; permitted summaries are HTML-stripped and bounded.
- Added Agent Reach adapter for `channels`, best-effort `--version`, and read-only `read URL`; uses argument arrays, isolated temporary home/work directory, bounded stdout/stderr/deadline, child cleanup, public URL checks, static channel/action allowlists and typed failures. Unknown output is `PARSE_FAILED`.
- Added yt-dlp adapter for single-video metadata JSON using `--ignore-config --no-playlist --dump-single-json --skip-download`. Media files are never downloaded. VTT subtitle download requires provider and source opt-ins plus permitted rights and a permission basis; output and local workdir are capped, hashed and parsed into ordered millisecond segments.
- Generalized file/Hybrid assets to bounded streaming, SHA-256/size verification, fsync and atomic publication under identity/revision-scoped relative paths. Default file/Hybrid asset cap is 25 MB; SQLite-only cap remains 1 MiB; Hybrid externalizes larger assets. Unindexed/unreferenced assets are quarantined. Rights downgrade detaches historical permitted asset references and SQLite BLOBs; protected content cannot cross Dataset boundaries.
- Added tests for media contracts, feed enclosure metadata, rights gates/revocation, storage modes/limits, Agent Reach argv/output behavior, yt-dlp metadata/subtitle behavior, provider-stable identity and output/deadline limits.
- Updated [README](README.md), [provider and operations notes](docs/providers-and-operations.md), config templates and the bundled/public schema copies.

## Verification

- `python -m compileall -q src tests examples` — passed.
- `python -m pytest -q` — **78 passed**.
- `git diff --check` — passed (Git only emitted working-copy LF/CRLF normalization warnings).
- An earlier wheel build (`content_intelligence-0.1.0-py3-none-any.whl`, SHA-256 `439c35e5d20f1a245ad7540967508c10ad1f2f7033c685bd69fbaea3aaa89274`) installed in a fresh Windows venv; `ci init` and `ci doctor --json` passed. That wheel predates the final source adjustments in this report and is not presented as a build of this exact tree.
- Final wheel rebuild was attempted but could not run: this environment lacks both the `build` module and `hatchling`; third-party build tools were not installed. Final-tree wheel installation is therefore unverified. Linux wheel and current remote CI were not run.
- Fixture tests used `tests/test_multimodal.py`, `tests/test_optional_providers.py`, `tests/test_storage.py`, `tests/test_sources.py`, and `tests/test_cli_collection.py`; test artifacts are temporary pytest directories. No new real media samples were saved.
- Agent Reach, yt-dlp, Docker, and operator RSSHub/Crawl4AI endpoints were unavailable. No optional provider was installed or contacted; no provider version is claimed as tested.

## Acceptance matrix

Fixture and live evidence are recorded separately. Live acceptance gaps remain BLOCKED; fixture success does not certify upstream production readiness.

| ID | Status | Evidence / limitation |
|---|---|---|
| A01 | PARTIAL / BLOCKED | Current source built and installed from a fresh Windows wheel; `ci init`/`ci doctor` passed. Linux wheel and current CI matrix results are missing. |
| A02 | BLOCKED | RSSHub route policy, multi-page parsing and fallback have fixture coverage. No live RSSHub endpoint, two authorized routes, version, or stopped-service test was available. |
| A03 | BLOCKED | Crawl4AI adapter contract and URL checks have fixture coverage. No live static/dynamic authorized page or measured service egress isolation was available. The config flag alone is not isolation evidence. |
| A04 | PARTIAL / BLOCKED | Agent Reach command construction, channel/action allowlist, empty/unknown output, timeout and failure mapping have fixtures. No installed executable/version/help output or live public GitHub/video sample was available. |
| A05 | BLOCKED | Video types, duration/source metadata, subtitle and no-subtitle states are fixture-tested. No three authorized real video records or live subtitle sample was available. |
| A06 | PASS (fixtures); BLOCKED (live) | VTT original/auto kind, language, millisecond cue times, hash, rights gate and size limits are tested. No live subtitle assets or transcription model were available; audio/transcription remains metadata-only/P1. |
| A07 | PASS (fixtures) | Unknown/restricted feed descriptions are omitted, full text and subtitles require permission, secret query URLs are rejected, and CLI stderr is not persisted. No live provider log audit was possible. |
| A08 | PASS (fixtures) | File/SQLite/Hybrid asset storage and limits, rollback, Hybrid external assets, quarantine, rights downgrade/history detachment, and Dataset protection are covered. Physical disk-full behavior was not exercised. |
| A09 | PASS (fixtures); BLOCKED (live change) | Repeat collection/idempotency and cross-provider identity are covered; candidate failure preserves cursor. No real upstream item change/version progression was available. |
| A10 | PASS (inherited + fixtures) | Prior CI-NEXT-002 independent stdlib reader consumed 440 JSONL rows and 440 SQLite snapshot rows with collector stopped; current tests verify multimodal asset hashes/snapshot handling. Prior evidence was not recreated. |
| A11 | BLOCKED | Migration/backup fixture tests exist, but no real pre-existing deployment database was supplied for backup and ID/revision/count reconciliation. |
| A12 | PASS (native inherited/fixtures); BLOCKED (optional upstreams) | Prior native collection evidence is inherited; current native/provider-isolation fixtures pass. No real optional-provider outage run or fresh three-source collection was performed. |

### Inherited real-source evidence (not reproduced this task)

The previous CI-NEXT-002 run collected Hacker News RSS (20 items), arXiv cs.AI RSS (419 items), and Python.org (1 webpage) twice in separate CLI processes. It reported 440 rows/events at revision 1; the stdlib reader saw 440 JSONL and 440 SQLite snapshot rows. BBC technology RSS timed out and NASA returned HTTP 429 while other sources continued. Evidence directory: `C:\Users\wang\AppData\Local\Temp\ci-next-002-accept-52aaa1870564432d8b2fec60a079e5ac`.

## Release gate and next evidence

The live release gate is **not green**: A01 lacks Linux/current CI; A02–A05 lack upstream service/real media evidence; A11 lacks an actual legacy database. Agent Reach/yt-dlp/RSSHub/Crawl4AI are not claimed production-ready, and no tested upstream version pins or deployment commands are claimed. Operator follow-up: pin/install optional tools independently, configure authorized public sources and rights, run `ci doctor --probe --json`, verify real egress policy, collect three video samples including subtitle and no-subtitle cases, repeat collection after a real upstream change, and reconcile an actual legacy database backup/migration. No live media sample path exists from this run.
