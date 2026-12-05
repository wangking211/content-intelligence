"""Optional external service adapters; these never start or install services."""
from __future__ import annotations

import json
import os
import hashlib
import shutil
import subprocess
import tempfile
import time
import re
from typing import Any
from pathlib import Path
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
        self.max_pages = max(1, min(int(settings.get("max_pages", 5)), 10))

    def health(self) -> dict[str, Any]:
        result = self.client.get(self.base_url + "/healthz")
        return {"provider": self.name, "available": result.status == "ok", "status_code": result.status_code}

    def discover(self, source: dict[str, Any], checkpoint: dict[str, str] | None = None,
                 max_pages: int = 1, max_candidates: int = 500) -> tuple[list[Candidate], dict[str, str], FetchResult]:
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
        source_copy = {**source, "url": feed_url}
        provider = NativeRSSProvider(self.client)
        candidates, cursor, result = provider.discover(source_copy, checkpoint, self.max_pages, max_candidates)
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


def _run_bounded_cli(executable: str, arguments: list[str], timeout: float, max_output_bytes: int,
                     home_dir: str | None = None, cwd: str | Path | None = None) -> tuple[int, bytes, bytes, str]:
    resolved = executable if Path(executable).is_absolute() else shutil.which(executable)
    if not resolved or not Path(resolved).is_file():
        raise CollectionError("UNAVAILABLE", "configured provider executable is not available")
    base_env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP") if key in os.environ}
    with tempfile.TemporaryDirectory(prefix="ci-provider-") as sandbox:
        home = Path(home_dir).expanduser().resolve() if home_dir else Path(sandbox) / "home"
        home.mkdir(parents=True, exist_ok=True)
        env = {**base_env, "HOME": str(home), "USERPROFILE": str(home),
               "APPDATA": str(home / "AppData"), "LOCALAPPDATA": str(home / "AppData" / "Local"),
               "XDG_CONFIG_HOME": str(home / ".config"), "XDG_CACHE_HOME": str(home / ".cache"),
               "CI": "1", "NO_COLOR": "1"}
        run_dir = Path(cwd).resolve() if cwd else Path(sandbox)
        run_dir.mkdir(parents=True, exist_ok=True)
        stdout_path, stderr_path = Path(sandbox) / "stdout.bin", Path(sandbox) / "stderr.bin"
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
        try:
            with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
                process = subprocess.Popen([resolved, *arguments], cwd=run_dir, env=env,
                    stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, shell=False,
                    close_fds=True, start_new_session=(os.name != "nt"), creationflags=creationflags)
                deadline = time.monotonic() + timeout
                while process.poll() is None:
                    workdir_bytes = 0
                    if cwd is not None and run_dir.exists():
                        workdir_bytes = sum(path.stat().st_size for path in run_dir.rglob("*") if path.is_file())
                    if (stdout_path.stat().st_size > max_output_bytes or
                            stderr_path.stat().st_size > min(max_output_bytes, 64_000) or
                            workdir_bytes > max_output_bytes):
                        _terminate_process_tree(process)
                        raise CollectionError("OUTPUT_TOO_LARGE", "provider command output exceeded its configured limit")
                    if time.monotonic() >= deadline:
                        _terminate_process_tree(process)
                        raise CollectionError("TIMEOUT", "provider command exceeded its deadline")
                    time.sleep(0.02)
                process.wait()
            workdir_bytes = sum(path.stat().st_size for path in run_dir.rglob("*") if path.is_file()) if cwd is not None and run_dir.exists() else 0
            if (stdout_path.stat().st_size > max_output_bytes or
                    stderr_path.stat().st_size > min(max_output_bytes, 64_000) or workdir_bytes > max_output_bytes):
                raise CollectionError("OUTPUT_TOO_LARGE", "provider command output exceeded its configured limit")
            return process.returncode, stdout_path.read_bytes(), stderr_path.read_bytes(), resolved
        except OSError as exc:
            raise CollectionError("UNAVAILABLE", "provider executable could not be started") from exc


def _terminate_process_tree(process: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5, shell=False, check=False)
        else:
            import signal
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    if process.poll() is None:
        process.kill()
    process.wait()


