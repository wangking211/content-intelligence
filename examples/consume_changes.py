"""Independent stdlib CDC consumer: persist an idempotent cursor outside the source store."""
from __future__ import annotations

import argparse
import json
import os
import hashlib
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable


def load_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"cursor": 0, "seen_event_ids": [], "refresh_required": [], "invalidations": []}
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError("CDC cursor state is corrupt; refusing to reset it") from exc
    if (not isinstance(state, dict) or not isinstance(state.get("cursor", 0), int)
            or isinstance(state.get("cursor", 0), bool) or state.get("cursor", 0) < 0
            or not isinstance(state.get("seen_event_ids", []), list)
            or not isinstance(state.get("invalidations", []), list)):
        raise ValueError("CDC cursor state has an unsupported shape")
    state.setdefault("refresh_required", [])
    return state


def persist_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".cdc-cursor-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def consume_page(state: dict, page: dict) -> tuple[dict, list[dict]]:
    if page.get("resync_required"):
        high_water = page.get("high_water_mark")
        if isinstance(high_water, bool) or not isinstance(high_water, int) or high_water < state.get("cursor", 0):
            raise ValueError("resync high_water_mark is invalid")
        state["cursor"] = high_water
        state["seen_event_ids"] = []
        state["resync_required"] = True
        state["refresh_required"] = []
        state["invalidations"] = [{"scope": "all", "reason": "cursor_expired; rebuild from a current full snapshot"}]
        return state, []
    events = page.get("events", [])
    if not isinstance(events, list):
        raise ValueError("CDC events must be a list")
    cursor = state.get("cursor", 0)
    seen_before = set(state.get("seen_event_ids", []))
    sequences = []
    for event in events:
        if not isinstance(event, dict) or not isinstance(event.get("event_id"), str):
            raise ValueError("CDC event is missing event_id")
        sequence = event.get("sequence")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise ValueError("CDC event sequence is invalid")
        if sequence <= cursor and event["event_id"] not in seen_before:
            raise ValueError("CDC page contains an unseen event behind the saved cursor")
        if sequence > cursor:
            sequences.append(sequence)
    if sequences != sorted(set(sequences)):
        raise ValueError("CDC event sequences must be strictly increasing")
    next_cursor = page.get("next_cursor", cursor)
    high_water = page.get("high_water_mark", next_cursor)
    if (isinstance(next_cursor, bool) or not isinstance(next_cursor, int) or next_cursor < cursor
            or isinstance(high_water, bool) or not isinstance(high_water, int) or high_water < next_cursor
            or (sequences and next_cursor > sequences[-1])
            or (not sequences and next_cursor != cursor)):
        raise ValueError("CDC page cursor is invalid")
    seen = set(state.get("seen_event_ids", []))
    applied = []
    refresh_required = set(state.get("refresh_required", []))
    invalidations = list(state.get("invalidations", []))
    for event in events:
        event_id = event["event_id"]
        if event_id in seen:
            continue
        applied.append(event)
        seen.add(event_id)
        event_type = event.get("event_type")
        entity_id = event.get("entity_id") or event.get("id")
        if event_type in {"content.created", "content.revised", "dataset.membership_added"} and entity_id:
            refresh_required.add(entity_id)
        if event_type in {"content.revised", "content.withdrawn", "dataset.membership_removed",
                          "asset.rights_downgraded", "asset.quarantined"}:
            invalidations.append({"event_id": event_id, "event_type": event_type, "entity_id": entity_id,
                                  "dataset_id": event.get("dataset_id") or event.get("payload", {}).get("dataset_id"),
                                  "revision": event.get("revision"),
                                  "action": "mark_dependent_drafts_stale_and_revalidate"})
    state["cursor"] = next_cursor
    state["seen_event_ids"] = sorted(seen)
    state["refresh_required"] = sorted(refresh_required)
    state["invalidations"] = invalidations
    state["resync_required"] = False
    return state, applied


