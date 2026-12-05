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
from content_intelligence.storage import open_storage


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


def publish_dataset_exports(config: dict[str, Any], dataset_id: str,
                            formats: list[str] | None = None, *, force: bool = False) -> dict[str, str]:
    options = config.get("exports", {})
    formats = formats or options.get("formats", ["jsonl", "markdown", "sqlite"])
    root = resolve_data_root(config)
    store = open_storage(config["storage"]["mode"], root,
                         root / config["storage"].get("sqlite", "index.sqlite"), read_only=True,
                         max_asset_bytes=config["storage"].get("max_asset_bytes", 25_000_000))
    try:
        raw_db = getattr(store, "db", None) or getattr(getattr(store, "index", None), "db", None)
        if raw_db is not None:
            raw_db.execute("BEGIN")
        catalog_path = root / "catalog.json"
        catalog_generation = None
        if catalog_path.is_file():
            catalog_generation = json.loads(catalog_path.read_text(encoding="utf-8")).get("generation")
        rows = store.export(dataset_id, history=False)
        fingerprint = _dataset_fingerprint(rows)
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
                        "dataset_fingerprint": fingerprint,
                        "source_checkpoints": cursor,
                        "change_capture": "full_generation" if config["storage"]["mode"] == "file" else "versioned_outbox_cdc",
                        "count": len(rows), "sha256": hashlib.sha256(body).hexdigest(),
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
