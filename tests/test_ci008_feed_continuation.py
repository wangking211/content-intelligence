from content_intelligence.sources import FetchResult, NativeRSSProvider


def _feed(items, next_url=None):
    records = "".join(f"<item><guid>{identity}</guid><title>{identity}</title><link>https://feed.test/story/{identity}</link></item>"
                      for identity in items)
    next_link = f'<atom:link rel="next" href="{next_url}"/>' if next_url else ""
    return (f'<rss xmlns:atom="http://www.w3.org/2005/Atom"><channel><title>Feed</title>{next_link}{records}</channel></rss>').encode()


class FeedClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []
        self.root_etag = '"snapshot-1"'

    def get(self, url, headers=None):
        headers = headers or {}
        self.calls.append((url, dict(headers)))
        if url.endswith("/page1") and headers.get("If-None-Match") == self.root_etag:
            return FetchResult("not_modified", url, "2026-12-05T00:00:00Z", 304, b"", {"etag": self.root_etag})
        body, next_url = self.pages[url]
        etag = self.root_etag if url.endswith("/page1") else None
        return FetchResult("ok", url, "2026-12-05T00:00:00Z", 200, body,
                           ({"etag": etag} if etag else {}))


def test_rss_candidate_cap_resumes_inside_page_then_next_page_without_losing_candidates():
    root = "https://feed.test/page1"
    page2 = "https://feed.test/page2"
    client = FeedClient({root: (_feed(["a", "b", "c"], page2), page2),
                         page2: (_feed(["d", "e"]), None)})
    provider = NativeRSSProvider(client)
    source = {"url": root}

    first, cursor, result = provider.discover(source, max_pages=1, max_candidates=2)
    assert [item.external_id for item in first] == ["a", "b"]
    assert cursor["continuation"]["url"] == root
    assert cursor["continuation"]["offset"] == 2
    assert result.error_code is None

    second, cursor, _ = provider.discover(source, cursor, max_pages=1, max_candidates=2)
    assert [item.external_id for item in second] == ["c"]
    assert cursor["continuation"]["url"] == page2
    assert cursor["etag"] == client.root_etag

    third, cursor, _ = provider.discover(source, cursor, max_pages=1, max_candidates=2)
    assert [item.external_id for item in third] == ["d", "e"]
    assert "continuation" not in cursor
    assert [url for url, _ in client.calls].count(root) == 4

    unchanged, same_cursor, response = provider.discover(source, cursor, max_pages=1, max_candidates=2)
    assert unchanged == []
    assert same_cursor == cursor
    assert response.status == "not_modified"


def test_rss_changed_snapshot_restarts_from_current_first_page_and_marks_checkpoint():
    root = "https://feed.test/page1"
    page2 = "https://feed.test/page2"
    client = FeedClient({root: (_feed(["a", "b", "c"], page2), page2),
                         page2: (_feed(["d", "e"]), None)})
    provider = NativeRSSProvider(client)
    first, cursor, _ = provider.discover({"url": root}, max_pages=1, max_candidates=1)
    assert len(first) == 1 and "continuation" in cursor

    client.root_etag = '"snapshot-2"'
    client.pages[root] = (_feed(["new-1", "new-2"], page2), page2)
    resumed, changed_cursor, _ = provider.discover({"url": root}, cursor, max_pages=1, max_candidates=2)
    assert [item.external_id for item in resumed] == ["new-1", "new-2"]
    assert changed_cursor["snapshot_changed"] is True
    assert changed_cursor["etag"] == '"snapshot-2"'
    assert changed_cursor["continuation"]["url"] == page2


def test_failed_candidate_is_retried_without_blocking_or_skipping_later_feed_state(tmp_path, monkeypatch):
    from dataclasses import asdict
    import json
    import yaml
    import content_intelligence.collection as collection
    from content_intelligence.sources import Candidate, CollectionError
    from content_intelligence.storage import FileStorage

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"schema_version": "1.0", "storage": {"mode": "file", "root": "data"},
        "providers": {"native_rss": {"enabled": True}}, "policy": {"max_candidates_per_source": 2},
        "datasets": [{"id": "news", "sources": [{"id": "feed", "type": "rss", "provider": "native_rss",
            "url": "https://feed.test/rss", "enabled": True}]}]}), encoding="utf-8")
    config = {"_config_dir": str(tmp_path), "storage": {"mode": "file", "root": "data"},
        "providers": {"native_rss": {"enabled": True}}, "policy": {"max_candidates_per_source": 2},
        "datasets": [{"id": "news", "sources": [{"id": "feed", "type": "rss", "provider": "native_rss",
            "url": "https://feed.test/rss", "enabled": True}]}]}

    class Provider:
        capabilities = {"source_types": ["rss"], "fetch_item": False}

        def discover(self, _source, checkpoint=None, max_candidates=500):
            if checkpoint and checkpoint.get("retry_candidates"):
                pending = checkpoint["retry_candidates"]
                candidates = [Candidate(**value) for value in pending[:max_candidates]]
                next_cursor = {key: value for key, value in checkpoint.items() if key != "retry_candidates"}
                if len(pending) > len(candidates):
                    next_cursor["retry_candidates"] = pending[len(candidates):]
                return candidates, next_cursor, None
            return [Candidate("https://feed.test/a", title="a", external_id="a"),
                    Candidate("https://feed.test/b", title="b", external_id="b")], {"etag": '"v1"'}, None

    monkeypatch.setattr(collection.ProviderRegistry, "create", lambda *_args, **_kwargs: Provider())
    original = collection._store_candidate
    should_fail = {"value": 2}

    def store_candidate(store, dataset, source, provider, candidate, policy, job):
        if candidate.external_id == "b" and should_fail["value"]:
            should_fail["value"] -= 1
            raise CollectionError("TEMPORARY", "fixture failure")
        return original(store, dataset, source, provider, candidate, policy, job)

    monkeypatch.setattr(collection, "_store_candidate", store_candidate)
    first, first_code = collection.collect_dataset(config, "news")
    assert first_code == 1 and first["status"] == "partial"
    data_root = tmp_path / "data"
    reader = FileStorage(data_root)
    cursor = json.loads(reader.get_checkpoint("news--feed"))
    assert [candidate["external_id"] for candidate in cursor["retry_candidates"]] == ["b"]
    assert reader.count("news") == 1
    cursor["retry_candidates"].extend([asdict(Candidate("https://feed.test/c", title="c", external_id="c")),
                                       asdict(Candidate("https://feed.test/d", title="d", external_id="d"))])
    reader.checkpoint("news--feed", json.dumps(cursor, sort_keys=True))
    reader.close()

    second, second_code = collection.collect_dataset(config, "news")
    assert second_code == 1 and second["status"] == "partial"
    reader = FileStorage(data_root)
    cursor = json.loads(reader.get_checkpoint("news--feed"))
    assert [candidate["external_id"] for candidate in cursor["retry_candidates"]] == ["b", "d"]
    assert reader.count("news") == 2
    reader.close()

    third, third_code = collection.collect_dataset(config, "news")
    assert third_code == 0 and third["status"] == "succeeded"
    reader = FileStorage(data_root)
    cursor = json.loads(reader.get_checkpoint("news--feed"))
    assert cursor == {"etag": '"v1"'}
    assert reader.count("news") == 4
    reader.close()
