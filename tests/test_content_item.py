import hashlib

from content_intelligence.content_item import content_revision_hash, validate_content_item


def sample_item():
    return {
        "schema_version": "1.0", "id": "rss-example-1", "revision": 1,
        "type": "article", "title": "Example article",
        "source": {"provider": "native_rss", "url": "https://example.org/post/1", "published_at": None},
        "fetched_at": "2026-12-04T01:00:00Z", "rights": {"status": "unknown"},
        "assets": [], "status": "metadata_only", "metadata": {}, "tags": [],
    }


def test_accepts_metadata_only_article_and_unknown_rights():
    assert validate_content_item(sample_item()) == []


def test_accepts_video_without_fabricating_subtitles():
    item = sample_item()
    item["type"] = "video"
    assert validate_content_item(item) == []


def test_rejects_invalid_uri_and_naive_timestamp():
    item = sample_item()
    item["source"]["url"] = "not a url"
    item["fetched_at"] = "2026-12-04T01:00:00"
    errors = validate_content_item(item)
    assert any("source.url" in error for error in errors)
    assert any("fetched_at" in error for error in errors)


def test_asset_hash_size_and_path_are_checked(tmp_path):
    content = b"authorized excerpt"
    (tmp_path / "excerpt.txt").write_bytes(content)
    item = sample_item()
    item["assets"] = [{"type": "text", "path": "excerpt.txt", "mime": "text/plain",
                       "sha256": hashlib.sha256(content).hexdigest(), "size_bytes": len(content),
                       "rights_status": "permitted"}]
    assert validate_content_item(item, tmp_path) == []
    item["assets"][0]["path"] = "../excerpt.txt"
    assert any("safe relative path" in e for e in validate_content_item(item, tmp_path))


def test_revision_hash_is_canonical_and_revision_independent():
    item = sample_item()
    digest = content_revision_hash(item)
    item["revision"] = 9
    assert content_revision_hash(item) == digest
    item["title"] = "Changed"
    assert content_revision_hash(item) != digest


def test_rejects_invalid_rights_and_revision():
    item = sample_item()
    item["revision"] = 0
    item["rights"]["status"] = "assumed_ok"
    errors = validate_content_item(item)
    assert any("revision" in e for e in errors)
    assert any("rights.status" in e for e in errors)
