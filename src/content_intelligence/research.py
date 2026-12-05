"""Rebuildable, rights-aware topic matches and event candidates."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from content_intelligence.content_item import canonicalize_url
from content_intelligence.config import resolve_data_root
from content_intelligence.storage import open_storage

_RULE_KEYS = {"id", "version", "dataset_ids", "include_terms", "exclude_terms", "source_types",
              "language", "time_window_days", "enabled"}
_LANGUAGES = {"en", "zh"}
_ACTIONS = {"confirm", "reject", "lock", "split", "merge"}


class ResearchError(ValueError):
    pass


def validate_rule(rule: Any) -> dict[str, Any]:
    if not isinstance(rule, dict) or set(rule) - _RULE_KEYS:
        raise ResearchError("topic rule must be an object with only supported fields")
    topic_id = rule.get("id")
    if not isinstance(topic_id, str) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]{0,62})", topic_id):
        raise ResearchError("topic rule id must be a safe lowercase slug")
    version = rule.get("version", "1")
    if not isinstance(version, (str, int)) or str(version) == "":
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
        value = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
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
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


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
    return {"topic_id": rule["id"], "rule_version": rule["version"], "dataset_id": dataset_id,
            "content_id": row["id"], "revision": row["revision"], "matched_fields": matched_fields,
            "reason": ("Matched include terms: " + ", ".join(sorted({term for _, term in include_hits}))) if include_hits else "No include terms configured; matched topic scope",
            "observed_at": row.get("fetched_at"), "language": language,
            "title": str(row.get("title") or ""), "content_type": row.get("type"),
            "published_at": source.get("published_at"), "source_id": source.get("source_id"),
            "source_url": source_url, "rights_scope": "permitted_text" if "summary" in matched_fields or "content_text" in matched_fields else "metadata"}


def _event_id(topic_id: str, dataset_id: str, title_key: str, first_member: str) -> str:
    seed = "\0".join((topic_id, dataset_id, title_key, first_member))
    return "evt-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _events(matches: list[dict[str, Any]], rule: dict[str, Any]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    singles = []
    for match in matches:
        title_key = _normalize_title(match["title"])
        observed = _date(match.get("published_at")) or _date(match.get("observed_at"))
        if not title_key or observed is None:
            singles.append((match, title_key or match["content_id"], observed))
        else:
            groups.setdefault((match["dataset_id"], title_key), []).append(match)
    result = []
    for (dataset_id, title_key), items in groups.items():
        items.sort(key=lambda row: (_date(row.get("published_at")) or _date(row.get("observed_at")), row["content_id"]))
        clusters: list[list[dict[str, Any]]] = []
        for item in items:
            stamp = _date(item.get("published_at")) or _date(item.get("observed_at"))
            if not clusters or (stamp - (_date(clusters[-1][0].get("published_at")) or _date(clusters[-1][0].get("observed_at")))).total_seconds() > rule["time_window_days"] * 86400:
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
            evidence.append({"content_id": item["content_id"], "revision": item["revision"],
                             "source_url": item["source_url"], "field": field,
                             "rights_scope": item["rights_scope"], "observed_at": item.get("observed_at")})
    identity_item = min(items, key=lambda item: (_date(item.get("observed_at")) or _date(item.get("published_at"))
                                                  or datetime.max.replace(tzinfo=timezone.utc), item["content_id"]))
    first_member = f"{identity_item['content_id']}@{identity_item['revision']}"
    return {"event_id": _event_id(rule["id"], dataset_id, title_key, first_member),
            "topic_id": rule["id"], "dataset_id": dataset_id, "status": "candidate",
            "title": items[0]["title"], "first_seen": min((i.get("observed_at") for i in items if i.get("observed_at")), default=None),
            "last_seen": max((i.get("observed_at") for i in items if i.get("observed_at")), default=None),
            "event_time": None, "members": members, "evidence_refs": evidence,
            "independent_source_count": None,
            "merge_reason": "Exact normalized title within the configured time window; candidate only",
            "algorithm_version": "1", "manual_decision_version": 0}


def _decisions_path(topic_dir: Path) -> Path:
    return topic_dir / "decisions.json"


def _read_decisions(topic_dir: Path) -> dict[str, Any]:
    try:
        value = json.loads(_decisions_path(topic_dir).read_text(encoding="utf-8"))
        if value.get("schema_version") == "1.0" and isinstance(value.get("decisions"), list):
            return value
    except (OSError, ValueError, AttributeError):
        pass
    return {"schema_version": "1.0", "version": 0, "decisions": []}


def record_decision(config: dict[str, Any], topic_id: str, action: str, event_id: str, *,
                    expected_version: int | None = None, other_event_ids: list[str] | None = None,
                    member: dict[str, Any] | None = None, note: str | None = None,
                    actor: str = "local-operator") -> dict[str, Any]:
    if (not isinstance(topic_id, str) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]{0,62})", topic_id)
            or action not in _ACTIONS or not event_id.startswith("evt-")):
        raise ResearchError("invalid decision action or event id")
    topic_dir = resolve_data_root(config) / "research" / topic_id
    _, _, visible_events = read_research(config, topic_id)
    visible_by_id = {event["event_id"]: event for event in visible_events}
    if event_id not in visible_by_id:
        raise ResearchError("event candidate is not in the current research generation")
    state = _read_decisions(topic_dir)
    if expected_version is not None and expected_version != state["version"]:
        raise ResearchError("DECISION_VERSION_CONFLICT")
    if action == "split" and (not isinstance(member, dict) or not isinstance(member.get("content_id"), str) or not isinstance(member.get("revision"), int)):
        raise ResearchError("split requires one content_id and revision")
    if action == "merge" and (not other_event_ids or event_id not in other_event_ids):
        raise ResearchError("merge requires at least two event ids including event_id")
    if action == "merge" and (len(set(other_event_ids or [])) < 2 or set(other_event_ids or []) - set(visible_by_id)):
        raise ResearchError("merge event ids must be distinct candidates in the current generation")
    if action == "merge" and len({visible_by_id[value]["dataset_id"] for value in set(other_event_ids or [])}) != 1:
        raise ResearchError("events from different datasets cannot be merged")
    if note is not None and (not isinstance(note, str) or len(note) > 500):
        raise ResearchError("decision note is limited to 500 characters")
    entry = {"decision_id": uuid.uuid4().hex, "action": action, "event_id": event_id,
             "other_event_ids": sorted(set(other_event_ids or [])), "member": member,
             "note": note, "actor": actor[:80],
             "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
    if action == "lock":
        entry["locked_members"] = visible_by_id[event_id]["members"]
    state["version"] += 1
    entry["version"] = state["version"]
    state["decisions"].append(entry)
    _atomic_bytes(_decisions_path(topic_dir), _json_bytes(state))
    return state


def _apply_decisions(events: list[dict[str, Any]], decisions: dict[str, Any], current_matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {event["event_id"]: event for event in events}
    current_refs = {(match["content_id"], match["revision"], match["dataset_id"]): match for match in current_matches}
    for decision in decisions.get("decisions", []):
        action = decision.get("action")
        event_id = decision.get("event_id")
        if action == "split" and event_id in by_id:
            event = by_id[event_id]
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
                    split_event["evidence_refs"] = evidence
                    split_event["manual_decision_version"] = decision["version"]
                    by_id[split_event["event_id"]] = split_event
    for decision in decisions.get("decisions", []):
        if decision.get("action") != "merge":
            continue
        ids = decision.get("other_event_ids", [])
        target = by_id.get(decision.get("event_id"))
        sources = [by_id[event_id] for event_id in ids if event_id in by_id and event_id != decision.get("event_id")]
        if target is None or len(sources) < 1:
            continue
        for extra in sources:
            if extra["dataset_id"] != target["dataset_id"]:
                continue
            target["members"] = sorted({(m["content_id"], m["revision"]): m for m in target["members"] + extra["members"]}.values(), key=lambda m: (m["content_id"], m["revision"]))
            target["evidence_refs"].extend(extra["evidence_refs"])
            by_id.pop(extra["event_id"], None)
        target["event_id"] = decision["event_id"]
        target["merge_reason"] = (decision.get("note") or "Manually merged")[:500]
    latest: dict[str, dict[str, Any]] = {}
    for decision in decisions.get("decisions", []):
        if decision.get("action") in {"confirm", "reject", "lock"}:
            latest[decision["event_id"]] = decision
    for event_id, decision in latest.items():
        event = by_id.get(event_id)
        if not event:
            continue
        if decision["action"] == "confirm":
            event["status"] = "confirmed"
        elif decision["action"] == "reject":
            event["status"] = "rejected"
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
    store = open_storage(config["storage"]["mode"], root, root / config["storage"].get("sqlite", "index.sqlite"),
                         read_only=True, max_asset_bytes=config["storage"].get("max_asset_bytes", 25_000_000))
    try:
        rows = [(dataset, row) for dataset in selected for row in store.export(dataset, history=False)]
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
            if previous.get("build_fingerprint") == build_fingerprint:
                return previous
        except (OSError, ValueError):
            pass
    generation = uuid.uuid4().hex
    match_body = b"".join((json.dumps(match, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
                         for match in matches)
    events_body = _json_bytes({"schema_version": "1.0", "events": events})
    rules_body = _json_bytes(rule)
    artifacts = {}
    for name, body in (("matches.jsonl", match_body), ("events.json", events_body), ("rules.json", rules_body)):
        artifact_name = f"generation-{generation}.{name}"
        _atomic_bytes(topic_dir / artifact_name, body)
        artifacts[name] = {"relative_path": artifact_name, "sha256": _hash(body), "size_bytes": len(body)}
    manifest = {"schema_version": "1.0", "generation": generation,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "topic_id": rule["id"], "dataset_ids": sorted(selected), "input_watermark": input_watermark,
                "rules_version": rules_version, "decision_version": decision_state["version"],
                "build_fingerprint": build_fingerprint, "counts": {"items": len(rows), "matches": len(matches), "events": len(events)},
                "artifacts": artifacts,
                "limitations": ["Topic matches are rule-based research aids, not fact checks.",
                                "Event groups require exact normalized titles within a time window; independent source count remains unknown.",
                                "Only currently visible dataset members and rights-permitted text evidence are included."]}
    _atomic_bytes(manifest_path, _json_bytes(manifest))
    return manifest


def read_research(config: dict[str, Any], topic_id: str, dataset_id: str | None = None, *,
                  refresh: bool = True) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]{0,62})", topic_id):
        raise ResearchError("invalid topic id")
    topic_dir = resolve_data_root(config) / "research" / topic_id
    def load_artifacts():
        current_manifest = json.loads((topic_dir / "manifest.json").read_text(encoding="utf-8"))
        current_artifacts = {}
        for name, details in current_manifest.get("artifacts", {}).items():
            relative = Path(details.get("relative_path", ""))
            artifact = (topic_dir / relative).resolve()
            if relative.is_absolute() or not artifact.is_relative_to(topic_dir.resolve()) or not artifact.is_file():
                raise ResearchError("research artifact path is invalid")
            body = artifact.read_bytes()
            if _hash(body) != details.get("sha256") or len(body) != details.get("size_bytes"):
                raise ResearchError("research artifact integrity check failed")
            current_artifacts[name] = body
        return current_manifest, current_artifacts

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

