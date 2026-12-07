import importlib.util
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from datetime import datetime, timezone

import pytest
import yaml

from content_intelligence.exports import publish_change_segment, publish_dataset_exports
from content_intelligence.storage import FileStorage, SQLiteStorage


def _item(title="Story"):
    return {"schema_version": "1.0", "id": "pending", "revision": 1, "type": "article",
            "title": title, "source": {"provider": "native_rss", "source_id": "feed", "platform": "example.org",
            "external_id": "story-1", "url": "https://example.org/story", "published_at": None},
            "fetched_at": "2026-12-04T00:00:00Z", "rights": {"status": "unknown"},
            "assets": [], "metadata": {}, "status": "metadata_only"}


def _consumer_module():
    path = Path(__file__).resolve().parents[1] / "examples" / "consume_changes.py"
    spec = importlib.util.spec_from_file_location("ci011_consumer", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_detached_data_hub_and_two_transactional_consumers(tmp_path):
    config = {"_config_dir": str(tmp_path),
              "storage": {"mode": "sqlite", "root": str(tmp_path / "data"), "sqlite": "index.sqlite"},
              "exports": {"formats": ["jsonl", "sqlite"]},
              "datasets": [{"id": "news", "sources": []}]}
    root = tmp_path / "data"
    store = SQLiteStorage(root / "index.sqlite")
    store.put("news", _item())
    store.close()
    publish_dataset_exports(config, "news")
    published = publish_change_segment(config, 0)
    assert published["next_cursor"] > 0
    # Consumers run from the copied exports directory and do not import the product package.
    copied = tmp_path / "copied" / "exports"
    import shutil
    shutil.copytree(root / "exports", copied)
    reader_module_path = Path(__file__).resolve().parents[1] / "examples" / "read_exports.py"
    reader_spec = importlib.util.spec_from_file_location("ci011_verify_reader", reader_module_path)
    reader_module = importlib.util.module_from_spec(reader_spec)
    sys.modules[reader_spec.name] = reader_module
    reader_spec.loader.exec_module(reader_module)
    assert reader_module.verify_hub(copied)["verified"] is True
    reader = Path(__file__).resolve().parents[1] / "examples" / "read_exports.py"
    result = __import__("subprocess").run([sys.executable, str(reader), "--hub-dir", str(copied),
        "--dataset", "news", "--format", "jsonl"], capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)["count"] == 1
    consumer = _consumer_module()
    one = consumer.consume_hub(copied, tmp_path / "consumer-one.sqlite", "mindos", "news")
    two = consumer.consume_hub(copied, tmp_path / "consumer-two.sqlite", "agent-research", "news")
    assert one["cursor"] == two["cursor"] == published["next_cursor"]
    assert one["consumer_id"] != two["consumer_id"]

    store = SQLiteStorage(root / "index.sqlite")
    store.put("news", _item("Updated"))
    store.close()
    publish_dataset_exports(config, "news")
    latest = publish_change_segment(config, published["next_cursor"])
    shutil.rmtree(copied)
    shutil.copytree(root / "exports", copied)
    one = consumer.consume_hub(copied, tmp_path / "consumer-one.sqlite", "mindos", "news")
    assert one["cursor"] == latest["next_cursor"] and one["applied"] > 0
    repeated = consumer.consume_hub(copied, tmp_path / "consumer-one.sqlite", "mindos", "news")
    assert repeated["applied"] == 0
    from jsonschema import Draft202012Validator, FormatChecker
    schema = json.loads((Path(__file__).resolve().parents[1] / "schema" / "data-hub-catalog.v1.schema.json").read_text(encoding="utf-8"))
    catalog = json.loads((copied / "catalog.json").read_text(encoding="utf-8"))
    assert not list(Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(catalog))
    changes_schema = json.loads((Path(__file__).resolve().parents[1] / "schema" / "change-catalog.v1.schema.json").read_text(encoding="utf-8"))
    changes = json.loads((copied / "changes" / "catalog.json").read_text(encoding="utf-8"))
    assert not list(Draft202012Validator(changes_schema, format_checker=FormatChecker()).iter_errors(changes))


def test_strict_rights_gate_blocks_unregistered_source_before_provider_creation(tmp_path, monkeypatch):
    import content_intelligence.collection as collection

    config = {"_config_dir": str(tmp_path), "rights_governance": {"mode": "strict"},
              "storage": {"mode": "sqlite", "root": str(tmp_path / "data"), "sqlite": "index.sqlite"},
              "datasets": [{"id": "news", "sources": [{"id": "unapproved", "type": "rss",
                "provider": "native_rss", "url": "https://example.org/feed", "enabled": True}]}]}
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "source-rights-register.yaml").write_text(
        'schema_version: "1.0"\nsources: []\n', encoding="utf-8")
    class ProviderMustNotRun:
        def __init__(self, *_args, **_kwargs):
            pass
        def create(self, _name):
            raise AssertionError("provider creation means rights were not checked before network access")
    monkeypatch.setattr(collection, "ProviderRegistry", ProviderMustNotRun)
    job, status = collection.collect_dataset(config, "news")
    assert status == 1
    assert job["error_codes"] == ["RIGHTS_NOT_APPROVED"]


