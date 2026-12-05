"""Shared application operations used by the CLI and local Web workbench."""
from __future__ import annotations

import hashlib
import heapq
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import yaml

from content_intelligence.config import ConfigError, load_config, resolve_data_root, validate_config
from content_intelligence.exports import publish_dataset_exports
from content_intelligence.runner import list_jobs, recent_jobs, schedule_status
from content_intelligence.storage import StorageError, _SingleWriter, open_storage


def query_items(config: dict[str, Any], dataset: str, *, limit: int = 50, offset: int = 0,
                item_type: str | None = None, history: bool = False,
                source_id: str | None = None, rights: str | None = None,
                status: str | None = None, keyword: str | None = None,
                sort_by: str | None = None) -> dict[str, Any]:
    if not 1 <= limit <= 1_000_000 or offset < 0:
        raise ValueError("limit must be 1..1000000 and offset must be non-negative")
    if sort_by not in {None, "published_at", "fetched_at"}:
        raise ValueError("sort_by must be published_at or fetched_at")
    store = _open(config)
    try:
        if not any((source_id, rights, status, keyword)) and sort_by is None:
            return {"items": store.query(dataset, item_type, limit, history, offset),
                    "total": store.count(dataset, item_type, history), "limit": limit, "offset": offset}
        def matches(row):
            return ((not source_id or row.get("source", {}).get("source_id") == source_id)
                    and (not rights or row.get("rights", {}).get("status", "unknown") == rights)
                    and (not status or row.get("status") == status)
                    and (not keyword or keyword.casefold() in (str(row.get("title", "")) + " " + str(row.get("metadata", {}).get("summary", ""))).casefold()))
        filtered = []
        sortable = [] if sort_by else None
        total = 0
        scan_offset = 0
        chunk_size = 500
        while True:
            rows = store.query(dataset, item_type, chunk_size, history, scan_offset)
            if not rows: break
            for row in rows:
                if matches(row):
                    if sortable is not None:
                        sortable.append(row)
                    elif offset <= total < offset + limit:
                        filtered.append(row)
                    total += 1
            scan_offset += len(rows)
            if len(rows) < chunk_size: break
        if sortable is not None:
            def sort_key(row):
                value = (row.get("source", {}).get("published_at") if sort_by == "published_at"
                         else row.get("fetched_at"))
                return (value is not None, str(value or ""), str(row.get("id", "")), int(row.get("revision", 0)))
            sortable.sort(key=sort_key, reverse=True)
            filtered = sortable[offset:offset + limit]
        return {"items": filtered, "total": total, "limit": limit, "offset": offset}
    finally:
        store.close()


def overview(config: dict[str, Any]) -> dict[str, Any]:
    jobs = recent_jobs(config, limit=10)
    runner = runner_state(config)
    return {"storage_mode": config["storage"]["mode"], "dataset_count": len(config["datasets"]),
            "source_count": sum(len(d.get("sources", [])) for d in config["datasets"]),
            "runner": runner, "recent_jobs": jobs, "recent_exports": list_exports(config, limit=5),
            "operations": operations_metrics(config)}


