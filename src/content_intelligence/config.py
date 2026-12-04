"""Configuration loading and validation for Content Intelligence."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


class ConfigError(ValueError):
    """Raised when a configuration is invalid."""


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
    datasets = data.get("datasets")
    if not isinstance(datasets, list):
        raise ConfigError("datasets must be a list")
    seen: set[str] = set()
    for index, dataset in enumerate(datasets):
        if not isinstance(dataset, dict):
            raise ConfigError(f"datasets[{index}] must be a mapping")
        dataset_id = dataset.get("id")
        if not isinstance(dataset_id, str) or not dataset_id.strip():
            raise ConfigError(f"datasets[{index}].id must be a non-empty string")
        if dataset_id in seen:
            raise ConfigError(f"duplicate dataset id: {dataset_id}")
        seen.add(dataset_id)
        if not isinstance(dataset.get("sources", []), list):
            raise ConfigError(f"datasets[{index}].sources must be a list")


def resolve_data_root(config: dict[str, Any]) -> Path:
    root = Path(config["storage"]["root"]).expanduser()
    if not root.is_absolute():
        root = Path(config["_config_dir"]) / root
    return root.resolve()