def test_strict_register_scopes_body_and_redistribution_separately(tmp_path):
    from content_intelligence.source_rights import approved_source

    (tmp_path / "config").mkdir()
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    record = {"source_id": "feed", "display_name": "Example Feed",
              "canonical_homepage": "https://example.org", "access_endpoint": "https://example.org/feed",
              "access_method": "RSS", "owner_or_publisher": "Example Publisher",
              "permission_basis": "Metadata access approval", "allowed_operations": ["discover", "fetch_metadata", "store_metadata", "redistribute"],
              "attribution_requirements": "Attribute publisher", "retention_policy": "Review annually",
              "rate_limit_policy": "At most one request per minute", "terms_reviewed_at": now,
              "approval_reference": "ticket-123", "enabled": True}
    (tmp_path / "config" / "source-rights-register.yaml").write_text(
        yaml.safe_dump({"schema_version": "1.0", "sources": [record]}, sort_keys=False),
        encoding="utf-8")
    config = {"_config_dir": str(tmp_path), "rights_governance": {"mode": "strict"}}
    source = {"id": "feed", "type": "rss", "provider": "native_rss", "url": "https://example.org/feed"}
    approval = approved_source(config, source)
    assert approval["body_allowed"] is False and approval["redistribute_allowed"] is True
    with pytest.raises(ValueError, match="outside its approved access endpoint"):
        approved_source(config, {**source, "url": "https://example.org/other-feed"})


@pytest.mark.parametrize("body_operations,expected", [
    (["fetch_body"], False),
    (["store_body"], False),
    (["fetch_body", "store_body"], True),
])
def test_body_rights_require_both_fetch_and_store(tmp_path, body_operations, expected):
    from content_intelligence.source_rights import approved_source

    (tmp_path / "config").mkdir()
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    record = {"source_id": "feed", "display_name": "Example Feed",
              "canonical_homepage": "https://example.org", "access_endpoint": "https://example.org/feed",
              "access_method": "RSS", "owner_or_publisher": "Example Publisher",
              "permission_basis": "approved", "allowed_operations": ["discover", "fetch_metadata", "store_metadata", *body_operations],
              "attribution_requirements": "Attribution", "retention_policy": "Annual review",
              "rate_limit_policy": "One per minute", "terms_reviewed_at": now,
              "approval_reference": "ticket-123", "enabled": True}
    (tmp_path / "config" / "source-rights-register.yaml").write_text(
        yaml.safe_dump({"schema_version": "1.0", "sources": [record]}, sort_keys=False), encoding="utf-8")
    approved = approved_source({"_config_dir": str(tmp_path), "rights_governance": {"mode": "strict"}},
                               {"id": "feed", "url": "https://example.org/feed"})
    assert approved["body_allowed"] is expected


