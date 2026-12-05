import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from content_intelligence.backup import BackupError, create_backup, restore_backup
from content_intelligence.runner import _recover_running_requests, _run_queued_requests, cancel_queued
from content_intelligence.services import enqueue_collection, enqueue_export, retry_job
from content_intelligence.storage import SQLiteStorage


def sample(title="Story", source_id="rss"):
    return {"schema_version": "1.0", "id": "pending", "revision": 1, "type": "article",
            "title": title, "source": {"provider": "native_rss", "source_id": source_id,
            "platform": "example.org", "external_id": "story-1", "url": "https://example.org/story",
            "published_at": None}, "fetched_at": "2026-12-05T00:00:00Z",
            "rights": {"status": "unknown"}, "assets": [], "metadata": {}, "status": "metadata_only"}


def test_versioned_cdc_membership_withdrawal_and_high_water(tmp_path):
    from jsonschema import validate
    store = SQLiteStorage(tmp_path / "index.sqlite")
    store.put("news", sample())
    identity = store.query("news")[0]["id"]
    store.put("news", sample("Revised"))
    store.put("archive", sample("Revised"))
    assert store.remove_membership("archive", identity)
    assert store.withdraw(identity)
    page = store.change_page(0, 2)
    assert page["high_water_mark"] == 6
    assert page["has_more"] is True
    assert page["next_cursor"] == 2
    event_types = [event["event_type"] for event in store.changes(0, 100)]
    assert event_types == ["content.created", "dataset.membership_added", "content.revised",
                           "dataset.membership_added", "dataset.membership_removed", "content.withdrawn"]
    schema = json.loads((Path(__file__).resolve().parents[1] / "schema" / "change-event.schema.json").read_text())
    for event in store.changes(0, 100):
        validate(event, schema)
    assert store.change_page(page["next_cursor"], 100)["events"][0]["sequence"] == 3
    store.close()


def test_cdc_payload_is_allowlisted_and_compaction_requires_resync(tmp_path):
    store = SQLiteStorage(tmp_path / "index.sqlite")
    item = sample()
    item["content_text"] = "protected body"
    item["rights"] = {"status": "permitted", "permission_basis": "private case"}
    item["metadata"] = {"summary": "protected summary", "authorization": "secret", "language": "en"}
    store.put("news", item)
    event = store.changes(0, 1)[0]
    encoded = json.dumps(event)
    assert "protected body" not in encoded and "protected summary" not in encoded
    assert "secret" not in encoded and "permission_basis" not in encoded
    store.compact_changes(3)
    page = store.change_page(0, 10)
    assert page["resync_required"] is True
    assert page["events"][0]["event_type"] == "resync.required"
    store.close()


def test_rights_downgrade_and_quarantine_emit_governance_events(tmp_path):
    import hashlib
    from content_intelligence.content_item import content_identity
    store = SQLiteStorage(tmp_path / "index.sqlite")
    body = b"licensed transcript"
    first = sample()
    first["rights"] = {"status": "permitted", "permission_basis": "operator license"}
    first["assets"] = [{"type": "transcript", "path": "assets/transcript.txt", "mime": "text/plain",
                        "sha256": hashlib.sha256(body).hexdigest(), "size_bytes": len(body),
                        "rights_status": "permitted"}]
    store.put("news", first, {"assets/transcript.txt": body})
    identity = store.query("news")[0]["id"]
    revised = sample("No longer licensed")
    revised["rights"] = {"status": "restricted"}
    store.put("news", revised)
    assert any(event["event_type"] == "asset.rights_downgraded" for event in store.changes(0, 100))
    quarantined = sample("Separate item")
    quarantined["source"]["external_id"] = "story-2"
    quarantined["source"]["url"] = "https://example.org/story-2"
    quarantined["rights"] = {"status": "permitted", "permission_basis": "operator license"}
    quarantined["assets"] = [dict(first["assets"][0])]
    store.put("news", quarantined, {"assets/transcript.txt": body})
    quarantine_id = content_identity(quarantined)
    quarantine_path = store.get(quarantine_id, 1)["assets"][0]["path"]
    assert store.quarantine_asset(quarantine_id, 1, quarantine_path) is True
    assert store.get(quarantine_id, 1)["assets"][0]["rights_status"] == "restricted"
    assert any(event["event_type"] == "asset.quarantined" for event in store.changes(0, 100))
    from content_intelligence.exports import _snapshot_bytes
    store._export_dataset = "news"
    snapshot_path = tmp_path / "export.sqlite"
    snapshot_path.write_bytes(_snapshot_bytes(store.export("news"), store))
    import sqlite3
    exported = sqlite3.connect(snapshot_path)
    assert exported.execute("SELECT rights_status,content FROM content_assets WHERE id=?",
                            (quarantine_id,)).fetchone() == ("restricted", None)
    exported.close()
    store.close()


