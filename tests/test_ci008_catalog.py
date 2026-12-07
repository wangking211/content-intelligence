import json

import pytest
import yaml

from content_intelligence.source_catalog import (
    CatalogError, add_templates, catalog_view, load_catalog,
)
from content_intelligence.services import config_etag


def _config(path):
    value = {"schema_version": "1.0", "storage": {"mode": "file", "root": "data"},
             "providers": {}, "datasets": [{"id": "news", "sources": [], "owner-note": "keep"}]}
    path.write_text(yaml.safe_dump(value, sort_keys=False), encoding="utf-8")
    return value


def test_catalog_contains_versioned_inert_categories_and_only_verified_sources_are_importable():
    catalog = load_catalog()
    assert {item["category"] for item in catalog["templates"]} == {
        "news", "research", "video", "podcast", "open_source", "enterprise_blog"}
    config = {"datasets": []}
    view = catalog_view(config)
    assert len(view["items"]) == len(catalog["templates"]) >= 20
    assert all(item["default_enabled"] is False for item in view["items"])
    assert all(item["rights_status"] == "unknown" for item in view["items"])
    assert all(item["availability"] == "needs_configuration"
               for item in view["items"] if item["status"] == "candidate")
    assert all(item["availability"] == "ready"
               for item in view["items"] if item["status"] == "verified")


def test_catalog_import_is_disabled_idempotent_and_preserves_manual_edits(tmp_path):
    path = tmp_path / "config.yaml"
    original = _config(path)
    result = add_templates(str(path), "news", ["arxiv-cs-ai-rss"], config_etag(path))
    assert result["added"] == ["arxiv-cs-ai-rss"]
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    source = saved["datasets"][0]["sources"][0]
    assert source["id"] == "arxiv-cs-ai-rss"
    assert source["enabled"] is False
    assert source["rights_status"] == "unknown"
    assert source["catalog_template_version"] == "1.0.0"
    assert saved["datasets"][0]["owner-note"] == original["datasets"][0]["owner-note"]

    source["title"] = "Operator edited title"
    path.write_text(yaml.safe_dump(saved, sort_keys=False), encoding="utf-8")
    repeated = add_templates(str(path), "news", ["arxiv-cs-ai-rss"], config_etag(path))
    assert repeated["added"] == []
    assert repeated["skipped"] == [{"template_id": "arxiv-cs-ai-rss", "reason": "already_installed"}]
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["datasets"][0]["sources"][0]["title"] == "Operator edited title"


