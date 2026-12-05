"""Independent stdlib CDC consumer: persist an idempotent cursor outside the source store."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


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
    state["seen_event_ids"] = sorted(seen)[-10_000:]
    state["refresh_required"] = sorted(refresh_required)[-10_000:]
    state["invalidations"] = invalidations[-10_000:]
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--cursor-file", required=True)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--file-bundle", help="latest ResearchBundle manifest for File-mode full reconciliation")
    args = parser.parse_args()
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
