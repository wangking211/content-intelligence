"""ContentItem v1 schema validation and asset integrity checks."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from jsonschema import Draft202012Validator, FormatChecker

_SCHEMA_PATH = Path(__file__).with_name("schemas") / "content-item.schema.json"
_SCHEMA = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
_VALIDATOR = Draft202012Validator(_SCHEMA, format_checker=FormatChecker())


class ContentItemValidationError(ValueError):
    """Raised when a ContentItem or referenced asset is invalid."""


def canonicalize_url(url: str) -> str:
    """Normalize URL identity without dropping semantic query parameters."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("source URL must be an absolute HTTP(S) URL")
    if parts.username is not None or parts.password is not None:
        raise ValueError("source URL must not contain credentials")
    sensitive = {"token", "access_token", "auth", "authorization", "api_key", "apikey", "key", "secret",
                 "client_secret", "signature", "sig", "password", "passwd", "cookie", "session"}
    for name, _ in parse_qsl(parts.query, keep_blank_values=True):
        normalized = name.lower().replace("-", "_")
        if normalized in sensitive or normalized.endswith(("_token", "_key", "_secret", "_signature")):
            raise ValueError("source URL must not contain credential query parameters")
    host = parts.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("source URL has an invalid port") from exc
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        host = f"{host}:{port}"
    return urlunsplit((scheme, host, parts.path or "/", parts.query, ""))


def normalize_utc_timestamp(value: str | None) -> str | None:
    """Normalize an offset-aware timestamp to UTC Z; unknown remains null."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("timestamp must be ISO 8601 with an explicit timezone") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def content_identity(item: dict[str, Any]) -> str:
    """Return stable source identity independent of the collection provider."""
    source = item.get("source", {})
    platform = source.get("platform")
    external_id = source.get("external_id")
    if platform and external_id:
        raw = f"platform:{platform.strip().lower()}:{external_id.strip()}"
    else:
        raw = "url:" + canonicalize_url(source.get("url", ""))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_content_item(item: Any, asset_root: str | Path | None = None) -> list[str]:
    """Validate schema and asset path syntax; verify bytes when root is supplied."""
    errors = [f"{_format_path(error.absolute_path)}: {error.message}"
              for error in _VALIDATOR.iter_errors(item)]
    if not isinstance(item, dict):
        return errors
    source_url = item.get("source", {}).get("url")
    try:
        canonicalize_url(source_url)
    except (ValueError, AttributeError) as exc:
        if "credential query" in str(exc):
            errors.append("source.url: must not contain credential query parameters")
        else:
            errors.append("source.url: must be an absolute HTTP(S) URL without credentials")
    source = item.get("source", {})
    if source.get("publisher_url") is not None:
        try:
            canonicalize_url(source["publisher_url"])
        except (ValueError, AttributeError):
            errors.append("source.publisher_url: must be an absolute HTTP(S) URL without credentials")
    for label, timestamp in (("fetched_at", item.get("fetched_at")), ("source.published_at", source.get("published_at"))):
        if timestamp is not None:
            try:
                normalize_utc_timestamp(timestamp)
            except (TypeError, ValueError):
                errors.append(f"{label}: must be ISO 8601 with an explicit timezone")
    assets = item.get("assets", [])
    previous_start = -1
    for index, asset in enumerate(assets if isinstance(assets, list) else []):
        if not isinstance(asset, dict):
            continue
        start, end = asset.get("start_ms"), asset.get("end_ms")
        if (start is None) != (end is None):
            errors.append(f"assets[{index}]: start_ms and end_ms must be supplied together")
        elif isinstance(start, int) and isinstance(end, int) and not isinstance(start, bool) and not isinstance(end, bool):
            if start < 0 or end < start:
                errors.append(f"assets[{index}]: transcript time range is invalid")
            if start < previous_start:
                errors.append(f"assets[{index}].start_ms: transcript segments must be ordered")
            previous_start = start
        segments = asset.get("segments", [])
        if isinstance(segments, list):
            prior_start = -1
            for segment_index, segment in enumerate(segments):
                if not isinstance(segment, dict):
                    continue
                segment_start, segment_end = segment.get("start_ms"), segment.get("end_ms")
                if isinstance(segment_start, int) and isinstance(segment_end, int) and not isinstance(segment_start, bool) and not isinstance(segment_end, bool):
                    if segment_start < 0 or segment_end < segment_start:
                        errors.append(f"assets[{index}].segments[{segment_index}]: time range is invalid")
                    if segment_start < prior_start:
                        errors.append(f"assets[{index}].segments[{segment_index}].start_ms: segments must be ordered")
                    prior_start = segment_start
    root = Path(asset_root).resolve() if asset_root is not None else None
    for index, asset in enumerate(assets if isinstance(assets, list) else []):
        path = asset.get("path") if isinstance(asset, dict) else None
        if not isinstance(path, str) or not _is_safe_relative_asset_path(path):
            errors.append(f"assets[{index}].path: must be a safe relative POSIX path")
            continue
        if root is None:
            continue
        target = (root / Path(*PurePosixPath(path).parts)).resolve()
        if not target.is_relative_to(root):
            errors.append(f"assets[{index}].path: resolves outside asset root")
            continue
        if not target.is_file():
            errors.append(f"assets[{index}].path: file does not exist")
            continue
        digest, size = _digest_file(target)
        if digest != asset["sha256"]:
            errors.append(f"assets[{index}].sha256: does not match file content")
        if size != asset["size_bytes"]:
            errors.append(f"assets[{index}].size_bytes: does not match file size")
    return errors


def _is_safe_relative_asset_path(path: str) -> bool:
    if not path or "\\" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        return False
    parts = path.split("/")
    return all(part not in {"", ".", ".."} for part in parts)


def require_valid_content_item(item: Any, asset_root: str | Path | None = None) -> None:
    errors = validate_content_item(item, asset_root)
    if errors:
        raise ContentItemValidationError("invalid ContentItem:\n- " + "\n- ".join(errors))


def content_revision_hash(item: dict[str, Any]) -> str:
    """Hash semantic fields only; transport and storage changes do not revise content."""
    source = item.get("source", {})
    assets = [{key: asset.get(key) for key in ("type", "mime", "sha256", "rights_status", "language", "kind",
                                                "start_ms", "end_ms", "origin_url", "model", "model_version") if key in asset}
              for asset in item.get("assets", [])]
    metadata = item.get("metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
    payload = {
        "type": item.get("type"), "title": item.get("title"),
        "summary": item.get("summary", metadata.get("summary")),
        "content": item.get("content_hash", item.get("body_hash", item.get("content_text"))),
        "stable_metadata": {key: metadata[key] for key in
                             ("description", "language", "duration_seconds", "subtitle_status", "subtitle_reason",
                              "subtitle_languages", "channel", "author", "category", "enclosure_url", "enclosure_mime", "enclosure_size_bytes")
                             if key in metadata},
        "published_at": normalize_utc_timestamp(source.get("published_at")),
        "author": source.get("author"),
        "assets": sorted(assets, key=lambda value: json.dumps(value, sort_keys=True)),
        "rights": item.get("rights"), "status": item.get("status"),
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _digest_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def _format_path(path: Iterable[Any]) -> str:
    parts = list(path)
    return ".".join(str(part) for part in parts) if parts else "$"


