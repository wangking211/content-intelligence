import pytest

from content_intelligence.config import ConfigError, validate_config

BASE = {"schema_version": "1.0", "storage": {"mode": "hybrid", "root": "./data"},
        "datasets": [{"id": "news", "interval_seconds": 60, "sources": [{
            "id": "feed-one", "type": "rss", "provider": "native_rss", "url": "https://example.org/feed.xml"}]}]}


def test_accepts_dataset_and_source_config():
    validate_config(BASE)


@pytest.mark.parametrize("mutate, message", [
    (lambda c: c["datasets"][0].update(id="../evil"), "safe lowercase slug"),
    (lambda c: c["datasets"][0].update(interval_seconds=0), "positive integer"),
    (lambda c: c["datasets"][0]["sources"][0].update(provider="missing"), "unknown"),
    (lambda c: c["datasets"][0]["sources"][0].update(url="file:///etc/passwd"), r"HTTP\(S\)"),
    (lambda c: c["datasets"][0]["sources"][0].update(url="https://u:p@example.org/feed"), "credentials"),
    (lambda c: c.update(providers={"mystery": {"enabled": True}}), "unknown provider"),
    (lambda c: c.update(policy={"content_mode": "permitted_fulltext"}), "permission_basis"),
])
def test_rejects_unsafe_or_invalid_dataset_config(mutate, message):
    import copy
    config = copy.deepcopy(BASE)
    mutate(config)
    with pytest.raises(ConfigError, match=message):
        validate_config(config)


def test_source_can_be_disabled_without_removing_its_definition():
    import copy
    config = copy.deepcopy(BASE)
    config["datasets"][0]["sources"][0]["enabled"] = False
    validate_config(config)

