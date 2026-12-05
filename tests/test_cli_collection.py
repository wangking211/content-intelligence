import json
import threading
import content_intelligence.cli as cli_module
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from content_intelligence.cli import main
from content_intelligence.storage import SQLiteStorage


class PageHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"<html><head><title>Local Story</title></head><body><p>Test body</p></body></html>"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass


def test_collect_query_export_and_snapshot(tmp_path, capsys):
    server = ThreadingHTTPServer(("127.0.0.1", 0), PageHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://localhost:{server.server_port}/story"
        config_path = tmp_path / "config.yaml"
        config_path.write_text(f"""schema_version: '1.0'
storage:
  mode: hybrid
  root: ./data
providers:
  http:
    enabled: true
    allow_hosts: [localhost]
policy:
  content_mode: metadata_only
  max_response_bytes: 100000
  timeout_seconds: 5
  max_concurrency: 1
datasets:
  - id: news
    sources:
      - id: local-page
        type: webpage
        provider: http
        url: {url}
        rights_status: permitted
        permission_basis: page explicitly grants storing this test body
""", encoding="utf-8")
        assert main(["collect", "--config", str(config_path), "--dataset", "news", "--once", "--json"]) == 0
        first = json.loads(capsys.readouterr().out)
        assert first["inserted"] == 1
        assert main(["collect", "--config", str(config_path), "--dataset", "news", "--once", "--json"]) == 0
        second = json.loads(capsys.readouterr().out)
        assert second["unchanged"] == 1
        assert main(["query", "--config", str(config_path), "--dataset", "news", "--json"]) == 0
        assert "Local Story" in capsys.readouterr().out
        assert main(["export", "--config", str(config_path), "--dataset", "news", "--format", "jsonl"]) == 0
        assert (tmp_path / "data/exports/news/catalog.jsonl").is_file()
        assert (tmp_path / "data/exports/news/manifest.jsonl.json").is_file()
        assert main(["export", "--config", str(config_path), "--dataset", "news", "--format", "markdown"]) == 0
        assert (tmp_path / "data/exports/news/manifest.markdown.json").is_file()
        exported = json.loads((tmp_path / "data/exports/news/catalog.jsonl").read_text(encoding="utf-8").splitlines()[0])
        assert "Test body" not in exported.get("metadata", {}).get("summary", "")
        assert exported["assets"][0]["rights_status"] == "permitted"
        assert (tmp_path / "data" / exported["assets"][0]["path"]).is_file()
        snapshot = tmp_path / "exports/read.sqlite"
        assert main(["snapshot", "--config", str(config_path), "--output", str(snapshot)]) == 0
        assert snapshot.is_file()
        assert snapshot.with_name(snapshot.name + ".manifest.json").is_file()
        import sqlite3
        with sqlite3.connect(snapshot) as con:
            assert con.execute("select count(*) from v_dataset_items_v1").fetchone()[0] == 1
            blob = con.execute("select content from v_content_assets_v1").fetchone()[0]
            assert b"Test body" in blob
        assert main(["snapshot", "--config", str(config_path), "--output", str(tmp_path / "data/index.sqlite")]) == 2
    finally:
        server.shutdown()
        thread.join()


def test_failed_candidate_does_not_advance_source_cursor(tmp_path, capsys, monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), PageHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    config_path = tmp_path / "config.yaml"
    config_path.write_text(f"""schema_version: '1.0'
storage:
  mode: sqlite
  root: ./data
providers:
  http: {{enabled: true, allow_hosts: [localhost]}}
policy: {{timeout_seconds: 5, max_response_bytes: 100000, max_concurrency: 1}}
datasets:
  - id: news
    sources:
      - id: local-page
        type: webpage
        provider: http
        url: http://localhost:{server.server_port}/story
""", encoding="utf-8")
    original_put = SQLiteStorage.put

    def fail_put(self, dataset, item):
        raise OSError("injected commit failure")

    monkeypatch.setattr(SQLiteStorage, "put", fail_put)
    try:
        assert main(["collect", "--config", str(config_path), "--dataset", "news", "--once", "--json"]) == 1
        result = json.loads(capsys.readouterr().out)
        assert result["failed"] == 1
        import sqlite3
        with sqlite3.connect(tmp_path / "data/index.sqlite") as con:
            assert con.execute("select count(*) from checkpoints").fetchone()[0] == 0
        assert len(list((tmp_path / "data/jobs").glob("*.json"))) == 1
    finally:
        monkeypatch.setattr(SQLiteStorage, "put", original_put)
        server.shutdown()
        thread.join()


def test_export_manifest_failure_keeps_previous_generation_readable(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text("""schema_version: '1.0'
storage: {mode: sqlite, root: ./data}
providers: {}
datasets: [{id: news, sources: []}]
""", encoding="utf-8")
    store = SQLiteStorage(tmp_path / "data/index.sqlite")
    store.put("news", {"schema_version": "1.0", "id": "x", "revision": 1, "type": "article", "title": "Story",
        "source": {"provider": "http", "platform": "example.org", "url": "https://example.org/1", "published_at": None},
        "fetched_at": "2026-12-04T01:00:00Z", "rights": {"status": "unknown"}, "assets": [], "status": "metadata_only"})
    store.close()
    assert main(["export", "--config", str(config), "--dataset", "news", "--format", "jsonl"]) == 0
    manifest = tmp_path / "data/exports/news/manifest.jsonl.json"
    previous = manifest.read_text(encoding="utf-8")
    from content_intelligence import exports as exports_module
    original = exports_module._atomic_bytes

    def fail_manifest(path, content):
        if str(path).endswith("manifest.jsonl.json"):
            raise OSError("injected manifest publication failure")
        return original(path, content)

    monkeypatch.setattr(exports_module, "_atomic_bytes", fail_manifest)
    assert main(["export", "--config", str(config), "--dataset", "news", "--format", "jsonl", "--force"]) == 2
    assert manifest.read_text(encoding="utf-8") == previous
