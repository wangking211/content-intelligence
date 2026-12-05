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
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"cursor": 0, "seen_event_ids": []}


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
        state["cursor"] = page["high_water_mark"]
        state["seen_event_ids"] = []
        return state, []
    seen = set(state.get("seen_event_ids", []))
    applied = []
    for event in page.get("events", []):
        event_id = event["event_id"]
        if event_id in seen:
            continue
        applied.append(event)
        seen.add(event_id)
    state["cursor"] = page.get("next_cursor", state.get("cursor", 0))
    state["seen_event_ids"] = sorted(seen)[-10_000:]
    return state, applied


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
    args = parser.parse_args()
    cursor_file = Path(args.cursor_file).expanduser().resolve()
    state = load_state(cursor_file)
    page = read_page(args.config, int(state.get("cursor", 0)), args.limit)
    state, applied = consume_page(state, page)
    persist_state(cursor_file, state)
    print(json.dumps({"applied": len(applied), "cursor": state["cursor"],
                      "high_water_mark": page.get("high_water_mark"),
                      "has_more": page.get("has_more", False),
                      "resync_required": page.get("resync_required", False)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
