"""Configuration loading and validation for Content Intelligence."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml


class ConfigError(ValueError):
    """Raised when a configuration is invalid."""


PROVIDERS = {"native_rss", "http", "rsshub", "crawl4ai", "agent_reach"}
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{0,62})$")
SOURCE_TYPES = {"rss", "atom", "feed", "webpage", "video"}


def load_config(path: str | Path) -> dict[str, Any]:
    config_path = Path(path).expanduser().resolve()
    if not config_path.is_file():
        raise ConfigError(f"config file not found: {config_path}")
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read config: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("config root must be a mapping")
    validate_config(data)
    data["_config_dir"] = str(config_path.parent)
    return data


def validate_config(data: dict[str, Any]) -> None:
    if data.get("schema_version") != "1.0":
        raise ConfigError("schema_version must be '1.0'")
    storage = data.get("storage")
    if not isinstance(storage, dict) or storage.get("mode") not in {"file", "sqlite", "hybrid"}:
        raise ConfigError("storage.mode must be file, sqlite, or hybrid")
    if not isinstance(storage.get("root"), str) or not storage["root"].strip():
        raise ConfigError("storage.root must be a non-empty path")
    providers = data.get("providers", {})
    if not isinstance(providers, dict):
        raise ConfigError("providers must be a mapping")
    unknown_providers = set(providers) - PROVIDERS
    if unknown_providers:
        raise ConfigError(f"providers contains unknown provider(s): {', '.join(sorted(unknown_providers))}")
    policy = data.get("policy", {})
    if not isinstance(policy, dict):
        raise ConfigError("policy must be a mapping")
    _positive_number(policy.get("timeout_seconds", 30), "policy.timeout_seconds")
    _positive_int(policy.get("max_response_bytes", 10_485_760), "policy.max_response_bytes")
    _positive_int(policy.get("max_concurrency", 2), "policy.max_concurrency")
    mode = policy.get("content_mode", "metadata_only")
    if mode not in {"metadata_only", "permitted_fulltext"}:
        raise ConfigError("policy.content_mode must be metadata_only or permitted_fulltext")
    if mode == "permitted_fulltext" and not policy.get("permission_basis"):
        raise ConfigError("policy.permission_basis is required for permitted_fulltext")

    datasets = data.get("datasets")
    if not isinstance(datasets, list):
        raise ConfigError("datasets must be a list")
    dataset_ids: set[str] = set()
    for index, dataset in enumerate(datasets):
        where = f"datasets[{index}]"
        if not isinstance(dataset, dict):
            raise ConfigError(f"{where} must be a mapping")
        dataset_id = dataset.get("id")
        _validate_slug(dataset_id, f"{where}.id")
        if dataset_id in dataset_ids:
            raise ConfigError(f"duplicate {where}.id: {dataset_id}")
        dataset_ids.add(dataset_id)
        if "interval_seconds" in dataset:
            _positive_int(dataset["interval_seconds"], f"{where}.interval_seconds")
        sources = dataset.get("sources", [])
        if not isinstance(sources, list):
            raise ConfigError(f"{where}.sources must be a list")
        source_ids: set[str] = set()
        for source_index, source in enumerate(sources):
            source_where = f"{where}.sources[{source_index}]"
            if not isinstance(source, dict):
                raise ConfigError(f"{source_where} must be a mapping")
            for field in ("id", "type", "url", "provider"):
                if field not in source:
                    raise ConfigError(f"{source_where}.{field} is required")
            _validate_slug(source["id"], f"{source_where}.id")
            if source["id"] in source_ids:
                raise ConfigError(f"duplicate {source_where}.id: {source['id']}")
            source_ids.add(source["id"])
            if source["type"] not in SOURCE_TYPES:
                raise ConfigError(f"{source_where}.type must be one of {', '.join(sorted(SOURCE_TYPES))}")
            if source["provider"] not in PROVIDERS:
                raise ConfigError(f"{source_where}.provider is unknown: {source['provider']}")
            _validate_source_url(source["url"], f"{source_where}.url")
            if "enabled" in source and not isinstance(source["enabled"], bool):
                raise ConfigError(f"{source_where}.enabled must be boolean")
            if "interval_seconds" in source:
                _positive_int(source["interval_seconds"], f"{source_where}.interval_seconds")
            if source["provider"] == "native_rss" and source["type"] not in {"rss", "atom", "feed"}:
                raise ConfigError(f"{source_where}: native_rss supports feed source types only")
            if source["provider"] == "http" and source["type"] not in {"webpage", "video"}:
                raise ConfigError(f"{source_where}: http supports webpage or video source types")


def _validate_slug(value: Any, field: str) -> None:
    if not isinstance(value, str) or not SLUG_RE.fullmatch(value) or value in {".", ".."}:
        raise ConfigError(f"{field} must be a safe lowercase slug (letters, digits, _ and -)")


def _validate_source_url(value: Any, field: str) -> None:
    if not isinstance(value, str):
        raise ConfigError(f"{field} must be a URL")
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ConfigError(f"{field} must be an absolute HTTP(S) URL")
    if parts.username is not None or parts.password is not None:
        raise ConfigError(f"{field} must not include credentials")


def _positive_int(value: Any, field: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{field} must be a positive integer")


def _positive_number(value: Any, field: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ConfigError(f"{field} must be a positive number")


def resolve_data_root(config: dict[str, Any]) -> Path:
    root = Path(config["storage"]["root"]).expanduser()
    if not root.is_absolute():
        root = Path(config["_config_dir"]) / root
    return root.resolve()
