"""One-shot collection orchestration shared by CLI and callers."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import os
import time
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from content_intelligence.config import ConfigError, resolve_data_root
from content_intelligence.content_item import normalize_utc_timestamp, validate_content_item
from content_intelligence.optional_providers import ProviderRegistry
from content_intelligence.sources import Candidate, CollectionError, _retry_after_seconds
from content_intelligence.storage import StorageError, open_storage
from content_intelligence.source_rights import RightsGateError, approved_source


def collect_dataset(config: dict[str, Any], dataset_id: str, *, job_id: str | None = None,
                    selected_source_ids: set[str] | None = None,
                    clear_checkpoints: set[str] | None = None, on_update=None) -> tuple[dict[str, Any], int]:
    dataset = next((d for d in config["datasets"] if d["id"] == dataset_id), None)
    if dataset is None:
        raise ConfigError(f"unknown dataset: {dataset_id}")
    job = {"job_id": job_id or str(uuid.uuid4()), "dataset": dataset_id, "status": "running",
           "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
           "discovered": 0,
           "inserted": 0, "updated": 0, "unchanged": 0, "skipped": 0, "failed": 0,
           "error_codes": []}
    policy = config.get("policy", {})
    stats_code = 0
    started = time.monotonic()
    source_count_limit = policy.get("max_candidates_per_source", 500)
    total_budget = policy.get("max_collection_seconds", 300)
    root = resolve_data_root(config)
    store = open_storage(config["storage"]["mode"], root,
                         root / config["storage"].get("sqlite", "index.sqlite"),
                         max_asset_bytes=config["storage"].get("max_asset_bytes", 25_000_000))
    job_path = root / "jobs" / f"{job['job_id']}.json"
    def persist_job():
        _atomic_write(job_path, json.dumps(job, ensure_ascii=False, indent=2) + "\n")
        if on_update:
            on_update(job)
    try:
        persist_job()
        for source in dataset.get("sources", []):
            if selected_source_ids is not None and source["id"] not in selected_source_ids:
                continue
            provider_name = source["provider"]
            provider_cfg = config.get("providers", {}).get(provider_name, {"enabled": True})
            source_started = time.monotonic()
            source_started_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            source_before = {key: job[key] for key in ("discovered", "inserted", "updated", "unchanged", "failed")}
            if source.get("enabled", True) is False or provider_cfg.get("enabled", False) is False:
                job["skipped"] += 1
                job.setdefault("source_results", []).append({"source_id": source["id"], "status": "SKIPPED_DISABLED",
                    "attempted_at": source_started_at, "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    "latency_ms": 0, "network_requests": 0, "rights_state": source.get("rights_status", "unknown")})
                persist_job()
                continue
            try:
                approval = approved_source(config, source)
                if approval is not None:
                    source = dict(source)
                    source["rights_status"] = "permitted" if approval["body_allowed"] else "restricted"
                    source["permission_basis"] = approval["permission_basis"] if approval["body_allowed"] else None
                    source["redistribute_allowed"] = approval["redistribute_allowed"]
                job["source_id"] = source["id"]
                persist_job()
                provider_settings = {**config.get("providers", {}),
                    provider_name: {**provider_cfg, "allow_hosts": sorted(set(provider_cfg.get("allow_hosts", [])) | set(source.get("allow_hosts", [])))}}
                provider = ProviderRegistry(provider_settings, policy).create(provider_name)
                checkpoint_key = f"{dataset_id}--{source['id']}"
                if clear_checkpoints and checkpoint_key in clear_checkpoints:
                    store.checkpoint(checkpoint_key, "{}")
                checkpoint_text = store.get_checkpoint(checkpoint_key)
                checkpoint = json.loads(checkpoint_text) if checkpoint_text else None
                discovery_failed = False
                if provider_name in {"native_rss", "rsshub"}:
                    candidates, cursor, feed_result = provider.discover(
                        source, checkpoint, max_candidates=source_count_limit)
                else:
                    candidates, cursor, feed_result = provider.discover(source, checkpoint)
                source_retry_after_seconds = (_retry_after_seconds(feed_result.headers.get("retry-after"))
                                              if feed_result else None)
                if len(candidates) > source_count_limit:
                    candidates = candidates[:source_count_limit]
                    budget_hit = True
                    candidate_list_truncated = True
                else:
                    budget_hit = False
                    candidate_list_truncated = False
                job["discovered"] += len(candidates)
                failed_before = job["failed"]
                candidate_retries = []
                failed_candidates = list((checkpoint or {}).get("failed_candidates", []))
                max_candidate_retries = int(policy.get("max_candidate_retries", 5))
                for candidate_index, candidate in enumerate(candidates):
                    if time.monotonic() - started >= total_budget:
                        budget_hit = True
                        candidate_retries.extend(asdict(item) for item in candidates[candidate_index:])
                        break
                    try:
                        stored = _store_candidate(store, dataset_id, source, provider, candidate, policy, job)
                    except CollectionError as exc:
                        job["failed"] += 1
                        job["error_codes"].append(exc.code)
                        if exc.retry_after_seconds is not None:
                            job["retry_after_seconds"] = exc.retry_after_seconds
                        stored = False
                    except (StorageError, OSError, sqlite3.Error):
                        job["failed"] += 1
                        job["error_codes"].append("STORAGE_FAILED")
                        stored = False
                    except ValueError:
                        job["failed"] += 1
                        job["error_codes"].append("INVALID_CONTENT_ITEM")
                        stored = False
                    if not stored:
                        stats_code = 1
                        if provider_name in {"native_rss", "rsshub"}:
                            retry_attempt = int(getattr(candidate, "retry_attempt", 0)) + 1
                            failure = {"candidate": {**asdict(candidate), "retry_attempt": retry_attempt},
                                       "attempts": retry_attempt,
                                       "error_code": job.get("error_codes", ["COLLECTION_FAILED"])[-1],
                                       "failed_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
                            if retry_attempt >= max_candidate_retries:
                                failed_candidates.append(failure)
                            else:
                                candidate_retries.append(failure["candidate"])
                if feed_result and feed_result.error_code:
                    discovery_failed = True
                    job["failed"] += 1
                    job["error_codes"].append(feed_result.error_code)
                    if source_retry_after_seconds is not None:
                        job["retry_after_seconds"] = source_retry_after_seconds
                    stats_code = 1
                if budget_hit:
                    job["failed"] += 1
                    job["error_codes"].append("COLLECTION_BUDGET_EXCEEDED")
                    stats_code = 1
                source_failed = job["failed"] > failed_before
                can_advance = not discovery_failed and not candidate_list_truncated
                checkpoint_capacity_failed = False
                if can_advance and (cursor or candidate_retries):
                    if candidate_retries and provider_name in {"native_rss", "rsshub"}:
                        cursor = {**(cursor or {}),
                                  "retry_candidates": candidate_retries + (cursor or {}).get("retry_candidates", [])}
                    if failed_candidates and provider_name in {"native_rss", "rsshub"}:
                        if len(failed_candidates) > 1000:
                            job["failed"] += 1
                            job["error_codes"].append("FAILED_CANDIDATE_CAPACITY")
                            checkpoint_capacity_failed = True
                        else:
                            cursor = {**(cursor or {}), "failed_candidates": failed_candidates[-1000:]}
                    encoded_cursor = json.dumps(cursor, sort_keys=True)
                    if len(encoded_cursor.encode("utf-8")) > 2_000_000:
                        job["failed"] += 1
                        job["error_codes"].append("CHECKPOINT_TOO_LARGE")
                        stats_code = 1
                        checkpoint_capacity_failed = True
                    elif not checkpoint_capacity_failed:
                        store.checkpoint(checkpoint_key, encoded_cursor)
                elif cursor and not source_failed and not checkpoint_capacity_failed:
                    store.checkpoint(checkpoint_key, json.dumps(cursor, sort_keys=True))
                continuation_pending = bool(cursor and cursor.get("continuation"))
                retry_pending = bool(cursor and cursor.get("retry_candidates"))
                job.setdefault("source_results", []).append({"source_id": source["id"],
                    "http_status": feed_result.status_code if feed_result else None,
                    "attempted_at": source_started_at,
                    "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    "latency_ms": round((time.monotonic() - source_started) * 1000, 2),
                    "retry_after_seconds": source_retry_after_seconds,
                    "network_requests": 1 if feed_result is not None else None,
                    "discovered": job["discovered"] - source_before["discovered"],
                    "inserted": job["inserted"] - source_before["inserted"],
                    "updated": job["updated"] - source_before["updated"],
                    "unchanged": job["unchanged"] - source_before["unchanged"],
                    "failed": job["failed"] - failed_before,
                    "missing_published_at": sum(1 for item in candidates if not item.published_at),
                    "duplicate_ratio": (job["unchanged"] - source_before["unchanged"]) / max(1, job["discovered"] - source_before["discovered"]),
                    "backlog": len(candidate_retries) + len(failed_candidates),
                    "rights_state": "approved" if approval is not None else source.get("rights_status", "unknown"),
                    "continuation_pending": continuation_pending,
                    "retry_pending": retry_pending,
                    "failed_candidate_count": len(cursor.get("failed_candidates", [])) if cursor else 0,
                    "source_state": "failed" if discovery_failed or (source_failed and not retry_pending) else "retry_pending" if retry_pending else "continuation_pending" if continuation_pending else "complete",
                    "snapshot_changed": bool(cursor and cursor.get("snapshot_changed")),
                    "status": "partial" if source_failed else "ok"})
                persist_job()
            except CollectionError as exc:
                job["failed"] += 1
                stats_code = 1
                job["error_codes"].append(exc.code)
                if exc.retry_after_seconds is not None:
                    job["retry_after_seconds"] = exc.retry_after_seconds
                job.setdefault("source_results", []).append({"source_id": source["id"], "status": "failed", "error_code": exc.code,
                    "attempted_at": source_started_at, "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    "latency_ms": round((time.monotonic() - source_started) * 1000, 2),
                    "retry_after_seconds": exc.retry_after_seconds,
                    "failed": job["failed"] - source_before["failed"], "rights_state": source.get("rights_status", "unknown")})
                persist_job()
            except RightsGateError as exc:
                job["failed"] += 1
                stats_code = 1
                job["error_codes"].append("RIGHTS_NOT_APPROVED")
                job.setdefault("source_results", []).append({"source_id": source["id"], "status": "blocked", "error_code": "RIGHTS_NOT_APPROVED", "reason": str(exc),
                    "attempted_at": source_started_at, "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    "latency_ms": round((time.monotonic() - source_started) * 1000, 2),
                    "network_requests": 0, "rights_state": "blocked"})
                persist_job()
    finally:
        store.close()
    skipped_only = job["skipped"] > 0 and not any(job.get(field, 0) for field in ("discovered", "inserted", "updated", "unchanged", "failed"))
    job["status"] = "partial" if job["failed"] else "skipped" if skipped_only else "succeeded"
    job["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    exports = config.get("exports", {})
    if exports.get("on_collection") is True and job["status"] in {"succeeded", "partial"}:
        try:
            from content_intelligence.exports import publish_dataset_exports
            job["export_generations"] = publish_dataset_exports(config, dataset_id)
        except Exception:
            job["failed"] += 1
            job["error_codes"].append("EXPORT_FAILED")
            job["status"] = "partial"
            stats_code = 1
    persist_job()
    return job, stats_code


def _store_candidate(store, dataset_id: str, source: dict[str, Any], provider: Any,
                     candidate: Candidate, policy: dict[str, Any], job: dict[str, Any]) -> bool:
    source_url = candidate.source_url or candidate.url
    metadata = dict(candidate.metadata)
    if candidate.feed_url:
        metadata["feed_url"] = candidate.feed_url
    if source.get("provider") == "rsshub":
        metadata["rsshub_route"] = source.get("route")
    rights_status = source.get("rights_status", "unknown")
    permission_basis = source.get("permission_basis")
    permitted = (rights_status == "permitted" and bool(permission_basis)
                 and policy.get("allow_fulltext_when_permitted", True) is True)
    summary = candidate.summary if permitted else None
    content_text = None
    if summary:
        from content_intelligence.sources import extract_html
        _, plain_summary = extract_html(summary.encode("utf-8"))
        if plain_summary:
            metadata["summary"] = plain_summary[:1000]
    item_status = "metadata_only"
    published_at = candidate.published_at
    if provider.capabilities.get("fetch_item", False):
        effective_policy = dict(policy)
        if permitted:
            effective_policy["content_mode"] = "permitted_fulltext"
            effective_policy["permission_basis"] = source["permission_basis"]
        else:
            effective_policy["content_mode"] = "metadata_only"
            effective_policy.pop("permission_basis", None)
        effective_policy["include_subtitles"] = source.get("include_subtitles") is True
        effective_policy["subtitle_languages"] = source.get("subtitle_languages")
        result, extracted = provider.fetch(candidate, effective_policy)
        if result.status != "ok":
            job["failed"] += 1
            job["error_codes"].append(result.error_code or "UNAVAILABLE")
            retry_after = _retry_after_seconds(result.headers.get("retry-after"))
            if retry_after is not None:
                job["retry_after_seconds"] = retry_after
            return False
        # The discovered publisher URL is authoritative; never promote a provider endpoint or
        # provider-returned redirect URL into the public source identity.
        source_url = candidate.source_url or candidate.url
        content_text = extracted.get("content")
        if extracted.get("metadata"):
            metadata.update(extracted["metadata"])
        if extracted.get("provider_provenance"):
            metadata["provider_provenance"] = extracted["provider_provenance"]
        if extracted.get("title"):
            candidate.title = extracted["title"]
        if extracted.get("external_id"):
            candidate.external_id = str(extracted["external_id"])
        if extracted.get("author"):
            candidate.author = str(extracted["author"])
        elif extracted.get("metadata", {}).get("uploader"):
            candidate.author = str(extracted["metadata"]["uploader"])
        if extracted.get("published_at"):
            try:
                published_at = normalize_utc_timestamp(extracted["published_at"])
            except (TypeError, ValueError):
                job["failed"] += 1
                job["error_codes"].append("PARSE_FAILED")
                return False
        item_status = extracted["status"]
    item_type = extracted.get("type") if provider.capabilities.get("fetch_item", False) else None
    item_type = item_type or candidate.item_type or source.get("item_type")
    if not item_type:
        item_type = {"rss": "article", "atom": "article", "feed": "article",
                     "webpage": "webpage", "video": "video", "audio": "audio",
                     "repository": "repository"}.get(source["type"], "article")
    item = {"schema_version": "1.0", "id": "pending", "revision": 1, "type": item_type,
            "title": candidate.title or source.get("title") or source["id"],
            "source": {"provider": source["provider"], "source_id": source["id"],
                       "platform": candidate.platform or source.get("platform") or urlsplit(source_url).hostname,
                       "external_id": candidate.external_id, "url": source_url,
                       "published_at": published_at, "author": candidate.author,
                       "publisher_url": source_url},
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "rights": {"status": source.get("rights_status", "unknown"), "notes": source.get("rights_notes", ""),
                       **({"permission_basis": source["permission_basis"]} if source.get("permission_basis") else {})},
            "assets": list(candidate.assets), "metadata": metadata, "tags": [], "status": item_status}
    if content_text is not None:
        item["content_text"] = content_text
    asset_payloads = {}
    if provider.capabilities.get("fetch_item", False):
        for asset in extracted.get("assets", []):
            descriptor = {key: value for key, value in asset.items() if key != "content"}
            item["assets"].append(descriptor)
            if asset.get("content") is not None:
                asset_payloads[descriptor["path"]] = asset["content"]
    errors = validate_content_item(item)
    if errors:
        job["failed"] += 1
        job["error_codes"].append("INVALID_CONTENT_ITEM")
        return False
    outcome = store.put(dataset_id, item, asset_payloads) if asset_payloads else store.put(dataset_id, item)
    job[outcome] += 1
    return True


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".job-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content); stream.flush(); os.fsync(stream.fileno())
        for attempt in range(8):
            try:
                os.replace(temp, path)
                break
            except PermissionError:
                # Windows readers can briefly deny replacement while an open
                # handle is being closed. Retry that specific transient case;
                # all other errors and a persistent lock still fail closed.
                if os.name != "nt" or attempt == 7:
                    raise
                time.sleep(min(0.02 * (2 ** attempt), 0.2))
    finally:
        Path(temp).unlink(missing_ok=True)
