from datetime import datetime, timedelta, timezone

import pytest

from content_intelligence.config import ConfigError, validate_config
from content_intelligence.runner import run_once, list_jobs, schedule_status
from content_intelligence.scheduling import effective_schedule, is_due, next_due
from content_intelligence.storage import FileStorage


def test_schedule_interval_legacy_and_source_override():
    dataset = {"interval_seconds": 3600}
    assert effective_schedule(dataset, {})["seconds"] == 3600
    assert effective_schedule(dataset, {"schedule": {"interval": 900}})["seconds"] == 900


def test_ambiguous_interval_schedule_rejected():
    with pytest.raises(ConfigError, match="either interval_seconds or schedule"):
        effective_schedule({"interval_seconds": 60, "schedule": {"daily": "03:00"}}, {})


def test_config_accepts_daily_timezone_and_source_level_schedule_override():
    config = {"schema_version": "1.0", "storage": {"mode": "file", "root": "./data"},
              "providers": {"native_rss": {"enabled": True}},
              "datasets": [{"id": "demo", "enabled": True,
                            "schedule": {"daily": "07:30", "timezone": "America/Los_Angeles"},
                            "sources": [{"id": "one", "type": "rss", "provider": "native_rss",
                                         "url": "https://example.org/feed", "schedule": {"interval": 900}}]}]}
    validate_config(config)
    assert effective_schedule(config["datasets"][0], config["datasets"][0]["sources"][0])["seconds"] == 900


def test_missing_iana_zone_has_windows_tzdata_guidance():
    with pytest.raises(ConfigError, match="optional tzdata"):
        effective_schedule({}, {"schedule": {"daily": "07:30", "timezone": "Unknown/NotAZone"}})


def test_daily_dst_spring_gap_moves_to_first_valid_wall_minute():
    spec = {"kind": "daily", "hour": 2, "minute": 30, "timezone": "America/New_York"}
    due = next_due(spec, datetime(2026, 3, 8, 5, 0, tzinfo=timezone.utc))
    assert due == datetime(2026, 3, 8, 7, 0, tzinfo=timezone.utc)  # 03:00 after the spring gap


def test_daily_dst_repeat_chooses_first_occurrence_then_next_day():
    spec = {"kind": "daily", "hour": 1, "minute": 30, "timezone": "America/New_York"}
    before = next_due(spec, datetime(2026, 11, 1, 4, 0, tzinfo=timezone.utc))
    after = next_due(spec, datetime(2026, 11, 1, 5, 45, tzinfo=timezone.utc))
    assert before == datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
    assert after == datetime(2026, 11, 2, 6, 30, tzinfo=timezone.utc)


def test_interval_missed_period_coalesces_and_clock_reversal_is_due_only_at_saved_time():
    spec = {"kind": "interval", "seconds": 60, "timezone": "UTC"}
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    assert next_due(spec, now, previous_due=now - timedelta(days=7)) == now + timedelta(seconds=60)
    assert not is_due("2026-12-04T12:00:00Z", now - timedelta(seconds=1))


def _config(tmp_path):
    return {"_config_dir": str(tmp_path), "storage": {"mode": "file", "root": str(tmp_path / "data")},
            "policy": {}, "scheduler": {"jitter_fraction": 0},
            "datasets": [{"id": "demo", "interval_seconds": 60,
                          "sources": [{"id": "feed", "type": "rss", "url": "https://example.com/feed", "provider": "native_rss"}]}]}


def test_due_scheduler_persists_job_plan_and_success(tmp_path):
    config = _config(tmp_path)
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    calls = []
    def fake_collect(config, dataset_id, **kwargs):
        calls.append((dataset_id, kwargs["selected_source_ids"]))
        result = {"job_id": kwargs["job_id"], "dataset": dataset_id, "discovered": 1,
                  "inserted": 1, "updated": 0, "unchanged": 0, "skipped": 0,
                  "failed": 0, "error_codes": []}
        kwargs["on_update"](result)
        return result, 0
    jobs = run_once(config, now, fake_collect)
    assert len(jobs) == 1 and jobs[0]["status"] == "succeeded"
    assert calls == [("demo", {"feed"})]
    state = schedule_status(config, "demo")["feed"]
    assert state["last_success"] == "2026-12-04T12:00:00Z"
    assert state["next_due"] == "2026-12-04T12:01:00Z"
    assert list_jobs(config, "demo")[0]["status"] == "succeeded"
    assert run_once(config, now, fake_collect) == []


def test_first_schedule_keeps_existing_source_checkpoint(tmp_path):
    config = _config(tmp_path)
    store = FileStorage(tmp_path / "data")
    store.checkpoint("demo--feed", '{"etag":"existing"}')
    store.close()
    captured = {}
    def fake_collect(config, dataset_id, **kwargs):
        captured.update(kwargs)
        return {"job_id": kwargs["job_id"], "dataset": dataset_id, "discovered": 0,
                "inserted": 0, "updated": 0, "unchanged": 0, "skipped": 0,
                "failed": 0, "error_codes": []}, 0
    run_once(config, datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc), fake_collect)
    assert captured["clear_checkpoints"] == set()


def test_running_job_is_marked_interrupted_and_recovered(tmp_path):
    config = _config(tmp_path)
    jobs_dir = tmp_path / "data" / "jobs"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "crashed.json").write_text('{"job_id":"crashed","dataset":"demo","source_id":"feed","status":"running"}', encoding="utf-8")
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    def fake_collect(config, dataset_id, **kwargs):
        return {"job_id": kwargs["job_id"], "dataset": dataset_id, "discovered": 0,
                "inserted": 0, "updated": 0, "unchanged": 0, "skipped": 0,
                "failed": 0, "error_codes": []}, 0
    run_once(config, now, fake_collect)
    assert list_jobs(config)[-1]["status"] == "interrupted"
    assert schedule_status(config, "demo")["feed"]["last_success"] == "2026-12-04T12:00:00Z"


def test_failure_retry_is_persisted_and_auth_uses_cooldown(tmp_path):
    config = _config(tmp_path)
    config["scheduler"].update({"retry_base_seconds": 5, "cooldown_seconds": 300})
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    def fail(config, dataset_id, **kwargs):
        return {"job_id": kwargs["job_id"], "dataset": dataset_id, "discovered": 0,
                "inserted": 0, "updated": 0, "unchanged": 0, "skipped": 0,
                "failed": 1, "error_codes": ["AUTH_REQUIRED"]}, 1
    result = run_once(config, now, fail)
    assert result[0]["status"] == "failed"
    assert schedule_status(config, "demo")["feed"]["next_due"] == "2026-12-04T12:05:00Z"


def test_rate_limit_retry_after_is_never_shortened(tmp_path):
    config = _config(tmp_path)
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    def limited(config, dataset_id, **kwargs):
        return {"job_id": kwargs["job_id"], "dataset": dataset_id, "discovered": 0,
                "inserted": 0, "updated": 0, "unchanged": 0, "skipped": 0,
                "failed": 1, "error_codes": ["RATE_LIMITED"], "retry_after_seconds": 7200}, 1
    run_once(config, now, limited)
    state = schedule_status(config, "demo")["feed"]
    assert state["retry_after"] == "2026-12-04T14:00:00Z"
    assert state["next_due"] == "2026-12-04T14:00:00Z"

