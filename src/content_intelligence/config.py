"""Configuration loading and validation for Content Intelligence."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from content_intelligence.content_item import canonicalize_url
from content_intelligence.scheduling import effective_schedule


class ConfigError(ValueError):
    """Raised when a configuration is invalid."""


PROVIDERS = {"native_rss", "http", "rsshub", "crawl4ai", "agent_reach", "yt_dlp"}
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{0,62})$")
SOURCE_TYPES = {"rss", "atom", "feed", "webpage", "video", "audio", "repository", "social_post", "document"}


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
    data["_config_path"] = str(config_path)
    return data


def validate_config(data: dict[str, Any]) -> None:
    if data.get("schema_version") != "1.0":
        raise ConfigError("schema_version must be '1.0'")
    storage = data.get("storage")
    if not isinstance(storage, dict) or storage.get("mode") not in {"file", "sqlite", "hybrid", "postgres"}:
        raise ConfigError("storage.mode must be file, sqlite, hybrid, or postgres")
    if not isinstance(storage.get("root"), str) or not storage["root"].strip():
        raise ConfigError("storage.root must be a non-empty path")
    _positive_int(storage.get("max_asset_bytes", 25_000_000), "storage.max_asset_bytes")
    if storage.get("max_asset_bytes", 25_000_000) > 25_000_000:
        raise ConfigError("storage.max_asset_bytes cannot exceed the 25 MB hard limit")
    if storage.get("mode") == "postgres":
        dsn_env = storage.get("dsn_env", "CONTENT_INTELLIGENCE_DATABASE_URL")
        if not isinstance(dsn_env, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", dsn_env):
            raise ConfigError("storage.dsn_env must name an environment variable, never contain a DSN")
        storage["dsn_env"] = dsn_env
    elif "dsn_env" in storage:
        raise ConfigError("storage.dsn_env is only valid when storage.mode is postgres")
    providers = data.get("providers", {})
    if not isinstance(providers, dict):
        raise ConfigError("providers must be a mapping")
    unknown_providers = set(providers) - PROVIDERS
    if unknown_providers:
        raise ConfigError(f"providers contains unknown provider(s): {', '.join(sorted(unknown_providers))}")
    provider_fields = {
        "native_rss": {"enabled", "allow_hosts"}, "http": {"enabled", "allow_hosts"},
        "rsshub": {"enabled", "base_url", "allow_hosts", "allowed_routes", "token_env", "max_pages"},
        "crawl4ai": {"enabled", "base_url", "allow_hosts", "network_isolation", "token_env", "max_output_bytes"},
        "agent_reach": {"enabled", "executable", "timeout_seconds", "max_output_bytes", "allowed_actions", "allowed_channels"},
        "yt_dlp": {"enabled", "executable", "timeout_seconds", "max_output_bytes", "max_subtitle_bytes", "include_subtitles", "subtitle_languages"},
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
                _positive_int(settings.get("max_pages", 5), f"{where}.max_pages")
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
            actions = settings.get("allowed_actions", ["read"])
            channels = settings.get("allowed_channels", [])
            if not isinstance(actions, list) or not actions or any(not isinstance(action, str) for action in actions) or set(actions) != {"read"}:
                raise ConfigError(f"{where}.allowed_actions supports only the explicit read action")
            if not isinstance(channels, list) or not channels or any(not isinstance(channel, str) for channel in channels) or set(channels) - {"github", "youtube", "bilibili"}:
                raise ConfigError(f"{where}.allowed_channels must explicitly list supported public channels")
        if name == "yt_dlp" and settings.get("enabled"):
            if not isinstance(settings.get("executable", "yt-dlp"), str) or not settings.get("executable", "yt-dlp").strip():
                raise ConfigError(f"{where}.executable must be a non-empty command or absolute path")
            _positive_number(settings.get("timeout_seconds", 30), f"{where}.timeout_seconds")
            _positive_int(settings.get("max_output_bytes", 10_485_760), f"{where}.max_output_bytes")
            _positive_int(settings.get("max_subtitle_bytes", 1_000_000), f"{where}.max_subtitle_bytes")
            if "include_subtitles" in settings and not isinstance(settings["include_subtitles"], bool):
                raise ConfigError(f"{where}.include_subtitles must be boolean")
            languages = settings.get("subtitle_languages", ["en", "en.*"])
            if not isinstance(languages, list) or not languages or any(not isinstance(x, str) or not re.fullmatch(r"[A-Za-z0-9.*_-]{1,32}", x) for x in languages):
                raise ConfigError(f"{where}.subtitle_languages must be a non-empty list of language selectors")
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
    if policy.get("media_download", False) is not False:
        raise ConfigError("policy.media_download must remain false; this release does not download media")
    _positive_int(policy.get("max_candidates_per_source", 500), "policy.max_candidates_per_source")
    _positive_int(policy.get("max_collection_seconds", 300), "policy.max_collection_seconds")
    _positive_int(policy.get("max_candidate_retries", 5), "policy.max_candidate_retries")
    scheduler = data.get("scheduler", {})
    if not isinstance(scheduler, dict):
        raise ConfigError("scheduler must be a mapping")
    scheduler_fields = {"max_attempts", "retry_base_seconds", "retry_max_seconds", "cooldown_seconds", "jitter_fraction", "poll_seconds", "job_retention_days"}
    if set(scheduler) - scheduler_fields:
        raise ConfigError(f"scheduler has unknown option(s): {', '.join(sorted(set(scheduler) - scheduler_fields))}")
    for key in ("max_attempts", "retry_base_seconds", "retry_max_seconds", "cooldown_seconds", "poll_seconds", "job_retention_days"):
        if key in scheduler:
            _positive_int(scheduler[key], f"scheduler.{key}")
    if "jitter_fraction" in scheduler and (isinstance(scheduler["jitter_fraction"], bool) or not isinstance(scheduler["jitter_fraction"], (int, float)) or not 0 <= scheduler["jitter_fraction"] <= 1):
        raise ConfigError("scheduler.jitter_fraction must be a number from 0 through 1")
    exports = data.get("exports", {})
    if not isinstance(exports, dict) or set(exports) - {"on_collection", "formats"}:
        raise ConfigError("exports must contain only on_collection and formats")
    if "on_collection" in exports and not isinstance(exports["on_collection"], bool):
        raise ConfigError("exports.on_collection must be boolean")
    if "formats" in exports and (not isinstance(exports["formats"], list) or not exports["formats"]
                                  or set(exports["formats"]) - {"jsonl", "markdown", "sqlite"}):
        raise ConfigError("exports.formats must be a non-empty list of jsonl, markdown, sqlite")
    rights_governance = data.get("rights_governance", {})
    if not isinstance(rights_governance, dict) or set(rights_governance) - {"mode", "register", "max_terms_age_days"}:
        raise ConfigError("rights_governance supports mode, register, and max_terms_age_days")
    if rights_governance.get("mode", "compatibility") not in {"compatibility", "strict"}:
        raise ConfigError("rights_governance.mode must be compatibility or strict")
    if "register" in rights_governance and (not isinstance(rights_governance["register"], str) or not rights_governance["register"].strip()):
        raise ConfigError("rights_governance.register must be a non-empty path")
    _positive_int(rights_governance.get("max_terms_age_days", 365), "rights_governance.max_terms_age_days")
    for key in ("respect_source_permissions", "allow_fulltext_when_permitted"):
        if key in policy and not isinstance(policy[key], bool):
            raise ConfigError(f"policy.{key} must be boolean")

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
        if "enabled" in dataset and not isinstance(dataset["enabled"], bool):
            raise ConfigError(f"{where}.enabled must be boolean")
        if "interval_seconds" in dataset:
            _positive_int(dataset["interval_seconds"], f"{where}.interval_seconds")
        if "schedule" in dataset:
            effective_schedule(dataset, {})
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
            if "rights_source_id" in source:
                _validate_slug(source["rights_source_id"], f"{source_where}.rights_source_id")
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
            if "schedule" in source or "interval_seconds" in source:
                effective_schedule(dataset, source)
            if "item_type" in source and (not isinstance(source["item_type"], str) or source["item_type"] not in {"article", "webpage", "video", "audio", "social_post", "repository", "document", "other"}):
                raise ConfigError(f"{source_where}.item_type is not a supported ContentItem type")
            if "include_subtitles" in source and not isinstance(source["include_subtitles"], bool):
                raise ConfigError(f"{source_where}.include_subtitles must be boolean")
            if source.get("include_subtitles") and (source.get("rights_status") != "permitted" or not source.get("permission_basis")):
                raise ConfigError(f"{source_where}.include_subtitles requires permitted rights and permission_basis")
            if source.get("include_subtitles") and (source["provider"] != "yt_dlp" or not providers.get("yt_dlp", {}).get("enabled") or not providers.get("yt_dlp", {}).get("include_subtitles")):
                raise ConfigError(f"{source_where}.include_subtitles requires the enabled yt_dlp subtitle adapter")
            if "subtitle_languages" in source and (not isinstance(source["subtitle_languages"], list) or not source["subtitle_languages"] or any(not isinstance(x, str) or not re.fullmatch(r"[A-Za-z0-9.*_-]{1,32}", x) for x in source["subtitle_languages"])):
                raise ConfigError(f"{source_where}.subtitle_languages must be a non-empty list of language selectors")
            if source["provider"] == "native_rss" and source["type"] not in {"rss", "atom", "feed"}:
                raise ConfigError(f"{source_where}: native_rss supports feed source types only")
            if source["provider"] == "http" and source["type"] not in {"webpage", "video"}:
                raise ConfigError(f"{source_where}: http supports webpage or video source types")
            if source["provider"] == "agent_reach" and source["type"] not in {"video", "repository", "social_post"}:
                raise ConfigError(f"{source_where}: agent_reach supports video, repository or social_post")
            if source["provider"] == "yt_dlp" and source["type"] != "video":
                raise ConfigError(f"{source_where}: yt_dlp supports video sources only")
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
    try:
        canonicalize_url(value)
    except ValueError as exc:
        raise ConfigError(f"{field} must not include credential query parameters") from exc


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