def reconcile_file_snapshot(state: dict, bundle_manifest_path: str | Path) -> tuple[dict, bool]:
    """File storage has no CDC cursor; a changed full snapshot invalidates all drafts."""
    manifest_path = Path(bundle_manifest_path).expanduser().resolve()
    if manifest_path.stat().st_size > 1_000_000:
        raise ValueError("bundle manifest exceeds size limit")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != "1.0" or not isinstance(manifest.get("store_id"), str):
        raise ValueError("unsupported bundle manifest")
    fingerprint = manifest.get("snapshot_fingerprint")
    if not isinstance(fingerprint, str) or len(fingerprint) != 64:
        raise ValueError("File bundle has no valid snapshot fingerprint")
    previous = state.get("file_snapshot_fingerprint")
    previous_store = state.get("file_store_id")
    if previous != fingerprint or previous_store != manifest["store_id"]:
        state["file_store_id"] = manifest["store_id"]
        state["file_snapshot_fingerprint"] = fingerprint
        state["resync_required"] = True
        state["refresh_required"] = []
        state["invalidations"] = [{"scope": "all", "reason": "file_snapshot_changed",
                                    "store_id": manifest["store_id"],
                                    "snapshot_fingerprint": fingerprint,
                                    "action": "reconcile_all_draft_evidence_before_approval"}]
        return state, True
    return state, False


def read_page(config: str, cursor: int, limit: int) -> dict:
    command = [sys.executable, "-m", "content_intelligence.cli", "changes", "--config", config,
               "--after", str(cursor), "--limit", str(limit), "--page"]
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    return json.loads(result.stdout)


def _verified_file(root: Path, relative: str, digest: str, size: int | None = None) -> Path:
    rel = Path(relative)
    path = (root / rel).resolve()
    if rel.is_absolute() or ".." in rel.parts or not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("Data Hub reference is missing or escapes the copied directory")
    if size is not None and path.stat().st_size != size:
        raise ValueError("Data Hub reference has an unexpected size")
    check = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            check.update(block)
    if check.hexdigest() != digest:
        raise ValueError("Data Hub reference failed SHA-256 validation")
    return path