def test_consumer_pages_replays_and_resumes_its_own_cursor(tmp_path):
    example = Path(__file__).resolve().parents[1] / "examples" / "consume_changes.py"
    sys.path.insert(0, str(example.parent))
    try:
        from consume_changes import consume_page, load_state, persist_state
    finally:
        sys.path.pop(0)
    events = [{"event_id": "a", "sequence": 1}, {"event_id": "b", "sequence": 2}]
    state, applied = consume_page({"cursor": 0, "seen_event_ids": []},
                                  {"events": events, "next_cursor": 2, "high_water_mark": 2})
    assert [event["event_id"] for event in applied] == ["a", "b"]
    state, replayed = consume_page(state, {"events": events, "next_cursor": 2})
    assert replayed == []
    cursor_file = tmp_path / "consumer.json"
    persist_state(cursor_file, state)
    assert load_state(cursor_file)["cursor"] == 2


def _run_claim_subprocess(request_path: Path, output_path: Path):
    code = (
        "import json,sys; from pathlib import Path; "
        "from content_intelligence.runner import _claim_request; "
        "r=_claim_request(Path(sys.argv[1]),'runner-test'); "
        "Path(sys.argv[2]).write_text(json.dumps(r),encoding='utf-8')"
    )
    return subprocess.Popen([sys.executable, "-c", code, str(request_path), str(output_path)],
                           env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")})


def test_cross_process_atomic_claim_only_has_one_winner(tmp_path):
    request = tmp_path / "requests" / "manual.json"
    request.parent.mkdir()
    request.write_text(json.dumps({"request_id": "manual", "dataset": "news", "status": "queued"}))
    outputs = [tmp_path / f"claim-{n}.json" for n in range(2)]
    processes = [_run_claim_subprocess(request, output) for output in outputs]
    assert [process.wait(timeout=20) for process in processes] == [0, 0]
    claims = [json.loads(path.read_text()) for path in outputs]
    assert sum(claim is not None for claim in claims) == 1
    persisted = json.loads(request.read_text())
    assert persisted["status"] == "claimed" and persisted["job_id"] != persisted["request_id"]


def test_cross_process_claim_cancel_race_has_one_terminal_winner(tmp_path):
    request = tmp_path / "data" / "jobs" / "requests" / "racing.json"
    request.parent.mkdir(parents=True)
    request.write_text(json.dumps({"request_id": "racing", "dataset": "news", "status": "queued"}))
    config = {"_config_dir": str(tmp_path), "storage": {"mode": "file", "root": str(tmp_path / "data")}}
    outputs = [tmp_path / "claim-result.json", tmp_path / "cancel-result.json"]
    claim_code = (
        "import json,sys; from pathlib import Path; from content_intelligence.runner import _claim_request; "
        "r=_claim_request(Path(sys.argv[1]),'runner-race'); Path(sys.argv[2]).write_text(json.dumps(bool(r)))"
    )
    cancel_code = (
        "import json,sys; from pathlib import Path; from content_intelligence.runner import cancel_queued; "
        "c=json.loads(sys.argv[2]); r=cancel_queued(c,'racing'); Path(sys.argv[3]).write_text(json.dumps(r))"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    processes = [
        subprocess.Popen([sys.executable, "-c", claim_code, str(request), str(outputs[0])], env=env),
        subprocess.Popen([sys.executable, "-c", cancel_code, str(request), json.dumps(config), str(outputs[1])], env=env),
    ]
    assert [process.wait(timeout=20) for process in processes] == [0, 0]
    claimed, cancelled = [json.loads(path.read_text()) for path in outputs]
    status = json.loads(request.read_text())["status"]
    assert (claimed, cancelled, status) in {(True, False, "claimed"), (False, True, "cancelled")}


def test_manual_request_lifecycle_links_unique_job_and_disabled_sources_fail_closed(tmp_path, monkeypatch):
    import content_intelligence.runner as runner
    root = tmp_path / "data"
    source = {"id": "rss", "type": "rss", "provider": "native_rss", "url": "https://example.org/feed.xml"}
    config = {"_config_dir": str(tmp_path), "storage": {"mode": "file", "root": str(root)},
              "datasets": [{"id": "news", "sources": [source]}]}
    first = enqueue_collection(config, "news", "rss", "manual-one")
    assert cancel_queued(config, "manual-one") is True
    assert not cancel_queued(config, "manual-one")
    second = enqueue_collection(config, "news", "rss", "manual-two")
    jobs = root / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    (jobs / "runner.json").write_text(json.dumps({"status": "online",
        "heartbeat_at": runner.iso_utc(runner._now()), "runner_id": "runner-test"}))
    config["datasets"][0]["sources"][0]["enabled"] = False
    results = _run_queued_requests(config)
    request = json.loads((jobs / "requests" / "manual-two.json").read_text())
    assert results == []
    assert request["status"] == "failed" and request["error_code"] == "SOURCE_DISABLED"

    config["datasets"][0]["sources"][0]["enabled"] = True
    third = enqueue_collection(config, "news", "rss", "manual-three")
    def collect(_config, dataset, *, job_id, selected_source_ids, on_update):
        on_update({"status": "running", "inserted": 1})
        return ({"inserted": 1, "updated": 0, "failed": 0, "error_codes": []}, 0)
    monkeypatch.setattr(runner, "collect_dataset", collect)
    completed = _run_queued_requests(config)
    request = json.loads((jobs / "requests" / "manual-three.json").read_text())
    linked_job = json.loads((jobs / f"{request['job_id']}.json").read_text())
    assert completed[0]["status"] == "succeeded"
    assert request["status"] == "succeeded" and request["request_id"] == third["request_id"]
    assert linked_job["request_id"] == request["request_id"]
    assert request["job_id"] != request["request_id"]


def test_export_request_lifecycle_and_retry_link_prior_job(tmp_path, monkeypatch):
    import content_intelligence.exports as exports
    import content_intelligence.runner as runner
    root = tmp_path / "data"
    config = {"_config_dir": str(tmp_path), "storage": {"mode": "file", "root": str(root)},
              "datasets": [{"id": "news", "enabled": False, "sources": []}]}
    jobs = root / "jobs"
    jobs.mkdir(parents=True)
    (jobs / "runner.json").write_text(json.dumps({
        "status": "online", "heartbeat_at": runner.iso_utc(runner._now()), "runner_id": "runner-export"}))
    request = enqueue_export(config, "news", ["jsonl"], "export-one")
    monkeypatch.setattr(exports, "publish_dataset_exports", lambda _config, _dataset, _formats: {"jsonl": "gen-1"})
    result = _run_queued_requests(config)
    completed = json.loads((jobs / "requests" / "export-one.json").read_text())
    assert result[0]["status"] == "succeeded" and completed["status"] == "succeeded"
    assert completed["job_id"] != completed["request_id"] == request["request_id"]
    assert completed["generations"] == {"jsonl": "gen-1"}

    config["datasets"][0]["sources"] = [
        {"id": "rss", "type": "rss", "provider": "native_rss", "url": "https://example.org/feed.xml"}]
    failed_job_id = "failed-previous"
    (jobs / f"{failed_job_id}.json").write_text(json.dumps({
        "job_id": failed_job_id, "dataset": "news", "source_id": "rss", "attempt": 2,
        "status": "failed"}))
    retried = retry_job(config, failed_job_id)
    persisted = json.loads((jobs / "requests" / f"{retried['request_id']}.json").read_text())
    assert persisted["prior_job_id"] == failed_job_id and persisted["attempt"] == 3


def test_restart_marks_claimed_and_running_requests_interrupted_idempotently(tmp_path):
    jobs = tmp_path / "jobs"
    requests = jobs / "requests"
    requests.mkdir(parents=True)
    for status, job_id in (("claimed", "job-a"), ("running", "job-b")):
        (requests / f"{status}.json").write_text(json.dumps({
            "request_id": status, "dataset": "news", "status": status, "job_id": job_id}))
        (jobs / f"{job_id}.json").write_text(json.dumps({"job_id": job_id, "status": "running"}))
    _recover_running_requests(jobs)
    _recover_running_requests(jobs)
    for status, job_id in (("claimed", "job-a"), ("running", "job-b")):
        assert json.loads((requests / f"{status}.json").read_text())["status"] == "interrupted"
        assert json.loads((jobs / f"{job_id}.json").read_text())["status"] == "interrupted"


def test_live_runner_keeps_last_good_config_and_reloads_repair(tmp_path):
    yaml = pytest.importorskip("yaml")
    from content_intelligence.config import load_config
    from content_intelligence.runner import run_forever
    config_path = tmp_path / "config.yaml"
    original = {"schema_version": "1.0", "storage": {"mode": "file", "root": "data"},
                "providers": {}, "scheduler": {"poll_seconds": 1},
                "datasets": [{"id": "news", "sources": []}]}
    config_path.write_text(yaml.safe_dump(original), encoding="utf-8")
    stop = threading.Event()
    errors = []
    thread = threading.Thread(target=lambda: _run_runner(load_config(config_path), stop, errors), daemon=True)
    thread.start()
    heartbeat = tmp_path / "data" / "jobs" / "runner.json"
    deadline = time.time() + 10
    initial = None
    while time.time() < deadline:
        try:
            initial = json.loads(heartbeat.read_text())
            break
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    assert initial is not None
    invalid = "[]"
    config_path.write_text(invalid, encoding="utf-8")
    deadline = time.time() + 5
    bad_state = None
    while time.time() < deadline:
        try:
            bad_state = json.loads(heartbeat.read_text())
            if bad_state.get("config_load_error") == "INVALID_CONFIG": break
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    assert bad_state is not None
    assert bad_state["config_load_error"] == "INVALID_CONFIG"
    assert bad_state["effective_config_version"] == initial["effective_config_version"]
    repaired = {**original, "datasets": [{"id": "repaired", "sources": []}]}
    config_path.write_text(yaml.safe_dump(repaired), encoding="utf-8")
    import hashlib
    expected = hashlib.sha256(config_path.read_bytes()).hexdigest()
    deadline = time.time() + 5
    good_state = None
    while time.time() < deadline:
        try:
            good_state = json.loads(heartbeat.read_text())
            if good_state.get("effective_config_version") == expected: break
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    assert good_state is not None
    assert good_state["effective_config_version"] == expected
    assert good_state["config_load_error"] is None
    assert good_state["runner_id"] and good_state["started_at"] and good_state["last_loop_at"]
    stop.set()
    thread.join(5)
    assert not thread.is_alive() and not errors


def test_concurrent_config_writes_cannot_overwrite_same_etag(tmp_path):
    import yaml
    from concurrent.futures import ThreadPoolExecutor
    from content_intelligence.config import ConfigError
    from content_intelligence.services import config_etag, save_config
    path = tmp_path / "config.yaml"
    base = {"schema_version": "1.0", "storage": {"mode": "file", "root": "data"},
            "providers": {}, "datasets": [{"id": "news", "sources": []}]}
    path.write_text(yaml.safe_dump(base), encoding="utf-8")
    etag = config_etag(path)
    versions = [{**base, "datasets": [{"id": name, "sources": []}]} for name in ("alpha", "bravo")]
    def write(candidate):
        try: return save_config(path, candidate, etag)
        except ConfigError as exc: return str(exc)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, versions))
    assert sum(isinstance(result, str) and len(result) == 64 for result in results) == 1
    assert any(result in {"CONFIG_VERSION_CONFLICT", "CONFIG_WRITE_BUSY"} for result in results)
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["datasets"][0]["id"] in {"alpha", "bravo"}


