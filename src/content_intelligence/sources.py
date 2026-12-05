"""Native RSS/Atom and bounded HTTP collection primitives."""
from __future__ import annotations

import email.utils
import html
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

from content_intelligence.content_item import canonicalize_url, normalize_utc_timestamp


@dataclass
class FetchResult:
    status: str
    url: str
    fetched_at: str
    status_code: int | None = None
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    error_code: str | None = None
    message: str | None = None


@dataclass
class Candidate:
    url: str
    title: str = ""
    external_id: str | None = None
    published_at: str | None = None
    summary: str | None = None
    source_url: str | None = None
    feed_url: str | None = None
    author: str | None = None
    platform: str | None = None
    item_type: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    assets: list[dict[str, Any]] = field(default_factory=list)
    retry_attempt: int = 0


class CollectionError(RuntimeError):
    def __init__(self, code: str, message: str, retry_after_seconds: float | None = None):
        super().__init__(message)
        self.code = code
        self.retry_after_seconds = retry_after_seconds


class SafeHTTPClient:
    """HTTP client that pins the TCP connection to a vetted DNS address."""
    def __init__(self, timeout: float = 30, max_bytes: int = 10_485_760,
                 allow_hosts: set[str] | None = None, max_redirects: int = 5):
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.allow_hosts = {host.lower() for host in (allow_hosts or set())}
        self.max_redirects = max_redirects

    def validate_public_url(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
            raise CollectionError("POLICY_DENIED", "only credential-free HTTP(S) URLs are allowed")
        try:
            canonicalize_url(url)
        except ValueError as exc:
            raise CollectionError("POLICY_DENIED", "credential query parameters are not allowed in URLs") from exc
        try:
            port = parts.port or (443 if parts.scheme == "https" else 80)
            addresses = {entry[4][0] for entry in socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)}
        except (OSError, ValueError) as exc:
            raise CollectionError("UNAVAILABLE", "host could not be resolved") from exc
        if not addresses:
            raise CollectionError("UNAVAILABLE", "host resolved to no addresses")
        for address in addresses:
            if parts.hostname.lower() not in self.allow_hosts and not ipaddress.ip_address(address.split("%", 1)[0]).is_global:
                raise CollectionError("POLICY_DENIED", "private, loopback, or non-public address denied")

    def get(self, url: str, headers: dict[str, str] | None = None) -> FetchResult:
        current = url
        for redirect_count in range(self.max_redirects + 1):
            result = self._get_once(current, headers or {})
            retries = 0
            while (result.error_code == "RATE_LIMITED" or (result.status_code or 0) >= 500) and retries < 2:
                delay = _retry_delay(result.headers.get("retry-after"), retries)
                if delay is None:
                    break
                time.sleep(delay)
                result = self._get_once(current, headers or {})
                retries += 1
            if result.status_code not in {301, 302, 303, 307, 308}:
                return result
            location = result.headers.get("location")
            if not location:
                raise CollectionError("REDIRECT_INVALID", "redirect missing Location")
            if redirect_count >= self.max_redirects:
                raise CollectionError("REDIRECT_LIMIT", "too many redirects")
            current = urljoin(current, location)
        raise CollectionError("REDIRECT_LIMIT", "too many redirects")

    def post_json(self, url: str, payload: dict[str, Any], headers: dict[str, str] | None = None) -> FetchResult:
        request_headers = {"Content-Type": "application/json", **(headers or {})}
        result = self._get_once(url, request_headers, method="POST",
                                body=json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        if result.status_code in {301, 302, 303, 307, 308}:
            raise CollectionError("REDIRECT_POLICY", "REST provider redirects are disabled")
        return result

    def _get_once(self, url: str, headers: dict[str, str], method: str = "GET", body: bytes | None = None) -> FetchResult:
        conn = None
        try:
            self.validate_public_url(url)
            parts = urlsplit(url)
            port = parts.port or (443 if parts.scheme == "https" else 80)
            host = parts.hostname.lower()
            addresses = sorted({item[4][0] for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})
            if not addresses:
                raise CollectionError("UNAVAILABLE", "host resolved to no addresses")
            for address in addresses:
                ip = ipaddress.ip_address(address.split("%", 1)[0])
                if host not in self.allow_hosts and not ip.is_global:
                    raise CollectionError("POLICY_DENIED", "private, loopback, or non-public address denied")
            target_ip = addresses[0]
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            if parts.scheme == "https":
                conn = _PinnedHTTPSConnection(host, target_ip, port, self.timeout)
            else:
                conn = _PinnedHTTPConnection(host, target_ip, port, self.timeout)
            req_headers = {"User-Agent": "ContentIntelligence/0.1 (+native collection)", "Accept": "application/rss+xml, application/atom+xml, text/html, */*", **headers}
            conn.request(method, path, body=body, headers=req_headers)
            response = conn.getresponse()
            response_headers = {key.lower(): value for key, value in response.getheaders()}
            if int(response_headers.get("content-length", "0") or 0) > self.max_bytes:
                raise CollectionError("RESPONSE_TOO_LARGE", "response exceeds configured byte limit")
            body = response.read(self.max_bytes + 1)
            status = response.status
            if len(body) > self.max_bytes:
                raise CollectionError("RESPONSE_TOO_LARGE", "response exceeds configured byte limit")
            return FetchResult("not_modified" if status == 304 else "ok" if 200 <= status < 300 else "http_error",
                               canonicalize_url(url), _now(), status, body, response_headers,
                               None if 200 <= status < 400 else _status_error(status),
                               None if 200 <= status < 400 else f"HTTP {status}")
        except CollectionError:
            raise
        except (OSError, TimeoutError, ssl.SSLError, http.client.HTTPException, ValueError) as exc:
            raise CollectionError("TIMEOUT" if isinstance(exc, TimeoutError) else "UNAVAILABLE", str(exc)) from exc
        finally:
            if conn is not None:
                conn.close()


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, ip: str, port: int, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self.original_host, self.ip = host, ip

    def connect(self):
        self.sock = socket.create_connection((self.ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, ip: str, port: int, timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self.original_host, self.ip = host, ip

    def connect(self):
        raw = socket.create_connection((self.ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.original_host)


class NativeRSSProvider:
    def __init__(self, client: SafeHTTPClient | None = None):
        self.client = client or SafeHTTPClient()
        self.name = "native_rss"
        self.version = "0.1"
        self.capabilities = {"source_types": ["rss", "atom", "feed"], "fetch_item": False}

    def health(self) -> dict[str, Any]:
        return {"provider": self.name, "version": self.version, "available": True,
                "capabilities": ["rss", "atom", "conditional_get"]}

    def discover(self, source: dict[str, Any], checkpoint: dict[str, Any] | None = None,
                 max_pages: int = 5, max_candidates: int = 500) -> tuple[list[Candidate], dict[str, Any], FetchResult]:
        url = source["url"]
        checkpoint = checkpoint or {}
        retry_candidates = checkpoint.get("retry_candidates", [])
        if retry_candidates:
            if not isinstance(retry_candidates, list) or not all(isinstance(row, dict) for row in retry_candidates):
                raise CollectionError("CHECKPOINT_INVALID", "feed retry candidate checkpoint is invalid")
            try:
                recovered = [Candidate(**row) for row in retry_candidates[:max(1, int(max_candidates))]]
            except TypeError as exc:
                raise CollectionError("CHECKPOINT_INVALID", "feed retry candidate checkpoint is invalid") from exc
            next_checkpoint = {key: value for key, value in checkpoint.items()
                               if key not in {"retry_candidates", "snapshot_changed"}}
            remaining = retry_candidates[len(recovered):]
            if remaining:
                next_checkpoint["retry_candidates"] = remaining
            return recovered, next_checkpoint, FetchResult("ok", url, _now(), 200)
        continuation = checkpoint.get("continuation")
        headers = {}
        prefetched = None
        snapshot_changed = False
        if not continuation:
            if checkpoint.get("etag"):
                headers["If-None-Match"] = checkpoint["etag"]
            if checkpoint.get("last_modified"):
                headers["If-Modified-Since"] = checkpoint["last_modified"]
        elif checkpoint.get("etag") or checkpoint.get("last_modified"):
            validation_headers = {}
            if checkpoint.get("etag"):
                validation_headers["If-None-Match"] = checkpoint["etag"]
            if checkpoint.get("last_modified"):
                validation_headers["If-Modified-Since"] = checkpoint["last_modified"]
            validation = self.client.get(url, validation_headers)
            if validation.status == "not_modified":
                pass
            elif validation.status == "ok":
                continuation = None
                prefetched = validation
                snapshot_changed = True
            else:
                raise CollectionError(validation.error_code or "UNAVAILABLE",
                                      validation.message or "feed snapshot validation failed",
                                      _retry_after_seconds(validation.headers.get("retry-after")))
        candidates: list[Candidate] = []
        next_url = continuation.get("url", url) if isinstance(continuation, dict) else url
        page_offset = max(0, int(continuation.get("offset", 0))) if isinstance(continuation, dict) else 0
        latest = None
        first_headers = None
        seen_pages: list[str] = list(continuation.get("seen_pages", [])[-32:]) if isinstance(continuation, dict) else []
        pages_total = int(continuation.get("pages_total", 0)) if isinstance(continuation, dict) else 0
        if page_offset:
            seen_pages = [page for page in seen_pages if page != next_url]
        snapshot_etag = continuation.get("snapshot_etag", "") if isinstance(continuation, dict) else ""
        snapshot_last_modified = continuation.get("snapshot_last_modified", "") if isinstance(continuation, dict) else ""
        page_limit = max(1, min(max_pages, 10))
        candidate_limit = max(1, int(max_candidates))
        pending: dict[str, Any] | None = None
        for page_number in range(page_limit):
            if next_url in seen_pages:
                if latest:
                    latest.error_code = "PAGINATION_CYCLE"
                    latest.message = "feed pagination repeated a URL"
                    return candidates, checkpoint, latest
                raise CollectionError("PAGINATION_CYCLE", "feed pagination repeated a URL")
            seen_pages.append(next_url)
            pages_total += 1
            if pages_total > 1000:
                latest = FetchResult("http_error", next_url, _now(), error_code="PAGINATION_LIMIT",
                                     message="feed exceeded the 1000-page continuation safety cap")
                return candidates, checkpoint, latest
            if page_number == 0 and prefetched is not None:
                latest = prefetched
                prefetched = None
            else:
                latest = self.client.get(next_url, headers if page_number == 0 and not continuation else {})
            if first_headers is None:
                first_headers = latest.headers
            if latest.status == "not_modified":
                return [], checkpoint, latest
            if latest.status != "ok":
                raise CollectionError(latest.error_code or "UNAVAILABLE", latest.message or "feed request failed",
                                      _retry_after_seconds(latest.headers.get("retry-after")))
            page_items, next_link = _parse_feed(latest.body, next_url)
            if not snapshot_etag:
                snapshot_etag = (latest.headers.get("etag") if next_url == url else "") or ""
                snapshot_last_modified = (latest.headers.get("last-modified") if next_url == url else "") or ""
            available_items = page_items[page_offset:]
            take = max(0, candidate_limit - len(candidates))
            candidates.extend(available_items[:take])
            if len(available_items) > take:
                pending = {"url": next_url, "offset": page_offset + take,
                           "seen_pages": seen_pages[-32:], "pages_total": pages_total, "snapshot_etag": snapshot_etag,
                           "snapshot_last_modified": snapshot_last_modified}
                break
            page_offset = 0
            if not next_link:
                break
            if len(candidates) >= candidate_limit:
                pending = {"url": next_link, "offset": 0,
                           "seen_pages": seen_pages[-32:], "pages_total": pages_total, "snapshot_etag": snapshot_etag,
                           "snapshot_last_modified": snapshot_last_modified}
                break
            next_url = next_link
            headers = {}
            if page_number == page_limit - 1:
                pending = {"url": next_url, "offset": 0,
                           "seen_pages": seen_pages[-32:], "pages_total": pages_total, "snapshot_etag": snapshot_etag,
                           "snapshot_last_modified": snapshot_last_modified}
        if pending and latest:
            latest.message = "feed continuation saved for the next collection run"
        assert latest is not None
        new_cursor = {"etag": snapshot_etag or (first_headers or {}).get("etag", ""),
                      "last_modified": snapshot_last_modified or (first_headers or {}).get("last-modified", "")}
        if pending:
            new_cursor["continuation"] = pending
        if snapshot_changed:
            new_cursor["snapshot_changed"] = True
        return candidates, new_cursor, latest

    def fetch(self, candidate: Candidate, policy: dict[str, Any] | None = None) -> FetchResult:
        return self.client.get(candidate.url)


class HTTPProvider:
    def __init__(self, client: SafeHTTPClient | None = None):
        self.client = client or SafeHTTPClient()
        self.name = "http"
        self.version = "0.1"
        self.capabilities = {"source_types": ["webpage", "video"], "fetch_item": True}

    def health(self) -> dict[str, Any]:
        return {"provider": self.name, "version": self.version, "available": True,
                "capabilities": ["webpage_metadata", "permitted_fulltext"]}

    def discover(self, source: dict[str, Any], checkpoint: dict[str, str] | None = None):
        return [Candidate(source["url"], source_url=source["url"])], checkpoint or {}, None

    def fetch(self, candidate: Candidate, policy: dict[str, Any] | None = None) -> tuple[FetchResult, dict[str, Any]]:
        result = self.client.get(candidate.url)
        if result.status != "ok":
            return result, {"status": "failed", "title": candidate.title}
        title, text = extract_html(result.body)
        fulltext = bool((policy or {}).get("content_mode") == "permitted_fulltext"
                        and (policy or {}).get("permission_basis"))
        return result, {"status": "processed" if text and fulltext else "metadata_only",
                        "title": title or candidate.title, "content": text if fulltext else None,
                        "source_url": result.url, "fetched_at": result.fetched_at}


def _parse_feed(data: bytes, base_url: str) -> tuple[list[Candidate], str | None]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise CollectionError("PARSE_FAILED", "feed XML is invalid") from exc
    candidates: list[Candidate] = []
    next_link = None
    local = lambda tag: tag.rsplit("}", 1)[-1].lower()
    feed_type = local(root.tag)
    if feed_type == "rss":
        channel = next((node for node in root if local(node.tag) == "channel"), root)
        nodes = [node for node in channel if local(node.tag) == "item"]
        for node in channel:
            if local(node.tag) == "link" and node.attrib.get("rel") == "next":
                next_link = urljoin(base_url, node.attrib.get("href") or (node.text or "").strip())
    elif feed_type == "feed":
        nodes = [node for node in root if local(node.tag) == "entry"]
        for node in root:
            if local(node.tag) == "link" and node.attrib.get("rel") == "next":
                next_link = urljoin(base_url, node.attrib.get("href", ""))
    else:
        raise CollectionError("PARSE_FAILED", "document is not RSS 2.0 or Atom")
    for node in nodes:
        values: dict[str, str] = {}
        link = None
        enclosures: list[dict[str, Any]] = []
        for child in node:
            name = local(child.tag)
            value = " ".join("".join(child.itertext()).split())
            if name == "link":
                relation = child.attrib.get("rel", "alternate")
                candidate_link = child.attrib.get("href") or value
                if candidate_link and relation in {"alternate", ""} and link is None:
                    link = candidate_link
                elif candidate_link and relation == "enclosure":
                    enclosures.append({"url": urljoin(base_url, candidate_link),
                                       "mime": child.attrib.get("type", "application/octet-stream"),
                                       "length": child.attrib.get("length")})
            elif name == "enclosure" and child.attrib.get("url"):
                enclosures.append({"url": urljoin(base_url, child.attrib["url"]),
                                   "mime": child.attrib.get("type", "application/octet-stream"),
                                   "length": child.attrib.get("length")})
            elif name not in values and value:
                values[name] = value
        guid_url = values.get("guid", "")
        if not link and urlsplit(guid_url).scheme not in {"http", "https"}:
            continue
        candidate_url = link or guid_url
        parsed_candidate = urlsplit(urljoin(base_url, candidate_url))
        if parsed_candidate.scheme not in {"http", "https"} or not parsed_candidate.hostname:
            continue
        item_url = urljoin(base_url, candidate_url)
        raw_date = values.get("pubdate") or values.get("published") or values.get("updated")
        published = _parse_external_date(raw_date)
        enclosure = enclosures[0] if enclosures else None
        if enclosure:
            try:
                enclosure["url"] = canonicalize_url(enclosure["url"])
            except ValueError:
                enclosure = None
        media_type = (enclosure or {}).get("mime", "").lower()
        inferred_type = "audio" if media_type.startswith("audio/") else "video" if media_type.startswith("video/") else None
        metadata = {}
        if enclosure:
            metadata.update(enclosure_url=enclosure["url"], enclosure_mime=enclosure["mime"])
            try:
                metadata["enclosure_size_bytes"] = max(0, int(enclosure["length"])) if enclosure.get("length") else None
            except (TypeError, ValueError):
                metadata["enclosure_size_bytes"] = None
        if values.get("duration"):
            metadata["duration_seconds"] = _parse_duration(values["duration"])
        candidates.append(Candidate(url=item_url, title=values.get("title", ""),
                                    external_id=values.get("guid") or values.get("id"),
                                    published_at=published, summary=values.get("description") or values.get("summary"),
                                    source_url=item_url, feed_url=base_url,
                                    author=values.get("author") or values.get("creator"),
                                    platform=(urlsplit(item_url).hostname or "").lower().removeprefix("www."),
                                    item_type=inferred_type, metadata=metadata))
    return candidates, next_link


def _parse_duration(value: str) -> float | None:
    try:
        if ":" in value:
            parts = [float(part) for part in value.split(":")]
            seconds = 0.0
            for part in parts:
                seconds = seconds * 60 + part
            return seconds if seconds >= 0 else None
        seconds = float(value)
        return seconds if seconds >= 0 else None
    except (TypeError, ValueError):
        return None


class _TextExtractor(HTMLParser):
    BLOCKED = {"script", "style", "noscript", "svg"}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = []
        self.body = []
        self._blocked = 0
        self._in_title = False
    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self.BLOCKED:
            self._blocked += 1
        if tag == "title":
            self._in_title = True
        if tag in {"p", "div", "br", "li", "h1", "h2", "h3"}:
            self.body.append("\n")
    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self.BLOCKED and self._blocked:
            self._blocked -= 1
        if tag == "title":
            self._in_title = False
        if tag in {"p", "div", "br", "li", "h1", "h2", "h3"}:
            self.body.append("\n")
    def handle_data(self, data):
        if self._blocked:
            return
        cleaned = " ".join(data.split())
        if cleaned:
            (self.title if self._in_title else self.body).append(cleaned)


def extract_html(data: bytes) -> tuple[str, str]:
    parser = _TextExtractor()
    parser.feed(data.decode("utf-8", errors="replace"))
    return " ".join(parser.title).strip(), "\n".join(line.strip() for line in " ".join(parser.body).splitlines() if line.strip())


def _parse_external_date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            return None
        return normalize_utc_timestamp(parsed.isoformat())
    except (TypeError, ValueError, OverflowError):
        try:
            return normalize_utc_timestamp(value)
        except ValueError:
            return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _status_error(status: int) -> str:
    return "RATE_LIMITED" if status == 429 else "AUTH_REQUIRED" if status in {401, 403} else "UNAVAILABLE"


def _retry_delay(value: str | None, attempt: int) -> float | None:
    if value:
        try:
            delay = max(0.0, float(value))
            return delay if delay <= 3 else None
        except ValueError:
            try:
                when = email.utils.parsedate_to_datetime(value)
                delay = max(0.0, (when - datetime.now(when.tzinfo)).total_seconds())
                return delay if delay <= 3 else None
            except (TypeError, ValueError, OverflowError):
                pass
    return min(2 ** attempt, 3.0)


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return max(0.0, (when - datetime.now(when.tzinfo)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None