def _hub_snapshot(exports: Path, entry: dict, store_id: str) -> tuple[dict, list[dict]]:
    reference = next((item for item in entry.get("manifests", []) if item.get("format") == "jsonl"), None)
    if reference is None:
        raise ValueError("dataset catalog has no JSONL snapshot manifest")
    manifest_path = _verified_file(exports, reference["manifest_relative_path"],
                                   reference["manifest_sha256"], reference["manifest_size_bytes"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (manifest.get("schema_version") != "1.0" or manifest.get("store_id") != store_id
            or manifest.get("dataset_id") != entry["dataset_id"]
            or manifest.get("format") != "jsonl"):
        raise ValueError("snapshot manifest does not match catalog")
    artifact = _verified_file(manifest_path.parent, manifest["artifact"], manifest["sha256"], manifest["size_bytes"])
    rows = []
    with artifact.open("r", encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                rows.append(json.loads(line))
    if len(rows) != manifest.get("count"):
        raise ValueError("snapshot item count does not match manifest")
    return manifest, rows


def consume_hub(exports_path: Path, database: Path, consumer_id: str, dataset_scope: str,
                *, resync: bool = False, allow_rebind: bool = False,
                fault_hook: Callable[[str], None] | None = None) -> dict:
    """Apply copied Data Hub artifacts transactionally in a consumer-owned SQLite DB."""
    exports = exports_path.expanduser().resolve()
    catalog_path = exports / "catalog.json"
    if catalog_path.stat().st_size > 2_000_000:
        raise ValueError("Data Hub catalog exceeds size limit")
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    if (catalog.get("schema_version") != "1.0" or not isinstance(catalog.get("store_id"), str)
            or len(catalog["store_id"]) != 32 or any(char not in "0123456789abcdef" for char in catalog["store_id"])):
        raise ValueError("unsupported Data Hub catalog")
    dataset = next((item for item in catalog.get("datasets", []) if item.get("dataset_id") == dataset_scope), None)
    if not dataset:
        raise ValueError("requested dataset is absent from the Data Hub")
    database.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(database)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript("""
          CREATE TABLE IF NOT EXISTS consumer_state(key TEXT PRIMARY KEY,value TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS content_items(dataset_id TEXT NOT NULL,content_id TEXT NOT NULL,revision INTEGER NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(dataset_id,content_id));
          CREATE TABLE IF NOT EXISTS applied_events(event_id TEXT PRIMARY KEY,sequence INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS pending_invalidations(event_id TEXT PRIMARY KEY,sequence INTEGER NOT NULL,reason TEXT NOT NULL,entity_id TEXT,dataset_id TEXT);
          CREATE TABLE IF NOT EXISTS invalidation_acknowledgements(event_id TEXT PRIMARY KEY,acknowledged_at TEXT NOT NULL);
        """)
        state = dict(db.execute("SELECT key,value FROM consumer_state"))
        existing_id = state.get("consumer_id")
        existing_store = state.get("store_id")
        existing_scope = state.get("dataset_scope")
        binding_mismatch = bool(existing_id and (existing_id != consumer_id or existing_scope != dataset_scope
                                                  or state.get("schema_version") != "1.0"))
        if binding_mismatch and not (allow_rebind and resync):
            raise ValueError("consumer database binding differs; explicit reset plus full resync is required")
        cursor = int(state.get("applied_cursor", "0"))
        needs_resync = state.get("resync_required") == "1"
        file_snapshot_mode = dataset.get("mode") == "file"
        if existing_store and existing_store != catalog["store_id"]:
            needs_resync = True
        if binding_mismatch:
            needs_resync = True
        current_rights_fingerprint = catalog.get("rights_register_sha256") or ""
        if "rights_register_sha256" in state and state["rights_register_sha256"] != current_rights_fingerprint:
            needs_resync = True
        if file_snapshot_mode and state.get("snapshot_generation") != catalog.get("generation"):
            needs_resync = True
        changes_info = catalog.get("changes") or {}
        if file_snapshot_mode:
            changes_catalog = {"high_water_mark": 0, "minimum_sequence": 1, "segments": [], "store_id": catalog["store_id"]}
        else:
            changes_catalog_path = _verified_file(exports, changes_info.get("catalog_relative_path", "changes/catalog.json"),
                                                  changes_info.get("catalog_sha256", ""),
                                                  changes_info.get("catalog_size_bytes"))
            changes_catalog = json.loads(changes_catalog_path.read_text(encoding="utf-8"))
            if changes_catalog.get("store_id") != catalog["store_id"]:
                needs_resync = True
        if resync:
            # Persist stale status before validating large snapshot sets. A validation
            # error or process death must never leave the old projection looking current.
            db.execute("BEGIN IMMEDIATE")
            marker = {"consumer_id": consumer_id, "store_id": catalog["store_id"],
                      "dataset_scope": dataset_scope, "schema_version": "1.0",
                      "applied_cursor": str(cursor), "resync_required": "1"}
            db.executemany("INSERT INTO consumer_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", marker.items())
            db.commit()
            watermark = changes_catalog.get("high_water_mark")
            rows_by_dataset = []
            entries = catalog.get("datasets", [])
            scopes = [entry.get("dataset_id") for entry in entries]
            if len(scopes) != len(set(scopes)) or dataset_scope not in scopes:
                raise ValueError("full snapshot set has duplicate or missing dataset scopes")
            for entry in entries:
                if entry.get("schema_version") != "1.0":
                    raise ValueError("full snapshot catalog contains an unsupported dataset schema")
                if "jsonl" not in entry.get("formats", []):
                    raise ValueError("full reconciliation needs a JSONL snapshot for every published dataset")
                manifest, rows = _hub_snapshot(exports, entry, catalog["store_id"])
                if file_snapshot_mode:
                    if manifest.get("snapshot_fingerprint") != entry.get("snapshot_fingerprint"):
                        raise ValueError("File snapshot fingerprint does not match its catalog")
                elif manifest.get("high_water_mark") != watermark:
                    raise ValueError("published snapshots do not share the current CDC watermark; full resync remains required")
                rows_by_dataset.append((entry["dataset_id"], rows))
            if fault_hook:
                fault_hook("after_snapshot_read")
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM content_items")
            db.execute("DELETE FROM pending_invalidations")
            for scope, rows in rows_by_dataset:
                if scope != dataset_scope:
                    continue
                for row in rows:
                    db.execute("INSERT INTO content_items VALUES(?,?,?,?)",
                               (scope, row["id"], row["revision"], json.dumps(row, ensure_ascii=False, sort_keys=True)))
            values = {"consumer_id": consumer_id, "store_id": catalog["store_id"],
                      "dataset_scope": dataset_scope, "schema_version": "1.0",
                      "applied_cursor": str(watermark), "resync_required": "0",
                      "rights_register_sha256": current_rights_fingerprint,
                      "snapshot_generation": str(catalog.get("generation", "")),
                      "last_segment_id": next((item.get("segment_id") for item in changes_catalog.get("segments", [])
                                                if item.get("to_sequence_inclusive") == watermark), "")}
            if fault_hook:
                fault_hook("after_projection_mutations")
                fault_hook("before_cursor_update")
            db.executemany("INSERT INTO consumer_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", values.items())
            if fault_hook:
                fault_hook("before_commit")
            db.commit()
            if fault_hook:
                fault_hook("after_commit")
            return {"consumer_id": consumer_id, "cursor": watermark, "resynced": True,
                    "items": sum(len(rows) for _, rows in rows_by_dataset), "snapshot_only": file_snapshot_mode}
        if needs_resync:
            db.execute("INSERT INTO consumer_state VALUES('consumer_id',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (consumer_id,))
            db.execute("INSERT INTO consumer_state VALUES('store_id',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (catalog["store_id"],))
            db.execute("INSERT INTO consumer_state VALUES('dataset_scope',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (dataset_scope,))
            db.execute("INSERT INTO consumer_state VALUES('schema_version','1.0') ON CONFLICT(key) DO UPDATE SET value='1.0'")
            db.execute("INSERT INTO consumer_state VALUES('rights_register_sha256',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (current_rights_fingerprint,))
            db.execute("INSERT INTO consumer_state VALUES('resync_required','1') ON CONFLICT(key) DO UPDATE SET value='1'")
            db.commit()
            return {"consumer_id": consumer_id, "cursor": cursor, "resync_required": True, "applied": 0}
        if file_snapshot_mode:
            return {"consumer_id": consumer_id, "cursor": cursor, "resync_required": False,
                    "snapshot_only": True, "applied": 0}
        segment = next((item for item in changes_catalog.get("segments", [])
                        if item.get("from_sequence_exclusive") == cursor), None)
        if not segment:
            if cursor < changes_catalog.get("high_water_mark", 0):
                db.execute("INSERT INTO consumer_state VALUES('resync_required','1') ON CONFLICT(key) DO UPDATE SET value='1'")
                db.commit()
                return {"consumer_id": consumer_id, "cursor": cursor, "resync_required": True, "applied": 0}
            return {"consumer_id": consumer_id, "cursor": cursor, "resync_required": False, "applied": 0}
        manifest_path = _verified_file(exports / "changes", segment["manifest_relative_path"],
                                       segment["manifest_sha256"], segment.get("manifest_size_bytes"))
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (manifest.get("store_id") != catalog["store_id"]
                or manifest.get("from_sequence_exclusive") != cursor
                or manifest.get("segment_id") != segment.get("segment_id")):
            raise ValueError("CDC segment manifest binding is invalid")
        if manifest.get("previous_segment_id") != state.get("last_segment_id"):
            raise ValueError("CDC segment chain does not continue the consumer's committed cursor")
        artifact = _verified_file(manifest_path.parent, manifest["artifact"], manifest["sha256"], manifest["size_bytes"])
        events = []
        with artifact.open("r", encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    events.append(json.loads(line))
        if fault_hook:
            fault_hook("after_segment_read")
        if len(events) != manifest.get("event_count"):
            raise ValueError("CDC event count does not match manifest")
        sequence_values = [event.get("sequence") for event in events]
        if (not all(isinstance(value, int) and not isinstance(value, bool) for value in sequence_values)
                or sequence_values != sorted(set(sequence_values))
                or any(value <= cursor or value > manifest["to_sequence_inclusive"] for value in sequence_values)):
            raise ValueError("CDC event sequence range is invalid")
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM applied_events WHERE sequence<=?", (cursor,))
        for event in events:
            inserted = db.execute("INSERT OR IGNORE INTO applied_events VALUES(?,?)",
                                  (event["event_id"], event["sequence"])).rowcount
            if not inserted:
                continue
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            entity_id = event.get("entity_id")
            explicit_scope = event.get("dataset_id") or payload.get("dataset_id")
            target_scopes = set(event.get("dataset_ids", [])) | set(payload.get("dataset_ids", []))
            applies_to_scope = (explicit_scope == dataset_scope or dataset_scope in target_scopes)
            scope = dataset_scope if applies_to_scope else explicit_scope
            if applies_to_scope and event.get("event_type") in {"content.created", "content.revised"} and payload.get("id"):
                db.execute("INSERT INTO content_items VALUES(?,?,?,?) ON CONFLICT(dataset_id,content_id) DO UPDATE SET revision=excluded.revision,payload=excluded.payload",
                           (dataset_scope, payload["id"], payload.get("revision", event.get("revision") or 1), json.dumps(payload, ensure_ascii=False, sort_keys=True)))
            reason = event.get("event_type")
            if applies_to_scope and reason in {"content.revised", "content.withdrawn", "dataset.membership_removed", "asset.rights_downgraded", "asset.quarantined"}:
                db.execute("INSERT OR IGNORE INTO pending_invalidations VALUES(?,?,?,?,?)",
                           (event["event_id"], event["sequence"], reason, entity_id, scope))
                if entity_id:
                    db.execute("DELETE FROM content_items WHERE dataset_id=? AND content_id=?", (dataset_scope, entity_id))
        if fault_hook:
            fault_hook("after_projection_mutations")
        new_cursor = manifest["to_sequence_inclusive"]
        values = {"consumer_id": consumer_id, "store_id": catalog["store_id"], "dataset_scope": dataset_scope,
                  "schema_version": "1.0", "applied_cursor": str(new_cursor), "resync_required": "0",
                  "last_segment_id": manifest["segment_id"],
                  "rights_register_sha256": current_rights_fingerprint}
        if fault_hook:
            fault_hook("before_cursor_update")
        db.executemany("INSERT INTO consumer_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", values.items())
        if fault_hook:
            fault_hook("before_commit")
        db.commit()
        if fault_hook:
            fault_hook("after_commit")
            fault_hook("before_output")
        return {"consumer_id": consumer_id, "cursor": new_cursor, "applied": len(events),
                "pending_invalidations": db.execute("SELECT COUNT(*) FROM pending_invalidations").fetchone()[0],
                "resync_required": False}
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise
    finally:
        db.close()


def acknowledge_invalidation(database: Path, consumer_id: str, dataset_scope: str,
                            event_id: str) -> dict:
    """Acknowledge one processed invalidation without altering the CDC cursor."""
    db = sqlite3.connect(database)
    try:
        state = dict(db.execute("SELECT key,value FROM consumer_state"))
        if state.get("consumer_id") != consumer_id or state.get("dataset_scope") != dataset_scope:
            raise ValueError("consumer database binding does not match this acknowledgement")
        if state.get("resync_required") == "1":
            raise ValueError("cannot acknowledge invalidations while full resync is required")
        db.execute("""CREATE TABLE IF NOT EXISTS invalidation_acknowledgements(
            event_id TEXT PRIMARY KEY, acknowledged_at TEXT NOT NULL)""")
        db.execute("BEGIN IMMEDIATE")
        pending = db.execute("SELECT 1 FROM pending_invalidations WHERE event_id=? AND dataset_id=?",
                             (event_id, dataset_scope)).fetchone()
        previous = db.execute("SELECT 1 FROM invalidation_acknowledgements WHERE event_id=?", (event_id,)).fetchone()
        if not pending and not previous:
            raise ValueError("invalidation is not pending for this dataset scope")
        if pending:
            from datetime import datetime, timezone
            acknowledged_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            db.execute("INSERT OR IGNORE INTO invalidation_acknowledgements VALUES(?,?)", (event_id, acknowledged_at))
            db.execute("DELETE FROM pending_invalidations WHERE event_id=? AND dataset_id=?", (event_id, dataset_scope))
        db.commit()
        return {"event_id": event_id, "dataset_scope": dataset_scope,
                "acknowledged": True, "cursor": int(state.get("applied_cursor", "0"))}
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--cursor-file")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--file-bundle", help="latest ResearchBundle manifest for File-mode full reconciliation")
    parser.add_argument("--hub-dir", type=Path, help="copied exports/ directory; does not require Content Intelligence")
    parser.add_argument("--consumer-db", type=Path, help="consumer-owned local SQLite database")
    parser.add_argument("--consumer-id", help="stable identity for this independent consumer")
    parser.add_argument("--dataset", help="dataset scope for Data Hub consumption")
    parser.add_argument("--resync", action="store_true", help="apply and verify a complete same-watermark snapshot")
    parser.add_argument("--reset-binding", action="store_true", help="allow consumer id/scope rebind only with --resync")
    parser.add_argument("--ack-invalidation", help="acknowledge one already-processed pending invalidation")
    args = parser.parse_args()
    if args.reset_binding and not (args.hub_dir and args.resync):
        parser.error("--reset-binding requires --hub-dir and --resync")
    if args.ack_invalidation:
        if not args.consumer_db or not args.consumer_id or not args.dataset:
            parser.error("--ack-invalidation requires --consumer-db, --consumer-id, and --dataset")
        result = acknowledge_invalidation(args.consumer_db, args.consumer_id, args.dataset, args.ack_invalidation)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.hub_dir:
        if not args.consumer_db or not args.consumer_id or not args.dataset:
            parser.error("--hub-dir requires --consumer-db, --consumer-id, and --dataset")
        result = consume_hub(args.hub_dir, args.consumer_db, args.consumer_id, args.dataset,
                             resync=args.resync, allow_rebind=args.reset_binding)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if not args.cursor_file:
        parser.error("legacy CLI mode requires --cursor-file")
    cursor_file = Path(args.cursor_file).expanduser().resolve()
    state = load_state(cursor_file)
    if args.file_bundle:
        state, changed = reconcile_file_snapshot(state, args.file_bundle)
        persist_state(cursor_file, state)
        print(json.dumps({"mode": "file_snapshot", "changed": changed,
                          "resync_required": state.get("resync_required", False),
                          "invalidations": len(state.get("invalidations", []))}))
        return 0
    page = read_page(args.config, int(state.get("cursor", 0)), args.limit)
    state, applied = consume_page(state, page)
    persist_state(cursor_file, state)
    print(json.dumps({"applied": len(applied), "cursor": state["cursor"],
                      "high_water_mark": page.get("high_water_mark"),
                      "has_more": page.get("has_more", False),
                      "resync_required": page.get("resync_required", False),
                      "refresh_required": len(state.get("refresh_required", [])),
                      "invalidations": len(state.get("invalidations", []))}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