def _run_runner(config, stop, errors):
    from content_intelligence.runner import run_forever
    try:
        run_forever(config, stop)
    except Exception as exc:
        errors.append(exc)


def test_web_rejects_chunked_oversize_malformed_json_and_unsafe_dataset(tmp_path):
    yaml = pytest.importorskip("yaml")
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from content_intelligence.web import MAX_BODY, create_app
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"schema_version": "1.0",
        "storage": {"mode": "file", "root": "data"}, "providers": {},
        "datasets": [{"id": "news", "sources": []}]}), encoding="utf-8")
    client = TestClient(create_app(config))
    headers = {"Host": "localhost"}
    oversized = client.post("/api/v1/jobs", content=b"x" * (MAX_BODY + 1), headers=headers)
    assert oversized.status_code == 413
    token = client.get("/api/v1/csrf", headers=headers).json()["token"]
    malformed = client.post("/api/v1/datasets", content=b"{broken",
                            headers={**headers, "X-CSRF-Token": token, "If-Match": "x"})
    assert malformed.status_code == 400
    traversal = client.get("/api/v1/items?dataset=..%2F..%2Fjobs", headers=headers)
    assert traversal.status_code == 422


def test_web_asset_download_requires_item_and_asset_rights_and_blocks_symlink(tmp_path):
    import hashlib
    import yaml
    from fastapi.testclient import TestClient
    from content_intelligence.content_item import content_identity
    from content_intelligence.web import create_app
    from content_intelligence.storage import FileStorage
    root = tmp_path / "data"
    store = FileStorage(root)
    body = b"private asset"
    item = sample()
    item["rights"] = {"status": "permitted", "permission_basis": "test license"}
    item["assets"] = [{"type": "transcript", "path": "assets/private.txt", "mime": "text/plain",
                       "sha256": hashlib.sha256(body).hexdigest(), "size_bytes": len(body),
                       "rights_status": "permitted"}]
    store.put("news", item, {"assets/private.txt": body})
    identity = content_identity(item)
    store.close()
    stored_path = root / "datasets" / "news" / "items" / identity / "1" / "item.json"
    stored = json.loads(stored_path.read_text(encoding="utf-8"))
    stored["rights"]["status"] = "unknown"
    stored_path.write_text(json.dumps(stored), encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"schema_version": "1.0",
        "storage": {"mode": "file", "root": str(root)}, "providers": {},
        "datasets": [{"id": "news", "sources": []}]}), encoding="utf-8")
    client = TestClient(create_app(config))
    denied = client.get(f"/api/v1/items/{identity}/assets/0?dataset=news&revision=1",
                        headers={"Host": "localhost"})
    assert denied.status_code == 403
    file_path = root / "datasets" / "news" / "items" / identity / "1" / "item.json"
    stored = json.loads(file_path.read_text(encoding="utf-8"))
    asset_path = root / stored["assets"][0]["path"]
    outside = tmp_path / "outside.txt"
    outside.write_bytes(body)
    asset_path.unlink()
    try:
        asset_path.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic-link creation is unavailable on this Windows host")
    # The asset route resolves the descriptor under the configured root before opening bytes.
    stored = json.loads(file_path.read_text(encoding="utf-8"))
    stored["rights"]["status"] = "permitted"
    stored["assets"][0]["rights_status"] = "permitted"
    file_path.write_text(json.dumps(stored), encoding="utf-8")
    allowed_item = client.get(f"/api/v1/items/{identity}/assets/0?dataset=news&revision=1",
                              headers={"Host": "localhost"})
    assert allowed_item.status_code == 404


