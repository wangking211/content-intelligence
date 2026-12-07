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
    with pytest.raises(ResearchError, match="integrity|size mismatch"):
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
    assert any(event["lineage"]["kind"] == "split" and event["lineage"]["parent_event_ids"] == [grouped["event_id"]]
               for event in same_title)
    merged_ids = [event["event_id"] for event in same_title]
    target_id = grouped["event_id"]
    state = record_decision(config, "rates", "merge", target_id, expected_version=1,
                            other_event_ids=merged_ids, note="same manually reviewed event")
    assert state["version"] == 2
    build_research(config, rule)
    _, _, merged_events = read_research(config, "rates")
    merged = next(event for event in merged_events if event["event_id"] == target_id)
    assert len(merged["members"]) == 3 and merged["status"] == "candidate"
    assert merged["lineage"]["kind"] == "merge" and len(merged["lineage"]["parent_event_ids"]) == 2

    record_decision(config, "rates", "lock", target_id, expected_version=2)
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    row = _item("later", "Central bank announces rate decision", published="2026-12-02T00:00:00Z")
    row["fetched_at"] = "2026-12-02T01:00:00Z"
    store.put("news", row)
    store.close()
    build_research(config, rule)
    _, _, locked_events = read_research(config, "rates")
    locked = next(event for event in locked_events if event["event_id"] == target_id)
    assert len(locked["members"]) == 4 and locked["status"] == "candidate"
    assert locked["review_status"] == "stale"


def test_event_identity_survives_revision_but_review_becomes_stale(tmp_path):
    config = _config(tmp_path)
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", _item("stable-id", "AI policy notice"))
    store.close()
    rule = {"id": "stable", "dataset_ids": ["news"], "include_terms": ["AI"]}
    build_research(config, rule)
    _, _, initial = read_research(config, "stable")
    event_id = initial[0]["event_id"]
    record_decision(config, "stable", "confirm", event_id, expected_version=0)

    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    revised = _item("stable-id", "AI policy notice" )
    revised["metadata"]["summary"] = "Changed source evidence"
    store.put("news", revised)
    store.close()
    build_research(config, rule)
    _, _, current = read_research(config, "stable")
    assert current[0]["event_id"] == event_id
    assert current[0]["members"][0]["revision"] == 2
    assert current[0]["status"] == "candidate"
    assert current[0]["review_status"] == "stale"


def test_decision_journal_concurrent_writes_and_corruption_fail_closed(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    config = _config(tmp_path)
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", _item("race", "AI update"))
    store.close()
    build_research(config, {"id": "race-topic", "dataset_ids": ["news"], "include_terms": ["AI"]})
    _, _, events = read_research(config, "race-topic")
    event_id = events[0]["event_id"]

    def write(action):
        try:
            return record_decision(config, "race-topic", action, event_id, expected_version=0)
        except ResearchError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(write, ["confirm", "reject"]))
    assert sum(isinstance(outcome, dict) for outcome in outcomes) == 1
    journal = tmp_path / "data" / "research" / "race-topic" / "decisions.json"
    parsed = json.loads(journal.read_text(encoding="utf-8"))
    assert parsed["version"] == 1 and len(parsed["decisions"]) == 1
    journal.write_text("{truncated", encoding="utf-8")
    with pytest.raises(ResearchError, match="corrupt|unreadable"):
        record_decision(config, "race-topic", "confirm", event_id)


