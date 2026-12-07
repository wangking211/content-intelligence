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
import signal
import threading
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path
from typing import Sequence
from urllib.parse import urlsplit

from content_intelligence import __version__
from content_intelligence.config import ConfigError, load_config, resolve_data_root
from content_intelligence.collection import collect_dataset
from content_intelligence.optional_providers import ProviderRegistry
from content_intelligence.sources import CollectionError
from content_intelligence.storage import StorageError, _SingleWriter, open_storage
from content_intelligence.runner import list_jobs, run_forever, run_once, schedule_status


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ci", description="Content Intelligence collection toolkit")
    parser.add_argument("--version", action="version", version=f"ci {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="create a starter config")
    init.add_argument("--config", default="config.yaml")
    doctor = sub.add_parser("doctor", help="validate config and inspect local readiness")
    doctor.add_argument("--config", default="config.yaml")
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument("--probe", action="store_true", help="probe enabled optional provider endpoints")
    collect = sub.add_parser("collect", help="collect one dataset once")
    collect.add_argument("--config", default="config.yaml")
    collect.add_argument("--dataset", required=True)
    collect.add_argument("--once", action="store_true", required=True)
    collect.add_argument("--json", action="store_true")
    run = sub.add_parser("run", help="run scheduled collection in the foreground")
    run.add_argument("--config", default="config.yaml")
    run.add_argument("--once", action="store_true", help="run due sources once and exit")
    jobs = sub.add_parser("jobs", help="list persisted collection jobs")
    jobs.add_argument("--config", default="config.yaml")
    jobs.add_argument("--dataset")
    jobs.add_argument("--limit", type=int, default=100)
    jobs.add_argument("--offset", type=int, default=0)
    jobs.add_argument("--page", action="store_true", help="include total count and pagination metadata")
    jobs.add_argument("--json", action="store_true")
    changes = sub.add_parser("changes", help="read a SQLite change_outbox page")
    changes.add_argument("--config", default="config.yaml")
    changes.add_argument("--after", type=int, default=0, help="consumer-owned last sequence")
    changes.add_argument("--limit", type=int, default=100)
    changes.add_argument("--page", action="store_true", help="include high-water mark and resumable cursor metadata")
    changes.add_argument("--compact-before", type=int, help="operator-controlled retention cutoff; removes earlier events")
    changes.add_argument("--publish-segment", action="store_true", help="publish one immutable detached CDC segment")
    changes.add_argument("--json", action="store_true")
    for name in ("query", "status", "export"):
        command = sub.add_parser(name)
        command.add_argument("--config", default="config.yaml")
        command.add_argument("--dataset", required=True)
        if name == "query":
            command.add_argument("--type")
            command.add_argument("--limit", type=int, default=20)
            command.add_argument("--json", action="store_true")
            command.add_argument("--history", action="store_true")
        elif name == "export":
            command.add_argument("--format", choices=("jsonl", "markdown", "sqlite"), required=True)
            command.add_argument("--history", action="store_true")
            command.add_argument("--force", action="store_true", help="publish a new export generation even when inputs are unchanged")
    serve = sub.add_parser("serve", help="start the optional loopback Web workbench")
    serve.add_argument("--config", default="config.yaml")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--allow-host", action="append", default=[], help="exact Host allowed behind an authenticated reverse proxy; may be repeated")
    serve.add_argument("--secure-cookies", action="store_true", help="mark the CSRF cookie Secure when TLS terminates at a trusted reverse proxy")
    snapshot = sub.add_parser("snapshot")
    snapshot.add_argument("--config", default="config.yaml")
    snapshot.add_argument("--output", required=True)
    snapshot.add_argument("--history", action="store_true")
    backup = sub.add_parser("backup", help="create a consistent data-root backup archive")
    backup.add_argument("--config", default="config.yaml")
    backup.add_argument("--output", required=True)
    restore = sub.add_parser("restore", help="validate and restore a backup to a new directory")
    restore.add_argument("--archive", required=True)
    restore.add_argument("--target", required=True)
    catalog = sub.add_parser("catalog", help="inspect or import packaged source recommendations")
    catalog_commands = catalog.add_subparsers(dest="catalog_command", required=True)
    catalog_list = catalog_commands.add_parser("list", help="list recommended source templates")
    catalog_list.add_argument("--config", default="config.yaml")
    catalog_list.add_argument("--category", choices=("news", "research", "video", "podcast", "open_source", "enterprise_blog"))
    catalog_list.add_argument("--provider")
    catalog_list.add_argument("--availability", choices=("ready", "needs_configuration", "installed"))
    catalog_list.add_argument("--json", action="store_true")
    catalog_add = catalog_commands.add_parser("add", help="add source templates to a dataset (disabled by default)")
    catalog_add.add_argument("--config", default="config.yaml")
    catalog_add.add_argument("--template", action="append", required=True, dest="templates")
    catalog_add.add_argument("--dataset", required=True)
    replay = sub.add_parser("replay-failures", help="move isolated feed candidate failures back to the bounded retry list")
    replay.add_argument("--config", default="config.yaml")
    replay.add_argument("--dataset", required=True)
    replay.add_argument("--source", required=True)
    research = sub.add_parser("research", help="build and inspect rebuildable topic research data")
    research_commands = research.add_subparsers(dest="research_command", required=True)
    research_build = research_commands.add_parser("build", help="rebuild matches and event candidates from permitted stored metadata")
    research_build.add_argument("--config", default="config.yaml")
    research_build.add_argument("--rules", required=True, help="JSON TopicRule file")
    research_build.add_argument("--dataset", action="append", dest="datasets")
    research_build.add_argument("--force", action="store_true")
    research_query = research_commands.add_parser("query", help="query the current topic generation")
    research_query.add_argument("--config", default="config.yaml")
    research_query.add_argument("--topic", required=True)
    research_query.add_argument("--dataset")
    research_query.add_argument("--kind", choices=("events", "matches"), default="events")
    research_query.add_argument("--limit", type=int, default=50)
    research_query.add_argument("--offset", type=int, default=0)
    research_export = research_commands.add_parser("export", help="write JSON, JSONL, or Markdown research output")
    research_export.add_argument("--config", default="config.yaml")
    research_export.add_argument("--topic", required=True)
    research_export.add_argument("--dataset")
    research_export.add_argument("--format", choices=("json", "jsonl", "markdown"), default="jsonl")
    research_export.add_argument("--output", required=True)
    research_bundle = research_commands.add_parser("bundle", help="copy a verified detached evidence bundle for an external reader")
    research_bundle.add_argument("--config", default="config.yaml")
    research_bundle.add_argument("--topic", required=True)
    research_bundle.add_argument("--output-dir", required=True)
    research_bundle.add_argument("--dataset")
    research_publish = research_commands.add_parser("publish", help="publish an immutable dataset-scoped bundle and atomically switch its trusted pointer")
    research_publish.add_argument("--config", default="config.yaml")
    research_publish.add_argument("--topic", required=True)
    research_publish.add_argument("--dataset", required=True)
    research_publish.add_argument("--output-root", required=True, help="operator-managed trusted directory with restricted write access")
    research_decide = research_commands.add_parser("decide", help="persist an operator decision about event candidates")
    research_decide.add_argument("--config", default="config.yaml")
    research_decide.add_argument("--topic", required=True)
    research_decide.add_argument("--event", required=True)
    research_decide.add_argument("--action", choices=("confirm", "reject", "lock", "split", "merge"), required=True)
    research_decide.add_argument("--other-event", action="append", dest="other_events")
    research_decide.add_argument("--member-id")
    research_decide.add_argument("--revision", type=int)
    research_decide.add_argument("--note")
    research_decide.add_argument("--expected-version", type=int)
    exports = sub.add_parser("exports", help="inspect and prune immutable export generations")
    exports_commands = exports.add_subparsers(dest="exports_command", required=True)
    prune = exports_commands.add_parser("prune", help="plan old-generation cleanup (dry-run unless --apply is supplied)")
    prune.add_argument("--config", default="config.yaml")
    prune.add_argument("--dataset", required=True)
    prune.add_argument("--format", choices=("jsonl", "markdown", "sqlite"))
    prune.add_argument("--keep", type=int, default=5)
    prune.add_argument("--min-age-hours", type=int, default=24)
    prune.add_argument("--apply", action="store_true")
    cleanup = sub.add_parser("cleanup-assets", help="list or quarantine unreferenced local asset files")
    cleanup.add_argument("--config", default="config.yaml")
    cleanup.add_argument("--apply", action="store_true", help="move listed files into quarantine; default is dry-run")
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


def _storage(config, read_only=False):
    root = resolve_data_root(config)
    sqlite_path = root / config["storage"].get("sqlite", "index.sqlite")
    return open_storage(config["storage"]["mode"], root, sqlite_path, read_only=read_only,
                        max_asset_bytes=config["storage"].get("max_asset_bytes", 25_000_000))


def _doctor(config_path: str, as_json: bool, probe: bool = False) -> int:
    try:
        config = load_config(config_path)
        root = resolve_data_root(config)
        runner_status = {"data_root_exists": root.exists(), "jobs_dir_exists": (root / "jobs").exists(),
                         "scheduler_lock": "not_probed"}
        if probe:
            root.mkdir(parents=True, exist_ok=True)
            jobs_dir = root / "jobs"
            jobs_dir.mkdir(parents=True, exist_ok=True)
            runner_status["data_root_exists"] = root.is_dir()
            runner_status["jobs_dir_exists"] = jobs_dir.is_dir()
            try:
                lock = _SingleWriter(jobs_dir / ".scheduler.lock")
                lock.close()
                runner_status["scheduler_lock"] = "available"
            except StorageError:
                runner_status["scheduler_lock"] = "busy"
            try:
                fd, probe_path = tempfile.mkstemp(prefix=".doctor-write-", dir=jobs_dir)
                os.close(fd)
                Path(probe_path).unlink(missing_ok=True)
                runner_status["writable"] = True
            except OSError:
                runner_status["writable"] = False
        provider_results = {}
        configured_providers = config.get("providers", {})
        for name in ("native_rss", "http", "rsshub", "crawl4ai", "agent_reach", "yt_dlp"):
            settings = configured_providers.get(name, {"enabled": False})
            if settings.get("enabled") is False:
                provider_results[name] = {"enabled": False, "status": "disabled"}
                continue
            if not probe:
                provider_results[name] = {"enabled": True, "status": "not_probed"}
                continue
            try:
                provider = ProviderRegistry(configured_providers, config.get("policy", {})).create(name)
                health = provider.health()
                provider_results[name] = {"enabled": True, "status": "available" if health.get("available") else "unavailable", "details": health}
            except CollectionError as exc:
                provider_results[name] = {"enabled": True, "status": "unsupported" if exc.code == "UNSUPPORTED" else "unavailable", "error_code": exc.code}
            except Exception:
                provider_results[name] = {"enabled": True, "status": "unavailable", "error_code": "UNAVAILABLE"}
        result = {"ok": True, "config": str(Path(config_path).expanduser().resolve()),
                  "storage_mode": config["storage"]["mode"], "data_root": str(root),
                  "datasets": len(config["datasets"]), "runner": runner_status,
                  "providers": provider_results}
        if as_json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print("Content Intelligence doctor: OK")
            print(f"  config: {result['config']}\n  storage: {result['storage_mode']}\n  data root: {root}\n  datasets: {result['datasets']}")
        return 0
    except ConfigError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False) if as_json else f"Content Intelligence doctor: FAILED\n  {exc}", file=sys.stderr)
        return 2