def test_backup_restore_validates_integrity_and_refuses_overwrite(tmp_path):
    root = tmp_path / "data"
    store = SQLiteStorage(root / "index.sqlite")
    store.put("news", sample())
    store.checkpoint("news--rss", '{"cursor":"x"}')
    store.close()
    (root / "jobs" / "requests").mkdir(parents=True)
    (root / "jobs" / "requests" / "r1.json").write_text('{"status":"queued"}')
    (root / "exports" / "news").mkdir(parents=True)
    (root / "exports" / "news" / "manifest.json").write_text('{"generation":"g1"}')
    config = {"_config_dir": str(tmp_path),
              "storage": {"mode": "sqlite", "root": str(root), "sqlite": "index.sqlite"}}
    archive = tmp_path / "backup.zip"
    manifest = create_backup(config, archive)
    assert "checkpoints" in manifest["components"] and manifest["entries"]
    restored = tmp_path / "restored"
    result = restore_backup(archive, restored)
    assert result["restored_to"] == str(restored)
    check = SQLiteStorage(restored / "index.sqlite", read_only=True)
    assert check.count("news") == 1
    assert check.get_checkpoint("news--rss") == '{"cursor":"x"}'
    check.close()
    with pytest.raises(BackupError, match="already exists"):
        restore_backup(archive, restored)


