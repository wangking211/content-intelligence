"""Command line entry point."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from content_intelligence import __version__
from content_intelligence.config import ConfigError, load_config, resolve_data_root


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ci", description="Content Intelligence collection toolkit")
    parser.add_argument("--version", action="version", version=f"ci {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="create a starter config")
    init.add_argument("--config", default="config.yaml")
    doctor = sub.add_parser("doctor", help="validate config and inspect local readiness")
    doctor.add_argument("--config", default="config.yaml")
    doctor.add_argument("--json", action="store_true", help="emit machine-readable output")
    return parser


def _init(config_path: str) -> int:
    path = Path(config_path).expanduser().resolve()
    if path.exists():
        print(f"configuration already exists: {path}", file=sys.stderr)
        return 2
    path.parent.mkdir(parents=True, exist_ok=True)
    template = Path(__file__).resolve().parents[3] / "config.example.yaml"
    if template.is_file():
        path.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        path.write_text("schema_version: '1.0'\nstorage:\n  mode: hybrid\n  root: ./data\n  sqlite: index.sqlite\nproviders: {}\npolicy: {}\ndatasets: []\n", encoding="utf-8")
    print(f"created configuration: {path}")
    return 0


def _doctor(config_path: str, as_json: bool) -> int:
    try:
        config = load_config(config_path)
        root = resolve_data_root(config)
        result = {"ok": True, "config": str(Path(config_path).expanduser().resolve()),
                  "storage_mode": config["storage"]["mode"], "data_root": str(root),
                  "datasets": len(config["datasets"])}
        if as_json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print("Content Intelligence doctor: OK")
            print(f"  config: {result['config']}\n  storage: {result['storage_mode']}\n  data root: {root}\n  datasets: {result['datasets']}")
        return 0
    except ConfigError as exc:
        result = {"ok": False, "error": str(exc)}
        print(json.dumps(result, ensure_ascii=False) if as_json else f"Content Intelligence doctor: FAILED\n  {exc}", file=sys.stderr)
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "init":
        return _init(args.config)
    if args.command == "doctor":
        return _doctor(args.config, args.json)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
