"""Optional external service adapters; these never start or install services."""
from __future__ import annotations

import json
import os
from typing import Any
from urllib.parse import urljoin, urlsplit

from content_intelligence.sources import (
    Candidate, CollectionError, FetchResult, HTTPProvider, NativeRSSProvider, SafeHTTPClient,
    _now, _parse_feed,
)


class RSSHubProvider:
    name = "rsshub"
    version = "REST"
    capabilities = {"source_types": ["rss", "atom", "feed"], "fetch_item": False}

    def __init__(self, settings: dict[str, Any], timeout: float, max_bytes: int):
        self.settings = settings
        self.base_url = settings["base_url"].rstrip("/")
        host = urlsplit(self.base_url).hostname
        if not host or host.lower() not in {h.lower() for h in settings.get("allow_hosts", [])}:
            raise CollectionError("POLICY_DENIED", "RSSHub base host must be in the exact allow_hosts list")
        self.client = SafeHTTPClient(timeout, max_bytes, {host}, max_redirects=0)

    def health(self) -> dict[str, Any]:
        result = self.client.get(self.base_url + "/healthz")
        return {"provider": self.name, "available": result.status == "ok", "status_code": result.status_code}

    def discover(self, source: dict[str, Any], checkpoint: dict[str, str] | None = None,
                 max_pages: int = 1) -> tuple[list[Candidate], dict[str, str], FetchResult]:
        route = source.get("route")
        if route not in self.settings.get("allowed_routes", []):
            raise CollectionError("POLICY_DENIED", "RSSHub route is not explicitly allowed")
        feed_url = self.base_url + route
        headers = {}
        if checkpoint and checkpoint.get("etag"):
            headers["If-None-Match"] = checkpoint["etag"]
        if checkpoint and checkpoint.get("last_modified"):
            headers["If-Modified-Since"] = checkpoint["last_modified"]
        token_ref = self.settings.get("token_env")
        token = os.environ.get(token_ref, "") if token_ref else ""
        if token:
            headers["Authorization"] = f"Bearer {token}"
        result = self.client.get(feed_url, headers)
        if result.status == "not_modified":
            return [], checkpoint or {}, result
        if result.status != "ok":
            raise CollectionError(result.error_code or "UNAVAILABLE", result.message or "RSSHub request failed")
        candidates, _ = _parse_feed(result.body, feed_url)
        for candidate in candidates:
            candidate.source_url = feed_url
        cursor = {"etag": result.headers.get("etag", ""), "last_modified": result.headers.get("last-modified", "")}
        return candidates, cursor, result

    def fetch(self, candidate: Candidate, policy: dict[str, Any] | None = None):
        raise CollectionError("UNSUPPORTED", "RSSHub emits feed metadata; it does not fetch article bodies")


class Crawl4AIProvider:
    name = "crawl4ai"
    capabilities = {"source_types": ["webpage"], "fetch_item": True}

    def __init__(self, settings: dict[str, Any], timeout: float, max_bytes: int):
        if settings.get("network_isolation") is not True:
            raise CollectionError("POLICY_DENIED", "Crawl4AI requires explicitly confirmed service network isolation")
        self.settings = settings
        self.base_url = settings["base_url"].rstrip("/")
        host = urlsplit(self.base_url).hostname
        if not host or host.lower() not in {h.lower() for h in settings.get("allow_hosts", [])}:
            raise CollectionError("POLICY_DENIED", "Crawl4AI endpoint host must be in the exact allow_hosts list")
        self.client = SafeHTTPClient(timeout, min(max_bytes, settings.get("max_output_bytes", max_bytes)), {host}, max_redirects=0)
        self.target_guard = SafeHTTPClient(timeout, max_bytes)

    def health(self) -> dict[str, Any]:
        result = self.client.get(self.base_url + "/health")
        return {"provider": self.name, "available": result.status == "ok", "status_code": result.status_code}

    def discover(self, source: dict[str, Any], checkpoint: dict[str, str] | None = None):
        return [Candidate(source["url"], source_url=source["url"])], checkpoint or {}, None

    def fetch(self, candidate: Candidate, policy: dict[str, Any] | None = None):
        target = urlsplit(candidate.url)
        if target.scheme not in {"http", "https"} or not target.hostname or target.username or target.password:
            raise CollectionError("POLICY_DENIED", "Crawl4AI target must be a credential-free HTTP(S) URL")
        self.target_guard.validate_public_url(candidate.url)
        token_ref = self.settings.get("token_env")
        token = os.environ.get(token_ref, "") if token_ref else ""
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        request = {"urls": [candidate.url],
                   "browser_config": {"type": "BrowserConfig", "params": {"headless": True}},
                   "crawler_config": {"type": "CrawlerRunConfig", "params": {"stream": False, "cache_mode": "bypass"}}}
        result = self.client.post_json(self.base_url + "/crawl", request, headers)
        if result.status != "ok":
            return result, {"status": "failed", "title": candidate.title}
        try:
            payload = json.loads(result.body)
            first = payload["results"][0]
            if not first.get("success", False):
                raise CollectionError("PARSE_FAILED", "Crawl4AI returned an unsuccessful result")
            markdown = first.get("markdown", "")
            if isinstance(markdown, dict):
                markdown = markdown.get("fit_markdown") or markdown.get("raw_markdown") or ""
            metadata = first.get("metadata") or {}
            text = str(markdown)
            mode = (policy or {}).get("content_mode")
            permitted = mode == "permitted_fulltext" and (policy or {}).get("permission_basis")
            return result, {"status": "processed" if permitted and text else "metadata_only",
                            "title": metadata.get("title") or candidate.title,
                            "content": text if permitted else None,
                            "source_url": candidate.url, "fetched_at": _now(),
                            "provider_provenance": "crawl4ai-rest"}
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise CollectionError("PARSE_FAILED", "Crawl4AI response did not match the documented results shape") from exc


class ProviderRegistry:
    """Static provider allowlist; user configuration cannot import code."""
    def __init__(self, settings: dict[str, Any], policy: dict[str, Any]):
        self.settings = settings
        self.policy = policy
        self._factories = {
            "native_rss": self._native,
            "http": self._http,
            "rsshub": self._rsshub,
            "crawl4ai": self._crawl4ai,
        }

    def create(self, name: str):
        factory = self._factories.get(name)
        if factory is None:
            raise CollectionError("UNSUPPORTED", f"provider is not implemented: {name}")
        return factory()

    def names(self) -> tuple[str, ...]:
        return tuple(self._factories)

    def _native(self):
        return NativeRSSProvider(SafeHTTPClient(self.policy.get("timeout_seconds", 30),
            self.policy.get("max_response_bytes", 10_485_760), set(self.settings.get("native_rss", {}).get("allow_hosts", []))))

    def _http(self):
        return HTTPProvider(SafeHTTPClient(self.policy.get("timeout_seconds", 30), self.policy.get("max_response_bytes", 10_485_760),
                                           set(self.settings.get("http", {}).get("allow_hosts", []))))

    def _rsshub(self):
        return RSSHubProvider(self.settings.get("rsshub", {}), self.policy.get("timeout_seconds", 30), self.policy.get("max_response_bytes", 10_485_760))

    def _crawl4ai(self):
        return Crawl4AIProvider(self.settings.get("crawl4ai", {}), self.policy.get("timeout_seconds", 30), self.policy.get("max_response_bytes", 10_485_760))
