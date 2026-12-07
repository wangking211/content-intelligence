"""Operational release-gate regressions exercised across the CI OS matrix."""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from content_intelligence.backup import create_backup
from content_intelligence.collection import collect_dataset
from content_intelligence.exports import publish_dataset_exports
from content_intelligence.runner import _run_queued_requests, run_once
from content_intelligence.services import enqueue_collection
from content_intelligence.storage import FileStorage, StorageError, _SingleWriter
from content_intelligence.config import load_config


def _config(tmp_path: Path) -> dict:
    return {"_config_dir": str(tmp_path),
            "storage": {"mode": "file", "root": str(tmp_path / "data")},
            "policy": {}, "scheduler": {"poll_seconds": 1}, "providers": {},
            "datasets": [{"id": "news", "interval_seconds": 60,
                          "sources": [{"id": "feed", "type": "rss", "provider": "native_rss",
                                       "url": "https://example.org/feed.xml"}]}]}


def test_scheduled_writer_serializes_manual_collection_and_backup(tmp_path, monkeypatch):
    import content_intelligence.runner as runner

    config = _config(tmp_path)
    root = tmp_path / "data"
    root.mkdir()
    store = FileStorage(root)
    store.checkpoint("news--feed", '{"etag":"before"}')
    store.close()

    entered = threading.Event()
    release = threading.Event()
    active = 0
    peak_active = 0
    scheduled_results = []

    def scheduled_collect(_config, dataset_id, *, job_id, on_update, **_kwargs):
        nonlocal active, peak_active
        writer = FileStorage(root)
        active += 1
        peak_active = max(peak_active, active)
        entered.set()
        try:
            assert release.wait(10), "test did not release scheduled collection"
            writer.checkpoint("news--feed", '{"etag":"after"}')
            result = {"job_id": job_id, "dataset": dataset_id, "discovered": 1,
                      "inserted": 1, "updated": 0, "unchanged": 0,
                      "skipped": 0, "failed": 0, "error_codes": []}
            on_update(result)
            return result, 0
        finally:
            active -= 1
            writer.close()

    thread = threading.Thread(target=lambda: scheduled_results.extend(
        run_once(config, datetime.now(timezone.utc), scheduled_collect)), daemon=True)
    thread.start()
    try:
        assert entered.wait(10), "scheduled collection did not acquire the writer lock"
        request = enqueue_collection(config, "news", "feed", "web-during-scheduled")

        # The Web path only spools work. A direct CLI/manual collection cannot
        # open a second writer for the same data root while collection is active.
        with pytest.raises(StorageError, match="another writer holds lock"):
            collect_dataset(config, "news")
        queued = json.loads((root / "jobs" / "requests" / f"{request['request_id']}.json").read_text())
        assert queued["status"] == "queued"

        # Read-only export is safe during a File-mode collection; backup fails
        # closed because the foreground scheduler owns its exclusive lock.
        assert publish_dataset_exports(config, "news", ["jsonl"])["jsonl"]
        with pytest.raises(StorageError, match="another writer holds lock"):
            create_backup(config, tmp_path / "busy-backup.zip")
        assert not (tmp_path / "busy-backup.zip").exists()
    finally:
        release.set()
        thread.join(timeout=15)
    assert not thread.is_alive()
    assert len(scheduled_results) == 1
    assert peak_active == 1 and active == 0

    state = json.loads((root / "jobs" / "schedule.json").read_text())
    assert state["sources"]["news/feed"]["status"] == "succeeded"
    reader = FileStorage(root, read_only=True)
    assert reader.get_checkpoint("news--feed") == '{"etag":"after"}'
    reader.close()

    jobs = root / "jobs"
    (jobs / "runner.json").write_text(json.dumps({"status": "online",
        "heartbeat_at": runner.iso_utc(runner._now()), "runner_id": "release-gate-test"}))

    def queued_collect(_config, dataset_id, *, job_id, **_kwargs):
        nonlocal active, peak_active
        active += 1
        peak_active = max(peak_active, active)
        try:
            assert active == 1
            return {"job_id": job_id, "dataset": dataset_id, "discovered": 1,
                    "inserted": 1, "updated": 0, "unchanged": 0,
                    "skipped": 0, "failed": 0, "error_codes": []}, 0
        finally:
            active -= 1

    monkeypatch.setattr(runner, "collect_dataset", queued_collect)
    result = _run_queued_requests(config)
    assert len(result) == 1 and result[0]["status"] == "succeeded"
    completed = json.loads((jobs / "requests" / f"{request['request_id']}.json").read_text())
    assert completed["status"] == "succeeded"
    assert peak_active == 1 and active == 0

    # The failed backup left neither a partial archive nor a leaked lock.
    backup = create_backup(config, tmp_path / "recovered-backup.zip")
    assert Path(backup["archive"]).is_file()


