"""Single foreground scheduler using existing checkpoints and job JSON records."""
from __future__ import annotations

import hashlib
import heapq
import json
import logging
import random
import os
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

_HEARTBEAT_MUTEX = threading.Lock()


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
        if path.name in {"schedule.json", "runner.json"}:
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
        if path.name in {"schedule.json", "runner.json"}:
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
    requests_dir = jobs_dir / "requests"
    terminal = {"succeeded", "partial", "failed", "cancelled", "interrupted"}
    for path in requests_dir.glob("*.json") if requests_dir.exists() else []:
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
            if request.get("status") not in terminal:
                continue
            stamp = request.get("finished_at") or request.get("queued_at")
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
                    random_value: float | None = None, stop: threading.Event | None = None) -> list[dict[str, Any]]:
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
        if stop is not None and stop.is_set():
            break
        attempt_now = _now() if wall_clock else now
        run_id = str(uuid.uuid4())
        attempt_at = iso_utc(attempt_now)
        record.update({"status": "running", "last_attempt": attempt_at,
                       "attempts_since_success": int(record.get("attempts_since_success", 0)) + 1,
                       "running_job": run_id})
        _write_json(state_path, state)
        job = {"job_id": run_id, "dataset": dataset["id"], "dataset_id": dataset["id"], "source_id": source["id"],
               "status": "running", "queued_at": attempt_at, "started_at": attempt_at,
               "config_fingerprint": record["config_fingerprint"], "attempt": record["attempts_since_success"],
               "discovered": 0, "inserted": 0, "updated": 0, "unchanged": 0,
               "skipped": 0, "failed": 0, "error_codes": []}
        job_path = jobs_dir / f"{run_id}.json"
        _write_json(job_path, job)
        _update_runner_activity(jobs_dir, run_id, None)
        logger.info(json.dumps({"event": "job_started", "job_id": run_id,
                                "dataset": dataset["id"], "source_id": source["id"],
                                "attempt": record["attempts_since_success"]}, sort_keys=True))

        def persist_progress(progress):
            job.update(progress)
            job.update({"source_id": source["id"], "config_fingerprint": record["config_fingerprint"]})
            _write_json(job_path, job)

        changed = bool(record.pop("invalidate_checkpoint", False))
        failure_phase = "collect"
        try:
            scoped = {**config, "datasets": [{**dataset, "sources": [source]}]}
            result, code = collect_fn(scoped, dataset["id"], job_id=run_id,
                                      selected_source_ids={source["id"]},
                                      clear_checkpoints={f"{dataset['id']}--{source['id']}"} if changed else set(),
                                      on_update=persist_progress)
            failure_phase = "finalize"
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
            error_type = type(exc).__name__[:64]
            job.update({"status": "failed", "finished_at": iso_utc(finished_now),
                        "error_codes": [str(code)[:64]], "error_type": error_type,
                        "error_phase": failure_phase})
            record.update({"status": "failed", "last_error": str(code)[:64], "last_error_type": error_type})
            record.pop("running_job", None)
            delay = _retry_seconds(record, settings, str(code), None,
                                   random_value if random_value is not None else random.random())
            record["retry_after"] = iso_utc(finished_now + timedelta(seconds=delay))
            record["next_due"] = record["retry_after"]
        _write_json(job_path, job)
        _write_json(state_path, state)
        _update_runner_activity(jobs_dir, None, None)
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
    heartbeat = jobs_dir / "runner.json"
    heartbeat_stop = threading.Event()
    runner_id = f"{__import__('os').getpid()}-{uuid.uuid4().hex}"
    started_at = iso_utc(_now())
    effective_config_version = _configuration_digest(config.get("_config_path"))
    config_load_error = None
    loop_state = {"last_loop_at": started_at, "shutdown_state": "running"}
    def write_heartbeat():
        with _HEARTBEAT_MUTEX:
            previous = _read_json(heartbeat, {})
            _write_json(heartbeat, {"status": "online", "pid": __import__("os").getpid(),
                                    "runner_id": runner_id, "started_at": started_at,
                                    "last_loop_at": loop_state["last_loop_at"],
                                    "shutdown_state": loop_state["shutdown_state"],
                                    "heartbeat_at": iso_utc(_now()),
                                    "effective_config_version": effective_config_version,
                                    "config_load_error": config_load_error,
                                    "current_job_id": previous.get("current_job_id"),
                                    "current_request_id": previous.get("current_request_id")})
    def heartbeat_loop():
        while not heartbeat_stop.is_set():
            write_heartbeat()
            heartbeat_stop.wait(10)
    heartbeat_thread = threading.Thread(target=heartbeat_loop, name="ci-runner-heartbeat", daemon=True)
    heartbeat_thread.start()
    try:
        _recover_running_requests(jobs_dir)
        while not stop.is_set():
            loop_state["last_loop_at"] = iso_utc(_now())
            write_heartbeat()
            config_path = config.get("_config_path")
            if config_path:
                try:
                    from content_intelligence.config import load_config
                    config = load_config(config_path)
                    effective_config_version = _configuration_digest(config_path)
                    config_load_error = None
                except ConfigError:
                    # Keep the last validated in-memory configuration active.
                    config_load_error = "INVALID_CONFIG"
                write_heartbeat()
            results = _run_due_locked(config, None, random_value=None, stop=stop)
            if not stop.is_set():
                results.extend(_run_queued_requests(config, stop=stop))
            if results:
                continue
            poll = max(1, int(config.get("scheduler", {}).get("poll_seconds", 30)))
            stop.wait(poll)
        return 0
    finally:
        loop_state["shutdown_state"] = "stopping"
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=2)
        _write_json(jobs_dir / "runner.json", {"status": "offline", "pid": None,
                    "runner_id": runner_id, "started_at": started_at,
                    "last_loop_at": loop_state["last_loop_at"], "shutdown_state": "stopped",
                    "heartbeat_at": iso_utc(_now()), "effective_config_version": effective_config_version,
                    "config_load_error": config_load_error})
        lock.close()


