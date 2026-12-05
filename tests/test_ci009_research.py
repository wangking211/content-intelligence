import json

import pytest

from content_intelligence.research import (ResearchError, build_research, read_research,
                                           record_decision, validate_rule)
from content_intelligence.storage import SQLiteStorage


def _item(identity, title, *, published="2026-12-01T00:00:00Z", rights="unknown", summary=None):
    return {"schema_version": "1.0", "id": identity, "revision": 1, "type": "article", "title": title,
            "source": {"provider": "native_rss", "platform": "example.org", "source_id": identity,
                       "external_id": identity, "url": f"https://{identity}.example.org/story", "published_at": published},
            "fetched_at": "2026-12-01T01:00:00Z", "rights": {"status": rights,
                **({"permission_basis": "operator-approved test fixture"} if rights == "permitted" else {})},
            "assets": [], "metadata": ({"summary": summary} if summary else {}), "status": "metadata_only"}


def _config(tmp_path):
    return {"_config_dir": str(tmp_path), "storage": {"mode": "sqlite", "root": str(tmp_path / "data"),
            "sqlite": "index.sqlite"}, "datasets": [{"id": "news", "sources": []}, {"id": "papers", "sources": []}]}


def test_rule_validation_and_research_is_dataset_scoped_rights_aware_and_rebuildable(tmp_path):
    config = _config(tmp_path)
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", _item("one", "AI research update"))
    store.put("news", _item("two", "AI research update", published="2026-12-02T00:00:00Z"))
    store.put("news", _item("three", "AI research update", published="2026-12-10T00:00:00Z"))
    store.put("papers", _item("four", "人工智能论文", rights="permitted", summary="new AI method"))
    store.put("papers", _item("five", "人工智能论文", summary="AI words must not be searched while rights are unknown"))
    store.close()

    rule = validate_rule({"id": "ai-research", "version": 3, "dataset_ids": ["news", "papers"],
                          "include_terms": ["AI", "人工智能"], "time_window_days": 3})
    first = build_research(config, rule)
    same = build_research(config, rule)
    assert first["generation"] == same["generation"]
    manifest, matches, events = read_research(config, "ai-research")
    assert {match["dataset_id"] for match in matches} == {"news", "papers"}
    assert not any(match["content_id"] == "five" for match in matches)
    assert sum(event["dataset_id"] == "news" and len(event["members"]) == 2 for event in events) == 1
    assert all(event["independent_source_count"] is None for event in events)
    assert manifest["counts"]["events"] == len(events)

    _, _, news_events = read_research(config, "ai-research", "news")
    joined = next(event for event in news_events if len(event["members"]) == 2)
    saved = record_decision(config, "ai-research", "confirm", joined["event_id"], expected_version=0)
    assert saved["version"] == 1
    rebuilt = build_research(config, rule)
    assert rebuilt["generation"] != first["generation"]
    _, _, revised_events = read_research(config, "ai-research", "news")
    assert next(event for event in revised_events if event["event_id"] == joined["event_id"])["status"] == "confirmed"
    with pytest.raises(ResearchError, match="DECISION_VERSION_CONFLICT"):
        record_decision(config, "ai-research", "reject", joined["event_id"], expected_version=0)


def test_research_rebuild_removes_revoked_members_and_hash_verification_detects_tampering(tmp_path):
    config = _config(tmp_path)
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", _item("one", "Safety report", rights="permitted", summary="AI summary"))
    store.close()
    rule = {"id": "safety", "dataset_ids": ["news"], "include_terms": ["AI"]}
    first = build_research(config, rule)
    _, matches, events = read_research(config, "safety")
    assert matches and events[0]["evidence_refs"][0]["rights_scope"] in {"metadata", "permitted_text"}

    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", _item("one", "Safety report", rights="restricted", summary="must be revoked"))
    store.close()
    rebuilt = build_research(config, rule)
    assert rebuilt["generation"] != first["generation"]
    _, matches, events = read_research(config, "safety")
    assert matches == [] and events == []
    artifact = tmp_path / "data" / "research" / "safety" / rebuilt["artifacts"]["events.json"]["relative_path"]
    artifact.write_text("{}", encoding="utf-8")
    with pytest.raises(ResearchError, match="integrity"):
        read_research(config, "safety")


def test_topic_rules_reject_paths_and_bad_scopes():
    with pytest.raises(ResearchError, match="safe lowercase slug"):
        validate_rule({"id": "../outside", "dataset_ids": ["news"]})
    with pytest.raises(ResearchError, match="dataset_ids"):
        validate_rule({"id": "topic", "dataset_ids": ["news", "news"]})