def _run_action(args) -> int:
    try:
        if args.command == "restore":
            from content_intelligence.backup import restore_backup
            print(json.dumps(restore_backup(args.archive, args.target), ensure_ascii=False))
            return 0
        if args.command == "catalog":
            from content_intelligence.source_catalog import CatalogError, add_templates, catalog_view
            if args.catalog_command == "list":
                catalog_config = load_config(args.config) if Path(args.config).expanduser().is_file() else {"datasets": []}
                view = catalog_view(catalog_config, category=args.category, provider=args.provider,
                                    availability=args.availability)
                if args.json:
                    print(json.dumps(view, ensure_ascii=False, indent=2))
                else:
                    for item in view["items"]:
                        print(f"{item['template_id']}\t{item['category']}\t{item['availability']}\t{item['title']}")
                return 0
            from content_intelligence.services import config_etag
            try:
                result = add_templates(args.config, args.dataset, args.templates, config_etag(args.config))
            except CatalogError as exc:
                print(json.dumps({"added": [], "skipped": [], "conflicts": exc.conflicts,
                                  "errors": [str(exc)], "saved_etag": None}, ensure_ascii=False), file=sys.stderr)
                return 2
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        config = load_config(args.config)
        if args.command == "exports" and args.exports_command == "prune":
            from content_intelligence.exports import prune_export_generations
            result = prune_export_generations(config, args.dataset, keep=args.keep, fmt=args.format,
                                              apply=args.apply, min_age_hours=args.min_age_hours)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "research":
            from content_intelligence.research import (ResearchError, build_research, export_research,
                load_rule, read_research, record_decision)
            if args.research_command == "build":
                manifest = build_research(config, load_rule(args.rules), args.datasets, force=args.force)
                print(json.dumps(manifest, ensure_ascii=False, indent=2))
                return 0
            if args.research_command == "query":
                if args.limit < 1 or args.limit > 500 or args.offset < 0:
                    raise ResearchError("limit must be 1..500 and offset cannot be negative")
                manifest, matches, events = read_research(config, args.topic, args.dataset)
                records = events if args.kind == "events" else matches
                print(json.dumps({"manifest": manifest, "total": len(records),
                                  "items": records[args.offset:args.offset + args.limit]}, ensure_ascii=False, indent=2))
                return 0
            if args.research_command == "export":
                result = export_research(config, args.topic, args.output, args.format, args.dataset)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
            if args.research_command == "bundle":
                from content_intelligence.research import export_research_bundle
                result = export_research_bundle(config, args.topic, args.output_dir, dataset_id=args.dataset)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
            if args.research_command == "publish":
                from content_intelligence.research import publish_research_bundle
                result = publish_research_bundle(config, args.topic, args.dataset, args.output_root)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0 if result.get("status") == "approved" else 2
            if args.research_command == "decide":
                member = None
                if args.member_id is not None or args.revision is not None:
                    if args.member_id is None or args.revision is None:
                        raise ResearchError("split requires both --member-id and --revision")
                    member = {"content_id": args.member_id, "revision": args.revision}
                state = record_decision(config, args.topic, args.action, args.event,
                    expected_version=args.expected_version, other_event_ids=args.other_events,
                    member=member, note=args.note)
                print(json.dumps({"decision_version": state["version"], "decisions": len(state["decisions"])}, ensure_ascii=False))
                return 0
        if args.command == "cleanup-assets":
            if config["storage"]["mode"] not in {"file", "hybrid"}:
                raise ConfigError("asset cleanup is available for File and Hybrid storage only")
            store = _storage(config, read_only=True)
            try:
                paths = store.cleanup_unreferenced_assets(dry_run=not args.apply)
            finally:
                store.close()
            print(json.dumps({"dry_run": not args.apply, "count": len(paths), "paths": paths}, ensure_ascii=False))
            return 0
        if args.command == "replay-failures":
            dataset = next((d for d in config["datasets"] if d["id"] == args.dataset), None)
            if dataset is None or not any(s["id"] == args.source for s in dataset.get("sources", [])):
                raise ConfigError("unknown dataset or source")
            store = _storage(config, read_only=False)
            try:
                key = f"{args.dataset}--{args.source}"
                checkpoint = json.loads(store.get_checkpoint(key) or "{}")
                failures = checkpoint.get("failed_candidates", [])
                retry_candidates = checkpoint.get("retry_candidates", [])
                replayed = []
                for entry in failures:
                    candidate = entry.get("candidate") if isinstance(entry, dict) else None
                    if isinstance(candidate, dict):
                        candidate = {**candidate, "retry_attempt": 0}
                        replayed.append(candidate)
                if not replayed:
                    print(json.dumps({"replayed": 0, "remaining_failed": len(failures)}, ensure_ascii=False))
                    return 0
                updated = {**checkpoint, "retry_candidates": replayed + retry_candidates,
                           "failed_candidates": []}
                encoded = json.dumps(updated, sort_keys=True)
                if len(encoded.encode("utf-8")) > 2_000_000:
                    raise ConfigError("replayed candidates exceed the 2 MB checkpoint limit")
                store.checkpoint(key, encoded)
                print(json.dumps({"replayed": len(replayed), "remaining_failed": 0}, ensure_ascii=False))
                return 0
            finally:
                store.close()
        if args.command == "backup":
            from content_intelligence.backup import create_backup
            print(json.dumps(create_backup(config, args.output), ensure_ascii=False))
            return 0
        if args.command == "collect":
            result, code = collect_dataset(config, args.dataset)
            print(json.dumps(result, ensure_ascii=False))
            return code
        if args.command == "jobs":
            from content_intelligence.services import jobs_page
            page = jobs_page(config, dataset=args.dataset, limit=args.limit, offset=args.offset)
            print(json.dumps(page if args.page else page["items"], ensure_ascii=False, indent=2))
            return 0
        if args.command == "run":
            if args.once:
                jobs = run_once(config)
                print(json.dumps(jobs, ensure_ascii=False))
                return 1 if any(job.get("status") in {"failed", "partial"} for job in jobs) else 0
            stop = threading.Event()
            previous = {}
            def request_stop(_signum, _frame):
                stop.set()
            stop_signals = [signal.SIGINT, getattr(signal, "SIGTERM", signal.SIGINT),
                            getattr(signal, "SIGBREAK", signal.SIGINT)]
            for sig in dict.fromkeys(stop_signals):
                try:
                    previous[sig] = signal.signal(sig, request_stop)
                except (ValueError, OSError):
                    pass
            try:
                return run_forever(config, stop)
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
        if args.command == "serve":
            import ipaddress
            try:
                if not ipaddress.ip_address(args.host).is_loopback:
                    raise ConfigError("Web workbench binds to loopback only")
            except ValueError:
                if args.host != "localhost": raise ConfigError("Web workbench binds to loopback only")
            try:
                import uvicorn
                from content_intelligence.web import create_app
            except ImportError as exc:
                raise ConfigError("install the optional web extra: pip install content-intelligence[web]") from exc
            uvicorn.run(create_app(args.config, allowed_hosts=args.allow_host, secure_cookies=args.secure_cookies),
                        host=args.host, port=args.port, access_log=False)
            return 0
        if args.command == "snapshot":
            live_db = resolve_data_root(config) / config["storage"].get("sqlite", "index.sqlite")
            if Path(args.output).expanduser().resolve() == live_db.resolve():
                raise ConfigError("snapshot output cannot overwrite the live database")
        writable = args.command == "changes" and args.compact_before is not None
        store = _storage(config, read_only=not writable)
        try:
            if args.command == "query":
                from content_intelligence.services import query_items
                rows = query_items(config, args.dataset, limit=args.limit, item_type=args.type, history=args.history)["items"]
                print(json.dumps(rows, ensure_ascii=False, indent=2) if args.json else "\n".join(f"{x['title']} — {x['source']['url']}" for x in rows))
            elif args.command == "status":
                from content_intelligence.services import health_summary
                health = health_summary(config, args.dataset)
                print(json.dumps({key: health[key] for key in ("dataset", "items", "sources")}, ensure_ascii=False))
            elif args.command == "changes":
                if args.publish_segment:
                    from content_intelligence.exports import publish_change_segment
                    page = publish_change_segment(config, args.after, args.limit)
                    print(json.dumps(page, ensure_ascii=False, indent=2))
                elif args.compact_before is not None:
                    removed = store.compact_changes(args.compact_before)
                    print(json.dumps({"removed": removed, "resync_required_before": args.compact_before}, ensure_ascii=False))
                else:
                    page = store.change_page(args.after, args.limit)
                    print(json.dumps(page if args.page else page["events"], ensure_ascii=False, indent=2))
            elif args.command == "export":
                from content_intelligence.services import publish_exports
                publish_exports(config, args.dataset, [args.format], force=args.force)
                print(str(resolve_data_root(config) / "exports" / args.dataset / f"manifest.{args.format}.json"))
            elif args.command == "snapshot":
                _snapshot(store, args.output, args.history)
                print(str(Path(args.output).resolve()))
            return 0
        finally:
            store.close()
    except (ConfigError, ValueError, OSError, RuntimeError, sqlite3.Error, StorageError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


def _snapshot(store, output: str, history: bool = False) -> None:
    target = Path(output).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".snapshot-", suffix=".sqlite", dir=target.parent)
    os.close(fd)
    try:
        db = sqlite3.connect(tmp)
        db.executescript("CREATE TABLE content_items(id TEXT, revision INTEGER, type TEXT, title TEXT, source_url TEXT, payload TEXT, PRIMARY KEY(id,revision)); CREATE VIEW v_content_items_v1 AS SELECT id,revision,type,title,source_url FROM content_items; CREATE TABLE dataset_items(dataset TEXT,id TEXT,revision INTEGER,PRIMARY KEY(dataset,id)); CREATE VIEW v_dataset_items_v1 AS SELECT dataset,id,revision FROM dataset_items; CREATE TABLE content_assets(id TEXT,revision INTEGER,path TEXT,mime TEXT,sha256 TEXT,size_bytes INTEGER,rights_status TEXT,content BLOB,PRIMARY KEY(id,revision,path)); CREATE VIEW v_content_assets_v1 AS SELECT id,revision,path,mime,sha256,size_bytes,rights_status,content FROM content_assets;")
        rows = []
        memberships = []
        if hasattr(store, "db"):
            clause = "" if history else "WHERE revision=(SELECT MAX(j.revision) FROM items j WHERE j.identity=i.identity)"
            rows = [json.loads(r[0]) for r in store.db.execute(f"SELECT payload FROM items i {clause}").fetchall()]
            memberships = [tuple(row) for row in store.db.execute("SELECT dataset,identity FROM dataset_items")]
        elif hasattr(store, "index"):
            clause = "" if history else "WHERE revision=(SELECT MAX(j.revision) FROM items j WHERE j.identity=i.identity)"
            rows = [json.loads(r[0]) for r in store.index.db.execute(f"SELECT payload FROM items i {clause}").fetchall()]
            memberships = [tuple(row) for row in store.index.db.execute("SELECT dataset,identity FROM dataset_items")]
        elif hasattr(store, "root"):
            paths = (store.root / "datasets").glob("*/items/*/*/item.json") if history else (store.root / "datasets").glob("*/items/*/latest.json")
            for latest_path in paths:
                if history:
                    item_path = latest_path
                    record = {}
                else:
                    record = json.loads(latest_path.read_text(encoding="utf-8"))
                    item_path = latest_path.parent / str(record["revision"]) / "item.json"
                if item_path.is_file():
                    row = json.loads(item_path.read_text(encoding="utf-8"))
                    if not history:
                        row["last_seen"] = record.get("last_seen")
                    rows.append(row)
                    memberships.append((latest_path.parents[2].name, latest_path.parents[0].name))
            unique = {(row["id"], row["revision"]): row for row in rows}
            rows = list(unique.values())
        db.executemany("INSERT INTO dataset_items(dataset,id,revision) VALUES(?,?,?)", [(dataset,id,next(row["revision"] for row in rows if row["id"]==id)) for dataset,id in memberships if any(row["id"]==id for row in rows)])
        db.executemany("INSERT INTO content_items VALUES(?,?,?,?,?,?)", [(r["id"], r["revision"], r["type"], r["title"], r["source"]["url"], json.dumps(r, ensure_ascii=False)) for r in rows])
        asset_rows = []
        for record in rows:
            for asset in record.get("assets", []):
                content = None
                if hasattr(store, "db"):
                    found = store.db.execute("SELECT content FROM content_assets WHERE identity=? AND revision=? AND path=?", (record["id"], record["revision"], asset["path"])).fetchone()
                    content = found[0] if found else None
                elif hasattr(store, "index"):
                    found = store.index.db.execute("SELECT content FROM content_assets WHERE identity=? AND revision=? AND path=?", (record["id"], record["revision"], asset["path"])).fetchone()
                    content = found[0] if found else None
                elif hasattr(store, "root"):
                    asset_path = (store.root / asset["path"]).resolve()
                    if asset_path.is_relative_to(store.root.resolve()) and asset_path.is_file():
                        content = asset_path.read_bytes()
                asset_rows.append((record["id"], record["revision"], asset["path"], asset["mime"], asset["sha256"], asset["size_bytes"], asset["rights_status"], content))
        db.executemany("INSERT INTO content_assets VALUES(?,?,?,?,?,?,?,?)", asset_rows)
        db.commit(); db.close(); os.replace(tmp, target)
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        _atomic_write(target.with_name(target.name + ".manifest.json"), json.dumps({"schema_version": "1.0", "generation": str(uuid.uuid4()), "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), "count": len(rows), "sha256": digest, "artifact": target.name}, indent=2) + "\n")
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


def _export_cursor(config, dataset: str, store) -> dict:
    configured = next((item for item in config["datasets"] if item["id"] == dataset), {})
    result = {}
    for source in configured.get("sources", []):
        key = f"{dataset}--{source['id']}"
        value = store.get_checkpoint(key)
        if value:
            result[source["id"]] = json.loads(value)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "init":
        return _init(args.config)
    if args.command == "doctor":
        return _doctor(args.config, args.json, args.probe)
    return _run_action(args)


if __name__ == "__main__":
    raise SystemExit(main())