def test_catalog_batch_conflict_is_atomic_and_unconfigured_template_is_rejected(tmp_path):
    path = tmp_path / "config.yaml"
    value = _config(path)
    value["datasets"][0]["sources"] = [{"id": "operator-feed", "type": "rss", "provider": "native_rss",
        "url": "https://rss.arxiv.org/rss/cs.AI", "enabled": True}]
    path.write_text(yaml.safe_dump(value, sort_keys=False), encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(CatalogError, match="IMPORT_CONFLICT"):
        add_templates(str(path), "news", ["arxiv-cs-ai-rss", "hacker-news-rss"], config_etag(path))
    assert path.read_bytes() == before
    with pytest.raises(CatalogError, match="IMPORT_CONFLICT"):
        add_templates(str(path), "news", ["video-channel-configure"], config_etag(path))
    assert path.read_bytes() == before


def test_catalog_cli_list_does_not_require_web_extra(capsys, tmp_path, monkeypatch):
    from content_intelligence.cli import main

    monkeypatch.chdir(tmp_path)
    assert main(["catalog", "list", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert len(result["items"]) == len(load_catalog()["templates"]) >= 20
    assert main(["catalog", "add", "--config", "missing.yaml", "--dataset", "news",
                 "--template", "arxiv-cs-ai-rss"]) == 2


def test_catalog_cli_add_is_idempotent_and_targets_named_dataset(capsys, tmp_path):
    from content_intelligence.cli import main

    path = tmp_path / "config.yaml"
    _config(path)
    args = ["catalog", "add", "--config", str(path), "--dataset", "news",
            "--template", "arxiv-cs-ai-rss"]
    assert main(args) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["added"] == ["arxiv-cs-ai-rss"]
    assert main(args) == 0
    repeated = json.loads(capsys.readouterr().out)
    assert repeated["added"] == []
    assert repeated["skipped"][0]["reason"] == "already_installed"


def test_catalog_web_filters_and_import_require_current_etag(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from content_intelligence.web import create_app

    path = tmp_path / "config.yaml"
    _config(path)
    client = TestClient(create_app(path))
    headers = {"Host": "localhost"}
    response = client.get("/api/v1/catalog?category=research&availability=ready", headers=headers)
    assert response.status_code == 200
    assert [item["template_id"] for item in response.json()["items"]] == ["arxiv-cs-ai-rss"]
    csrf = client.get("/api/v1/csrf", headers=headers).json()["token"]
    etag = response.json()["etag"]
    common = {**headers, "X-CSRF-Token": csrf, "Origin": "http://localhost"}
    stale = client.post("/api/v1/catalog/import", headers={**common, "If-Match": "stale"},
                        json={"dataset": "news", "template_ids": ["arxiv-cs-ai-rss"]})
    assert stale.status_code == 409
    imported = client.post("/api/v1/catalog/import", headers={**common, "If-Match": etag},
                           json={"dataset": "news", "template_ids": ["arxiv-cs-ai-rss"]})
    assert imported.status_code == 200
    assert imported.json()["added"] == ["arxiv-cs-ai-rss"]
    fresh_etag = imported.json()["saved_etag"]
    immutable = client.patch("/api/v1/sources/arxiv-cs-ai-rss?dataset=news",
        headers={**common, "If-Match": fresh_etag}, json={"id": "renamed"})
    assert immutable.status_code == 422
    conflict = client.post("/api/v1/catalog/import", headers={**common, "If-Match": fresh_etag},
        json={"dataset": "news", "template_ids": ["arxiv-cs-ai-rss", "hacker-news-rss"]})
    assert conflict.status_code == 409
    assert conflict.json()["conflicts"] == [{"template_id": "hacker-news-rss", "reason": "needs_configuration"}]
    repeated = client.post("/api/v1/catalog/import", headers={**common, "If-Match": fresh_etag},
        json={"dataset": "news", "template_ids": ["arxiv-cs-ai-rss"]})
    assert repeated.status_code == 200
    assert repeated.json()["skipped"] == [{"template_id": "arxiv-cs-ai-rss", "reason": "already_installed"}]


def test_item_library_sort_and_source_filter_keep_pagination_order(tmp_path):
    from content_intelligence.services import query_items
    from content_intelligence.storage import FileStorage

    config = {"_config_dir": str(tmp_path), "storage": {"mode": "file", "root": "data"}, "datasets": []}
    store = FileStorage(tmp_path / "data")
    for identity, source_id, published, fetched in [
        ("old", "feed-a", "2026-01-01T00:00:00Z", "2026-12-05T00:00:00Z"),
        ("new", "feed-a", "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"),
        ("other", "feed-b", "2026-11-01T00:00:00Z", "2026-12-04T00:00:00Z"),
    ]:
        store.put("news", {"schema_version": "1.0", "id": identity, "revision": 1,
            "type": "article", "title": identity,
            "source": {"provider": "native_rss", "source_id": source_id,
                       "platform": "example.org", "external_id": identity,
                       "url": f"https://example.org/{identity}", "published_at": published},
            "fetched_at": fetched, "rights": {"status": "unknown"}, "assets": [],
            "tags": [], "status": "metadata_only", "metadata": {}})
    store.close()
    published = query_items(config, "news", limit=2, sort_by="published_at")
    assert [item["source"]["external_id"] for item in published["items"]] == ["new", "other"]
    collected = query_items(config, "news", limit=1, offset=1, sort_by="fetched_at", source_id="feed-a")
    assert [item["source"]["external_id"] for item in collected["items"]] == ["new"]
    assert collected["total"] == 2


def test_content_preview_requires_item_and_asset_permissions(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from content_intelligence.storage import FileStorage
    from content_intelligence.web import create_app

    path = tmp_path / "config.yaml"
    config = _config(path)
    config["datasets"][0]["sources"] = []
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    store = FileStorage(tmp_path / "data")
    for identity, rights, content in [("permitted", {"status": "permitted", "permission_basis": "fixture grant"}, "Licensed text <script>must remain text</script>"),
                                      ("unknown", {"status": "unknown"}, None)]:
        store.put("news", {"schema_version": "1.0", "id": identity, "revision": 1,
            "type": "article", "title": identity,
            "source": {"provider": "native_rss", "source_id": "feed", "platform": "example.org",
                       "external_id": identity, "url": f"https://example.org/{identity}", "published_at": None},
            "fetched_at": "2026-12-05T00:00:00Z", "rights": rights, "assets": [], "tags": [],
            "status": "processed" if rights["status"] == "permitted" else "metadata_only",
            **({"content_text": content} if content is not None else {}), "metadata": {}})
    store.close()
    rows = FileStorage(tmp_path / "data").query("news", limit=10)
    by_external = {row["source"]["external_id"]: row["id"] for row in rows}
    client = TestClient(create_app(path))
    allowed = client.get(f"/api/v1/items/{by_external['permitted']}/preview?dataset=news&revision=1", headers={"Host": "localhost"})
    assert allowed.status_code == 200
    assert "<script>" in allowed.json()["text"]
    denied = client.get(f"/api/v1/items/{by_external['unknown']}/preview?dataset=news&revision=1", headers={"Host": "localhost"})
    assert denied.status_code == 403
