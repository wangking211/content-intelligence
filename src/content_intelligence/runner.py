"""Single foreground scheduler using existing checkpoints and job JSON records."""
from __future__ import annotations

import hashlib
import json
import logging
import random
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from logging.handlers import RotatingFileHandler

from content_intelligence.collection import _atomic_write, collect_dataset
from content_intelligence.config import ConfigError, resolve_data_root
from content_intelligence.scheduling import effective_schedule, first_due, is_due, iso_utc, next_due
from content_intelligence.storage import StorageError, _SingleWriter


class _JSONLogFormatter(logging.Formatter):
    def format(self, record):
        try:
            payload = json.loads(record.getMessage())
        except (TypeError, ValueError):
            payload = {"event": record.getMessage()}
        return json.dumps({"timestamp": iso_utc(_now()), "level": record.levelname, **payload},
                          ensure_ascii=False, sort_keys=True)


def _runner_logger(jobs_dir: Path) -> logging.Logger:
    logger = logging.getLogger(f"content_intelligence.runner.{jobs_dir.resolve()}")
    if not logger.handlers:
        handler = RotatingFileHandler(jobs_dir / "runner.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
        handler.setFormatter(_JSONLogFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _read_json(path: Path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return fallback
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read runner state {path}: {exc}") from exc


def _write_json(path: Path, value: Any) -> None:
    _atomic_write(path, json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n")


def _fingerprint(dataset: dict[str, Any], source: dict[str, Any], spec: dict[str, Any]) -> str:
    dataset_config = {key: value for key, value in dataset.items() if key != "sources"}
    body = json.dumps({"dataset": dataset_config, "source": source, "schedule": spec}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _job_files(jobs_dir: Path):
    for path in jobs_dir.glob("*.json"):
        if path.name == "schedule.json":
            continue
        try:
            yield path, json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            continue


def _mark_orphaned_running(jobs_dir: Path, state: dict[str, Any], now: datetime) -> bool:
    changed = False
    for path, job in _job_files(jobs_dir):
        if job.get("status") != "running":
            continue
        job["status"] = "interrupted"
        job["finished_at"] = iso_utc(now)
        job["error_codes"] = list(job.get("error_codes", [])) + ["PROCESS_INTERRUPTED"]
        _write_json(path, job)
        changed = True
        source_key = f"{job.get('dataset')}/{job.get('source_id')}"
        record = state.setdefault("sources", {}).get(source_key)
        if record is not None:
            record["status"] = "interrupted"
            record["last_error"] = "PROCESS_INTERRUPTED"
            record["next_due"] = iso_utc(now)
            record.pop("running_job", None)
    return changed


def _prune_jobs(jobs_dir: Path, retention_days: int, now: datetime) -> None:
    cutoff = now.timestamp() - retention_days * 86_400
    for path in jobs_dir.glob("*.json"):
        if path.name == "schedule.json":
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("status") == "running":
                continue
            stamp = record.get("finished_at") or record.get("queued_at")
            modified = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() if stamp else path.stat().st_mtime
            if modified < cutoff:
                path.unlink(missing_ok=True)
        except (OSError, ValueError, json.JSONDecodeError, TypeError):
            continue


def _retry_seconds(record: dict[str, Any], settings: dict[str, Any], code: str | None,
                   retry_after: float | None, random_value: float) -> float:
    base = settings.get("retry_base_seconds", 30)
    cap = settings.get("retry_max_seconds", 3600)
    attempts = max(1, int(record.get("attempts_since_success", 1)))
    if code in {"AUTH_REQUIRED", "POLICY_DENIED", "UNSUPPORTED"}:
        return float(settings.get("cooldown_seconds", 3600))
    if code == "RATE_LIMITED" and retry_after is not None:
        return max(1.0, retry_after)
    delay = min(float(cap), float(base) * (2 ** min(attempts - 1, 16)))
    jitter = max(0.0, float(settings.get("jitter_fraction", 0.1)))
    return delay * (1 + (2 * random_value - 1) * jitter)


def _run_due_locked(config: dict[str, Any], now: datetime | None, collect_fn: Callable = collect_dataset,
                    random_value: float | None = None) -> list[dict[str, Any]]:
    jobs_dir = resolve_data_root(config) / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    state_path = jobs_dir / "schedule.json"
    wall_clock = now is None
    now = now or _now()
    state = _read_json(state_path, {"schema_version": "1.0", "sources": {}})
    _mark_orphaned_running(jobs_dir, state, now)
    state.setdefault("sources", {})
    settings = config.get("scheduler", {})
    logger = _runner_logger(jobs_dir)
    _prune_jobs(jobs_dir, settings.get("job_retention_days", 90), now)
    due = []
    for dataset in config["datasets"]:
        if dataset.get("enabled", True) is False:
            continue
        for source in dataset.get("sources", []):
            if source.get("enabled", True) is False:
                continue
            spec = effective_schedule(dataset, source)
            if not spec:
                continue
            key = f"{dataset['id']}/{source['id']}"
            fingerprint = _fingerprint(dataset, source, spec)
            record = state["sources"].get(key, {})
            if record.get("config_fingerprint") != fingerprint:
                invalidate_checkpoint = record.get("config_fingerprint") is not None
                record = {"config_fingerprint": fingerprint, "next_due": iso_utc(first_due(spec, now)),
                          "attempts_since_success": 0}
                if invalidate_checkpoint:
                    record["invalidate_checkpoint"] = True
                state["sources"][key] = record
            if is_due(record.get("next_due"), now):
                due.append((key, dataset, source, spec, record))
    _write_json(state_path, state)

    results = []
    for key, dataset, source, spec, record in due:
        attempt_now = _now() if wall_clock else now
        run_id = str(uuid.uuid4())
        attempt_at = iso_utc(attempt_now)
        record.update({"status": "running", "last_attempt": attempt_at,
                       "attempts_since_success": int(record.get("attempts_since_success", 0)) + 1,
                       "running_job": run_id})
        _write_json(state_path, state)
        job = {"job_id": run_id, "dataset": dataset["id"], "source_id": source["id"],
               "status": "running", "queued_at": attempt_at, "started_at": attempt_at,
               "config_fingerprint": record["config_fingerprint"], "attempt": record["attempts_since_success"],
               "discovered": 0, "inserted": 0, "updated": 0, "unchanged": 0,
               "skipped": 0, "failed": 0, "error_codes": []}
        job_path = jobs_dir / f"{run_id}.json"
        _write_json(job_path, job)
        logger.info(json.dumps({"event": "job_started", "job_id": run_id,
                                "dataset": dataset["id"], "source_id": source["id"],
                                "attempt": record["attempts_since_success"]}, sort_keys=True))

        def persist_progress(progress):
            job.update(progress)
            job.update({"source_id": source["id"], "config_fingerprint": record["config_fingerprint"]})
            _write_json(job_path, job)

        changed = bool(record.pop("invalidate_checkpoint", False))
        try:
            scoped = {**config, "datasets": [{**dataset, "sources": [source]}]}
            result, code = collect_fn(scoped, dataset["id"], job_id=run_id,
                                      selected_source_ids={source["id"]},
                                      clear_checkpoints={f"{dataset['id']}--{source['id']}"} if changed else set(),
                                      on_update=persist_progress)
            job.update(result)
            job["source_id"] = source["id"]
            job["config_fingerprint"] = record["config_fingerprint"]
            failed = code != 0 or bool(job.get("failed"))
            finished_now = _now() if wall_clock else attempt_now
            skipped_only = bool(job.get("skipped")) and not any(job.get(field, 0) for field in ("discovered", "inserted", "updated", "unchanged", "failed"))
            job["status"] = ("partial" if failed and (job.get("inserted", 0) or job.get("updated", 0))
                             else "failed" if failed else "skipped" if skipped_only else "succeeded")
            record["status"] = job["status"]
            record.pop("running_job", None)
            record["last_error"] = (job.get("error_codes") or [None])[0] if failed else None
            record["last_result"] = {key: job.get(key, 0) for key in ("discovered", "inserted", "updated", "unchanged", "skipped", "failed")}
            if failed:
                record["attempts_since_success"] = int(record.get("attempts_since_success", 1))
                delay = _retry_seconds(record, settings, record["last_error"], job.get("retry_after_seconds"), random_value if random_value is not None else random.random())
                if record["attempts_since_success"] >= settings.get("max_attempts", 5):
                    delay = max(delay, float(settings.get("cooldown_seconds", 3600)))
                    record["attempts_since_success"] = 0
                record["retry_after"] = iso_utc(finished_now + timedelta(seconds=delay))
                record["next_due"] = iso_utc(finished_now + timedelta(seconds=delay))
            elif skipped_only:
                record["next_due"] = iso_utc(next_due(spec, now))
            else:
                record["last_success"] = iso_utc(finished_now)
                record["attempts_since_success"] = 0
                record.pop("retry_after", None)
                record.pop("last_error", None)
                record["next_due"] = iso_utc(next_due(spec, finished_now))
            job["finished_at"] = iso_utc(finished_now)
        except Exception as exc:
            # Persist a bounded category only; exception text can contain URLs or secrets.
            finished_now = _now() if wall_clock else attempt_now
            code = getattr(exc, "code", "RUN_FAILED")
            job.update({"status": "failed", "finished_at": iso_utc(finished_now), "error_codes": [str(code)[:64]]})
            record.update({"status": "failed", "last_error": str(code)[:64]})
            record.pop("running_job", None)
            delay = _retry_seconds(record, settings, str(code), None,
                                   random_value if random_value is not None else random.random())
            record["retry_after"] = iso_utc(finished_now + timedelta(seconds=delay))
            record["next_due"] = record["retry_after"]
        _write_json(job_path, job)
        _write_json(state_path, state)
        logger.info(json.dumps({"event": "job_finished", "job_id": run_id,
                                "dataset": dataset["id"], "source_id": source["id"],
                                "status": job["status"], "error_codes": job.get("error_codes", [])}, sort_keys=True))
        results.append(job)
    return results


def run_once(config: dict[str, Any], now: datetime | None = None, collect_fn: Callable = collect_dataset,
             random_value: float | None = None) -> list[dict[str, Any]]:
    jobs_dir = resolve_data_root(config) / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    lock = _SingleWriter(jobs_dir / ".scheduler.lock")
    try:
        return _run_due_locked(config, now or _now(), collect_fn, random_value)
    finally:
        lock.close()


def run_forever(config: dict[str, Any], stop: threading.Event) -> int:
    jobs_dir = resolve_data_root(config) / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    lock = _SingleWriter(jobs_dir / ".scheduler.lock")
    try:
        while not stop.is_set():
            now = _now()
            results = _run_due_locked(config, None, random_value=None)
            if results:
                continue
            poll = max(1, int(config.get("scheduler", {}).get("poll_seconds", 30)))
            stop.wait(poll)
        return 0
    finally:
        lock.close()


def list_jobs(config: dict[str, Any], dataset_id: str | None = None) -> list[dict[str, Any]]:
    jobs_dir = resolve_data_root(config) / "jobs"
    jobs = [job for _, job in _job_files(jobs_dir)]
    if dataset_id:
        jobs = [job for job in jobs if job.get("dataset") == dataset_id]
    return sorted(jobs, key=lambda job: job.get("queued_at", ""), reverse=True)


def schedule_status(config: dict[str, Any], dataset_id: str) -> dict[str, Any]:
    state = _read_json(resolve_data_root(config) / "jobs" / "schedule.json", {"sources": {}})
    return {key.rsplit("/", 1)[1]: value for key, value in state.get("sources", {}).items()
            if key.startswith(dataset_id + "/")}
