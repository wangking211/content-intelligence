"""Rebuildable, rights-aware topic matches and event candidates."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from content_intelligence.content_item import canonicalize_url
from content_intelligence.config import resolve_data_root
from content_intelligence.source_rights import RightsGateError, approved_source
from content_intelligence.storage import StorageError, _SingleWriter, open_storage, stable_store_id

_RULE_KEYS = {"id", "version", "dataset_ids", "include_terms", "exclude_terms", "source_types",
              "language", "time_window_days", "enabled"}
_LANGUAGES = {"en", "zh"}
_ACTIONS = {"confirm", "reject", "lock", "split", "merge"}
MAX_RESEARCH_ARTIFACT_BYTES = 128_000_000


class ResearchError(ValueError):
    pass


def validate_rule(rule: Any) -> dict[str, Any]:
    if not isinstance(rule, dict) or set(rule) - _RULE_KEYS:
        raise ResearchError("topic rule must be an object with only supported fields")
    topic_id = rule.get("id")
    if not isinstance(topic_id, str) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]{0,62})", topic_id):
        raise ResearchError("topic rule id must be a safe lowercase slug")
    version = rule.get("version", "1")
    if isinstance(version, bool) or not isinstance(version, (str, int)) or str(version) == "":
        raise ResearchError("topic rule version must be a non-empty string or integer")
    datasets = rule.get("dataset_ids", [])
    if not isinstance(datasets, list) or not datasets or any(not isinstance(x, str) for x in datasets) or len(set(datasets)) != len(datasets):
        raise ResearchError("dataset_ids must be a non-empty list of distinct dataset ids")
    for name in ("include_terms", "exclude_terms"):
        values = rule.get(name, [])
        if not isinstance(values, list) or any(not isinstance(x, str) or not x.strip() or len(x) > 200 for x in values):
            raise ResearchError(f"{name} must be a list of non-empty terms up to 200 characters")
    source_types = rule.get("source_types", [])
    if not isinstance(source_types, list) or any(x not in {"article", "webpage", "video", "audio", "repository", "social_post", "document", "other"} for x in source_types):
        raise ResearchError("source_types contains an unsupported ContentItem type")
    language = rule.get("language")
    if language not in {None, "", *_LANGUAGES}:
        raise ResearchError("language must be en, zh, or empty")
    window = rule.get("time_window_days", 3)
    if isinstance(window, bool) or not isinstance(window, int) or not 1 <= window <= 3650:
        raise ResearchError("time_window_days must be an integer from 1 through 3650")
    if "enabled" in rule and not isinstance(rule["enabled"], bool):
        raise ResearchError("enabled must be boolean")
    return {"id": topic_id, "version": str(version), "dataset_ids": list(datasets),
            "include_terms": [x.strip() for x in rule.get("include_terms", [])],
            "exclude_terms": [x.strip() for x in rule.get("exclude_terms", [])],
            "source_types": sorted(set(source_types)), "language": language or None,
            "time_window_days": window, "enabled": rule.get("enabled", True)}


def load_rule(path: str | Path) -> dict[str, Any]:
    try:
        rule_path = Path(path).expanduser()
        if rule_path.stat().st_size > 1_000_000:
            raise ResearchError("topic rule file exceeds 1 MB")
        value = json.loads(rule_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise ResearchError(f"cannot read topic rules: {exc}") from exc
    return validate_rule(value)


def _atomic_bytes(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".research-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(5):
            try:
                os.replace(name, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        Path(name).unlink(missing_ok=True)


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _has_symlink_component(path: Path) -> bool:
    return any(component.is_symlink() for component in (path, *path.parents))


def _store_identity(root: Path) -> str:
    try:
        return stable_store_id(root)
    except StorageError as exc:
        raise ResearchError(str(exc)) from exc


def _verified_artifacts(topic_dir: Path, manifest: Any) -> dict[str, bytes]:
    if not isinstance(manifest, dict) or manifest.get("schema_version") != "1.0":
        raise ResearchError("research manifest schema is invalid")
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict) or len(artifacts) > 16:
        raise ResearchError("research manifest artifacts are invalid")
    verified = {}
    total_size = 0
    for name, details in artifacts.items():
        if not isinstance(name, str) or not isinstance(details, dict):
            raise ResearchError("research artifact record is invalid")
        relative = Path(details.get("relative_path", ""))
        if relative.is_absolute() or ".." in relative.parts:
            raise ResearchError("research artifact path is invalid")
        artifact = (topic_dir / relative).resolve()
        if not artifact.is_relative_to(topic_dir.resolve()) or not artifact.is_file():
            raise ResearchError("research artifact path is invalid")
        size = details.get("size_bytes")
        if isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= MAX_RESEARCH_ARTIFACT_BYTES:
            raise ResearchError("research artifact size is invalid or exceeds the limit")
        total_size += size
        if total_size > 256_000_000:
            raise ResearchError("research artifacts exceed the 256 MB total limit")
        if artifact.stat().st_size != size:
            raise ResearchError("research artifact size mismatch")
        body = artifact.read_bytes()
        if _hash(body) != details.get("sha256"):
            raise ResearchError("research artifact integrity check failed")
        verified[name] = body
    return verified


def _bundle_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    return {"schema_version": "1.0", "store_id": manifest["store_id"],
            "generation": manifest["generation"], "created_at": manifest["created_at"],
            "topic_id": manifest["topic_id"], "dataset_ids": manifest["dataset_ids"],
            "high_water_mark": manifest.get("high_water_mark"),
            "snapshot_fingerprint": manifest.get("snapshot_fingerprint"),
            "input_watermark": manifest["input_watermark"],
            "artifacts": {name: manifest["artifacts"][name] for name in
                          ("matches.jsonl", "events.json", "evidence.jsonl") if name in manifest["artifacts"]},
            "limitations": ["Detached bundle integrity does not establish current rights or membership.",
                            "Verify against the current producer generation before approving a draft."]}


def _delivery_rights(config: dict[str, Any], dataset_id: str, source_ids: set[str],
                     needs_body: bool, evidence_rights_statuses: set[str] | None = None) -> dict[str, Any]:
    governance = config.get("rights_governance", {})
    config_dir = Path(config.get("_config_dir", ".")).resolve()
    register_path = Path(governance.get("register", "config/source-rights-register.yaml"))
    if not register_path.is_absolute():
        register_path = config_dir / register_path
    try:
        register_bytes = register_path.read_bytes()
        register = yaml.safe_load(register_bytes)
    except (OSError, UnicodeError, yaml.YAMLError):
        return {"status": "blocked", "reason_code": "RIGHTS_REGISTER_UNAVAILABLE",
                "valid_until": None, "rights_register_sha256": None, "sources": {}}
    fingerprint = _hash(register_bytes)
    if evidence_rights_statuses and evidence_rights_statuses != {"permitted"}:
        return {"status": "blocked", "reason_code": "EVIDENCE_RIGHTS_UNKNOWN_OR_RESTRICTED",
                "valid_until": None, "rights_register_sha256": fingerprint, "sources": {}}
    if governance.get("mode", "compatibility") != "strict" or not source_ids:
        return {"status": "unknown", "reason_code": "STRICT_SOURCE_APPROVAL_REQUIRED",
                "valid_until": None, "rights_register_sha256": fingerprint, "sources": {}}
    configured = {source.get("rights_source_id", source.get("id")): source
                  for dataset in config.get("datasets", []) if dataset.get("id") == dataset_id
                  for source in dataset.get("sources", [])}
    source_records = {record.get("source_id"): record for record in register.get("sources", [])
                      if isinstance(record, dict)} if isinstance(register, dict) else {}
    approvals = {}
    expiries = []
    required = {"discover", "fetch_metadata", "store_metadata", "redistribute"}
    if needs_body:
        required.update({"fetch_body", "store_body", "quote"})
    for source_id in sorted(source_ids):
        source, record = configured.get(source_id), source_records.get(source_id)
        if source is None or record is None:
            return {"status": "blocked", "reason_code": "SOURCE_APPROVAL_MISSING",
                    "valid_until": None, "rights_register_sha256": fingerprint, "sources": approvals}
        try:
            approved = approved_source(config, source)
        except RightsGateError:
            return {"status": "blocked", "reason_code": "SOURCE_APPROVAL_INVALID_OR_EXPIRED",
                    "valid_until": None, "rights_register_sha256": fingerprint, "sources": approvals}
        operations = sorted(set(approved.get("allowed_operations", []))) if approved else []
        if approved is None or not required.issubset(operations):
            return {"status": "blocked", "reason_code": "SOURCE_SCOPE_INSUFFICIENT",
                    "valid_until": None, "rights_register_sha256": fingerprint, "sources": approvals}
        reviewed = datetime.fromisoformat(approved["terms_reviewed_at"].replace("Z", "+00:00"))
        max_age = int(governance.get("max_terms_age_days", 365))
        expiries.append(reviewed + timedelta(days=max_age))
        if approved.get("approval_expires_at"):
            expiries.append(datetime.fromisoformat(approved["approval_expires_at"].replace("Z", "+00:00")))
        approvals[source_id] = {"operations": operations, "approval_reference": approved.get("approval_reference")}
    valid_until = min(expiries).astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") if expiries else None
    return {"status": "approved", "reason_code": None, "valid_until": valid_until,
            "rights_register_sha256": fingerprint, "sources": approvals}


def _date(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _normalize_title(value: str) -> str:
    value = value.casefold().strip()
    value = re.sub(r"[\W_]+", " ", value, flags=re.UNICODE)
    return " ".join(value.split())


def _language(text: str) -> str | None:
    letters = [char for char in text if char.isalpha()]
    if not letters:
        return None
    cjk = sum("\u3400" <= char <= "\u9fff" for char in letters)
    latin = sum("LATIN" in __import__("unicodedata").name(char, "") for char in letters)
    if cjk and not latin:
        return "zh"
    if latin and not cjk:
        return "en"
    return None


def _term_present(term: str, text: str) -> bool:
    term_folded, text_folded = term.casefold(), text.casefold()
    if not any("\u3400" <= c <= "\u9fff" for c in term):
        return re.search(rf"(?<![\w]){re.escape(term_folded)}(?![\w])", text_folded, flags=re.UNICODE) is not None
    return term_folded in text_folded


def _safe_source_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        if urlsplit(value).username or urlsplit(value).password:
            return None
        return canonicalize_url(value)
    except (ValueError, TypeError):
        return None


def _topic_match(rule: dict[str, Any], dataset_id: str, row: dict[str, Any]) -> dict[str, Any] | None:
    if rule["source_types"] and row.get("type") not in rule["source_types"]:
        return None
    rights = row.get("rights") if isinstance(row.get("rights"), dict) else {}
    if rights.get("status") == "restricted":
        return None
    permitted = rights.get("status") == "permitted" and bool(rights.get("permission_basis"))
    fields = {"title": str(row.get("title") or "")}
    source = row.get("source") if isinstance(row.get("source"), dict) else {}
    if source.get("author"):
        fields["author"] = str(source["author"])
    if permitted and isinstance(row.get("content_text"), str):
        fields["content_text"] = row["content_text"]
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    if permitted and isinstance(metadata.get("summary"), str):
        fields["summary"] = metadata["summary"]
    searchable = "\n".join(fields.values())
    language = _language(fields["title"])
    if rule["language"] and language != rule["language"]:
        return None
    include_hits = [(field, term) for term in rule["include_terms"] for field, value in fields.items()
                    if _term_present(term, value)]
    if rule["include_terms"] and not include_hits:
        return None
    if any(_term_present(term, searchable) for term in rule["exclude_terms"]):
        return None
    source_url = _safe_source_url(source.get("url"))
    matched_fields = sorted({field for field, _ in include_hits} or {"title"})
    permitted_assets = [asset for asset in row.get("assets", []) if isinstance(asset, dict)
                        and asset.get("rights_status") == "permitted" and isinstance(asset.get("sha256"), str)]
    return {"topic_id": rule["id"], "rule_version": rule["version"], "dataset_id": dataset_id,
            "content_id": row["id"], "revision": row["revision"], "matched_fields": matched_fields,
            "reason": ("Matched include terms: " + ", ".join(sorted({term for _, term in include_hits}))) if include_hits else "No include terms configured; matched topic scope",
            "observed_at": row.get("fetched_at"), "language": language,
            "title": str(row.get("title") or ""), "content_type": row.get("type"),
            "published_at": source.get("published_at"), "source_id": source.get("source_id"),
            "source_url": source_url, "asset_sha256": permitted_assets[0].get("sha256") if permitted_assets else None,
            "rights_status": rights.get("status", "unknown"),
            "rights_scope": "permitted_text" if "summary" in matched_fields or "content_text" in matched_fields else "metadata"}


def _event_id(topic_id: str, dataset_id: str, stable_anchor: str) -> str:
    # A ContentItem identity is stable when its payload revision changes. The
    # event title and revision are deliberately excluded from this seed.
    seed = "\0".join((topic_id, dataset_id, stable_anchor))
    return "evt-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _events(matches: list[dict[str, Any]], rule: dict[str, Any]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    singles = []
    for match in matches:
        title_key = _normalize_title(match["title"])
        published = _date(match.get("published_at"))
        if not title_key or published is None:
            singles.append((match, title_key or match["content_id"], published))
        else:
            groups.setdefault((match["dataset_id"], title_key), []).append(match)
    result = []
    for (dataset_id, title_key), items in groups.items():
        items.sort(key=lambda row: (_date(row.get("published_at")), row["content_id"]))
        clusters: list[list[dict[str, Any]]] = []
        for item in items:
            stamp = _date(item.get("published_at"))
            if not clusters or (stamp - _date(clusters[-1][0].get("published_at"))).total_seconds() > rule["time_window_days"] * 86400:
                clusters.append([item])
            else:
                clusters[-1].append(item)
        for cluster in clusters:
            result.append(_make_event(rule, dataset_id, title_key, cluster))
    for item, title_key, _ in singles:
        result.append(_make_event(rule, item["dataset_id"], title_key, [item]))
    return sorted(result, key=lambda event: (event["dataset_id"], event["title"].casefold(), event["event_id"]))


def _make_event(rule: dict[str, Any], dataset_id: str, title_key: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    items = sorted(items, key=lambda item: (item["content_id"], item["revision"]))
    stamps = [_date(item.get("observed_at")) for item in items]
    stamps = [stamp for stamp in stamps if stamp]
    members = [{"content_id": item["content_id"], "revision": item["revision"]} for item in items]
    evidence = []
    for item in items:
        for field in item["matched_fields"]:
            record = {"dataset_id": dataset_id, "content_id": item["content_id"], "revision": item["revision"],
                             "source_url": item["source_url"], "field": field,
                             "rights_scope": item["rights_scope"], "observed_at": item.get("observed_at"),
                             "published_at": item.get("published_at"), "asset_sha256": item.get("asset_sha256"),
                             "rights_status": item.get("rights_status", "unknown")}
            record["evidence_id"] = "ev-" + _hash(_json_bytes(record))[:24]
            record["event_id"] = None
            record["generation"] = None
            evidence.append(record)
    identity_item = min(items, key=lambda item: item["content_id"])
    stable_anchor = identity_item["content_id"]
    observed_times = sorted((i.get("observed_at") for i in items if i.get("observed_at")),
                            key=lambda value: (_date(value) or datetime.max.replace(tzinfo=timezone.utc), value))
    published_times = sorted((i.get("published_at") for i in items if _date(i.get("published_at"))),
                             key=lambda value: (_date(value), value))
    return {"event_id": _event_id(rule["id"], dataset_id, stable_anchor),
            "topic_id": rule["id"], "dataset_id": dataset_id, "status": "candidate",
            "title": items[0]["title"], "first_seen": observed_times[0] if observed_times else None,
            "last_seen": observed_times[-1] if observed_times else None,
            "published_at": published_times[0] if published_times else None,
            "event_time": None, "members": members, "evidence_refs": evidence,
            "independent_source_count": None,
            "merge_reason": "Exact normalized title within the configured time window; candidate only",
            "algorithm_version": "2", "manual_decision_version": 0, "review_status": "unreviewed",
            "lineage": {"kind": "base", "parent_event_ids": [], "superseded_event_ids": [],
                        "decision_id": None, "stable_anchor": stable_anchor}}


def _decisions_path(topic_dir: Path) -> Path:
    return topic_dir / "decisions.json"


def _read_decisions(topic_dir: Path) -> dict[str, Any]:
    try:
        path = _decisions_path(topic_dir)
        if path.stat().st_size > 16_000_000:
            raise ResearchError("decision journal exceeds the 16 MB limit")
        value = json.loads(path.read_text(encoding="utf-8"))
    except ResearchError:
        raise
    except FileNotFoundError:
        return {"schema_version": "1.0", "version": 0, "decisions": []}
    except (OSError, ValueError, UnicodeError) as exc:
        raise ResearchError("decision journal is unreadable; refusing to overwrite it") from exc
    if (not isinstance(value, dict) or value.get("schema_version") != "1.0"
            or not isinstance(value.get("version"), int) or isinstance(value.get("version"), bool)
            or value["version"] < 0 or not isinstance(value.get("decisions"), list)
            or value["version"] != len(value["decisions"])):
        raise ResearchError("decision journal is corrupt or unsupported; refusing to overwrite it")
    for index, entry in enumerate(value["decisions"], start=1):
        if (not isinstance(entry, dict) or entry.get("version") != index
                or entry.get("action") not in _ACTIONS or not isinstance(entry.get("event_id"), str)):
            raise ResearchError("decision journal entry is corrupt; refusing to overwrite it")
    return value


def _review_fingerprint(event: dict[str, Any]) -> str:
    evidence = [{key: value for key, value in reference.items() if key not in {"generation", "event_id"}}
                for reference in event.get("evidence_refs", [])]
    snapshot = {"members": sorted(event.get("members", []), key=lambda row: (row.get("content_id", ""), row.get("revision", -1))),
                "evidence_refs": sorted(evidence, key=lambda row: (row.get("content_id", ""), row.get("revision", -1), row.get("field", "")))}
    return _hash(_json_bytes(snapshot))


def record_decision(config: dict[str, Any], topic_id: str, action: str, event_id: str, *,
                    expected_version: int | None = None, other_event_ids: list[str] | None = None,
                    member: dict[str, Any] | None = None, note: str | None = None,
                    actor: str = "local-operator") -> dict[str, Any]:
    if (not isinstance(topic_id, str) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]{0,62})", topic_id)
            or action not in _ACTIONS or not event_id.startswith("evt-")):
        raise ResearchError("invalid decision action or event id")
    topic_dir = resolve_data_root(config) / "research" / topic_id
    topic_dir.mkdir(parents=True, exist_ok=True)
    try:
        lock = _SingleWriter(topic_dir / ".decisions.lock")
    except StorageError as exc:
        raise ResearchError("another decision writer holds the journal lock; retry") from exc
    try:
        # Read and compare the journal version while holding an OS-level lock.
        # The expected version makes simultaneous stale clients fail explicitly.
        _, _, visible_events = read_research(config, topic_id)
        visible_by_id = {event["event_id"]: event for event in visible_events}
        if event_id not in visible_by_id:
            raise ResearchError("event candidate is not in the current research generation")
        state = _read_decisions(topic_dir)
        if expected_version is not None and expected_version != state["version"]:
            raise ResearchError("DECISION_VERSION_CONFLICT")
        if action == "split" and (not isinstance(member, dict) or not isinstance(member.get("content_id"), str)
                                   or isinstance(member.get("revision"), bool) or not isinstance(member.get("revision"), int)):
            raise ResearchError("split requires one content_id and revision")
        if action == "merge" and (not other_event_ids or event_id not in other_event_ids):
            raise ResearchError("merge requires at least two event ids including event_id")
        if action == "merge" and (len(set(other_event_ids or [])) < 2 or set(other_event_ids or []) - set(visible_by_id)):
            raise ResearchError("merge event ids must be distinct candidates in the current generation")
        if action == "merge" and len({visible_by_id[value]["dataset_id"] for value in set(other_event_ids or [])}) != 1:
            raise ResearchError("events from different datasets cannot be merged")
        if note is not None and (not isinstance(note, str) or len(note) > 500):
            raise ResearchError("decision note is limited to 500 characters")
        if not isinstance(actor, str) or len(actor) > 80:
            raise ResearchError("actor must be a string up to 80 characters")
        reviewed = {event_id: _review_fingerprint(visible_by_id[event_id])}
        if action == "merge":
            reviewed = {candidate_id: _review_fingerprint(visible_by_id[candidate_id])
                        for candidate_id in sorted(set(other_event_ids or []))}
        entry = {"decision_id": uuid.uuid4().hex, "action": action, "event_id": event_id,
                 "other_event_ids": sorted(set(other_event_ids or [])), "member": member,
                 "note": note, "actor": actor,
                 "reviewed_event_fingerprints": reviewed,
                 "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
        if action == "lock":
            entry["locked_members"] = visible_by_id[event_id]["members"]
        if action == "split" and not any((m["content_id"], m["revision"]) == (member["content_id"], member["revision"])
                                           for m in visible_by_id[event_id]["members"]):
            raise ResearchError("split member is not part of the event")
        state["version"] += 1
        entry["version"] = state["version"]
        state["decisions"].append(entry)
        _atomic_bytes(_decisions_path(topic_dir), _json_bytes(state))
        return state
    finally:
        lock.close()


def _apply_decisions(events: list[dict[str, Any]], decisions: dict[str, Any], current_matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {event["event_id"]: event for event in events}
    current_refs = {(match["content_id"], match["revision"], match["dataset_id"]): match for match in current_matches}

    def review_matches(decision: dict[str, Any], event_ids: list[str]) -> bool:
        expected = decision.get("reviewed_event_fingerprints")
        if not isinstance(expected, dict):
            return False
        return all(event_id in by_id and expected.get(event_id) == _review_fingerprint(by_id[event_id])
                   for event_id in event_ids)

    for decision in decisions.get("decisions", []):
        action = decision.get("action")
        event_id = decision.get("event_id")
        if action == "split" and event_id in by_id:
            event = by_id[event_id]
            if not review_matches(decision, [event_id]):
                event["review_status"] = "stale"
                event["stale_decision_version"] = decision["version"]
                continue
            member = decision.get("member") or {}
            ref = (member.get("content_id"), member.get("revision"))
            selected = next((m for m in event["members"] if (m["content_id"], m["revision"]) == ref), None)
            if selected and len(event["members"]) > 1:
                event["manual_decision_version"] = decision["version"]
                event["merge_reason"] = "Manually split; remaining members retained as a separate candidate"
                event["members"].remove(selected)
                evidence = [e for e in event["evidence_refs"] if (e["content_id"], e["revision"]) == ref]
                event["evidence_refs"] = [e for e in event["evidence_refs"] if (e["content_id"], e["revision"]) != ref]
                match = next((m for m in current_matches if (m["content_id"], m["revision"]) == ref and m["dataset_id"] == event["dataset_id"]), None)
                if match:
                    split_event = _make_event({"id": event["topic_id"], "time_window_days": 1}, event["dataset_id"],
                                              _normalize_title(match["title"]) + " split " + decision["decision_id"], [match])
                    split_event["event_id"] = "evt-" + _hash((event_id + "\0" + decision["decision_id"]).encode("utf-8"))[:24]
                    split_event["evidence_refs"] = evidence
                    split_event["manual_decision_version"] = decision["version"]
                    split_event["review_status"] = "reviewed"
                    split_event["lineage"] = {"kind": "split", "parent_event_ids": [event_id],
                                               "superseded_event_ids": [], "decision_id": decision["decision_id"],
                                               "stable_anchor": match["content_id"]}
                    by_id[split_event["event_id"]] = split_event
    for decision in decisions.get("decisions", []):
        if decision.get("action") != "merge":
            continue
        ids = decision.get("other_event_ids", [])
        target = by_id.get(decision.get("event_id"))
        sources = [by_id[event_id] for event_id in ids if event_id in by_id and event_id != decision.get("event_id")]
        if target is None or len(sources) < 1:
            continue
        if not review_matches(decision, sorted(set(ids))):
            for candidate_id in ids:
                if candidate_id in by_id:
                    by_id[candidate_id]["review_status"] = "stale"
                    by_id[candidate_id]["stale_decision_version"] = decision["version"]
            continue
        parent_ids = sorted(set(ids))
        for extra in sources:
            if extra["dataset_id"] != target["dataset_id"]:
                continue
            target["members"] = sorted({(m["content_id"], m["revision"]): m for m in target["members"] + extra["members"]}.values(), key=lambda m: (m["content_id"], m["revision"]))
            target["evidence_refs"].extend(extra["evidence_refs"])
            by_id.pop(extra["event_id"], None)
        target["event_id"] = decision["event_id"]
        target["merge_reason"] = (decision.get("note") or "Manually merged")[:500]
        target["review_status"] = "reviewed"
        target["manual_decision_version"] = decision["version"]
        target["lineage"] = {"kind": "merge", "parent_event_ids": parent_ids,
                              "superseded_event_ids": [value for value in parent_ids if value != target["event_id"]],
                              "decision_id": decision["decision_id"],
                              "stable_anchor": target.get("lineage", {}).get("stable_anchor")}
    latest: dict[str, dict[str, Any]] = {}
    for decision in decisions.get("decisions", []):
        if decision.get("action") in {"confirm", "reject", "lock"}:
            latest[decision["event_id"]] = decision
    for event_id, decision in latest.items():
        event = by_id.get(event_id)
        if not event:
            continue
        if not review_matches(decision, [event_id]):
            event["review_status"] = "stale"
            event["status"] = "candidate"
            event["stale_decision_version"] = decision["version"]
            continue
        if decision["action"] == "confirm":
            event["status"] = "confirmed"
        elif decision["action"] == "reject":
            event["status"] = "rejected"
        event["review_status"] = "reviewed"
        event["manual_decision_version"] = decision["version"]
        if decision["action"] == "lock":
            allowed = {(m.get("content_id"), m.get("revision")) for m in (decision.get("locked_members") or event["members"])}
            event["members"] = [m for m in event["members"] if (m["content_id"], m["revision"]) in allowed]
            event["evidence_refs"] = [e for e in event["evidence_refs"] if (e["content_id"], e["revision"]) in allowed]
    # Evidence always points at a currently visible revision in this dataset.
    for event in by_id.values():
        visible = {(m["content_id"], m["revision"]) for m in event["members"]
                   if (m["content_id"], m["revision"], event["dataset_id"]) in current_refs}
        event["members"] = [m for m in event["members"] if (m["content_id"], m["revision"]) in visible]
        event["evidence_refs"] = [e for e in event["evidence_refs"] if (e["content_id"], e["revision"]) in visible]
    return sorted((event for event in by_id.values() if event["members"]), key=lambda e: (e["dataset_id"], e["title"].casefold(), e["event_id"]))


def build_research(config: dict[str, Any], rule: dict[str, Any], dataset_ids: list[str] | None = None,
                   *, force: bool = False) -> dict[str, Any]:
    rule = validate_rule(rule)
    configured = {dataset["id"] for dataset in config["datasets"]}
    selected = dataset_ids or rule["dataset_ids"]
    if not selected or set(selected) - configured or set(selected) - set(rule["dataset_ids"]):
        raise ResearchError("requested datasets must be configured and listed in dataset_ids")
    if not rule["enabled"]:
        raise ResearchError("topic rule is disabled")
    root = resolve_data_root(config)
    catalog_path = root / "catalog.json"
    catalog_generation = None
    if config["storage"]["mode"] == "file" and catalog_path.is_file():
        catalog_generation = json.loads(catalog_path.read_text(encoding="utf-8")).get("generation")
    store = open_storage(config["storage"]["mode"], root, root / config["storage"].get("sqlite", "index.sqlite"),
                         read_only=True, max_asset_bytes=config["storage"].get("max_asset_bytes", 25_000_000))
    try:
        raw_db = getattr(store, "db", None) or getattr(getattr(store, "index", None), "db", None)
        if raw_db is not None:
            raw_db.execute("BEGIN")
        rows = [(dataset, row) for dataset in selected for row in store.export(dataset, history=False)]
        try:
            high_water_mark = store.change_page(0, 1).get("high_water_mark")
        except StorageError:
            high_water_mark = None
        if catalog_generation is not None:
            current_catalog_generation = json.loads(catalog_path.read_text(encoding="utf-8")).get("generation")
            if catalog_generation != current_catalog_generation:
                raise ResearchError("File store changed during research snapshot; rerun build")
    finally:
        store.close()
    input_digest = hashlib.sha256()
    for dataset, row in rows:
        rights = row.get("rights") if isinstance(row.get("rights"), dict) else {}
        permitted = rights.get("status") == "permitted" and bool(rights.get("permission_basis"))
        safe_input = {"dataset_id": dataset, "id": row.get("id"), "revision": row.get("revision"),
                      "type": row.get("type"), "title": row.get("title"), "source": row.get("source"),
                      "rights": {"status": rights.get("status"), "permission_basis": rights.get("permission_basis")},
                      "assets": [{key: asset.get(key) for key in ("type", "mime", "sha256", "size_bytes", "rights_status")}
                                 for asset in row.get("assets", []) if isinstance(asset, dict)]}
        if permitted:
            safe_input["content_text"] = row.get("content_text")
            summary = row.get("metadata", {}).get("summary") if isinstance(row.get("metadata"), dict) else None
            safe_input["summary"] = summary
        input_digest.update(json.dumps(safe_input, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":"), default=str).encode("utf-8"))
        input_digest.update(b"\n")
    input_watermark = input_digest.hexdigest()
    matches = [result for dataset, row in rows if (result := _topic_match(rule, dataset, row)) is not None]
    events = _events(matches, rule)
    topic_dir = root / "research" / rule["id"]
    decision_state = _read_decisions(topic_dir)
    events = _apply_decisions(events, decision_state, matches)
    rules_version = _hash(_json_bytes(rule))
    build_fingerprint = _hash(_json_bytes({"input": input_watermark, "rules": rules_version,
                                           "decision_version": decision_state["version"], "datasets": sorted(selected)}))
    manifest_path = topic_dir / "manifest.json"
    if not force:
        try:
            previous = json.loads(manifest_path.read_text(encoding="utf-8"))
            if previous.get("build_fingerprint") == build_fingerprint and previous.get("store_id"):
                _verified_artifacts(topic_dir, previous)
                bundle_path = topic_dir / "bundle_manifest.json"
                if not bundle_path.exists():
                    _atomic_bytes(bundle_path, _json_bytes(_bundle_manifest(previous)))
                return previous
        except (OSError, ValueError, ResearchError):
            pass
    generation = uuid.uuid4().hex
    evidence_records = []
    for event in events:
        for reference in event["evidence_refs"]:
            reference["event_id"] = event["event_id"]
            reference["generation"] = generation
            evidence_records.append(reference)
    match_body = b"".join((json.dumps(match, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
                         for match in matches)
    events_body = _json_bytes({"schema_version": "1.0", "events": events})
    rules_body = _json_bytes(rule)
    evidence_body = b"".join((json.dumps(reference, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
                             for reference in sorted(evidence_records, key=lambda row: (row["dataset_id"], row["evidence_id"])))
    bodies = {"matches.jsonl": match_body, "events.json": events_body,
              "rules.json": rules_body, "evidence.jsonl": evidence_body}
    if any(len(body) > MAX_RESEARCH_ARTIFACT_BYTES for body in bodies.values()):
        raise ResearchError(f"research artifact exceeds {MAX_RESEARCH_ARTIFACT_BYTES} bytes")
    artifacts = {}
    for name, body in bodies.items():
        artifact_name = f"generation-{generation}.{name}"
        _atomic_bytes(topic_dir / artifact_name, body)
        artifacts[name] = {"relative_path": artifact_name, "sha256": _hash(body), "size_bytes": len(body)}
    store_id = _store_identity(root)
    file_mode = config["storage"]["mode"] == "file"
    manifest = {"schema_version": "1.0", "generation": generation,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "store_id": store_id, "storage_mode": config["storage"]["mode"],
                "topic_id": rule["id"], "dataset_ids": sorted(selected), "input_watermark": input_watermark,
                "high_water_mark": None if file_mode else high_water_mark,
                "snapshot_fingerprint": input_watermark if file_mode else None,
                "rules_version": rules_version, "decision_version": decision_state["version"],
                "build_fingerprint": build_fingerprint, "counts": {"items": len(rows), "matches": len(matches), "events": len(events)},
                "artifacts": artifacts,
                "limitations": ["Topic matches are rule-based research aids, not fact checks.",
                                "Event groups require exact normalized titles within a time window; independent source count remains unknown.",
                                "Only currently visible dataset members and rights-permitted text evidence are included."]}
    _atomic_bytes(manifest_path, _json_bytes(manifest))
    _atomic_bytes(topic_dir / "bundle_manifest.json", _json_bytes(_bundle_manifest(manifest)))
    return manifest


def read_research(config: dict[str, Any], topic_id: str, dataset_id: str | None = None, *,
                  refresh: bool = True) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]{0,62})", topic_id):
        raise ResearchError("invalid topic id")
    topic_dir = resolve_data_root(config) / "research" / topic_id
    def load_artifacts():
        try:
            manifest_path = topic_dir / "manifest.json"
            if manifest_path.stat().st_size > 1_000_000:
                raise ResearchError("research manifest exceeds 1 MB")
            current_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except ResearchError:
            raise
        except (OSError, ValueError, UnicodeError) as exc:
            raise ResearchError("research manifest is missing or corrupt") from exc
        return current_manifest, _verified_artifacts(topic_dir, current_manifest)

    manifest, decoded = load_artifacts()
    rule_body = decoded.get("rules.json")
    if not rule_body:
        raise ResearchError("research generation has no rules artifact")
    # A read/export also reconciles current membership and rights so stale evidence
    # cannot survive until an operator happens to run a separate build command.
    if refresh:
        refreshed = build_research(config, validate_rule(json.loads(rule_body)), manifest.get("dataset_ids"))
        if refreshed.get("generation") != manifest.get("generation"):
            manifest, decoded = load_artifacts()
    matches = [json.loads(line) for line in decoded.get("matches.jsonl", b"").splitlines() if line]
    events = json.loads(decoded.get("events.json", b"{}")).get("events", [])
    if not refresh:
        root = resolve_data_root(config)
        store = open_storage(config["storage"]["mode"], root, root / config["storage"].get("sqlite", "index.sqlite"),
                             read_only=True, max_asset_bytes=config["storage"].get("max_asset_bytes", 25_000_000))
        try:
            allowed = set()
            for match in matches:
                dataset = match["dataset_id"]
                identity = match["content_id"]
                if not store.has_membership(dataset, identity):
                    continue
                current = store.get(identity)
                if not current or current.get("revision") != match.get("revision"):
                    continue
                current_rights = current.get("rights", {})
                if current_rights.get("status") == "restricted":
                    continue
                if match.get("rights_scope") == "permitted_text" and (current_rights.get("status") != "permitted" or not current_rights.get("permission_basis")):
                    continue
                allowed.add((dataset, identity, match["revision"]))
            matches = [match for match in matches if (match["dataset_id"], match["content_id"], match["revision"]) in allowed]
            for event in events:
                dataset = event["dataset_id"]
                event["members"] = [member for member in event.get("members", [])
                                    if (dataset, member["content_id"], member["revision"]) in allowed]
                event["evidence_refs"] = [ref for ref in event.get("evidence_refs", [])
                                          if (dataset, ref["content_id"], ref["revision"]) in allowed]
            events = [event for event in events if event.get("members")]
        finally:
            store.close()
    if dataset_id:
        matches = [item for item in matches if item.get("dataset_id") == dataset_id]
        events = [item for item in events if item.get("dataset_id") == dataset_id]
    return manifest, matches, events


def export_research(config: dict[str, Any], topic_id: str, output: str | Path, fmt: str = "jsonl",
                    dataset_id: str | None = None) -> dict[str, Any]:
    if fmt not in {"json", "jsonl", "markdown"}:
        raise ResearchError("format must be json, jsonl, or markdown")
    manifest, matches, events = read_research(config, topic_id, dataset_id)
    if fmt == "json":
        body = _json_bytes({"manifest": manifest, "matches": matches, "events": events})
    elif fmt == "jsonl":
        body = b"".join(_json_bytes({"record_type": "match", **item}) for item in matches)
        body += b"".join(_json_bytes({"record_type": "event", **item}) for item in events)
    else:
        lines = [f"# Research topic: {topic_id}", "", f"Generation: {manifest['generation']}", "",
                 "## Event candidates", ""]
        lines.extend(f"- **{event['status']}** {event['title']} — {len(event['members'])} item(s); {event['merge_reason']}"
                     for event in events)
        body = ("\n".join(lines) + "\n").encode("utf-8")
    destination = Path(output).expanduser().resolve()
    _atomic_bytes(destination, body)
    return {"path": str(destination), "sha256": _hash(body), "size_bytes": len(body), "generation": manifest["generation"]}


def export_research_bundle(config: dict[str, Any], topic_id: str, output_dir: str | Path,
                          dataset_id: str | None = None) -> dict[str, Any]:
    manifest, matches, _ = read_research(config, topic_id)
    source_dir = resolve_data_root(config) / "research" / topic_id
    dataset_ids = manifest.get("dataset_ids")
    if not isinstance(dataset_ids, list) or len(dataset_ids) != 1:
        raise ResearchError("detached bundles require a ResearchBundle built for exactly one dataset")
    scoped_dataset = dataset_ids[0]
    if dataset_id is not None and dataset_id != scoped_dataset:
        raise ResearchError("requested dataset does not match the complete ResearchBundle scope")
    producer_manifest_path = source_dir / "manifest.json"
    producer_manifest_bytes = producer_manifest_path.read_bytes()
    producer_manifest = json.loads(producer_manifest_bytes)
    verified = _verified_artifacts(source_dir, producer_manifest)
    bundle = _bundle_manifest(producer_manifest)
    source_ids = {item.get("source_id") for item in matches if isinstance(item.get("source_id"), str)}
    delivery = _delivery_rights(config, scoped_dataset, source_ids,
                                any(item.get("rights_scope") == "permitted_text" for item in matches),
                                {item.get("rights_status") for item in matches})
    bundle.update({"dataset_id": scoped_dataset, "dataset_ids": [scoped_dataset],
                   "manifest_sha256": _hash(producer_manifest_bytes),
                   "producer_manifest": {"relative_path": "producer_manifest.json",
                                         "sha256": _hash(producer_manifest_bytes),
                                         "size_bytes": len(producer_manifest_bytes)},
                   "watermark": producer_manifest["input_watermark"],
                   "rights_register_sha256": delivery["rights_register_sha256"],
                   "source_scope": {"source_ids": sorted(source_ids), "approvals": delivery["sources"]},
                   "authorization": {"status": delivery["status"], "reason_code": delivery["reason_code"],
                                     "valid_until": delivery["valid_until"]},
                   "dataset_scope": {"dataset_id": scoped_dataset, "complete": True,
                                     "generation": producer_manifest["generation"]}})
    destination = Path(output_dir).expanduser().absolute()
    if _has_symlink_component(destination):
        raise ResearchError("bundle destination must not contain symbolic links")
    if destination.exists():
        raise ResearchError("bundle destination already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".newsroom-bundle-", dir=destination.parent))
    try:
        for name, details in bundle["artifacts"].items():
            relative = Path(details["relative_path"])
            if relative.is_absolute() or ".." in relative.parts:
                raise ResearchError("bundle artifact path is invalid")
            _atomic_bytes(staging / relative, verified[name])
        _atomic_bytes(staging / "producer_manifest.json", producer_manifest_bytes)
        _atomic_bytes(staging / "bundle_manifest.json", _json_bytes(bundle))
        os.replace(staging, destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {"path": str(destination / "bundle_manifest.json"), "generation": manifest["generation"],
            "store_id": manifest["store_id"], "dataset_id": scoped_dataset,
            "manifest_sha256": bundle["manifest_sha256"], "watermark": bundle["watermark"],
            "rights_register_sha256": bundle["rights_register_sha256"],
            "authorization_status": delivery["status"], "valid_until": delivery["valid_until"],
            "artifact_count": len(bundle["artifacts"])}


def publish_research_bundle(config: dict[str, Any], topic_id: str, dataset_id: str,
                            output_root: str | Path) -> dict[str, Any]:
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]{0,62})", dataset_id):
        raise ResearchError("invalid delivery dataset id")
    manifest, matches, _ = read_research(config, topic_id)
    if manifest.get("dataset_ids") != [dataset_id]:
        raise ResearchError("publish requires a complete ResearchBundle built for exactly the requested dataset")
    source_ids = {item.get("source_id") for item in matches if isinstance(item.get("source_id"), str)}
    delivery = _delivery_rights(config, dataset_id, source_ids,
                                any(item.get("rights_scope") == "permitted_text" for item in matches),
                                {item.get("rights_status") for item in matches})
    producer_manifest_path = resolve_data_root(config) / "research" / topic_id / "manifest.json"
    producer_manifest_sha256 = _hash(producer_manifest_path.read_bytes())
    root = Path(output_root).expanduser().absolute()
    if _has_symlink_component(root):
        raise ResearchError("delivery root must not be a symbolic link")
    root.mkdir(parents=True, exist_ok=True)
    dataset_root = root / dataset_id
    if dataset_root.is_symlink():
        raise ResearchError("delivery dataset directory must not be a symbolic link")
    dataset_root.mkdir(exist_ok=True)
    scoped_root = dataset_root / topic_id
    if scoped_root.is_symlink():
        raise ResearchError("delivery scope directory must not be a symbolic link")
    scoped_root.mkdir(parents=True, exist_ok=True)
    pointer_path = scoped_root / "current.json"
    if pointer_path.is_symlink():
        raise ResearchError("delivery pointer must not be a symbolic link")
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    if delivery["status"] != "approved":
        pointer = {"schema_version": "1.0", "dataset_id": dataset_id, "topic_id": topic_id,
                   "status": "blocked", "reason_code": delivery["reason_code"],
                   "generation": manifest["generation"], "manifest_sha256": producer_manifest_sha256,
                   "rights_register_sha256": delivery["rights_register_sha256"],
                   "valid_until": delivery["valid_until"], "checked_at": checked_at}
        _atomic_bytes(pointer_path, _json_bytes(pointer))
        return pointer
    publication_id = _hash((producer_manifest_sha256 + str(delivery["rights_register_sha256"])).encode())[:24]
    package_dir = scoped_root / "publications" / publication_id
    if (scoped_root / "publications").is_symlink():
        raise ResearchError("publication directory must not be a symbolic link")
    package_dir.parent.mkdir(parents=True, exist_ok=True)
    if package_dir.is_symlink() or package_dir.parent.is_symlink():
        raise ResearchError("publication directory must not be a symbolic link")
    if not package_dir.exists():
        export_research_bundle(config, topic_id, package_dir, dataset_id=dataset_id)
    bundle_manifest_path = package_dir / "bundle_manifest.json"
    try:
        bundle = json.loads(bundle_manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise ResearchError("published bundle is missing or corrupt") from exc
    if (bundle.get("manifest_sha256") != producer_manifest_sha256
            or bundle.get("rights_register_sha256") != delivery["rights_register_sha256"]
            or bundle.get("authorization", {}).get("status") != "approved"):
        raise ResearchError("existing immutable publication does not match current source and rights evidence")
    pointer = {"schema_version": "1.0", "dataset_id": dataset_id, "topic_id": topic_id,
               "status": "approved", "publication_id": publication_id,
               "bundle_relative_path": f"publications/{publication_id}/bundle_manifest.json",
               "bundle_manifest_sha256": _hash(bundle_manifest_path.read_bytes()),
               "manifest_sha256": producer_manifest_sha256, "store_id": manifest["store_id"],
               "generation": manifest["generation"], "watermark": manifest["input_watermark"],
               "rights_register_sha256": delivery["rights_register_sha256"],
               "valid_until": delivery["valid_until"], "checked_at": checked_at}
    _atomic_bytes(pointer_path, _json_bytes(pointer))
    return pointer

