import json
import os
from datetime import datetime, timezone

import pytest
import yaml
from fastapi.testclient import TestClient

from content_intelligence.source_catalog import load_catalog
from content_intelligence.source_health import source_health


@pytest.mark.skipif(os.name != "nt", reason="Windows-specific transient replace contention")
def test_atomic_job_write_retries_transient_windows_replace_permission_error(tmp_path, monkeypatch):
    from content_intelligence import collection

    path = tmp_path / "job.json"
    attempts = 0
    real_replace = collection.os.replace

    def replace_with_transient_lock(source, target):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("simulated sharing violation")
        return real_replace(source, target)

    monkeypatch.setattr(collection.os, "replace", replace_with_transient_lock)
    collection._atomic_write(path, '{"status":"succeeded"}')
    assert path.read_text(encoding="utf-8") == '{"status":"succeeded"}'
    assert attempts == 3


def test_source_catalog_has_versioned_operational_candidates_and_stays_inert():
    catalog = load_catalog()
    assert len(catalog["templates"]) >= 20
    assert len({item["template_id"] for item in catalog["templates"]}) == len(catalog["templates"])
    assert all(item["endpoint_verification"] and item["required_scopes"] is not None for item in catalog["templates"])
    assert all(item["rights_status"] == "unknown" for item in catalog["templates"])
    assert all(item["status"] != "verified" or item["source_url"] for item in catalog["templates"])


def test_source_health_aggregates_only_retained_evidence_and_keeps_unknown_null(tmp_path):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    now = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
    rows = [
        {"job_id": "one", "dataset": "news", "status": "succeeded", "finished_at": "2026-12-07T10:00:00Z",
         "source_results": [{"source_id": "feed", "status": "ok", "attempted_at": "2026-12-07T09:59:00Z",
                              "finished_at": "2026-12-07T10:00:00Z", "latency_ms": 60000, "discovered": 4,
                              "inserted": 2, "updated": 1, "unchanged": 1, "failed": 0,
                              "missing_published_at": 1, "duplicate_ratio": 0.25, "backlog": 0,
                              "network_requests": 1, "rights_state": "approved"}]},
        {"job_id": "two", "dataset": "news", "status": "partial", "finished_at": "2026-12-07T11:00:00Z",
         "source_results": [{"source_id": "feed", "status": "partial", "http_status": 429,
                              "attempted_at": "2026-12-07T10:59:00Z", "finished_at": "2026-12-07T11:00:00Z",
                              "discovered": 2, "failed": 1, "network_requests": 1}]},
        {"job_id": "old", "dataset": "news", "status": "succeeded", "finished_at": "2026-12-01T00:00:00Z",
         "source_results": [{"source_id": "feed", "status": "ok", "discovered": 100}]},
    ]
    for row in rows:
        (jobs / f"{row['job_id']}.json").write_text(json.dumps(row), encoding="utf-8")
    result = source_health(jobs, window_hours=24, now=now)
    assert result["total"] == 1
    item = result["items"][0]
    assert (item["attempts"], item["success"], item["partial"], item["rate_limited"]) == (2, 1, 1, 1)
    assert (item["discovered"], item["inserted"], item["updated"], item["unchanged"]) == (6, 2, 1, 1)
    assert item["latency_ms"] == 60000
    assert item["backlog"] is None and item["duplicate_ratio"] == pytest.approx(1 / 6, abs=0.0001)
    assert item["network_requests"] == 2
    assert result["coverage"] == {"job_files_available": 3, "job_files_scanned": 3, "scan_limit": 5000,
                                  "truncated": False, "window_started_at": "2026-12-06T12:00:00Z",
                                  "window_ended_at": "2026-12-07T12:00:00Z", "dataset_id": None}


@pytest.mark.parametrize("kwargs", [{"window_hours": 0}, {"window_hours": 673}, {"limit": 0}, {"offset": -1}])
def test_source_health_rejects_unbounded_or_invalid_queries(tmp_path, kwargs):
    with pytest.raises(ValueError):
        source_health(tmp_path, **kwargs)


def test_source_health_filters_before_pagination_and_does_not_count_disabled_as_attempt(tmp_path):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    now = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
    fixtures = [
        {"job_id": "a", "dataset": "alpha", "status": "succeeded", "finished_at": "2026-12-07T11:00:00Z",
         "source_results": [{"source_id": "feed-a", "status": "SKIPPED_DISABLED", "network_requests": 0}]},
        {"job_id": "b", "dataset": "beta", "status": "succeeded", "finished_at": "2026-12-07T11:00:00Z",
         "source_results": [{"source_id": "feed-b", "status": "blocked", "network_requests": 0,
                              "rights_state": "blocked"}]},
    ]
    for fixture in fixtures:
        (jobs / f"{fixture['job_id']}.json").write_text(json.dumps(fixture), encoding="utf-8")
    result = source_health(jobs, dataset_id="alpha", limit=1, offset=0, now=now)
    assert result["total"] == 1
    assert result["items"][0]["attempts"] == 0
    assert result["items"][0]["skipped"] == 1
    assert result["items"][0]["network_requests"] == 0
    blocked = source_health(jobs, dataset_id="beta", now=now)["items"][0]
    assert blocked["attempts"] == 1 and blocked["blocked"] == 1
    assert blocked["network_requests"] == 0


def test_source_health_api_filters_dataset_and_validates_bounds(tmp_path):
    from content_intelligence.web import create_app

    config = {"schema_version": "1.0", "storage": {"mode": "file", "root": "data"},
              "providers": {}, "datasets": []}
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    jobs = tmp_path / "data" / "jobs"
    jobs.mkdir(parents=True)
    job = {"job_id": "one", "dataset": "news", "status": "succeeded",
           "finished_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
           "source_results": [{"source_id": "feed", "status": "ok"}]}
    (jobs / "one.json").write_text(json.dumps(job), encoding="utf-8")
    client = TestClient(create_app(config_path), base_url="http://127.0.0.1")
    response = client.get("/api/v1/source-health?dataset=news&window_hours=24&limit=1")
    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["source_id"] == "feed"
    assert client.get("/api/v1/source-health?window_hours=0").status_code == 422


def test_source_probe_uses_strict_rights_gate_before_provider_creation(tmp_path, monkeypatch):
    from content_intelligence import optional_providers
    from content_intelligence.web import create_app

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "source-rights-register.yaml").write_text(
        'schema_version: "1.0"\nsources: []\n', encoding="utf-8")
    config = {"schema_version": "1.0", "storage": {"mode": "file", "root": str(tmp_path / "data")},
              "providers": {"native_rss": {"enabled": True, "allow_hosts": ["example.org"]}},
              "rights_governance": {"mode": "strict"},
              "datasets": [{"id": "news", "sources": [{"id": "feed", "type": "rss",
                  "provider": "native_rss", "url": "https://example.org/feed", "enabled": True}]}]}
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    class ProviderMustNotRun:
        def __init__(self, *_args, **_kwargs):
            pass

        def create(self, _name):
            raise AssertionError("probe attempted provider before rights gate")

    monkeypatch.setattr(optional_providers, "ProviderRegistry", ProviderMustNotRun)
    client = TestClient(create_app(config_path), base_url="http://127.0.0.1")
    token = client.get("/api/v1/csrf").json()["token"]
    response = client.post("/api/v1/sources/feed/test?dataset=news", headers={"X-CSRF-Token": token})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "RIGHTS_NOT_APPROVED"
