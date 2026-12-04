import hashlib
import json
import sys
from pathlib import Path

import pytest

import content_intelligence.optional_providers as optional_module
from content_intelligence.collection import _store_candidate
from content_intelligence.content_item import content_identity
from content_intelligence.optional_providers import AgentReachProvider, YtDlpProvider
from content_intelligence.sources import Candidate, CollectionError, _parse_feed
from content_intelligence.storage import FileStorage, HybridStorage, SQLiteStorage, StorageError


def test_rss_enclosure_becomes_audio_metadata_without_downloading():
    feed = b'''<rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel><item>
      <title>Episode one</title><link>https://pod.example/episode/1</link><guid>episode-1</guid>
      <itunes:duration>01:02:03</itunes:duration><enclosure url="https://cdn.example/e1.mp3" type="audio/mpeg" length="456"/>
    </item></channel></rss>'''
    candidates, _ = _parse_feed(feed, "https://pod.example/feed.xml")
    candidate = candidates[0]
    assert candidate.item_type == "audio"
    assert candidate.metadata == {"enclosure_url": "https://cdn.example/e1.mp3", "enclosure_mime": "audio/mpeg",
                                  "enclosure_size_bytes": 456, "duration_seconds": 3723.0}
    assert candidate.source_url == "https://pod.example/episode/1"
    assert candidate.feed_url == "https://pod.example/feed.xml"
    assert candidate.assets == []


def test_unknown_rights_feed_description_is_not_saved_as_summary():
    class Store:
        def put(self, dataset, item, asset_payloads=None):
            self.item = item
            return "inserted"

    class Provider:
        capabilities = {"fetch_item": False}

    store, job = Store(), {"failed": 0, "error_codes": [], "inserted": 0}
    candidate = Candidate("https://publisher.example/post", title="Post", summary="<p>possibly full article text</p>",
                          source_url="https://publisher.example/post", feed_url="https://feed.example/rss")
    assert _store_candidate(store, "news", {"id": "feed", "provider": "native_rss", "type": "feed"},
                            Provider(), candidate, {}, job)
    assert "summary" not in store.item["metadata"]
    assert store.item["source"]["url"] == "https://publisher.example/post"
    assert store.item["metadata"]["feed_url"] == "https://feed.example/rss"


def test_crawl_response_url_never_replaces_publisher_url():
    class Store:
        def put(self, dataset, item, asset_payloads=None):
            self.item = item
            return "inserted"

    class Provider:
        capabilities = {"fetch_item": True}
        def fetch(self, candidate, policy):
            from content_intelligence.sources import FetchResult
            return FetchResult("ok", "https://crawler.example/crawl", "2026-12-04T00:00:00Z"), {
                "status": "metadata_only", "title": "Target page", "source_url": "https://crawler.example/crawl",
                "provider_provenance": "crawl4ai-rest"}

    store, job = Store(), {"failed": 0, "error_codes": [], "inserted": 0}
    target = "https://publisher.example/story"
    _store_candidate(store, "news", {"id": "page", "provider": "crawl4ai", "type": "webpage"},
                     Provider(), Candidate(target, source_url=target), {}, job)
    assert store.item["source"]["url"] == target
    assert store.item["source"]["url"] != "https://crawler.example/crawl"
    assert store.item["type"] == "webpage"