def _configuration_digest(path: str | None) -> str | None:
    if not path: return None
    try: return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError: return None


def _update_runner_activity(jobs_dir: Path, job_id: str | None, request_id: str | None) -> None:
    path = jobs_dir / "runner.json"
    with _HEARTBEAT_MUTEX:
        state = _read_json(path, {})
        if state.get("status") != "online":
            return
        state.update({"current_job_id": job_id, "current_request_id": request_id})
        _write_json(path, state)


def _recover_running_requests(jobs_dir: Path) -> None:
    requests = jobs_dir / "requests"
    for path in requests.glob("*.json") if requests.exists() else []:
        try: request = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError): continue
        if request.get("status") in {"claimed", "running"}:
            finished = iso_utc(_now())
            request.update({"status": "interrupted", "error_code": "PROCESS_INTERRUPTED", "finished_at": finished})
            _write_request(path, request)
            job_id = request.get("job_id")
            if job_id:
                job_path = jobs_dir / f"{job_id}.json"
                job = _read_json(job_path, {"job_id": job_id, "dataset": request.get("dataset"),
                                           "source_id": request.get("source_id"),
                                           "operation": request.get("operation", "collect")})
                if job.get("status") in {None, "claimed", "running"}:
                    job.update({"status": "interrupted", "finished_at": finished,
                                "error_codes": ["PROCESS_INTERRUPTED"], "request_id": request.get("request_id")})
                    _write_json(job_path, job)


def _request_lock(path: Path) -> _SingleWriter:
    deadline = time.monotonic() + 5
    while True:
        try:
            return _SingleWriter(path.with_name(path.name + ".lock"))
        except StorageError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def _write_request(path: Path, updates: dict[str, Any]) -> dict[str, Any]:
    lock = _request_lock(path)
    try:
        current = _read_json(path, {})
        current.update(updates)
        _write_json(path, current)
        return current
    finally:
        lock.close()


def _claim_request(path: Path, runner_id: str) -> dict[str, Any] | None:
    try:
        lock = _request_lock(path)
    except StorageError:
        return None
    try:
        request = _read_json(path, {})
        if request.get("status") != "queued":
            return None
        now = iso_utc(_now())
        request.update({"schema_version": request.get("schema_version", "1.0"),
                        "status": "claimed", "claimed_at": now, "runner_id": runner_id,
                        "job_id": str(uuid.uuid4()), "attempt": int(request.get("attempt", 1))})
        _write_json(path, request)
        return request
    finally:
        lock.close()