def _cli_failure(stderr: bytes, return_code: int) -> CollectionError:
    message = stderr.decode("utf-8", errors="replace").lower()
    code = "RATE_LIMITED" if "429" in message or "rate limit" in message else (
        "AUTH_REQUIRED" if "unauthorized" in message or "forbidden" in message else "UNAVAILABLE")
    return CollectionError(code, f"provider command failed with exit code {return_code}")


class AgentReachProvider:
    """Read-only adapter for the documented `agent-reach read URL` command."""
    name = "agent_reach"
    capabilities = {"source_types": ["video", "repository", "social_post"], "fetch_item": True}
    _CHANNEL_HOSTS = {
        "github": {"github.com", "www.github.com"},
        "youtube": {"youtube.com", "www.youtube.com", "youtu.be", "m.youtube.com"},
        "bilibili": {"bilibili.com", "www.bilibili.com", "m.bilibili.com", "b23.tv"},
    }

    def __init__(self, settings: dict[str, Any], timeout: float, max_bytes: int):
        self.settings = settings
        self.executable = settings.get("executable", "agent-reach")
        self.timeout = min(float(settings.get("timeout_seconds", timeout)), timeout)
        self.max_bytes = min(int(settings.get("max_output_bytes", max_bytes)), max_bytes)
        self.allowed_actions = set(settings.get("allowed_actions", ["read"]))
        self.allowed_channels = set(settings.get("allowed_channels", []))
        if self.allowed_actions - {"read"}:
            raise CollectionError("UNSUPPORTED", "Agent Reach adapter only permits the read action")

    def health(self) -> dict[str, Any]:
        try:
            code, output, _, executable = _run_bounded_cli(self.executable, ["channels"], self.timeout, self.max_bytes)
            if code != 0 or not output.strip():
                raise CollectionError("UNAVAILABLE", "Agent Reach channels probe failed")
            if self.allowed_channels and not any(channel.encode("ascii") in output.lower() for channel in self.allowed_channels):
                raise CollectionError("PARSE_FAILED", "Agent Reach channels output did not list an allowed channel")
            version = None
            try:
                version_code, version_output, _, _ = _run_bounded_cli(self.executable, ["--version"], self.timeout, 4096)
                if version_code == 0:
                    version = version_output.decode("utf-8", errors="replace").strip()[:128] or None
            except CollectionError:
                pass
            return {"provider": self.name, "available": True, "executable": executable,
                    "version": version, "channels": sorted(self.allowed_channels)}
        except CollectionError as exc:
            return {"provider": self.name, "available": False, "error_code": exc.code}

    def discover(self, source: dict[str, Any], checkpoint: dict[str, str] | None = None):
        if "read" not in self.allowed_actions:
            raise CollectionError("UNSUPPORTED", "Agent Reach read action is not enabled")
        channel = self._channel_for(source["url"])
        if channel not in self.allowed_channels:
            raise CollectionError("UNSUPPORTED", f"Agent Reach channel is not explicitly allowed: {channel}")
        kind = source.get("item_type") or ("video" if channel in {"youtube", "bilibili"} else "repository")
        return [Candidate(source["url"], source_url=source["url"], item_type=kind, platform=channel,
                          metadata={"agent_reach_channel": channel})], checkpoint or {}, None

    def fetch(self, candidate: Candidate, policy: dict[str, Any] | None = None):
        channel = self._channel_for(candidate.url)
        if channel not in self.allowed_channels or "read" not in self.allowed_actions:
            raise CollectionError("UNSUPPORTED", "Agent Reach action/channel is not allowed")
        SafeHTTPClient(timeout=self.timeout, max_bytes=self.max_bytes).validate_public_url(candidate.url)
        code, output, stderr, executable = _run_bounded_cli(self.executable, ["read", candidate.url],
                                                             self.timeout, self.max_bytes)
        if code != 0:
            raise _cli_failure(stderr, code)
        if not output.strip():
            raise CollectionError("PARSE_FAILED", "Agent Reach returned empty output")
        payload: dict[str, Any] | None = None
        try:
            decoded = json.loads(output)
            payload = decoded if isinstance(decoded, dict) else None
        except json.JSONDecodeError:
            payload = None
        if payload is not None:
            if not set(payload) & {"title", "content", "text", "duration", "duration_seconds", "subtitles", "id", "external_id", "url", "metadata"}:
                raise CollectionError("PARSE_FAILED", "Agent Reach JSON output did not match a supported record shape")
            title = payload.get("title")
            published = payload.get("published_at")
            external_id = payload.get("id") or payload.get("external_id")
            author = payload.get("author") or payload.get("uploader")
            duration = payload.get("duration_seconds", payload.get("duration"))
            content = payload.get("content") or payload.get("text")
            language = payload.get("language")
            metadata = {"provider_output_format": "json"}
            if duration is not None:
                try:
                    metadata["duration_seconds"] = max(0, float(duration))
                except (ValueError, TypeError):
                    raise CollectionError("PARSE_FAILED", "Agent Reach duration was invalid")
            if language:
                metadata["language"] = language
            if payload.get("subtitles") is not None:
                metadata["subtitle_status"] = "available" if payload["subtitles"] else "unavailable"
            result_type = payload.get("type") if payload.get("type") in {"video", "webpage", "repository", "audio", "social_post", "article"} else None
        else:
            text = output.decode("utf-8", errors="replace").strip()
            if "\ufffd" in text:
                raise CollectionError("PARSE_FAILED", "Agent Reach output was not valid UTF-8")
            title = next((line.lstrip("# ").strip() for line in text.splitlines() if line.strip().startswith("#")), None)
            if not title:
                raise CollectionError("PARSE_FAILED", "Agent Reach text output did not contain a recognized Markdown title")
            published, duration, language, content, result_type = None, None, None, None, None
            external_id, author = None, None
            metadata = {"provider_output_format": "text"}
        metadata.update({"provider_provenance": "agent-reach-cli", "provider_executable": Path(executable).name,
                         "raw_output_sha256": hashlib.sha256(output).hexdigest(), "raw_output_bytes": len(output)})
        permission = bool((policy or {}).get("permission_basis")) and (policy or {}).get("content_mode") == "permitted_fulltext"
        content_text = (str(content) if content else output.decode("utf-8", errors="replace").strip()) if permission else None
        return FetchResult("ok", candidate.url, _now(), 200, output), {
            "status": "processed" if content_text else "metadata_only", "type": result_type,
            "title": str(title or candidate.title or "").strip(), "published_at": published,
            "external_id": external_id, "author": author,
            "content": content_text, "source_url": candidate.url,
            "provider_provenance": "agent-reach-cli", "metadata": metadata}

    def _channel_for(self, url: str) -> str:
        host = (urlsplit(url).hostname or "").lower()
        for channel, hosts in self._CHANNEL_HOSTS.items():
            if host in hosts or ("*" in hosts and host):
                return channel
        raise CollectionError("UNSUPPORTED", "URL does not match a supported public Agent Reach channel")


