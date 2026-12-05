"""Validate a Content Intelligence research package using only Python's standard library."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def read_package(manifest_path: str | Path) -> dict:
    manifest_path = Path(manifest_path).expanduser().resolve()
    root = manifest_path.parent
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    artifacts = {}
    for name, record in manifest.get("artifacts", {}).items():
        relative = Path(record["relative_path"])
        path = (root / relative).resolve()
        if relative.is_absolute() or not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"unsafe or missing artifact: {name}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != record.get("sha256") or path.stat().st_size != record.get("size_bytes"):
            raise ValueError(f"artifact integrity mismatch: {name}")
        artifacts[name] = path
    return {"manifest": manifest, "artifacts": artifacts}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", help="path to research manifest.json")
    args = parser.parse_args()
    package = read_package(args.manifest)
    events = json.loads(package["artifacts"]["events.json"].read_text(encoding="utf-8"))["events"]
    print(json.dumps({"generation": package["manifest"]["generation"],
                      "counts": package["manifest"]["counts"], "events": len(events)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

