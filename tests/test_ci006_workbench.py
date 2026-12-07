import json

from content_intelligence.runner import cancel_queued
from content_intelligence.services import enqueue_collection, query_items
from content_intelligence.storage import FileStorage, HybridStorage, SQLiteStorage, _atomic_json


def _record(identity):
    return {"schema_version": "1.0", "id": identity, "revision": 1, "type": "article",
            "title": f"Story {identity}", "source": {"provider": "native_rss", "id": "feed",
            "url": "https://example.org/story", "published_at": None}, "fetched_at": "2026-12-05T00:00:00Z",
            "rights": {"status": "unknown"}, "assets": [], "status": "metadata_only", "metadata": {}}


def test_file_and_sqlite_count_and_pagination_for_ten_thousand_rows(tmp_path):
    file_root = tmp_path / "files"
    file_store = FileStorage(file_root)
    records = {f"id-{index:05d}": {"revision": 1, "content_hash": "fixture", "last_seen": "2026-12-05T00:00:00Z"}
               for index in range(10_000)}
    file_store._commit_catalog({"datasets": {"news": records}})
    for identity in list(records)[:120]:
        _atomic_json(file_store._item_path("news", identity, 1), _record(identity))

    sqlite = SQLiteStorage(tmp_path / "sqlite" / "index.sqlite")
    rows = []
    memberships = []
    for index in range(10_000):
        identity = f"id-{index:05d}"
        rows.append((identity, 1, "fixture", json.dumps(_record(identity)), "2026-12-05T00:00:00Z"))
        memberships.append(("news", identity))
    with sqlite.db:
        sqlite.db.executemany("INSERT INTO items(identity,revision,content_hash,payload,last_seen) VALUES(?,?,?,?,?)", rows)
        sqlite.db.executemany("INSERT INTO dataset_items(dataset,identity) VALUES(?,?)", memberships)

    config_file = {"_config_dir": str(tmp_path), "storage": {"mode": "file", "root": "files"}, "datasets": []}
    file_page = query_items(config_file, "news", limit=50, offset=50)
    assert file_page["total"] == 10_000
    assert [row["id"] for row in file_page["items"]] == [f"id-{i:05d}" for i in range(50, 100)]
    sqlite_config = {**config_file, "storage": {"mode": "sqlite", "root": "sqlite", "sqlite": "index.sqlite"}}
    sql_page = query_items(sqlite_config, "news", limit=50, offset=50)
    assert sql_page == file_page
    hybrid = HybridStorage(tmp_path / "hybrid")
    with hybrid.index.db:
        hybrid.index.db.executemany("INSERT INTO items(identity,revision,content_hash,payload,last_seen) VALUES(?,?,?,?,?)", rows)
        hybrid.index.db.executemany("INSERT INTO dataset_items(dataset,identity) VALUES(?,?)", memberships)
    hybrid_config = {**config_file, "storage": {"mode": "hybrid", "root": "hybrid", "sqlite": "index.sqlite"}}
    assert query_items(hybrid_config, "news", limit=50, offset=50) == sql_page
    file_store.close(); sqlite.close(); hybrid.close()


def test_manual_request_is_idempotent_and_cancel_only_works_while_queued(tmp_path):
    config = {"_config_dir": str(tmp_path), "storage": {"mode": "file", "root": "data"},
              "datasets": [{"id": "news", "sources": [{"id": "feed", "type": "rss", "provider": "native_rss", "url": "https://example.org/feed.xml"}]}]}
    first = enqueue_collection(config, "news", "feed", "request-1")
    duplicate = enqueue_collection(config, "news", "feed", "request-1")
    assert first["request_id"] == duplicate["request_id"]
    assert duplicate["duplicate"] is True
    assert first["delivery"] == "pending_offline"
    assert cancel_queued(config, "request-1") is True
    assert cancel_queued(config, "request-1") is False