def test_backup_rejects_archive_digest_mismatch_and_traversal(tmp_path):
    root = tmp_path / "data"
    config = {"_config_dir": str(tmp_path),
              "storage": {"mode": "file", "root": str(root), "sqlite": "index.sqlite"}}
    (root / "checkpoints").mkdir(parents=True)
    (root / "checkpoints" / "rss.json").write_text('{"cursor":"1"}')
    good = tmp_path / "good.zip"
    create_backup(config, good)
    corrupt = tmp_path / "corrupt.zip"
    with zipfile.ZipFile(good) as source, zipfile.ZipFile(corrupt, "w") as target:
        for name in source.namelist():
            body = source.read(name)
            if name != "ci-backup-manifest.json":
                body += b"tampered"
            target.writestr(name, body)
    with pytest.raises(BackupError, match="digest mismatch"):
        restore_backup(corrupt, tmp_path / "bad-restore")

    traversal = tmp_path / "traversal.zip"
    manifest = {"schema_version": "1.0", "entries": [{"path": "../escape", "size_bytes": 1,
                                                        "sha256": __import__("hashlib").sha256(b"x").hexdigest()}]}
    with zipfile.ZipFile(traversal, "w") as z:
        z.writestr("../escape", b"x")
        z.writestr("ci-backup-manifest.json", json.dumps(manifest))
    with pytest.raises(BackupError, match="unsafe path"):
        restore_backup(traversal, tmp_path / "traversal-restore")


