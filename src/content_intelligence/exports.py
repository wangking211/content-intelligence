"""Immutable collection exports with an atomic manifest pointer."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from content_intelligence.config import resolve_data_root
from content_intelligence.storage import StorageError, _SingleWriter, open_storage, stable_store_id

_EXPORT_FORMATS = ("jsonl", "markdown", "sqlite")
_SENSITIVE_KEY_FRAGMENTS = ("password", "secret", "credential", "token", "authorization", "cookie", "api_key", "access_key", "private_key")


def _without_credentials(value: Any) -> Any:
    """Return a JSON-like value without fields that could carry credentials."""
    if isinstance(value, dict):
        return {key: _without_credentials(item) for key, item in value.items()
                if not any(fragment in str(key).casefold() for fragment in _SENSITIVE_KEY_FRAGMENTS)}
    if isinstance(value, list):
        return [_without_credentials(item) for item in value]
    return value


def _atomic_bytes(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".export-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _snapshot_bytes(rows: list[dict[str, Any]], store) -> bytes:
    fd, name = tempfile.mkstemp(prefix=".snapshot-", suffix=".sqlite")
    os.close(fd)
    try:
        db = sqlite3.connect(name)
        db.executescript("""
            CREATE TABLE content_items(id TEXT,revision INTEGER,type TEXT,title TEXT,source_url TEXT,payload TEXT,PRIMARY KEY(id,revision));
            CREATE TABLE dataset_items(dataset TEXT,id TEXT,revision INTEGER,PRIMARY KEY(dataset,id));
            CREATE TABLE content_assets(id TEXT,revision INTEGER,path TEXT,mime TEXT,sha256 TEXT,size_bytes INTEGER,rights_status TEXT,content BLOB,PRIMARY KEY(id,revision,path));
            CREATE VIEW v_content_items_v1 AS SELECT id,revision,type,title,source_url FROM content_items;
            CREATE VIEW v_dataset_items_v1 AS SELECT dataset,id,revision FROM dataset_items;
            CREATE VIEW v_content_assets_v1 AS SELECT id,revision,path,mime,sha256,size_bytes,rights_status,content FROM content_assets;
        """)
        db.executemany("INSERT INTO content_items VALUES(?,?,?,?,?,?)", [
            (row["id"], row["revision"], row["type"], row["title"], row["source"]["url"], json.dumps(row, ensure_ascii=False))
            for row in rows])
        db.executemany("INSERT INTO dataset_items VALUES(?,?,?)", [(store._export_dataset, row["id"], row["revision"]) for row in rows])
        assets = []
        raw_db = getattr(store, "db", None) or getattr(getattr(store, "index", None), "db", None)
        root = getattr(store, "root", None)
        for row in rows:
            for asset in row.get("assets", []):
                content = None
                # Restricted and unknown assets stay visible as metadata, but their
                # bytes must never cross the export boundary after a rights change.
                if asset.get("rights_status") == "permitted" and raw_db is not None:
                    found = raw_db.execute("SELECT content FROM content_assets WHERE identity=? AND revision=? AND path=?",
                                           (row["id"], row["revision"], asset["path"])).fetchone()
                    content = found[0] if found else None
                if asset.get("rights_status") == "permitted" and content is None and root is not None:
                    path = (root / asset["path"]).resolve()
                    if path.is_relative_to(root.resolve()) and path.is_file():
                        content = path.read_bytes()
                if content is None and asset.get("rights_status") == "permitted":
                    raise ValueError(f"export asset is missing: {asset['path']}")
                if content is not None and (len(content) != asset["size_bytes"] or
                                            hashlib.sha256(content).hexdigest() != asset["sha256"]):
                    raise ValueError(f"export asset integrity mismatch: {asset['path']}")
                assets.append((row["id"], row["revision"], asset["path"], asset["mime"], asset["sha256"],
                               asset["size_bytes"], asset["rights_status"], content))
        db.executemany("INSERT INTO content_assets VALUES(?,?,?,?,?,?,?,?)", assets)
        db.commit()
        db.close()
        return Path(name).read_bytes()
    finally:
        Path(name).unlink(missing_ok=True)


def _dataset_fingerprint(rows: list[dict[str, Any]]) -> str:
    """Hash the dataset-visible latest payload, including membership and rights metadata."""
    digest = hashlib.sha256()
    for row in rows:
        visible = {key: value for key, value in row.items() if key != "last_seen"}
        digest.update(json.dumps(visible, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _rights_register_digest(config: dict[str, Any]) -> str | None:
    governance = config.get("rights_governance", {})
    if governance.get("mode", "compatibility") != "strict":
        return None
    path = Path(governance.get("register", "config/source-rights-register.yaml"))
    if not path.is_absolute():
        path = Path(config.get("_config_dir", ".")) / path
    return _file_hash(path.resolve()) if path.is_file() else None


def _coverage(rows: list[dict[str, Any]]) -> dict[str, Any]:
    published = sorted(str(row["source"]["published_at"]) for row in rows
                       if row.get("source", {}).get("published_at"))
    observed = sorted(str(row["fetched_at"]) for row in rows if row.get("fetched_at"))
    return {"item_count": len(rows),
            "published_at": {"from": published[0] if published else None,
                             "to": published[-1] if published else None,
                             "known_count": len(published)},
            "observed_at": {"from": observed[0] if observed else None,
                            "to": observed[-1] if observed else None,
                            "known_count": len(observed)}}


def _rights_scope(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"metadata_only_records": 0, "permitted_body_assets": 0,
              "restricted_assets_metadata_only": 0, "unknown_rights_records": 0}
    for row in rows:
        rights = row.get("rights", {}).get("status", "unknown")
        assets = row.get("assets", [])
        counts["unknown_rights_records"] += rights == "unknown"
        if not assets:
            counts["metadata_only_records"] += 1
        for asset in assets:
            if asset.get("rights_status") == "permitted":
                counts["permitted_body_assets"] += 1
            else:
                counts["restricted_assets_metadata_only"] += 1
    return counts


def _redistributable_rows(config: dict[str, Any], dataset_id: str,
                          rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    governance = config.get("rights_governance", {})
    if governance.get("mode", "compatibility") != "strict":
        return rows
    from content_intelligence.source_rights import RightsGateError, approved_source
    dataset = next((item for item in config.get("datasets", []) if item.get("id") == dataset_id), {})
    rights_by_source = {}
    for source in dataset.get("sources", []):
        source_id = source.get("rights_source_id", source.get("id"))
        try:
            rights_by_source[source_id] = approved_source(config, source)
        except RightsGateError:
            rights_by_source[source_id] = None
    visible = []
    for row in rows:
        source_id = row.get("source", {}).get("source_id")
        approval = rights_by_source.get(source_id)
        if not approval or not approval.get("redistribute_allowed"):
            continue
        item = _without_credentials(json.loads(json.dumps(row, ensure_ascii=False)))
        if not approval.get("body_allowed"):
            item.get("metadata", {}).pop("summary", None)
            if item.get("rights"):
                item["rights"]["status"] = "restricted"
            for asset in item.get("assets", []):
                asset["rights_status"] = "restricted"
                asset.pop("path", None)
        visible.append(item)
    return visible


def _publish_data_catalog(root: Path, store_id: str, storage_mode: str,
                          rights_register_sha256: str | None = None,
                          changes_catalog: dict[str, Any] | None = None) -> dict[str, Any]:
    exports_root = root / "exports"
    datasets = []
    for dataset_dir in sorted(path for path in exports_root.iterdir() if path.is_dir() and path.name != "changes") if exports_root.exists() else []:
        entries = []
        for fmt in _EXPORT_FORMATS:
            manifest_path = dataset_dir / f"manifest.{fmt}.json"
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                artifact_name = manifest["artifact"]
                artifact_relative = Path(artifact_name)
                artifact_path = (dataset_dir / artifact_relative).resolve()
                if (artifact_relative.is_absolute() or ".." in artifact_relative.parts
                        or not artifact_path.is_relative_to(dataset_dir.resolve())
                        or not artifact_path.is_file() or manifest.get("store_id") != store_id
                        or _file_hash(artifact_path) != manifest.get("sha256")):
                    continue
                relative_manifest = manifest_path.relative_to(exports_root).as_posix()
                entries.append({"format": fmt, "generation": manifest["generation"],
                                "manifest_relative_path": relative_manifest,
                                "manifest_sha256": _file_hash(manifest_path),
                                "manifest_size_bytes": manifest_path.stat().st_size,
                                "artifact": {"relative_path": artifact_path.relative_to(exports_root).as_posix(),
                                             "sha256": manifest["sha256"],
                                             "size_bytes": artifact_path.stat().st_size}})
            except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
                continue
        if not entries:
            continue
        # Only advertise formats that were built from the same dataset snapshot.
        groups: dict[tuple, list[dict[str, Any]]] = {}
        for entry in entries:
            manifest = json.loads((exports_root / entry["manifest_relative_path"]).read_text(encoding="utf-8"))
            key = (manifest.get("dataset_fingerprint"), manifest.get("high_water_mark"),
                   manifest.get("snapshot_fingerprint"), manifest.get("generation_group"))
            groups.setdefault(key, []).append((entry, manifest))
        coherent = max(groups.values(), key=len)
        selected = [item[0] for item in coherent]
        manifests = [item[1] for item in coherent]
        representative = manifests[0]
        row_count = int(representative.get("count", 0))
        datasets.append({"dataset_id": dataset_dir.name,
                         "type": representative.get("content_types", []),
                         "schema_version": "1.0", "generation": representative["generation_group"],
                         "created_at": representative["created_at"],
                         "mode": storage_mode,
                         "coverage": representative.get("coverage", {"item_count": row_count}),
                         "high_water_mark": representative.get("high_water_mark"),
                         "snapshot_fingerprint": representative.get("snapshot_fingerprint"),
                         "rights_scope": representative.get("rights_scope", {}),
                         "formats": [entry["format"] for entry in selected],
                         "artifacts": [entry["artifact"] for entry in selected],
                         "manifests": [{key: entry[key] for key in
                                        ("format", "generation", "manifest_relative_path", "manifest_sha256", "manifest_size_bytes")}
                                       for entry in selected]})
    created = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    previous_path = exports_root / "catalog.json"
    previous = {}
    try:
        previous = json.loads(previous_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    content = {"schema_version": "1.0", "store_id": store_id,
               "rights_register_sha256": rights_register_sha256,
               "datasets": datasets,
               "changes": ({"catalog_relative_path": "changes/catalog.json",
                            "catalog_sha256": _file_hash(exports_root / "changes" / "catalog.json"),
                            "catalog_size_bytes": (exports_root / "changes" / "catalog.json").stat().st_size,
                            "store_id": changes_catalog.get("store_id"),
                            "high_water_mark": changes_catalog.get("high_water_mark"),
                            "minimum_sequence": changes_catalog.get("minimum_sequence")}
                           if changes_catalog else previous.get("changes"))}
    comparable_previous = {key: previous.get(key) for key in content}
    if comparable_previous == content and previous.get("generation"):
        catalog = {**content, "generation": previous["generation"],
                   "created_at": previous.get("created_at", created)}
    else:
        catalog = {**content, "generation": str(uuid.uuid4()), "created_at": created}
    _atomic_bytes(previous_path, (json.dumps(catalog, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return catalog


def publish_dataset_exports(config: dict[str, Any], dataset_id: str,
                            formats: list[str] | None = None, *, force: bool = False) -> dict[str, str]:
    exports_root = resolve_data_root(config) / "exports"
    lock = _SingleWriter(exports_root / ".publish.lock")
    try:
        return _publish_dataset_exports_locked(config, dataset_id, formats, force=force)
    finally:
        lock.close()


def publish_change_segment(config: dict[str, Any], after_sequence: int = 0,
                           limit: int = 1000) -> dict[str, Any]:
    """Publish one immutable, detached outbox segment for independent consumers."""
    root = resolve_data_root(config)
    exports_root = root / "exports"
    lock = _SingleWriter(exports_root / ".publish.lock")
    try:
        if config["storage"]["mode"] == "file":
            raise ValueError("File storage has immutable snapshots and does not support CDC")
        store = open_storage(config["storage"]["mode"], root,
                             root / config["storage"].get("sqlite", "index.sqlite"), read_only=True,
                             max_asset_bytes=config["storage"].get("max_asset_bytes", 25_000_000))
        try:
            raw_db = getattr(store, "db", None) or getattr(getattr(store, "index", None), "db", None)
            if raw_db is not None:
                raw_db.execute("BEGIN")
            store_id = stable_store_id(root)
            page = store.change_page(after_sequence, limit)
            changes_root = exports_root / "changes"
            changes_root.mkdir(parents=True, exist_ok=True)
            catalog_path = changes_root / "catalog.json"
            try:
                old = json.loads(catalog_path.read_text(encoding="utf-8"))
                segments = list(old.get("segments", [])) if old.get("store_id") == store_id else []
            except (OSError, ValueError, TypeError):
                segments = []
            if page.get("events") and not page.get("resync_required"):
                # The compatibility fields mirror payload and current membership; the detached
                # contract publishes only the stable, sanitized event envelope.
                events = [{key: event[key] for key in
                           ("schema_version", "sequence", "event_id", "event_type", "occurred_at",
                            "entity_type", "entity_id", "revision", "dataset_id", "payload") if key in event}
                          for event in page["events"]]
                for event, source_event in zip(events, page["events"]):
                    targets = source_event.get("current_datasets")
                    if not targets and isinstance(event.get("payload"), dict):
                        targets = event["payload"].get("dataset_ids")
                    if targets:
                        event["dataset_ids"] = sorted(set(targets))
                if config.get("rights_governance", {}).get("mode", "compatibility") == "strict":
                    from content_intelligence.source_rights import RightsGateError, approved_source
                    allowed = {}
                    for dataset in config.get("datasets", []):
                        for source in dataset.get("sources", []):
                            source_id = source.get("rights_source_id", source.get("id"))
                            try:
                                approval = approved_source(config, source)
                            except RightsGateError:
                                approval = None
                            allowed[source_id] = approval
                    filtered = []
                    content_types = {"content.created", "content.revised", "dataset.membership_added"}
                    for event in events:
                        if isinstance(event.get("payload"), dict):
                            event["payload"] = _without_credentials(event["payload"])
                        source_id = event.get("payload", {}).get("source", {}).get("source_id")
                        approval = allowed.get(source_id) if source_id is not None else None
                        if source_id is not None and not (approval and approval.get("redistribute_allowed")):
                            if event.get("event_type") in content_types:
                                continue
                            event["payload"] = {key: value for key, value in event.get("payload", {}).items()
                                                if key in {"id", "revision", "rights"}}
                        elif (event.get("event_type") in content_types and approval
                              and not approval.get("body_allowed")):
                            event["payload"].pop("metadata", None)
                            event["payload"]["assets"] = []
                            if isinstance(event["payload"].get("rights"), dict):
                                event["payload"]["rights"]["status"] = "restricted"
                        filtered.append(event)
                    events = filtered
                body = "".join(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n"
                               for event in events).encode("utf-8")
                digest = hashlib.sha256(body).hexdigest()
                segment_id = hashlib.sha256(
                    f"{store_id}:{after_sequence}:{page['next_cursor']}:{digest}".encode("ascii")
                ).hexdigest()[:32]
                segment_name = f"segment-{digest[:32]}.jsonl"
                segment_path = changes_root / segment_name
                if not segment_path.exists():
                    _atomic_bytes(segment_path, body)
                if _file_hash(segment_path) != digest:
                    raise ValueError("existing immutable CDC segment failed integrity validation")
                manifest = {"schema_version": "1.0", "store_id": store_id,
                            "segment_id": segment_id, "from_sequence_exclusive": after_sequence,
                            "previous_segment_id": next((item.get("segment_id") for item in reversed(segments)
                                                          if item.get("to_sequence_inclusive") == after_sequence), None),
                            "to_sequence_inclusive": page["next_cursor"],
                            "high_water_mark": page["high_water_mark"],
                            "minimum_sequence": page["minimum_sequence"],
                            "event_count": len(events), "artifact": segment_name,
                            "sha256": digest, "size_bytes": len(body),
                            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
                manifest_path = changes_root / f"manifest-{segment_id}.json"
                if not manifest_path.exists():
                    _atomic_bytes(manifest_path, (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
                record = {"manifest_relative_path": manifest_path.name,
                          "manifest_sha256": _file_hash(manifest_path),
                          "manifest_size_bytes": manifest_path.stat().st_size,
                          "from_sequence_exclusive": after_sequence,
                          "to_sequence_inclusive": page["next_cursor"],
                          "previous_segment_id": manifest["previous_segment_id"],
                          "segment_id": segment_id}
                segments = [item for item in segments if item.get("segment_id") != segment_id]
                segments.append(record)
                segments.sort(key=lambda item: (item["from_sequence_exclusive"], item["to_sequence_inclusive"]))
            changes_catalog = {"schema_version": "1.0", "store_id": store_id,
                               "high_water_mark": page["high_water_mark"],
                               "minimum_sequence": page["minimum_sequence"],
                               "segments": segments}
            _atomic_bytes(catalog_path, (json.dumps(changes_catalog, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            catalog_lock = _SingleWriter(exports_root / ".catalog.lock")
            try:
                _publish_data_catalog(root, store_id, config["storage"]["mode"],
                                      _rights_register_digest(config), changes_catalog)
            finally:
                catalog_lock.close()
            return {**page, "segment_id": segments[-1]["segment_id"] if page.get("events") and segments else None,
                    "catalog": str(catalog_path)}
        finally:
            store.close()
    finally:
        lock.close()


def _publish_dataset_exports_locked(config: dict[str, Any], dataset_id: str,
                                    formats: list[str] | None = None, *, force: bool = False) -> dict[str, str]:
    options = config.get("exports", {})
    formats = formats or options.get("formats", ["jsonl", "markdown", "sqlite"])
    if (not isinstance(formats, list) or not formats
            or any(fmt not in _EXPORT_FORMATS for fmt in formats) or len(set(formats)) != len(formats)):
        raise ValueError("formats must be a non-empty list of distinct jsonl, markdown, sqlite values")
    root = resolve_data_root(config)
    store = open_storage(config["storage"]["mode"], root,
                         root / config["storage"].get("sqlite", "index.sqlite"), read_only=True,
                         max_asset_bytes=config["storage"].get("max_asset_bytes", 25_000_000))
    try:
        store_id = stable_store_id(root)
        raw_db = getattr(store, "db", None) or getattr(getattr(store, "index", None), "db", None)
        if raw_db is not None:
            raw_db.execute("BEGIN")
        catalog_path = root / "catalog.json"
        catalog_generation = None
        if catalog_path.is_file():
            catalog_generation = json.loads(catalog_path.read_text(encoding="utf-8")).get("generation")
        rows = _redistributable_rows(config, dataset_id, store.export(dataset_id, history=False))
        fingerprint = _dataset_fingerprint(rows)
        snapshot_fingerprint = fingerprint if config["storage"]["mode"] == "file" else None
        high_water_mark = None
        if config["storage"]["mode"] != "file":
            snapshot_page = store.change_page(0, 1)
            high_water_mark = snapshot_page["high_water_mark"]
        generation_group = hashlib.sha256(
            f"{store_id}:{dataset_id}:{fingerprint}:{high_water_mark}:{snapshot_fingerprint}".encode("utf-8")
        ).hexdigest()[:32]
        coverage = _coverage(rows)
        rights_scope = _rights_scope(rows)
        content_types = sorted({str(row.get("type", "unknown")) for row in rows})
        store._export_dataset = dataset_id
        configured_dataset = next((d for d in config.get("datasets", []) if d.get("id") == dataset_id), {})
        cursor = {}
        for source in configured_dataset.get("sources", []):
            checkpoint = store.get_checkpoint(f"{dataset_id}--{source['id']}")
            if checkpoint:
                try:
                    cursor[source["id"]] = json.loads(checkpoint)
                except json.JSONDecodeError:
                    cursor[source["id"]] = {"state": "invalidated"}
        target_dir = root / "exports" / dataset_id
        result = {}
        for fmt in formats:
            manifest_path = target_dir / f"manifest.{fmt}.json"
            if not force:
                try:
                    previous = json.loads(manifest_path.read_text(encoding="utf-8"))
                    artifact = (target_dir / previous["artifact"]).resolve()
                    if (previous.get("dataset_fingerprint") == fingerprint
                            and previous.get("store_id") == store_id
                            and artifact.is_relative_to(target_dir.resolve()) and artifact.is_file()
                            and _file_hash(artifact) == previous.get("sha256")):
                        result[fmt] = previous["generation"]
                        continue
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            generation = str(uuid.uuid4())
            if fmt == "jsonl":
                body = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows).encode("utf-8")
            elif fmt == "markdown":
                lines = []
                for row in rows:
                    title = str(row["title"]).replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]").replace("\n", " ")
                    url = str(row["source"]["url"]).replace("(", "%28").replace(")", "%29")
                    lines.append(f"- [{title}]({url})")
                body = ("\n".join(lines) + "\n").encode("utf-8")
            elif fmt == "sqlite":
                body = _snapshot_bytes(rows, store)
            else:
                raise ValueError(f"unsupported export format: {fmt}")
            if catalog_generation is not None:
                current = json.loads(catalog_path.read_text(encoding="utf-8")).get("generation")
                if current != catalog_generation:
                    raise RuntimeError("file catalog changed during export; retry to publish a consistent generation")
            suffix = "sqlite" if fmt == "sqlite" else fmt
            generation_path = target_dir / f"generation-{generation}.{suffix}"
            _atomic_bytes(generation_path, body)
            manifest = {"schema_version": "1.0", "generation": generation,
                        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                        "generation_group": generation_group, "dataset_id": dataset_id,
                        "store_id": store_id, "high_water_mark": high_water_mark,
                        "snapshot_fingerprint": snapshot_fingerprint,
                        "dataset_fingerprint": fingerprint,
                        "source_checkpoints": cursor,
                        "change_capture": "full_generation" if config["storage"]["mode"] == "file" else "versioned_outbox_cdc",
                        "count": len(rows), "content_types": content_types,
                        "coverage": coverage, "rights_scope": rights_scope,
                        "sha256": hashlib.sha256(body).hexdigest(), "size_bytes": len(body),
                        "format": fmt, "artifact": generation_path.name}
            manifest_path = target_dir / f"manifest.{fmt}.json"
            # Manifest is the commit pointer; failures before this atomic replace keep its old generation.
            _atomic_bytes(manifest_path, (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            # Keep the legacy stable artifact path for existing CLI consumers.
            try:
                _atomic_bytes(target_dir / f"catalog.{fmt}", body)
            except OSError:
                # The immutable generation and manifest are already valid; this pointer is compatibility-only.
                pass
            result[fmt] = generation
        catalog_lock = _SingleWriter(root / "exports" / ".catalog.lock")
        try:
            _publish_data_catalog(root, store_id, config["storage"]["mode"],
                                  _rights_register_digest(config))
        finally:
            catalog_lock.close()
        return result
    finally:
        store.close()


def prune_export_generations(config: dict[str, Any], dataset_id: str, *, keep: int = 5,
                             fmt: str | None = None, apply: bool = False,
                             min_age_hours: int = 24) -> dict[str, Any]:
    if dataset_id not in {dataset.get("id") for dataset in config.get("datasets", [])}:
        raise ValueError("unknown dataset")
    if isinstance(keep, bool) or not isinstance(keep, int) or keep < 1:
        raise ValueError("keep must be at least 1")
    if fmt is not None and fmt not in {"jsonl", "markdown", "sqlite"}:
        raise ValueError("unsupported export format")
    if isinstance(min_age_hours, bool) or not isinstance(min_age_hours, int) or min_age_hours < 24:
        raise ValueError("min_age_hours must be at least 24 to protect recent readers")
    target = resolve_data_root(config) / "exports" / dataset_id
    if not target.is_dir():
        return {"dry_run": not apply, "candidates": [], "removed": []}
    formats = [fmt] if fmt else ["jsonl", "markdown", "sqlite"]
    active = set()
    candidates = []
    cutoff = datetime.now(timezone.utc).timestamp() - min_age_hours * 3600
    for selected_format in formats:
        try:
            manifest = json.loads((target / f"manifest.{selected_format}.json").read_text(encoding="utf-8"))
            current = (target / manifest["artifact"]).resolve()
            if current.is_relative_to(target.resolve()):
                active.add(current)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        suffix = {"jsonl": ".jsonl", "markdown": ".markdown", "sqlite": ".sqlite"}[selected_format]
        generations = sorted((path for path in target.glob(f"generation-*{suffix}") if path.is_file()),
                             key=lambda path: path.stat().st_mtime, reverse=True)
        for path in generations[keep:]:
            resolved = path.resolve()
            if resolved in active or not resolved.is_relative_to(target.resolve()) or path.stat().st_mtime >= cutoff:
                continue
            candidates.append(path)
    removed = []
    if apply:
        for path in candidates:
            try:
                path.unlink()
                removed.append(path.name)
            except FileNotFoundError:
                continue
    return {"dry_run": not apply, "min_age_hours": min_age_hours,
            "candidates": [path.name for path in candidates], "removed": removed}
