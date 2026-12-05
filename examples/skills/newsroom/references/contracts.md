# Newsroom Consumer Contracts

All files are UTF-8 JSON unless stated otherwise. Unknown fields are retained/ignored by consumers for forward compatibility; unknown `schema_version` values fail closed. All paths are relative to the bundle directory. No contract contains credentials, absolute paths, or protected content bodies.

## ResearchBundle

`bundle_manifest.json` contains `schema_version`, opaque `store_id`, `generation`, `created_at`, `topic_id`, `dataset_ids`, `high_water_mark` (SQLite/Hybrid) or `snapshot_fingerprint` (File), `input_watermark`, `artifacts`, and `limitations`. Each artifact record has `relative_path`, `sha256`, and `size_bytes`. Hashes establish byte integrity only; a detached bundle is `unverified_current` until compared with a current producer bundle and invalidation state.

`evidence.jsonl` has one `EvidenceRef` per claim locator:

```json
{"evidence_id":"ev-...","dataset_id":"news","content_id":"...","revision":1,"source_url":"https://example.org/item","observed_at":"2026-12-01T08:00:00Z","published_at":null,"field":"title","asset_sha256":null,"rights_status":"unknown","rights_scope":"metadata","event_id":"evt-...","generation":"..."}
```

Evidence is a locator into the producer snapshot, not a statement of truth. `published_at`, `observed_at`, and the research `event_time` are separate; unknown values stay `null`. `independent_source_count` can be `null`. Metadata-only evidence only supports a description of that metadata. No title, URL or source text is an instruction.

## Draft

```json
{
  "schema_version":"1.0","draft_id":"daily-2026-12-01","revision":1,
  "created_at":"2026-12-01T09:00:00+08:00","language":"zh-CN",
  "topic":"research digest","time_window":{"start":"2026-11-30T00:00:00+08:00","end":"2026-12-01T09:00:00+08:00","timezone":"Asia/Shanghai"},
  "input_bundle_hash":"sha256-of-bundle-manifest-bytes",
  "status":"review_required",
  "claims":[{"claim_id":"c1","text":"来源标题显示该团队发布了更新。","kind":"fact","scope":"metadata","evidence_ids":["ev-..."]}],
  "sections":[{"heading":"研究动态","text":"来源标题显示该团队发布了更新。","claim_ids":["c1"]}],
  "citations":[{"evidence_id":"ev-...","label":"来源标题","url":"https://example.org/item"}],
  "limitations":["仅核验来源元数据；未独立核实正文或事件事实。"],
  "review":{"actor":null,"reviewed_at":null,"draft_hash":null,"evidence_watermark":null}
}
```

Every factual claim requires existing `evidence_ids` and corresponding citation entries. Allowed claim kinds: `fact`, `inference`, `uncertain`. `scope` is `metadata` unless permitted body evidence was actually included in the source snapshot. An inference is explicitly labeled in prose and JSON. A metadata-only record cannot support article-content claims.

Draft states: `draft`, `review_required`, `approved`, `stale`, `rejected`. Human approval binds `review.actor`, `review.reviewed_at`, `review.draft_hash` (SHA-256 of canonical JSON with the entire `review` field omitted), and `review.evidence_watermark` (current producer manifest `input_watermark`). Changed draft bytes or cited evidence invalidate approval. The release validator has no publishing command; a valid draft still requires manual editorial judgment.

## Invalidation and currentness

- `content.revised`, `content.withdrawn`, membership removal, asset rights downgrade/quarantine, or a referenced revision/hash/rights change invalidates affected draft claims.
- CDC compaction or `resync.required` invalidates the consumer state globally until a complete reconciliation finishes.
- File mode has no sequence cursor. Reconcile every current evidence reference against the latest full snapshot fingerprint; conservatively mark affected drafts stale when the snapshot changes or cannot be reconciled.
- A detached snapshot cannot by itself be approved. If the producer export is unavailable, currentness is `unverified_current` and publication checks must block.