def test_local_web_requires_loopback_host_and_csrf_and_saves_with_etag(tmp_path):
    import pytest
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    import yaml
    from content_intelligence.web import create_app

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"schema_version": "1.0", "storage": {"mode": "file", "root": "data"},
        "providers": {}, "datasets": [{"id": "news", "sources": [], "x-owner-note": "keep"}]}), encoding="utf-8")
    client = TestClient(create_app(config_path))
    assert client.get("/", headers={"Host": "localhost"}).status_code == 200
    blocked = client.get("/api/v1/datasets", headers={"Host": "example.com"})
    assert blocked.status_code == 400
    csrf = client.get("/api/v1/csrf", headers={"Host": "localhost"}).json()["token"]
    etag = client.get("/api/v1/sources", headers={"Host": "localhost"}).json()["etag"]
    denied = client.post("/api/v1/datasets", headers={"Host": "localhost"}, json={"id": "news"})
    assert denied.status_code == 403
    wrong_origin = client.post("/api/v1/datasets", headers={"Host": "localhost", "Origin": "http://evil.test", "X-CSRF-Token": csrf, "If-Match": etag}, json={"id": "news"})
    assert wrong_origin.status_code == 403
    created = client.post("/api/v1/datasets", headers={"Host": "localhost", "Origin": "http://localhost", "X-CSRF-Token": csrf, "If-Match": etag}, json={"id": "other"})
    assert created.status_code == 200
    queued = client.post("/api/v1/jobs", headers={"Host": "localhost", "X-CSRF-Token": csrf}, json={"dataset": "news"})
    assert queued.status_code == 202
    assert queued.json()["delivery"] == "pending_offline"
    fresh = client.get("/api/v1/sources", headers={"Host": "localhost"}).json()["etag"]
    source = {"id": "feed", "type": "rss", "provider": "native_rss", "url": "https://example.org/feed.xml", "x-source-note": "retain", "x-api_key": "must-not-render"}
    added = client.post("/api/v1/sources", headers={"Host": "localhost", "X-CSRF-Token": csrf, "If-Match": fresh}, json={"dataset": "news", **source})
    assert added.status_code == 200
    visible_source = client.get("/api/v1/sources", headers={"Host": "localhost"}).json()["items"][0]
    assert "x-api_key" not in visible_source
    stale = client.post("/api/v1/datasets", headers={"Host": "localhost", "X-CSRF-Token": csrf, "If-Match": fresh}, json={"id": "other"})
    assert stale.status_code == 409
    fresh = client.get("/api/v1/sources", headers={"Host": "localhost"}).json()["etag"]
    edited = client.patch("/api/v1/sources/feed?dataset=news", headers={"Host": "localhost", "X-CSRF-Token": csrf, "If-Match": fresh}, json={"enabled": False})
    assert edited.status_code == 200
    assert config_path.with_suffix(".yaml.bak").is_file()
    assert client.get("/api/v1/sources", headers={"Host": "localhost"}).json()["items"][0]["enabled"] is False
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["datasets"][0]["x-owner-note"] == "keep"
    assert saved["datasets"][0]["sources"][0]["x-source-note"] == "retain"
    assert saved["datasets"][0]["sources"][0]["x-api_key"] == "must-not-render"


def test_web_authenticated_proxy_mode_uses_exact_host_and_secure_csrf_cookie(tmp_path):
    import pytest
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    import yaml
    from content_intelligence.web import create_app

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"schema_version": "1.0",
        "storage": {"mode": "file", "root": "data"}, "providers": {},
        "datasets": [{"id": "news", "sources": []}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="exact DNS hostnames"):
        create_app(config_path, allowed_hosts=["*"])
    client = TestClient(create_app(config_path, allowed_hosts=["content.mizhike.com"], secure_cookies=True),
                        base_url="https://content.mizhike.com")
    response = client.get("/api/v1/csrf")
    assert response.status_code == 200
    assert "secure" in response.headers["set-cookie"].lower()
    assert client.get("/", headers={"Host": "content.mizhike.com"}).status_code == 200
    assert client.get("/", headers={"Host": "other.mizhike.com"}).status_code == 400