def test_restore_rejects_missing_entries_and_cleans_interrupted_staging(tmp_path, monkeypatch):
    root = tmp_path / "data"
    config = {"_config_dir": str(tmp_path),
              "storage": {"mode": "file", "root": str(root), "sqlite": "index.sqlite"}}
    (root / "checkpoints").mkdir(parents=True)
    (root / "checkpoints" / "cursor.json").write_text('{"cursor":"v1"}')
    good = tmp_path / "good.zip"
    create_backup(config, good)
    missing = tmp_path / "missing.zip"
    with zipfile.ZipFile(good) as source, zipfile.ZipFile(missing, "w") as target:
        names = source.namelist()
        omitted = next(name for name in names if name != "ci-backup-manifest.json")
        for name in names:
            if name != omitted: target.writestr(name, source.read(name))
    with pytest.raises(BackupError, match="do not match manifest"):
        restore_backup(missing, tmp_path / "missing-restore")

    original = Path.write_bytes
    def fail_restore(self, data):
        if ".restore-" in str(self):
            raise OSError("simulated disk full / interrupted write")
        return original(self, data)
    monkeypatch.setattr(Path, "write_bytes", fail_restore)
    with pytest.raises(BackupError, match="failed validation"):
        restore_backup(good, tmp_path / "interrupted-restore")
    assert not (tmp_path / "interrupted-restore").exists()
    assert not list(tmp_path.glob(".interrupted-restore.restore-*"))