def test_agent_reach_uses_documented_read_argv_and_permission_gate(monkeypatch):
    calls = []
    def fake_run(executable, arguments, timeout, max_output_bytes, home_dir=None, cwd=None):
        calls.append(arguments)
        if arguments == ["channels"]:
            return 0, b"github youtube", b"", "agent-reach"
        if arguments == ["--version"]:
            return 0, b"0.test", b"", "agent-reach"
        return 0, b"# Video title\nTranscript body", b"", "agent-reach"
    monkeypatch.setattr(optional_module, "_run_bounded_cli", fake_run)
    monkeypatch.setattr(optional_module.SafeHTTPClient, "validate_public_url", lambda *_: None)
    provider = AgentReachProvider({"allowed_channels": ["youtube"], "allowed_actions": ["read"]}, 5, 1000)
    assert provider.health()["available"]
    candidate = provider.discover({"url": "https://youtu.be/video-id?q=--post;echo", "type": "video"})[0][0]
    result, item = provider.fetch(candidate, {"content_mode": "metadata_only"})
    assert result.url == candidate.url
    assert item["source_url"] == candidate.url
    assert item["content"] is None
    assert item["title"] == "Video title"
    _, permitted = provider.fetch(candidate, {"content_mode": "permitted_fulltext", "permission_basis": "fixture grant"})
    assert permitted["content"] == "# Video title\nTranscript body"
    assert calls[2] == ["read", candidate.url]


def test_agent_reach_unknown_output_is_parse_failed(monkeypatch):
    monkeypatch.setattr(optional_module, "_run_bounded_cli", lambda *a, **k: (0, b"{}", b"", "agent-reach"))
    monkeypatch.setattr(optional_module.SafeHTTPClient, "validate_public_url", lambda *_: None)
    provider = AgentReachProvider({"allowed_channels": ["github"]}, 5, 1000)
    candidate = Candidate("https://github.com/example/project", item_type="repository")
    with pytest.raises(CollectionError) as exc:
        provider.fetch(candidate, {})
    assert exc.value.code == "PARSE_FAILED"


@pytest.mark.parametrize("stderr,expected", [(b"HTTP 403 forbidden", "AUTH_REQUIRED"),
                                             (b"HTTP 429 rate limit", "RATE_LIMITED")])
def test_cli_provider_failure_categories(stderr, expected):
    assert optional_module._cli_failure(stderr, 1).code == expected


def test_video_identity_is_stable_between_agent_reach_and_yt_dlp():
    def item(provider, url):
        return {"type": "video", "source": {"provider": provider, "platform": "youtube",
            "external_id": "stable-video-id", "url": url}}
    left = item("agent_reach", "https://youtu.be/stable-video-id")
    right = item("yt_dlp", "https://youtube.com/watch?v=stable-video-id")
    assert content_identity(left) == content_identity(right)


def test_ytdlp_metadata_is_json_only_and_no_media_download(monkeypatch):
    calls = []
    info = {"id": "vid-1", "title": "Demo video", "uploader": "Author", "duration": 23.5,
            "language": "en", "webpage_url": "https://youtube.com/watch?v=vid-1", "subtitles": {}, "automatic_captions": {}}
    def fake_run(executable, arguments, timeout, max_output_bytes, home_dir=None, cwd=None):
        calls.append(arguments)
        if arguments == ["--version"]:
            return 0, b"2026.01.01", b"", "yt-dlp"
        return 0, json.dumps(info).encode(), b"", "yt-dlp"
    monkeypatch.setattr(optional_module, "_run_bounded_cli", fake_run)
    provider = YtDlpProvider({"executable": "yt-dlp"}, 5, 100_000)
    provider.target_guard.validate_public_url = lambda _: None
    candidate = provider.discover({"url": "https://youtube.com/watch?v=vid-1"})[0][0]
    result, extracted = provider.fetch(candidate, {"content_mode": "metadata_only"})
    assert "--skip-download" in calls[0]
    assert "--dump-single-json" in calls[0]
    assert "--write-subs" not in calls[0]
    assert result.url == candidate.url
    assert extracted["type"] == "video"
    assert extracted["metadata"]["duration_seconds"] == 23.5
    assert extracted["metadata"]["subtitle_status"] == "unavailable"
    assert extracted["status"] == "partial"


