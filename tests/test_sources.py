import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from content_intelligence.sources import CollectionError, NativeRSSProvider, SafeHTTPClient, _parse_feed, extract_html


class Handler(BaseHTTPRequestHandler):
    hits = 0
    def do_GET(self):
        Handler.hits += 1
        if self.path == "/feed" and self.headers.get("If-None-Match") == '"abc"':
            self.send_response(304)
            self.end_headers()
            return
        if self.path == "/redirect-private":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/feed")
            self.end_headers()
            return
        if self.path == "/rate" and Handler.hits == 1:
            self.send_response(429)
            self.send_header("Retry-After", "0")
            self.end_headers()
            return
        if self.path == "/rate":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/feed")
            self.end_headers()
            return
        if self.path == "/feed":
            body = b'''<?xml version="1.0"?><rss version="2.0"><channel><item><title>One</title><guid>urn:one</guid><link>/story/1</link><pubDate>Tue, 03 Dec 2024 10:00:00 +0000</pubDate></item></channel></rss>'''
            self.send_response(200)
            self.send_header("ETag", '"abc"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/rate-long":
            self.send_response(429)
            self.send_header("Retry-After", "30")
            self.end_headers()
            return
        if self.path == "/cycle":
            body = b'''<rss xmlns:atom="http://www.w3.org/2005/Atom"><channel><item><title>One</title><link>/story/1</link></item><atom:link rel="next" href="/cycle"/></channel></rss>'''
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/page":
            body = b"<html><head><title>Test page</title><script>bad text</script></head><body><p>Hello</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()
    def log_message(self, *args):
        pass


@pytest.fixture
def local_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://localhost:{server.server_port}"
    server.shutdown()
    thread.join()


def test_native_rss_parses_entries_and_conditional_headers(local_server):
    provider = NativeRSSProvider(SafeHTTPClient(allow_hosts={"localhost"}))
    candidates, cursor, result = provider.discover({"url": local_server + "/redirect"})
    assert result.status == "ok"
    assert cursor["etag"] == '"abc"'
    assert len(candidates) == 1
    assert candidates[0].title == "One"
    assert candidates[0].url == local_server + "/story/1"
    assert candidates[0].published_at == "2024-12-03T10:00:00Z"
    candidates2, _, response2 = provider.discover({"url": local_server + "/feed"}, cursor)
    assert response2.status_code == 304
    assert candidates2 == []


def test_http_client_blocks_private_address_by_default(local_server):
    with pytest.raises(CollectionError) as exc:
        SafeHTTPClient().get(local_server + "/feed")
    assert exc.value.code == "POLICY_DENIED"


def test_http_client_rejects_credential_query_before_network():
    with pytest.raises(CollectionError) as exc:
        SafeHTTPClient().get("https://example.org/feed?api_key=secret")
    assert exc.value.code == "POLICY_DENIED"


def test_response_size_is_bounded(local_server):
    with pytest.raises(CollectionError) as exc:
        SafeHTTPClient(max_bytes=5, allow_hosts={"localhost"}).get(local_server + "/feed")
    assert exc.value.code == "RESPONSE_TOO_LARGE"


def test_redirect_target_is_rechecked_against_private_address_policy(local_server):
    with pytest.raises(CollectionError) as exc:
        SafeHTTPClient(allow_hosts={"localhost"}).get(local_server + "/redirect-private")
    assert exc.value.code == "POLICY_DENIED"


def test_html_extraction_skips_scripts():
    title, body = extract_html(b"<title>A title</title><p>Readable</p><script>secret</script>")
    assert title == "A title"
    assert "Readable" in body
    assert "secret" not in body


def test_atom_feed_parses_relative_entry_and_next_links():
    xml = b'''<feed xmlns="http://www.w3.org/2005/Atom"><link rel="next" href="?page=2"/><entry><id>tag:sample,1</id><title>Atom item</title><link href="/one"/><updated>2025-01-01T10:00:00+02:00</updated><summary>summary</summary></entry></feed>'''
    items, next_link = _parse_feed(xml, "https://example.org/feed")
    assert items[0].url == "https://example.org/one"
    assert items[0].published_at == "2025-01-01T08:00:00Z"
    assert next_link == "https://example.org/feed?page=2"

def test_rate_limit_retry_honors_retry_after_zero(local_server):
    Handler.hits = 0
    client = SafeHTTPClient(allow_hosts={"localhost"})
    result = client.get(local_server + "/rate")
    assert result.status == "ok"
    assert Handler.hits == 2


def test_long_retry_after_is_deferred_without_sleeping(local_server):
    Handler.hits = 0
    result = SafeHTTPClient(allow_hosts={"localhost"}).get(local_server + "/rate-long")
    assert result.error_code == "RATE_LIMITED"
    assert Handler.hits == 1


def test_feed_pagination_cycle_returns_partial_candidates_and_error(local_server):
    provider = NativeRSSProvider(SafeHTTPClient(allow_hosts={"localhost"}))
    candidates, _, result = provider.discover({"url": local_server + "/cycle"})
    assert len(candidates) == 1
    assert result.error_code == "PAGINATION_CYCLE"

