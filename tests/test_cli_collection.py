import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from content_intelligence.cli import main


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
        snapshot = tmp_path / "exports/read.sqlite"
        assert main(["snapshot", "--config", str(config_path), "--output", str(snapshot)]) == 0
        assert snapshot.is_file()
    finally:
        server.shutdown()
        thread.join()
