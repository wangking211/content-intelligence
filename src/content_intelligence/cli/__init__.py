"""Command line entry point."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import uuid
import hashlib
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path
from typing import Sequence
from urllib.parse import urlsplit

from content_intelligence import __version__
from content_intelligence.config import ConfigError, load_config, resolve_data_root
from content_intelligence.content_item import content_identity, validate_content_item
from content_intelligence.sources import Candidate, CollectionError, HTTPProvider, NativeRSSProvider, SafeHTTPClient
from content_intelligence.storage import open_storage


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ci", description="Content Intelligence collection toolkit")
    parser.add_argument("--version", action="version", version=f"ci {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="create a starter config")
    init.add_argument("--config", default="config.yaml")
    doctor = sub.add_parser("doctor", help="validate config and inspect local readiness")
    doctor.add_argument("--config", default="config.yaml")
    doctor.add_argument("--json", action="store_true")
    collect = sub.add_parser("collect", help="collect one dataset once")
    collect.add_argument("--config", default="config.yaml")
    collect.add_argument("--dataset", required=True)
    collect.add_argument("--once", action="store_true", required=True)
    collect.add_argument("--json", action="store_true")
    for name in ("query", "status", "export"):
        command = sub.add_parser(name)
        command.add_argument("--config", default="config.yaml")
        command.add_argument("--dataset", required=True)
        if name == "query":
            command.add_argument("--type")
            command.add_argument("--limit", type=int, default=20)
            command.add_argument("--json", action="store_true")
        elif name == "export":
            command.add_argument("--format", choices=("jsonl", "markdown"), required=True)
    snapshot = sub.add_parser("snapshot")
    snapshot.add_argument("--config", default="config.yaml")
    snapshot.add_argument("--output", required=True)
    return parser


def _init(config_path: str) -> int:
    path = Path(config_path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    template = files("content_intelligence").joinpath("templates/config.example.yaml").read_text(encoding="utf-8")
    try:
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(template)
    except FileExistsError:
        print(f"configuration already exists: {path}", file=sys.stderr)
        return 2
    print(f"created configuration: {path}")
    return 0


def _storage(config):
    root = resolve_data_root(config)
    sqlite_path = root / config["storage"].get("sqlite", "index.sqlite")
    return open_storage(config["storage"]["mode"], root, sqlite_path)


def _doctor(config_path: str, as_json: bool) -> int:
    try:
        config = load_config(config_path)
        root = resolve_data_root(config)
        result = {"ok": True, "config": str(Path(config_path).expanduser().resolve()),
                  "storage_mode": config["storage"]["mode"], "data_root": str(root),
                  "datasets": len(config["datasets"]),
                  "providers": {name: {"enabled": settings.get("enabled", False), "status": "not_probed"}
                                for name, settings in config.get("providers", {}).items()}}
        if as_json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print("Content Intelligence doctor: OK")
            print(f"  config: {result['config']}\n  storage: {result['storage_mode']}\n  data root: {root}\n  datasets: {result['datasets']}")
        return 0
    except ConfigError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False) if as_json else f"Content Intelligence doctor: FAILED\n  {exc}", file=sys.stderr)
        return 2


def _collect(config, dataset_id: str) -> tuple[dict, int]:
    dataset = next((d for d in config["datasets"] if d["id"] == dataset_id), None)
    if dataset is None:
        raise ConfigError(f"unknown dataset: {dataset_id}")
    job = {"job_id": str(uuid.uuid4()), "dataset": dataset_id, "discovered": 0,
           "inserted": 0, "updated": 0, "unchanged": 0, "skipped": 0, "failed": 0,
           "error_codes": []}
    policy = config.get("policy", {})
    stats_code = 0
    store = _storage(config)
    try:
        for source in dataset.get("sources", []):
            provider_name = source["provider"]
            provider_cfg = config.get("providers", {}).get(provider_name, {"enabled": True})
            if source.get("enabled", True) is False or provider_cfg.get("enabled", False) is False:
                job["skipped"] += 1
                job.setdefault("source_results", []).append({"source_id": source["id"], "status": "SKIPPED_DISABLED"})
                continue
            if provider_name not in {"native_rss", "http"}:
                job["skipped"] += 1
                job["error_codes"].append("UNSUPPORTED")
                job.setdefault("source_results", []).append({"source_id": source["id"], "status": "UNSUPPORTED", "error_code": "UNSUPPORTED"})
                stats_code = 1
                continue
            timeout = policy.get("timeout_seconds", 30)
            allowed = set(provider_cfg.get("allow_hosts", [])) | set(source.get("allow_hosts", []))
            client = SafeHTTPClient(timeout, policy.get("max_response_bytes", 10_485_760), allowed)
            provider = NativeRSSProvider(client) if provider_name == "native_rss" else HTTPProvider(client)
            try:
                checkpoint_key = f"{dataset_id}--{source['id']}"
                checkpoint_text = store.get_checkpoint(checkpoint_key)
                checkpoint = json.loads(checkpoint_text) if checkpoint_text else None
                candidates, cursor, feed_result = provider.discover(source, checkpoint)
                job["discovered"] += len(candidates)
                for candidate in candidates:
                    if not _store_candidate(store, dataset_id, source, provider, candidate, policy, job):
                        stats_code = 1
                if cursor:
                    store.checkpoint(checkpoint_key, json.dumps(cursor, sort_keys=True))
                job.setdefault("source_results", []).append({"source_id": source["id"], "status": "ok",
                    "http_status": feed_result.status_code if feed_result else None, "discovered": len(candidates)})
            except CollectionError as exc:
                job["failed"] += 1
                stats_code = 1
                job["error_codes"].append(exc.code)
                job.setdefault("source_results", []).append({"source_id": source["id"], "status": "failed", "error_code": exc.code})
    finally:
        store.close()
    return job, stats_code


def _store_candidate(store, dataset_id, source, provider, candidate: Candidate, policy, job):
    source_url = candidate.url
    metadata = {"feed_url": candidate.source_url} if candidate.source_url else {}
    summary = candidate.summary
    if summary:
        metadata["summary"] = summary
    item_type = "article"
    item_status = "metadata_only"
    published_at = candidate.published_at
    if isinstance(provider, HTTPProvider):
        effective_policy = dict(policy)
        if source.get("rights_status") == "permitted" and source.get("permission_basis"):
            effective_policy["content_mode"] = "permitted_fulltext"
            effective_policy["permission_basis"] = source["permission_basis"]
        else:
            effective_policy["content_mode"] = "metadata_only"
            effective_policy.pop("permission_basis", None)
        result, extracted = provider.fetch(candidate, effective_policy)
        if result.status != "ok":
            job["failed"] += 1
            job["error_codes"].append(result.error_code or "UNAVAILABLE")
            return False
        source_url = result.url
        metadata["summary"] = extracted.get("content") or summary or ""
        if extracted.get("title"):
            candidate.title = extracted["title"]
        item_status = extracted["status"]
    item = {"schema_version": "1.0", "id": "pending", "revision": 1, "type": item_type,
            "title": candidate.title or source.get("title") or source["id"],
            "source": {"provider": source["provider"], "platform": source.get("platform") or urlsplit(source_url).hostname,
                       "external_id": candidate.external_id, "url": source_url,
                       "published_at": published_at, "author": None},
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "rights": {"status": source.get("rights_status", "unknown"), "notes": source.get("rights_notes", "")},
            "assets": [], "metadata": metadata, "tags": [], "status": item_status}
    errors = validate_content_item(item)
    if errors:
        job["failed"] += 1
        job["error_codes"].append("INVALID_CONTENT_ITEM")
        return False
    outcome = store.put(dataset_id, item)
    job[outcome] += 1
    return True


def _run_action(args) -> int:
    try:
        config = load_config(args.config)
        if args.command == "collect":
            result, code = _collect(config, args.dataset)
            print(json.dumps(result, ensure_ascii=False))
            return code
        store = _storage(config)
        try:
            if args.command == "query":
                rows = store.query(args.dataset, args.type, args.limit)
                print(json.dumps(rows, ensure_ascii=False, indent=2) if args.json else "\n".join(f"{x['title']} — {x['source']['url']}" for x in rows))
            elif args.command == "status":
                rows = store.query(args.dataset, limit=1_000_000)
                print(json.dumps({"dataset": args.dataset, "items": len(rows)}, ensure_ascii=False))
            elif args.command == "export":
                rows = store.export(args.dataset)
                target = resolve_data_root(config) / "exports" / args.dataset / f"catalog.{args.format}"
                if args.format == "jsonl":
                    body = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)
                else:
                    body = "\n".join(f"- [{r['title']}]({r['source']['url']})" for r in rows) + "\n"
                _atomic_write(target, body)
                manifest = {"schema_version": "1.0", "generation": str(uuid.uuid4()),
                            "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                            "cursor": None, "count": len(rows),
                            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                            "format": args.format}
                _atomic_write(target.with_name("manifest.json"), json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
                print(str(target))
            elif args.command == "snapshot":
                _snapshot(store, args.output)
                print(str(Path(args.output).resolve()))
            return 0
        finally:
            store.close()
    except (ConfigError, ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


def _snapshot(store, output: str) -> None:
    target = Path(output).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".snapshot-", suffix=".sqlite", dir=target.parent)
    os.close(fd)
    try:
        db = sqlite3.connect(tmp)
        db.executescript("CREATE TABLE content_items(id TEXT, revision INTEGER, type TEXT, title TEXT, source_url TEXT, payload TEXT, PRIMARY KEY(id,revision)); CREATE VIEW v_content_items_v1 AS SELECT id,revision,type,title,source_url FROM content_items;")
        rows = store.export("__all__") if False else []
        if hasattr(store, "db"):
            rows = [json.loads(r[0]) for r in store.db.execute("SELECT payload FROM items").fetchall()]
        elif hasattr(store, "index"):
            rows = [json.loads(r[0]) for r in store.index.db.execute("SELECT payload FROM items").fetchall()]
        elif hasattr(store, "root"):
            for dataset_path in (store.root / "datasets").glob("*/items/*/*/item.json"):
                rows.append(json.loads(dataset_path.read_text(encoding="utf-8")))
            unique = {(row["id"], row["revision"]): row for row in rows}
            rows = list(unique.values())
        db.executemany("INSERT INTO content_items VALUES(?,?,?,?,?,?)", [(r["id"], r["revision"], r["type"], r["title"], r["source"]["url"], json.dumps(r, ensure_ascii=False)) for r in rows])
        db.commit(); db.close(); os.replace(tmp, target)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".export-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content); stream.flush(); os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "init":
        return _init(args.config)
    if args.command == "doctor":
        return _doctor(args.config, args.json)
    return _run_action(args)


if __name__ == "__main__":
    raise SystemExit(main())