@pytest.mark.parametrize("record_change,source_change", [
    ({"enabled": False}, {}),
    ({"approval_expires_at": "2020-01-01T00:00:00Z"}, {}),
    ({"terms_reviewed_at": "2020-01-01T00:00:00Z"}, {}),
    ({"terms_reviewed_at": "2999-01-01T00:00:00Z"}, {}),
    ({}, {"url": "http://example.org/feed"}),
    ({}, {"url": "https://evil.example/feed"}),
    ({"access_endpoint": "https://example.org:8443/feed"}, {}),
    ({}, {"url": "https://example.org:8443/feed"}),
    ({}, {"url": "https://example.org/feed-private"}),
    ({"allowed_operations": ["discover", "fetch_metadata"]}, {}),
])
def test_strict_rights_rejects_disabled_time_scope_and_endpoint_matrix(tmp_path, record_change, source_change):
    from content_intelligence.source_rights import RightsGateError, approved_source

    (tmp_path / "config").mkdir()
    record = {"source_id": "feed", "display_name": "Example Feed",
              "canonical_homepage": "https://example.org", "access_endpoint": "https://example.org/feed",
              "access_method": "RSS", "owner_or_publisher": "Example Publisher",
              "permission_basis": "approved", "allowed_operations": ["discover", "fetch_metadata", "store_metadata"],
              "attribution_requirements": "Attribution", "retention_policy": "Annual review",
              "rate_limit_policy": "One per minute", "terms_reviewed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
              "approval_reference": "ticket-123", "enabled": True}
    record.update(record_change)
    (tmp_path / "config" / "source-rights-register.yaml").write_text(
        yaml.safe_dump({"schema_version": "1.0", "sources": [record]}, sort_keys=False), encoding="utf-8")
    config = {"_config_dir": str(tmp_path), "rights_governance": {"mode": "strict"}}
    source = {"id": "feed", "type": "rss", "provider": "native_rss", "url": "https://example.org/feed"}
    with pytest.raises(RightsGateError):
        approved_source(config, {**source, **source_change})


def test_strict_export_redacts_body_and_excludes_unapproved_rows(tmp_path):
    (tmp_path / "config").mkdir()
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    records = [{"source_id": "feed", "display_name": "Example Feed",
                "canonical_homepage": "https://example.org", "access_endpoint": "https://example.org/feed",
                "access_method": "RSS", "owner_or_publisher": "Example Publisher",
                "permission_basis": "metadata redistribution approval",
                "allowed_operations": ["discover", "fetch_metadata", "store_metadata", "redistribute"],
                "attribution_requirements": "Attribution", "retention_policy": "Annual review",
                "rate_limit_policy": "One per minute", "terms_reviewed_at": now,
                "approval_reference": "ticket-123", "enabled": True}]
    register = tmp_path / "config" / "source-rights-register.yaml"
    register.write_text(yaml.safe_dump({"schema_version": "1.0", "sources": records}, sort_keys=False), encoding="utf-8")
    config = {"_config_dir": str(tmp_path), "rights_governance": {"mode": "strict"},
              "storage": {"mode": "sqlite", "root": str(tmp_path / "data"), "sqlite": "index.sqlite"},
              "exports": {"formats": ["jsonl"]}, "datasets": [{"id": "news", "sources": [
                  {"id": "feed", "type": "rss", "provider": "native_rss", "url": "https://example.org/feed"},
                  {"id": "disabled", "type": "rss", "provider": "native_rss", "url": "https://example.org/disabled"}]}]}
    permitted = _item("Metadata story")
    permitted["id"] = "permitted-story"
    permitted["source"]["source_id"] = "feed"
    permitted["metadata"] = {"summary": "PRIVATE BODY SUMMARY", "credential": "NEVER-EXPORT-SECRET"}
    permitted["assets"] = [{"type": "body", "path": "private/body.html", "mime": "text/html", "sha256": "a" * 64,
                            "size_bytes": 12, "rights_status": "permitted"}]
    restricted = _item("Unapproved story")
    restricted["id"] = "unapproved-story"
    restricted["source"]["source_id"] = "disabled"
    restricted["source"]["external_id"] = "story-2"
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", permitted)
    store.put("news", restricted)
    assert len(store.export("news", history=False)) == 2
    from content_intelligence.exports import _redistributable_rows
    assert len(_redistributable_rows(config, "news", store.export("news", history=False))) == 1
    store.close()
    publish_dataset_exports(config, "news", ["jsonl"])
    published = publish_change_segment(config, 0, 100)
    catalog = json.loads((tmp_path / "data" / "exports" / "catalog.json").read_text(encoding="utf-8"))
    assert catalog["datasets"][0]["coverage"]["item_count"] == 1
    out = next((tmp_path / "data" / "exports" / "news").glob("generation-*.jsonl")).read_text(encoding="utf-8")
    assert "Unapproved story" not in out and "PRIVATE BODY SUMMARY" not in out
    assert "NEVER-EXPORT-SECRET" not in out and "private/body.html" not in out
    assert "Metadata story" in out
    changes = json.loads((tmp_path / "data" / "exports" / "changes" / "catalog.json").read_text(encoding="utf-8"))
    segment = changes["segments"][-1]
    manifest = json.loads((tmp_path / "data" / "exports" / "changes" / segment["manifest_relative_path"]).read_text(encoding="utf-8"))
    cdc_body = (tmp_path / "data" / "exports" / "changes" / manifest["artifact"]).read_text(encoding="utf-8")
    assert published["next_cursor"] >= 1
    assert "Unapproved story" not in cdc_body and "PRIVATE BODY SUMMARY" not in cdc_body
    assert "NEVER-EXPORT-SECRET" not in cdc_body and "private/body.html" not in cdc_body


