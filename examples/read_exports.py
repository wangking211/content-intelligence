"""Read legacy exports or a copied Data Hub directory using only stdlib."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import sqlite3
from pathlib import Path

MAX_MANIFEST = 2_000_000


def _safe_file(root: Path, relative: str, *, expected_hash: str, expected_size: int | None = None) -> Path:
    rel = Path(relative)
    candidate = (root / rel).resolve()
    if rel.is_absolute() or ".." in rel.parts or not candidate.is_relative_to(root.resolve()):
        raise ValueError("artifact path escapes the copied Data Hub directory")
    if not candidate.is_file():
        raise ValueError("Data Hub artifact is missing")
    size = candidate.stat().st_size
    if expected_size is not None and size != expected_size:
        raise ValueError("Data Hub artifact size does not match its manifest")
    digest = hashlib.sha256()
    with candidate.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != expected_hash:
        raise ValueError("Data Hub artifact hash does not match its manifest")
    return candidate


def read_hub(root: Path, dataset_id: str, fmt: str) -> dict:
    root = root.expanduser().resolve()
    catalog_path = root / "catalog.json"
    if catalog_path.stat().st_size > MAX_MANIFEST:
        raise ValueError("Data Hub catalog exceeds size limit")
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    if catalog.get("schema_version") != "1.0" or not isinstance(catalog.get("store_id"), str):
        raise ValueError("unsupported Data Hub catalog")
    dataset = next((item for item in catalog.get("datasets", []) if item.get("dataset_id") == dataset_id), None)
    if dataset is None or fmt not in dataset.get("formats", []):
        raise ValueError("dataset or format is not published in this Data Hub")
    entry = next((item for item in dataset.get("manifests", []) if item.get("format") == fmt), None)
    if entry is None:
        raise ValueError("Data Hub manifest reference is missing")
    manifest_path = _safe_file(root, entry["manifest_relative_path"],
                               expected_hash=entry["manifest_sha256"],
                               expected_size=entry["manifest_size_bytes"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (manifest.get("schema_version") != "1.0" or manifest.get("store_id") != catalog["store_id"]
            or manifest.get("dataset_id") != dataset_id or manifest.get("format") != fmt):
        raise ValueError("dataset manifest binding is invalid")
    artifact = _safe_file(manifest_path.parent, manifest["artifact"], expected_hash=manifest["sha256"],
                          expected_size=manifest.get("size_bytes"))
    # Manifest artifact paths are relative to their dataset directory.
    if artifact.parent != manifest_path.parent.resolve():
        raise ValueError("dataset artifact path is outside its dataset directory")
    count = 0
    types = {}
    if fmt == "jsonl":
        with artifact.open("r", encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                row = json.loads(line)
                count += 1
                types[row.get("type", "unknown")] = types.get(row.get("type", "unknown"), 0) + 1
    elif fmt == "sqlite":
        with closing(sqlite3.connect(f"file:{artifact.as_posix()}?mode=ro", uri=True)) as db:
            count = db.execute("SELECT COUNT(*) FROM v_content_items_v1").fetchone()[0]
            for rights_status, size, digest, content in db.execute(
                    "SELECT rights_status,size_bytes,sha256,content FROM v_content_assets_v1"):
                if content is None:
                    if rights_status == "permitted":
                        raise ValueError("permitted asset bytes are missing")
                    continue  # restricted/unknown metadata may legally omit bytes
                if rights_status != "permitted" or len(content) != size or hashlib.sha256(content).hexdigest() != digest:
                    raise ValueError("asset rights or integrity validation failed")
    elif fmt == "markdown":
        with artifact.open("r", encoding="utf-8") as stream:
            count = sum(1 for line in stream if line.startswith("- ["))
    return {"dataset_id": dataset_id, "format": fmt, "generation": dataset["generation"],
            "high_water_mark": dataset.get("high_water_mark"), "snapshot_fingerprint": dataset.get("snapshot_fingerprint"),
            "count": count, "content_types": types, "rights_scope": dataset.get("rights_scope", {}),
            "artifact": str(artifact)}


def verify_hub(root: Path) -> dict:
    """Verify every artifact in one copied export generation before transfer/swap."""
    root = root.expanduser().resolve()
    catalog_path = root / "catalog.json"
    if not catalog_path.is_file() or catalog_path.stat().st_size > MAX_MANIFEST:
        raise ValueError("Data Hub catalog is missing or exceeds size limit")
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    if (catalog.get("schema_version") != "1.0" or not isinstance(catalog.get("store_id"), str)
            or len(catalog["store_id"]) != 32):
        raise ValueError("unsupported Data Hub catalog")
    artifact_count = 0
    item_count = 0
    for dataset in catalog.get("datasets", []):
        if dataset.get("schema_version") != "1.0" or not dataset.get("dataset_id"):
            raise ValueError("unsupported dataset catalog entry")
        for fmt in dataset.get("formats", []):
            result = read_hub(root, dataset["dataset_id"], fmt)
            item_count += result["count"] if fmt == "jsonl" else 0
            artifact_count += 1
    changes_info = catalog.get("changes")
    segment_count = event_count = 0
    if changes_info:
        changes_path = _safe_file(root, changes_info["catalog_relative_path"],
                                  expected_hash=changes_info["catalog_sha256"],
                                  expected_size=changes_info["catalog_size_bytes"])
        changes = json.loads(changes_path.read_text(encoding="utf-8"))
        if changes.get("schema_version") != "1.0" or changes.get("store_id") != catalog["store_id"]:
            raise ValueError("change catalog store or schema binding is invalid")
        previous = None
        previous_to = None
        for segment in changes.get("segments", []):
            manifest_path = _safe_file(changes_path.parent, segment["manifest_relative_path"],
                                       expected_hash=segment["manifest_sha256"],
                                       expected_size=segment["manifest_size_bytes"])
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if (manifest.get("schema_version") != "1.0" or manifest.get("store_id") != catalog["store_id"]
                    or manifest.get("segment_id") != segment.get("segment_id")
                    or manifest.get("from_sequence_exclusive") != segment.get("from_sequence_exclusive")
                    or manifest.get("to_sequence_inclusive") != segment.get("to_sequence_inclusive")):
                raise ValueError("CDC segment does not match its catalog entry")
            if (previous_to is not None and manifest["from_sequence_exclusive"] != previous_to):
                raise ValueError("CDC segment catalog contains a missing sequence range")
            if previous_to == manifest["from_sequence_exclusive"] and manifest.get("previous_segment_id") != previous:
                raise ValueError("CDC segment chain link is invalid")
            artifact = _safe_file(manifest_path.parent, manifest["artifact"], expected_hash=manifest["sha256"],
                                  expected_size=manifest["size_bytes"])
            seen = 0
            last_sequence = manifest["from_sequence_exclusive"]
            with artifact.open("r", encoding="utf-8") as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    sequence = event.get("sequence")
                    if (isinstance(sequence, bool) or not isinstance(sequence, int)
                            or sequence <= last_sequence or sequence > manifest["to_sequence_inclusive"]):
                        raise ValueError("CDC segment contains an invalid event sequence")
                    last_sequence = sequence
                    seen += 1
            if seen != manifest.get("event_count"):
                raise ValueError("CDC event count does not match segment manifest")
            if seen and last_sequence != manifest["to_sequence_inclusive"]:
                raise ValueError("CDC segment does not reach its declared sequence watermark")
            previous = manifest["segment_id"]
            previous_to = manifest["to_sequence_inclusive"]
            segment_count += 1
            event_count += seen
        high_water = changes.get("high_water_mark")
        if changes.get("segments") and previous_to != high_water:
            raise ValueError("CDC segment chain does not reach the catalog watermark")
        if not changes.get("segments") and high_water not in (None, 0):
            raise ValueError("CDC catalog declares a watermark without published segments")
    return {"store_id": catalog["store_id"], "generation": catalog.get("generation"),
            "datasets": len(catalog.get("datasets", [])), "artifacts": artifact_count,
            "items": item_count, "segments": segment_count, "events": event_count,
            "verified": True}


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--jsonl", type=Path, help="legacy direct JSONL input")
    group.add_argument("--sqlite", type=Path, help="legacy detached SQLite input")
    group.add_argument("--hub-dir", type=Path, help="copied exports/ directory containing catalog.json")
    parser.add_argument("--dataset")
    parser.add_argument("--format", choices=("jsonl", "markdown", "sqlite"))
    parser.add_argument("--verify-all", action="store_true", help="verify every snapshot and CDC artifact in the copied generation")
    parser.add_argument("--asset-root", type=Path, help="base directory for legacy file-mode asset paths")
    args = parser.parse_args()
    if args.hub_dir:
        if args.verify_all:
            print(json.dumps(verify_hub(args.hub_dir), ensure_ascii=False, indent=2))
            return
        if not args.dataset or not args.format:
            parser.error("--hub-dir requires --dataset and --format unless --verify-all is used")
        print(json.dumps(read_hub(args.hub_dir, args.dataset, args.format), ensure_ascii=False, indent=2))
        return
    asset_checks = 0
    count = 0
    if args.jsonl:
        with args.jsonl.open("r", encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                row = json.loads(line)
                count += 1
                if args.asset_root:
                    for asset in row.get("assets", []):
                        path = (args.asset_root / asset["path"]).resolve()
                        if not path.is_relative_to(args.asset_root.resolve()):
                            raise ValueError("asset path escapes --asset-root")
                        content = path.read_bytes()
                        if len(content) != asset["size_bytes"] or hashlib.sha256(content).hexdigest() != asset["sha256"]:
                            raise ValueError(f"asset integrity failed: {asset['path']}")
                        asset_checks += 1
    else:
        with closing(sqlite3.connect(f"file:{args.sqlite.resolve().as_posix()}?mode=ro", uri=True)) as db:
            count = db.execute("SELECT COUNT(*) FROM v_content_items_v1").fetchone()[0]
            for rights, path, size, digest, content in db.execute(
                    "SELECT rights_status,path,size_bytes,sha256,content FROM v_content_assets_v1"):
                if content is None and rights != "permitted":
                    continue
                if content is None or rights != "permitted" or len(content) != size or hashlib.sha256(content).hexdigest() != digest:
                    raise ValueError(f"asset rights or integrity failed: {path}")
                asset_checks += 1
    print(json.dumps({"count": count, "asset_checks": asset_checks}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