def test_queued_collection_records_redacted_exception_category(tmp_path, monkeypatch):
    import content_intelligence.runner as runner

    config = _config(tmp_path)
    jobs_dir = tmp_path / "data" / "jobs"
    jobs_dir.mkdir(parents=True)
    request = enqueue_collection(config, "news", "feed", "redacted-diagnostic")
    (jobs_dir / "runner.json").write_text(json.dumps({
        "status": "online", "runner_id": "diagnostic-test",
        "heartbeat_at": runner.iso_utc(datetime.now(timezone.utc))
    }), encoding="utf-8")

    def fail_collection(*_args, **_kwargs):
        raise OSError("private response URL?token=must-not-be-persisted")

    monkeypatch.setattr(runner, "collect_dataset", fail_collection)
    jobs = runner._run_queued_requests(config)

    request_path = jobs_dir / "requests" / f"{request['request_id']}.json"
    request_state = json.loads(request_path.read_text(encoding="utf-8"))
    job_state = json.loads((jobs_dir / f"{request_state['job_id']}.json").read_text(encoding="utf-8"))
    serialized = json.dumps({"jobs": jobs, "request": request_state, "job": job_state})
    assert request_state["status"] == job_state["status"] == "failed"
    assert request_state["error_code"] == job_state["error_codes"][0] == "RUN_FAILED"
    assert request_state["error_type"] == job_state["error_type"] == "OSError"
    assert "must-not-be-persisted" not in serialized


