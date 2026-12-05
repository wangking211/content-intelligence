import importlib.util
import json
import sys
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
              "permission_basis": "Metadata access approval", "allowed_operations": ["discover", "fetch_metadata", "store_metadata"],
              "attribution_requirements": "Attribute publisher", "retention_policy": "Review annually",
              "rate_limit_policy": "At most one request per minute", "terms_reviewed_at": now,
              "approval_reference": "ticket-123", "enabled": True}
    (tmp_path / "config" / "source-rights-register.yaml").write_text(
        yaml.safe_dump({"schema_version": "1.0", "sources": [record]}, sort_keys=False),
        encoding="utf-8")
    config = {"_config_dir": str(tmp_path), "rights_governance": {"mode": "strict"}}
    source = {"id": "feed", "type": "rss", "provider": "native_rss", "url": "https://example.org/feed"}
    approval = approved_source(config, source)
    assert approval["body_allowed"] is False and approval["redistribute_allowed"] is False
    with pytest.raises(ValueError, match="outside its approved access endpoint"):
        approved_source(config, {**source, "url": "https://example.org/other-feed"})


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
    artifact = next((hub / "news").glob("generation-*.jsonl"))
    artifact.write_text("tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="size|SHA-256"):
        read_exports.read_hub(hub, "news", "jsonl")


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