def _run_queued_requests(config: dict[str, Any], stop: threading.Event | None = None) -> list[dict[str, Any]]:
    """Consume Web requests within the unique foreground runner's scheduler lock."""
    root = resolve_data_root(config)
    queue = root / "jobs" / "requests"
    if not queue.exists(): return []
    results = []
    for request_path in sorted(queue.glob("*.json")):
        if stop is not None and stop.is_set(): break
        try:
            runner = _read_json(root / "jobs" / "runner.json", {})
            runner_id = runner.get("runner_id") or f"pid-{__import__('os').getpid()}"
            request = _claim_request(request_path, runner_id)
        except (OSError, ValueError, StorageError): continue
        if request is None: continue
        if not _runner_online(root):
            _write_request(request_path, {"status": "interrupted", "error_code": "RUNNER_HEARTBEAT_LOST",
                                           "finished_at": iso_utc(_now())})
            continue
        dataset = next((d for d in config["datasets"] if d["id"] == request.get("dataset")), None)
        source_id = request.get("source_id")
        is_export = request.get("operation") == "export"
        if dataset is None:
            _write_request(request_path, {"status": "failed", "error_code": "UNKNOWN_DATASET", "finished_at": iso_utc(_now())}); continue
        if not is_export and dataset.get("enabled", True) is False:
            _write_request(request_path, {"status": "failed", "error_code": "DATASET_DISABLED", "finished_at": iso_utc(_now())}); continue
        sources = [] if is_export else [s for s in dataset.get("sources", []) if not source_id or s["id"] == source_id]
        if not is_export and not sources:
            _write_request(request_path, {"status": "failed", "error_code": "UNKNOWN_SOURCE", "finished_at": iso_utc(_now())}); continue
        if not is_export and any(source.get("enabled", True) is False for source in sources):
            _write_request(request_path, {"status": "failed", "error_code": "SOURCE_DISABLED", "finished_at": iso_utc(_now())}); continue
        request = _write_request(request_path, {"status": "running", "started_at": iso_utc(_now())})
        job_id = request["job_id"]
        job_path = root / "jobs" / f"{job_id}.json"
        _update_runner_activity(root / "jobs", job_id, request["request_id"])
        if request.get("operation") == "export":
            job = {"job_id": job_id, "dataset": dataset["id"], "dataset_id": dataset["id"], "status": "running",
                   "queued_at": request.get("queued_at"), "started_at": request["started_at"], "operation": "export",
                   "request_id": request["request_id"]}
            _write_json(job_path, job)
            try:
                from content_intelligence.exports import publish_dataset_exports
                generations = publish_dataset_exports(config, dataset["id"], request.get("formats"))
                job.update({"status": "succeeded", "generations": generations})
                request.update({"status": "succeeded", "generations": generations})
            except Exception as exc:
                code = str(getattr(exc, "code", "EXPORT_FAILED"))[:64]
                job.update({"status": "failed", "error_codes": [code]})
                request.update({"status": "failed", "error_code": code})
            finished = iso_utc(_now()); job["finished_at"] = finished; request["finished_at"] = finished
            _write_json(job_path, job); _write_request(request_path, request); results.append(job)
            _update_runner_activity(root / "jobs", None, None)
            continue
        job = {"job_id": job_id, "dataset": dataset["id"], "dataset_id": dataset["id"], "source_id": source_id,
               "status": "running", "queued_at": request.get("queued_at"), "started_at": request["started_at"],
               "request_id": request["request_id"], "attempt": request.get("attempt", 1), "error_codes": []}
        _write_json(job_path, job)
        try:
            scoped = {**config, "datasets": [{**dataset, "sources": sources}]}
            result, code = collect_dataset(scoped, dataset["id"], job_id=job_id,
                                           selected_source_ids={s["id"] for s in sources}, on_update=lambda update: _write_json(job_path, {**job, **update}))
            job.update(result)
            job["status"] = ("partial" if code and (job.get("inserted") or job.get("updated")) else "failed" if code else "succeeded")
            request["status"] = job["status"]
        except Exception as exc:
            error_code = str(getattr(exc, "code", "RUN_FAILED"))[:64]
            # Keep operational diagnostics useful without persisting exception
            # messages, which may contain URLs, response data, or credentials.
            error_type = type(exc).__name__[:64]
            job.update({"status": "failed", "error_codes": [error_code], "error_type": error_type})
            request.update({"status": "failed", "error_code": error_code, "error_type": error_type})
        finished = iso_utc(_now()); job["finished_at"] = finished; request["finished_at"] = finished
        _write_json(job_path, job); _write_request(request_path, request); results.append(job)
        _update_runner_activity(root / "jobs", None, None)
    return results


def _runner_online(root: Path) -> bool:
    try:
        data = json.loads((root / "jobs" / "runner.json").read_text(encoding="utf-8"))
        heartbeat = datetime.fromisoformat(data["heartbeat_at"].replace("Z", "+00:00"))
        return data.get("status") == "online" and (_now() - heartbeat).total_seconds() < 90
    except (OSError, ValueError, KeyError): return False


