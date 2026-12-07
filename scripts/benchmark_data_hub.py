"""Synthetic end-to-end Data Hub benchmark; writes only beneath --work-dir."""
from __future__ import annotations

import argparse
import json
import os
import platform
import sqlite3
import statistics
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
from read_exports import read_hub, verify_hub  # noqa: E402


def tree_bytes(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def peak_rss_bytes() -> int | None:
    """Return process peak resident set size using OS APIs without a new dependency."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        handle = kernel32.GetCurrentProcess()
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return int(counters.PeakWorkingSetSize)
        return None
    try:
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(peak if platform.system() == "Darwin" else peak * 1024)
    except (ImportError, OSError, ValueError):
        return None


def percentile(samples: list[float], percentile_value: float) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    position = (len(ordered) - 1) * percentile_value / 100
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def measure(stages: dict, name: str, operation):
    wall_start = time.perf_counter()
    cpu_start = time.process_time()
    result = operation()
    stages[name] = {"wall_seconds": round(time.perf_counter() - wall_start, 6),
                    "cpu_seconds": round(time.process_time() - cpu_start, 6)}
    return result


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
    stages = {}
    write_samples = []
    store = SQLiteStorage(root / "index.sqlite")
    for index in range(args.count):
        url = f"https://benchmark.invalid/items/{index}"
        write_started = time.perf_counter()
        store.put("benchmark", {"schema_version": "1.0", "id": "pending", "revision": 1,
            "type": "article", "title": f"Synthetic item {index}",
            "source": {"provider": "benchmark", "source_id": "synthetic", "platform": "benchmark.invalid",
                       "external_id": str(index), "url": url, "published_at": None},
            "fetched_at": "2026-12-05T00:00:00Z", "rights": {"status": "unknown"},
            "assets": [], "metadata": {"sample": "synthetic benchmark row"}, "status": "metadata_only"})
        write_samples.append(time.perf_counter() - write_started)
    store.close()
    stages["store_writes"] = {"wall_seconds": round(sum(write_samples), 6),
                              "rows_per_second": round(args.count / max(sum(write_samples), 1e-9), 2),
                              "operation_latency_ms": {"p50": round(percentile(write_samples, 50) * 1000, 4),
                                                       "p95": round(percentile(write_samples, 95) * 1000, 4)}}
    measure(stages, "snapshot_exports_jsonl_sqlite",
            lambda: publish_dataset_exports(config, "benchmark", ["jsonl", "sqlite"]))
    cursor = 0
    segments = 0
    cdc_page_seconds = []
    while True:
        page_started = time.perf_counter()
        page = publish_change_segment(config, cursor, 1000)
        cdc_page_seconds.append(time.perf_counter() - page_started)
        segments += page["segment_id"] is not None
        cursor = page["next_cursor"]
        if not page.get("has_more"):
            break
    stages["cdc_publication"] = {"wall_seconds": round(sum(cdc_page_seconds), 6),
                                 "segments": segments,
                                 "events_per_second": round(cursor / max(sum(cdc_page_seconds), 1e-9), 2),
                                 "page_latency_ms": {"p50": round(percentile(cdc_page_seconds, 50) * 1000, 4),
                                                     "p95": round(percentile(cdc_page_seconds, 95) * 1000, 4)}}
    exports = root / "exports"
    copied = work / "consumer-copy" / "exports"
    measure(stages, "directory_copy", lambda: shutil.copytree(exports, copied))
    measure(stages, "detached_jsonl_read", lambda: read_hub(copied, "benchmark", "jsonl"))
    measure(stages, "complete_generation_verification", lambda: verify_hub(copied))
    consumer_db = work / "consumer-state.sqlite"
    consumer_cursor = 0
    def consume_all():
        nonlocal consumer_cursor
        while consumer_cursor < cursor:
            state = consume_hub(copied, consumer_db, "benchmark-consumer", "benchmark")
            if state.get("resync_required") or state.get("cursor", 0) <= consumer_cursor:
                raise RuntimeError("benchmark consumer stopped before reaching the published watermark")
            consumer_cursor = state["cursor"]

    measure(stages, "consumer_projection", consume_all)
    def full_resync():
        return consume_hub(copied, consumer_db, "benchmark-consumer", "benchmark", resync=True)
    resync = measure(stages, "consumer_full_resync", full_resync)
    if not resync.get("resynced"):
        raise RuntimeError("benchmark consumer did not complete full snapshot resync")
    elapsed = sum(stage["wall_seconds"] for stage in stages.values())
    cpu_seconds = sum(stage.get("cpu_seconds", 0) for stage in stages.values())
    _, peak_python_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    result = {"synthetic": True, "items": args.count, "events_cursor": cursor,
              "segments": segments, "consumer_cursor": consumer_cursor,
              "wall_seconds": round(elapsed, 3), "cpu_seconds": round(cpu_seconds, 3),
              "peak_traced_python_bytes": peak_python_bytes,
              "peak_rss_bytes": peak_rss_bytes(),
              "environment": {"os": platform.platform(), "python": platform.python_version(),
                              "sqlite": sqlite3.sqlite_version, "filesystem_path": str(work.resolve())},
              "stages": stages,
              "producer_bytes": tree_bytes(root), "copied_hub_bytes": tree_bytes(copied),
              "consumer_db_bytes": consumer_db.stat().st_size,
              "work_dir": str(work),
              "limitations": ["synthetic local SQLite workload", "stage p50/p95 describe per-write and CDC-page latency; pipeline stage wall times are one run",
                              "not cross-machine or product integration acceptance"]}
    output = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output, encoding="utf-8")
    else:
        print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
