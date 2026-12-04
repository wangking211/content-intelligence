# Content Intelligence

Standalone multimodal content collection and sharing toolkit. Current scope includes `ci init` / `ci doctor`, ContentItem v1 validation, Dataset/Source config validation, File/SQLite/Hybrid storage with recovery behavior, native RSS/Atom and bounded HTTP collection, opt-in RSSHub/Crawl4AI adapters, and read-only exports/snapshots. Agent Reach is recognized but remains unsupported until a verified adapter is delivered.

## Quick start

Requires Python 3.11+.

```sh
python -m venv .venv
. .venv/bin/activate   # Windows: .venv\\Scripts\\Activate.ps1
python -m pip install -e .
ci init --config config.yaml
ci doctor --config config.yaml --json
ci collect --config config.yaml --dataset ai-news --once --json
ci query --config config.yaml --dataset ai-news --type article --limit 20 --json
ci export --config config.yaml --dataset ai-news --format jsonl
ci snapshot --config config.yaml --output ./exports/snapshot.sqlite
```

`ci init` loads its packaged template, creates the file exclusively, and never overwrites. The starter config contains no source URLs, so collection has nothing to fetch until you add sources. Data remains local; do not commit collected content or credentials.

## Collection policy and security

Native providers support RSS 2.0, Atom, and HTTP(S) webpages. Private, loopback, and link-local addresses are denied unless the exact hostname is allowlisted for a local fixture or explicitly authorized service. Redirects are revalidated, DNS addresses are pinned to the connection, response size/redirect limits apply, and credentials in URLs are denied. Metadata only is the default; full text requires a source marked `rights_status: permitted` with a `permission_basis`. Optional external providers remain disabled and unsupported providers report that state explicitly.

## Content and storage APIs

`content_intelligence.content_item.validate_content_item(item, asset_root=...)` validates schema, timestamp/URL rules, safe asset paths, and optional asset hashes/sizes. Semantic hashes omit fetch time, provider, revision, and storage path. `content_intelligence.storage.open_storage(mode, root, sqlite_path)` supports `file`, `sqlite`, and `hybrid`; one writer is enforced with process-released OS locks. SQLite is authoritative for Hybrid revisions and memberships. Reads default to latest committed items; history is explicit.

Exports publish immutable format-specific generations and a manifest pointer. Permitted full text is stored as a separately hashed content asset; it is never hidden in the summary. `examples/read_exports.py` reads JSONL or SQLite snapshots using only Python's standard library and emits source links; it does not import this package.

## Scope

Optional provider configuration, backup/restore notes, and live-verification limits are in [`docs/providers-and-operations.md`](docs/providers-and-operations.md). See `TASKS.md`, `ACCEPTANCE.md`, and `REPORT.md` for implementation and acceptance status. Live optional-service acceptance, Linux/current remote CI evidence, migration against a supplied live database, tombstones, recurring scheduling, and sustained reliability evaluation remain outstanding.
