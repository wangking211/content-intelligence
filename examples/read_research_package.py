"""Validate and read a research bundle using the portable newsroom stdlib reader."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent / "skills" / "newsroom" / "scripts"
sys.path.insert(0, str(_SCRIPT_DIR))
try:
    from newsroom import read_package
finally:
    sys.path.remove(str(_SCRIPT_DIR))


def main() -> int:
    parser = argparse.ArgumentParser(description="Read a detached ResearchBundle using Python standard library only")
    parser.add_argument("manifest", help="path to bundle_manifest.json")
    args = parser.parse_args()
    package = read_package(args.manifest)
    print(json.dumps({"generation": package["manifest"]["generation"],
                      "store_id": package["manifest"]["store_id"],
                      "events": len(package["events"]),
                      "evidence": len(package["evidence"]),
                      "current_status": package["current_status"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
