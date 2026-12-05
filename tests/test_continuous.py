import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from content_intelligence.exports import publish_dataset_exports
from content_intelligence.runner import list_jobs, run_once
from content_intelligence.storage import FileStorage, SQLiteStorage, StorageError


def _item(title="Story"):
    return {"schema_version": "1.0", "id": "pending", "revision": 1, "type": "article",
            "title": title, "source": {"provider": "native_rss", "platform": "example.org",
            "external_id": "story-1", "url": "https://example.org/story", "published_at": None},
            "fetched_at": "2026-12-04T00:00:00Z", "rights": {"status": "unknown"},
            "assets": [], "metadata": {}, "status": "metadata_only"}


def test_change_outbox_has_stable_sequence_pages_and_replays(tmp_path):
    store = SQLiteStorage(tmp_path / "index.sqlite")
    assert store.put("news", _item()) == "inserted"
    assert store.put("news", _item("Updated")) == "updated"
    first = store.changes(0, 1)
    assert first == store.changes(0, 1)
    second = store.changes(first[-1]["sequence"], 10)
    assert [change["sequence"] for change in first + second] == [1, 2, 3]
    revised = next(change for change in first + second if change["event_type"] == "content.revised")
    assert revised["content"]["title"] == "Updated"
    assert revised["current_datasets"] == ["news"]
    store.close()


def test_file_storage_requires_full_generation_export_for_consumer_changes(tmp_path):
    store = FileStorage(tmp_path / "file")
    with pytest.raises(StorageError, match="full generations"):
        store.changes()
    store.close()


def test_collection_exports_publish_immutable_artifacts_and_manifest_last(tmp_path, monkeypatch):
    config = {"_config_dir": str(tmp_path),
              "storage": {"mode": "sqlite", "root": str(tmp_path / "data"), "sqlite": "index.sqlite"},
              "exports": {"formats": ["jsonl", "markdown", "sqlite"]}}
    root = tmp_path / "data"
    store = SQLiteStorage(root / "index.sqlite")
    store.put("news", _item())
    store.close()
    outputs = publish_dataset_exports(config, "news")
    assert set(outputs) == {"jsonl", "markdown", "sqlite"}
    for fmt, generation in outputs.items():
        manifest = json.loads((root / "exports" / "news" / f"manifest.{fmt}.json").read_text(encoding="utf-8"))
        artifact = root / "exports" / "news" / manifest["artifact"]
        assert manifest["generation"] == generation
        assert hashlib.sha256(artifact.read_bytes()).hexdigest() == manifest["sha256"]
    reader = Path(__file__).resolve().parents[1] / "examples" / "read_exports.py"
    sqlite_artifact = root / "exports" / "news" / json.loads((root / "exports" / "news" / "manifest.sqlite.json").read_text(encoding="utf-8"))["artifact"]
    result = subprocess.run([sys.executable, str(reader), "--sqlite", str(sqlite_artifact)],
                            capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)["count"] == 1
    jsonl_artifact = root / "exports" / "news" / json.loads((root / "exports" / "news" / "manifest.jsonl.json").read_text(encoding="utf-8"))["artifact"]
    jsonl_result = subprocess.run([sys.executable, str(reader), "--jsonl", str(jsonl_artifact)],
                                  capture_output=True, text=True, check=True)
    assert json.loads(jsonl_result.stdout)["count"] == 1
    old = (root / "exports" / "news" / "manifest.jsonl.json").read_bytes()
    with pytest.raises(ValueError):
        publish_dataset_exports(config, "news", ["unknown"])
    assert (root / "exports" / "news" / "manifest.jsonl.json").read_bytes() == old
    from content_intelligence import exports as export_module
    original_write = export_module._atomic_bytes
    def fail_generation(path, body):
        if path.name.startswith("generation-"):
            raise OSError("injected export failure")
        original_write(path, body)
    monkeypatch.setattr(export_module, "_atomic_bytes", fail_generation)
    with pytest.raises(OSError, match="injected"):
        publish_dataset_exports(config, "news", ["jsonl"], force=True)
    assert (root / "exports" / "news" / "manifest.jsonl.json").read_bytes() == old


