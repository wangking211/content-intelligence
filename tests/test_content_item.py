import hashlib

from content_intelligence.content_item import (
    canonicalize_url, content_identity, content_revision_hash, normalize_utc_timestamp,
    validate_content_item,
)


def sample_item():
    return {
        "schema_version": "1.0", "id": "rss-example-1", "revision": 1,
        "type": "article", "title": "Example article",
        "source": {"provider": "native_rss", "platform": "example", "external_id": "entry-1",
                   "url": "https://example.org/post/1", "published_at": None},
        "fetched_at": "2026-12-04T01:00:00Z", "rights": {"status": "unknown"},
        "assets": [], "status": "metadata_only", "metadata": {"summary": "Summary"}, "tags": [],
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


def test_rejects_credentials_in_url_query():
    item = sample_item()
    item["source"]["url"] = "https://example.org/post?access_token=secret"
    assert any("credential query" in error for error in validate_content_item(item))


def test_asset_hash_size_and_path_are_checked(tmp_path):
    content = b"authorized excerpt"
    (tmp_path / "excerpt.txt").write_bytes(content)
    item = sample_item()
    item["assets"] = [{"type": "text", "path": "excerpt.txt", "mime": "text/plain",
                       "sha256": hashlib.sha256(content).hexdigest(), "size_bytes": len(content),
                       "rights_status": "permitted"}]
    assert validate_content_item(item, tmp_path) == []
    for bad_path in ("../excerpt.txt", "C:/secret", r"\\server\share", r"folder\file", "/absolute"):
        item["assets"][0]["path"] = bad_path
        assert any("safe relative" in e for e in validate_content_item(item))
    item["assets"][0]["path"] = "excerpt.txt"


def test_revision_hash_ignores_fetch_time_and_asset_location():
    item = sample_item()
    digest = content_revision_hash(item)
    item["revision"] = 9
    item["fetched_at"] = "2026-12-05T01:00:00Z"
    item["source"]["provider"] = "http"
    assert content_revision_hash(item) == digest
    item["title"] = "Changed"
    assert content_revision_hash(item) != digest


def test_identity_is_stable_across_provider_and_url_query_semantics():
    item = sample_item()
    identity = content_identity(item)
    item["source"]["provider"] = "http"
    assert content_identity(item) == identity
    item["source"].pop("platform")
    item["source"].pop("external_id")
    item["source"]["url"] = "HTTPS://Example.org:443/post/1?a=1#fragment"
    assert canonicalize_url(item["source"]["url"]) == "https://example.org/post/1?a=1"
    assert canonicalize_url("https://example.org/post/1?a=1") != canonicalize_url("https://example.org/post/1?a=2")


def test_normalizes_timestamp_to_utc_and_rejects_timezone_missing():
    assert normalize_utc_timestamp("2026-12-04T09:00:00+08:00") == "2026-12-04T01:00:00Z"
    assert normalize_utc_timestamp(None) is None
    try:
        normalize_utc_timestamp("2026-12-04T09:00:00")
    except ValueError:
        pass
    else:
        raise AssertionError("timezone-free timestamp must be rejected")


def test_rejects_invalid_rights_and_revision():
    item = sample_item()
    item["revision"] = 0
    item["rights"]["status"] = "assumed_ok"
    errors = validate_content_item(item)
    assert any("revision" in e for e in errors)
    assert any("rights.status" in e for e in errors)


def test_schema_copies_are_identical():
    from pathlib import Path
    assert (Path(__file__).parents[1] / "schema/content-item.schema.json").read_bytes() == (
        Path(__file__).parents[1] / "src/content_intelligence/schemas/content-item.schema.json"
    ).read_bytes()
