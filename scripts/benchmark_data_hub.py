"""Synthetic end-to-end Data Hub benchmark; writes only beneath --work-dir."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "examples"))
from content_intelligence.exports import publish_change_segment, publish_dataset_exports  # noqa: E402
from content_intelligence.storage import SQLiteStorage  # noqa: E402
from consume_changes import consume_hub  # noqa: E402


def tree_bytes(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=100_000)
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not 1 <= args.count <= 1_000_000:
        parser.error("--count must be between 1 and 1,000,000")
    work = args.work_dir.resolve() if args.work_dir else Path(tempfile.mkdtemp(prefix="ci-data-hub-bench-"))
    work.mkdir(parents=True, exist_ok=True)
    root = work / "producer-data"
    config = {"_config_dir": str(work), "storage": {"mode": "sqlite", "root": str(root), "sqlite": "index.sqlite"},
              "exports": {"formats": ["jsonl", "sqlite"]}, "datasets": [{"id": "benchmark", "sources": []}]}
    tracemalloc.start()
    started = time.perf_counter()
    cpu_started = time.process_time()
    store = SQLiteStorage(root / "index.sqlite")
    for index in range(args.count):
        url = f"https://benchmark.invalid/items/{index}"
        store.put("benchmark", {"schema_version": "1.0", "id": "pending", "revision": 1,
            "type": "article", "title": f"Synthetic item {index}",
            "source": {"provider": "benchmark", "source_id": "synthetic", "platform": "benchmark.invalid",
                       "external_id": str(index), "url": url, "published_at": None},
            "fetched_at": "2026-12-05T00:00:00Z", "rights": {"status": "unknown"},
            "assets": [], "metadata": {"sample": "synthetic benchmark row"}, "status": "metadata_only"})
    store.close()
    publish_dataset_exports(config, "benchmark", ["jsonl", "sqlite"])
    cursor = 0
    segments = 0
    while True:
        page = publish_change_segment(config, cursor, 1000)
        segments += page["segment_id"] is not None
        cursor = page["next_cursor"]
        if not page.get("has_more"):
            break
    exports = root / "exports"
    copied = work / "consumer-copy" / "exports"
    shutil.copytree(exports, copied)
    consumer_db = work / "consumer-state.sqlite"
    consumer_cursor = 0
    while consumer_cursor < cursor:
        state = consume_hub(copied, consumer_db, "benchmark-consumer", "benchmark")
        if state.get("resync_required") or state.get("cursor", 0) <= consumer_cursor:
            raise RuntimeError("benchmark consumer stopped before reaching the published watermark")
        consumer_cursor = state["cursor"]
    elapsed = time.perf_counter() - started
    cpu_seconds = time.process_time() - cpu_started
    _, peak_python_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    result = {"synthetic": True, "items": args.count, "events_cursor": cursor,
              "segments": segments, "consumer_cursor": consumer_cursor,
              "wall_seconds": round(elapsed, 3), "cpu_seconds": round(cpu_seconds, 3),
              "peak_traced_python_bytes": peak_python_bytes,
              "producer_bytes": tree_bytes(root), "copied_hub_bytes": tree_bytes(copied),
              "consumer_db_bytes": consumer_db.stat().st_size,
              "work_dir": str(work),
              "limitations": ["synthetic local SQLite workload", "tracemalloc excludes native SQLite allocations", "not cross-machine or product integration acceptance"]}
    output = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output, encoding="utf-8")
    else:
        print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