def test_export_generation_changes_only_when_dataset_view_changes_or_forced(tmp_path):
    config = {"_config_dir": str(tmp_path),
              "storage": {"mode": "sqlite", "root": str(tmp_path / "data"), "sqlite": "index.sqlite"},
              "exports": {"formats": ["jsonl"]}}
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", _item())
    store.close()
    first = publish_dataset_exports(config, "news", ["jsonl"])["jsonl"]
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    assert store.put("news", _item()) == "unchanged"
    store.close()
    second = publish_dataset_exports(config, "news", ["jsonl"])["jsonl"]
    assert first == second
    forced = publish_dataset_exports(config, "news", ["jsonl"], force=True)["jsonl"]
    assert forced != first
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", {**_item("Story revised"), "rights": {"status": "permitted", "permission_basis": "operator grant"}})
    store.close()
    changed = publish_dataset_exports(config, "news", ["jsonl"])["jsonl"]
    assert changed != forced


def test_export_generation_cleanup_is_dry_run_by_default_and_keeps_current_manifest(tmp_path):
    import os
    from datetime import datetime, timezone
    from content_intelligence.exports import prune_export_generations

    config = {"_config_dir": str(tmp_path),
              "storage": {"mode": "sqlite", "root": str(tmp_path / "data"), "sqlite": "index.sqlite"},
              "exports": {"formats": ["jsonl"]}, "datasets": [{"id": "news", "sources": []}]}
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", _item())
    store.close()
    generations = []
    for _ in range(3):
        generations.append(publish_dataset_exports(config, "news", ["jsonl"], force=True)["jsonl"])
    directory = tmp_path / "data" / "exports" / "news"
    manifests = [json.loads((directory / "manifest.jsonl.json").read_text(encoding="utf-8"))]
    current = manifests[0]["artifact"]
    old_files = [directory / f"generation-{value}.jsonl" for value in generations if f"generation-{value}.jsonl" != current]
    old_stamp = datetime.now(timezone.utc).timestamp() - 48 * 3600
    for path in old_files:
        os.utime(path, (old_stamp, old_stamp))
    plan = prune_export_generations(config, "news", keep=1, fmt="jsonl")
    assert plan["dry_run"] and len(plan["candidates"]) == 2
    assert all(path.is_file() for path in old_files)
    result = prune_export_generations(config, "news", keep=1, fmt="jsonl", apply=True)
    assert result["removed"] == result["candidates"]
    assert (directory / current).is_file()
    assert all(not path.exists() for path in old_files)


def test_killed_runner_recovers_persisted_running_job(tmp_path):
    config = _scheduler_config(tmp_path)
    config_path = tmp_path / "runner-config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    ready = tmp_path / "collector-ready"
    code = """
import json, pathlib, sys, time
from content_intelligence.runner import run_once
config = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))
def slow(*args, **kwargs):
    pathlib.Path(sys.argv[2]).write_text('ready', encoding='utf-8')
    time.sleep(60)
run_once(config, collect_fn=slow)
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    process = subprocess.Popen([sys.executable, "-c", code, str(config_path), str(ready)],
                               cwd=str(Path(__file__).resolve().parents[1]), env=env)
    deadline = time.monotonic() + 10
    while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        assert ready.exists(), "scheduled collector did not reach its running phase"
        def should_not_overlap(config, dataset_id, **kwargs):
            raise AssertionError("a second scheduler entered while the first held its OS lock")
        with pytest.raises(StorageError, match="another writer holds lock"):
            run_once(config, datetime.now(timezone.utc), should_not_overlap)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)
    def succeed(config, dataset_id, **kwargs):
        return {"job_id": kwargs["job_id"], "dataset": dataset_id, "discovered": 0,
                "inserted": 0, "updated": 0, "unchanged": 0, "skipped": 0,
                "failed": 0, "error_codes": []}, 0
    # A killed process releases its OS lock immediately on POSIX; Windows may
    # complete byte-range lock teardown asynchronously, so bound the recovery.
    deadline = time.monotonic() + 5
    while True:
        try:
            run_once(config, datetime.now(timezone.utc), succeed)
            break
        except StorageError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    statuses = [job["status"] for job in list_jobs(config)]
    assert "interrupted" in statuses and "succeeded" in statuses


def _scheduler_config(tmp_path):
    return {"_config_dir": str(tmp_path), "storage": {"mode": "file", "root": str(tmp_path / "data")},
            "policy": {}, "scheduler": {"jitter_fraction": 0},
            "datasets": [{"id": "demo", "interval_seconds": 60,
                          "sources": [{"id": "feed", "type": "rss", "url": "https://example.com/feed", "provider": "native_rss"}]}]}