def jobs_page(config: dict[str, Any], *, dataset: str | None = None, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    if not 1 <= limit <= 200 or offset < 0: raise ValueError("invalid job pagination")
    rows = list_jobs(config, dataset, limit=limit, offset=offset)
    return {"items": rows, "total": _count_jobs(config, dataset), "limit": limit, "offset": offset}


def health_summary(config: dict[str, Any], dataset: str) -> dict[str, Any]:
    store = _open(config)
    try:
        return {"dataset": dataset, "items": store.count(dataset),
                "sources": schedule_status(config, dataset), "runner": runner_state(config),
                "storage_mode": config["storage"]["mode"]}
    finally: store.close()


def config_etag(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save_config(path: str | Path, config: dict[str, Any], expected_etag: str) -> str:
    target = Path(path).expanduser().resolve()
    try:
        lock = _SingleWriter(target.with_name(target.name + ".write.lock"))
    except StorageError as exc:
        raise ConfigError("CONFIG_WRITE_BUSY") from exc
    try:
        if not target.is_file() or config_etag(target) != expected_etag:
            raise ConfigError("CONFIG_VERSION_CONFLICT")
        candidate = {key: value for key, value in config.items() if not key.startswith("_")}
        validate_config(candidate)
        target.with_suffix(target.suffix + ".bak").write_bytes(target.read_bytes())
        body = yaml.safe_dump(candidate, allow_unicode=True, sort_keys=False).encode("utf-8")
        fd, name = tempfile.mkstemp(prefix=".config-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(body); stream.flush(); os.fsync(stream.fileno())
            os.replace(name, target)
        finally:
            Path(name).unlink(missing_ok=True)
    finally:
        lock.close()
    return hashlib.sha256(body).hexdigest()


def enqueue_collection(config: dict[str, Any], dataset: str, source_id: str | None = None,
                       request_id: str | None = None, *, prior_job_id: str | None = None,
                       attempt: int = 1) -> dict[str, Any]:
    request_id = request_id or __import__("uuid").uuid4().hex
    if not all(ch.isalnum() or ch in "-_." for ch in request_id) or len(request_id) > 80:
        raise ValueError("invalid request_id")
    configured = next((d for d in config["datasets"] if d["id"] == dataset), None)
    if configured is None or (source_id and not any(s["id"] == source_id for s in configured.get("sources", []))):
        raise ValueError("unknown dataset or source")
    root = resolve_data_root(config)
    spool = root / "jobs" / "requests"
    spool.mkdir(parents=True, exist_ok=True)
    path = spool / f"{request_id}.json"
    if (root / "jobs" / f"{request_id}.json").exists() and not path.exists():
        raise ValueError("request_id conflicts with an existing job")
    created_at = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
    record = {"schema_version": "1.0", "request_id": request_id, "operation": "collect",
              "dataset_id": dataset, "dataset": dataset, "source_id": source_id,
              "created_at": created_at, "queued_at": created_at, "runner_id": None,
              "job_id": None, "attempt": max(1, int(attempt)), "status": "queued"}
    if prior_job_id:
        record["prior_job_id"] = prior_job_id
    record["runner_status"] = runner_state(config).get("status", "offline")
    if record["runner_status"] != "online": record["delivery"] = "pending_offline"
    return _create_request(spool, path, record, {"operation": "collect", "dataset": dataset,
        "source_id": source_id, "prior_job_id": prior_job_id, "attempt": max(1, int(attempt))})


def enqueue_export(config: dict[str, Any], dataset: str, formats: list[str] | None = None,
                   request_id: str | None = None) -> dict[str, Any]:
    if dataset not in {d["id"] for d in config["datasets"]}:
        raise ValueError("unknown dataset")
    formats = formats or config.get("exports", {}).get("formats", ["jsonl", "markdown", "sqlite"])
    if not isinstance(formats, list) or not formats or set(formats) - {"jsonl", "markdown", "sqlite"}:
        raise ValueError("unsupported export format")
    request_id = request_id or __import__("uuid").uuid4().hex
    if not all(ch.isalnum() or ch in "-_." for ch in request_id) or len(request_id) > 80:
        raise ValueError("invalid request_id")
    spool = resolve_data_root(config) / "jobs" / "requests"
    spool.mkdir(parents=True, exist_ok=True)
    path = spool / f"{request_id}.json"
    if (spool.parent / f"{request_id}.json").exists() and not path.exists():
        raise ValueError("request_id conflicts with an existing job")
    created_at = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
    record = {"schema_version": "1.0", "request_id": request_id, "operation": "export",
              "dataset_id": dataset, "dataset": dataset, "formats": formats, "created_at": created_at,
              "queued_at": created_at, "runner_id": None, "job_id": None, "attempt": 1, "status": "queued"}
    record["runner_status"] = runner_state(config).get("status", "offline")
    if record["runner_status"] != "online": record["delivery"] = "pending_offline"
    return _create_request(spool, path, record, {"operation": "export", "dataset": dataset,
        "formats": formats, "attempt": 1})


def _create_request(spool: Path, path: Path, record: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    try:
        lock = _SingleWriter(path.with_name(path.name + ".lock"))
    except StorageError as exc:
        raise ValueError("REQUEST_BUSY") from exc
    name = None
    try:
        if path.exists():
            previous = _read_json(path, {})
            defaults = {"dataset": previous.get("dataset_id"), "attempt": 1, "prior_job_id": None}
            if any(previous.get(key, defaults.get(key)) != value for key, value in expected.items()):
                raise ValueError("REQUEST_ID_CONFLICT")
            return {**previous, "duplicate": True}
        if (spool.parent / f"{record['request_id']}.json").exists():
            raise ValueError("request_id conflicts with an existing job")
        fd, name = tempfile.mkstemp(prefix=".request-", dir=spool)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(record, stream, ensure_ascii=False, sort_keys=True)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(name, path)
        return record
    finally:
        if name: Path(name).unlink(missing_ok=True)
        lock.close()


class RetryCooldown(ValueError):
    def __init__(self, seconds: int):
        self.seconds = max(1, int(seconds))
        super().__init__("RETRY_COOLDOWN")


def retry_job(config: dict[str, Any], job_id: str) -> dict[str, Any]:
    if not job_id or len(job_id) > 80 or any(not (ch.isalnum() or ch in "-_.") for ch in job_id):
        raise ValueError("invalid job id")
    root = resolve_data_root(config)
    try: job = json.loads((root / "jobs" / f"{job_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError): raise ValueError("job not found")
    if job.get("status") not in {"failed", "partial", "interrupted"} or not job.get("source_id"):
        raise ValueError("job is not retryable")
    schedule = _read_json(root / "jobs" / "schedule.json", {"sources": {}})
    key = f"{job.get('dataset')}/{job.get('source_id')}"
    retry_after = schedule.get("sources", {}).get(key, {}).get("retry_after")
    if retry_after:
        try:
            due = __import__("datetime").datetime.fromisoformat(retry_after.replace("Z", "+00:00"))
            seconds = (due - __import__("datetime").datetime.now(__import__("datetime").timezone.utc)).total_seconds()
            if seconds > 0: raise RetryCooldown(seconds)
        except ValueError:
            if str(retry_after).startswith("RETRY_COOLDOWN"): raise
    return enqueue_collection(config, job["dataset"], job["source_id"], prior_job_id=job_id,
                              attempt=int(job.get("attempt", 1)) + 1)


def runner_state(config: dict[str, Any]) -> dict[str, Any]:
    state = _read_json(resolve_data_root(config) / "jobs" / "runner.json", {"status": "offline"})
    try:
        heartbeat = __import__("datetime").datetime.fromisoformat(state["heartbeat_at"].replace("Z", "+00:00"))
        age = (__import__("datetime").datetime.now(__import__("datetime").timezone.utc) - heartbeat).total_seconds()
        state["heartbeat_age_seconds"] = max(0, int(age))
        if age > 90: state = {**state, "status": "offline", "stale_seconds": int(age)}
    except (KeyError, ValueError, TypeError): state = {**state, "status": "offline"}
    return state


def list_exports(config: dict[str, Any], *, limit: int | None = None, offset: int = 0) -> list[dict[str, Any]]:
    root = resolve_data_root(config) / "exports"
    result = []
    keep = offset + limit if limit is not None else None
    manifests = root.glob("*/manifest.*.json") if root.exists() else []
    if keep is not None:
        manifests = heapq.nlargest(keep, manifests, key=lambda path: path.stat().st_mtime_ns)
    for manifest in manifests:
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            row = {"dataset": manifest.parent.name, "path": str(manifest.parent / data.get("artifact", "")), **data}
            result.append(row)
        except (OSError, ValueError):
            continue
    if keep is None:
        return sorted(result, key=lambda item: item.get("created_at", ""), reverse=True)
    result.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return result[offset:offset + limit]


def operations_metrics(config: dict[str, Any]) -> dict[str, Any]:
    root = resolve_data_root(config)
    state = runner_state(config)
    requests_root = root / "jobs" / "requests"
    requests = []
    for path in requests_root.glob("*.json") if requests_root.exists() else []:
        try: requests.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError): continue
    active = [row for row in requests if row.get("status") in {"claimed", "running"}]
    errors: dict[str, int] = {}
    for job in recent_jobs(config, limit=100):
        codes = job.get("error_codes", []) or ([job.get("error_code")] if job.get("error_code") else [])
        for code in codes: errors[str(code)[:64]] = errors.get(str(code)[:64], 0) + 1
    storage_bytes = None
    if config["storage"]["mode"] in {"sqlite", "hybrid"}:
        try:
            store = _open(config)
            database = root / config["storage"].get("sqlite", "index.sqlite")
            database_bytes = database.stat().st_size if database.exists() else 0
            storage_bytes = database_bytes
            store.close()
        except (OSError, AttributeError, ValueError):
            storage_bytes = None
    try: free_bytes = shutil.disk_usage(root).free
    except OSError: free_bytes = None
    return {"runner_heartbeat_age_seconds": state.get("heartbeat_age_seconds"),
            "runner_status": state.get("status", "offline"),
            "current_job_id": state.get("current_job_id") or (active[0].get("job_id") if active else None),
            "current_request_id": state.get("current_request_id") or (active[0].get("request_id") if active else None),
            "queue_depth": sum(row.get("status") == "queued" for row in requests),
            "error_counts_recent": errors,
            "effective_config_fingerprint": state.get("effective_config_version"),
            "storage_bytes": storage_bytes,
            "storage_bytes_scope": "sqlite_index_file_only" if storage_bytes is not None else "not_measured",
            "free_disk_bytes": free_bytes,
            "source_schedule": {dataset["id"]: schedule_status(config, dataset["id"])
                                for dataset in config.get("datasets", [])}}


def _count_jobs(config: dict[str, Any], dataset: str | None) -> int:
    root = resolve_data_root(config) / "jobs"
    if dataset is None:
        try:
            with os.scandir(root) as entries:
                total = sum(1 for entry in entries if entry.is_file() and entry.name.endswith(".json")
                            and entry.name not in {"schedule.json", "runner.json"})
        except OSError:
            total = 0
        requests = root / "requests"
        for path in requests.glob("*.json") if requests.exists() else []:
            try:
                request = json.loads(path.read_text(encoding="utf-8"))
                if not request.get("job_id") or not (root / f"{request['job_id']}.json").exists(): total += 1
            except (OSError, ValueError): continue
        return total
    from content_intelligence.runner import _job_files
    total = sum(1 for _, job in _job_files(root) if job.get("dataset") == dataset)
    requests = root / "requests"
    for path in requests.glob("*.json") if requests.exists() else []:
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
            if request.get("job_id") and (root / f"{request['job_id']}.json").exists(): continue
            if request.get("dataset", request.get("dataset_id")) == dataset: total += 1
        except (OSError, ValueError): continue
    return total


def publish_exports(config: dict[str, Any], dataset: str, formats: list[str] | None = None, *, force: bool = False):
    return publish_dataset_exports(config, dataset, formats, force=force)


def providers(config: dict[str, Any]) -> dict[str, str]:
    configured = config.get("providers", {})
    return {name: "disabled" if settings.get("enabled") is False else "not_probed"
            for name, settings in {**{name: {} for name in ("native_rss", "http", "rsshub", "crawl4ai", "agent_reach", "yt_dlp")}, **configured}.items()}


def _open(config):
    root = resolve_data_root(config)
    return open_storage(config["storage"]["mode"], root,
                        root / config["storage"].get("sqlite", "index.sqlite"), read_only=True,
                        max_asset_bytes=config["storage"].get("max_asset_bytes", 25_000_000))


def _read_json(path: Path, fallback):
    try: return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError): return fallback