def test_jobs_exports_and_operations_views_are_bounded_and_paginated(tmp_path):
    from datetime import datetime, timezone
    from content_intelligence.services import jobs_page, list_exports, operations_metrics, overview
    root = tmp_path / "data"
    jobs = root / "jobs"
    exports = root / "exports" / "news"
    jobs.mkdir(parents=True)
    exports.mkdir(parents=True)
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    for index in range(250):
        (jobs / f"job-{index:03}.json").write_text(json.dumps({
            "job_id": f"job-{index:03}", "dataset": "news", "status": "succeeded",
            "queued_at": f"{now[:-1]}{index:03d}Z"}))
    for index in range(20):
        (exports / f"manifest.g{index:02}.json").write_text(json.dumps({
            "generation": f"g{index:02}", "created_at": f"{now[:-1]}{index:03d}Z",
            "artifact": f"catalog.g{index:02}.jsonl"}))
    (jobs / "runner.json").write_text(json.dumps({
        "status": "online", "heartbeat_at": now, "effective_config_version": "abc123"}))
    (jobs / "requests").mkdir()
    (jobs / "requests" / "queued.json").write_text(json.dumps({
        "request_id": "queued", "dataset": "news", "status": "queued", "queued_at": now}))
    config = {"_config_dir": str(tmp_path), "storage": {"mode": "file", "root": "data"},
              "datasets": [{"id": "news", "sources": []}]}
    page = jobs_page(config, dataset="news", limit=25, offset=100)
    assert len(page["items"]) == 25 and page["total"] == 251
    assert len(list_exports(config, limit=5)) == 5
    ops = operations_metrics(config)
    assert ops["queue_depth"] == 1 and ops["storage_bytes"] is None
    assert ops["runner_status"] == "online" and ops["effective_config_fingerprint"] == "abc123"
    assert len(overview(config)["recent_jobs"]) == 10


def test_asset_cleanup_is_reference_safe_and_dry_run_first(tmp_path):
    from content_intelligence.storage import FileStorage
    import hashlib
    root = tmp_path / "data"
    store = FileStorage(root)
    item = sample()
    referenced_body = b"still referenced"
    item["assets"] = [{"type": "thumbnail", "path": "assets/kept.bin", "mime": "application/octet-stream",
                       "sha256": hashlib.sha256(referenced_body).hexdigest(), "size_bytes": len(referenced_body),
                       "rights_status": "unknown"}]
    store.put("news", item)
    identity = store.query("news")[0]["id"]
    referenced = store.get(identity)["assets"][0]["path"]
    store.close()
    (root / "assets").mkdir()
    (root / referenced).write_bytes(referenced_body)
    (root / "assets" / "orphan.bin").write_bytes(b"orphan")
    readonly = FileStorage(root, read_only=True)
    planned = readonly.cleanup_unreferenced_assets(dry_run=True)
    assert planned == ["assets/orphan.bin"]
    assert (root / "assets" / "orphan.bin").exists()
    moved = readonly.cleanup_unreferenced_assets(dry_run=False)
    readonly.close()
    assert moved == planned
    assert not (root / "assets" / "orphan.bin").exists()
    assert (root / referenced).exists()
    assert list((root / "quarantine" / "assets").iterdir())
