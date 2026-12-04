from content_intelligence.content_item import content_identity
from content_intelligence.storage import FileStorage, HybridStorage, SQLiteStorage, StorageError


def item(title="Story"):
    return {"schema_version": "1.0", "id": "source-id", "revision": 1, "type": "article",
            "title": title, "source": {"provider": "native_rss", "platform": "sample",
                       "external_id": "entry-1", "url": "https://example.org/story", "published_at": None},
            "fetched_at": "2026-12-04T01:00:00Z", "rights": {"status": "unknown"},
            "assets": [], "status": "metadata_only", "metadata": {}, "tags": []}


def test_storage_modes_are_idempotent_and_revise_on_semantic_change(tmp_path):
    constructors = [lambda: FileStorage(tmp_path / "file"),
                    lambda: SQLiteStorage(tmp_path / "sqlite" / "index.sqlite"),
                    lambda: HybridStorage(tmp_path / "hybrid")]
    for index, create in enumerate(constructors):
        store = create()
        assert store.put("news", item()) == "inserted"
        assert store.put("news", item().copy() | {"fetched_at": "2026-12-05T01:00:00Z"}) == "unchanged"
        assert store.put("news", item("Changed story")) == "updated"
        identity = content_identity(item())
        latest = store.get(identity)
        assert latest["revision"] == 2
        assert store.get(identity, 1)["revision"] == 1
        assert store.query("news", "article", 10)[0]["title"] == "Changed story"
        store.close()


def test_sqlite_shares_identity_across_datasets(tmp_path):
    store = SQLiteStorage(tmp_path / "index.sqlite")
    assert store.put("news", item()) == "inserted"
    assert store.put("featured", item()) == "unchanged"
    assert len(store.export("news")) == 1
    assert len(store.export("featured")) == 1
    store.close()


def test_single_writer_is_enforced(tmp_path):
    first = FileStorage(tmp_path)
    try:
        try:
            FileStorage(tmp_path)
        except StorageError:
            pass
        else:
            raise AssertionError("second writer should be refused")
    finally:
        first.close()
