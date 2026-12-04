from pathlib import Path

import pytest

from content_intelligence.config import ConfigError, load_config, resolve_data_root, validate_config

VALID = {"schema_version": "1.0", "storage": {"mode": "hybrid", "root": "./data"}, "datasets": []}


def test_accepts_minimal_config():
    validate_config(VALID)


@pytest.mark.parametrize("bad", [
    {**VALID, "schema_version": "2.0"},
    {**VALID, "storage": {"mode": "other", "root": "./data"}},
    {**VALID, "datasets": [{"id": "same"}, {"id": "same"}]},
    {**VALID, "datasets": [{"id": "news", "sources": "not-a-list"}]},
])
def test_rejects_invalid_config(bad):
    with pytest.raises(ConfigError):
        validate_config(bad)


def test_loads_yaml_and_resolves_relative_storage(tmp_path: Path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("schema_version: '1.0'\nstorage:\n  mode: file\n  root: ./archive\ndatasets: []\n", encoding="utf-8")
    loaded = load_config(config_path)
    assert resolve_data_root(loaded) == (tmp_path / "archive").resolve()


def test_missing_config_is_actionable(tmp_path: Path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.yaml")