def test_ytdlp_subtitles_are_opt_in_rights_gated_and_timed(monkeypatch, tmp_path):
    info = {"id": "vid-2", "title": "Captioned", "duration": 8, "subtitles": {"en": [{"ext": "vtt"}]},
            "automatic_captions": {}}
    calls = []
    def fake_run(executable, arguments, timeout, max_output_bytes, home_dir=None, cwd=None):
        calls.append(arguments)
        if arguments == ["--version"]:
            return 0, b"2026.01.01", b"", "yt-dlp"
        if "--write-subs" in arguments:
            Path(cwd, "vid-2.en.vtt").write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.500\nHello there\n", encoding="utf-8")
            return 0, b"", b"", "yt-dlp"
        return 0, json.dumps(info).encode(), b"", "yt-dlp"
    monkeypatch.setattr(optional_module, "_run_bounded_cli", fake_run)
    provider = YtDlpProvider({"executable": "yt-dlp", "include_subtitles": True, "subtitle_languages": ["en"]}, 5, 100_000)
    provider.target_guard.validate_public_url = lambda _: None
    candidate = Candidate("https://youtube.com/watch?v=vid-2", platform="youtube", item_type="video")
    result, extracted = provider.fetch(candidate, {"content_mode": "permitted_fulltext", "permission_basis": "rights fixture",
                                                     "include_subtitles": True})
    assert result.status == "ok"
    assert len(extracted["assets"]) == 1
    asset = extracted["assets"][0]
    assert asset["kind"] == "original" and asset["language"] == "en"
    assert asset["segments"] == [{"start_ms": 1000, "end_ms": 2500, "text": "Hello there"}]
    assert "--skip-download" in calls[1]
    assert "--write-subs" in calls[1]
    assert "--write-auto-subs" not in calls[1]


@pytest.mark.parametrize("factory", [FileStorage, HybridStorage])
def test_file_backends_store_large_permissioned_asset_with_revision_scoped_path(tmp_path, factory):
    body = b"x" * (1_100_000)
    digest = hashlib.sha256(body).hexdigest()
    value = {"schema_version": "1.0", "id": "pending", "revision": 1, "type": "video", "title": "Clip",
        "source": {"provider": "yt_dlp", "platform": "youtube", "external_id": "clip-1", "url": "https://youtube.com/watch?v=clip-1", "published_at": None},
        "fetched_at": "2026-12-04T00:00:00Z", "rights": {"status": "permitted", "permission_basis": "licensed fixture"},
        "assets": [{"type": "subtitle", "path": "subtitles/en.vtt", "mime": "text/vtt", "sha256": digest,
                    "size_bytes": len(body), "rights_status": "permitted", "kind": "original", "language": "en",
                    "timebase": "milliseconds", "segments": [{"start_ms": 0, "end_ms": 1000, "text": "Hi"}],
                    "origin_url": "https://youtube.com/watch?v=clip-1"}], "metadata": {"duration_seconds": 2.0}, "status": "partial"}
    store = factory(tmp_path)
    store.put("videos", value, {"subtitles/en.vtt": body})
    record = store.query("videos")[0]
    asset = record["assets"][0]
    assert asset["path"].startswith(f"assets/{record['id']}/1/")
    assert (tmp_path / asset["path"]).read_bytes() == body
    store.close()


def test_sqlite_rejects_asset_over_1mib_but_hybrid_externalizes_it(tmp_path):
    body = b"x" * (1_100_000)
    digest = hashlib.sha256(body).hexdigest()
    value = {"schema_version": "1.0", "id": "pending", "revision": 1, "type": "video", "title": "Clip",
        "source": {"provider": "yt_dlp", "platform": "youtube", "external_id": "clip-large", "url": "https://youtube.com/watch?v=clip-large", "published_at": None},
        "fetched_at": "2026-12-04T00:00:00Z", "rights": {"status": "permitted", "permission_basis": "licensed fixture"},
        "assets": [{"type": "subtitle", "path": "subtitles/en.vtt", "mime": "text/vtt", "sha256": digest,
                    "size_bytes": len(body), "rights_status": "permitted", "kind": "original", "language": "en"}],
        "metadata": {}, "status": "partial"}
    sqlite = SQLiteStorage(tmp_path / "only.sqlite")
    with pytest.raises(StorageError, match="1 MiB"):
        sqlite.put("videos", value, {"subtitles/en.vtt": body})
    assert sqlite.db.execute("select count(*) from items").fetchone()[0] == 0
    sqlite.close()
    hybrid_root = tmp_path / "hybrid"
    hybrid = HybridStorage(hybrid_root)
    hybrid.put("videos", value, {"subtitles/en.vtt": body})
    assert (hybrid_root / hybrid.query("videos")[0]["assets"][0]["path"]).read_bytes() == body
    assert hybrid.index.db.execute("select count(*) from content_assets").fetchone()[0] == 0
    hybrid.close()