class YtDlpProvider:
    """yt-dlp metadata and opt-in subtitle adapter; never downloads media."""
    name = "yt_dlp"
    capabilities = {"source_types": ["video"], "fetch_item": True}

    def __init__(self, settings: dict[str, Any], timeout: float, max_bytes: int):
        self.settings = settings
        self.executable = settings.get("executable", "yt-dlp")
        self.timeout = min(float(settings.get("timeout_seconds", timeout)), timeout)
        self.max_bytes = min(int(settings.get("max_output_bytes", max_bytes)), max_bytes)
        self.max_subtitle_bytes = min(int(settings.get("max_subtitle_bytes", 1_000_000)), 10_000_000)
        self.target_guard = SafeHTTPClient(timeout, max_bytes)

    def health(self):
        try:
            code, output, _, executable = _run_bounded_cli(self.executable, ["--version"], self.timeout, 4096)
            if code != 0 or not output.strip():
                raise CollectionError("UNAVAILABLE", "yt-dlp version probe failed")
            return {"provider": self.name, "available": True, "version": output.decode("utf-8", errors="replace").strip()[:128],
                    "executable": executable}
        except CollectionError as exc:
            return {"provider": self.name, "available": False, "error_code": exc.code}

    def discover(self, source: dict[str, Any], checkpoint: dict[str, str] | None = None):
        host = (urlsplit(source["url"]).hostname or "").lower().removeprefix("www.")
        platform = "youtube" if host in {"youtube.com", "youtu.be", "m.youtube.com"} else host
        if host in {"bilibili.com", "m.bilibili.com", "b23.tv"}:
            platform = "bilibili"
        return [Candidate(source["url"], source_url=source["url"], item_type="video", platform=platform)], checkpoint or {}, None

    def fetch(self, candidate: Candidate, policy: dict[str, Any] | None = None):
        self.target_guard.validate_public_url(candidate.url)
        args = ["--ignore-config", "--no-warnings", "--no-playlist", "--dump-single-json", "--skip-download", candidate.url]
        code, output, stderr, executable = _run_bounded_cli(self.executable, args, self.timeout, self.max_bytes)
        if code != 0:
            raise _cli_failure(stderr, code)
        try:
            info = json.loads(output)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CollectionError("PARSE_FAILED", "yt-dlp did not return one valid JSON object") from exc
        if not isinstance(info, dict) or info.get("_type") == "playlist":
            raise CollectionError("PARSE_FAILED", "yt-dlp result is not a single video object")
        subtitles = info.get("subtitles") or {}
        automatic = info.get("automatic_captions") or {}
        all_subs = {**automatic, **subtitles}
        language = info.get("language") or next(iter(subtitles or automatic), None)
        metadata = {"duration_seconds": info.get("duration") if isinstance(info.get("duration"), (int, float)) and info.get("duration") >= 0 else None,
                    "language": language, "subtitle_status": "available" if all_subs else "unavailable",
                    "subtitle_reason": None if all_subs else "no subtitles reported by yt-dlp",
                    "uploader": info.get("uploader"), "provider_executable": Path(executable).name,
                    "provider_version": None, "subtitle_languages": sorted(all_subs)[:100]}
        assets = []
        # Subtitle downloads are an explicit, rights-gated opt-in; video and audio are never downloaded.
        if (policy or {}).get("include_subtitles") is True and self.settings.get("include_subtitles") is True and (policy or {}).get("content_mode") == "permitted_fulltext" and (policy or {}).get("permission_basis"):
            languages = (policy or {}).get("subtitle_languages") or self.settings.get("subtitle_languages", ["en", "en.*"])
            if not isinstance(languages, list) or not languages or any(not isinstance(x, str) or not __import__("re").fullmatch(r"[A-Za-z0-9.*_-]{1,32}", x) for x in languages):
                raise CollectionError("POLICY_DENIED", "subtitle_languages must be a bounded list of simple language tags")
            with tempfile.TemporaryDirectory(prefix="ci-subs-") as directory:
                output_template = str(Path(directory) / "%(id)s.%(ext)s")
                import fnmatch
                selected_original = any(fnmatch.fnmatchcase(available, selector) for available in subtitles for selector in languages)
                subtitle_switch = "--write-subs" if selected_original else "--write-auto-subs"
                subtitle_kind = "original" if selected_original else "auto"
                subtitle_args = ["--ignore-config", "--no-warnings", "--no-playlist", "--skip-download",
                    subtitle_switch, "--sub-langs", ",".join(languages),
                    "--sub-format", "vtt", "-o", output_template, candidate.url]
                sub_code, _, sub_stderr, _ = _run_bounded_cli(self.executable, subtitle_args, self.timeout,
                    min(self.max_bytes, self.max_subtitle_bytes), cwd=directory)
                if sub_code != 0:
                    raise _cli_failure(sub_stderr, sub_code)
                files = sorted(Path(directory).glob("*.vtt"))
                total = sum(path.stat().st_size for path in files)
                if total > self.max_subtitle_bytes:
                    raise CollectionError("RESPONSE_TOO_LARGE", "subtitle assets exceed configured size limit")
                for file_path in files[:20]:
                    body = file_path.read_bytes()
                    if len(body) > self.max_subtitle_bytes:
                        raise CollectionError("RESPONSE_TOO_LARGE", "subtitle asset exceeds configured size limit")
                    lang = file_path.stem.rsplit(".", 1)[-1]
                    segments = _parse_vtt(body.decode("utf-8", errors="replace"))
                    if not segments:
                        raise CollectionError("PARSE_FAILED", "downloaded VTT did not contain valid ordered cues")
                    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", str(info.get("id") or "video"))[:80] or "video"
                    path = f"subtitles/{lang}.vtt"
                    assets.append({"type": "subtitle", "path": path, "mime": "text/vtt; charset=utf-8",
                        "sha256": hashlib.sha256(body).hexdigest(), "size_bytes": len(body),
                        "rights_status": "permitted", "permission_basis": (policy or {}).get("permission_basis"),
                        "kind": subtitle_kind, "language": lang, "timebase": "milliseconds",
                        "segments": segments, "origin_url": candidate.url,
                        "content": body})
            metadata["subtitle_status"] = "available" if assets else "unavailable"
            if not assets:
                metadata["subtitle_reason"] = "provider reported no downloadable subtitle for the selected languages"
        item_timestamp = info.get("release_timestamp") or info.get("timestamp")
        published = None
        if isinstance(item_timestamp, (int, float)):
            from datetime import datetime, timezone
            published = datetime.fromtimestamp(item_timestamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        version_code, version_output, version_stderr, _ = _run_bounded_cli(self.executable, ["--version"], self.timeout, 4096)
        if version_code != 0 or not version_output.strip():
            raise _cli_failure(version_stderr, version_code)
        metadata["provider_version"] = version_output.decode("utf-8", errors="replace").strip()[:128]
        metadata["provider_provenance"] = "yt-dlp-cli"
        return FetchResult("ok", candidate.url, _now(), 200, output), {
            "status": "partial" if not all_subs else "metadata_only", "type": "video",
            "title": str(info.get("title") or candidate.title), "source_url": candidate.url,
            "external_id": info.get("id"), "author": info.get("uploader"),
            "published_at": published, "metadata": metadata, "assets": assets,
            "provider_provenance": "yt-dlp-cli"}


def _parse_vtt(text: str) -> list[dict[str, Any]]:
    timestamp = re.compile(r"(?:(?:(\d{2,}):)?(\d{2}):(\d{2})|(\d{2}):(\d{2}))[.,](\d{3})")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    segments = []
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        if "-->" not in line:
            index += 1
            continue
        left, _, right = line.partition("-->")
        right = right.strip().split()[0] if right.strip() else ""
        left = left.strip().split()[0] if left.strip() else ""
        start_match, end_match = timestamp.fullmatch(left), timestamp.fullmatch(right)
        index += 1
        body = []
        while index < len(lines) and lines[index].strip():
            body.append(lines[index].strip())
            index += 1
        if not start_match or not end_match:
            continue
        def to_ms(match):
            if match.group(4) is not None:
                hours, minutes, seconds, millis = 0, int(match.group(4)), int(match.group(5)), int(match.group(6))
            else:
                hours, minutes, seconds, millis = int(match.group(1) or 0), int(match.group(2)), int(match.group(3)), int(match.group(6))
            return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis
        start_ms, end_ms = to_ms(start_match), to_ms(end_match)
        if end_ms >= start_ms and body:
            segments.append({"start_ms": start_ms, "end_ms": end_ms, "text": " ".join(body)})
    return segments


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
            "agent_reach": self._agent_reach,
            "yt_dlp": self._yt_dlp,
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

    def _agent_reach(self):
        return AgentReachProvider(self.settings.get("agent_reach", {}), self.policy.get("timeout_seconds", 30), self.policy.get("max_response_bytes", 10_485_760))

    def _yt_dlp(self):
        return YtDlpProvider(self.settings.get("yt_dlp", {}), self.policy.get("timeout_seconds", 30), self.policy.get("max_response_bytes", 10_485_760))