def test_kill_runner_during_feed_read_preserves_checkpoint_and_retry_is_idempotent(tmp_path):
    entered = threading.Event()
    entered_replay = threading.Event()
    release_first = threading.Event()
    release_replay = threading.Event()
    request_count = 0
    feed = b'''<?xml version="1.0"?><rss version="2.0"><channel><item>
      <title>Fixture entry</title><guid>urn:ci007a:fixture:1</guid>
      <link>https://example.org/fixture/1</link>
    </item></channel></rss>'''

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            nonlocal request_count
            request_count += 1
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml")
            self.send_header("ETag", '"retry"' if request_count == 2 else '"replayed"')
            self.send_header("Content-Length", str(len(feed)))
            self.end_headers()
            if request_count == 1:
                entered.set()
                release_first.wait(20)
            elif request_count == 3:
                entered_replay.set()
                release_replay.wait(20)
            try:
                self.wfile.write(feed)
            except OSError:
                pass  # the first runner was deliberately killed mid-response

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    root = tmp_path / "data"
    root.mkdir()
    store = FileStorage(root)
    store.checkpoint("news--feed", json.dumps({"etag": '"before"'}))
    store.close()
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({
        "schema_version": "1.0",
        "storage": {"mode": "file", "root": str(root)},
        "providers": {"native_rss": {"enabled": True, "allow_hosts": ["127.0.0.1"]}},
        "policy": {"max_collection_seconds": 30},
        "scheduler": {"poll_seconds": 1},
        "datasets": [{"id": "news", "interval_seconds": 3600,
                      "sources": [{"id": "feed", "type": "rss", "provider": "native_rss",
                                   "url": f"http://127.0.0.1:{server.server_port}/feed"}]}]},
        sort_keys=False), encoding="utf-8")
    config = load_config(config_path)
    package_root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(package_root / "src")}

    def launch():
        options = {"cwd": str(package_root), "env": env,
                   "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        return subprocess.Popen([sys.executable, "-c",
                                 "from content_intelligence.cli import main; raise SystemExit(main())",
                                 "run", "--config", str(config_path)], **options)

    def read_jobs(jobs_dir: Path):
        rows = []
        for path in jobs_dir.glob("*.json"):
            if path.name in {"schedule.json", "runner.json"}:
                continue
            deadline = time.monotonic() + 0.5
            while True:
                try:
                    rows.append(json.loads(path.read_text(encoding="utf-8")))
                    break
                except (OSError, ValueError):
                    # On Windows a reader can briefly collide with os.replace.
                    # Retry a bounded time instead of omitting a live job snapshot.
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.01)
        return rows

    runner_one = launch()
    try:
        assert entered.wait(20), "first runner never reached the deterministic blocked feed response"
        jobs_dir = root / "jobs"
        deadline = time.monotonic() + 10
        first_job = None
        while time.monotonic() < deadline:
            running = read_jobs(jobs_dir)
            first_job = next((job for job in running if job.get("status") == "running"), None)
            if first_job:
                break
            time.sleep(0.05)
        assert first_job is not None
        first_job_id = first_job["job_id"]
        manual_request = enqueue_collection(config, "news", "feed", "web-during-runner-restart")
        runner_one.kill()
        killed_exit_code = runner_one.wait(timeout=10)
        release_first.set()

        read_store = FileStorage(root, read_only=True)
        checkpoint_after_kill = json.loads(read_store.get_checkpoint("news--feed"))
        read_store.close()
        assert checkpoint_after_kill == {"etag": '"before"'}

        # The OS may finish releasing Windows byte-range locks shortly after
        # the process is signaled. Prove release within a bound before restart.
        for lock_path in (root / "jobs" / ".scheduler.lock", root / ".file-writer.lock"):
            deadline = time.monotonic() + 5
            while True:
                try:
                    lock_probe = _SingleWriter(lock_path)
                    lock_probe.close()
                    break
                except StorageError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)

        runner_two = launch()
        deadline = time.monotonic() + 25
        completed_job = None
        interrupted_job = None
        while time.monotonic() < deadline:
            jobs = read_jobs(jobs_dir)
            interrupted_job = next((job for job in jobs if job.get("job_id") == first_job_id), None)
            completed_job = next((job for job in jobs if job.get("status") == "succeeded" and
                                  job.get("job_id") != first_job_id and not job.get("request_id")), None)
            # The deterministic third-feed response blocks until this event is
            # released. Release it as soon as the retry reaches that response;
            # waiting for a succeeded job first deadlocks the test on Windows.
            if entered_replay.is_set():
                release_replay.set()
            if (interrupted_job and interrupted_job.get("status") == "interrupted" and completed_job and
                    entered_replay.is_set()):
                break
            time.sleep(0.05)
        # Re-read after the wait so a transient Windows replace race on the
        # final polling iteration cannot turn a completed job into a false miss.
        final_jobs = read_jobs(jobs_dir)
        interrupted_job = next((job for job in final_jobs if job.get("job_id") == first_job_id), None)
        completed_job = next((job for job in final_jobs if job.get("status") == "succeeded" and
                              job.get("job_id") != first_job_id and not job.get("request_id")), None)
        assert interrupted_job and interrupted_job["status"] == "interrupted"
        assert completed_job and completed_job["status"] == "succeeded", {
            "runner": final_jobs,
            "schedule": json.loads((jobs_dir / "schedule.json").read_text(encoding="utf-8")),
            "heartbeat": json.loads((jobs_dir / "runner.json").read_text(encoding="utf-8")),
            "request": json.loads((jobs_dir / "requests" / f"{manual_request['request_id']}.json").read_text(encoding="utf-8"))
        }
        assert entered_replay.is_set(), {
            "message": "queued manual request did not reach the feed after the scheduled retry",
            "request": json.loads((jobs_dir / "requests" / f"{manual_request['request_id']}.json").read_text(encoding="utf-8")),
            "runner": json.loads((jobs_dir / "runner.json").read_text(encoding="utf-8")),
            "jobs": read_jobs(jobs_dir)
        }
        reader = FileStorage(root, read_only=True)
        checkpoint_after_retry = json.loads(reader.get_checkpoint("news--feed"))
        reader.close()
        assert checkpoint_after_retry["etag"] == '"retry"'
        release_replay.set()
        request_path = jobs_dir / "requests" / f"{manual_request['request_id']}.json"
        deadline = time.monotonic() + 15
        completed_request = None
        while time.monotonic() < deadline:
            if request_path.is_file():
                try:
                    completed_request = json.loads(request_path.read_text(encoding="utf-8"))
                    if completed_request.get("status") == "succeeded":
                        break
                except (OSError, ValueError):
                    # Request state is also atomically replaced on Windows.
                    pass
            time.sleep(0.05)
        assert completed_request and completed_request["status"] == "succeeded"
        assert request_count >= 3
        reader = FileStorage(root, read_only=True)
        assert json.loads(reader.get_checkpoint("news--feed"))["etag"] == '"replayed"'
        rows = reader.query("news")
        assert len(rows) == 1 and rows[0]["revision"] == 1
        reader.close()

        if os.name == "nt":
            runner_two.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            runner_two.send_signal(signal.SIGTERM)
        runner_two.wait(timeout=10)
        heartbeat_path = jobs_dir / "runner.json"
        heartbeat = json.loads(heartbeat_path.read_text(encoding="utf-8"))
        assert heartbeat["status"] == "offline" and heartbeat["shutdown_state"] == "stopped"

        reader = FileStorage(root, read_only=True)
        rows = reader.query("news")
        assert len(rows) == 1 and rows[0]["revision"] == 1
        assert json.loads(reader.get_checkpoint("news--feed"))["etag"] == '"replayed"'
        reader.close()
        manual_job = json.loads((jobs_dir / f"{completed_request['job_id']}.json").read_text(encoding="utf-8"))
        assert manual_job["status"] == "succeeded" and manual_job["unchanged"] == 1
        (tmp_path / "ci007a-crash-recovery-evidence.json").write_text(json.dumps({
            "first_runner_exit_code": killed_exit_code,
            "interrupted_scheduled_job_id": first_job_id,
            "retry_scheduled_job_id": completed_job["job_id"],
            "web_request_id": manual_request["request_id"],
            "web_request_job_id": completed_request["job_id"],
            "web_request_status": completed_request["status"],
            "request_count": request_count,
            "checkpoint_before_and_after_kill": {"etag": '"before"'},
            "checkpoint_after_scheduled_retry": checkpoint_after_retry,
            "checkpoint_after_web_replay": {"etag": '"replayed"'},
            "revision_count_after_retry_and_replay": len(rows),
            "revision": rows[0]["revision"],
            "manual_replay_outcome": {"unchanged": manual_job["unchanged"],
                                      "inserted": manual_job.get("inserted", 0),
                                      "updated": manual_job.get("updated", 0)}
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    finally:
        release_first.set()
        release_replay.set()
        for process in (runner_one, locals().get("runner_two")):
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=10)
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)