def test_protected_item_cannot_cross_dataset_boundary(tmp_path):
    store = HybridStorage(tmp_path)
    value = {"schema_version": "1.0", "id": "pending", "revision": 1, "type": "video", "title": "Clip",
        "source": {"provider": "yt_dlp", "platform": "youtube", "external_id": "clip-private", "url": "https://youtube.com/watch?v=clip-private", "published_at": None},
        "fetched_at": "2026-12-04T00:00:00Z", "rights": {"status": "permitted", "permission_basis": "dataset license"},
        "assets": [], "metadata": {}, "status": "metadata_only"}
    store.put("licensed", value)
    with pytest.raises(StorageError, match="cannot be shared across datasets"):
        store.put("public", value)
    store.close()


@pytest.mark.parametrize("mode", ["file", "sqlite", "hybrid"])
def test_rights_revocation_detaches_previous_permitted_assets(tmp_path, mode):
    body = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nLicensed line\n"
    digest = hashlib.sha256(body).hexdigest()
    value = {"schema_version": "1.0", "id": "pending", "revision": 1, "type": "video", "title": "Clip",
        "source": {"provider": "yt_dlp", "platform": "youtube", "external_id": "clip-revoke", "url": "https://youtube.com/watch?v=clip-revoke", "published_at": None},
        "fetched_at": "2026-12-04T00:00:00Z", "rights": {"status": "permitted", "permission_basis": "temporary license"},
        "assets": [{"type": "subtitle", "path": "subtitles/en.vtt", "mime": "text/vtt", "sha256": digest,
                    "size_bytes": len(body), "rights_status": "permitted", "permission_basis": "temporary license",
                    "kind": "original", "language": "en"}], "metadata": {"summary": "Licensed excerpt"}, "status": "partial"}
    root = tmp_path / mode
    store = FileStorage(root) if mode == "file" else SQLiteStorage(root / "index.sqlite") if mode == "sqlite" else HybridStorage(root)
    store.put("videos", value, {"subtitles/en.vtt": body})
    revoked = {**value, "title": "Clip rights withdrawn", "rights": {"status": "restricted", "notes": "permission withdrawn"}, "assets": [], "metadata": {}}
    store.put("videos", revoked)
    history = store.query("videos", history=True)
    assert len(history) == 2
    assert history[0]["assets"] == []
    assert "summary" not in history[0].get("metadata", {})
    if mode == "sqlite":
        assert store.db.execute("select count(*) from content_assets").fetchone()[0] == 0
    else:
        assert list((root / "quarantine" / "assets").glob("*"))
    store.close()


def test_bounded_cli_helper_times_out_and_kills_process_tree():
    code, stdout, _, _ = optional_module._run_bounded_cli(sys.executable, ["-c", "print('ok')"], 5, 1000)
    assert code == 0 and stdout.strip() == b"ok"
    with pytest.raises(CollectionError) as output_error:
        optional_module._run_bounded_cli(sys.executable, ["-c", "print('x' * 10000)"], 5, 100)
    assert output_error.value.code == "OUTPUT_TOO_LARGE"
    with pytest.raises(CollectionError) as exc:
        optional_module._run_bounded_cli(sys.executable, ["-c", "import time; time.sleep(5)"], 0.1, 1000)
    assert exc.value.code == "TIMEOUT"