def test_decision_journal_atomic_failure_preserves_previous_commit(tmp_path, monkeypatch):
    import content_intelligence.research as research
    config = _config(tmp_path)
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", _item("atomic", "AI update"))
    store.close()
    build_research(config, {"id": "atomic-topic", "dataset_ids": ["news"], "include_terms": ["AI"]})
    _, _, events = read_research(config, "atomic-topic")
    record_decision(config, "atomic-topic", "confirm", events[0]["event_id"], expected_version=0)
    journal = tmp_path / "data" / "research" / "atomic-topic" / "decisions.json"
    committed = journal.read_bytes()
    monkeypatch.setattr(research, "_atomic_bytes", lambda *_args: (_ for _ in ()).throw(OSError("crash before replace")))
    with pytest.raises(OSError, match="crash"):
        record_decision(config, "atomic-topic", "reject", events[0]["event_id"], expected_version=1)
    assert journal.read_bytes() == committed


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
        {"event_id": "withdrawn", "sequence": 3, "event_type": "content.withdrawn", "entity_id": "item-2"},
        {"event_id": "revision", "sequence": 4, "event_type": "content.revised", "entity_id": "item-3", "revision": 2}],
        "next_cursor": 4, "high_water_mark": 4})
    assert len(applied) == 4
    assert state["refresh_required"] == ["item-1", "item-3"]
    assert {event["event_type"] for event in state["invalidations"]} == {
        "asset.rights_downgraded", "content.withdrawn", "content.revised"}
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
    bundle_dir = tmp_path / "detached-bundle"
    assert main(["research", "bundle", "--config", str(config_path), "--topic", "policy",
                 "--output-dir", str(bundle_dir)]) == 0
    bundle_info = json.loads(capsys.readouterr().out)
    assert bundle_info["artifact_count"] == 3

    example_path = Path(__file__).resolve().parents[1] / "examples"
    import sys
    sys.path.insert(0, str(example_path))
    try:
        from read_research_package import read_package
    finally:
        sys.path.pop(0)
    package = read_package(bundle_dir / "bundle_manifest.json")
    assert len(json.loads(package["artifacts"]["events.json"].read_text(encoding="utf-8"))["events"]) == 1
    import subprocess
    result = subprocess.run([sys.executable, "-I", str(example_path / "read_research_package.py"),
                             str(bundle_dir / "bundle_manifest.json")], check=True, capture_output=True, text=True)
    assert json.loads(result.stdout)["current_status"] == "authorization_blocked"
    bundle_manifest_path = bundle_dir / "bundle_manifest.json"
    original_bundle = json.loads(bundle_manifest_path.read_text(encoding="utf-8"))
    compatible = {**original_bundle, "future_manifest_field": {"revision": "next"},
                  "artifacts": {**original_bundle["artifacts"],
                                "events.json": {**original_bundle["artifacts"]["events.json"], "future_artifact_field": True}}}
    bundle_manifest_path.write_text(json.dumps(compatible), encoding="utf-8")
    assert read_package(bundle_manifest_path)["manifest"]["future_manifest_field"]["revision"] == "next"
    invalid_bundle = {**original_bundle, "artifacts": {**original_bundle["artifacts"],
        "events.json": {**original_bundle["artifacts"]["events.json"], "relative_path": "../escape.json"}}}
    bundle_manifest_path.write_text(json.dumps(invalid_bundle), encoding="utf-8")
    with pytest.raises(ValueError, match="unsafe"):
        read_package(bundle_manifest_path)
    oversized = {**original_bundle, "artifacts": {**original_bundle["artifacts"],
        "events.json": {**original_bundle["artifacts"]["events.json"], "size_bytes": 128_000_001}}}
    bundle_manifest_path.write_text(json.dumps(oversized), encoding="utf-8")
    with pytest.raises(ValueError, match="size"):
        read_package(bundle_manifest_path)


