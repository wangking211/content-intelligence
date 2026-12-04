"""Read exported data using only Python's standard library (no CI package import)."""
import argparse
import json
import sqlite3
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--jsonl", type=Path)
    group.add_argument("--sqlite", type=Path)
    args = parser.parse_args()
    if args.jsonl:
        rows = [json.loads(line) for line in args.jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    else:
        with sqlite3.connect(f"file:{args.sqlite.resolve().as_posix()}?mode=ro", uri=True) as db:
            cursor = db.execute("SELECT id, revision, type, title, source_url FROM v_content_items_v1")
            columns = [column[0] for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor]
    print(json.dumps([{"title": row["title"], "source_url": row.get("source_url") or row.get("source", {}).get("url"),
                       "type": row.get("type")} for row in rows], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

