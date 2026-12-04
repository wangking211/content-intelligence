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
    provider_fields = {
        "native_rss": {"enabled", "allow_hosts"}, "http": {"enabled", "allow_hosts"},
        "rsshub": {"enabled", "base_url", "allow_hosts", "allowed_routes", "token_env"},
        "crawl4ai": {"enabled", "base_url", "allow_hosts", "network_isolation", "token_env", "max_output_bytes"},
        "agent_reach": {"enabled", "executable", "timeout_seconds", "max_output_bytes", "allowed_actions", "allowed_channels"},
    }
    for name, settings in providers.items():
        where = f"providers.{name}"
        if not isinstance(settings, dict):
            raise ConfigError(f"{where} must be a mapping")
        extra = set(settings) - provider_fields[name]
        if extra:
            raise ConfigError(f"{where} has unknown option(s): {', '.join(sorted(extra))}")
        if "enabled" in settings and not isinstance(settings["enabled"], bool):
            raise ConfigError(f"{where}.enabled must be boolean")
        if "allow_hosts" in settings and (not isinstance(settings["allow_hosts"], list) or not all(isinstance(x, str) and x for x in settings["allow_hosts"])):
            raise ConfigError(f"{where}.allow_hosts must be a list of exact hostnames")
        if "token_env" in settings and (not isinstance(settings["token_env"], str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", settings["token_env"])):
            raise ConfigError(f"{where}.token_env must name an environment variable; never put tokens in config")
        if name in {"rsshub", "crawl4ai"} and settings.get("enabled"):
            _validate_source_url(settings.get("base_url"), f"{where}.base_url")
            endpoint_host = urlsplit(settings["base_url"]).hostname.lower()
            if endpoint_host not in {host.lower() for host in settings.get("allow_hosts", [])}:
                raise ConfigError(f"{where}.base_url host must appear in exact allow_hosts")
            if name == "rsshub":
                routes = settings.get("allowed_routes")
                if not isinstance(routes, list) or not routes or any(not isinstance(route, str) or not re.fullmatch(r"/[A-Za-z0-9_./-]+", route) or ".." in route.split("/") for route in routes):
                    raise ConfigError(f"{where}.allowed_routes must be explicit safe route paths")
            else:
                if settings.get("network_isolation") is not True:
                    raise ConfigError(f"{where}.network_isolation must be true before enabling Crawl4AI")
                _positive_int(settings.get("max_output_bytes", 2_000_000), f"{where}.max_output_bytes")
        if name == "agent_reach" and settings.get("enabled"):
            if not isinstance(settings.get("executable"), str) or not settings["executable"].strip():
                raise ConfigError(f"{where}.executable is required when enabled")
            _positive_number(settings.get("timeout_seconds", 20), f"{where}.timeout_seconds")
            _positive_int(settings.get("max_output_bytes", 2_000_000), f"{where}.max_output_bytes")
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
            source_fields = {"id", "type", "url", "provider", "enabled", "interval_seconds", "allow_hosts",
                             "route", "title", "platform", "rights_status", "rights_notes", "permission_basis",
                             "publisher_url"}
            extra_source = set(source) - source_fields
            if extra_source:
                raise ConfigError(f"{source_where} has unknown option(s): {', '.join(sorted(extra_source))}")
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
            if "allow_hosts" in source and (not isinstance(source["allow_hosts"], list) or not all(isinstance(host, str) and host for host in source["allow_hosts"])):
                raise ConfigError(f"{source_where}.allow_hosts must be a list of exact hostnames")
            if "enabled" in source and not isinstance(source["enabled"], bool):
                raise ConfigError(f"{source_where}.enabled must be boolean")
            if "interval_seconds" in source:
                _positive_int(source["interval_seconds"], f"{source_where}.interval_seconds")
            if source["provider"] == "native_rss" and source["type"] not in {"rss", "atom", "feed"}:
                raise ConfigError(f"{source_where}: native_rss supports feed source types only")
            if source["provider"] == "http" and source["type"] not in {"webpage", "video"}:
                raise ConfigError(f"{source_where}: http supports webpage or video source types")
            if source["provider"] == "rsshub":
                if source["type"] not in {"rss", "atom", "feed"}:
                    raise ConfigError(f"{source_where}: rsshub supports feed source types only")
                route = source.get("route")
                allowed = providers.get("rsshub", {}).get("allowed_routes", [])
                if not isinstance(route, str) or route not in allowed:
                    raise ConfigError(f"{source_where}.route must match an explicitly allowed RSSHub route")
            if source["provider"] == "crawl4ai" and source["type"] != "webpage":
                raise ConfigError(f"{source_where}: crawl4ai supports webpage sources only")
            if source.get("rights_status", "unknown") not in {"unknown", "permitted", "restricted"}:
                raise ConfigError(f"{source_where}.rights_status must be unknown, permitted, or restricted")
            if source.get("rights_status") == "permitted" and not source.get("permission_basis"):
                raise ConfigError(f"{source_where}.permission_basis is required for permitted rights")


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
