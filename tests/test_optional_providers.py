import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from content_intelligence.optional_providers import Crawl4AIProvider, ProviderRegistry, RSSHubProvider
from content_intelligence.sources import Candidate, CollectionError, SafeHTTPClient


class OptionalHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz" or self.path == "/health":
            body = b"{}"
            self.send_response(200)
        elif self.path == "/feed/one":
            body = b'<rss><channel><item><title>Feed title</title><link>https://publisher.example/story</link><guid>item-1</guid></item></channel></rss>'
            self.send_response(200)
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://example.org/")
            self.end_headers()
            return
        else:
            self.send_response(404)
            body = b"{}"
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_POST(self):
        self.server.request_json = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        body = json.dumps({"results": [{"success": True, "url": "https://example.org/page",
            "metadata": {"title": "Rendered title"}, "markdown": {"fit_markdown": "Rendered content"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass


@pytest.fixture
def optional_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), OptionalHandler)
    server.request_json = None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, f"http://localhost:{server.server_port}"
    server.shutdown()
    thread.join()


def test_rsshub_uses_allowlisted_route_and_reuses_native_parser(optional_server):
    _, base = optional_server
    provider = RSSHubProvider({"base_url": base, "allow_hosts": ["localhost"], "allowed_routes": ["/feed/one"]}, 5, 100000)
    items, _, response = provider.discover({"route": "/feed/one", "url": "https://publisher.example/"})
    assert response.status_code == 200
    assert items[0].title == "Feed title"
    assert items[0].url == "https://publisher.example/story"
    with pytest.raises(CollectionError) as exc:
        provider.discover({"route": "/redirect", "url": "https://publisher.example/"})
    assert exc.value.code == "POLICY_DENIED"


def test_crawl4ai_documented_rest_shape_and_rights_gate(optional_server):
    server, base = optional_server
    provider = Crawl4AIProvider({"base_url": base, "allow_hosts": ["localhost"], "network_isolation": True}, 5, 100000)
    provider.target_guard.validate_public_url = lambda url: None
    result, metadata = provider.fetch(Candidate("https://example.org/page"), {"content_mode": "metadata_only"})
    assert result.status == "ok"
    assert metadata["title"] == "Rendered title"
    assert metadata["content"] is None
    assert server.request_json["urls"] == ["https://example.org/page"]
    _, permitted = provider.fetch(Candidate("https://example.org/page"), {"content_mode": "permitted_fulltext", "permission_basis": "fixture permission"})
    assert permitted["content"] == "Rendered content"


def test_optional_registry_is_static_and_unknown_provider_fails():
    registry = ProviderRegistry({"native_rss": {"enabled": True}}, {"timeout_seconds": 2})
    assert set(registry.names()) == {"native_rss", "http", "rsshub", "crawl4ai", "agent_reach", "yt_dlp"}
    with pytest.raises(CollectionError, match="not implemented"):
        registry.create("user_supplied.module")


def test_crawl4ai_refuses_without_network_isolation_attestation():
    with pytest.raises(CollectionError) as exc:
        Crawl4AIProvider({"base_url": "http://localhost:11235", "allow_hosts": ["localhost"]}, 2, 1000)
    assert exc.value.code == "POLICY_DENIED"
