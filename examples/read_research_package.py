"""Validate and read a research bundle using the portable newsroom stdlib reader."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent / "skills" / "newsroom" / "scripts"
sys.path.insert(0, str(_SCRIPT_DIR))
try:
    from newsroom import read_current_package, read_package
finally:
    sys.path.remove(str(_SCRIPT_DIR))


def main() -> int:
    parser = argparse.ArgumentParser(description="Read a detached ResearchBundle using Python standard library only")
    parser.add_argument("manifest", nargs="?", help="path to bundle_manifest.json")
    parser.add_argument("--current-root", help="verify the latest approved pointer under a fixed trusted directory")
    parser.add_argument("--dataset")
    parser.add_argument("--topic")
    args = parser.parse_args()
    if args.current_root:
        if not args.dataset or not args.topic or args.manifest:
            parser.error("--current-root requires --dataset and --topic and excludes manifest")
        package = read_current_package(args.current_root, args.dataset, args.topic)
    elif args.manifest:
        package = read_package(args.manifest)
    else:
        parser.error("manifest or --current-root is required")
    print(json.dumps({"generation": package["manifest"]["generation"],
                      "store_id": package["manifest"]["store_id"],
                      "dataset_id": package["manifest"].get("dataset_id"),
                      "events": len(package["events"]),
                      "evidence": len(package["evidence"]),
                      "authorization_status": package["authorization"]["status"],
                      "valid_until": package["authorization"].get("valid_until"),
                      "current_status": package["current_status"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
