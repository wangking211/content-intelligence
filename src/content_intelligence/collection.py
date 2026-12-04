"""One-shot collection orchestration shared by CLI and callers."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from content_intelligence.config import ConfigError, resolve_data_root
from content_intelligence.content_item import validate_content_item
from content_intelligence.optional_providers import ProviderRegistry
from content_intelligence.sources import Candidate, CollectionError
from content_intelligence.storage import StorageError, open_storage


def collect_dataset(config: dict[str, Any], dataset_id: str) -> tuple[dict[str, Any], int]:
    dataset = next((d for d in config["datasets"] if d["id"] == dataset_id), None)
    if dataset is None:
        raise ConfigError(f"unknown dataset: {dataset_id}")
    job = {"job_id": str(uuid.uuid4()), "dataset": dataset_id, "discovered": 0,
           "inserted": 0, "updated": 0, "unchanged": 0, "skipped": 0, "failed": 0,
           "error_codes": []}
    policy = config.get("policy", {})
    stats_code = 0
    root = resolve_data_root(config)
    store = open_storage(config["storage"]["mode"], root,
                         root / config["storage"].get("sqlite", "index.sqlite"))
    try:
        for source in dataset.get("sources", []):
            provider_name = source["provider"]
            provider_cfg = config.get("providers", {}).get(provider_name, {"enabled": True})
            if source.get("enabled", True) is False or provider_cfg.get("enabled", False) is False:
                job["skipped"] += 1
                job.setdefault("source_results", []).append({"source_id": source["id"], "status": "SKIPPED_DISABLED"})
                continue
            try:
                provider_settings = {**config.get("providers", {}),
                    provider_name: {**provider_cfg, "allow_hosts": sorted(set(provider_cfg.get("allow_hosts", [])) | set(source.get("allow_hosts", [])))}}
                provider = ProviderRegistry(provider_settings, policy).create(provider_name)
                checkpoint_key = f"{dataset_id}--{source['id']}"
                checkpoint_text = store.get_checkpoint(checkpoint_key)
                checkpoint = json.loads(checkpoint_text) if checkpoint_text else None
                candidates, cursor, feed_result = provider.discover(source, checkpoint)
                job["discovered"] += len(candidates)
                failed_before = job["failed"]
                for candidate in candidates:
                    try:
                        stored = _store_candidate(store, dataset_id, source, provider, candidate, policy, job)
                    except (StorageError, OSError, sqlite3.Error):
                        job["failed"] += 1
                        job["error_codes"].append("STORAGE_FAILED")
                        stored = False
                    if not stored:
                        stats_code = 1
                if feed_result and feed_result.error_code:
                    job["failed"] += 1
                    job["error_codes"].append(feed_result.error_code)
                    stats_code = 1
                source_failed = job["failed"] > failed_before
                if cursor and not source_failed:
                    store.checkpoint(checkpoint_key, json.dumps(cursor, sort_keys=True))
                job.setdefault("source_results", []).append({"source_id": source["id"],
                    "http_status": feed_result.status_code if feed_result else None,
                    "discovered": len(candidates), "failed": job["failed"] - failed_before,
                    "status": "partial" if source_failed else "ok"})
            except CollectionError as exc:
                job["failed"] += 1
                stats_code = 1
                job["error_codes"].append(exc.code)
                job.setdefault("source_results", []).append({"source_id": source["id"], "status": "failed", "error_code": exc.code})
    finally:
        store.close()
    _atomic_write(root / "jobs" / f"{job['job_id']}.json", json.dumps(job, ensure_ascii=False, indent=2) + "\n")
    return job, stats_code


def _store_candidate(store, dataset_id: str, source: dict[str, Any], provider: Any,
                     candidate: Candidate, policy: dict[str, Any], job: dict[str, Any]) -> bool:
    source_url = candidate.url
    metadata = {"feed_url": candidate.source_url} if candidate.source_url else {}
    if source.get("provider") == "rsshub":
        metadata["publisher_url"] = source.get("url")
        metadata["rsshub_route"] = source.get("route")
    summary = candidate.summary
    content_text = None
    if summary:
        metadata["summary"] = summary
    item_status = "metadata_only"
    published_at = candidate.published_at
    if provider.capabilities.get("fetch_item", False):
        effective_policy = dict(policy)
        if source.get("rights_status") == "permitted" and source.get("permission_basis"):
            effective_policy["content_mode"] = "permitted_fulltext"
            effective_policy["permission_basis"] = source["permission_basis"]
        else:
            effective_policy["content_mode"] = "metadata_only"
            effective_policy.pop("permission_basis", None)
        result, extracted = provider.fetch(candidate, effective_policy)
        if result.status != "ok":
            job["failed"] += 1
            job["error_codes"].append(result.error_code or "UNAVAILABLE")
            return False
        source_url = result.url
        content_text = extracted.get("content")
        metadata["summary"] = summary or ""
        if extracted.get("title"):
            candidate.title = extracted["title"]
        item_status = extracted["status"]
    item = {"schema_version": "1.0", "id": "pending", "revision": 1, "type": "article",
            "title": candidate.title or source.get("title") or source["id"],
            "source": {"provider": source["provider"], "platform": source.get("platform") or urlsplit(source_url).hostname,
                       "external_id": candidate.external_id, "url": source_url,
                       "published_at": published_at, "author": None},
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "rights": {"status": source.get("rights_status", "unknown"), "notes": source.get("rights_notes", ""),
                       **({"permission_basis": source["permission_basis"]} if source.get("permission_basis") else {})},
            "assets": [], "metadata": metadata, "tags": [], "status": item_status}
    if content_text is not None:
        item["content_text"] = content_text
    errors = validate_content_item(item)
    if errors:
        job["failed"] += 1
        job["error_codes"].append("INVALID_CONTENT_ITEM")
        return False
    outcome = store.put(dataset_id, item)
    job[outcome] += 1
    return True


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".job-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content); stream.flush(); os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)