def list_jobs(config: dict[str, Any], dataset_id: str | None = None, *,
              limit: int | None = None, offset: int = 0) -> list[dict[str, Any]]:
    if limit is not None and (isinstance(limit, bool) or limit < 1 or limit > 1000 or offset < 0):
        raise ValueError("job pagination requires limit 1..1000 and non-negative offset")
    jobs_dir = resolve_data_root(config) / "jobs"
    requests_dir = jobs_dir / "requests"
    jobs = []
    total = 0
    keep = offset + limit if limit is not None else None
    def add(job: dict[str, Any], key: str) -> None:
        nonlocal total
        if dataset_id and job.get("dataset", job.get("dataset_id")) != dataset_id:
            return
        total += 1
        if keep is None:
            jobs.append(job)
            return
        entry = (str(job.get("queued_at", "")), key, job)
        if len(jobs) < keep:
            heapq.heappush(jobs, entry)
        elif entry > jobs[0]:
            heapq.heapreplace(jobs, entry)
    for path, job in _job_files(jobs_dir):
        add(job, path.name)
    for path in requests_dir.glob("*.json") if requests_dir.exists() else []:
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
            linked_job = request.get("job_id")
            if linked_job and (jobs_dir / f"{linked_job}.json").exists():
                continue
            if request.get("status") in {"queued", "claimed", "running", "succeeded", "partial", "failed", "cancelled", "interrupted"}:
                add({"job_id": linked_job or request.get("request_id"), "request_id": request.get("request_id"),
                             "dataset": request.get("dataset", request.get("dataset_id")),
                             "source_id": request.get("source_id"), "operation": request.get("operation", "collect"),
                             "status": request.get("status"), "queued_at": request.get("queued_at"),
                             "started_at": request.get("started_at"), "finished_at": request.get("finished_at"),
                             "delivery": request.get("delivery"), "runner_status": request.get("runner_status"),
                             "error_code": request.get("error_code")}, path.name)
        except (OSError, ValueError): continue
    if keep is None:
        return sorted(jobs, key=lambda job: job.get("queued_at", ""), reverse=True)
    jobs.sort(reverse=True)
    return [entry[2] for entry in jobs[offset:offset + limit]]


def recent_jobs(config: dict[str, Any], limit: int = 10) -> list[dict[str, Any]]:
    if not 1 <= limit <= 1000:
        raise ValueError("recent job limit must be between 1 and 1000")
    jobs_dir = resolve_data_root(config) / "jobs"
    candidates = []
    for directory, is_request in ((jobs_dir, False), (jobs_dir / "requests", True)):
        if not directory.exists(): continue
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not entry.is_file() or not entry.name.endswith(".json"): continue
                    if not is_request and entry.name in {"schedule.json", "runner.json"}: continue
                    try: candidates.append((entry.stat().st_mtime_ns, entry.path, is_request))
                    except OSError: continue
        except OSError:
            continue
    rows = []
    for _, filename, is_request in heapq.nlargest(limit * 3, candidates):
        path = Path(filename)
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if is_request:
                linked_job = record.get("job_id")
                if linked_job and (jobs_dir / f"{linked_job}.json").exists(): continue
                record = {"job_id": linked_job or record.get("request_id"), "request_id": record.get("request_id"),
                          "dataset": record.get("dataset", record.get("dataset_id")),
                          "source_id": record.get("source_id"), "operation": record.get("operation", "collect"),
                          "status": record.get("status"), "queued_at": record.get("queued_at"),
                          "started_at": record.get("started_at"), "finished_at": record.get("finished_at"),
                          "error_code": record.get("error_code"), "delivery": record.get("delivery")}
            rows.append(record)
        except (OSError, ValueError):
            continue
        if len(rows) >= limit: break
    return sorted(rows, key=lambda job: job.get("queued_at", ""), reverse=True)[:limit]


def cancel_queued(config: dict[str, Any], job_id: str) -> bool:
    if not job_id or len(job_id) > 80 or any(not (ch.isalnum() or ch in "-_.") for ch in job_id):
        return False
    path = resolve_data_root(config) / "jobs" / "requests" / f"{job_id}.json"
    try:
        lock = _request_lock(path)
        try:
            record = _read_json(path, {})
            if record.get("status") != "queued": return False
            record.update({"status": "cancelled", "finished_at": iso_utc(_now())})
            _write_json(path, record)
            return True
        finally:
            lock.close()
    except (OSError, ValueError, StorageError): return False


def schedule_status(config: dict[str, Any], dataset_id: str) -> dict[str, Any]:
    state = _read_json(resolve_data_root(config) / "jobs" / "schedule.json", {"sources": {}})
    return {key.rsplit("/", 1)[1]: value for key, value in state.get("sources", {}).items()
            if key.startswith(dataset_id + "/")}