def test_permanent_feed_candidate_is_isolated_then_operator_can_replay(tmp_path, monkeypatch):
    import yaml
    import content_intelligence.collection as collection
    from content_intelligence.cli import main
    from content_intelligence.sources import Candidate, CollectionError
    from content_intelligence.storage import FileStorage

    config_path = tmp_path / "config.yaml"
    config_data = {"schema_version": "1.0", "storage": {"mode": "file", "root": "data"},
        "providers": {"native_rss": {"enabled": True}}, "policy": {"max_candidate_retries": 2},
        "datasets": [{"id": "news", "sources": [{"id": "feed", "type": "rss", "provider": "native_rss",
            "url": "https://feed.test/rss"}]}]}
    config_path.write_text(yaml.safe_dump(config_data), encoding="utf-8")
    config = {**config_data, "_config_dir": str(tmp_path)}

    class Provider:
        capabilities = {"source_types": ["rss"], "fetch_item": False}
        def discover(self, _source, checkpoint=None, max_candidates=500):
            if checkpoint and checkpoint.get("retry_candidates"):
                return [Candidate(**checkpoint["retry_candidates"][0])], {key: value for key, value in checkpoint.items() if key != "retry_candidates"}, None
            return [Candidate("https://feed.test/broken", title="Broken", external_id="broken")], {"etag": '"v1"'}, None

    monkeypatch.setattr(collection.ProviderRegistry, "create", lambda *_args, **_kwargs: Provider())
    attempts = {"remaining": 2}
    original = collection._store_candidate
    def fail_then_store(store, dataset, source, provider, candidate, policy, job):
        if attempts["remaining"]:
            attempts["remaining"] -= 1
            raise CollectionError("TEMPORARY", "retry fixture")
        return original(store, dataset, source, provider, candidate, policy, job)
    monkeypatch.setattr(collection, "_store_candidate", fail_then_store)

    assert collection.collect_dataset(config, "news")[1] == 1
    assert collection.collect_dataset(config, "news")[1] == 1
    store = FileStorage(tmp_path / "data")
    checkpoint = json.loads(store.get_checkpoint("news--feed"))
    assert checkpoint.get("retry_candidates", []) == []
    assert checkpoint["failed_candidates"][0]["candidate"]["external_id"] == "broken"
    store.close()

    assert main(["replay-failures", "--config", str(config_path), "--dataset", "news", "--source", "feed"]) == 0
    store = FileStorage(tmp_path / "data")
    checkpoint = json.loads(store.get_checkpoint("news--feed"))
    assert checkpoint["failed_candidates"] == []
    assert checkpoint["retry_candidates"][0]["retry_attempt"] == 0
    store.close()
    assert collection.collect_dataset(config, "news")[1] == 0
    store = FileStorage(tmp_path / "data")
    assert store.count("news") == 1
    store.close()


def test_manual_split_merge_and_lock_survive_rebuild_without_false_confirmation(tmp_path):
    config = _config(tmp_path)
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    for identity, fetched in (("a", "2026-12-01T01:00:00Z"), ("b", "2026-12-01T02:00:00Z"), ("c", "2026-12-01T03:00:00Z")):
        row = _item(identity, "Central bank announces rate decision", published="2026-12-01T00:00:00Z")
        row["fetched_at"] = fetched
        store.put("news", row)
    store.put("news", _item("d", "Central bank reviews emergency support", published="2026-12-01T01:00:00Z"))
    store.close()
    rule = {"id": "rates", "dataset_ids": ["news"], "include_terms": ["central bank"]}
    build_research(config, rule)
    _, _, events = read_research(config, "rates")
    grouped = next(event for event in events if len(event["members"]) == 3)
    split_member = grouped["members"][0]
    state = record_decision(config, "rates", "split", grouped["event_id"], expected_version=0,
                            member=split_member)
    assert state["version"] == 1
    build_research(config, rule)
    _, _, split_events = read_research(config, "rates")
    same_title = [event for event in split_events if event["title"] == grouped["title"]]
    assert sorted(len(event["members"]) for event in same_title) == [1, 2]
    merged_ids = [event["event_id"] for event in same_title]
    target_id = grouped["event_id"]
    state = record_decision(config, "rates", "merge", target_id, expected_version=1,
                            other_event_ids=merged_ids, note="same manually reviewed event")
    assert state["version"] == 2
    build_research(config, rule)
    _, _, merged_events = read_research(config, "rates")
    merged = next(event for event in merged_events if event["event_id"] == target_id)
    assert len(merged["members"]) == 3 and merged["status"] == "candidate"

    record_decision(config, "rates", "lock", target_id, expected_version=2)
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    row = _item("later", "Central bank announces rate decision", published="2026-12-02T00:00:00Z")
    row["fetched_at"] = "2026-12-02T01:00:00Z"
    store.put("news", row)
    store.close()
    build_research(config, rule)
    _, _, locked_events = read_research(config, "rates")
    locked = next(event for event in locked_events if event["event_id"] == target_id)
    assert len(locked["members"]) == 3 and locked["status"] == "candidate"