def test_newsroom_validator_rejects_bad_refs_and_stales_approved_draft_on_revision(tmp_path):
    import sys
    from datetime import datetime, timezone
    from pathlib import Path
    import yaml
    from content_intelligence.research import export_research_bundle
    script_dir = Path(__file__).resolve().parents[1] / "examples" / "skills" / "newsroom" / "scripts"
    sys.path.insert(0, str(script_dir))
    try:
        from newsroom import _hash_json, read_package, validate_draft
    finally:
        sys.path.pop(0)

    config = _config(tmp_path)
    config["rights_governance"] = {"mode": "strict", "register": "config/source-rights-register.yaml"}
    config["datasets"][0]["sources"] = [{"id": "news-1", "url": "https://news-1.example.org/"}]
    register_path = tmp_path / "config" / "source-rights-register.yaml"
    register_path.parent.mkdir(parents=True)
    register_path.write_text(yaml.safe_dump({"schema_version": "1.0", "sources": [{
        "source_id": "news-1", "display_name": "Synthetic fixture", "canonical_homepage": "https://news-1.example.org",
        "access_endpoint": "https://news-1.example.org", "access_method": "synthetic test fixture",
        "owner_or_publisher": "Test fixture", "permission_basis": "Synthetic acceptance fixture only",
        "allowed_operations": ["discover", "fetch_metadata", "store_metadata", "redistribute"],
        "attribution_requirements": "Retain source URL", "retention_policy": "Test lifetime",
        "rate_limit_policy": "No network access", "terms_reviewed_at": datetime.now(timezone.utc).isoformat(),
        "approval_reference": "SYNTHETIC-ONLY", "enabled": True}]}), encoding="utf-8")
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", _item("news-1", "AI lab releases a research update", rights="permitted"))
    store.close()
    build_research(config, {"id": "newsroom", "dataset_ids": ["news"], "include_terms": ["AI"]})
    detached = export_research_bundle(config, "newsroom", tmp_path / "detached")
    detached_path = Path(detached["path"])
    package = read_package(detached_path)
    evidence = next(iter(package["evidence"].values()))
    draft = {"schema_version": "1.0", "draft_id": "daily-1", "revision": 1,
        "created_at": "2026-12-05T09:00:00+08:00", "language": "zh-CN", "topic": "AI",
        "time_window": {"start": "2026-12-04T00:00:00+08:00", "end": "2026-12-05T09:00:00+08:00",
                         "timezone": "Asia/Shanghai"},
        "input_bundle_hash": package["manifest_sha256"], "status": "approved",
        "claims": [{"claim_id": "c1", "text": "来源标题显示发布了一项研究更新。", "kind": "fact",
                    "scope": "metadata", "evidence_ids": [evidence["evidence_id"]]}],
        "sections": [{"heading": "研究动态", "text": "来源标题显示发布了一项研究更新。", "claim_ids": ["c1"]}],
        "citations": [{"evidence_id": evidence["evidence_id"], "label": "来源标题", "url": evidence["source_url"]}],
        "limitations": ["仅据来源标题，不推断正文事实。"],
        "review": {"actor": "fixture-editor", "reviewed_at": "2026-12-05T09:30:00+08:00",
                   "draft_hash": None, "evidence_watermark": package["manifest"]["input_watermark"]}}
    draft["review"]["draft_hash"] = _hash_json({key: value for key, value in draft.items() if key != "review"})
    draft_path = tmp_path / "draft.json"
    draft_path.write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")
    current_path = Path(export_research_bundle(config, "newsroom", tmp_path / "current-1")["path"])
    assert validate_draft(detached_path, draft_path, current_bundle_path=current_path)["decision"] == "approved"

    edited_draft = {**draft, "claims": [{**draft["claims"][0], "text": "草稿内容已编辑但审批尚未更新。"}]}
    edited_path = tmp_path / "edited-draft.json"
    edited_path.write_text(json.dumps(edited_draft, ensure_ascii=False), encoding="utf-8")
    assert validate_draft(detached_path, edited_path, current_bundle_path=current_path)["decision"] == "stale"

    bad_draft = {**draft, "claims": [{**draft["claims"][0], "evidence_ids": ["ev-missing"]}]}
    bad_draft_path = tmp_path / "bad-draft.json"
    bad_draft_path.write_text(json.dumps(bad_draft), encoding="utf-8")
    assert validate_draft(detached_path, bad_draft_path, current_bundle_path=current_path)["decision"] == "blocked"

    revised = _item("news-1", "AI lab releases a research update", rights="permitted")
    revised["metadata"]["summary"] = "new revision to invalidate review"
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", revised)
    store.close()
    build_research(config, {"id": "newsroom", "dataset_ids": ["news"], "include_terms": ["AI"]})
    current_path = Path(export_research_bundle(config, "newsroom", tmp_path / "current-2")["path"])
    result = validate_draft(detached_path, draft_path, current_bundle_path=current_path)
    assert result["decision"] == "stale" and not result["review_valid"]

    state_path = tmp_path / "resync.json"
    state_path.write_text(json.dumps({"resync_required": True, "invalidations": []}), encoding="utf-8")
    result = validate_draft(detached_path, draft_path, current_bundle_path=current_path,
                            consumer_state_path=state_path)
    assert result["decision"] == "stale" and any("resync" in reason for reason in result["stale_reasons"])