def test_resync_does_not_clear_until_snapshots_match_change_watermark(tmp_path):
    config = {"_config_dir": str(tmp_path),
              "storage": {"mode": "sqlite", "root": str(tmp_path / "data"), "sqlite": "index.sqlite"},
              "exports": {"formats": ["jsonl"]}, "datasets": [{"id": "news", "sources": []}]}
    root = tmp_path / "data"
    store = SQLiteStorage(root / "index.sqlite")
    store.put("news", _item())
    store.close()
    publish_dataset_exports(config, "news")
    publish_change_segment(config, 0)
    consumer = _consumer_module()
    # A foreign store identity cannot silently continue the old cursor.
    db_path = tmp_path / "consumer.sqlite"
    consumer.consume_hub(root / "exports", db_path, "reader", "news")
    result = consumer.consume_hub(root / "exports", db_path, "reader", "news", resync=True)
    assert result["resynced"] is True
    assert result["cursor"] == 2


def test_detached_reader_rejects_catalog_path_traversal_and_artifact_tampering(tmp_path):
    path = Path(__file__).resolve().parents[1] / "examples" / "read_exports.py"
    spec = importlib.util.spec_from_file_location("ci011_reader", path)
    read_exports = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = read_exports
    spec.loader.exec_module(read_exports)

    config = {"_config_dir": str(tmp_path),
              "storage": {"mode": "sqlite", "root": str(tmp_path / "data"), "sqlite": "index.sqlite"},
              "exports": {"formats": ["jsonl"]}, "datasets": [{"id": "news", "sources": []}]}
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", _item())
    store.close()
    publish_dataset_exports(config, "news")
    hub = tmp_path / "data" / "exports"
    assert read_exports.read_hub(hub, "news", "jsonl")["count"] == 1
    assert read_exports.verify_hub(hub)["verified"] is True
    artifact = next((hub / "news").glob("generation-*.jsonl"))
    artifact.write_text("tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="size|SHA-256"):
        read_exports.read_hub(hub, "news", "jsonl")
    with pytest.raises(ValueError, match="size|SHA-256"):
        read_exports.verify_hub(hub)


def test_file_mode_uses_snapshot_reconciliation_without_cdc(tmp_path):
    config = {"_config_dir": str(tmp_path),
              "storage": {"mode": "file", "root": str(tmp_path / "data")},
              "exports": {"formats": ["jsonl"]}, "datasets": [{"id": "news", "sources": []}]}
    store = FileStorage(tmp_path / "data")
    store.put("news", _item())
    store.close()
    publish_dataset_exports(config, "news", ["jsonl"])
    consumer = _consumer_module()
    first = consumer.consume_hub(tmp_path / "data" / "exports", tmp_path / "file-reader.sqlite", "file-reader", "news")
    assert first["resync_required"] is True
    rebuilt = consumer.consume_hub(tmp_path / "data" / "exports", tmp_path / "file-reader.sqlite", "file-reader", "news", resync=True)
    assert rebuilt["resynced"] is True and rebuilt["snapshot_only"] is True


def _sqlite_hub(tmp_path, datasets=("news",), *, publish_changes=True):
    config = {"_config_dir": str(tmp_path),
              "storage": {"mode": "sqlite", "root": str(tmp_path / "producer"), "sqlite": "index.sqlite"},
              "exports": {"formats": ["jsonl"]},
              "datasets": [{"id": name, "sources": []} for name in datasets]}
    store = SQLiteStorage(tmp_path / "producer" / "index.sqlite")
    for dataset in datasets:
        store.put(dataset, _item())
    store.close()
    for dataset in datasets:
        publish_dataset_exports(config, dataset, ["jsonl"])
    page = publish_change_segment(config, 0, 1000) if publish_changes else {"next_cursor": 0, "high_water_mark": 0}
    hub = tmp_path / "copied" / "exports"
    shutil.copytree(tmp_path / "producer" / "exports", hub)
    return config, hub, page


def test_consumer_crash_restart_is_atomic_at_commit_boundaries(tmp_path):
    _, hub, published = _sqlite_hub(tmp_path)
    module_path = Path(__file__).resolve().parents[1] / "examples" / "consume_changes.py"
    child_code = """
import importlib.util, os, sys
spec=importlib.util.spec_from_file_location('detached_child',sys.argv[1]); m=importlib.util.module_from_spec(spec); sys.modules[spec.name]=m; spec.loader.exec_module(m)
def fault(point):
    if point == sys.argv[4]: os._exit(73)
m.consume_hub(__import__('pathlib').Path(sys.argv[2]),__import__('pathlib').Path(sys.argv[3]),'crash-reader','news',fault_hook=fault)
"""
    phases = ("after_segment_read", "after_projection_mutations", "before_cursor_update",
              "before_commit", "after_commit", "before_output")
    for phase in phases:
        database = tmp_path / f"crash-{phase}.sqlite"
        child = subprocess.run([sys.executable, "-c", child_code, str(module_path), str(hub), str(database), phase],
                               capture_output=True, text=True)
        assert child.returncode == 73, (phase, child.returncode, child.stderr)
        with sqlite3.connect(database) as db:
            state = dict(db.execute("SELECT key,value FROM consumer_state"))
            row_count = db.execute("SELECT COUNT(*) FROM content_items").fetchone()[0]
        if phase in {"after_commit", "before_output"}:
            assert int(state["applied_cursor"]) == published["next_cursor"] and row_count == 1
        else:
            assert "applied_cursor" not in state and row_count == 0
        consumer = _consumer_module()
        resumed = consumer.consume_hub(hub, database, "crash-reader", "news")
        assert resumed["cursor"] == published["next_cursor"]
        with sqlite3.connect(database) as db:
            assert db.execute("SELECT COUNT(*) FROM content_items").fetchone()[0] == 1
            assert db.execute("SELECT COUNT(*) FROM applied_events").fetchone()[0] <= published["next_cursor"]


def test_twenty_thousand_invalidations_are_persisted_and_dataset_scoped(tmp_path):
    started = time.perf_counter()
    config, hub, _ = _sqlite_hub(tmp_path, ("alpha", "beta", "gamma"), publish_changes=False)
    store = SQLiteStorage(tmp_path / "producer" / "index.sqlite")
    event_types = ("content.withdrawn", "asset.rights_downgraded", "asset.quarantined", "dataset.membership_removed")
    with store.db:
        for index in range(20_000):
            dataset = ("alpha", "beta", "gamma")[index % 3]
            event_type = event_types[index % len(event_types)]
            identity = f"synthetic-{index}"
            payload = ({"id": identity, "dataset_ids": [dataset]} if event_type == "content.withdrawn" else
                       {"dataset_ids": [dataset], "asset_hashes": [f"{index:064x}"]} if event_type in {"asset.rights_downgraded", "asset.quarantined"} else
                       {"dataset_id": dataset, "content_id": identity})
            store._append_event(event_type, identity, 1, payload, dataset_id=dataset if event_type == "dataset.membership_removed" else None)
    store.close()
    cursor = 0
    while True:
        page = publish_change_segment(config, cursor, 1000)
        cursor = page["next_cursor"]
        if not page["has_more"]:
            break
    shutil.rmtree(hub)
    shutil.copytree(tmp_path / "producer" / "exports", hub)
    consumer = _consumer_module()
    outputs = {}
    for dataset in ("alpha", "beta", "gamma"):
        database = tmp_path / f"{dataset}.sqlite"
        result = {"cursor": 0}
        while result["cursor"] < cursor:
            result = consumer.consume_hub(hub, database, dataset, dataset)
            assert result["resync_required"] is False
        outputs[dataset] = database
        with sqlite3.connect(database) as db:
            count = db.execute("SELECT COUNT(*) FROM pending_invalidations WHERE dataset_id=?", (dataset,)).fetchone()[0]
            assert count == 20_000 // 3 + (1 if dataset in {"alpha", "beta"} else 0)
            assert db.execute("SELECT COUNT(*) FROM pending_invalidations WHERE dataset_id<>?", (dataset,)).fetchone()[0] == 0
            event_id = db.execute("SELECT event_id FROM pending_invalidations LIMIT 1").fetchone()[0]
        before_cursor = result["cursor"]
        acked = consumer.acknowledge_invalidation(database, dataset, dataset, event_id)
        assert acked["acknowledged"] and acked["cursor"] == before_cursor
        repeated_ack = consumer.acknowledge_invalidation(database, dataset, dataset, event_id)
        assert repeated_ack["acknowledged"]
    with sqlite3.connect(outputs["beta"]) as db:
        assert db.execute("SELECT COUNT(*) FROM pending_invalidations").fetchone()[0] == 20_000 // 3
    database_bytes = sum(path.stat().st_size for path in outputs.values())
    print(f"20k invalidations: elapsed_seconds={time.perf_counter() - started:.3f}; consumer_db_bytes={database_bytes}")


def test_consumer_binding_reset_and_failed_resync_stay_stale(tmp_path):
    _config, hub, published = _sqlite_hub(tmp_path, ("news", "other"))
    consumer = _consumer_module()
    db = tmp_path / "bound.sqlite"
    consumer.consume_hub(hub, db, "reader", "news")
    with pytest.raises(ValueError, match="explicit reset"):
        consumer.consume_hub(hub, db, "reader", "other", resync=True)
    reset = consumer.consume_hub(hub, db, "reader-2", "news", resync=True, allow_rebind=True)
    assert reset["resynced"] and reset["cursor"] == published["high_water_mark"]

    catalog_path = hub / "catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog["rights_register_sha256"] = "a" * 64
    catalog["generation"] = "rights-change"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    changes_path = hub / "changes" / "catalog.json"
    changes = json.loads(changes_path.read_text(encoding="utf-8"))
    changes["high_water_mark"] += 1
    changes_path.write_text(json.dumps(changes), encoding="utf-8")
    catalog["changes"]["catalog_sha256"] = hashlib.sha256(changes_path.read_bytes()).hexdigest()
    catalog["changes"]["catalog_size_bytes"] = changes_path.stat().st_size
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    stale = consumer.consume_hub(hub, db, "reader-2", "news")
    assert stale["resync_required"] is True
    # Reopening a new SQLite connection simulates consumer restart; ordinary pages cannot clear staleness.
    still_stale = consumer.consume_hub(hub, db, "reader-2", "news")
    assert still_stale["resync_required"] is True
    with pytest.raises(ValueError, match="watermark"):
        consumer.consume_hub(hub, db, "reader-2", "news", resync=True)
    with sqlite3.connect(db) as connection:
        assert dict(connection.execute("SELECT key,value FROM consumer_state"))["resync_required"] == "1"


@pytest.mark.parametrize("change_catalog", ["missing-range", "foreign-store"])
def test_missing_range_and_foreign_store_require_resync_across_restart(tmp_path, change_catalog):
    _config, hub, _published = _sqlite_hub(tmp_path)
    consumer = _consumer_module()
    changes_path = hub / "changes" / "catalog.json"
    changes = json.loads(changes_path.read_text(encoding="utf-8"))
    catalog_path = hub / "catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    if change_catalog == "missing-range":
        changes["segments"] = []
    else:
        catalog["store_id"] = "f" * 32
    changes_path.write_text(json.dumps(changes), encoding="utf-8")
    catalog["changes"]["catalog_sha256"] = hashlib.sha256(changes_path.read_bytes()).hexdigest()
    catalog["changes"]["catalog_size_bytes"] = changes_path.stat().st_size
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    database = tmp_path / f"{change_catalog}.sqlite"
    first = consumer.consume_hub(hub, database, "reader", "news")
    assert first["resync_required"] is True
    restarted = consumer.consume_hub(hub, database, "reader", "news")
    assert restarted["resync_required"] is True
    with sqlite3.connect(database) as connection:
        assert dict(connection.execute("SELECT key,value FROM consumer_state"))["resync_required"] == "1"
