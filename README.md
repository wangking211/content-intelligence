# Content Intelligence

Standalone multimodal content collection and sharing toolkit. Current scope includes `ci init` / `ci doctor`, an additive ContentItem v1 multimodal contract, File/SQLite/Hybrid storage with recovery, native RSS/Atom and bounded HTTP collection, opt-in RSSHub/Crawl4AI/Agent Reach/yt-dlp adapters, podcast enclosure metadata, video metadata and explicitly permitted subtitle assets, and read-only exports/snapshots. Optional tools remain disabled unless configured and installed by the operator.

## Quick start

Requires Python 3.11+.

```sh
python -m venv .venv
. .venv/bin/activate   # Windows: .venv\\Scripts\\Activate.ps1
python -m pip install -e .
ci init --config config.yaml
ci doctor --config config.yaml --json
ci run --config config.yaml --once
ci jobs --config config.yaml --json
ci status --config config.yaml --dataset ai-news
ci collect --config config.yaml --dataset ai-news --once --json
ci query --config config.yaml --dataset ai-news --type article --limit 20 --json
ci export --config config.yaml --dataset ai-news --format jsonl
ci snapshot --config config.yaml --output ./exports/snapshot.sqlite
ci changes --config config.yaml --after 0 --limit 100 --page
ci backup --config config.yaml --output ./backups/content-intelligence.zip
ci restore --archive ./backups/content-intelligence.zip --target ./restored-data
```

`ci init` loads its packaged template, creates the file exclusively, and never overwrites. The starter config contains no source URLs, so collection has nothing to fetch until you add sources. Data remains local; do not commit collected content or credentials.

The Web workbench is optional and adds only FastAPI/Uvicorn: install with `python -m pip install -e ".[web]"`, then run `ci serve --config config.yaml --host 127.0.0.1 --port 8765`. It binds to loopback only, uses same-origin Host/Origin checks and CSRF tokens for mutations, and never accepts storage paths, executable commands, or provider service endpoints through the browser. Keep `ci run --config config.yaml` as the single scheduler process; Web collection and export requests are persisted under `storage.root/jobs/requests` and wait there while the runner is offline. See [`docs/deployment/web-workbench.md`](docs/deployment/web-workbench.md) for operator-managed Windows and systemd examples.

## Collection policy and security

Native providers support RSS 2.0, Atom, and HTTP(S) webpages. Private, loopback, and link-local addresses are denied unless the exact hostname is allowlisted for a local fixture or explicitly authorized service. Redirects are revalidated, DNS addresses are pinned to the connection, response size/redirect limits apply, and credentials in URLs are denied. Metadata only is the default; full text requires `rights_status: permitted` and a `permission_basis`. Agent Reach is read-only with explicit channel allowlists; yt-dlp metadata mode never downloads media. Subtitle files require an additional provider and source opt-in plus permitted rights. No provider is auto-installed.

## Content and storage APIs

`content_intelligence.content_item.validate_content_item(item, asset_root=...)` validates schema, timestamp/URL rules, safe asset paths, and optional asset hashes/sizes. Semantic hashes omit fetch time, provider, revision, and storage path. `content_intelligence.storage.open_storage(mode, root, sqlite_path)` supports `file`, `sqlite`, and `hybrid`; one writer is enforced with process-released OS locks. SQLite is authoritative for Hybrid revisions and memberships. Reads default to latest committed items; history is explicit.

The detached Data Hub adds a catalog, immutable CDC segments, integrity-checked standard-library readers, and consumer-owned transactional cursors over those existing exports/outbox. See [`docs/data-hub.md`](docs/data-hub.md) for publishing, snapshot reconciliation, rights modes, and independent-consumer examples.

Exports publish immutable format-specific generations and a manifest pointer. Permitted text/subtitles are stored as separately hashed content assets; unknown/restricted feed descriptions are not saved as summaries. File and Hybrid assets are atomically streamed under revision-scoped paths (25 MB default cap); SQLite-only assets are capped at 1 MiB. Hybrid externalizes larger files. Rights downgrades detach older protected asset references and quarantine unreferenced files. `examples/read_exports.py` reads JSONL or SQLite snapshots using only Python's standard library and verifies assets; it does not import this package.

## Scope

Continuous scheduling, provider permissions, backup/restore, and live-verification limits are in [`docs/providers-and-operations.md`](docs/providers-and-operations.md). `ci run` is a serial foreground loop; `ci run --once` processes only due sources. Existing interval configs remain valid; daily plans use IANA timezones. Job records and schedule state live under `storage.root/jobs`, with a single scheduler OS lock, rotating JSON logs and consumer-owned source checkpoints. Web requests progress through queued, claimed, running and terminal states in the same spool; request IDs link to separate job IDs. No second runtime or queue is introduced. SQLite/Hybrid expose versioned CDC pages through `ci changes --page`; File mode publishes immutable full generations. Backup and restore validate hashes and SQLite integrity and restore only into a new directory. Linux and Windows CI jobs are configured; approved live-source, 24-hour and 7-day release gates remain outstanding. See [`docs/reports/CI-NEXT-007_PRODUCTION_READINESS.md`](docs/reports/CI-NEXT-007_PRODUCTION_READINESS.md) for evidence and residual risks.