def test_cdc_consumer_records_rights_withdrawal_and_resync_invalidations():
    import sys
    from pathlib import Path
    example = Path(__file__).resolve().parents[1] / "examples"
    sys.path.insert(0, str(example))
    try:
        from consume_changes import consume_page
    finally:
        sys.path.pop(0)
    state, applied = consume_page({"cursor": 0, "seen_event_ids": []}, {"events": [
        {"event_id": "created", "sequence": 1, "event_type": "content.created", "entity_id": "item-1"},
        {"event_id": "rights", "sequence": 2, "event_type": "asset.rights_downgraded", "entity_id": "item-1", "dataset_id": "news"},
        {"event_id": "withdrawn", "sequence": 3, "event_type": "content.withdrawn", "entity_id": "item-2"}],
        "next_cursor": 3, "high_water_mark": 3})
    assert len(applied) == 3
    assert state["refresh_required"] == ["item-1"]
    assert {event["event_type"] for event in state["invalidations"]} == {"asset.rights_downgraded", "content.withdrawn"}
    state, applied = consume_page(state, {"events": [], "high_water_mark": 10, "resync_required": True})
    assert applied == [] and state["resync_required"] is True and state["cursor"] == 10
    assert state["invalidations"][0]["scope"] == "all"


def test_web_research_reads_current_generation_and_decisions_require_csrf_and_etags(tmp_path):
    pytest.importorskip("fastapi")
    import yaml
    from fastapi.testclient import TestClient
    from content_intelligence.web import create_app
    config_path = tmp_path / "config.yaml"
    config_data = {"schema_version": "1.0", "storage": {"mode": "sqlite", "root": "data"},
        "providers": {}, "datasets": [{"id": "news", "sources": []}]}
    config_path.write_text(yaml.safe_dump(config_data), encoding="utf-8")
    config = {**config_data, "_config_dir": str(tmp_path)}
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", _item("one", "AI deployment report"))
    store.close()
    manifest = build_research(config, {"id": "web-topic", "dataset_ids": ["news"], "include_terms": ["AI"]})
    client = TestClient(create_app(config_path))
    headers = {"Host": "localhost"}
    topics = client.get("/api/v1/research/topics?dataset=news", headers=headers)
    assert topics.status_code == 200 and topics.json()["items"][0]["topic_id"] == "web-topic"
    events = client.get("/api/v1/research/web-topic?dataset=news", headers=headers)
    assert events.status_code == 200 and events.json()["events"][0]["event_id"]
    csrf = client.get("/api/v1/csrf", headers=headers).json()["token"]
    event_id = events.json()["events"][0]["event_id"]
    body = {"action": "confirm", "event_id": event_id, "expected_version": 0}
    denied = client.post("/api/v1/research/web-topic/decisions", headers=headers, json=body)
    assert denied.status_code == 403
    saved = client.post("/api/v1/research/web-topic/decisions",
        headers={**headers, "X-CSRF-Token": csrf, "If-Match": events.json()["etag"]}, json=body)
    assert saved.status_code == 200 and saved.json()["decision_version"] == 1
    stale = client.post("/api/v1/research/web-topic/decisions",
        headers={**headers, "X-CSRF-Token": csrf, "If-Match": events.json()["etag"]}, json=body)
    assert stale.status_code == 409


def test_research_cli_build_query_export_and_standard_library_reader(tmp_path, capsys):
    import yaml
    from content_intelligence.cli import main
    from pathlib import Path
    config_path = tmp_path / "config.yaml"
    config_data = {"schema_version": "1.0", "storage": {"mode": "sqlite", "root": "data"},
        "providers": {}, "datasets": [{"id": "news", "sources": []}]}
    config_path.write_text(yaml.safe_dump(config_data), encoding="utf-8")
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", _item("one", "AI policy research update"))
    store.close()
    rules_path = tmp_path / "topic.json"
    rules_path.write_text(json.dumps({"id": "policy", "dataset_ids": ["news"], "include_terms": ["AI"]}), encoding="utf-8")

    assert main(["research", "build", "--config", str(config_path), "--rules", str(rules_path)]) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["counts"]["events"] == 1
    assert main(["research", "query", "--config", str(config_path), "--topic", "policy", "--kind", "matches"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 1
    output = tmp_path / "package.jsonl"
    assert main(["research", "export", "--config", str(config_path), "--topic", "policy",
                 "--format", "jsonl", "--output", str(output)]) == 0
    assert json.loads(capsys.readouterr().out)["size_bytes"] > 0

    example_path = Path(__file__).resolve().parents[1] / "examples"
    import sys
    sys.path.insert(0, str(example_path))
    try:
        from read_research_package import read_package
    finally:
        sys.path.pop(0)
    package = read_package(tmp_path / "data" / "research" / "policy" / "manifest.json")
    assert len(json.loads(package["artifacts"]["events.json"].read_text(encoding="utf-8"))["events"]) == 1

