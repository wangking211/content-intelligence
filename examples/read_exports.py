"""Read exported data using only Python's standard library (no CI package import)."""
import argparse
import hashlib
import json
import sqlite3
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--jsonl", type=Path)
    group.add_argument("--sqlite", type=Path)
    parser.add_argument("--asset-root", type=Path, help="base directory for file-mode asset paths")
    args = parser.parse_args()
    asset_checks = 0
    if args.jsonl:
        rows = [json.loads(line) for line in args.jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
        if args.asset_root:
            for row in rows:
                for asset in row.get("assets", []):
                    path = (args.asset_root / asset["path"]).resolve()
                    if not path.is_relative_to(args.asset_root.resolve()):
                        raise ValueError("asset path escapes --asset-root")
                    content = path.read_bytes()
                    if len(content) != asset["size_bytes"] or hashlib.sha256(content).hexdigest() != asset["sha256"]:
                        raise ValueError(f"asset integrity failed: {asset['path']}")
                    asset_checks += 1
    else:
        with sqlite3.connect(f"file:{args.sqlite.resolve().as_posix()}?mode=ro", uri=True) as db:
            cursor = db.execute("SELECT id, revision, type, title, source_url FROM v_content_items_v1")
            columns = [column[0] for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor]
            for path, size, digest, content in db.execute("SELECT path,size_bytes,sha256,content FROM v_content_assets_v1"):
                if content is None or len(content) != size or hashlib.sha256(content).hexdigest() != digest:
                    raise ValueError(f"asset integrity failed: {path}")
                asset_checks += 1
    print(json.dumps({"count": len(rows), "asset_checks": asset_checks,
                      "items": [{"title": row["title"], "source_url": row.get("source_url") or row.get("source", {}).get("url"),
                                 "type": row.get("type")} for row in rows]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

