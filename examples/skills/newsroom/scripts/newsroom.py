"""Portable standard-library reader and pre-publication draft validator.

This file is intentionally independent of Content Intelligence, AI SDKs and network access.
It validates structure and provenance; it cannot establish that a claim is true.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from urllib.parse import parse_qsl, urlsplit

MAX_MANIFEST_BYTES = 1_000_000
MAX_ARTIFACT_BYTES = 128_000_000
MAX_ARTIFACTS = 16
BODY_FIELDS = {"body", "content", "content_text", "transcript", "summary", "transcription"}
SECRET_FIELDS = {"password", "token", "access_token", "api_key", "secret", "authorization", "cookie"}
CLAIM_KINDS = {"fact", "inference", "uncertain"}
DRAFT_STATES = {"draft", "review_required", "approved", "stale", "rejected"}


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _load_json(path: Path, limit: int = MAX_ARTIFACT_BYTES):
    if path.stat().st_size > limit:
        raise ValueError(f"file exceeds size limit: {path.name}")
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_pairs)


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _has_symlink_component(path: Path) -> bool:
    return any(component.is_symlink() for component in (path, *path.parents))


def _hash_json(value) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _check_no_body(value, path="record"):
    if isinstance(value, dict):
        for key, child in value.items():
            if key.casefold() in BODY_FIELDS:
                raise ValueError(f"protected body/path field is not allowed: {path}.{key}")
            if key.casefold() in SECRET_FIELDS:
                raise ValueError(f"credential field is not allowed: {path}.{key}")
            if key.casefold() in {"path", "absolute_path", "file_path"} and isinstance(child, str):
                if Path(child).is_absolute() or PureWindowsPath(child).is_absolute() or PureWindowsPath(child).drive:
                    raise ValueError(f"absolute filesystem path is not allowed: {path}.{key}")
            _check_no_body(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _check_no_body(child, f"{path}[{index}]")


def read_package(manifest_path: str | Path) -> dict:
    original_manifest_path = Path(manifest_path).expanduser()
    if _has_symlink_component(original_manifest_path.absolute()):
        raise ValueError("bundle manifest must not be a symbolic link")
    manifest_path = original_manifest_path.resolve()
    root = manifest_path.parent
    manifest = _load_json(manifest_path, MAX_MANIFEST_BYTES)
    manifest_sha256 = _hash_file(manifest_path)
    required = {"schema_version", "store_id", "generation", "dataset_ids", "artifacts"}
    if not isinstance(manifest, dict) or required - set(manifest) or manifest["schema_version"] != "1.0":
        raise ValueError("unsupported or incomplete ResearchBundle manifest")
    if not isinstance(manifest["store_id"], str) or not manifest["store_id"]:
        raise ValueError("bundle store_id is invalid")
    if not isinstance(manifest["generation"], str) or not manifest["generation"]:
        raise ValueError("bundle generation is invalid")
    if not isinstance(manifest["dataset_ids"], list) or any(not isinstance(x, str) for x in manifest["dataset_ids"]):
        raise ValueError("bundle dataset_ids are invalid")
    if not manifest["dataset_ids"] or len(set(manifest["dataset_ids"])) != len(manifest["dataset_ids"]):
        raise ValueError("bundle dataset_ids must be non-empty and distinct")
    if manifest.get("dataset_id") is not None:
        if manifest["dataset_ids"] != [manifest["dataset_id"]]:
            raise ValueError("bundle dataset scope is not exact")
        scope = manifest.get("dataset_scope")
        if not isinstance(scope, dict) or scope.get("complete") is not True or scope.get("dataset_id") != manifest["dataset_id"]:
            raise ValueError("bundle does not attest a complete dataset snapshot")
    producer_record = manifest.get("producer_manifest")
    producer_manifest = None
    if producer_record is not None:
        if not isinstance(producer_record, dict):
            raise ValueError("producer manifest record is invalid")
        relative = Path(producer_record.get("relative_path", ""))
        if (relative.is_absolute() or relative.drive or ".." in relative.parts
                or "\\" in producer_record.get("relative_path", "") or ":" in producer_record.get("relative_path", "")):
            raise ValueError("unsafe producer manifest path")
        candidate = root / relative
        if any(parent.is_symlink() for parent in [candidate, *candidate.parents] if parent != root.parent):
            raise ValueError("producer manifest path contains a symbolic link")
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError("producer manifest is missing or outside bundle root")
        if (resolved.stat().st_size != producer_record.get("size_bytes")
                or _hash_file(resolved) != manifest.get("manifest_sha256")
                or manifest.get("manifest_sha256") != producer_record.get("sha256")):
            raise ValueError("producer manifest integrity mismatch")
        producer_manifest = _load_json(resolved, MAX_MANIFEST_BYTES)
        if (producer_manifest.get("generation") != manifest["generation"]
                or producer_manifest.get("store_id") != manifest["store_id"]
                or producer_manifest.get("dataset_ids") != manifest["dataset_ids"]):
            raise ValueError("producer manifest identity or scope mismatch")
    authorization = manifest.get("authorization")
    if authorization is None:
        authorization = {"status": "unknown", "reason_code": "LEGACY_BUNDLE_HAS_NO_AUTHORIZATION"}
    if (not isinstance(authorization, dict)
            or authorization.get("status") not in {"approved", "blocked", "unknown"}):
        raise ValueError("bundle authorization status is invalid")
    expires = authorization.get("valid_until")
    if expires:
        try:
            parsed_expiry = datetime.fromisoformat(expires.replace("Z", "+00:00"))
        except (TypeError, ValueError) as exc:
            raise ValueError("bundle authorization expiry is invalid") from exc
        if parsed_expiry.tzinfo is None or parsed_expiry <= datetime.now(timezone.utc):
            authorization = {**authorization, "status": "blocked", "reason_code": "AUTHORIZATION_EXPIRED"}
    declared = manifest["artifacts"]
    if not isinstance(declared, dict) or not 1 <= len(declared) <= MAX_ARTIFACTS:
        raise ValueError("bundle artifact list is invalid")
    if not {"events.json", "evidence.jsonl", "matches.jsonl"}.issubset(declared):
        raise ValueError("bundle must include events, evidence and matches artifacts")
    artifacts = {}
    for name, record in declared.items():
        if not isinstance(name, str) or not isinstance(record, dict):
            raise ValueError("artifact record is invalid")
        relative = Path(record.get("relative_path", ""))
        if (relative.is_absolute() or relative.drive or ".." in relative.parts
                or "\\" in record.get("relative_path", "") or ":" in record.get("relative_path", "")):
            raise ValueError(f"unsafe artifact path: {name}")
        candidate = root / relative
        if any(parent.is_symlink() for parent in [candidate, *candidate.parents] if parent != root.parent):
            raise ValueError(f"symbolic link is not allowed in artifact path: {name}")
        artifact = candidate.resolve()
        if not artifact.is_relative_to(root) or not artifact.is_file():
            raise ValueError(f"unsafe or missing artifact: {name}")
        size = record.get("size_bytes")
        if isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= MAX_ARTIFACT_BYTES:
            raise ValueError(f"artifact size is invalid: {name}")
        if artifact.stat().st_size != size or _hash_file(artifact) != record.get("sha256"):
            raise ValueError(f"artifact integrity mismatch: {name}")
        artifacts[name] = artifact
    evidence = {}
    evidence_path = artifacts.get("evidence.jsonl")
    if evidence_path:
        with evidence_path.open("r", encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                record = json.loads(line, object_pairs_hook=_pairs)
                _check_no_body(record, f"evidence.jsonl:{line_number}")
                required_evidence = {"evidence_id", "dataset_id", "content_id", "revision", "source_url",
                                     "observed_at", "published_at", "field", "asset_sha256", "rights_scope",
                                     "rights_status", "event_id", "generation"}
                if not isinstance(record, dict) or required_evidence - set(record):
                    raise ValueError(f"invalid evidence record at line {line_number}")
                if record["generation"] != manifest["generation"]:
                    raise ValueError("evidence generation does not match manifest")
                if record["rights_scope"] not in {"metadata", "permitted_text"}:
                    raise ValueError("unsupported evidence rights scope")
                if record["rights_status"] not in {"unknown", "permitted", "restricted"}:
                    raise ValueError("unsupported evidence rights status")
                url = record["source_url"]
                if url is not None:
                    parsed = urlsplit(url)
                    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                        raise ValueError("evidence URL is invalid or contains credentials")
                    if any(key.casefold() in {"token", "access_token", "api_key", "key", "password", "secret"}
                           for key, _ in parse_qsl(parsed.query, keep_blank_values=True)):
                        raise ValueError("evidence URL contains credential query parameters")
                if not isinstance(record["revision"], int) or isinstance(record["revision"], bool) or record["revision"] < 1:
                    raise ValueError("evidence revision is invalid")
                if record["evidence_id"] in evidence:
                    raise ValueError("duplicate evidence_id")
                evidence[record["evidence_id"]] = record
    events = []
    events_path = artifacts.get("events.json")
    if events_path:
        value = _load_json(events_path)
        if not isinstance(value, dict) or value.get("schema_version") != "1.0" or not isinstance(value.get("events"), list):
            raise ValueError("events artifact has an unsupported schema")
        events = value["events"]
        for event in events:
            _check_no_body(event, "event")
            if not isinstance(event, dict) or not isinstance(event.get("members"), list):
                raise ValueError("event record is invalid")
            member_keys = {(event.get("dataset_id"), member.get("content_id"), member.get("revision"))
                           for member in event["members"] if isinstance(member, dict)}
            for reference in event.get("evidence_refs", []):
                if not isinstance(reference, dict) or reference.get("evidence_id") not in evidence:
                    raise ValueError("event references missing evidence")
                canonical = evidence[reference["evidence_id"]]
                if (canonical.get("event_id") != event.get("event_id")
                        or (canonical.get("dataset_id"), canonical.get("content_id"), canonical.get("revision")) not in member_keys):
                    raise ValueError("event evidence does not resolve to a current event member")
    current_status = "unverified_current"
    if authorization.get("status") != "approved":
        current_status = "authorization_blocked"
    return {"manifest": manifest, "manifest_sha256": manifest_sha256,
            "artifacts": artifacts, "evidence": evidence,
            "events": events, "current_status": current_status,
            "authorization": authorization, "producer_manifest": producer_manifest}


def read_current_package(trusted_root: str | Path, dataset_id: str, topic_id: str) -> dict:
    if any(not isinstance(value, str) or not value or value in {".", ".."}
           or "/" in value or "\\" in value or ":" in value for value in (dataset_id, topic_id)):
        raise ValueError("dataset/topic path is invalid")
    root_input = Path(trusted_root).expanduser()
    if _has_symlink_component(root_input.absolute()):
        raise ValueError("trusted root must not be a symbolic link")
    root = root_input.resolve()
    scope = root / dataset_id / topic_id
    pointer_path = scope / "current.json"
    if (scope.is_symlink() or (root / dataset_id).is_symlink() or pointer_path.is_symlink()
            or not pointer_path.resolve().is_relative_to(root)):
        raise ValueError("current pointer path is unsafe")
    pointer = _load_json(pointer_path, MAX_MANIFEST_BYTES)
    if (pointer.get("status") != "approved" or pointer.get("dataset_id") != dataset_id
            or pointer.get("topic_id") != topic_id):
        raise ValueError("current publication is not approved for this dataset/topic")
    relative = Path(pointer.get("bundle_relative_path", ""))
    if (relative.is_absolute() or relative.drive or ".." in relative.parts
            or "\\" in pointer.get("bundle_relative_path", "") or ":" in pointer.get("bundle_relative_path", "")):
        raise ValueError("current publication path is unsafe")
    bundle_path = scope / relative
    if any(parent.is_symlink() for parent in [bundle_path, *bundle_path.parents] if parent != root.parent):
        raise ValueError("current publication contains a symbolic link")
    resolved_bundle = bundle_path.resolve()
    if not resolved_bundle.is_relative_to(root) or _hash_file(resolved_bundle) != pointer.get("bundle_manifest_sha256"):
        raise ValueError("current publication pointer integrity mismatch")
    package = read_package(resolved_bundle)
    manifest = package["manifest"]
    comparisons = (("manifest_sha256", "manifest_sha256"), ("store_id", "store_id"),
                   ("generation", "generation"), ("watermark", "watermark"),
                   ("rights_register_sha256", "rights_register_sha256"))
    for pointer_key, manifest_key in comparisons:
        if pointer.get(pointer_key) != manifest.get(manifest_key):
            raise ValueError(f"current publication pointer {pointer_key} mismatch")
    if manifest.get("dataset_id") != dataset_id or package["authorization"].get("status") != "approved":
        raise ValueError("current publication scope or authorization is invalid")
    package["current_status"] = "verified_current"
    package["current_pointer"] = pointer
    return package


def _evidence_key(reference: dict) -> tuple:
    return (reference.get("dataset_id"), reference.get("content_id"), reference.get("revision"),
            reference.get("field"), reference.get("source_url"), reference.get("rights_scope"),
            reference.get("rights_status"), reference.get("asset_sha256"),
            reference.get("published_at"), reference.get("observed_at"))


def _current_evidence(bundle: dict) -> dict[tuple, dict]:
    return {_evidence_key(value): value for value in bundle["evidence"].values()}


def validate_draft(bundle_path: str | Path, draft_path: str | Path, *,
                   current_bundle_path: str | Path | None = None,
                   consumer_state_path: str | Path | None = None) -> dict:
    bundle = read_package(bundle_path)
    draft = _load_json(Path(draft_path).expanduser().resolve())
    errors, stale_reasons = [], []
    if bundle["authorization"].get("status") != "approved":
        errors.append("bundle authorization is not approved for business use")
    if not isinstance(draft, dict) or draft.get("schema_version") != "1.0":
        raise ValueError("unsupported Draft schema")
    if draft.get("input_bundle_hash") != bundle["manifest_sha256"]:
        errors.append("input_bundle_hash does not match the supplied detached bundle")
    if draft.get("status") not in DRAFT_STATES:
        errors.append("unsupported draft status")
    claims = draft.get("claims")
    if not isinstance(claims, list):
        errors.append("claims must be a list")
        claims = []
    claim_ids = set()
    referenced = set()
    for claim in claims:
        if not isinstance(claim, dict):
            errors.append("claim must be an object")
            continue
        _check_no_body(claim, "claim")
        claim_id = claim.get("claim_id")
        refs = claim.get("evidence_ids")
        if not isinstance(claim_id, str) or not claim_id or claim_id in claim_ids:
            errors.append("claim_id is missing or duplicated")
            continue
        claim_ids.add(claim_id)
        if not isinstance(claim.get("text"), str) or not claim["text"].strip():
            errors.append(f"claim {claim_id} has no text")
        if claim.get("kind") not in CLAIM_KINDS:
            errors.append(f"claim {claim_id} has an unsupported kind")
        if (not isinstance(refs, list) or any(not isinstance(value, str) for value in refs)
                or (claim.get("kind") == "fact" and not refs)):
            errors.append(f"fact claim {claim_id} requires evidence_ids")
            refs = []
        for evidence_id in refs:
            referenced.add(evidence_id)
            evidence = bundle["evidence"].get(evidence_id)
            if not evidence:
                errors.append(f"claim {claim_id} references missing evidence {evidence_id}")
            elif evidence["rights_scope"] == "metadata" and claim.get("scope") == "article_content":
                errors.append(f"claim {claim_id} exceeds metadata-only evidence scope")
    if not bundle["evidence"] and claims:
        errors.append("bundle has no evidence records")

    citations = draft.get("citations", [])
    if not isinstance(citations, list):
        errors.append("citations must be a list")
        citations = []
    citation_ids = set()
    for citation in citations:
        if not isinstance(citation, dict):
            errors.append("citation must be an object")
            continue
        _check_no_body(citation, "citation")
        evidence_id = citation.get("evidence_id")
        if not isinstance(evidence_id, str):
            errors.append("citation evidence_id must be a string")
            continue
        citation_ids.add(evidence_id)
        evidence = bundle["evidence"].get(evidence_id)
        if not evidence:
            errors.append(f"citation references missing evidence {evidence_id}")
        elif citation.get("url") != evidence.get("source_url"):
            errors.append(f"citation URL does not match evidence {evidence_id}")
    if referenced - citation_ids:
        errors.append("one or more claim references are missing from citations")
    sections = draft.get("sections", [])
    if not isinstance(sections, list):
        errors.append("sections must be a list")
        sections = []
    for section in sections:
        if not isinstance(section, dict) or not isinstance(section.get("heading"), str) or not isinstance(section.get("text"), str):
            errors.append("section must have heading and text strings")
            continue
        _check_no_body(section, "section")
        section_claims = section.get("claim_ids", [])
        if not isinstance(section_claims, list) or any(not isinstance(claim_id, str) or claim_id not in claim_ids
                                                       for claim_id in section_claims):
            errors.append("section references a missing claim")

    current_bundle = None
    if current_bundle_path:
        current_bundle = read_package(current_bundle_path)
        if current_bundle["authorization"].get("status") != "approved":
            stale_reasons.append("current producer authorization is blocked or expired")
        if (bundle["manifest"].get("rights_register_sha256")
                != current_bundle["manifest"].get("rights_register_sha256")):
            stale_reasons.append("source rights register fingerprint changed")
        if current_bundle["manifest"].get("store_id") != bundle["manifest"].get("store_id"):
            stale_reasons.append("current producer store identity differs from detached bundle")
        else:
            old_watermark = bundle["manifest"].get("high_water_mark")
            current_watermark = current_bundle["manifest"].get("high_water_mark")
            if (isinstance(old_watermark, int) and not isinstance(old_watermark, bool)
                    and isinstance(current_watermark, int) and current_watermark < old_watermark):
                stale_reasons.append("current producer watermark predates detached bundle")
            live = _current_evidence(current_bundle)
            for evidence_id in referenced:
                evidence = bundle["evidence"].get(evidence_id)
                if evidence and _evidence_key(evidence) not in live:
                    stale_reasons.append(f"evidence is no longer current: {evidence_id}")
            # File stores do not have a CDC sequence; equality of the full current
            # evidence projection is the conservative re-reconciliation check.
            if bundle["manifest"].get("high_water_mark") is None:
                old_refs = {_evidence_key(value) for value in bundle["evidence"].values()}
                current_refs = set(live)
                if old_refs != current_refs:
                    stale_reasons.append("file snapshot changed; full evidence reconciliation required")
    else:
        stale_reasons.append("detached bundle has not been checked against the current producer export")

    if consumer_state_path:
        state = _load_json(Path(consumer_state_path).expanduser().resolve())
        if state.get("resync_required"):
            stale_reasons.append("CDC cursor requires full resync")
        ids = {(item.get("dataset_id"), item.get("content_id") or item.get("entity_id"))
               for item in bundle["evidence"].values()}
        for invalidation in state.get("invalidations", []):
            if invalidation.get("scope") == "all":
                stale_reasons.append("CDC reported a store-wide invalidation")
                break
            target = (invalidation.get("dataset_id"), invalidation.get("entity_id"))
            if target in ids or (None, target[1]) in ids:
                stale_reasons.append(f"CDC invalidated cited content {target[1]}")

    reviewed_payload = {key: value for key, value in draft.items() if key != "review"}
    reviewed_hash = _hash_json(reviewed_payload)
    review = draft.get("review") if isinstance(draft.get("review"), dict) else {}
    review_valid = bool(current_bundle and not errors and not stale_reasons and review.get("actor")
                        and review.get("reviewed_at") and review.get("draft_hash") == reviewed_hash
                        and review.get("evidence_watermark") == current_bundle["manifest"].get("input_watermark"))
    if draft.get("status") == "approved" and not review_valid:
        stale_reasons.append("approval is missing or no longer bound to this draft and evidence watermark")

    if errors:
        decision = "blocked"
    elif stale_reasons:
        decision = "stale"
    elif review_valid and draft.get("status") == "approved":
        decision = "approved"
    else:
        decision = "review_required"
    return {"schema_version": "1.0", "decision": decision, "can_publish": False,
            "structure_valid": not errors, "current_status": "verified_current" if current_bundle and not stale_reasons else "unverified_current",
            "review_valid": review_valid, "bundle_generation": bundle["manifest"]["generation"],
            "current_generation": current_bundle["manifest"]["generation"] if current_bundle else None,
            "draft_hash": reviewed_hash, "evidence_watermark": current_bundle["manifest"].get("input_watermark") if current_bundle else None,
            "errors": errors, "stale_reasons": stale_reasons,
            "limitations": ["Validation checks structure, references, rights scope and freshness; it does not prove factual accuracy.",
                            "This tool has no publish or external-write operation."]}


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".validation-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate newsroom claims and freshness without network or AI dependencies")
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--draft", required=True)
    parser.add_argument("--current-bundle")
    parser.add_argument("--consumer-state")
    parser.add_argument("--output", required=True)
    parser.add_argument("--require-approved", action="store_true")
    args = parser.parse_args()
    result = validate_draft(args.bundle, args.draft, current_bundle_path=args.current_bundle,
                            consumer_state_path=args.consumer_state)
    _atomic_json(Path(args.output).expanduser().resolve(), result)
    print(json.dumps(result, ensure_ascii=False))
    return 1 if args.require_approved and result["decision"] != "approved" else 0


if __name__ == "__main__":
    raise SystemExit(main())
