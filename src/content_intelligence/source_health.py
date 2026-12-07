"""Read-only health summaries derived from retained collection job evidence."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

MAX_JOB_SCAN = 5000


def source_health(jobs_dir: Path, *, window_hours: int = 168, limit: int = 100,
                  offset: int = 0, dataset_id: str | None = None,
                  now: datetime | None = None) -> dict[str, Any]:
    if isinstance(window_hours, bool) or not 1 <= window_hours <= 168 * 4:
        raise ValueError("window_hours must be between 1 and 672")
    if isinstance(limit, bool) or not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500")
    if isinstance(offset, bool) or offset < 0:
        raise ValueError("offset must be non-negative")
    now = now or datetime.now(timezone.utc)
    requested_dataset_id = dataset_id
    cutoff = now - timedelta(hours=window_hours)
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    # Job JSON is the existing durable evidence store; this summary adds no parallel table.
    candidates = []
    for path in jobs_dir.glob("*.json"):
        if path.name in {"runner.json", "schedule.json"}:
            continue
        try:
            candidates.append((path.stat().st_mtime, path))
        except OSError:
            continue
    retained_jobs = len(candidates)
    paths = sorted(candidates, key=lambda row: row[0], reverse=True)[:MAX_JOB_SCAN]
    for _mtime, path in paths:
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
            finished = datetime.fromisoformat(str(job.get("finished_at", "")).replace("Z", "+00:00"))
            if finished.tzinfo is None:
                finished = finished.replace(tzinfo=timezone.utc)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
        if finished < cutoff or finished > now + timedelta(minutes=5):
            continue
        if dataset_id and job.get("dataset") != dataset_id:
            continue
        for result in job.get("source_results", []):
            source_id = result.get("source_id")
            if not isinstance(source_id, str):
                continue
            grouped.setdefault((str(job.get("dataset", "")), source_id), []).append({**result, "_job": job, "_finished": finished})
    rows = []
    for (dataset_id, source_id), results in grouped.items():
        skipped = sum(result.get("status") == "SKIPPED_DISABLED" for result in results)
        attempts = len(results) - skipped
        success = sum(result.get("status") == "ok" for result in results)
        partial = sum(result.get("status") == "partial" for result in results)
        failed = sum(result.get("status") == "failed" for result in results)
        blocked = sum(result.get("status") == "blocked" for result in results)
        rate_limited = sum(result.get("http_status") == 429 or result.get("error_code") == "RATE_LIMITED" for result in results)
        retry_delays = [result["retry_after_seconds"] for result in results
                        if isinstance(result.get("retry_after_seconds"), (int, float))]
        network_requests = [result["network_requests"] for result in results
                            if isinstance(result.get("network_requests"), int) and not isinstance(result.get("network_requests"), bool)]
        latencies = [result["latency_ms"] for result in results if isinstance(result.get("latency_ms"), (int, float))]
        discovered_values = [result["discovered"] for result in results if isinstance(result.get("discovered"), int)]
        inserted_values = [result["inserted"] for result in results if isinstance(result.get("inserted"), int)]
        updated_values = [result["updated"] for result in results if isinstance(result.get("updated"), int)]
        unchanged_values = [result["unchanged"] for result in results if isinstance(result.get("unchanged"), int)]
        missing_values = [result["missing_published_at"] for result in results if isinstance(result.get("missing_published_at"), int)]
        duplicate_rate_numerator = sum(result["unchanged"] for result in results
                                       if isinstance(result.get("unchanged"), int) and not isinstance(result.get("unchanged"), bool))
        duplicate_rate_denominator = sum(result["discovered"] for result in results
                                         if isinstance(result.get("discovered"), int) and not isinstance(result.get("discovered"), bool))
        latest = max(results, key=lambda item: item["_finished"])
        last_success = max((result["_finished"] for result in results if result.get("status") == "ok"), default=None)
        rows.append({"dataset_id": dataset_id, "source_id": source_id, "window_hours": window_hours,
                     "attempts": attempts, "success": success, "partial": partial, "failed": failed,
                     "blocked": blocked, "skipped": skipped, "rate_limited": rate_limited,
                     "network_requests": sum(network_requests) if network_requests else None,
                     "retry_after_seconds": max(retry_delays) if retry_delays else None,
                     "latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
                     "discovered": sum(discovered_values) if discovered_values else None,
                     "inserted": sum(inserted_values) if inserted_values else None,
                     "updated": sum(updated_values) if updated_values else None,
                     "unchanged": sum(unchanged_values) if unchanged_values else None,
                     "backlog": latest.get("backlog"),
                     "missing_published_at": sum(missing_values) if missing_values else None,
                     "duplicate_ratio": round(duplicate_rate_numerator / duplicate_rate_denominator, 4) if duplicate_rate_denominator else None,
                     "last_success": last_success.isoformat().replace("+00:00", "Z") if last_success else None,
                     "source_state": latest.get("source_state") or latest.get("status"),
                     "rights_state": latest.get("rights_state")})
    rows.sort(key=lambda row: (row["dataset_id"], row["source_id"]))
    return {"items": rows[offset:offset + limit], "total": len(rows), "limit": limit,
            "offset": offset, "window_hours": window_hours,
            "coverage": {"job_files_available": retained_jobs, "job_files_scanned": len(paths),
                         "scan_limit": MAX_JOB_SCAN, "truncated": retained_jobs > MAX_JOB_SCAN,
                         "window_started_at": cutoff.isoformat().replace("+00:00", "Z"),
                         "window_ended_at": now.isoformat().replace("+00:00", "Z"),
                         "dataset_id": requested_dataset_id},
            "generated_at": now.isoformat().replace("+00:00", "Z")}
