# CI-NEXT-003 execution report

- Baseline: `2c2123465abbd6f0b1366a463c09f661d0c92658` (task-package baseline; pre-task tree was clean).
- Final commit: recorded after commit in Git history.
- Run date: 2026-12-04; OS: Windows; Python 3.12.9.
- Scope: CI-008R, CI-009R, CI-003R, CI-005B, CI-006B and CI-014B implementation evidence. No changes to the ai-platform root, MindOS, or upstream projects.

## Implementation

- Storage: OS-released single-writer locks (Windows/Linux), constructor cleanup, read-only writer-lock bypass, SQLite-authoritative revisions/memberships/outbox in Hybrid mode, transactional SQLite writes, atomic File catalog, orphan quarantine, Hybrid mirror recovery, legacy SQLite backup/migration, last-seen tracking, latest-only default queries, history options, filter-before-limit and deterministic ordering.
- Assets and exports: permission-gated text asset storage with SHA-256/size/MIME/rights metadata; SQLite body limit 1 MiB; immutable per-format export generations and manifests; latest-only snapshots with dataset/asset views and a live-database overwrite guard.
- Collection: provider-neutral orchestration, per-source job reports, source-scoped cursors, no cursor advance after candidate failure, partial source failures, validator/page behavior and bounded retry handling.
- Providers: static allowlist for native RSS, HTTP, RSSHub and Crawl4AI; endpoint/route/rights config validation; opt-in bounded health probes. Agent Reach is deliberately unsupported until its CLI is present and verified.
- External reader: standard-library-only JSONL/SQLite reader validates asset hashes without importing the package.
- Operations: [provider configuration, rights, backup/restore, and runtime limitations](docs/providers-and-operations.md).

## Verification run

- `python -m compileall -q src tests examples` — passed.
- `python -m pytest -q` — **58 passed**.
- Unit/fixture tests include SQLite transaction rollback, lock contention/release, legacy migration backup, file catalog commit recovery, Hybrid mirror recovery/quarantine, asset failure paths, optional-provider API shapes, public/private URL policy, candidate failure cursor behavior, and export manifest crash behavior.
- Current run built `content_intelligence-0.1.0-py3-none-any.whl` (SHA-256 `c201a166a1e3e6c747e4ee55e0369f0fb97dd7faa797ffb4fd0150d79c451214`), installed it into a fresh Windows venv with declared dependencies, then ran `ci init` and `ci doctor --json` successfully. Linux wheel install and current GitHub Actions matrix results have not been observed.
- Docker and Agent Reach executables were absent. No operator endpoints or credentials were provided, so no optional service was installed, started, or contacted.

## Acceptance matrix

Fixture evidence is not live provider acceptance. Statuses are for this run and follow the CI-NEXT-003 task pack.

| ID | Status | Evidence / limitation |
|---|---|---|
| A01 | BLOCKED | Fresh Windows wheel install and `ci init`/`ci doctor` smoke passed; clean Linux wheel install and current CI matrix result are missing. |
| A02 | PASS (fixtures); BLOCKED (existing deployment migration) | All three backends test cross-Dataset identity/latest revision. Legacy SQLite rows and backup are fixture-tested; no live user database was supplied for count/ID migration reconciliation. |
| A03 | PASS (injected cases) | SQLite outbox denial rolls back item/membership; File catalog and export manifest publication plus Hybrid post-commit mirror recovery/quarantine are covered. Actual disk-full hardware/filesystem behavior was not exercised. |
| A04 | PASS | OS lock contention, read-only access, killed-process lock release, and failed-constructor cleanup have coverage. |
| A05 | PASS | Candidate failure/cursor preservation, retries, ETag/304, pagination cycles, long Retry-After deferral, Atom alternate links, and malformed links are fixture-tested. |
| A06 | PASS | Per-format manifests and export generation recovery, standard-library readers, snapshot dataset/asset views, and live DB overwrite guard have tests. |
| A07 | BLOCKED | RSSHub adapter and service response shape are fixture-tested; no live RSSHub instance or two authorized routes were available. Configure an operator-managed, pinned instance and repeat the two-route check. |
| A08 | BLOCKED | Crawl4AI documented REST shape, rights gate, and private-target screening are fixture-tested; no live service or authorized static/dynamic target was available. Configure egress isolation and repeat against a pinned service. |
| A09 | BLOCKED | No Agent Reach executable was installed or provided, so version/help and real public GitHub/video reads were not verified. Adapter remains unsupported. |
| A10 | PASS (tests) | Metadata-only is default; full text requires permitted rights plus a permission basis; body assets are hash-checked. Provider fixtures cover rights gating. Live provider/log credential checks remain unobserved. |
| A11 | PASS | Prior CI-NEXT-002 evidence: independent stdlib reader consumed 440 JSONL rows and 440 SQLite snapshot rows with collector stopped; evidence directory `C:\Users\wang\AppData\Local\Temp\ci-next-002-accept-52aaa1870564432d8b2fec60a079e5ac`. This was inherited evidence and not recreated in this run. |
| A12 | PASS (prior native sample); BLOCKED (optional services) | Prior native acceptance collected HN, arXiv, and Python.org twice in separate processes with 440 final rows and no spurious revisions. Optional provider versions, deployment commands, and real runs are unavailable. |

### Prior real-source evidence (inherited)

On 2026-12-04, the prior run collected Hacker News RSS (20 items), arXiv cs.AI RSS (419 items), and Python.org (1 webpage) twice in separate CLI processes. It recorded 440 rows/events at revision 1; the independent reader saw 440 JSONL and 440 SQLite snapshot rows. BBC technology RSS timed out and NASA returned HTTP 429; successful sources continued. Artifacts were under `C:\Users\wang\AppData\Local\Temp\ci-next-002-accept-52aaa1870564432d8b2fec60a079e5ac`. This evidence was not independently reproduced for CI-NEXT-003.

## Release gate and remaining work

The release gate is **not fully green**: A01 lacks Linux/current CI evidence; A02 lacks reconciliation against an actual pre-existing deployment database; A07–A09 lack live service evidence. Do not describe RSSHub, Crawl4AI, or Agent Reach as production-ready. No compose profiles or service pins are supplied because no service version was actually tested. There is no delete/tombstone API, recurring scheduler, durable outbox consumer cursor, or 24-hour/7-day reliability trial. See [provider and operations notes](docs/providers-and-operations.md) for setup and rerun instructions.
