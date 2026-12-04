# Content Intelligence

Standalone multimodal content collection and sharing toolkit. CI-001 provides `ci init` / `ci doctor`; CI-002 validates ContentItem v1 and semantic revisions; CI-003 validates offline Dataset/Source configuration; CI-008 adds file, SQLite, and hybrid persistence APIs.

## Quick start

Requires Python 3.11+.

```sh
python -m venv .venv
. .venv/bin/activate   # Windows: .venv\\Scripts\\Activate.ps1
python -m pip install -e .
ci init --config config.yaml
ci doctor --config config.yaml --json
```

`ci init` uses a packaged template, creates the file exclusively, and never overwrites an existing file. The starter config contains no source URLs and does not initiate network access.

## Content and storage APIs

`content_intelligence.content_item.validate_content_item(item, asset_root=...)` validates the v1 schema, HTTP(S) source URI, timezone-aware timestamps, safe POSIX asset paths, and (when a root is given) file containment, SHA-256, and size. `content_revision_hash` excludes fetch time, revision and provider. `content_identity` uses platform plus external ID when present, otherwise a conservatively canonicalized URL.

`content_intelligence.storage.open_storage(mode, root, sqlite_path)` opens `file`, `sqlite`, or `hybrid` storage. Each backend supports `put`, `get`, `query`, `checkpoint`, and `export`; a second writer is refused. The APIs are implemented and fixture-tested, but are not wired to source collection or the CLI yet.

## Scope

See `TASKS.md`, `ACCEPTANCE.md`, and `REPORT.md`. Native RSS/HTTP providers, command-line collection, external read examples, recovery fault injection, and real-source acceptance remain outstanding.