def test_research_publication_pointer_blocks_after_rights_revocation(tmp_path):
    from datetime import datetime, timezone
    from pathlib import Path
    import sys
    import yaml
    from content_intelligence.research import build_research, publish_research_bundle

    config = _config(tmp_path)
    config["rights_governance"] = {"mode": "strict", "register": "config/source-rights-register.yaml"}
    config["datasets"][0]["sources"] = [{"id": "news-1", "url": "https://news-1.example.org/"}]
    register_path = tmp_path / "config" / "source-rights-register.yaml"
    register_path.parent.mkdir()
    approved = {"schema_version": "1.0", "sources": [{
        "source_id": "news-1", "display_name": "Synthetic fixture", "canonical_homepage": "https://news-1.example.org",
        "access_endpoint": "https://news-1.example.org", "access_method": "synthetic test fixture",
        "owner_or_publisher": "Test fixture", "permission_basis": "Synthetic acceptance fixture only",
        "allowed_operations": ["discover", "fetch_metadata", "store_metadata", "redistribute"],
        "attribution_requirements": "Retain source URL", "retention_policy": "Test lifetime",
        "rate_limit_policy": "No network access", "terms_reviewed_at": datetime.now(timezone.utc).isoformat(),
        "approval_reference": "SYNTHETIC-ONLY", "enabled": True}]}
    register_path.write_text(yaml.safe_dump(approved), encoding="utf-8")
    store = SQLiteStorage(tmp_path / "data" / "index.sqlite")
    store.put("news", _item("news-1", "AI lab releases a research update", rights="permitted"))
    store.close()
    build_research(config, {"id": "newsroom", "dataset_ids": ["news"], "include_terms": ["AI"]})
    root = tmp_path / "trusted-delivery"
    pointer = publish_research_bundle(config, "newsroom", "news", root)
    assert pointer["status"] == "approved"

    script_dir = Path(__file__).resolve().parents[1] / "examples" / "skills" / "newsroom" / "scripts"
    sys.path.insert(0, str(script_dir))
    try:
        from newsroom import read_current_package
        package = read_current_package(root, "news", "newsroom")
        assert package["current_status"] == "verified_current"
    finally:
        sys.path.pop(0)

    register_path.write_text(yaml.safe_dump({"schema_version": "1.0", "sources": []}), encoding="utf-8")
    blocked = publish_research_bundle(config, "newsroom", "news", root)
    assert blocked["status"] == "blocked"
    try:
        read_current_package(root, "news", "newsroom")
    except ValueError as exc:
        assert "not approved" in str(exc)
    else:
        raise AssertionError("revoked rights must prevent reading an old approved publication")


def test_file_snapshot_change_requires_full_reconciliation(tmp_path):
    import sys
    from pathlib import Path
    import yaml
    from content_intelligence.research import export_research_bundle
    from content_intelligence.storage import FileStorage
    example = Path(__file__).resolve().parents[1] / "examples"
    sys.path.insert(0, str(example))
    try:
        from consume_changes import reconcile_file_snapshot
    finally:
        sys.path.pop(0)
    config_path = tmp_path / "file-config.yaml"
    data = {"schema_version": "1.0", "storage": {"mode": "file", "root": "file-data"},
            "providers": {}, "datasets": [{"id": "news", "sources": []}]}
    config_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    config = {**data, "_config_dir": str(tmp_path)}
    store = FileStorage(tmp_path / "file-data")
    store.put("news", _item("file-1", "AI release note"))
    store.close()
    rule = {"id": "file-topic", "dataset_ids": ["news"], "include_terms": ["AI"]}
    build_research(config, rule)
    bundle = export_research_bundle(config, "file-topic", tmp_path / "file-bundle-1")["path"]
    state, changed = reconcile_file_snapshot({}, bundle)
    assert changed and state["resync_required"]
    state["resync_required"] = False
    state["invalidations"] = []
    store = FileStorage(tmp_path / "file-data")
    revised = _item("file-1", "AI release note")
    revised["metadata"]["summary"] = "another version"
    store.put("news", revised)
    store.close()
    build_research(config, rule)
    bundle2 = export_research_bundle(config, "file-topic", tmp_path / "file-bundle-2")["path"]
    state, changed = reconcile_file_snapshot(state, bundle2)
    assert changed and state["resync_required"] and state["invalidations"][0]["scope"] == "all"


def test_newsroom_skill_is_portable_and_consumer_scripts_use_only_stdlib():
    import ast
    from pathlib import Path
    skill_root = Path(__file__).resolve().parents[1] / "examples" / "skills" / "newsroom"
    skill_text = (skill_root / "SKILL.md").read_text(encoding="utf-8")
    assert skill_text.startswith("---\nname: newsroom\ndescription:")
    assert "publish" in skill_text.lower() and "untrusted" in skill_text.lower()
    for script in (skill_root / "scripts").glob("*.py"):
        tree = ast.parse(script.read_text(encoding="utf-8"))
        roots = {alias.name.split(".")[0] for node in ast.walk(tree)
                 if isinstance(node, ast.Import) for alias in node.names}
        roots.update(node.module.split(".")[0] for node in ast.walk(tree)
                     if isinstance(node, ast.ImportFrom) and node.module)
        assert "content_intelligence" not in roots and "openai" not in roots and "anthropic" not in roots

